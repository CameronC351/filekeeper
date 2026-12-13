"""Mail pipeline against a real IMAP server (in-memory, via Twisted)."""

import csv
import imaplib
import os
from datetime import datetime, timedelta, timezone

import pytest
from conftest import BIG_JPEG, LOGO_PNG, PDF, make_email

from filekeeper import config, secrets
from filekeeper.mail import imap as imap_mod
from filekeeper.mail.imap import decode_mutf7, encode_mutf7, parse_fetch, parse_list
from filekeeper.mail.runner import run_mail
from filekeeper.state import State

imap_server = pytest.importorskip("imap_server")

RECENT = datetime.now(timezone.utc) - timedelta(days=2)


@pytest.fixture
def server():
    srv = imap_server.Server()
    yield srv
    srv.stop()


@pytest.fixture
def setup(server, tmp_path, monkeypatch):
    inbox = server.mailbox("INBOX")
    allmail = server.mailbox("[Gmail]/All Mail", flags=["\\All", "\\HasNoChildren"], uidvalidity=7)
    server.mailbox("[Gmail]/Spam", flags=["\\Junk"])
    port = server.start()

    real_imap = imaplib.IMAP4
    monkeypatch.setattr(imap_mod.imaplib, "IMAP4_SSL",
                        lambda host, port_, ssl_context=None, timeout=None: real_imap("127.0.0.1", port))

    cfg, _ = config.parse({
        "mail": {
            "root": str(tmp_path / "Attachments"),
            "lookback_days": 30,
            "accounts": [{"name": "gmail", "email": "test@example.com", "host": "imap.example.com",
                          "folders": ["@all"]}],
            "rules": [
                {"from": ["shop.example"], "save_email": True, "folder": "Receipts/{sender_domain}"},
                {"from": ["school.edu"], "folder": "School"},
                {"from": ["spam.example"], "skip": True},
            ],
        }
    })
    secrets.set("mail:gmail", "secret")
    return cfg, inbox, allmail


def saved_files(root):
    return sorted(p.relative_to(root).as_posix() for p in root.rglob("*") if p.is_file() and p.suffix != ".csv")


def test_full_run_then_incremental(setup, tmp_path):
    cfg, _inbox, allmail = setup
    root = cfg.mail.root
    old = datetime.now(timezone.utc) - timedelta(days=90)
    allmail.add(make_email(subject="ancient", date=old, attachments=[("old.pdf", PDF, "application/pdf")]))
    allmail.add(make_email(sender="Teacher <t@school.edu>", subject="Syllabus", date=RECENT,
                           attachments=[("syllabus.pdf", PDF, "application/pdf")],
                           inline_images=[("logo.png", LOGO_PNG, "l1")]))
    allmail.add(make_email(sender="orders@shop.example", subject="Order 123 confirmed", date=RECENT,
                           body="Total $10"))
    allmail.add(make_email(sender="friend@example.org", subject="Trip photos", date=RECENT,
                           attachments=[("IMG_1.jpg", BIG_JPEG, "image/jpeg"), ("notes.docx", b"PK" + b"0" * 900,
                                        "application/vnd.openxmlformats-officedocument.wordprocessingml.document")]))
    allmail.add(make_email(sender="x@spam.example", subject="buy", date=RECENT,
                           attachments=[("ad.pdf", PDF + b"spam", "application/pdf")]))
    allmail.add(make_email(sender="friend@example.org", subject="plain text only", date=RECENT))

    state = State()
    results = run_mail(cfg, state, interactive=True)
    stats = results["gmail"]
    assert stats.error is None, stats.error
    year = RECENT.astimezone().year
    assert saved_files(root) == sorted([
        f"Documents/{year}/notes.docx",
        f"Images/{year}/IMG_1.jpg",
        f"Receipts/shop.example/{year}/{RECENT.astimezone():%Y-%m-%d} Order 123 confirmed.eml",
        f"School/{year}/syllabus.pdf",
    ])
    assert stats.files_saved == 3 and stats.emails_saved == 1
    assert stats.messages == 4  # "ancient" is outside lookback; the text-only email is never downloaded
    assert stats.skipped == 2  # embedded logo + the skip rule's ad.pdf

    # file times follow the email date and the index lists everything
    syllabus = root / f"School/{year}/syllabus.pdf"
    assert abs(os.path.getmtime(syllabus) - RECENT.timestamp()) < 2
    rows = list(csv.DictReader(open(root / "FileKeeper index.csv", encoding="utf-8")))
    assert {r["file"] for r in rows} >= {f"School/{year}/syllabus.pdf"}
    assert {r["sorted_by"] for r in rows} == {"rule", "type"}

    # never marks anything as read
    assert all("\\Seen" not in m.flags for m in allmail.messages)

    # incremental: only the new message is fetched; duplicate content is not saved twice
    allmail.add(make_email(sender="Teacher <t@school.edu>", subject="Syllabus again", date=RECENT,
                           attachments=[("syllabus-copy.pdf", PDF, "application/pdf")]))
    allmail.add(make_email(sender="Teacher <t@school.edu>", subject="Week 2", date=RECENT,
                           attachments=[("syllabus.pdf", PDF + b"v2", "application/pdf")]))
    stats = run_mail(cfg, state, interactive=True)["gmail"]
    assert stats.messages == 2
    assert stats.duplicates == 1
    assert f"School/{year}/syllabus (2).pdf" in saved_files(root)

    # nothing new → nothing fetched
    assert run_mail(cfg, state, interactive=True)["gmail"].messages == 0
    state.close()


