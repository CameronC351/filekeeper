"""Safety checks inside the real mail pipeline (real IMAP server, real saver, real state)."""

import csv
import os
import stat
import sys

import pytest
from conftest import PDF, make_email
from test_mail_end_to_end import RECENT, saved_files, server, setup  # noqa: F401 - fixtures

from filekeeper import config
from filekeeper.mail.message import parse_message
from filekeeper.mail.runner import MailRun, MailStats, run_mail
from filekeeper.state import State

pytest.importorskip("imap_server")

def _exe() -> bytes:
    data = bytearray(0x200)
    data[0:2] = b"MZ"
    data[0x3C:0x40] = (0x80).to_bytes(4, "little")   # offset of the "PE" header
    data[0x80:0x84] = b"PE\x00\x00"
    data[0x100:0x100 + 380] = b"EVIL-PAYLOAD-MARKER" * 20
    return bytes(data)


EXE = _exe()
XLSM = b"PK\x03\x04" + b"0" * 600
YEAR = RECENT.astimezone().year


def everything(root):
    return sorted(p.relative_to(root).as_posix() for p in root.rglob("*") if p.is_file())


def read_csv(path):
    with open(path, encoding="utf-8") as fh:
        return list(csv.DictReader(fh))


def test_dangerous_files_are_never_written(setup):
    cfg, _inbox, allmail = setup
    allmail.add(make_email(sender="friend@example.org", subject="Invoice", date=RECENT, attachments=[
        ("statement.pdf", PDF, "application/pdf"),
        ("invoice.pdf.exe", EXE, "application/octet-stream"),
        ("receipt.pdf", EXE, "application/pdf"),            # a program wearing a .pdf name
    ]))
    state = State()
    stats = run_mail(cfg, state, interactive=True)["gmail"]
    root = cfg.mail.root
    assert stats.error is None, stats.error
    assert (stats.files_saved, stats.blocked, stats.quarantined) == (1, 2, 0)
    assert saved_files(root) == [f"Documents/{YEAR}/statement.pdf"]
    assert not any(b"EVIL-PAYLOAD-MARKER" in p.read_bytes() for p in root.rglob("*") if p.is_file())

    rows = read_csv(root / "FileKeeper safety log.csv")
    assert {r["file"] for r in rows} == {"invoice.pdf.exe", "receipt.pdf"}
    assert {r["verdict"] for r in rows} == {"dangerous"} and {r["action"] for r in rows} == {"block"}
    assert "really a program" in next(r for r in rows if r["file"] == "receipt.pdf")["reasons"]
    assert state.unsafe_count() == {"block": 2}

    # scanning the same mail again reports nothing new and does not double-log
    stats = run_mail(cfg, state, interactive=True, rescan=True)["gmail"]
    assert (stats.files_saved, stats.blocked, stats.duplicates) == (0, 0, 1)
    assert len(read_csv(root / "FileKeeper safety log.csv")) == 2
    state.close()


def test_suspicious_files_are_held_then_released_by_trust(setup):
    cfg, _inbox, allmail = setup
    allmail.add(make_email(sender="friend@example.org", subject="Budget", date=RECENT,
                           attachments=[("budget.xlsm", XLSM, "application/vnd.ms-excel.sheet.macroEnabled.12")]))
    state = State()
    stats = run_mail(cfg, state, interactive=True)["gmail"]
    root = cfg.mail.root
    held = root / "_Quarantine" / str(YEAR) / "budget.xlsm.unsafe"
    assert (stats.files_saved, stats.quarantined, stats.blocked) == (0, 1, 0)
    assert saved_files(root) == [f"_Quarantine/{YEAR}/budget.xlsm.unsafe"]
    if sys.platform != "win32":      # Windows has no Unix permission bits; the user's profile ACLs protect it
        assert stat.S_IMODE(os.stat(held).st_mode) == 0o600
    assert read_csv(root / "FileKeeper safety log.csv")[0]["kept_as"] == f"_Quarantine/{YEAR}/budget.xlsm.unsafe"
    assert "FileKeeper index.csv" not in everything(root)           # held files are not listed as saved
    assert state.file_by_hash(__import__("hashlib").sha256(XLSM).hexdigest()) is None

    # the user decides to trust this sender and rescans: the file is now saved normally, not called a duplicate
    cfg.safety.trusted_senders = ["example.org"]
    stats = run_mail(cfg, state, interactive=True, rescan=True)["gmail"]
    assert (stats.files_saved, stats.duplicates, stats.quarantined) == (1, 0, 0)
    assert f"Spreadsheets/{YEAR}/budget.xlsm" in saved_files(root)
    state.close()


def test_policies_can_be_changed(setup):
    cfg, _inbox, allmail = setup
    allmail.add(make_email(sender="friend@example.org", subject="Stuff", date=RECENT, attachments=[
        ("tool.exe", EXE, "application/octet-stream"),
        ("budget.xlsm", XLSM, "application/vnd.ms-excel.sheet.macroEnabled.12"),
    ]))
    cfg.safety.on_dangerous, cfg.safety.on_suspicious = "quarantine", "block"
    state = State()
    stats = run_mail(cfg, state, interactive=True)["gmail"]
    assert (stats.quarantined, stats.blocked, stats.files_saved) == (1, 1, 0)
    assert saved_files(cfg.mail.root) == [f"_Quarantine/{YEAR}/tool.exe.unsafe"]
    state.close()


