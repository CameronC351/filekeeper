"""Updating FileKeeper from its GitHub Releases.

You publish an update by tagging a release (see RELEASING.md). Each computer then decides what to do:
  notify (default)  tell the person; they press Update when they want
  auto              download and install by itself, only when the window isn't open
  off               never look

Safety: only https addresses on GitHub's own hosts are used, only a *newer* version is ever offered, and the
download must match the SHA-256 checksum published with the release or nothing is installed. Updates can't be
installed over a copy that was set up from source (pip), or a portable copy; those just show the release page.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import platform
import re
import shutil
import subprocess
import sys
import tarfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable
from urllib.parse import urlparse

import requests

from . import __version__, paths
from .config import Config
from .runtime import notify
from .state import State

log = logging.getLogger("filekeeper.updater")

API = "https://api.github.com"
EXTRA_ALLOWED_HOSTS: set[str] = set()      # empty in real use; the tests point it at a local stand-in server
MAX_DOWNLOAD_MB = 600
SUMS_NAME = "SHA256SUMS.txt"
MAX_AUTO_FAILURES = 3


class UpdateError(Exception):
    pass


# --------------------------------------------------------------------------- versions


def parse_version(text: str) -> tuple:
    """'1.4.0' < '1.4.1-beta2' < '1.4.1'. Raises ValueError for anything else."""
    m = re.fullmatch(r"v?(\d+)\.(\d+)\.(\d+)(?:[-.]?([A-Za-z]+)\.?(\d*))?", (text or "").strip())
    if not m:
        raise ValueError(f"not a version: {text!r}")
    pre = (m.group(4) or "").lower()
    return (int(m.group(1)), int(m.group(2)), int(m.group(3)), 0 if pre else 1, pre, int(m.group(5) or 0))


def is_newer(candidate: str, current: str) -> bool:
    try:
        return parse_version(candidate) > parse_version(current)
    except ValueError:
        return False


# --------------------------------------------------------------------------- talking to GitHub


def _allowed(url: str) -> bool:
    parts = urlparse(url)
    host = (parts.hostname or "").lower()
    if host in EXTRA_ALLOWED_HOSTS:
        return True
    return parts.scheme == "https" and (host in ("api.github.com", "github.com") or host.endswith(".githubusercontent.com"))


def _get(url: str, *, stream: bool = False, timeout: int = 20) -> requests.Response:
    """GET, following redirects by hand so that every step stays on GitHub's own hosts."""
    for _ in range(6):
        if not _allowed(url):
            raise UpdateError("The update server sent FileKeeper somewhere it doesn't trust, so nothing was downloaded.")
        try:
            resp = requests.get(url, headers={"User-Agent": "FileKeeper-updater", "Accept": "application/vnd.github+json"},
                                allow_redirects=False, stream=stream, timeout=timeout)
        except requests.RequestException as exc:
            raise UpdateError(f"Couldn't reach the update server ({exc.__class__.__name__}). Check your internet connection.") from None
        if resp.is_redirect or resp.status_code in (301, 302, 303, 307, 308):
            url = requests.compat.urljoin(url, resp.headers.get("Location", ""))
            resp.close()
            continue
        return resp
    raise UpdateError("The update server redirected too many times.")


@dataclass
class Release:
    version: str
    tag: str
    notes: str = ""
    url: str = ""
    prerelease: bool = False
    assets: dict[str, str] = field(default_factory=dict)      # file name → download address

    def to_dict(self) -> dict:
        return {"version": self.version, "tag": self.tag, "notes": self.notes, "url": self.url,
                "prerelease": self.prerelease, "assets": self.assets}


def _release_from_api(data: dict) -> Release | None:
    tag = data.get("tag_name") or ""
    try:
        parse_version(tag)
    except ValueError:
        return None
    return Release(version=tag.lstrip("v"), tag=tag, notes=(data.get("body") or "")[:4000], url=data.get("html_url") or "",
                   prerelease=bool(data.get("prerelease")),
                   assets={a["name"]: a["browser_download_url"] for a in data.get("assets", []) if a.get("name")})


def fetch_latest(repo: str, channel: str = "stable") -> Release | None:
    """The newest release the channel allows, or None if the project has none yet."""
    if channel == "stable":
        resp = _get(f"{API}/repos/{repo}/releases/latest")
        if resp.status_code == 404:
            return None
        if resp.status_code != 200:
            raise UpdateError(f"The update server answered with an error ({resp.status_code}).")
        return _release_from_api(resp.json())
    resp = _get(f"{API}/repos/{repo}/releases?per_page=20")
    if resp.status_code != 200:
        raise UpdateError(f"The update server answered with an error ({resp.status_code}).")
    found = [r for d in resp.json() if not d.get("draft") and (r := _release_from_api(d))]
    return max(found, key=lambda r: parse_version(r.tag), default=None)


