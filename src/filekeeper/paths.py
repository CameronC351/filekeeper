"""Where FileKeeper keeps its config, state and logs.

Every location can be overridden with an environment variable, which is how
the tests (and anyone running several independent setups) isolate themselves.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

APP = "filekeeper"


def _from_env(var: str) -> Path | None:
    value = os.environ.get(var)
    return Path(value).expanduser() if value else None


def _xdg(var: str, fallback: str) -> Path:
    return _from_env(var) or (Path.home() / fallback)


def _windows(var: str, fallback: str) -> Path:
    """%APPDATA% (roams with the account) and %LOCALAPPDATA% (this PC only)."""
    return _from_env(var) or Path.home() / fallback


def config_dir() -> Path:
    if sys.platform == "win32":
        return _from_env("FILEKEEPER_CONFIG_DIR") or _windows("APPDATA", "AppData/Roaming") / "FileKeeper"
    return _from_env("FILEKEEPER_CONFIG_DIR") or _xdg("XDG_CONFIG_HOME", ".config") / APP


def data_dir() -> Path:
    if sys.platform == "win32":
        return _from_env("FILEKEEPER_DATA_DIR") or _windows("LOCALAPPDATA", "AppData/Local") / "FileKeeper" / "Data"
    return _from_env("FILEKEEPER_DATA_DIR") or _xdg("XDG_DATA_HOME", ".local/share") / APP


def log_dir() -> Path:
    override = _from_env("FILEKEEPER_LOG_DIR")
    if override:
        return override
    if sys.platform == "win32":
        return _windows("LOCALAPPDATA", "AppData/Local") / "FileKeeper" / "Logs"
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Logs" / APP
    return _xdg("XDG_STATE_HOME", ".local/state") / APP / "logs"


def config_file() -> Path:
    return config_dir() / "config.toml"


def rclone_config_file() -> Path:
    return config_dir() / "rclone.conf"


def secrets_fallback_file() -> Path:
    return config_dir() / "secrets.json"


def msal_cache_file(account: str) -> Path:
    return config_dir() / f"msal-{account}.json"


def state_db() -> Path:
    return data_dir() / "state.db"


def lock_file(task: str) -> Path:
    return data_dir() / f"{task}.lock"


def ensure_private_dir(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    try:
        path.chmod(0o700)
    except OSError:
        pass
    return path