def test_dry_run_changes_nothing(setup):
    cfg, _inbox, allmail = setup
    allmail.add(make_email(sender="t@school.edu", subject="x", date=RECENT,
                           attachments=[("a.pdf", PDF, "application/pdf")]))
    state = State()
    stats = run_mail(cfg, state, dry_run=True, interactive=True)["gmail"]
    assert stats.messages == 1 and stats.files_saved == 1  # counted as "would be saved"
    assert not cfg.mail.root.exists()
    assert state.folder_state("gmail", "[GMAIL]/ALL MAIL") == (None, 0)
    # a real run afterwards still sees the message
    assert run_mail(cfg, state, interactive=True)["gmail"].files_saved == 1
    state.close()


def test_uidvalidity_change_triggers_rescan_without_duplicates(setup):
    cfg, _inbox, allmail = setup
    allmail.add(make_email(sender="t@school.edu", subject="x", date=RECENT,
                           attachments=[("a.pdf", PDF, "application/pdf")]))
    state = State()
    run_mail(cfg, state, interactive=True)
    allmail.uidvalidity = 99
    stats = run_mail(cfg, state, interactive=True)["gmail"]
    assert stats.messages == 1 and stats.files_saved == 0 and stats.duplicates == 1
    state.close()


def test_bad_password_is_reported(setup):
    cfg, *_ = setup
    secrets.set("mail:gmail", "wrong")
    state = State()
    stats = run_mail(cfg, state, interactive=True)["gmail"]
    assert "rejected the login" in stats.error
    assert state.last_run("mail", "gmail").status == "auth_error"
    state.close()


def test_download_budget_stops_and_resumes(setup):
    cfg, _inbox, allmail = setup
    for i in range(3):
        allmail.add(make_email(sender="t@school.edu", subject=f"s{i}", date=RECENT,
                               attachments=[(f"f{i}.pdf", PDF + bytes([i]), "application/pdf")]))
    cfg.mail.max_download_mb_per_run = 0.000001  # stop after the first message
    state = State()
    first = run_mail(cfg, state, interactive=True)["gmail"]
    assert first.messages == 1 and first.stopped_early
    cfg.mail.max_download_mb_per_run = 0
    second = run_mail(cfg, state, interactive=True)["gmail"]
    assert second.messages == 2 and second.files_saved == 2
    state.close()


def test_protocol_helpers():
    for name in ["INBOX", "Entwürfe", "Sent & Archived", "日本語/メール"]:
        assert decode_mutf7(encode_mutf7(name)) == name
    assert encode_mutf7("Entwürfe") == "Entw&APw-rfe"
    folders = parse_list([
        b'(\\HasNoChildren \\All) "/" "[Gmail]/All Mail"',
        b'(\\HasNoChildren) "/" INBOX',
        (b'(\\HasNoChildren) "/" {10}', b'Quote"Name'),
        b'(\\Noselect \\HasChildren) "/" "[Gmail]"',
        None,
    ])
    assert [(f.name, sorted(f.flags)) for f in folders] == [
        ("[Gmail]/All Mail", ["\\all", "\\hasnochildren"]),
        ("INBOX", ["\\hasnochildren"]),
        ('Quote"Name', ["\\hasnochildren"]),
        ("[Gmail]", ["\\haschildren", "\\noselect"]),
    ]
    # UID after the literal (some servers) and before it (Gmail)
    data = [(b"1 (BODY[HEADER] {5}", b"hello"), b" UID 42 RFC822.SIZE 900)",
            (b"2 (UID 43 RFC822.SIZE 10 BODY[HEADER] {3}", b"bye"), b")"]
    assert parse_fetch(data) == [(42, 900, b"hello"), (43, 10, b"bye")]