# --------------------------------------------------------------------------- what this computer needs


def _arch() -> str:
    return "arm64" if platform.machine().lower() in ("arm64", "aarch64") else "x64"


def asset_name(version: str) -> str:
    arch = _arch()
    if sys.platform == "win32":
        return f"FileKeeper-{version}-windows-{arch}-setup.exe"
    if sys.platform == "darwin":
        return f"FileKeeper-{version}-macos-{arch}.dmg"
    return f"FileKeeper-{version}-linux-{arch}.tar.gz"


def app_location() -> Path | None:
    exe = Path(sys.executable)
    if sys.platform == "darwin":
        for parent in exe.parents:
            if parent.suffix == ".app":
                return parent
    return exe.parent


def install_method() -> tuple[str | None, str]:
    """('installer'|'app'|'linux', '') when this copy can update itself, else (None, why not)."""
    if not getattr(sys, "frozen", False):
        return None, "This copy was set up from the source code (pip), so update it the same way: pip install --upgrade, or download the new version."
    if sys.platform == "win32":
        if (Path(sys.executable).parent / "unins000.exe").exists():
            return "installer", ""
        return None, "This is the portable copy. Download the new version and unzip it over this one."
    if sys.platform == "darwin":
        app = app_location()
        if app and app.suffix == ".app":
            return "app", ""
        return None, "FileKeeper isn't running from an app bundle."
    home_app = Path.home() / ".local" / "share" / "FileKeeper-app"
    if Path(sys.executable).parent.resolve() == home_app.resolve():
        return "linux", ""
    return None, "This copy wasn't installed with install.sh. Download the new version and run its install.sh."


# --------------------------------------------------------------------------- checking


def _info(cfg: Config, release: dict | None, state: State, error: str | None = None) -> dict:
    how, why = install_method()
    latest = (release or {}).get("version")
    available = bool(latest and is_newer(latest, __version__))
    return {
        "current": __version__, "latest": latest, "available": available,
        "notes": (release or {}).get("notes", ""), "url": (release or {}).get("url", ""),
        "prerelease": (release or {}).get("prerelease", False),
        "can_install": bool(how) and available and asset_name(latest or "") in (release or {}).get("assets", {}),
        "install_problem": None if how else why,
        "skipped": bool(latest and state.cursor("update:skip") == latest),
        "mode": cfg.updates.mode, "channel": cfg.updates.channel, "error": error,
        "checked_at": float(state.cursor("update:checked_at") or 0),
    }


def check(cfg: Config, state: State, force: bool = False, now: float | None = None) -> dict:
    """What's the newest version? Looks online at most every `check_hours` unless forced."""
    now = time.time() if now is None else now
    s = cfg.updates
    cached_raw = state.cursor("update:latest")
    cached = json.loads(cached_raw) if cached_raw else None
    last = float(state.cursor("update:checked_at") or 0)
    stale = cached_raw is None or now - last >= s.check_hours * 3600
    # a different channel or project than last time must not reuse the old answer
    if state.cursor("update:source") != f"{s.repo}|{s.channel}":
        stale, cached = True, None
    if (force or stale) and (s.mode != "off" or force):
        try:
            release = fetch_latest(s.repo, s.channel)
        except UpdateError as exc:
            return _info(cfg, cached, state, error=str(exc))
        cached = release.to_dict() if release else {}
        state.set_cursor("update:latest", json.dumps(cached))
        state.set_cursor("update:checked_at", str(now))
        state.set_cursor("update:source", f"{s.repo}|{s.channel}")
    return _info(cfg, cached or None, state)


def skip_version(state: State, version: str) -> None:
    state.set_cursor("update:skip", version)


# --------------------------------------------------------------------------- downloading


def _expected_hash(sums: str, name: str) -> str | None:
    for line in sums.splitlines():
        parts = line.strip().split(None, 1)
        if len(parts) == 2 and parts[1].lstrip("*").strip() == name and re.fullmatch(r"[0-9a-fA-F]{64}", parts[0]):
            return parts[0].lower()
    return None


