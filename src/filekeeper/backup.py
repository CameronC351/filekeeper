"""Cloud-drive backups (OneDrive by default) to external folders, via rclone.

rclone does the heavy lifting: OAuth with its own Microsoft-approved app ID
(so any account works without an Azure registration), incremental transfers,
retries and throttling. FileKeeper adds the safety around it:

* never writes to a drive that isn't plugged in (or to the internal disk by
  mistake when `require_external` is on),
* mirror mode moves anything deleted or overwritten in the cloud into a dated
  Versions folder instead of removing it, and prunes those after N days,
* the OneDrive connection is created read-only, so a backup can never change
  the cloud copy.
"""

from __future__ import annotations

import json
import logging
import os
import re
import shutil
import subprocess
import sys
import time
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta
from pathlib import Path

from . import paths
from .config import BackupJob, Config
from .fsutil import probe_writable, same_device, volume_missing
from .runtime import describe_permission_error, hidden, notify
from .state import State

log = logging.getLogger(__name__)

VERSION_STAMP = "%Y-%m-%d_%H%M%S"
READ_ONLY_SCOPES = {
    "onedrive": ["access_scopes=Files.Read Files.Read.All Sites.Read.All offline_access"],
    "drive": ["scope=drive.readonly"],
    "dropbox": [],
}
DEFAULT_EXCLUDES = {"onedrive": ["/Personal Vault/**"]}


class BackupError(Exception):
    pass


@dataclass
class BackupResult:
    job: str
    destination: str
    status: str  # ok, partial, skipped, error, not_due
    detail: str = ""
    stats: dict = field(default_factory=dict)


# --------------------------------------------------------------------------- rclone


def bundled_rclone() -> str | None:
    """The rclone shipped inside the installed app (Windows installer and app bundles)."""
    exe = "rclone.exe" if sys.platform == "win32" else "rclone"
    roots = [Path(getattr(sys, "_MEIPASS", "")), Path(sys.executable).parent, Path(sys.executable).parent / "bin"]
    for root in roots:
        for candidate in (root / "bin" / exe, root / exe):
            if candidate.is_file():
                return str(candidate)
    return None


def find_rclone(cfg: Config | None = None) -> str | None:
    if cfg and cfg.rclone_path and Path(cfg.rclone_path).exists():
        return cfg.rclone_path
    bundled = bundled_rclone() if getattr(sys, "frozen", False) else None
    if bundled:
        return bundled
    found = shutil.which("rclone")
    if found:
        return found
    candidates = ["/opt/homebrew/bin/rclone", "/usr/local/bin/rclone", "/usr/bin/rclone",
                  str(Path.home() / ".local/bin/rclone")]
    if sys.platform == "win32":
        local = os.environ.get("LOCALAPPDATA", str(Path.home() / "AppData/Local"))
        candidates = [str(Path(local) / "Microsoft/WinGet/Links/rclone.exe"),
                      str(Path(os.environ.get("ProgramFiles", "C:/Program Files")) / "rclone/rclone.exe"),
                      str(Path.home() / "scoop/shims/rclone.exe")]
    for candidate in candidates:
        if Path(candidate).exists():
            return candidate
    return None


def rclone_base(rclone: str) -> list[str]:
    return [rclone, "--config", str(paths.rclone_config_file())]


def list_remotes(rclone: str) -> list[str]:
    out = subprocess.run(rclone_base(rclone) + ["listremotes"], capture_output=True, text=True, encoding="utf-8", errors="replace", check=False, **hidden())
    return [line.strip() for line in out.stdout.splitlines() if line.strip()]


def create_remote(rclone: str, name: str, kind: str) -> None:
    """Interactive: opens the browser for sign-in. Raises BackupError on failure."""
    paths.ensure_private_dir(paths.config_dir())
    cmd = rclone_base(rclone) + ["config", "create", name, kind] + READ_ONLY_SCOPES.get(kind, [])
    result = subprocess.run(cmd, check=False, **hidden())
    if result.returncode != 0:
        raise BackupError(f"rclone could not finish connecting {kind} (exit {result.returncode})")
    os.chmod(paths.rclone_config_file(), 0o600)


def reconnect_remote(rclone: str, remote: str) -> int:
    return subprocess.run(rclone_base(rclone) + ["config", "reconnect", remote.rstrip(":") + ":"], check=False,
                          **hidden()).returncode


