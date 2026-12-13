"""Running FileKeeper in the background: launchd on macOS, systemd timers on Linux, Task Scheduler on Windows.

Two separate jobs so a long first OneDrive backup never holds up mail:
  mail    every N minutes
  backup  every hour, plus whenever a drive is plugged in (macOS); each backup
          only actually runs when its interval_hours has passed.
"""

from __future__ import annotations

import os
import plistlib
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from xml.sax.saxutils import escape

from . import paths
from .config import Config
from .runtime import hidden

LABEL_PREFIX = "com.filekeeper"
TASKS = ("mail", "backup")


def _program(task: str) -> list[str]:
    if getattr(sys, "frozen", False):  # the installed app is its own command line
        return [sys.executable, "run", task, "--scheduled"]
    exe = sys.executable
    if sys.platform == "win32":  # pythonw has no console window to flash up
        pythonw = Path(exe).with_name("pythonw.exe")
        exe = str(pythonw) if pythonw.exists() else exe
    return [exe, "-m", "filekeeper", "run", task, "--scheduled"]


def _path_env() -> str:
    extra = ["/opt/homebrew/bin", "/usr/local/bin", str(Path.home() / ".local/bin")]
    current = os.environ.get("PATH", "/usr/bin:/bin:/usr/sbin:/sbin").split(":")
    return ":".join(dict.fromkeys(extra + current))


# --------------------------------------------------------------------------- macOS


def _plist_path(task: str) -> Path:
    return Path.home() / "Library" / "LaunchAgents" / f"{LABEL_PREFIX}.{task}.plist"


def _launchd_plist(task: str, cfg: Config) -> dict:
    logs = paths.ensure_private_dir(paths.log_dir())
    plist = {
        "Label": f"{LABEL_PREFIX}.{task}",
        "ProgramArguments": _program(task),
        "RunAtLoad": True,
        "ProcessType": "Background",
        "Nice": 10,
        "StandardOutPath": str(logs / f"launchd-{task}.log"),
        "StandardErrorPath": str(logs / f"launchd-{task}.log"),
        "EnvironmentVariables": {"PATH": _path_env(), "PYTHONUNBUFFERED": "1"},
    }
    if task == "mail":
        plist["StartInterval"] = cfg.mail.interval_minutes * 60
    else:
        plist["StartInterval"] = 3600
        plist["StartOnMount"] = True
        plist["LowPriorityIO"] = True
    for var in ("FILEKEEPER_CONFIG_DIR", "FILEKEEPER_DATA_DIR", "FILEKEEPER_LOG_DIR"):
        if os.environ.get(var):
            plist["EnvironmentVariables"][var] = os.environ[var]
    return plist


def _launchctl(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["launchctl", *args], capture_output=True, text=True, encoding="utf-8", errors="replace", check=False)


def _install_launchd(cfg: Config, tasks: list[str]) -> list[str]:
    domain = f"gui/{os.getuid()}"
    done = []
    for task in tasks:
        path = _plist_path(task)
        path.parent.mkdir(parents=True, exist_ok=True)
        _launchctl("bootout", f"{domain}/{LABEL_PREFIX}.{task}")
        with open(path, "wb") as fh:
            plistlib.dump(_launchd_plist(task, cfg), fh)
        result = _launchctl("bootstrap", domain, str(path))
        if result.returncode != 0:
            raise RuntimeError(f"launchctl could not load {path.name}: {result.stderr.strip()}")
        done.append(f"{task}: {path}")
    return done


def _remove_launchd() -> list[str]:
    domain = f"gui/{os.getuid()}"
    removed = []
    for task in TASKS:
        path = _plist_path(task)
        _launchctl("bootout", f"{domain}/{LABEL_PREFIX}.{task}")
        if path.exists():
            path.unlink()
            removed.append(str(path))
    return removed


def _status_launchd() -> dict[str, str]:
    domain = f"gui/{os.getuid()}"
    out = {}
    for task in TASKS:
        if not _plist_path(task).exists():
            out[task] = "not installed"
            continue
        result = _launchctl("print", f"{domain}/{LABEL_PREFIX}.{task}")
        if result.returncode != 0:
            out[task] = "installed but not loaded (log out and in, or run `filekeeper schedule install`)"
        elif "state = running" in result.stdout:
            out[task] = "running now"
        else:
            out[task] = "scheduled"
    return out


