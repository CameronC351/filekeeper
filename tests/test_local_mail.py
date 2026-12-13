"""Reading mail already on the computer: Apple Mail (.emlx), Thunderbird/mbox, folders of .eml files.

The Apple Mail tree here is built from the layout the format documentation describes
(~/Library/Mail/V10/<account>/<Mailbox>.mbox/<store>/Data/…/Messages/N.emlx). It has not been
checked against a real Mail library; the code searches for .emlx files instead of depending on
the exact nesting for that reason.
"""

import hashlib
import os
import re
import sqlite3
from datetime import datetime, timedelta, timezone

import pytest
from conftest import PDF, mac_only, make_email
from test_wizard import answers  # noqa: F401 - fixture

from filekeeper import config, wizard
from filekeeper.mail.local import (LocalSource, apple_mail_accounts, apple_mail_root, iter_mbox, looks_like_mbox,
                                   read_emlx)
from filekeeper.mail.imap import SourceError
from filekeeper.mail.runner import run_mail
from filekeeper.state import State

RECENT = datetime.now(timezone.utc) - timedelta(days=2)
YEAR = RECENT.astimezone().year
PLIST = (b'\n<?xml version="1.0" encoding="UTF-8"?>\n<plist version="1.0"><dict><key>flags</key>'
         b'<integer>8590195713</integer></dict></plist>\n')
EXE = b"MZ" + b"\x00" * 58 + (0x80).to_bytes(4, "little") + b"\x00" * 64 + b"PE\x00\x00" + b"\x00" * 300


def emlx(raw: bytes) -> bytes:
    return f"{len(raw)}\n".encode() + raw + PLIST


def school(subject="Syllabus", name="syllabus.pdf", data=PDF, date=RECENT, sender="Teacher <t@school.edu>"):
    return make_email(sender=sender, subject=subject, date=date, attachments=[(name, data, "application/pdf")])


def tree_hash(root):
    h = hashlib.sha256()
    for p in sorted(root.rglob("*")):
        if p.is_file():
            h.update(str(p.relative_to(root)).encode() + p.read_bytes() + str(p.stat().st_mtime_ns).encode())
    return h.hexdigest()


class Mail:
    """A fake ~/Library/Mail/V10 under a temporary HOME."""

    def __init__(self, tmp_path, monkeypatch):
        self.home = tmp_path / "home"
        self.root = self.home / "Library" / "Mail" / "V10"
        self.root.mkdir(parents=True)
        (self.root / "MailData").mkdir()
        monkeypatch.setenv("HOME", str(self.home))
        self.n = 0

    def add(self, account, mailbox, raw, partial=False) -> os.PathLike:
        self.n += 1
        d = self.root / account / f"{mailbox}.mbox" / "STORE-UUID" / "Data" / "1" / "2" / "Messages"
        d.mkdir(parents=True, exist_ok=True)
        path = d / (f"{self.n}.partial.emlx" if partial else f"{self.n}.emlx")
        path.write_bytes(emlx(raw))
        return path


@pytest.fixture
def mail(tmp_path, monkeypatch):
    return Mail(tmp_path, monkeypatch)


def make_cfg(tmp_path, accounts, **mail_extra):
    cfg, warnings = config.parse({"mail": {
        "root": str(tmp_path / "Attachments"), "lookback_days": 30, "accounts": accounts,
        "rules": [{"from": ["school.edu"], "folder": "School"}], **mail_extra}})
    assert warnings == []
    return cfg


def saved(root):
    return sorted(p.relative_to(root).as_posix() for p in root.rglob("*") if p.is_file() and p.suffix != ".csv")


# --------------------------------------------------------------------------- Apple Mail


