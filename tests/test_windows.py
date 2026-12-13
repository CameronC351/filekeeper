"""Windows behaviour that can be checked from any computer: paths, drive letters, Task Scheduler definitions."""

import subprocess
import tempfile
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest

from filekeeper import config, fsutil, paths, scheduler

NS = {"t": "http://schemas.microsoft.com/windows/2004/02/mit/task"}


def cfg(minutes=30, with_account=True):
    tmp = tempfile.gettempdir()
    accounts = [{"name": "mac", "provider": "folder", "path": tmp}] if with_account else []
    return config.parse({"mail": {"interval_minutes": minutes, "accounts": accounts},
                         "backup": [{"name": "OneDrive", "remote": "onedrive:",
                                     "destinations": [str(Path(tmp) / "x")]}]})[0]


def test_windows_locations(monkeypatch, tmp_path):
    monkeypatch.setattr(sys, "platform", "win32")
    for var in ("FILEKEEPER_CONFIG_DIR", "FILEKEEPER_DATA_DIR", "FILEKEEPER_LOG_DIR"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("APPDATA", str(tmp_path / "Roaming"))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "Local"))
    assert paths.config_dir() == tmp_path / "Roaming" / "FileKeeper"
    assert paths.data_dir() == tmp_path / "Local" / "FileKeeper" / "Data"
    assert paths.log_dir() == tmp_path / "Local" / "FileKeeper" / "Logs"
    assert paths.config_file().name == "config.toml"


def test_drive_letters(monkeypatch):
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setenv("SystemDrive", "C:")
    assert fsutil.volume_root(Path("Z:/Backups/x")) == Path("Z:\\")
    assert fsutil.volume_root(Path("z:/Backups")) == Path("z:\\")
    assert fsutil.volume_root(Path("C:/Users/me")) is None       # the system drive is never "an unplugged drive"
    assert fsutil.volume_root(Path("/home/me")) is None
    assert fsutil.volume_missing(Path("Z:/Backups")) == Path("Z:\\")   # no Z: here, so it reads as unplugged


def test_task_definition_is_valid_xml_and_runs_on_battery():
    program = ["C:\\Program Files\\FileKeeper\\FileKeeper.exe", "run", "mail", "--scheduled"]
    xml = scheduler.windows_task_xml("mail", cfg(minutes=45), program)
    root = ET.fromstring(xml.replace('encoding="UTF-16"', ""))
    t = lambda path: root.find(path, NS)  # noqa: E731
    assert t(".//t:Exec/t:Command").text == program[0]
    assert t(".//t:Exec/t:Arguments").text == "run mail --scheduled"
    assert t(".//t:Repetition/t:Interval").text == "PT45M"
    assert t(".//t:Settings/t:DisallowStartIfOnBatteries").text == "false"      # laptops must still check mail
    assert t(".//t:Settings/t:StopIfGoingOnBatteries").text == "false"
    assert t(".//t:Settings/t:StartWhenAvailable").text == "true"               # catch up after the PC was off
    assert t(".//t:Settings/t:MultipleInstancesPolicy").text == "IgnoreNew"
    assert t(".//t:Settings/t:Hidden").text == "true"
    assert t(".//t:Principal/t:RunLevel").text == "LeastPrivilege"              # never asks for admin
    assert t(".//t:LogonTrigger") is not None
    backup = ET.fromstring(scheduler.windows_task_xml("backup", cfg(), program).replace('encoding="UTF-16"', ""))
    assert backup.find(".//t:Repetition/t:Interval", NS).text == "PT60M"


def test_paths_with_spaces_and_symbols_are_quoted_and_escaped():
    program = ["C:\\Users\\A & B\\AppData\\Local\\Programs\\FileKeeper\\FileKeeper.exe", "run", "mail"]
    xml = scheduler.windows_task_xml("mail", cfg(), program)
    root = ET.fromstring(xml.replace('encoding="UTF-16"', ""))
    assert root.find(".//t:Exec/t:Command", NS).text == program[0]               # round-trips through XML escaping