def kick_launchd(task: str) -> bool:
    return _launchctl("kickstart", f"gui/{os.getuid()}/{LABEL_PREFIX}.{task}").returncode == 0


# --------------------------------------------------------------------------- Linux


def _unit_dir() -> Path:
    base = os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    return Path(base) / "systemd" / "user"


def _systemctl(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["systemctl", "--user", *args], capture_output=True, text=True, encoding="utf-8", errors="replace", check=False)


def _quote_exec(args: list[str]) -> str:
    return " ".join('"' + a.replace("\\", "\\\\").replace('"', '\\"') + '"' if " " in a else a for a in args)


def _install_systemd(cfg: Config, tasks: list[str]) -> list[str]:
    unit_dir = _unit_dir()
    unit_dir.mkdir(parents=True, exist_ok=True)
    env_lines = [f'Environment="PATH={_path_env()}"']
    for var in ("FILEKEEPER_CONFIG_DIR", "FILEKEEPER_DATA_DIR", "FILEKEEPER_LOG_DIR"):
        if os.environ.get(var):
            env_lines.append(f'Environment="{var}={os.environ[var]}"')
    done = []
    for task in tasks:
        name = f"filekeeper-{task}"
        service = (
            f"[Unit]\nDescription=FileKeeper {task}\n\n[Service]\nType=oneshot\n"
            + "\n".join(env_lines)
            + f"\nExecStart={_quote_exec(_program(task))}\nNice=10\n"
            + ("IOSchedulingClass=idle\n" if task == "backup" else "")
        )
        if task == "mail":
            timer_rule = f"OnBootSec=3min\nOnUnitActiveSec={cfg.mail.interval_minutes}min"
        else:
            timer_rule = "OnCalendar=hourly\nPersistent=true"
        timer = f"[Unit]\nDescription=FileKeeper {task} timer\n\n[Timer]\n{timer_rule}\n\n[Install]\nWantedBy=timers.target\n"
        (unit_dir / f"{name}.service").write_text(service)
        (unit_dir / f"{name}.timer").write_text(timer)
        done.append(f"{task}: {unit_dir / (name + '.timer')}")
    _systemctl("daemon-reload")
    for task in tasks:
        result = _systemctl("enable", "--now", f"filekeeper-{task}.timer")
        if result.returncode != 0:
            raise RuntimeError(f"systemctl could not enable filekeeper-{task}.timer: {result.stderr.strip()}")
    return done


def _remove_systemd() -> list[str]:
    removed = []
    for task in TASKS:
        _systemctl("disable", "--now", f"filekeeper-{task}.timer")
        for suffix in (".timer", ".service"):
            path = _unit_dir() / f"filekeeper-{task}{suffix}"
            if path.exists():
                path.unlink()
                removed.append(str(path))
    _systemctl("daemon-reload")
    return removed


def _status_systemd() -> dict[str, str]:
    out = {}
    for task in TASKS:
        if not (_unit_dir() / f"filekeeper-{task}.timer").exists():
            out[task] = "not installed"
            continue
        result = _systemctl("is-active", f"filekeeper-{task}.timer")
        out[task] = "scheduled" if result.stdout.strip() == "active" else f"installed ({result.stdout.strip()})"
    return out


# --------------------------------------------------------------------------- Windows (Task Scheduler)

WIN_FOLDER = "FileKeeper"


def _task_name(task: str) -> str:
    return f"{WIN_FOLDER}\\{task}"


def _schtasks(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["schtasks", *args], capture_output=True, text=True, encoding="utf-8", errors="replace", check=False, **hidden())


def _win_quote(arg: str) -> str:
    return f'"{arg}"' if (" " in arg or not arg) else arg