@mac_only
def test_apple_mail_end_to_end(tmp_path, mail):
    mail.add("AAAA-1111", "INBOX", school())
    mail.add("AAAA-1111", "INBOX", make_email(sender="friend@example.org", subject="just chatting"))
    mail.add("AAAA-1111", "INBOX", school(subject="Ancient", name="old.pdf", date=RECENT - timedelta(days=90)))
    mail.add("AAAA-1111", "INBOX", make_email(sender="x@example.org", subject="Update", date=RECENT,
                                              attachments=[("tool.exe", EXE, "application/octet-stream")]))
    mail.add("AAAA-1111", "Junk", school(subject="Spammy", name="junk.pdf", data=PDF + b"j"))
    mail.add("AAAA-1111", "Sent Messages", school(subject="Mine", name="sent.pdf", data=PDF + b"s"))
    mail.add("AAAA-1111", "Deleted Messages", school(subject="Gone", name="deleted.pdf", data=PDF + b"d"))
    mail.add("AAAA-1111", "Consent Forms", school(subject="Forms", name="forms.pdf", data=PDF + b"f"))
    mail.add("BBBB-2222", "INBOX", school(subject="Work thing", name="work.pdf", data=PDF + b"w"))
    attach_dir = mail.root / "AAAA-1111" / "INBOX.mbox" / "STORE-UUID" / "Data" / "1" / "2" / "Attachments" / "1" / "2"
    attach_dir.mkdir(parents=True)
    (attach_dir / "stray.pdf").write_bytes(PDF + b"stray")

    cfg = make_cfg(tmp_path, [{"name": "mac", "provider": "applemail"}])
    before = tree_hash(mail.root)
    state = State()
    stats = run_mail(cfg, state, interactive=True)["mac"]
    assert stats.error is None, stats.error
    assert saved(cfg.mail.root) == sorted([
        f"School/{YEAR}/syllabus.pdf", f"School/{YEAR}/work.pdf", f"School/{YEAR}/forms.pdf"])
    # chat (no attachment) and the old message are filtered before any rule sees them; Junk/Sent/Deleted aren't read;
    # a program is blocked rather than saved
    assert (stats.messages, stats.files_saved, stats.blocked) == (4, 3, 1)
    assert tree_hash(mail.root) == before   # the mail library was only read

    assert run_mail(cfg, state, interactive=True)["mac"].messages == 0   # nothing new
    mail.add("AAAA-1111", "INBOX", school(subject="Week 2", name="week2.pdf", data=PDF + b"2"))
    stats = run_mail(cfg, state, interactive=True)["mac"]
    assert (stats.messages, stats.files_saved) == (1, 1)
    state.close()


@mac_only
def test_apple_mail_one_account_and_folder_choices(tmp_path, mail):
    mail.add("AAAA-1111", "INBOX", school(name="a.pdf", data=PDF + b"a"))
    mail.add("BBBB-2222", "INBOX", school(name="b.pdf", data=PDF + b"b"))
    mail.add("BBBB-2222", "Work", school(name="c.pdf", data=PDF + b"c"))
    mail.add("BBBB-2222", "Sent Messages", school(name="d.pdf", data=PDF + b"d"))

    def run(account):
        state = State()
        try:
            run_mail(make_cfg(tmp_path, [{"name": "mac", "provider": "applemail", **account}]), state,
                     interactive=True, rescan=True)
            return {p.rsplit("/", 1)[1] for p in saved(tmp_path / "Attachments")}
        finally:
            state.close()
            import shutil
            shutil.rmtree(tmp_path / "Attachments", ignore_errors=True)

    assert run({"account_id": "BBBB-2222"}) == {"b.pdf", "c.pdf"}
    assert run({"folders": ["Work"]}) == {"c.pdf"}
    assert run({"folders": ["Sent Messages"]}) == {"d.pdf"}          # asking for it by name overrides the default skip
    assert run({"exclude_folders": ["Work"]}) == {"a.pdf", "b.pdf"}
    state = State()
    stats = run_mail(make_cfg(tmp_path, [{"name": "mac", "provider": "applemail", "account_id": "NOPE"}]), state,
                     interactive=True)["mac"]
    assert "no account folder" in stats.error
    state.close()


@mac_only
def test_partly_downloaded_messages_get_their_attachments_from_the_attachments_folder(tmp_path, mail):
    path = mail.add("AAAA-1111", "INBOX", make_email(sender="Teacher <t@school.edu>", subject="Report card", date=RECENT,
                                                     body="See attached"), partial=True)
    # Mail keeps a partial message's attachments beside it, in ../Attachments/<message id>/<part>/
    folder = path.parent.parent / "Attachments" / path.name.split(".")[0] / "2"
    folder.mkdir(parents=True)
    (folder / "report-card.pdf").write_bytes(PDF + b"card")
    state = State()
    cfg = make_cfg(tmp_path, [{"name": "mac", "provider": "applemail"}])
    stats = run_mail(cfg, state, interactive=True)["mac"]
    assert stats.files_saved == 1 and saved(cfg.mail.root) == [f"School/{YEAR}/report-card.pdf"]
    state.close()


