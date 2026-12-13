"""Reading mail that is already on this computer: the Apple Mail app, Thunderbird, exported mail.

Nothing to log into and no network. Mail apps already hold your messages for
every account you've added to them (iCloud, Gmail, Exchange, Outlook…), so
this is the way to reach accounts that have no app-password route.

Read-only by construction: files are opened for reading and never changed.
Two file formats are understood:

* ``.emlx`` / ``.eml``: one message per file (Apple Mail, exports, many backup tools)
* mbox: many messages in one file (Thunderbird, Apple Mail's "Export Mailbox")

Apple Mail's folder layout is not documented by Apple, so the code looks for
``.emlx`` files anywhere below an account folder instead of relying on an
exact path.
"""

from __future__ import annotations

import email
import email.policy
import email.utils
import logging
import mimetypes
import os
import re
import sqlite3
import sys
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

from ..config import MailAccount
from ..runtime import describe_permission_error
from ..state import State
from .imap import Fetched, SourceError
from .message import HeaderInfo, parse_headers

log = logging.getLogger(__name__)

# Folders nobody wants attachments from (matched as whole words, so "Consent forms" is kept).
_SKIPPED_FOLDER = re.compile(r"\b(junk|spam|trash|deleted|drafts?|outbox|sent)\b")
_MBOX_FROM = re.compile(rb"^From \S+ +\w{3} +\w{3} +\d+ +\d+:\d+")
_BLANK = (b"\n", b"\r\n")
_HEADER_END = re.compile(rb"\r?\n\r?\n")
MAX_MBOX_MESSAGE = 256 * 1024 * 1024


@dataclass
class AppleMailAccount:
    id: str       # the folder name below Mail's data folder
    label: str    # what the user will recognise


# --------------------------------------------------------------------------- Apple Mail locations


def apple_mail_root(custom: str | None = None) -> Path:
    """Mail's data folder (``~/Library/Mail/V10`` on current macOS). Raises SourceError if there is none."""
    if custom:
        root = Path(custom).expanduser()
        if not root.is_dir():
            raise SourceError(f"{root} does not exist")
        return root
    base = Path.home() / "Library" / "Mail"
    try:
        versions = [e.name for e in os.scandir(base) if e.is_dir() and re.fullmatch(r"V\d+", e.name)]
    except FileNotFoundError:
        raise SourceError("Apple Mail has no mail stored on this Mac (no ~/Library/Mail folder)") from None
    except PermissionError:
        raise SourceError(describe_permission_error(base)) from None
    if not versions:
        raise SourceError(f"Found {base} but no mail data in it (expected a folder like V10)")
    return base / max(versions, key=lambda v: int(v[1:]))


def thunderbird_mail_dirs() -> list[Path]:
    """Folders in Thunderbird profiles that hold mail (``ImapMail`` for IMAP accounts, ``Mail`` for local ones)."""
    home = Path.home()
    if sys.platform == "win32":
        bases = [Path(os.environ.get("APPDATA", home / "AppData/Roaming")) / "Thunderbird"]
    elif sys.platform == "darwin":
        bases = [home / "Library" / "Thunderbird"]
    else:
        bases = [home / ".thunderbird", home / "snap/thunderbird/common/.thunderbird",
                 home / ".var/app/org.mozilla.Thunderbird/.thunderbird"]
    found: list[Path] = []
    for base in bases:
        try:
            profiles = [p for root in (base / "Profiles", base) if root.is_dir() for p in sorted(root.iterdir())
                        if p.is_dir()]
        except OSError:
            continue
        for profile in profiles:
            for sub in ("ImapMail", "Mail"):
                if (profile / sub).is_dir() and (profile / sub) not in found:
                    found.append(profile / sub)
    return found


def _account_labels() -> dict[str, str]:
    """Best effort: macOS keeps account names in a database; Mail's folders are named by account ID."""
    db = Path.home() / "Library" / "Accounts" / "Accounts4.sqlite"
    try:
        con = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=2)
        try:
            rows = con.execute("SELECT ZIDENTIFIER, ZUSERNAME, ZACCOUNTDESCRIPTION FROM ZACCOUNT").fetchall()
        finally:
            con.close()
    except (sqlite3.Error, OSError):
        return {}
    return {str(i).upper(): " — ".join(x for x in (desc, user) if x) for i, user, desc in rows if i}


def apple_mail_accounts(custom: str | None = None) -> list[AppleMailAccount]:
    root = apple_mail_root(custom)
    labels = _account_labels()
    found = []
    try:
        entries = sorted(e.name for e in os.scandir(root) if e.is_dir() and not e.name.startswith("."))
    except PermissionError as exc:
        raise SourceError(describe_permission_error(exc.filename or root)) from None
    for name in entries:
        if name in ("MailData", "Bundles", "Signatures"):
            continue
        found.append(AppleMailAccount(name, labels.get(name.upper(), name)))
    return found


# --------------------------------------------------------------------------- file formats


