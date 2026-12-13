"""Copying the files FileKeeper saves to other places: cloud drives, MediaFire, another folder or drive.

Any number of destinations can be set up. Each file is copied once and remembered, so a file you later delete
from the cloud is not sent again, and big archives aren't re-listed every run. Nothing is ever deleted from a
destination. Held (quarantined) and blocked files, and the safety log, are never uploaded.

Most services go through rclone (bundled with the app). MediaFire, which rclone doesn't support, has its own
small client in mediafire.py.
"""

from __future__ import annotations

import fnmatch
import logging
import os
import re
import subprocess
import tempfile
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from . import config, paths, secrets
from .backup import BackupError, find_rclone, rclone_base
from .config import Config, UploadTarget
from .fsutil import volume_missing
from .runtime import hidden, notify
from .state import State

log = logging.getLogger("filekeeper.uploads")

SAFETY_LOG_NAME = "FileKeeper safety log.csv"
RECENT_SECONDS = 5            # a file changed this moments ago may still be being written
OAUTH_TIMEOUT = 600
ALWAYS_EXCLUDED = [".DS_Store", "Thumbs.db", "desktop.ini", "~$*", "*.part", "*.crdownload"]

# --------------------------------------------------------------------------- what can be linked

_F = lambda key, label, **kw: {"key": key, "label": label, **kw}  # noqa: E731

PROVIDERS: list[dict] = [
    {"id": "drive", "label": "Google Drive", "kind": "rclone", "rtype": "drive", "auth": "oauth",
     "extra": ["scope=drive.file"], "path": "FileKeeper",
     "note": "A browser window opens so you can sign in to Google. FileKeeper can only see the files it uploads, "
             "not the rest of your Drive. Google may call the app \"rclone\" and mark it unverified: that is the "
             "upload engine FileKeeper uses. Choose Continue."},
    {"id": "onedrive", "label": "OneDrive (personal, work or school)", "short": "OneDrive", "kind": "rclone", "rtype": "onedrive",
     "auth": "oauth", "path": "FileKeeper",
     "note": "A browser window opens so you can sign in to Microsoft."},
    {"id": "dropbox", "label": "Dropbox", "kind": "rclone", "rtype": "dropbox", "auth": "oauth", "path": "FileKeeper",
     "note": "A browser window opens so you can sign in to Dropbox."},
    {"id": "box", "label": "Box", "kind": "rclone", "rtype": "box", "auth": "oauth", "path": "FileKeeper",
     "note": "A browser window opens so you can sign in to Box."},
    {"id": "pcloud", "label": "pCloud", "kind": "rclone", "rtype": "pcloud", "auth": "oauth", "path": "FileKeeper",
     "note": "A browser window opens so you can sign in to pCloud."},
    {"id": "mediafire", "label": "MediaFire", "kind": "mediafire", "auth": "fields", "path": "FileKeeper",
     "note": "MediaFire needs a free developer \"application\" so it knows who is uploading: sign in at mediafire.com, "
             "open Account Settings → Developers, create an application, then copy its Application ID (and API key) here. "
             "Your password goes only to mediafire.com. If you sign in with Google or Facebook, set a MediaFire "
             "password first.",
     "fields": [_F("email", "MediaFire email", required=True),
                _F("password", "MediaFire password", secret=True, required=True),
                _F("app_id", "Application ID", required=True),
                _F("api_key", "API key", secret=True, hint="Needed if your application is set to require one.")]},
    {"id": "mega", "label": "MEGA", "kind": "rclone", "rtype": "mega", "auth": "fields", "path": "FileKeeper",
     "note": "MEGA accounts with two-factor sign-in need a different method; use the command line "
             "(filekeeper add-upload --type mega).",
     "fields": [_F("user", "MEGA email", required=True), _F("pass", "Password", secret=True, required=True, obscure=True)]},
    {"id": "webdav", "label": "Nextcloud, ownCloud or other WebDAV", "short": "WebDAV", "kind": "rclone", "rtype": "webdav",
     "auth": "fields", "path": "FileKeeper",
     "note": "For Nextcloud the address looks like https://your-server/remote.php/dav/files/YOUR-USER/ . "
             "Use an app password if your server offers one.",
     "fields": [_F("url", "Server address", required=True, hint="https://…"),
                _F("vendor", "Server type", options=["nextcloud", "owncloud", "other"]),
                _F("user", "Username", required=True),
                _F("pass", "Password", secret=True, required=True, obscure=True)]},
    {"id": "sftp", "label": "SFTP (any server you can sign in to over SSH)", "short": "SFTP", "kind": "rclone", "rtype": "sftp",
     "auth": "fields", "path": "FileKeeper",
     "fields": [_F("host", "Server", required=True), _F("port", "Port", hint="Leave empty for 22."),
                _F("user", "Username", required=True),
                _F("pass", "Password", secret=True, required=True, obscure=True)]},
    {"id": "b2", "label": "Backblaze B2", "kind": "rclone", "rtype": "b2", "auth": "fields", "path": "",
     "path_hint": "bucket-name/FileKeeper (the bucket must already exist)", "path_required": True,
     "note": "Create an application key in your Backblaze account (App Keys) that can write to one bucket.",
     "fields": [_F("account", "Key ID (or account ID)", required=True),
                _F("key", "Application key", secret=True, required=True)]},
    {"id": "s3", "label": "Amazon S3 or S3-compatible (Wasabi, Cloudflare R2, MinIO…)", "short": "S3", "kind": "rclone", "rtype": "s3",
     "auth": "fields", "path": "", "path_hint": "bucket-name/FileKeeper (the bucket must already exist)",
     "path_required": True,
     "fields": [_F("provider", "Service", options=["AWS", "Cloudflare", "Wasabi", "Other"], required=True),
                _F("access_key_id", "Access key ID", required=True),
                _F("secret_access_key", "Secret access key", secret=True, required=True),
                _F("region", "Region", hint="For example us-east-1. Leave empty if unsure."),
                _F("endpoint", "Endpoint", hint="Not needed for AWS. For others, the service's S3 address.")]},
    {"id": "folder", "label": "A folder or drive on this computer", "short": "Folder", "kind": "folder", "auth": "folder", "path": "",
     "note": "Copies files to any folder: an external drive, a network share, or a folder that the iCloud Drive, "
             "OneDrive, Google Drive or Dropbox desktop app syncs for you."},
]
PROVIDER_BY_ID = {p["id"]: p for p in PROVIDERS}