@pytest.mark.skipif(not hasattr(os, "geteuid") or os.geteuid() == 0, reason="needs a normal (non-root) Unix user")
def test_blocked_mail_folder_gives_an_actionable_message(tmp_path, mail):
    mail.add("AAAA-1111", "INBOX", school())
    locked = mail.root / "AAAA-1111"
    cfg = make_cfg(tmp_path, [{"name": "mac", "provider": "applemail"}])
    state = State()
    locked.chmod(0)
    try:
        stats = run_mail(cfg, state, interactive=True)["mac"]
    finally:
        locked.chmod(0o755)
    assert str(locked) in stats.error and ("Full Disk Access" in stats.error or "Permission denied" in stats.error)
    state.close()


def test_no_apple_mail_at_all(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "empty"))
    with pytest.raises(SourceError, match="no mail stored"):
        apple_mail_root()
    cfg = make_cfg(tmp_path, [{"name": "mac", "provider": "applemail"}])
    state = State()
    assert "no mail stored" in run_mail(cfg, state, interactive=True)["mac"].error
    state.close()


@mac_only
def test_account_names_come_from_the_accounts_database(tmp_path, mail):
    mail.add("AAAA-1111", "INBOX", school())
    mail.add("CCCC-3333", "INBOX", school(name="z.pdf", data=PDF + b"z"))
    db = mail.home / "Library" / "Accounts"
    db.mkdir(parents=True)
    con = sqlite3.connect(db / "Accounts4.sqlite")
    con.execute("CREATE TABLE ZACCOUNT (ZIDENTIFIER TEXT, ZUSERNAME TEXT, ZACCOUNTDESCRIPTION TEXT)")
    con.execute("INSERT INTO ZACCOUNT VALUES ('aaaa-1111', 'me@icloud.com', 'iCloud')")
    con.commit()
    con.close()
    found = {a.id: a.label for a in apple_mail_accounts()}
    assert found == {"AAAA-1111": "iCloud — me@icloud.com", "CCCC-3333": "CCCC-3333"}   # unknown ids keep their folder name


def test_read_emlx_variants():
    raw = b"Subject: hi\r\n\r\nbody\r\n"
    assert read_emlx_bytes(emlx(raw)) == raw
    assert read_emlx_bytes(raw) == raw                       # no byte-count line: treated as a plain message
    assert read_emlx_bytes(b"12\n" + raw[:12] + b"IGNORED" + PLIST) == raw[:12]


def read_emlx_bytes(data, tmp=[0]):
    import tempfile
    from pathlib import Path

    with tempfile.TemporaryDirectory() as d:
        p = Path(d) / "1.emlx"
        p.write_bytes(data)
        return read_emlx(p)


# --------------------------------------------------------------------------- mbox / Thunderbird / folders


def mbox(*raws: bytes) -> bytes:
    out = b""
    for raw in raws:
        body = re.sub(rb"(?m)^(>*From )", rb">\1", raw.replace(b"\r\n", b"\n"))
        out += b"From - Mon Jan  5 10:00:00 2026\n" + body + b"\n\n"
    return out


def test_mbox_parsing_details(tmp_path):
    path = tmp_path / "INBOX"
    first = make_email(sender="a@school.edu", subject="one", date=RECENT, body="From the desk of the principal\nok")
    second = make_email(sender="b@school.edu", subject="two", date=RECENT, body="x\nFrom Bob to Alice 2026\n")
    path.write_bytes(mbox(first, second))
    got = [raw for _end, raw in iter_mbox(path)]
    assert len(got) == 2 and looks_like_mbox(path)
    assert b"From the desk of the principal" in got[0]
    assert b"\nFrom Bob to Alice 2026\n" in got[1]               # ">From" escaping removed
    ends = [end for end, _ in iter_mbox(path)]
    assert ends[-1] == path.stat().st_size
    assert [raw for _e, raw in iter_mbox(path, ends[0])] == [got[1]]   # resuming at an offset
    assert len(list(iter_mbox(path, 12345))) == 2                       # bad offset (file rewritten) → from the start
    assert not looks_like_mbox(tmp_path)


