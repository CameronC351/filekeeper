import email
import email.policy
from datetime import datetime, timezone
from email.message import EmailMessage
import tempfile
from pathlib import Path

from conftest import BIG_JPEG, LOGO_PNG, PDF

from filekeeper import config
from filekeeper.mail.message import maybe_has_attachments, parse_headers, parse_message
from filekeeper.mail.runner import skip_reason
from filekeeper.mail.sorting import (
    attachment_rule,
    clean_component,
    email_rule,
    render,
    target_path,
    template_vars,
    type_folder,
)


FK_ROOT = Path(tempfile.gettempdir()) / "fk-root"


def cfg_with(rules=()):
    return config.parse({"mail": {"root": str(FK_ROOT), "rules": list(rules)}})[0]


def test_extracts_attachments_and_flags_embedded_logo(email_factory):
    raw = email_factory(
        attachments=[("Invoice #42.pdf", PDF, "application/pdf"), ("photo.jpg", BIG_JPEG, "image/jpeg")],
        inline_images=[("logo.png", LOGO_PNG, "logo1")],
    )
    msg = parse_message(raw)
    assert msg.sender_email == "auto-confirm@amazon.com"
    assert msg.sender_name == "Amazon.com"
    assert msg.sender_domain == "amazon.com"
    assert msg.subject == "Your order receipt"
    assert msg.snippet.startswith("Thanks for your order")
    names = {a.filename: a for a in msg.attachments}
    assert set(names) == {"Invoice #42.pdf", "photo.jpg", "logo.png"}
    assert names["logo.png"].inline is True
    assert names["Invoice #42.pdf"].content == PDF

    cfg = cfg_with()
    assert skip_reason(names["logo.png"], cfg) == "small image (logo/icon)"
    assert skip_reason(names["photo.jpg"], cfg) is None
    assert skip_reason(names["Invoice #42.pdf"], cfg) is None


def test_unicode_rfc2231_filename_and_ignored_types(email_factory):
    raw = email_factory(attachments=[("Résumé – 2026.pdf", PDF, "application/pdf"),
                                     ("invite.ics", b"BEGIN:VCALENDAR", "text/calendar")])
    msg = parse_message(raw)
    names = [a.filename for a in msg.attachments]
    assert "Résumé – 2026.pdf" in names
    ics = next(a for a in msg.attachments if a.filename == "invite.ics")
    assert skip_reason(ics, cfg_with()) == "ignored type .ics"


def test_forwarded_message_attachments_are_found(email_factory):
    inner = email_factory(subject="inner", attachments=[("contract.pdf", PDF, "application/pdf")])
    outer = EmailMessage()
    outer["From"] = "friend@example.org"
    outer["Subject"] = "Fwd: inner"
    outer.set_content("see attached")
    outer.add_attachment(email.message_from_bytes(inner, policy=email.policy.default))
    msg = parse_message(outer.as_bytes())
    assert [a.filename for a in msg.attachments] == ["contract.pdf"]


def test_single_part_pdf_message_gets_a_name():
    m = EmailMessage()
    m["From"] = "scanner@office.example"
    m["Subject"] = "Scan"
    m.set_content(PDF, maintype="application", subtype="pdf")
    del m["Content-Disposition"]
    msg = parse_message(m.as_bytes())
    assert len(msg.attachments) == 1
    assert msg.attachments[0].filename.endswith(".pdf")


def test_garbage_does_not_crash():
    msg = parse_message(b"From: =?broken\r\nSubject: \xff\xfe\r\n\r\nbody")
    assert msg.attachments == []
    assert msg.date.tzinfo is not None


def test_header_prefilter():
    assert maybe_has_attachments("multipart/mixed; boundary=x")
    assert maybe_has_attachments("application/pdf")
    assert not maybe_has_attachments("multipart/alternative; boundary=x")
    assert not maybe_has_attachments("text/html; charset=utf-8")
    info = parse_headers(b"From: Chase <no-reply@alerts.chase.com>\r\nSubject: Statement\r\n"
                         b"Content-Type: multipart/alternative; boundary=x\r\n\r\n")
    assert (info.sender_email, info.subject, info.maybe_has_attachments) == (
        "no-reply@alerts.chase.com", "Statement", False)