def provider(provider_id: str) -> dict:
    found = PROVIDER_BY_ID.get(provider_id)
    if not found:
        raise BackupError(f"Unknown service {provider_id!r}")
    return found


# --------------------------------------------------------------------------- rclone remotes


def slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-") or "upload"


def list_remote_names(rclone: str) -> list[str]:
    out = subprocess.run(rclone_base(rclone) + ["listremotes"], capture_output=True, text=True, encoding="utf-8", errors="replace", check=False, **hidden())
    return [line.strip().rstrip(":") for line in out.stdout.splitlines() if line.strip()]


def delete_remote(rclone: str, remote: str) -> None:
    subprocess.run(rclone_base(rclone) + ["config", "delete", remote], capture_output=True, check=False, **hidden())


def connect_oauth(rclone: str, remote: str, rtype: str, extra: list[str],
                  on_url: Callable[[str], None] | None = None, timeout: int = OAUTH_TIMEOUT) -> None:
    """Sign in through the browser (rclone runs a tiny local page to receive the answer). Raises BackupError."""
    paths.ensure_private_dir(paths.config_dir())
    try:
        _browser_sign_in(rclone_base(rclone) + ["config", "create", remote, rtype] + extra, on_url, timeout)
    except BackupError:
        delete_remote(rclone, remote)
        raise


def _browser_sign_in(cmd: list[str], on_url: Callable[[str], None] | None, timeout: int) -> None:
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, text=True, encoding="utf-8", errors="replace",
                            **hidden())
    lines: list[str] = []
    announced = False

    def read() -> None:
        nonlocal announced
        assert proc.stdout
        for line in proc.stdout:
            lines.append(line.rstrip())
            match = re.search(r"https?://127\.0\.0\.1:\d+/auth\S*", line)
            if match and on_url and not announced:
                announced = True
                on_url(match.group(0))

    reader = threading.Thread(target=read, daemon=True)
    reader.start()
    try:
        proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        proc.kill()
        raise BackupError("The sign-in wasn't finished in time. Try again.") from None
    reader.join(5)
    if proc.returncode != 0:
        detail = " ".join(line for line in lines[-3:] if line) or f"exit code {proc.returncode}"
        raise BackupError(f"rclone could not finish signing in: {detail}")
    if paths.rclone_config_file().exists():
        os.chmod(paths.rclone_config_file(), 0o600)