def read_emlx(path: Path) -> bytes:
    """An .emlx file is a byte count on its own line, then that many bytes of message, then a plist of flags."""
    data = path.read_bytes()
    newline = data.find(b"\n")
    first = data[:newline].strip() if 0 < newline < 16 else b""
    if first.isdigit():
        return data[newline + 1:newline + 1 + int(first)]
    return data


def _with_external_attachments(raw: bytes, path: Path) -> bytes:
    """Mail stores attachments of a partly downloaded message beside it, in ``../Attachments/<id>/…``."""
    ident = path.name.split(".")[0]
    folder = path.parent.parent / "Attachments" / ident
    if not folder.is_dir():
        return raw
    try:
        return _rebuild_with(raw, folder)
    except PermissionError:
        raise
    except Exception:  # noqa: BLE001 - an odd message is better saved as it is than lost
        log.debug("could not add external attachments from %s", folder, exc_info=True)
        return raw


def _rebuild_with(raw: bytes, folder: Path) -> bytes:
    msg = email.message_from_bytes(raw, policy=email.policy.default)
    have = {(p.get_filename() or "").lower() for p in msg.walk() if not p.is_multipart() and p.get_payload(decode=True)}
    extra: list[tuple[str, bytes]] = []
    for dirpath, _dirs, files in os.walk(folder):
        for name in sorted(files):
            if name.startswith(".") or name.lower() in have:
                continue
            extra.append((name, (Path(dirpath) / name).read_bytes()))
    if not extra:
        return raw
    if not msg.is_multipart():
        msg.make_mixed()
    for name, data in extra:
        ctype = mimetypes.guess_type(name)[0] or "application/octet-stream"
        maintype, _, subtype = ctype.partition("/")
        msg.add_attachment(data, maintype=maintype, subtype=subtype, filename=name)
    return msg.as_bytes()


def iter_mbox(path: Path, start: int = 0) -> Iterator[tuple[int, bytes]]:
    """Yield (offset just after the message, message bytes) for each message from `start` on."""
    with open(path, "rb") as fh:
        size = os.fstat(fh.fileno()).st_size
        if start and (start > size or not _MBOX_FROM.match(_peek(fh, start))):
            start = 0  # the file was rewritten (compacted); begin again, duplicates are filtered later
        fh.seek(start)
        offset, msg_start, buf, prev_blank = start, None, [], True
        for line in fh:
            if prev_blank and _MBOX_FROM.match(line):
                if msg_start is not None:
                    yield offset, _finish(buf)
                msg_start, buf = offset, []
            elif msg_start is not None:
                buf.append(line[1:] if line.startswith(b">") and re.match(rb">+From ", line) else line)
            prev_blank = line in _BLANK
            offset += len(line)
        if msg_start is not None:
            yield offset, _finish(buf)


def _peek(fh, offset: int) -> bytes:
    fh.seek(offset)
    return fh.readline()


def _finish(lines: list[bytes]) -> bytes:
    if lines and lines[-1] in _BLANK:
        lines = lines[:-1]  # the blank line that separates messages isn't part of the message
    return b"".join(lines)


def looks_like_mbox(path: Path) -> bool:
    try:
        with open(path, "rb") as fh:
            return fh.read(5) == b"From "
    except OSError:
        return False


def _header_block(raw: bytes) -> bytes:
    m = _HEADER_END.search(raw, 0, 256 * 1024)
    return raw[:m.start()] if m else raw[:65536]


def _message_date(header_bytes: bytes) -> datetime | None:
    msg = email.message_from_bytes(header_bytes, policy=email.policy.compat32)
    try:
        when = email.utils.parsedate_to_datetime(str(msg.get("Date", "")))
    except (TypeError, ValueError, IndexError):
        return None
    if when is not None and when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    return when


# --------------------------------------------------------------------------- source


def _raise(exc: OSError) -> None:
    raise exc


