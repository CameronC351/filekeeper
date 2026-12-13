import tomllib
from pathlib import Path

import pytest

from filekeeper import config, paths
from filekeeper.config import BackupJob, ConfigError, MailAccount
from filekeeper.wizard import base_config, set_key


def write_base(tmp_path) -> Path:
    path = paths.config_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(base_config(tmp_path / "Attachments", 365, 30), encoding="utf-8")
    return path


def test_generated_config_parses_with_defaults(tmp_path):
    path = write_base(tmp_path)
    cfg, warnings = config.load()
    assert warnings == []
    assert cfg.mail.root == tmp_path / "Attachments"
    assert cfg.mail.lookback_days == 365
    assert cfg.ai.enabled is False
    assert [c.name for c in cfg.ai.categories][:2] == ["Receipts & Invoices", "Financial"]
    assert cfg.path == path


def test_appending_accounts_and_backups_after_other_tables(tmp_path):
    path = write_base(tmp_path)
    config.append_block(path, config.account_block(MailAccount(
        name="gmail-me", provider="imap", email="me@gmail.com", host="imap.gmail.com", folders=["@all"])))
    config.append_block(path, config.backup_block(BackupJob(
        name="OneDrive", remote="onedrive:", destinations=[Path("/Volumes/Backup/Backups")],
        exclude=["/Personal Vault/**"])))
    config.append_block(path, config.account_block(MailAccount(
        name="work", provider="outlook", email="me@contoso.com", client_id="1234abcd-0000-0000-0000-000000000000")))
    cfg, _ = config.load()
    assert [a.name for a in cfg.mail.accounts] == ["gmail-me", "work"]
    assert cfg.mail.accounts[0].username == "me@gmail.com"
    assert cfg.backups[0].source == "onedrive:"
    assert cfg.backups[0].exclude == ["/Personal Vault/**"]


def test_set_key_keeps_comments(tmp_path):
    path = write_base(tmp_path)
    set_key(path, "ai", "enabled", True)
    text = path.read_text()
    assert "enabled = true             # `filekeeper setup-ai`" in text
    assert config.load()[0].ai.enabled is True
    assert "path_template" in text  # rest of file untouched


def test_append_refuses_to_break_file(tmp_path):
    path = write_base(tmp_path)
    before = path.read_text()
    with pytest.raises(ConfigError):
        config.append_block(path, '[[backup]]\nname = "x"\nremote = "onedrive:"\ndestinations = ["relative/path"]\n')
    assert path.read_text() == before


@pytest.mark.parametrize("rule, message", [
    ({"folder": "X"}, "needs at least one condition"),
    ({"from": ["a.com"]}, "needs folder"),
    ({"subject": "(", "folder": "X"}, "not a valid pattern"),
    ({"extensions": ["pdf"], "folder": "X", "save_email": True}, "save_email rules"),
])
def test_rule_validation(rule, message):
    with pytest.raises(ConfigError, match=message):
        config.parse({"mail": {"rules": [rule]}})


def test_type_errors_name_the_setting():
    with pytest.raises(ConfigError, match=r"mail.lookback_days must be a whole number"):
        config.parse({"mail": {"lookback_days": "lots"}})
    with pytest.raises(ConfigError, match=r"mail.dedupe must be true or false"):
        config.parse({"mail": {"dedupe": 1}})


def test_unknown_keys_warn():
    _, warnings = config.parse({"mail": {"lookbak_days": 3}})
    assert warnings == ["Unknown setting mail.lookbak_days (ignored)"]


def test_extensions_are_normalised():
    cfg, _ = config.parse({"mail": {"ignore_extensions": ["ICS", ".P7S"],
                                    "rules": [{"extensions": ["PDF"], "folder": "Docs"}]}})
    assert cfg.mail.ignore_extensions == [".ics", ".p7s"]
    assert cfg.mail.rules[0].extensions == [".pdf"]


def test_toml_value_escaping_round_trips():
    tricky = 'C:\\path "quoted"\tand\nnewline'
    assert tomllib.loads(f"x = {config.toml_value(tricky)}")["x"] == tricky