def _obscure(rclone: str, password: str) -> str:
    out = subprocess.run([rclone, "obscure", "-"], input=password, capture_output=True, text=True, encoding="utf-8", errors="replace", check=False,
                         **hidden())
    if out.returncode != 0 or not out.stdout.strip():
        raise BackupError("rclone could not protect the password")
    return out.stdout.strip()


def write_remote(rclone: str, remote: str, rtype: str, values: dict[str, str], obscure_keys: set[str]) -> None:
    """Add a remote to FileKeeper's rclone.conf directly, so passwords never appear on a command line."""
    for key, value in values.items():
        if re.search(r"[\r\n]", value):
            raise BackupError(f"{key} can't contain a line break")
    lines = [f"[{remote}]", f"type = {rtype}"]
    for key, value in values.items():
        if value == "":
            continue
        lines.append(f"{key} = {_obscure(rclone, value) if key in obscure_keys else value}")
    conf = paths.rclone_config_file()
    paths.ensure_private_dir(conf.parent)
    existing = conf.read_text(encoding="utf-8") if conf.exists() else ""
    existing = re.sub(rf"(?ms)^\[{re.escape(remote)}\]\n.*?(?=^\[|\Z)", "", existing).rstrip("\n")
    conf.write_text((existing + "\n\n" if existing else "") + "\n".join(lines) + "\n", encoding="utf-8")
    os.chmod(conf, 0o600)


def friendly(detail: str) -> str:
    """Plain-language version of the usual rclone failures."""
    low = detail.lower()
    if any(s in low for s in ("401", "403 forbidden", "unauthorized", "authentication failed", "invalid_grant",
                              "access denied", "login failed", "bad credentials", "unable to authenticate")):
        return "The username or password (or key) was rejected."
    if any(s in low for s in ("no such host", "connection refused", "dial tcp", "i/o timeout", "network is unreachable",
                              "no route to host", "lookup ")):
        return "Couldn't reach the server. Check the address and your internet connection."
    if "bucket" in low and any(s in low for s in ("not found", "doesn't exist", "does not exist", "nosuchbucket")):
        return "That bucket doesn't exist. Create it first, then try again."
    if "certificate" in low:
        return "The server's security certificate isn't trusted."
    return detail


def test_remote(rclone: str, remote: str, path: str) -> None:
    """Make sure the destination can be written to (creates the folder if it's missing). Raises BackupError."""
    target = f"{remote}:{path}"
    cmd = rclone_base(rclone) + (["mkdir", target] if path else ["lsd", f"{remote}:"])
    try:
        out = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=180, check=False, **hidden())
    except subprocess.TimeoutExpired:
        raise BackupError("The service didn't answer in time.") from None
    if out.returncode != 0:
        detail = (out.stderr or out.stdout).strip().splitlines()
        line = detail[-1] if detail else "unknown error"
        nice = friendly(line)
        raise BackupError("Couldn't use that destination: " + (nice if nice != line else line.split(": ", 1)[-1][:200]))


# --------------------------------------------------------------------------- creating a destination


def unique_name(cfg: Config, wanted: str, rclone: str | None = None) -> str:
    taken = {u.name for u in cfg.uploads}
    remotes = set(list_remote_names(rclone)) if rclone else set()
    base = wanted.strip() or "upload"
    name, n = base, 2
    while name in taken or ("fk-" + slug(name)) in remotes:
        name, n = f"{base} {n}", n + 1
    return name


def clean_path(path: str, required: bool = False) -> str:
    path = (path or "").strip().replace("\\", "/").strip("/")
    if ".." in path.split("/"):
        raise BackupError("The folder name can't contain '..'")
    if required and not path:
        raise BackupError("Enter the bucket name (and optionally a folder), for example my-bucket/FileKeeper")
    return path


