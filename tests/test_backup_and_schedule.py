"""Backup orchestration with a stand-in rclone, plus scheduler file generation."""

import os
import stat
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from filekeeper import backup, config, fsutil, scheduler
from filekeeper.state import State
from conftest import unix_only

FAKE_RCLONE = r"""#!/bin/sh
# Records its arguments; mimics rclone's log output and exit codes.
printf '%s\n' "$@" > "$FAKE_RCLONE_ARGS"
log=""
prev=""
for a in "$@"; do
  if [ "$prev" = "--log-file" ]; then log="$a"; fi
  prev="$a"
done
cat >> "$log" <<EOF
2026/10/09 03:00:00 INFO  : Documents/a.pdf: Copied (new)
2026/10/09 03:00:01 NOTICE:
Transferred:   	    1.000 MiB / 1.000 MiB, 100%, 1 MiB/s, ETA 0s
Errors:                 0
Checks:                12 / 12, 100%
Deleted:                2 (files), 0 (dirs)
Transferred:            3 / 3, 100%
Elapsed time:         1.2s
EOF
if [ -n "$FAKE_RCLONE_FAIL" ]; then
  echo "2026/10/09 03:00:02 ERROR : Attempt 3/3 failed with 1 errors and: couldn't fetch token: invalid_grant" >> "$log"
  exit 1
fi
exit 0
"""


@pytest.fixture
def rclone(tmp_path, monkeypatch):
    path = tmp_path / "bin" / "rclone"
    path.parent.mkdir()
    path.write_text(FAKE_RCLONE)
    path.chmod(path.stat().st_mode | stat.S_IEXEC)
    monkeypatch.setenv("FAKE_RCLONE_ARGS", str(tmp_path / "args.txt"))
    return str(path)


def job(dest: Path, **kw) -> config.BackupJob:
    return config.BackupJob(name="OneDrive", remote="onedrive:", destinations=[dest], require_external=False,
                            exclude=["/Personal Vault/**"], **kw)


def args(tmp_path) -> list[str]:
    return (tmp_path / "args.txt").read_text().splitlines()


@unix_only
def test_mirror_run_arguments_and_stats(tmp_path, rclone):
    dest = tmp_path / "drive"
    dest.mkdir()
    result = backup.run_destination(job(dest), dest, rclone, dry_run=False, progress=False)
    assert result.status == "ok", result.detail
    a = args(tmp_path)
    assert a[:4] == ["--config", str(Path(os.environ["FILEKEEPER_CONFIG_DIR"]) / "rclone.conf"), "sync", "onedrive:"]
    assert a[4] == str(dest / "OneDrive" / "Current")
    backup_dir = a[a.index("--backup-dir") + 1]
    assert backup_dir.startswith(str(dest / "OneDrive" / "Versions") + "/")
    datetime.strptime(Path(backup_dir).name, backup.VERSION_STAMP)
    assert a[a.index("--exclude") + 1] == "/Personal Vault/**"
    assert result.stats["transferred"] == "3" and result.stats["deleted"] == "2"
    assert (dest / "OneDrive" / "Current").is_dir()


@unix_only
def test_copy_mode_never_deletes(tmp_path, rclone):
    dest = tmp_path / "drive"
    dest.mkdir()
    backup.run_destination(job(dest, mode="copy", source_path="/Documents/"), dest, rclone,
                           dry_run=True, progress=False)
    a = args(tmp_path)
    assert a[2:4] == ["copy", "onedrive:Documents"]
    assert "--backup-dir" not in a and "--dry-run" in a


@unix_only
def test_expired_token_is_explained(tmp_path, rclone, monkeypatch):
    monkeypatch.setenv("FAKE_RCLONE_FAIL", "1")
    dest = tmp_path / "drive"
    dest.mkdir()
    result = backup.run_destination(job(dest), dest, rclone, dry_run=False, progress=False)
    assert result.status == "error"
    assert "filekeeper reconnect OneDrive" in result.detail


@unix_only
def test_refuses_internal_disk_and_missing_drive(tmp_path, rclone):
    dest = tmp_path / "drive"
    dest.mkdir()
    strict = job(dest)
    strict.require_external = True
    result = backup.run_destination(strict, dest, rclone, dry_run=False, progress=False)
    assert result.status == "skipped" and "same disk" in result.detail
    assert not (tmp_path / "args.txt").exists()  # rclone never ran

    gone = Path("/Volumes/FileKeeperTestDriveThatDoesNotExist/Backups") if sys.platform == "darwin" \
        else Path("/media/nobody/FileKeeperTestDrive/Backups")
    assert fsutil.volume_missing(gone) is not None
    result = backup.run_destination(job(gone), gone, rclone, dry_run=False, progress=False)
    assert result.status == "skipped" and "not connected" in result.detail
    assert not gone.parent.exists()


def test_prune_versions_only_touches_stamped_folders(tmp_path):
    versions = tmp_path / "Versions"
    now = datetime(2026, 10, 9, 12, 0)
    old = versions / (now - timedelta(days=120)).strftime(backup.VERSION_STAMP)
    new = versions / (now - timedelta(days=5)).strftime(backup.VERSION_STAMP)
    mine = versions / "keep me"
    for d in (old, new, mine):
        (d / "sub").mkdir(parents=True)
    assert backup.prune_versions(versions, 90, now=now) == 1
    assert not old.exists() and new.exists() and mine.exists()


@unix_only
def test_scheduled_runs_respect_interval(tmp_path, rclone):
    dest = tmp_path / "drive"
    dest.mkdir()
    cfg = config.Config(backups=[job(dest, interval_hours=24)], rclone_path=rclone, notify_on_error=False)
    state = State()
    first = backup.run_backups(cfg, state, scheduled=True)
    assert [r.status for r in first] == ["ok"]
    second = backup.run_backups(cfg, state, scheduled=True)
    assert [r.status for r in second] == ["not_due"]
    manual = backup.run_backups(cfg, state, scheduled=False)
    assert [r.status for r in manual] == ["ok"]
    # pretend the last success was yesterday
    state.db.execute("UPDATE runs SET started_at = ?", (time.time() - 25 * 3600,))
    state.db.commit()
    assert [r.status for r in backup.run_backups(cfg, state, scheduled=True)] == ["ok"]
    state.close()


def test_launchd_and_systemd_definitions(tmp_path):
    cfg, _ = config.parse({"mail": {"interval_minutes": 15}})
    mail = scheduler._launchd_plist("mail", cfg)
    assert mail["StartInterval"] == 900
    assert mail["ProgramArguments"][-4:] == ["filekeeper", "run", "mail", "--scheduled"]
    assert mail["EnvironmentVariables"]["FILEKEEPER_CONFIG_DIR"] == os.environ["FILEKEEPER_CONFIG_DIR"]
    nightly = scheduler._launchd_plist("backup", cfg)
    assert nightly["StartOnMount"] is True and nightly["StartInterval"] == 3600
    assert scheduler._quote_exec(["/a b/python", "-m"]) == '"/a b/python" -m'