def remote_about(rclone: str, remote: str) -> str | None:
    """Short 'used / total' description, or None if the remote doesn't answer."""
    out = subprocess.run(
        rclone_base(rclone) + ["about", remote.rstrip(":") + ":", "--json"],
        capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=120, check=False, **hidden(),
    )
    if out.returncode != 0:
        return None
    try:
        info = json.loads(out.stdout)
    except json.JSONDecodeError:
        return "connected"
    used, total = info.get("used"), info.get("total")
    if used is None:
        return "connected"
    gib = 1024 ** 3
    return f"{used / gib:.1f} GB used" + (f" of {total / gib:.0f} GB" if total else "")


# --------------------------------------------------------------------------- one destination


def _stats_from_log(text: str) -> dict:
    stats: dict = {}
    for key, pattern in {
        "transferred": r"Transferred:\s+(\d+) / \d+, ",
        "bytes": r"Transferred:\s+([\d.]+ \S+) / ",
        "errors": r"Errors:\s+(\d+)",
        "checks": r"Checks:\s+(\d+) / ",
        "deleted": r"Deleted:\s+(\d+) \(files\)",
        "elapsed": r"Elapsed time:\s+(\S+)",
    }.items():
        found = re.findall(pattern, text)
        if found:
            stats[key] = found[-1]
    return stats


def prune_versions(versions_dir: Path, keep_days: int, now: datetime | None = None) -> int:
    if keep_days <= 0 or not versions_dir.is_dir():
        return 0
    cutoff = (now or datetime.now()) - timedelta(days=keep_days)
    removed = 0
    for entry in versions_dir.iterdir():
        try:
            stamp = datetime.strptime(entry.name, VERSION_STAMP)
        except ValueError:
            continue  # not ours; leave it alone
        if entry.is_dir() and stamp < cutoff:
            shutil.rmtree(entry)
            removed += 1
    return removed


def check_destination(job: BackupJob, dest: Path) -> str | None:
    """Return why we must not write to `dest` right now, or None if it's fine."""
    missing = volume_missing(dest)
    if missing:
        return f"drive {missing.name!r} is not connected"
    if not dest.exists():
        return f"{dest} does not exist (create it, or plug in the drive)"
    if job.require_external and same_device(dest, Path.home()):
        return (f"{dest} is on the same disk as your home folder. Pick a folder on an external drive, "
                f"or set require_external = false for this backup")
    return None


def run_destination(job: BackupJob, dest: Path, rclone: str, *, dry_run: bool, progress: bool) -> BackupResult:
    reason = check_destination(job, dest)
    if reason:
        return BackupResult(job.name, str(dest), "skipped", reason)
    try:
        probe_writable(dest)
    except PermissionError:
        return BackupResult(job.name, str(dest), "error", describe_permission_error(dest))
    except OSError as exc:
        return BackupResult(job.name, str(dest), "error", f"cannot write to {dest}: {exc}")

    base = dest / job.name
    current = base / "Current"
    versions = base / "Versions"
    if not dry_run:
        current.mkdir(parents=True, exist_ok=True)

    log_path = paths.ensure_private_dir(paths.log_dir()) / f"rclone-{re.sub(r'[^A-Za-z0-9_.-]+', '_', job.name)}.log"
    if log_path.exists() and log_path.stat().st_size > 20_000_000:
        log_path.replace(log_path.with_suffix(".log.1"))
    offset = log_path.stat().st_size if log_path.exists() else 0

    cmd = rclone_base(rclone) + [
        "sync" if job.mode == "mirror" else "copy",
        job.source,
        str(current),
        "--create-empty-src-dirs",
        "--transfers", "4",
        "--checkers", "8",
        "--retries", "3",
        "--low-level-retries", "10",
        "--log-file", str(log_path),
        "--log-level", "INFO",
        "--stats", "1m",
        "--stats-log-level", "NOTICE",
    ]
    if job.mode == "mirror":
        cmd += ["--backup-dir", str(versions / datetime.now().strftime(VERSION_STAMP))]
    for pattern in job.exclude:
        cmd += ["--exclude", pattern]
    if dry_run:
        cmd.append("--dry-run")
    if progress:
        cmd.append("--progress")
    cmd += job.extra_rclone_args

    log.info("Backing up %s → %s", job.source, current)
    started = time.time()
    try:
        proc = subprocess.run(cmd, check=False, stdout=None if progress else subprocess.DEVNULL,
                              stderr=None if progress else subprocess.PIPE, text=True, encoding="utf-8", errors="replace", **hidden())
    except OSError as exc:
        return BackupResult(job.name, str(dest), "error", f"could not run rclone: {exc}")

    try:
        with open(log_path, encoding="utf-8", errors="replace") as fh:
            fh.seek(offset)
            new_log = fh.read()
    except OSError:
        new_log = ""
    stats = _stats_from_log(new_log)
    stats["seconds"] = round(time.time() - started)

    if proc.returncode == 0:
        pruned = 0 if dry_run else prune_versions(versions, job.keep_versions_days)
        if pruned:
            stats["versions_pruned"] = pruned
        return BackupResult(job.name, str(dest), "ok", "", stats)

    tail = [line for line in new_log.splitlines() if "ERROR" in line or "Failed" in line][-3:]
    if not tail and not progress and proc.stderr:
        tail = proc.stderr.strip().splitlines()[-3:]
    detail = "; ".join(t.split(": ", 1)[-1] for t in tail) or f"rclone exited with code {proc.returncode}"
    if any(s in new_log for s in ("invalid_grant", "token expired", "AADSTS", "unauthenticated")):
        detail = (f"the {job.remote} sign-in has expired. Run `filekeeper reconnect {job.name}`. ({detail})")
        return BackupResult(job.name, str(dest), "error", detail, stats)
    status = "partial" if stats.get("transferred") not in (None, "0") else "error"
    return BackupResult(job.name, str(dest), status, detail, stats)