def create_target(cfg: Config, provider_id: str, values: dict[str, str], path: str = "", name: str | None = None,
                  include_existing: bool = True, on_url: Callable[[str], None] | None = None) -> UploadTarget:
    """Connect a new destination, test that it works, and save it in the settings file.

    Anything half-made is removed again if it doesn't work. Raises BackupError with a plain-language reason."""
    p = provider(provider_id)
    values = {k: (v or "").strip() for k, v in (values or {}).items()}
    for f in p.get("fields", []):
        if f.get("required") and not values.get(f["key"]):
            raise BackupError(f"{f['label']} is required")
    target = UploadTarget(name="", kind=p["kind"], provider=p["id"], service=p.get("short") or p["label"].split(" (")[0], path="",
                          only_new_since=0 if include_existing else time.time())
    rclone = None
    if p["kind"] == "rclone":
        rclone = find_rclone(cfg)
        if not rclone:
            raise BackupError("rclone is missing, so this service can't be used. Reinstall FileKeeper or install rclone.")
    default_name = re.sub(r"[^A-Za-z0-9 _.-]+", "", target.service).strip() or "Upload"
    target.name = unique_name(cfg, name or default_name, rclone)
    if not re.fullmatch(r"[A-Za-z0-9 _.-]+", target.name):
        raise BackupError("The name can only use letters, numbers, spaces, '-', '_' and '.'")

    if p["kind"] == "folder":
        folder = Path(values.get("folder") or path).expanduser()
        if not folder.is_absolute():
            raise BackupError("Enter the full folder path, for example D:\\Backups or /Volumes/Drive/Attachments")
        root = cfg.mail.root.expanduser().resolve()
        resolved = folder.resolve()
        if resolved == root or root in resolved.parents or resolved in root.parents:
            raise BackupError("That folder is the attachments folder itself (or inside it, or contains it). Choose a different one.")
        missing = volume_missing(folder)
        if missing:
            raise BackupError(f"{missing} isn't connected right now.")
        try:
            folder.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise BackupError(f"Can't create or use that folder: {exc.strerror or exc}") from None
        if not os.access(folder, os.W_OK):
            raise BackupError("FileKeeper isn't allowed to write to that folder.")
        target.path = str(folder)
    else:
        target.path = clean_path(path if path != "" else p.get("path", ""), required=bool(p.get("path_required")))

    if p["kind"] == "mediafire":
        from .mediafire import MediaFire, MediaFireError

        target.email, target.app_id = values["email"], values["app_id"]
        try:
            MediaFire(values["email"], values["password"], values["app_id"], values.get("api_key", "")).test(
                tuple(x for x in target.path.split("/") if x))
        except MediaFireError as exc:
            raise BackupError(f"MediaFire said: {exc}") from None
        secrets.set(target.secret_key, values["password"])
        if values.get("api_key"):
            secrets.set(target.api_key_secret, values["api_key"])
    elif p["kind"] == "rclone":
        assert rclone
        target.remote = "fk-" + slug(target.name)
        try:
            if p["auth"] == "oauth":
                connect_oauth(rclone, target.remote, p["rtype"], list(p.get("extra", [])), on_url)
            else:
                options = {k: v for k, v in values.items() if k in {f["key"] for f in p["fields"]}}
                obscure = {f["key"] for f in p["fields"] if f.get("obscure")}
                write_remote(rclone, target.remote, p["rtype"], options, obscure)
            test_remote(rclone, target.remote, target.path)
        except BackupError:
            delete_remote(rclone, target.remote)
            raise
    try:
        config.append_block(paths.config_file(), config.upload_block(target))
    except Exception:
        _forget_credentials(cfg, target, rclone)
        raise
    return target


def _forget_credentials(cfg: Config, target: UploadTarget, rclone: str | None) -> None:
    secrets.delete(target.secret_key)
    secrets.delete(target.api_key_secret)
    if target.kind == "rclone" and target.remote:
        rclone = rclone or find_rclone(cfg)
        if rclone:
            delete_remote(rclone, target.remote)


