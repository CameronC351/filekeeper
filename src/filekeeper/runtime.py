"""Process-level helpers: logging, single-instance locks, desktop notifications."""

from __future__ import annotations

import contextlib
import logging
import logging.handlers
import os
import shutil
import subprocess
import sys

from . import paths

if sys.platform == "win32":
    import msvcrt
else:
    import fcntl

log = logging.getLogger("filekeeper")

CREATE_NO_WINDOW = 0x08000000


def hidden() -> dict:
    """subprocess options that keep a console window from flashing up when the app has no console of its own."""
    if sys.platform == "win32":
        return {"creationflags": CREATE_NO_WINDOW}
    return {}


def setup_logging(verbose: bool = False, scheduled: bool = False) -> None:
    root = logging.getLogger()
    root.setLevel(logging.DEBUG)
    for handler in list(root.handlers):
        root.removeHandler(handler)

    log_dir = paths.ensure_private_dir(paths.log_dir())
    file_handler = logging.handlers.RotatingFileHandler(
        log_dir / "filekeeper.log", maxBytes=5_000_000, backupCount=5, encoding="utf-8"
    )
    file_handler.setLevel(logging.DEBUG if verbose else logging.INFO)
    file_handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)-7s %(name)s: %(message)s"))
    root.addHandler(file_handler)

    # launchd/systemd already capture stdout into a file; don't log everything twice.
    if not scheduled:
        console = logging.StreamHandler(sys.stderr)
        console.setLevel(logging.DEBUG if verbose else logging.INFO)
        console.setFormatter(logging.Formatter("%(message)s"))
        root.addHandler(console)

    for noisy in ("anthropic", "httpx", "httpx2", "httpcore", "msal", "urllib3", "keyring"):
        logging.getLogger(noisy).setLevel(logging.WARNING)


class AlreadyRunning(Exception):
    pass


@contextlib.contextmanager
def single_instance(task: str):
    """Hold an exclusive lock so a slow run is never overlapped by the next one."""
    path = paths.lock_file(task)
    paths.ensure_private_dir(path.parent)
    fh = open(path, "a+")
    try:
        if not _try_lock(fh):
            raise AlreadyRunning(task)
        fh.seek(0)
        fh.truncate()
        fh.write(str(os.getpid()))
        fh.flush()
        yield
    finally:
        _unlock(fh)
        fh.close()


def _try_lock(fh) -> bool:
    if sys.platform == "win32":
        try:
            fh.seek(0)
            msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
            return True
        except OSError:
            return False
    try:
        fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return True
    except BlockingIOError:
        return False


def _unlock(fh) -> None:
    with contextlib.suppress(OSError):
        if sys.platform == "win32":
            fh.seek(0)
            msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            fcntl.flock(fh, fcntl.LOCK_UN)


def notify(title: str, message: str) -> None:
    """Best-effort desktop notification; never raises."""
    try:
        if sys.platform == "darwin":
            def esc(s: str) -> str:
                return s.replace("\\", "\\\\").replace('"', '\\"')

            script = f'display notification "{esc(message[:240])}" with title "{esc(title)}"'
            subprocess.run(["osascript", "-e", script], capture_output=True, timeout=10, check=False)
        elif sys.platform == "win32":
            _windows_toast(title, message[:240])
        elif shutil.which("notify-send"):
            subprocess.run(["notify-send", title, message[:240]], capture_output=True, timeout=10, check=False)
    except Exception:  # noqa: BLE001
        log.debug("notification failed", exc_info=True)


def _windows_toast(title: str, message: str) -> None:
    """A Windows 11 toast through PowerShell (no extra software needed)."""
    def esc(text: str) -> str:
        return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace("'", "''")

    script = (
        "[Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType = WindowsRuntime] | Out-Null;"
        "$x = [Windows.UI.Notifications.ToastNotificationManager]::GetTemplateContent("
        "[Windows.UI.Notifications.ToastTemplateType]::ToastText02);"
        f"$t = $x.GetElementsByTagName('text'); $t.Item(0).AppendChild($x.CreateTextNode('{esc(title)}')) | Out-Null;"
        f"$t.Item(1).AppendChild($x.CreateTextNode('{esc(message)}')) | Out-Null;"
        "[Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier("
        "'{1AC14E77-02E7-4E5D-B744-2EB1AE5198B7}\\WindowsPowerShell\\v1.0\\powershell.exe')"
        ".Show([Windows.UI.Notifications.ToastNotification]::new($x))"
    )
    subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", script],
                   capture_output=True, timeout=15, check=False, **hidden())


def describe_permission_error(path) -> str:
    """Explain the usual cause of EPERM on macOS: privacy (TCC) protection."""
    if sys.platform == "win32":
        return (f"Windows would not let FileKeeper use {path}. If Windows Security's \"Controlled folder access\" "
                "is on, allow FileKeeper.exe under Ransomware protection → Allow an app through Controlled folder "
                "access; otherwise check that the folder isn't read-only.")
    if sys.platform != "darwin":
        return f"Permission denied writing to {path}. Check the folder's permissions."
    exe = os.path.realpath(sys.executable)
    return (
        f"macOS blocked access to {path}. Background jobs need permission to use external drives and "
        f"the Documents/Desktop/Downloads folders. Open System Settings → Privacy & Security → "
        f"Full Disk Access, click +, press Cmd-Shift-G and add:\n    {exe}\n"
        f"(`filekeeper doctor --open-settings` opens that page.)"
    )