# --------------------------------------------------------------------------- all jobs


def due(state: State, job: BackupJob, dest: Path) -> bool:
    last = state.last_run("backup", f"{job.name}|{dest}", status="ok")
    if last is None:
        return True
    return time.time() - last.started_at >= job.interval_hours * 3600 - 300


def run_backups(cfg: Config, state: State, *, jobs: list[str] | None = None, scheduled: bool = False,
                dry_run: bool = False, progress: bool = False) -> list[BackupResult]:
    selected = [j for j in cfg.backups if j.enabled and (not jobs or j.name in jobs)]
    if jobs:
        unknown = set(jobs) - {j.name for j in cfg.backups}
        if unknown:
            raise SystemExit(f"Unknown backup(s): {', '.join(sorted(unknown))}")
    if not selected:
        log.info("No backups configured. Add one with `filekeeper add-backup`.")
        return []
    rclone = find_rclone(cfg)
    if not rclone:
        msg = ("rclone is not installed. " + ("Reinstall FileKeeper, which includes it, or run `winget install Rclone.Rclone`."
               if sys.platform == "win32" else "Install it with `brew install rclone` (Mac) or see https://rclone.org/install/"))
        log.error(msg)
        if cfg.notify_on_error and scheduled:
            notify("FileKeeper: backup problem", msg)
        return [BackupResult(j.name, "", "error", msg) for j in selected]

    results = []
    for job in selected:
        for dest in job.destinations:
            target = f"{job.name}|{dest}"
            if scheduled and not due(state, job, dest):
                results.append(BackupResult(job.name, str(dest), "not_due"))
                continue
            run_id = None if dry_run else state.start_run("backup", target)
            result = run_destination(job, dest, rclone, dry_run=dry_run, progress=progress)
            results.append(result)
            if result.status == "skipped":
                log.info("%s → %s: skipped (%s)", job.name, dest, result.detail)
                if run_id is not None:
                    state.finish_run(run_id, "skipped", result.stats, result.detail)
                continue
            if run_id is not None:
                state.finish_run(run_id, result.status, result.stats, result.detail or None)
            if result.status == "ok":
                s = result.stats
                log.info("%s → %s: done (%s new/changed file(s), %s moved to Versions, %ss)",
                         job.name, dest, s.get("transferred", "0"), s.get("deleted", "0"), s.get("seconds"))
                if cfg.notify_on_success and scheduled:
                    notify("FileKeeper", f"{job.name} backed up to {dest.name}")
            else:
                log.error("%s → %s: %s", job.name, dest, result.detail)
                if cfg.notify_on_error and scheduled:
                    notify("FileKeeper: backup problem", f"{job.name}: {result.detail}")
    return results


def results_as_dicts(results: list[BackupResult]) -> list[dict]:
    return [asdict(r) for r in results]


def platform_note() -> str:
    if sys.platform == "win32":
        return "Drives have a letter such as E:\\ (use a folder on the drive, e.g. E:\\Backups)."
    if sys.platform == "darwin":
        return "Drives appear under /Volumes."
    return "Drives usually appear under /media/<you>/ or /run/media/<you>/."