def reconnect_target(cfg: Config, target: UploadTarget, values: dict[str, str] | None = None,
                     on_url: Callable[[str], None] | None = None) -> None:
    """Sign in again (expired or changed password). Raises BackupError."""
    p = PROVIDER_BY_ID.get(target.provider)
    values = {k: (v or "").strip() for k, v in (values or {}).items()}
    if target.kind == "folder":
        return
    if target.kind == "mediafire":
        from .mediafire import MediaFire, MediaFireError

        password = values.get("password") or secrets.get(target.secret_key) or ""
        api_key = values.get("api_key") or secrets.get(target.api_key_secret) or ""
        try:
            MediaFire(target.email, password, target.app_id, api_key).test(tuple(x for x in target.path.split("/") if x))
        except MediaFireError as exc:
            raise BackupError(f"MediaFire said: {exc}") from None
        secrets.set(target.secret_key, password)
        if api_key:
            secrets.set(target.api_key_secret, api_key)
        return
    rclone = find_rclone(cfg)
    if not rclone:
        raise BackupError("rclone is missing.")
    if p and p.get("auth") == "fields":
        for f in p["fields"]:
            if f.get("required") and not values.get(f["key"]):
                raise BackupError(f"{f['label']} is required")
        options = {k: v for k, v in values.items() if k in {f["key"] for f in p["fields"]}}
        write_remote(rclone, target.remote, p["rtype"], options, {f["key"] for f in p["fields"] if f.get("obscure")})
    else:
        _browser_sign_in(rclone_base(rclone) + ["config", "reconnect", target.remote + ":"], on_url, OAUTH_TIMEOUT)
    test_remote(rclone, target.remote, target.path)


def remove_target(cfg: Config, name: str, state: State | None = None) -> bool:
    target = cfg.upload(name)
    if not target:
        return False
    config.remove_block(paths.config_file(), "[[upload]]", name)
    _forget_credentials(cfg, target, None)
    if state:
        state.forget_uploads(name)
    return True


# --------------------------------------------------------------------------- choosing what to send


def excluded_patterns(cfg: Config, target: UploadTarget) -> list[str]:
    return [f"/{cfg.safety.quarantine_folder}/**", "*.unsafe", f"/{SAFETY_LOG_NAME}", *ALWAYS_EXCLUDED, *target.exclude]


def is_excluded(rel: str, patterns: list[str]) -> bool:
    parts = rel.split("/")
    for pat in patterns:
        if pat.startswith("/"):
            anchored = pat[1:]
            if anchored.endswith("/**"):
                base = anchored[:-3]
                if rel == base or rel.startswith(base + "/"):
                    return True
            elif fnmatch.fnmatchcase(rel, anchored):
                return True
        elif "/" in pat:
            if fnmatch.fnmatchcase(rel, pat) or (pat.endswith("/**") and rel.startswith(pat[:-3] + "/")):
                return True
        elif any(fnmatch.fnmatchcase(part, pat) for part in parts):
            return True
    return False


def pending_files(cfg: Config, target: UploadTarget, state: State,
                  settle: float = RECENT_SECONDS) -> list[tuple[str, Path, int, int]]:
    """Files in the attachments folder that haven't been copied to this destination yet: (relpath, path, size, mtime_ns).

    Files changed within the last `settle` seconds are left for next time, in case something is still writing them.
    (A mail check passes 0: FileKeeper wrote those files itself and has finished.)"""
    root = cfg.mail.root.expanduser()
    if not root.is_dir():
        return []
    patterns = excluded_patterns(cfg, target)
    done = state.uploaded_map(target.name)
    cutoff = time.time() - settle
    found = []
    for folder, dirs, files in os.walk(root, followlinks=False):
        rel_folder = Path(folder).relative_to(root).as_posix()
        dirs[:] = sorted(d for d in dirs if not is_excluded(d if rel_folder == "." else f"{rel_folder}/{d}", patterns))
        for name in sorted(files):
            full = Path(folder) / name
            rel = name if rel_folder == "." else f"{rel_folder}/{name}"
            if is_excluded(rel, patterns) or full.is_symlink():
                continue
            try:
                st = full.stat()
            except OSError:
                continue
            if st.st_mtime > cutoff or (target.only_new_since and st.st_mtime < target.only_new_since):
                continue
            if done.get(rel) == (st.st_size, st.st_mtime_ns):
                continue
            found.append((rel, full, st.st_size, st.st_mtime_ns))
    return found


# --------------------------------------------------------------------------- running


@dataclass
class UploadResult:
    target: str
    status: str          # ok, partial, error, skipped
    detail: str = ""
    uploaded: int = 0
    failed: int = 0
    nbytes: int = 0
    extra: dict = field(default_factory=dict)


