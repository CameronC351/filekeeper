"""`filekeeper doctor` (is everything working?) and `filekeeper status` (what happened?)."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

from . import backup, config, paths, scheduler, secrets
from .config import ConfigError
from .fsutil import probe_writable, volume_missing
from .mail.imap import AuthError, ImapSource, SourceError
from .state import State
from .wizard import fail, heading, ok, say, warn


def _ago(ts: float | None) -> str:
    if not ts:
        return "never"
    secs = time.time() - ts
    if secs < 90:
        return "just now"
    for unit, size in (("day", 86400), ("hour", 3600), ("minute", 60)):
        if secs >= size:
            n = int(secs // size)
            return f"{n} {unit}{'s' if n != 1 else ''} ago"
    return "just now"


def doctor(open_settings: bool = False) -> int:
    problems = 0

    def bad(text: str) -> None:
        nonlocal problems
        problems += 1
        fail(text)

    heading("FileKeeper doctor")
    ok(f"Python {sys.version.split()[0]} at {os.path.realpath(sys.executable)}")
    try:
        cfg, warnings = config.load()
    except ConfigError as exc:
        bad(str(exc))
        return 1
    ok(f"Config is valid ({cfg.path})")
    for w in warnings:
        warn(w)

    heading("Mail")
    root = cfg.mail.root
    missing = volume_missing(root)
    if missing:
        warn(f"Attachment folder {root} is on a drive that isn't connected ({missing})")
    else:
        try:
            root.mkdir(parents=True, exist_ok=True)
            probe_writable(root)
            ok(f"Can write to {root}")
        except OSError as exc:
            bad(f"Cannot write to {root}: {exc}")
    if not cfg.mail.accounts:
        warn("No mail accounts yet (`filekeeper add-account`)")
    for account in cfg.mail.accounts:
        label = f"{account.name} ({account.label})"
        if not account.enabled:
            warn(f"{label} is disabled in the config")
            continue
        try:
            if account.local:
                from .mail.local import LocalSource

                found = LocalSource(account, state=None, lookback_days=0, want=lambda _: True).test()
                ok(f"{label}: readable; {', '.join(found) or 'no messages found (check path/folders)'}")
                if not found:
                    problems += 1
                continue
            if account.provider == "outlook":
                from .mail.graph import OutlookSource

                found = OutlookSource(account, state=None, lookback_days=0, want=lambda _: True,
                                      attachments_only=True, interactive=False).test()
            else:
                password = secrets.get(account.secret_key)
                if not password:
                    bad(f"{label}: no password stored — run `filekeeper reconnect {account.name}`")
                    continue
                found = ImapSource(account, password, state=None, lookback_days=0, want=lambda _: True,
                                   attachments_only=False).test()
            ok(f"{label}: signed in; scanning {', '.join(found) or 'nothing (check folders)'}")
            if not found:
                problems += 1
        except (AuthError, SourceError) as exc:
            bad(f"{label}: {exc}")
    if cfg.ai.enabled and cfg.ai.provider == "codex":
        from .mail.ai import check_codex

        error = check_codex(cfg.ai)
        if error:
            bad(f"AI sorting: {error}")
        else:
            ok(f"AI sorting works (ChatGPT {cfg.ai.codex_model} through Codex, your plan, no key)")
    elif cfg.ai.enabled and cfg.ai.provider == "ollama":
        from .mail.ai import check_ollama

        error = check_ollama(cfg.ai)
        if error:
            bad(f"AI sorting: {error}")
        else:
            ok(f"AI sorting works (Ollama, {cfg.ai.ollama_model}, on this computer)")
    elif cfg.ai.enabled:
        key = secrets.anthropic_key()
        if not key:
            bad("AI sorting is on but no API key is stored — run `filekeeper setup-ai`")
        else:
            from .mail.ai import check_key

            error = check_key(cfg.ai, key)
            if error:
                bad(f"AI sorting: {error}")
            else:
                ok(f"AI sorting works ({cfg.ai.model})")
    else:
        say("  AI sorting is off (files go by rules, then by file type)")

    heading("Safety")
    if cfg.safety.enabled:
        ok(f"Attachment safety checks are on (dangerous files: {cfg.safety.on_dangerous}; "
           f"suspicious files: {cfg.safety.on_suspicious})")
        if cfg.safety.clamav != "off":
            from .safety import Scanner

            found = Scanner(cfg.safety).clamav_path()
            if found:
                ok(f"ClamAV will also be used ({found})")
            else:
                say("  ClamAV isn't installed. It's optional: `brew install clamav` adds virus-signature scanning.")
    else:
        warn("Attachment safety checks are OFF (safety.enabled = false). Every attachment type will be saved.")

    heading("Backups")
    if cfg.backups:
        rclone = backup.find_rclone(cfg)
        if not rclone:
            bad("rclone is not installed (`brew install rclone`, or https://rclone.org/install/)")
        else:
            version = subprocess.run([rclone, "version"], capture_output=True, text=True, encoding="utf-8", errors="replace", check=False)
            ok(f"rclone: {(version.stdout.splitlines() or ['?'])[0]} ({rclone})")
            for job in cfg.backups:
                about = backup.remote_about(rclone, job.remote)
                if about is None:
                    bad(f"{job.name}: {job.remote} did not answer — run `filekeeper reconnect {job.name}`")
                else:
                    ok(f"{job.name}: {job.remote} connected ({about})")
                for dest in job.destinations:
                    reason = backup.check_destination(job, dest)
                    if reason:
                        warn(f"{job.name} → {dest}: {reason}")
                        continue
                    try:
                        probe_writable(dest)
                        ok(f"{job.name} → {dest}: ready")
                    except OSError as exc:
                        bad(f"{job.name} → {dest}: cannot write ({exc})")
    else:
        warn("No backups yet (`filekeeper add-backup`)")

    heading("Uploads")
    if cfg.uploads:
        from . import uploads as up

        rclone = backup.find_rclone(cfg) if any(u.kind == "rclone" for u in cfg.uploads) else None
        for target in cfg.uploads:
            if not target.enabled:
                say(f"  {target.name}: paused")
            elif target.kind == "folder":
                reason = volume_missing(Path(target.path))
                (warn if reason else ok)(f"{target.name}: {reason} isn't connected" if reason else f"{target.name}: {target.path} ready")
            elif target.kind == "mediafire":
                (ok if secrets.get(target.secret_key) else bad)(
                    f"{target.name}: MediaFire " + ("password stored" if secrets.get(target.secret_key)
                                                    else f"password missing: run `filekeeper reconnect {target.name}`"))
            elif not rclone:
                bad(f"{target.name}: rclone is not installed")
            else:
                try:
                    up.test_remote(rclone, target.remote, target.path)
                    ok(f"{target.name}: {target.label} connected")
                except backup.BackupError as exc:
                    bad(f"{target.name}: {exc}. Run `filekeeper reconnect {target.name}`")
    else:
        say("  No upload destinations (`filekeeper add-upload`)")

    heading("Schedule")
    for task, text in scheduler.status().items():
        (ok if text in ("scheduled", "running now") else warn)(f"{task}: {text}")
    if sys.platform == "darwin":
        say(f"  Background runs need Full Disk Access for {os.path.realpath(sys.executable)}")
        say("  (System Settings → Privacy & Security → Full Disk Access). Check the logs if files don't appear.")
        if open_settings and sys.platform == "darwin":
            subprocess.run(["open", "x-apple.systempreferences:com.apple.preference.security?Privacy_AllFiles"],
                           check=False)
            subprocess.run(["open", "-R", os.path.realpath(sys.executable)], check=False)

    say("")
    if problems:
        fail(f"{problems} problem(s) found")
        return 1
    ok("Everything looks good")
    return 0


def status() -> int:
    try:
        cfg, _ = config.load()
    except ConfigError as exc:
        fail(str(exc))
        return 1
    state = State()
    try:
        heading("Mail")
        say(f"  Saving to {cfg.mail.root}")
        if not cfg.mail.accounts:
            say("  No accounts configured")
        for account in cfg.mail.accounts:
            last = state.last_run("mail", account.name)
            total = state.saved_count(account.name)
            if last is None:
                say(f"  {account.name}: not run yet")
                continue
            line = f"  {account.name}: last checked {_ago(last.started_at)}, {total} file(s) saved in total"
            if last.status == "ok":
                ok(line.strip())
                s = last.summary
                if s:
                    say(f"      last run: {s.get('messages', 0)} email(s), {s.get('files_saved', 0)} new file(s)"
                        + (", stopped at download limit" if s.get("stopped_early") else ""))
            else:
                fail(line.strip())
                say(f"      {last.error}")

        unsafe = state.unsafe_count()
        if unsafe:
            say(f"  Safety: {unsafe.get('block', 0)} unsafe file(s) blocked and {unsafe.get('quarantine', 0)} held in "
                f"{cfg.mail.root / cfg.safety.quarantine_folder} (details: 'FileKeeper safety log.csv')")

        heading("Backups")
        if not cfg.backups:
            say("  No backups configured")
        for job in cfg.backups:
            for dest in job.destinations:
                target = f"{job.name}|{dest}"
                last = state.last_run("backup", target)
                last_ok = state.last_run("backup", target, status="ok")
                head = f"{job.name} → {dest}"
                if last is None:
                    say(f"  {head}: not run yet")
                    continue
                ok_text = f"last successful backup {_ago(last_ok.started_at if last_ok else None)}"
                if last.status == "ok":
                    s = last.summary
                    ok(f"{head}: {ok_text} ({s.get('transferred', '0')} file(s) copied, {s.get('seconds', '?')}s)")
                elif last.status == "skipped":
                    warn(f"{head}: {ok_text}; last attempt {_ago(last.started_at)} skipped: {last.error}")
                else:
                    fail(f"{head}: {ok_text}; last attempt {_ago(last.started_at)} failed:")
                    say(f"      {last.error}")
                if last_ok and job.keep_versions_days and job.mode == "mirror":
                    say(f"      older versions kept {job.keep_versions_days} days in {dest / job.name / 'Versions'}")

        heading("Uploads")
        if not cfg.uploads:
            say("  No upload destinations configured")
        for target in cfg.uploads:
            last = state.last_run("upload", target.name)
            last_ok = state.last_run("upload", target.name, status="ok")
            head = f"{target.name} ({target.label})"
            if last is None:
                say(f"  {head}: not run yet")
            elif last.status == "ok":
                ok(f"{head}: up to date as of {_ago(last_ok.started_at if last_ok else None)}; "
                   f"{state.uploaded_count(target.name)} file(s) sent in total")
            elif last.status == "skipped":
                warn(f"{head}: skipped {_ago(last.started_at)} ({last.error or 'drive not connected'})")
            else:
                fail(f"{head}: last attempt {_ago(last.started_at)} failed:")
                say(f"      {last.error}")

        heading("Schedule")
        for task, text in scheduler.status().items():
            say(f"  {task}: {text}")
        say(f"\nLogs: {paths.log_dir() / 'filekeeper.log'}")
    finally:
        state.close()
    return 0


def tail_log(lines: int = 60) -> int:
    path = paths.log_dir() / "filekeeper.log"
    if not path.exists():
        say("No log yet.")
        return 0
    with open(path, encoding="utf-8", errors="replace") as fh:
        for line in fh.readlines()[-lines:]:
            sys.stdout.write(line)
    return 0


def purge() -> list[Path]:
    """Delete FileKeeper's own config, state, logs and stored secrets (never your files)."""
    removed = []
    try:
        cfg, _ = config.load()
        for account in cfg.mail.accounts:
            secrets.delete(account.secret_key)
        for target in cfg.uploads:
            secrets.delete(target.secret_key)
            secrets.delete(target.api_key_secret)
    except ConfigError:
        pass
    secrets.delete("anthropic")
    for folder in (paths.config_dir(), paths.data_dir(), paths.log_dir()):
        if folder.exists():
            keep_venv = folder / "venv"
            if keep_venv.exists():
                for child in folder.iterdir():
                    if child != keep_venv:
                        shutil.rmtree(child) if child.is_dir() else child.unlink()
            else:
                shutil.rmtree(folder)
            removed.append(folder)
    return removed