def download(release: dict, progress: Callable[[int, int], None] | None = None) -> Path:
    """Download this computer's installer and check it against the release's checksums. Raises UpdateError."""
    name = asset_name(release["version"])
    assets = release.get("assets", {})
    if name not in assets:
        raise UpdateError(f"This release has no download for this computer ({name}).")
    if SUMS_NAME not in assets:
        raise UpdateError("This release has no checksum file, so FileKeeper won't install it.")
    sums = _get(assets[SUMS_NAME])
    if sums.status_code != 200:
        raise UpdateError("Couldn't download the release's checksum file.")
    expected = _expected_hash(sums.text, name)
    if not expected:
        raise UpdateError("The release's checksum file doesn't list this download, so FileKeeper won't install it.")

    folder = paths.ensure_private_dir(paths.data_dir() / "updates")
    for old in folder.iterdir():                       # earlier downloads
        shutil.rmtree(old, ignore_errors=True) if old.is_dir() else old.unlink(missing_ok=True)
    target = folder / name
    resp = _get(assets[name], stream=True, timeout=60)
    if resp.status_code != 200:
        raise UpdateError(f"The download failed ({resp.status_code}).")
    total = int(resp.headers.get("Content-Length") or 0)
    if total > MAX_DOWNLOAD_MB * 1024 * 1024:
        raise UpdateError("The download is much bigger than expected, so FileKeeper won't use it.")
    digest, got = hashlib.sha256(), 0
    try:
        with open(target, "wb") as fh:
            for chunk in resp.iter_content(1 << 20):
                got += len(chunk)
                if got > MAX_DOWNLOAD_MB * 1024 * 1024:
                    raise UpdateError("The download is much bigger than expected, so FileKeeper won't use it.")
                digest.update(chunk)
                fh.write(chunk)
                if progress:
                    progress(got, total)
    except (requests.RequestException, OSError) as exc:
        target.unlink(missing_ok=True)
        raise UpdateError(f"The download was interrupted ({exc.__class__.__name__}). Try again.") from None
    except UpdateError:
        target.unlink(missing_ok=True)
        raise
    if digest.hexdigest() != expected:
        target.unlink(missing_ok=True)
        raise UpdateError("The download is damaged or has been tampered with (its checksum doesn't match). Nothing was installed.")
    os.chmod(target, 0o700)
    return target


# --------------------------------------------------------------------------- installing


def _helper(body: str) -> Path:
    folder = paths.ensure_private_dir(paths.data_dir() / "updates")
    script = folder / "apply-update.sh"
    script.write_text("#!/bin/sh\n" + body, encoding="utf-8")
    script.chmod(0o700)
    return script


def _spawn_detached(cmd: list[str]) -> None:
    kwargs: dict = {"stdin": subprocess.DEVNULL, "stdout": subprocess.DEVNULL, "stderr": subprocess.DEVNULL,
                    "close_fds": True}
    if sys.platform == "win32":
        kwargs["creationflags"] = 0x00000008 | 0x00000200          # DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP
    else:
        kwargs["start_new_session"] = True
    subprocess.Popen(cmd, **kwargs)