def test_thunderbird_style_folder(tmp_path):
    profile = tmp_path / "tb" / "ImapMail" / "imap.example.com"
    profile.mkdir(parents=True)
    inbox, trash = profile / "INBOX", profile / "Trash"
    inbox.write_bytes(mbox(school(name="one.pdf", data=PDF + b"1"), make_email(sender="f@example.org", subject="hi"),
                           school(subject="Old", name="old.pdf", data=PDF + b"o", date=RECENT - timedelta(days=90))))
    trash.write_bytes(mbox(school(name="trash.pdf", data=PDF + b"t")))
    (profile / "INBOX.msf").write_text("// <!-- mork -->")
    cfg = make_cfg(tmp_path, [{"name": "tb", "provider": "folder", "path": str(tmp_path / "tb")}])
    state = State()
    stats = run_mail(cfg, state, interactive=True)["tb"]
    assert stats.error is None, stats.error
    assert saved(cfg.mail.root) == [f"School/{YEAR}/one.pdf"] and stats.messages == 1

    # Thunderbird appends: only the new message is read
    with open(inbox, "ab") as fh:
        fh.write(mbox(school(subject="Week 2", name="two.pdf", data=PDF + b"2")))
    stats = run_mail(cfg, state, interactive=True)["tb"]
    assert (stats.messages, stats.files_saved) == (1, 1)
    assert run_mail(cfg, state, interactive=True)["tb"].messages == 0

    # "Compact folders" rewrites the file smaller: it is re-read, nothing is saved twice
    inbox.write_bytes(mbox(school(name="one.pdf", data=PDF + b"1")))
    stats = run_mail(cfg, state, interactive=True)["tb"]
    assert stats.files_saved == 0 and stats.duplicates == 1
    state.close()


def test_folder_of_eml_and_emlx_files_and_single_files(tmp_path):
    folder = tmp_path / "export" / "2026"
    folder.mkdir(parents=True)
    (folder / "a.eml").write_bytes(school(name="a.pdf", data=PDF + b"a"))
    (folder / "b.emlx").write_bytes(emlx(school(name="b.pdf", data=PDF + b"b")))
    (folder / "notes.txt").write_text("not mail")
    (folder / ".hidden.eml").write_bytes(school(name="h.pdf", data=PDF + b"h"))
    state = State()
    cfg = make_cfg(tmp_path, [{"name": "ex", "provider": "folder", "path": str(tmp_path / "export")}])
    assert run_mail(cfg, state, interactive=True)["ex"].files_saved == 2
    single = make_cfg(tmp_path, [{"name": "one", "provider": "folder", "path": str(folder / "a.eml")}])
    assert run_mail(single, state, interactive=True)["one"].messages == 1
    missing = make_cfg(tmp_path, [{"name": "gone", "provider": "folder", "path": str(tmp_path / "nope")}])
    assert "does not exist" in run_mail(missing, state, interactive=True)["gone"].error
    state.close()


def test_local_account_config():
    cfg, _ = config.parse({"mail": {"accounts": [{"name": "mac", "provider": "applemail"}]}})
    [a] = cfg.mail.accounts
    assert a.local and a.email == "" and a.folders == [] and a.label == "Apple Mail"
    with pytest.raises(config.ConfigError, match="path is required"):
        config.parse({"mail": {"accounts": [{"name": "x", "provider": "folder"}]}})
    with pytest.raises(config.ConfigError, match="email"):
        config.parse({"mail": {"accounts": [{"name": "x", "provider": "imap", "host": "h"}]}})
    block = config.account_block(a)
    assert 'provider = "applemail"' in block and "email =" not in block and "host" not in block


# --------------------------------------------------------------------------- setup wizard


@mac_only
def test_wizard_adds_apple_mail(tmp_path, mail, answers):  # noqa: F811
    mail.add("AAAA-1111", "INBOX", school())
    mail.add("BBBB-2222", "INBOX", school(name="b.pdf", data=PDF + b"b"))
    path = tmp_path / "config.toml"
    path.write_text(wizard.base_config(tmp_path / "Attachments", 30, 30), encoding="utf-8")
    cfg = config.parse(__import__("tomllib").loads(path.read_text()), path)[0]
    answers.extend(["7", "2", ""])   # Apple Mail → the second account in the list → default name
    account = wizard.add_account(cfg)
    assert not answers
    assert account.folders == [] and "folders =" not in config.account_block(account)
    assert (account.provider, account.account_id, account.name) == ("applemail", "AAAA-1111", "apple-mail")
    reloaded, warnings = config.load(path)
    assert warnings == [] and reloaded.mail.accounts[0].account_id == "AAAA-1111"


def test_wizard_adds_a_folder(tmp_path, answers):  # noqa: F811
    export = tmp_path / "export"
    export.mkdir()
    (export / "a.eml").write_bytes(school())
    path = tmp_path / "config.toml"
    path.write_text(wizard.base_config(tmp_path / "Attachments", 30, 30), encoding="utf-8")
    cfg = config.parse(__import__("tomllib").loads(path.read_text()), path)[0]
    answers.extend(["8", str(export), ""])
    account = wizard.add_account(cfg)
    assert account.folders == [] and "folders =" not in config.account_block(account)
    assert (account.provider, account.path) == ("folder", str(export))
    assert config.load(path)[0].mail.accounts[0].path == str(export)
