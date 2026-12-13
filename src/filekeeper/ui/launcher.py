"""Opening FileKeeper's window.

Every Windows 11 PC has Microsoft Edge, and Edge, Chrome, Brave and Chromium can show a web page as an
app window (no tabs or address bar). That is what's used when one is installed; otherwise the page opens
in the default browser, which works just as well.
"""

from __future__ import annotations

import logging
import os
import shutil
import subprocess
import sys
import webbrowser
from pathlib import Path

from .. import paths

log = logging.getLogger("filekeeper")


def chromium_candidates() -> list[str]:
    if sys.platform == "win32":
        roots = [os.environ.get(v) for v in ("ProgramFiles(x86)", "ProgramFiles", "LOCALAPPDATA")]
        found = []
        for root in filter(None, roots):
            for rel in ("Microsoft/Edge/Application/msedge.exe", "Google/Chrome/Application/chrome.exe",
                        "BraveSoftware/Brave-Browser/Application/brave.exe"):
                found.append(str(Path(root) / rel))
        return found
    if sys.platform == "darwin":
        apps = ["Google Chrome", "Microsoft Edge", "Brave Browser", "Chromium"]
        return [f"/Applications/{a}.app/Contents/MacOS/{a}" for a in apps] + [
            str(Path.home() / f"Applications/{a}.app/Contents/MacOS/{a}") for a in apps]
    names = ("google-chrome", "google-chrome-stable", "microsoft-edge", "microsoft-edge-stable", "brave-browser",
             "chromium", "chromium-browser")
    return [p for p in (shutil.which(n) for n in names) if p]


def find_app_browser() -> str | None:
    return next((c for c in chromium_candidates() if Path(c).is_file()), None)


def open_window(url: str) -> None:
    browser = find_app_browser()
    if browser:
        profile = paths.ensure_private_dir(paths.data_dir() / "window-profile")  # keeps it separate from your browsing
        args = [browser, f"--app={url}", "--window-size=1120,800", f"--user-data-dir={profile}",
                "--no-first-run", "--no-default-browser-check", "--disable-extensions"]
        try:
            kwargs: dict = {"stdin": subprocess.DEVNULL, "stdout": subprocess.DEVNULL, "stderr": subprocess.DEVNULL}
            if sys.platform == "win32":
                kwargs["creationflags"] = 0x00000008 | 0x08000000  # detached, no console
            subprocess.Popen(args, **kwargs)
            return
        except OSError:
            log.warning("could not start %s; using the default browser", browser)
    webbrowser.open(url)