def test_scheduling_calls_task_scheduler(monkeypatch):
    monkeypatch.setattr(sys, "platform", "win32")
    calls, written = [], {}

    def fake_run(cmd, **kw):
        calls.append(cmd)
        if "/Create" in cmd:
            written[cmd[cmd.index("/TN") + 1]] = Path(cmd[cmd.index("/XML") + 1]).read_bytes()
        out = "Status: Running\n" if "/Query" in cmd and "mail" in cmd[cmd.index("/TN") + 1] and "/FO" in cmd else ""
        return subprocess.CompletedProcess(cmd, 1 if ("/Query" in cmd and not calls_has_task(cmd)) else 0, out, "")

    installed = set()

    def calls_has_task(cmd):
        return cmd[cmd.index("/TN") + 1] in installed

    def tracking_run(cmd, **kw):
        result = fake_run(cmd, **kw)
        if "/Create" in cmd:
            installed.add(cmd[cmd.index("/TN") + 1])
        if "/Delete" in cmd:
            installed.discard(cmd[cmd.index("/TN") + 1])
        return result

    monkeypatch.setattr(scheduler.subprocess, "run", tracking_run)
    assert scheduler.supported() is None
    lines = scheduler.install(cfg())
    assert len(lines) == 2 and set(written) == {"FileKeeper\\mail", "FileKeeper\\backup"}
    assert written["FileKeeper\\mail"].startswith(b"\xff\xfe")                   # UTF-16 with a byte-order mark
    assert all(c[0] == "schtasks" for c in calls)
    assert scheduler.status()["mail"] == "running now"
    removed = scheduler.remove()
    assert len(removed) == 2 and not installed


def test_a_refused_task_is_reported(monkeypatch):
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(scheduler.subprocess, "run",
                        lambda cmd, **kw: subprocess.CompletedProcess(cmd, 1 if "/Create" in cmd else 0, "", "Access is denied."))
    with pytest.raises(RuntimeError, match="Access is denied"):
        scheduler.install(cfg())


def test_installed_app_schedules_itself(monkeypatch):
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", "/Applications/FileKeeper.app/Contents/MacOS/FileKeeper")
    assert scheduler._program("mail") == ["/Applications/FileKeeper.app/Contents/MacOS/FileKeeper", "run", "mail",
                                           "--scheduled"]


def test_no_console_window_flag_only_on_windows(monkeypatch):
    from filekeeper import runtime

    monkeypatch.setattr(sys, "platform", "linux")
    assert runtime.hidden() == {}
    monkeypatch.setattr(sys, "platform", "win32")
    assert runtime.hidden() == {"creationflags": 0x08000000}


def test_bundled_rclone_is_found_when_installed(monkeypatch, tmp_path):
    from filekeeper import backup

    (tmp_path / "bin").mkdir()
    exe = "rclone.exe" if sys.platform == "win32" else "rclone"
    (tmp_path / "bin" / exe).write_text("#!/bin/sh\n")
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "_MEIPASS", str(tmp_path), raising=False)
    monkeypatch.setattr(backup.shutil, "which", lambda name: None)
    assert backup.find_rclone() == str(tmp_path / "bin" / exe)


def test_thunderbird_profiles_are_found(monkeypatch, tmp_path):
    from filekeeper.mail.local import thunderbird_mail_dirs

    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setenv("APPDATA", str(tmp_path))
    profile = tmp_path / "Thunderbird" / "Profiles" / "abcd.default-release"
    (profile / "ImapMail" / "imap.gmail.com").mkdir(parents=True)
    (profile / "Mail" / "Local Folders").mkdir(parents=True)
    (profile / "extensions").mkdir()
    assert thunderbird_mail_dirs() == [profile / "ImapMail", profile / "Mail"]