def test_rules_first_match_wins_and_domain_matching(email_factory):
    cfg = cfg_with([
        {"from": ["newsletter.amazon.com"], "skip": True},
        {"from": ["amazon.com"], "extensions": [".pdf"], "folder": "Receipts/Amazon"},
        {"subject": "receipt", "folder": "Receipts"},
    ])
    msg = parse_message(email_factory(attachments=[("a.pdf", PDF, "application/pdf"),
                                                   ("b.jpg", BIG_JPEG, "image/jpeg")]))
    pdf, jpg = msg.attachments
    assert attachment_rule(cfg.mail.rules, "acct", msg, pdf).folder == "Receipts/Amazon"
    assert attachment_rule(cfg.mail.rules, "acct", msg, jpg).folder == "Receipts"

    news = parse_message(email_factory(sender="deals@newsletter.amazon.com",
                                       attachments=[("a.pdf", PDF, "application/pdf")]))
    assert attachment_rule(cfg.mail.rules, "acct", news, news.attachments[0]).skip

    other = parse_message(email_factory(sender="me@notamazon.com", subject="hi",
                                        attachments=[("a.pdf", PDF, "application/pdf")]))
    assert attachment_rule(cfg.mail.rules, "acct", other, other.attachments[0]) is None


def test_email_rules_and_skip_veto():
    cfg = cfg_with([
        {"from": ["promo.shop.com"], "skip": True},
        {"from": ["shop.com"], "save_email": True, "folder": "Receipts/Shop"},
        {"from": ["*@bank.example"], "accounts": ["work"], "save_email": True, "folder": "Bank"},
    ])
    rules = cfg.mail.rules
    assert email_rule(rules, "me", "orders@shop.com", "", "Your order").folder == "Receipts/Shop"
    assert email_rule(rules, "me", "x@promo.shop.com", "", "Sale!") is None
    assert email_rule(rules, "me", "x@bank.example", "", "Statement") is None  # wrong account
    assert email_rule(rules, "work", "x@bank.example", "", "Statement").folder == "Bank"


def test_paths_cannot_escape_root(email_factory):
    cfg = cfg_with()
    msg = parse_message(email_factory(subject="../../etc/passwd"))
    values = template_vars("acct", msg, "Receipts/Amazon", "../../evil:name?.pdf")
    path = target_path(cfg.mail, values)
    assert path == FK_ROOT / "Receipts/Amazon/2026/-..-evil-name-.pdf"
    cfg.mail.path_template = "{subject}/{filename}"
    assert target_path(cfg.mail, values).parts[-2] == "-..-etc-passwd"


def test_render_template_placeholders(email_factory):
    msg = parse_message(email_factory(date=datetime(2025, 12, 31, 23, 0, tzinfo=timezone.utc)))
    values = template_vars("gmail", msg, "Work", "Report.PDF")
    parts = render("{account}/{sender_domain}/{date} {stem}.{ext}", values)
    assert parts[0:2] == ["gmail", "amazon.com"]
    assert parts[2].endswith("Report.PDF")


def test_clean_component_edge_cases():
    assert clean_component("  ..  ") == "untitled"
    assert clean_component("CON.txt") == "_CON.txt"
    assert clean_component("a\x00b\tc") == "a b c"
    long = "x" * 300 + ".pdf"
    cleaned = clean_component(long)
    assert cleaned.endswith(".pdf") and len(cleaned.encode()) <= 200
    assert len(clean_component("é" * 200).encode()) <= 200


def test_type_folders(email_factory):
    msg = parse_message(email_factory(attachments=[
        ("a.PDF", PDF, "application/pdf"), ("b.xlsx", b"x" * 100, "application/vnd.ms-excel"),
        ("c.heic", BIG_JPEG, "image/heic"), ("d.weird", b"x", "application/octet-stream"),
    ]))
    assert [type_folder(a) for a in msg.attachments] == ["Documents", "Spreadsheets", "Images", "Other"]