def _run_rclone(cfg: Config, target: UploadTarget, rclone: str, files: list, *, progress: bool) -> UploadResult:
    root = cfg.mail.root.expanduser()
    dest = f"{target.remote}:{target.path}"
    log_path = paths.ensure_private_dir(paths.log_dir()) / f"rclone-upload-{slug(target.name)}.log"
    if log_path.exists() and log_path.stat().st_size > 20_000_000:
        log_path.replace(log_path.with_suffix(".log.1"))
    offset = log_path.stat().st_size if log_path.exists() else 0
    with tempfile.NamedTemporaryFile("w", suffix=".txt", delete=False, encoding="utf-8", newline="\n") as listing:
        listing.write("\n".join(rel for rel, *_ in files) + "\n")
    cmd = rclone_base(rclone) + ["copy", str(root), dest, "--files-from-raw", listing.name,
                                 "--transfers", "4", "--checkers", "8", "--retries", "3", "--low-level-retries", "10",
                                 "--log-file", str(log_path), "--log-level", "INFO", "--stats", "1m",
                                 "--stats-log-level", "NOTICE"]
    if progress:
        cmd.append("--progress")
    try:
        proc = subprocess.run(cmd, check=False, stdout=None if progress else subprocess.DEVNULL,
                              stderr=None if progress else subprocess.PIPE, text=True, encoding="utf-8", errors="replace", **hidden())
    except OSError as exc:
        return UploadResult(target.name, "error", f"could not run rclone: {exc}", failed=len(files))
    finally:
        Path(listing.name).unlink(missing_ok=True)
    nbytes = sum(f[2] for f in files)
    if proc.returncode == 0:
        return UploadResult(target.name, "ok", uploaded=len(files), nbytes=nbytes, extra={"all": True})
    try:
        with open(log_path, encoding="utf-8", errors="replace") as fh:
            fh.seek(offset)
            new_log = fh.read()
    except OSError:
        new_log = ""
    tail = [ln for ln in new_log.splitlines() if "ERROR" in ln or "Failed" in ln][-3:]
    if not tail and proc.stderr:
        tail = proc.stderr.strip().splitlines()[-3:]
    detail = "; ".join(t.split(": ", 1)[-1] for t in tail) or f"rclone exited with code {proc.returncode}"
    if any(s in new_log for s in ("invalid_grant", "token expired", "AADSTS", "unauthenticated", "Token has been expired")):
        detail = f"the sign-in for {target.name} has expired. Reconnect it. ({detail})"
    return UploadResult(target.name, "error", detail, failed=len(files))


def _run_mediafire(cfg: Config, target: UploadTarget, files: list) -> tuple[UploadResult, list]:
    from .mediafire import MediaFire, MediaFireError

    password = secrets.get(target.secret_key)
    if not password:
        return UploadResult(target.name, "error", "the MediaFire password is missing. Reconnect this destination."), []
    client = MediaFire(target.email, password, target.app_id, secrets.get(target.api_key_secret) or "")
    base = tuple(x for x in target.path.split("/") if x)
    done: list = []
    errors: list[str] = []
    for rel, full, size, mtime in files:
        folder = base + tuple(x for x in rel.split("/")[:-1])
        try:
            client.upload(full, folder, name=rel.rsplit("/", 1)[-1])
            done.append((rel, size, mtime))
        except MediaFireError as exc:
            errors.append(f"{rel}: {exc}")
            if str(exc.code).lstrip("+-") in ("127", "109"):                 # sign-in problems: stop trying
                break
        except OSError as exc:
            errors.append(f"{rel}: {exc.strerror or exc}")
    failed = len(files) - len(done)
    status = "ok" if not failed else ("partial" if done else "error")
    detail = "; ".join(errors[:3]) + (f" (and {len(errors) - 3} more)" if len(errors) > 3 else "")
    return UploadResult(target.name, status, detail, uploaded=len(done), failed=failed,
                        nbytes=sum(s for _, s, _ in done)), done