def install(package: Path, how: str, relaunch: bool) -> str:
    """Hand the downloaded package to the system's installer. The caller must then let FileKeeper exit.

    Returns a sentence for the person. Raises UpdateError if it can't be started."""
    pid = os.getpid()
    try:
        if how == "installer":
            exe_dir = str(Path(sys.executable).parent).lower()
            all_users = exe_dir.startswith(os.environ.get("ProgramFiles", "\0").lower()) or \
                exe_dir.startswith(os.environ.get("ProgramFiles(x86)", "\0").lower())
            cmd = [str(package), "/SILENT", "/SUPPRESSMSGBOXES", "/NORESTART", "/CLOSEAPPLICATIONS",
                   "/ALLUSERS" if all_users else "/CURRENTUSER", f"/relaunch={'1' if relaunch else '0'}"]
            _spawn_detached(cmd)
            return "The update is installing. FileKeeper will close and reopen in a few seconds." if relaunch else \
                "The update is installing."
        if how == "app":
            app = app_location()
            if not app or not os.access(app.parent, os.W_OK):
                subprocess.run(["open", str(package)], check=False)
                raise UpdateError("FileKeeper can't replace itself where it is. The new version's disk image is open: "
                                  "drag FileKeeper onto Applications.")
            script = _helper(f'''PID={pid}; DMG="{package}"; TARGET="{app}"; RELAUNCH={1 if relaunch else 0}
n=0; while kill -0 $PID 2>/dev/null && [ $n -lt 120 ]; do sleep 0.5; n=$((n+1)); done
MP=$(mktemp -d /tmp/fk-update.XXXXXX)
hdiutil attach -nobrowse -readonly -mountpoint "$MP" "$DMG" >/dev/null 2>&1 || {{ open "$DMG"; exit 1; }}
rm -rf "$TARGET.new" "$TARGET.old"
if ditto "$MP/FileKeeper.app" "$TARGET.new" && mv "$TARGET" "$TARGET.old" && mv "$TARGET.new" "$TARGET"; then
  rm -rf "$TARGET.old"
else
  [ -d "$TARGET.old" ] && [ ! -d "$TARGET" ] && mv "$TARGET.old" "$TARGET"
  rm -rf "$TARGET.new"
fi
hdiutil detach "$MP" -quiet 2>/dev/null; rmdir "$MP" 2>/dev/null
[ "$RELAUNCH" = 1 ] && open "$TARGET"
exit 0
''')
            _spawn_detached(["/bin/sh", str(script)])
            return "The update is installing. FileKeeper will close and reopen in a few seconds." if relaunch else \
                "The update is installing."
        if how == "linux":
            stage = package.parent / "unpacked"
            shutil.rmtree(stage, ignore_errors=True)
            stage.mkdir()
            with tarfile.open(package, "r:gz") as tf:
                tf.extractall(stage, filter="data") if hasattr(tarfile, "data_filter") else tf.extractall(stage)
            installer = next(stage.glob("*/install.sh"), None)
            if not installer:
                raise UpdateError("The download doesn't contain an installer.")
            launch = f'"$HOME/.local/bin/filekeeper" gui >/dev/null 2>&1 &' if relaunch else ":"
            script = _helper(f'''PID={pid}
n=0; while kill -0 $PID 2>/dev/null && [ $n -lt 120 ]; do sleep 0.5; n=$((n+1)); done
cd "{installer.parent}" && ./install.sh >/dev/null 2>&1
{launch}
exit 0
''')
            _spawn_detached(["/bin/sh", str(script)])
            return "The update is installing. FileKeeper will close and reopen in a few seconds." if relaunch else \
                "The update is installing."
    except OSError as exc:
        raise UpdateError(f"Couldn't start the installer: {exc.strerror or exc}") from None
    raise UpdateError("This copy of FileKeeper can't update itself.")


def apply(cfg: Config, state: State, *, relaunch: bool, progress: Callable[[int, int], None] | None = None) -> str:
    """Check, download, verify and start the install. Raises UpdateError with a plain-language reason."""
    info = check(cfg, state, force=True)
    if info["error"]:
        raise UpdateError(info["error"])
    if not info["available"]:
        raise UpdateError(f"FileKeeper {info['current']} is the newest version.")
    how, why = install_method()
    if not how:
        raise UpdateError(why)
    cached = json.loads(state.cursor("update:latest") or "{}")
    if not is_newer(cached.get("version", ""), __version__):         # never install the same or an older version
        raise UpdateError("That isn't a newer version.")
    log.info("Downloading FileKeeper %s…", cached["version"])
    package = download(cached, progress)
    log.info("Installing FileKeeper %s", cached["version"])
    return install(package, how, relaunch)


# --------------------------------------------------------------------------- unattended (scheduled runs)


def background(cfg: Config, state: State, window_open: bool) -> str | None:
    """Called after a scheduled run: tell the person or (in auto mode) install. Returns a log line, if any."""
    if cfg.updates.mode == "off":
        return None
    info = check(cfg, state)
    latest = info["latest"]
    if not info["available"] or info["skipped"]:
        return None
    fails_key = f"update:fails:{latest}"
    if cfg.updates.mode == "auto" and info["can_install"] and not window_open and int(state.cursor(fails_key) or 0) < MAX_AUTO_FAILURES:
        try:
            apply(cfg, state, relaunch=False)
            return f"Updating to FileKeeper {latest}"
        except UpdateError as exc:
            state.set_cursor(fails_key, str(int(state.cursor(fails_key) or 0) + 1))
            log.warning("automatic update to %s failed: %s", latest, exc)
            return None
    if state.cursor("update:notified") != latest:
        state.set_cursor("update:notified", latest)
        notify("FileKeeper update available", f"Version {latest} is ready. Open FileKeeper and choose Update.")
        return f"Update available: {latest}"
    return None