def test_safety_can_be_turned_off(setup):
    cfg, _inbox, allmail = setup
    allmail.add(make_email(sender="friend@example.org", subject="x", date=RECENT,
                           attachments=[("tool.exe", EXE, "application/octet-stream")]))
    cfg.safety.enabled = False
    state = State()
    stats = run_mail(cfg, state, interactive=True)["gmail"]
    assert (stats.files_saved, stats.blocked) == (1, 0)
    state.close()


def test_forged_sender_holds_everything(setup):
    cfg, _inbox, allmail = setup
    raw = make_email(sender="billing@bank.example", subject="Statement", date=RECENT,
                     attachments=[("statement.pdf", PDF, "application/pdf")])
    raw = b"Authentication-Results: mx.google.com; spf=fail smtp.mailfrom=evil.example; dkim=none; dmarc=fail\r\n" + raw
    allmail.add(raw)
    state = State()
    stats = run_mail(cfg, state, interactive=True)["gmail"]
    assert (stats.quarantined, stats.files_saved) == (1, 0)
    assert "forged" in read_csv(cfg.mail.root / "FileKeeper safety log.csv")[0]["reasons"]
    state.close()


def test_saved_copy_of_an_email_does_not_bring_back_a_blocked_file(setup):
    cfg, _inbox, allmail = setup
    allmail.add(make_email(sender="orders@shop.example", subject="Order 9", date=RECENT, body="Total $10", attachments=[
        ("receipt.pdf", PDF, "application/pdf"),
        ("update.exe", EXE, "application/octet-stream"),
    ]))
    state = State()
    stats = run_mail(cfg, state, interactive=True)["gmail"]
    root = cfg.mail.root
    eml = next(root.rglob("*.eml"))
    data = eml.read_bytes()
    assert b"EVIL-PAYLOAD-MARKER" not in data and b"TVqQ" not in data
    assert b"FileKeeper removed the attachment" in data and b"update.exe" in data
    assert b"%PDF" in data or b"JVBER" in data     # the harmless receipt is still in the saved email
    assert stats.blocked == 1 and stats.emails_saved == 1
    state.close()


def test_dry_run_reports_without_writing(setup):
    cfg, _inbox, allmail = setup
    allmail.add(make_email(sender="friend@example.org", subject="x", date=RECENT, attachments=[
        ("tool.exe", EXE, "application/octet-stream"),
        ("budget.xlsm", XLSM, "application/vnd.ms-excel.sheet.macroEnabled.12"),
    ]))
    state = State()
    stats = run_mail(cfg, state, dry_run=True, interactive=True)["gmail"]
    assert (stats.blocked, stats.quarantined) == (1, 1)
    assert "would be blocked" in stats.line(dry_run=True)
    assert not cfg.mail.root.exists()
    assert state.unsafe_count() == {}
    state.close()


class RecordingClassifier:
    active, calls = True, 0

    def __init__(self):
        self.seen = []

    def classify(self, msg, atts):
        self.seen += [a.filename for a in atts]
        return [None] * len(atts)


def test_unsafe_files_are_never_sent_to_the_ai_sorter(setup):
    cfg, *_ = setup
    state = State()
    run = MailRun(cfg, state, use_ai=False)
    run.classifier = RecordingClassifier()
    msg = parse_message(make_email(sender="friend@example.org", subject="x", date=RECENT, attachments=[
        ("notes.pdf", PDF, "application/pdf"), ("evil.exe", EXE, "application/octet-stream")]))
    stats = MailStats()
    run.process(cfg.mail.accounts[0], msg, stats)
    assert run.classifier.seen == ["notes.pdf"]
    assert stats.blocked == 1 and stats.files_saved == 1
    state.close()


def test_a_crashing_scanner_holds_files_instead_of_trusting_them(setup, monkeypatch):
    cfg, _inbox, allmail = setup
    allmail.add(make_email(sender="friend@example.org", subject="x", date=RECENT,
                           attachments=[("notes.pdf", PDF, "application/pdf")]))
    from filekeeper import safety

    def boom(self, *a, **k):
        raise RuntimeError("scanner bug")

    monkeypatch.setattr(safety.Scanner, "_check", boom)
    state = State()
    stats = run_mail(cfg, state, interactive=True)["gmail"]
    assert (stats.quarantined, stats.files_saved) == (1, 0)
    state.close()


def test_config_validation():
    for bad, text in [({"on_dangerous": "allow"}, "on_dangerous"), ({"on_suspicious": "maybe"}, "on_suspicious"),
                      ({"clamav": "yes"}, "clamav"), ({"quarantine_folder": "a/b"}, "quarantine_folder"),
                      ({"quarantine_folder": ".."}, "quarantine_folder")]:
        with pytest.raises(config.ConfigError, match=text):
            config.parse({"safety": bad})
    cfg, warnings = config.parse({"safety": {"trusted_senders": "irs.gov", "allow_extensions": ["command"],
                                             "bogus": 1}})
    assert cfg.safety.trusted_senders == ["irs.gov"] and cfg.safety.allow_extensions == [".command"]
    assert warnings == ["Unknown setting safety.bogus (ignored)"]
    default, _ = config.parse({})
    assert default.safety.enabled and default.safety.on_dangerous == "block"   # upgrading configs get protection
