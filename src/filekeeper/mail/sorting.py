"""Deciding which folder a file belongs in, and turning that into a safe path."""

from __future__ import annotations

import fnmatch
import re
import unicodedata
from pathlib import Path

from ..config import MailSettings, Rule
from .message import Attachment, ParsedMessage

TYPE_FOLDERS: dict[str, set[str]] = {
    "Documents": {".pdf", ".doc", ".docx", ".odt", ".rtf", ".txt", ".md", ".pages", ".tex", ".epub"},
    "Spreadsheets": {".xls", ".xlsx", ".xlsm", ".csv", ".tsv", ".numbers", ".ods"},
    "Presentations": {".ppt", ".pptx", ".key", ".odp"},
    "Images": {".jpg", ".jpeg", ".png", ".gif", ".heic", ".heif", ".webp", ".tif", ".tiff", ".bmp", ".svg",
               ".dng", ".cr2", ".cr3", ".nef", ".arw", ".raw"},
    "Audio": {".mp3", ".m4a", ".wav", ".aac", ".flac", ".ogg", ".aiff", ".aif"},
    "Video": {".mp4", ".mov", ".m4v", ".avi", ".mkv", ".webm", ".wmv"},
    "Archives": {".zip", ".rar", ".7z", ".tar", ".gz", ".tgz", ".bz2", ".xz"},
    "Emails": {".eml", ".msg"},
}

_WINDOWS_RESERVED = {"con", "prn", "aux", "nul", *(f"com{i}" for i in range(1, 10)), *(f"lpt{i}" for i in range(1, 10))}
_MAX_COMPONENT_BYTES = 200


def type_folder(att: Attachment) -> str:
    for folder, exts in TYPE_FOLDERS.items():
        if att.ext in exts:
            return folder
    if att.is_image:
        return "Images"
    return "Other"


# --------------------------------------------------------------------------- rules


def _sender_matches(pattern: str, email: str, name: str) -> bool:
    pattern = pattern.strip().lower()
    email = email.lower()
    if "@" in pattern:
        return fnmatch.fnmatchcase(email, pattern)
    domain = email.rpartition("@")[2]
    if any(ch in pattern for ch in "*?["):
        return fnmatch.fnmatchcase(domain, pattern) or fnmatch.fnmatchcase(name.lower(), pattern)
    # bare domain: matches the domain itself and any subdomain (amazon.com ⇒ email.amazon.com)
    return domain == pattern or domain.endswith("." + pattern)


def rule_matches(rule: Rule, account: str, sender_email: str, sender_name: str, subject: str,
                 att: Attachment | None) -> bool:
    if rule.accounts and account not in rule.accounts:
        return False
    if rule.from_ and not any(_sender_matches(p, sender_email, sender_name) for p in rule.from_):
        return False
    if rule.subject and not re.search(rule.subject, subject, re.IGNORECASE):
        return False
    if rule.filename:
        if att is None or not any(fnmatch.fnmatch(att.filename.lower(), g.lower()) for g in rule.filename):
            return False
    if rule.extensions:
        if att is None or att.ext not in rule.extensions:
            return False
    return True


def attachment_rule(rules: list[Rule], account: str, msg: ParsedMessage, att: Attachment) -> Rule | None:
    """First rule (top to bottom) that matches this file."""
    for rule in rules:
        if rule_matches(rule, account, msg.sender_email, msg.sender_name, msg.subject, att):
            return rule
    return None


def email_rule(rules: list[Rule], account: str, sender_email: str, sender_name: str, subject: str) -> Rule | None:
    """The save_email rule that wants this whole message saved, if any.

    Only rules that talk about whole messages take part (save_email rules and
    skip rules without file conditions), so a skip rule listed first can veto
    a later save_email rule. Needs headers only, so it runs before download.
    """
    for rule in rules:
        if not rule.message_level or not (rule.save_email or rule.skip):
            continue
        if rule_matches(rule, account, sender_email, sender_name, subject, None):
            return rule if rule.save_email and not rule.skip else None
    return None


# --------------------------------------------------------------------------- paths


def clean_component(text: str, fallback: str = "untitled") -> str:
    """Make one path component safe on macOS, Linux, Windows shares and exFAT drives."""
    text = unicodedata.normalize("NFC", text)
    text = "".join(" " if unicodedata.category(ch)[0] == "C" else ch for ch in text)
    text = re.sub(r'[\\/:*?"<>|]', "-", text)
    text = re.sub(r"\s+", " ", text).strip().strip(".").strip()
    if not text or text in (".", ".."):
        text = fallback
    if text.lower().split(".")[0] in _WINDOWS_RESERVED:
        text = "_" + text
    encoded = text.encode("utf-8")
    if len(encoded) > _MAX_COMPONENT_BYTES:
        stem, dot, ext = text.rpartition(".")
        if dot and 0 < len(ext) <= 10:
            keep = _MAX_COMPONENT_BYTES - len(ext.encode()) - 1
            text = stem.encode("utf-8")[:keep].decode("utf-8", "ignore").rstrip() + "." + ext
        else:
            text = encoded[:_MAX_COMPONENT_BYTES].decode("utf-8", "ignore").rstrip()
    return text


def template_vars(account: str, msg: ParsedMessage, category: str, filename: str) -> dict[str, str]:
    local = msg.date.astimezone()
    stem = Path(filename).stem
    return {
        "account": account,
        "category": category,
        "year": f"{local.year:04d}",
        "month": f"{local.month:02d}",
        "day": f"{local.day:02d}",
        "date": local.strftime("%Y-%m-%d"),
        "sender_name": msg.sender_name or msg.sender_email.partition("@")[0] or "unknown",
        "sender_email": msg.sender_email or "unknown",
        "sender_domain": msg.sender_domain or "unknown",
        "subject": (msg.subject or "no subject")[:80],
        "filename": filename,
        "stem": stem,
        "ext": Path(filename).suffix.lstrip("."),
    }


class _Vars(dict):
    def __missing__(self, key: str) -> str:
        raise KeyError(key)


def render(template: str, values: dict[str, str]) -> list[str]:
    """Render a template into cleaned path components.

    Slashes inside the template (and inside {category}, which may be nested
    like "Receipts/Amazon") separate folders; slashes in any other value are
    neutralised so a hostile subject line can't escape the folder.
    """
    safe = {k: (v if k == "category" else v.replace("/", "-").replace("\\", "-")) for k, v in values.items()}
    try:
        rendered = template.format_map(_Vars(safe))
    except KeyError as exc:
        raise ValueError(f"unknown placeholder {{{exc.args[0]}}} in {template!r}") from None
    except (ValueError, IndexError) as exc:
        raise ValueError(f"bad template {template!r}: {exc}") from None
    parts = [p for p in re.split(r"[\\/]+", rendered) if p.strip() and p.strip() not in (".", "..")]
    return [clean_component(p) for p in parts]


def render_folder(template: str, values: dict[str, str]) -> str:
    """Render a rule's folder (which may use placeholders) into a category path."""
    return "/".join(render(template, values))


def target_path(settings: MailSettings, values: dict[str, str]) -> Path:
    parts = render(settings.path_template, values)
    if not parts:
        parts = [clean_component(values["filename"])]
    root = settings.root
    path = root.joinpath(*parts)
    # render() already drops ".." but keep a hard guarantee:
    if not path.resolve().is_relative_to(root.resolve()):
        raise ValueError(f"refusing to write outside {root}: {path}")
    return path
