"""Filesystem checks shared by the mail saver and the backup runner."""

from __future__ import annotations

import os
import sys
import uuid
from pathlib import Path, PureWindowsPath

_MOUNT_ROOTS_LINUX = ("/media", "/run/media", "/mnt")


def _system_drive() -> str:
    return os.environ.get("SystemDrive", "C:").upper()


def volume_root(path: Path) -> Path | None:
    """The mount point an external-looking path depends on, if any."""
    if sys.platform == "win32":
        drive = PureWindowsPath(str(Path(path).expanduser())).drive
        if len(drive) == 2 and drive[1] == ":" and drive.upper() != _system_drive():
            return Path(drive + "\\")  # E:\
        return None  # C: and network shares: leave it to the normal write errors
    parts = Path(path).expanduser().parts
    if sys.platform == "darwin":
        if len(parts) >= 3 and parts[1] == "Volumes":
            return Path("/", "Volumes", parts[2])
        return None
    text = str(path)
    for root in _MOUNT_ROOTS_LINUX:
        if text == root or text.startswith(root + "/"):
            depth = len(Path(root).parts)
            # /media/<user>/<volume> and /run/media/<user>/<volume> have a user level
            extra = 2 if root in ("/media", "/run/media") else 1
            if len(parts) >= depth + extra:
                return Path(*parts[: depth + extra])
    return None


def volume_missing(path: Path) -> Path | None:
    """Return the missing drive's mount point when `path` lives on an unplugged drive.

    Writing to /Volumes/MyDrive while the drive is unplugged would silently
    create a folder on the internal disk, so every writer checks this first.
    """
    root = volume_root(path)
    if root is None:
        return None
    if sys.platform == "win32":
        return None if root.exists() else root
    # realpath: "/Volumes/Macintosh HD" is a symlink to "/", which ismount() rejects
    return None if os.path.ismount(os.path.realpath(root)) else root


def same_device(a: Path, b: Path) -> bool:
    return os.stat(a).st_dev == os.stat(b).st_dev


def external_drives() -> list[Path]:
    """Drives that look like plugged-in external storage (for the setup screens)."""
    if sys.platform == "win32":
        import ctypes

        system = _system_drive()
        found = []
        mask = ctypes.windll.kernel32.GetLogicalDrives()
        for i in range(26):
            letter = f"{chr(65 + i)}:"
            if not mask & (1 << i) or letter == system:
                continue
            kind = ctypes.windll.kernel32.GetDriveTypeW(letter + "\\")
            if kind in (2, 3):  # removable, or fixed (most external USB disks report "fixed")
                found.append(Path(letter + "\\"))
        return found
    home_dev = os.stat(Path.home()).st_dev
    roots: list[Path] = []
    if sys.platform == "darwin":
        roots = [p for p in Path("/Volumes").iterdir() if p.is_dir()] if Path("/Volumes").exists() else []
    else:
        import getpass

        for base in (Path("/media") / getpass.getuser(), Path("/run/media") / getpass.getuser(), Path("/mnt")):
            if base.is_dir():
                roots += [p for p in base.iterdir() if p.is_dir()]
    drives = []
    for p in roots:
        try:
            if os.path.ismount(p) and os.stat(p).st_dev != home_dev and os.stat(p).st_dev != os.stat("/").st_dev:
                drives.append(p)
        except OSError:
            continue
    return drives


def probe_writable(folder: Path) -> None:
    """Raise PermissionError/OSError if we cannot create files in `folder`."""
    probe = folder / f".filekeeper-probe-{uuid.uuid4().hex[:8]}"
    probe.write_bytes(b"ok")
    probe.unlink()