def windows_task_xml(task: str, cfg: Config, program: list[str] | None = None) -> str:
    """The task definition. XML (not schtasks flags) because only XML can say "also run on battery"."""
    program = program or _program(task)
    interval = cfg.mail.interval_minutes if task == "mail" else 60
    command = escape(program[0])
    arguments = escape(" ".join(_win_quote(a) for a in program[1:]))
    # A trigger at logon (to catch up after the PC was off) and a repeating one for the rest of the time.
    return f"""<?xml version="1.0" encoding="UTF-16"?>
<Task version="1.4" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">
  <RegistrationInfo>
    <Description>FileKeeper: {escape(task)}</Description>
  </RegistrationInfo>
  <Triggers>
    <LogonTrigger>
      <Enabled>true</Enabled>
      <Delay>PT2M</Delay>
    </LogonTrigger>
    <TimeTrigger>
      <StartBoundary>2026-01-01T00:00:00</StartBoundary>
      <Enabled>true</Enabled>
      <Repetition>
        <Interval>PT{interval}M</Interval>
        <StopAtDurationEnd>false</StopAtDurationEnd>
      </Repetition>
    </TimeTrigger>
  </Triggers>
  <Principals>
    <Principal id="Author">
      <LogonType>InteractiveToken</LogonType>
      <RunLevel>LeastPrivilege</RunLevel>
    </Principal>
  </Principals>
  <Settings>
    <MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>
    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>
    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>
    <StartWhenAvailable>true</StartWhenAvailable>
    <AllowHardTerminate>true</AllowHardTerminate>
    <ExecutionTimeLimit>PT12H</ExecutionTimeLimit>
    <Hidden>true</Hidden>
    <Enabled>true</Enabled>
  </Settings>
  <Actions Context="Author">
    <Exec>
      <Command>{command}</Command>
      <Arguments>{arguments}</Arguments>
    </Exec>
  </Actions>
</Task>
"""


def _install_windows(cfg: Config, tasks: list[str]) -> list[str]:
    done = []
    for task in tasks:
        xml = windows_task_xml(task, cfg)
        with tempfile.TemporaryDirectory(prefix="filekeeper-task-") as tmp:
            path = Path(tmp) / f"{task}.xml"
            path.write_text(xml, encoding="utf-16")  # schtasks wants UTF-16 with a BOM
            result = _schtasks("/Create", "/F", "/TN", _task_name(task), "/XML", str(path))
        if result.returncode != 0:
            raise RuntimeError(f"Task Scheduler refused the {task} task: {(result.stderr or result.stdout).strip()}")
        done.append(f"{task}: Task Scheduler → {_task_name(task)}")
    return done


def _remove_windows() -> list[str]:
    removed = []
    for task in TASKS:
        if _schtasks("/Query", "/TN", _task_name(task)).returncode == 0:
            _schtasks("/Delete", "/F", "/TN", _task_name(task))
            removed.append(f"Task Scheduler → {_task_name(task)}")
    return removed


def _status_windows() -> dict[str, str]:
    out = {}
    for task in TASKS:
        result = _schtasks("/Query", "/TN", _task_name(task), "/FO", "LIST")
        if result.returncode != 0:
            out[task] = "not installed"
        elif "running" in result.stdout.lower():
            out[task] = "running now"
        else:
            out[task] = "scheduled"
    return out


def kick_windows(task: str) -> bool:
    return _schtasks("/Run", "/TN", _task_name(task)).returncode == 0


# --------------------------------------------------------------------------- public


def supported() -> str | None:
    if sys.platform in ("darwin", "win32"):
        return None
    if sys.platform.startswith("linux") and shutil.which("systemctl"):
        return None
    return ("Automatic scheduling needs macOS or Linux with systemd. You can still run "
            "`filekeeper run all --scheduled` from cron or Task Scheduler.")


def install(cfg: Config) -> list[str]:
    tasks = [t for t in TASKS if (t == "mail" and cfg.mail.accounts) or (t == "backup" and cfg.backups)]
    remove()
    if not tasks:
        return []
    if sys.platform == "darwin":
        return _install_launchd(cfg, tasks)
    if sys.platform == "win32":
        return _install_windows(cfg, tasks)
    return _install_systemd(cfg, tasks)


def remove() -> list[str]:
    if sys.platform == "darwin":
        return _remove_launchd()
    if sys.platform == "win32":
        return _remove_windows()
    if shutil.which("systemctl"):
        return _remove_systemd()
    return []


def status() -> dict[str, str]:
    if sys.platform == "darwin":
        return _status_launchd()
    if sys.platform == "win32":
        return _status_windows()
    if shutil.which("systemctl"):
        return _status_systemd()
    return {t: "unsupported platform" for t in TASKS}
