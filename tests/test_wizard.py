"""Drive `filekeeper setup` with scripted answers and check the config it writes."""

import stat
from collections import deque

import pytest

from filekeeper import config, paths, scheduler, secrets, wizard
from filekeeper.mail.imap import ImapSource
from conftest import unix_only

FAKE_RCLONE = r"""#!/bin/sh
conf=""; prev=""
for a in "$@"; do [ "$prev" = "--config" ] && conf="$a"; prev="$a"; done
case "$*" in
  *" config create "*) echo "[$5]" >> "$conf"; echo "type = $6" >> "$conf"; echo "$@" > "$conf.args" ;;
  *" listremotes"*) [ -f "$conf" ] && sed -n 's/^\[\(.*\)\]$/\1:/p' "$conf" ;;
  *" about "*) echo '{"used": 5368709120, "total": 1099511627776}' ;;
esac
exit 0
"""


@pytest.fixture
def answers(monkeypatch):
    queue: deque[str] = deque()

    def fake_input(prompt=""):
        if not queue:
            raise AssertionError(f"wizard asked an unexpected question: {prompt!r}")
        answer = queue.popleft()
        print(prompt + answer)
        return answer

    monkeypatch.setattr("builtins.input", fake_input)
    monkeypatch.setattr(wizard.getpass, "getpass", fake_input)
    return queue


@unix_only
def test_full_setup(tmp_path, answers, monkeypatch):
    rclone = tmp_path / "rclone"
    rclone.write_text(FAKE_RCLONE)
    rclone.chmod(rclone.stat().st_mode | stat.S_IEXEC)
    monkeypatch.setattr(wizard.backup, "find_rclone", lambda cfg=None: str(rclone))
    monkeypatch.setattr(ImapSource, "test", lambda self: ["[Gmail]/All Mail"])
    monkeypatch.setattr(wizard, "mounted_drives", lambda: [])
    installed = []
    monkeypatch.setattr(scheduler, "supported", lambda: None)
    monkeypatch.setattr(scheduler, "install", lambda cfg: installed.append(cfg) or ["mail: x", "backup: y"])
    dest = tmp_path / "BackupDrive"
    dest.mkdir()

    answers.extend([
        str(tmp_path / "Attachments"), "90", "20",           # step 1
        "y", "1", "Me@Gmail.com", "", "abcd efgh ijkl mnop",  # gmail account (default name)
        "n",                                                  # no more accounts
        "n",                                                  # no AI
        "y", "1", "y",                                        # OneDrive, ready
        "", "y",                                              # default name, everything
        str(dest), "y",                                       # destination on internal disk → confirm
        "n", "12", "y",                                       # no more destinations, 12h, mirror
        "n",                                                  # no more backups
        "y",                                                  # schedule
        "n",                                                  # no preview
    ])
    if wizard.sys.platform == "darwin":
        answers.insert(len(answers) - 1, "n")  # don't open System Settings
    assert wizard.setup() == 0
    assert not answers, f"unused answers: {list(answers)}"

    cfg, warnings = config.load()
    assert warnings == []
    assert cfg.mail.root == tmp_path / "Attachments"
    assert (cfg.mail.lookback_days, cfg.mail.interval_minutes) == (90, 20)
    [acct] = cfg.mail.accounts
    assert (acct.name, acct.email, acct.host, acct.folders) == ("gmail-me", "me@gmail.com", "imap.gmail.com", ["@all"])
    assert secrets.get("mail:gmail-me") == "abcdefghijklmnop"
    assert paths.secrets_fallback_file().stat().st_mode & 0o777 == 0o600
    [job] = cfg.backups
    assert (job.name, job.remote, job.destinations, job.interval_hours, job.mode) == (
        "OneDrive", "onedrive:", [dest], 12.0, "mirror")
    assert job.require_external is False
    assert job.exclude == ["/Personal Vault/**"]
    create_args = (paths.rclone_config_file().with_suffix(".conf.args")).read_text()
    assert "access_scopes=Files.Read Files.Read.All Sites.Read.All offline_access" in create_args
    assert installed