class LocalSource:
    """Mail read from files on this computer. Same interface as the IMAP and Outlook sources."""

    def __init__(self, account: MailAccount, state: State, *, lookback_days: int,
                 want: Callable[[HeaderInfo], bool], attachments_only: bool = False):
        self.account = account
        self.state = state
        self.lookback_days = lookback_days
        self.want = want
        self.include = {f.lower() for f in account.folders}
        self.exclude = {f.lower() for f in account.exclude_folders}

    def __enter__(self) -> "LocalSource":
        return self

    def __exit__(self, *exc) -> None:
        pass

    # ---- what to read

    def _roots(self) -> list[Path]:
        acct = self.account
        if acct.provider == "folder":
            root = Path(acct.path).expanduser()
            if not root.exists():
                raise SourceError(f"{root} does not exist")
            return [root]
        root = apple_mail_root(acct.path)
        if acct.account_id:
            chosen = root / acct.account_id
            if not chosen.is_dir():
                raise SourceError(f"Apple Mail has no account folder {acct.account_id!r}; "
                                  "run `filekeeper add-account` again to pick one")
            return [chosen]
        try:
            dirs = sorted(root / e.name for e in os.scandir(root)
                          if e.is_dir() and not e.name.startswith(".") and e.name not in ("MailData", "Bundles"))
        except PermissionError as exc:
            raise PermissionError(exc.errno, exc.strerror, exc.filename or str(root)) from None
        return dirs or [root]

    def _skip_dir(self, name: str) -> bool:
        stem = re.sub(r"\.(sbd|mbox)$", "", name, flags=re.IGNORECASE).strip().lower()
        if stem in self.exclude or name == "Attachments" or name.startswith("."):
            return True
        return not self.include and bool(_SKIPPED_FOLDER.search(stem))

    def _wanted_path(self, rel_parts: tuple[str, ...]) -> bool:
        if not self.include:
            return True
        stems = {re.sub(r"\.(sbd|mbox|mbx)$", "", p, flags=re.IGNORECASE).strip().lower() for p in rel_parts}
        return bool(stems & self.include)

    def _files(self) -> Iterator[tuple[str, Path, str]]:
        """(kind, path, key) for every message file; kind is 'message' or 'mbox'."""
        for root in self._roots():
            if root.is_file():
                kind = "mbox" if looks_like_mbox(root) else "message"
                yield kind, root, root.name
                continue
            for dirpath, dirnames, filenames in os.walk(root, onerror=_raise):
                dirnames[:] = sorted(d for d in dirnames if not self._skip_dir(d))
                here = Path(dirpath)
                rel = here.relative_to(root).parts
                for name in sorted(filenames):
                    lower = name.lower()
                    if name.startswith(".") or not self._wanted_path(rel + (name,)):
                        continue
                    path = here / name
                    key = str(Path(*rel, name)) if rel else name
                    if self.account.provider == "applemail":
                        key = f"{root.name}/{key}"
                    if lower.endswith((".emlx", ".eml")):
                        yield "message", path, key
                    elif self.account.provider == "folder" and (
                        lower.endswith((".mbox", ".mbx")) or ("." not in name and looks_like_mbox(path))
                    ):
                        if not _SKIPPED_FOLDER.search(Path(lower).stem) or self.include:
                            yield "mbox", path, key

    # ---- messages

    def _cutoff(self) -> datetime | None:
        if self.lookback_days > 0:
            return datetime.now(timezone.utc) - timedelta(days=self.lookback_days)
        return None

    def _accept(self, raw: bytes, cutoff: datetime | None) -> bool:
        """True when the message is recent enough and the rules want it."""
        header = _header_block(raw)
        if cutoff is not None:
            when = _message_date(header)
            if when is not None and when < cutoff:
                return False
        try:
            info = parse_headers(header)
        except Exception:  # noqa: BLE001 - can't judge it, so look at it
            return True
        return self.want(info)

    def messages(self) -> Iterator[Fetched]:
        name = self.account.name
        cutoff = self._cutoff()
        partial = 0
        for kind, path, key in self._files():
            if kind == "message":
                if self.state.seen(name, key):
                    continue
                try:
                    if path.suffix.lower() == ".emlx":
                        raw = read_emlx(path)
                        if ".partial." in path.name:
                            partial += 1
                            raw = _with_external_attachments(raw, path)
                    else:
                        raw = path.read_bytes()
                except PermissionError:
                    raise
                except OSError as exc:
                    log.warning("%s: could not read %s (%s); will try again next run", name, path, exc)
                    continue
                if not self._accept(raw, cutoff):
                    self.state.mark_seen(name, key)
                    continue
                yield Fetched(raw=raw, folder=path.parent.name, key=key,
                              commit=lambda k=key: self.state.mark_seen(name, k))
            else:
                yield from self._mbox_messages(path, key, cutoff)
        if partial:
            log.debug("%s: %d message(s) were only partly downloaded by Mail", name, partial)

    def _mbox_messages(self, path: Path, key: str, cutoff: datetime | None) -> Iterator[Fetched]:
        name = self.account.name
        cursor = f"mail:{name}:mbox:{key}"
        try:
            start = int(self.state.cursor(cursor) or 0)
            if path.stat().st_size == start:
                return  # nothing appended since last time
            for end, raw in iter_mbox(path, start):
                if len(raw) > MAX_MBOX_MESSAGE or not self._accept(raw, cutoff):
                    self.state.set_cursor(cursor, str(end))
                    continue
                yield Fetched(raw=raw, folder=path.name, key=f"{key}@{end}",
                              commit=lambda e=end: self.state.set_cursor(cursor, str(e)))
        except PermissionError:
            raise
        except OSError as exc:
            log.warning("%s: could not read %s (%s); will try again next run", name, path, exc)

    # ---- doctor / setup

    def test(self) -> list[str]:
        """Count what a run would look at; raises SourceError when the folder can't be read."""
        messages = mailboxes = 0
        try:
            for kind, _path, _key in self._files():
                if kind == "mbox":
                    mailboxes += 1
                else:
                    messages += 1
        except PermissionError as exc:
            raise SourceError(describe_permission_error(exc.filename or self.account.path or "Mail")) from None
        parts = []
        if messages:
            parts.append(f"{messages:,} message file(s)")
        if mailboxes:
            parts.append(f"{mailboxes} mailbox file(s)")
        return parts