def _run_folder(cfg: Config, target: UploadTarget, files: list) -> tuple[UploadResult, list]:
    """Copy into a folder. Nothing already there is overwritten: a clash gets a numbered name."""
    import shutil

    dest_root = Path(target.path)
    done, errors = [], []
    for rel, full, size, mtime in files:
        dest = dest_root / rel
        try:
            dest.parent.mkdir(parents=True, exist_ok=True)
            if dest.exists():
                same = dest.stat().st_size == size and dest.stat().st_mtime_ns == mtime
                if not same:
                    n = 1
                    while True:
                        candidate = dest.with_name(f"{dest.stem} ({n}){dest.suffix}")
                        if not candidate.exists():
                            dest = candidate
                            break
                        n += 1
                    shutil.copy2(full, dest)
            else:
                shutil.copy2(full, dest)
            done.append((rel, size, mtime))
        except OSError as exc:
            errors.append(f"{rel}: {exc.strerror or exc}")
            if exc.errno in (28, 30):                      # disk full / read-only: the rest would fail the same way
                break
    failed = len(files) - len(done)
    status = "ok" if not failed else ("partial" if done else "error")
    detail = "; ".join(errors[:3]) + (f" (and {len(errors) - 3} more)" if len(errors) > 3 else "")
    return UploadResult(target.name, status, detail, uploaded=len(done), failed=failed,
                        nbytes=sum(s for _, s, _ in done)), done


def run_target(cfg: Config, state: State, target: UploadTarget, rclone: str | None, *, dry_run: bool = False,
               progress: bool = False, settle: float = RECENT_SECONDS) -> UploadResult:
    if target.kind == "folder":
        missing = volume_missing(Path(target.path))
        if missing:
            return UploadResult(target.name, "skipped", f"{missing} isn't connected")
    files = pending_files(cfg, target, state, settle)
    if not files:
        return UploadResult(target.name, "ok", "nothing new")
    if dry_run:
        return UploadResult(target.name, "ok", "would upload", uploaded=len(files), nbytes=sum(f[2] for f in files))
    log.info("Uploading %d file(s) to %s", len(files), target.name)
    if target.kind in ("mediafire", "folder"):
        result, done = _run_mediafire(cfg, target, files) if target.kind == "mediafire" else _run_folder(cfg, target, files)
        if done:
            state.record_uploaded(target.name, done)
        return result
    if not rclone:
        return UploadResult(target.name, "error", "rclone is missing. Reinstall FileKeeper or install rclone.")
    result = _run_rclone(cfg, target, rclone, files, progress=progress)
    if result.status == "ok":
        state.record_uploaded(target.name, [(rel, size, mtime) for rel, _, size, mtime in files])
    return result


def run_uploads(cfg: Config, state: State, *, names: list[str] | None = None, scheduled: bool = False,
                dry_run: bool = False, progress: bool = False, settle: float = RECENT_SECONDS) -> list[UploadResult]:
    selected = [u for u in cfg.uploads if u.enabled and (not names or u.name in names)]
    if names:
        unknown = set(names) - {u.name for u in cfg.uploads}
        if unknown:
            raise SystemExit(f"Unknown upload destination(s): {', '.join(sorted(unknown))}")
    if not selected:
        return []
    rclone = find_rclone(cfg) if any(u.kind == "rclone" for u in selected) else None
    results = []
    for target in selected:
        run_id = None if dry_run else state.start_run("upload", target.name)
        try:
            result = run_target(cfg, state, target, rclone, dry_run=dry_run, progress=progress, settle=settle)
        except Exception as exc:  # noqa: BLE001 - one broken destination must not stop the others
            log.exception("upload to %s crashed", target.name)
            result = UploadResult(target.name, "error", str(exc))
        results.append(result)
        if run_id is not None:
            state.finish_run(run_id, result.status,
                             {"uploaded": result.uploaded, "failed": result.failed, "bytes": result.nbytes},
                             result.detail if result.status in ("error", "partial") else None)
        if result.status == "ok":
            log.info("%s: uploaded %d file(s)", target.name, result.uploaded) if result.uploaded else \
                log.info("%s: up to date", target.name)
        elif result.status == "skipped":
            log.info("%s: skipped (%s)", target.name, result.detail)
        else:
            log.error("%s: %s", target.name, result.detail)
            if cfg.notify_on_error and scheduled:
                notify("FileKeeper: upload problem", f"{target.name}: {result.detail}")
    return results


def summary_line(results: list[UploadResult]) -> str:
    parts = []
    for r in results:
        if r.status == "ok":
            parts.append(f"{r.target}: {r.uploaded} file(s) uploaded" if r.uploaded else f"{r.target}: up to date")
        elif r.status == "skipped":
            parts.append(f"{r.target}: skipped ({r.detail})")
        else:
            parts.append(f"{r.target}: {r.detail}")
    return "\n".join(parts)
