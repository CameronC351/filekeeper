from __future__ import annotations

import sys
from email.message import EmailMessage
from email.utils import format_datetime
from datetime import datetime, timezone
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))

PDF = b"%PDF-1.4\n" + b"0" * 4000 + b"\n%%EOF"
BIG_JPEG = b"\xff\xd8\xff\xe0" + b"1" * 400_000
LOGO_PNG = b"\x89PNG\r\n\x1a\n" + b"2" * 3000


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    """Every test gets its own config/state/log dirs and never touches the real keychain."""
    monkeypatch.setenv("FILEKEEPER_CONFIG_DIR", str(tmp_path / "config"))
    monkeypatch.setenv("FILEKEEPER_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("FILEKEEPER_LOG_DIR", str(tmp_path / "logs"))
    monkeypatch.setenv("FILEKEEPER_NO_KEYRING", "1")
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    import filekeeper.secrets as s

    monkeypatch.setattr(s, "_keyring_ok", None)
    yield tmp_path


def make_email(
    *,
    sender="Amazon.com <auto-confirm@amazon.com>",
    subject="Your order receipt",
    body="Thanks for your order.",
    html: str | None = None,
    attachments: list[tuple[str, bytes, str]] = (),
    inline_images: list[tuple[str, bytes, str]] = (),
    date: datetime | None = None,
    message_id: str | None = None,
) -> bytes:
    msg = EmailMessage()
    msg["From"] = sender
    msg["To"] = "me@example.com"
    msg["Subject"] = subject
    msg["Date"] = format_datetime(date or datetime(2026, 3, 14, 15, 9, tzinfo=timezone.utc))
    msg["Message-ID"] = message_id or f"<{abs(hash((subject, sender, body)))}@example.com>"
    msg.set_content(body)
    if html or inline_images:
        msg.add_alternative(html or f"<p>{body}</p>", subtype="html")
        html_part = msg.get_payload()[1]
        for name, data, cid in inline_images:
            html_part.add_related(data, maintype="image", subtype="png", cid=f"<{cid}>", filename=name)
    for name, data, ctype in attachments:
        maintype, subtype = ctype.split("/")
        msg.add_attachment(data, maintype=maintype, subtype=subtype, filename=name)
    return msg.as_bytes().replace(b"\r\n", b"\n").replace(b"\n", b"\r\n")


@pytest.fixture
def email_factory():
    return make_email


import sys as _sys

import pytest as _pytest

# Tests that need a Unix shell, the Mac's Mail folder or Unix permissions don't apply on Windows.
unix_only = _pytest.mark.skipif(_sys.platform == "win32", reason="needs a Unix shell program or Mac-only data")
mac_only = _pytest.mark.skipif(_sys.platform != "darwin", reason="Apple Mail exists only on a Mac")
