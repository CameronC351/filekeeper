"""Turning raw RFC 822 bytes into the facts the sorter needs."""

from __future__ import annotations

import email
import email.policy
import email.utils
import hashlib
import html
import mimetypes
import re
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import datetime, timezone
from email.message import EmailMessage, Message
from functools import cached_property
from pathlib import PurePath

SNIPPET_CHARS = 600


@dataclass
class Attachment:
    filename: str
    content: bytes
    content_type: str
    inline: bool = False

    @property
    def size(self) -> int:
        return len(self.content)

    @property
    def ext(self) -> str:
        return PurePath(self.filename).suffix.lower()

    @property
    def is_image(self) -> bool:
        return self.content_type.startswith("image/")

    @cached_property
    def sha256(self) -> str:
        return hashlib.sha256(self.content).hexdigest()


@dataclass
class ParsedMessage:
    raw: bytes
    message_id: str
    subject: str
    sender_name: str
    sender_email: str
    date: datetime
    snippet: str
    attachments: list[Attachment] = field(default_factory=list)
    auth_results: list[str] = field(default_factory=list)  # what the receiving server said about SPF/DKIM/DMARC

    @property
    def sender_domain(self) -> str:
        return self.sender_email.rpartition("@")[2].lower()


@dataclass
class HeaderInfo:
    """The cheap-to-fetch headers used to decide whether to download a message."""

    sender_name: str
    sender_email: str
    subject: str
    maybe_has_attachments: bool


def _header(msg: Message, name: str) -> str:
    try:
        value = msg.get(name)
    except Exception:  # noqa: BLE001 - malformed headers raise on access under policy.default
        value = None
    if value is None:
        return ""
    return re.sub(r"\s+", " ", str(value)).strip()


def _sender(msg: Message) -> tuple[str, str]:
    try:
        header = msg.get("From")
        addresses = getattr(header, "addresses", None)
        if addresses:
            return addresses[0].display_name or "", (addresses[0].addr_spec or "").lower()
        raw = str(header or "")
    except Exception:  # noqa: BLE001 - unparseable From header
        return "", ""
    name, addr = email.utils.parseaddr(raw)
    return name, addr.lower()


def _date(msg: Message) -> datetime:
    value = _header(msg, "Date")
    try:
        parsed = email.utils.parsedate_to_datetime(value)
    except (TypeError, ValueError, IndexError):
        parsed = None
    if parsed is None:
        return datetime.now(timezone.utc)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def maybe_has_attachments(content_type: str) -> bool:
    """Guess from the top-level Content-Type alone (used before downloading)."""
    ctype = (content_type or "text/plain").split(";")[0].strip().lower()
    return not (ctype.startswith("text/") or ctype == "multipart/alternative")


def parse_headers(raw_headers: bytes) -> HeaderInfo:
    msg = email.message_from_bytes(raw_headers, policy=email.policy.default)
    name, addr = _sender(msg)
    return HeaderInfo(
        sender_name=name,
        sender_email=addr,
        subject=_header(msg, "Subject"),
        maybe_has_attachments=maybe_has_attachments(_header(msg, "Content-Type")),
    )


def _strip_html(text: str) -> str:
    text = re.sub(r"(?is)<(script|style|head)\b.*?</\1>", " ", text)
    text = re.sub(r"(?s)<[^>]+>", " ", text)
    return html.unescape(text)


def _snippet(msg: EmailMessage) -> str:
    try:
        body = msg.get_body(preferencelist=("plain", "html"))
        if body is None:
            return ""
        text = body.get_content()
        if body.get_content_subtype() == "html":
            text = _strip_html(text)
    except Exception:  # noqa: BLE001 - undecodable bodies just mean no snippet
        return ""
    return re.sub(r"\s+", " ", text).strip()[:SNIPPET_CHARS]


def _filename(part: Message) -> str | None:
    try:
        name = part.get_filename()
    except Exception:  # noqa: BLE001
        name = None
    if name:
        name = re.sub(r"\s+", " ", str(name)).strip()
    return name or None


def _leaves(part: Message, parent_type: str = "") -> Iterator[tuple[Message, str]]:
    """Yield (leaf part, content type of its container), descending into forwarded emails."""
    if part.is_multipart():
        for child in part.get_payload():
            yield from _leaves(child, part.get_content_type())
    else:
        yield part, parent_type


def _extract(msg: Message) -> list[Attachment]:
    found: list[Attachment] = []
    for part, parent_type in _leaves(msg):
        ctype = part.get_content_type()
        disposition = part.get_content_disposition()
        filename = _filename(part)
        maintype = ctype.split("/")[0]

        if disposition == "attachment" or filename:
            pass
        elif maintype in ("application", "audio", "video"):
            pass  # unnamed binary part, e.g. a message that *is* a PDF
        elif maintype == "image":
            pass  # unnamed embedded image; flagged inline below
        else:
            continue  # text body parts

        try:
            payload = part.get_payload(decode=True)
        except Exception:  # noqa: BLE001
            payload = None
        if not payload:
            continue

        if not filename:
            ext = mimetypes.guess_extension(ctype) or ".bin"
            filename = f"attachment-{len(found) + 1}{ext}"

        # "Embedded" = shown inside the email body (logos, signatures, pasted images) rather
        # than attached. Gmail adds Content-ID to ordinary attachments too, so a Content-ID
        # alone only counts inside multipart/related or without any disposition.
        has_cid = part.get("Content-ID") is not None
        inline = (
            disposition == "inline"
            or (has_cid and disposition is None)
            or (has_cid and parent_type == "multipart/related")
        )
        found.append(Attachment(filename=filename, content=payload, content_type=ctype, inline=inline))
    return found


def _auth_results(msg: Message) -> list[str]:
    values: list[str] = []
    try:
        values += [re.sub(r"\s+", " ", str(v)) for v in msg.get_all("Authentication-Results") or []]
        for v in msg.get_all("Received-SPF") or []:
            first = re.sub(r"\s+", " ", str(v)).strip().lower()
            if first.startswith("fail") or first.startswith("hardfail"):
                values.append("spf=fail")
    except Exception:  # noqa: BLE001 - malformed headers just mean no verdict
        pass
    return values


def strip_attachments(raw: bytes, removed: dict[str, str]) -> bytes:
    """Copy of an email with the attachments whose SHA-256 is in `removed` replaced by a short note.

    Used so that saving a whole email (save_email rules) can't smuggle back a file that was blocked.
    """
    msg = email.message_from_bytes(raw, policy=email.policy.default)
    changed = False
    for part in msg.walk():
        if part.is_multipart():
            continue
        try:
            payload = part.get_payload(decode=True)
        except Exception:  # noqa: BLE001
            continue
        reason = removed.get(hashlib.sha256(payload).hexdigest()) if payload else None
        if reason is None:
            continue
        name = _filename(part) or "attachment"
        part.clear_content()
        part.set_content(f"[FileKeeper removed the attachment {name!r}: {reason}]")
        changed = True
    return msg.as_bytes() if changed else raw


def parse_message(raw: bytes) -> ParsedMessage:
    msg = email.message_from_bytes(raw, policy=email.policy.default)
    name, addr = _sender(msg)
    message_id = _header(msg, "Message-ID") or hashlib.sha256(raw[:4096]).hexdigest()[:32]
    return ParsedMessage(
        raw=raw,
        message_id=message_id,
        subject=_header(msg, "Subject"),
        sender_name=name,
        sender_email=addr,
        date=_date(msg),
        snippet=_snippet(msg),
        attachments=_extract(msg),
        auth_results=_auth_results(msg),
    )
