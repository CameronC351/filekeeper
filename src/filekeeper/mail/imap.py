"""Reading mail over IMAP (Gmail, iCloud, Yahoo, Fastmail, AOL, most others).

Read-only by construction: folders are opened with EXAMINE and bodies are
fetched with BODY.PEEK, so nothing is marked read, moved or deleted.
"""

from __future__ import annotations

import base64
import imaplib
import logging
import re
import socket
import ssl
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

from ..config import MailAccount
from ..state import State
from .message import HeaderInfo, parse_headers

log = logging.getLogger(__name__)

SPECIAL_FOLDERS = {"@all": "\\All", "@archive": "\\Archive", "@sent": "\\Sent", "@flagged": "\\Flagged"}
HEADER_BATCH = 100
_MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")

PRESETS = {
    "gmail": dict(host="imap.gmail.com", folders=["@all"],
                  help="Create an app password at https://myaccount.google.com/apppasswords "
                       "(needs 2-Step Verification turned on). Paste the 16 letters, spaces are fine."),
    "icloud": dict(host="imap.mail.me.com", folders=["INBOX", "@archive"],
                   help="Create an app-specific password at https://account.apple.com → Sign-In and Security → "
                        "App-Specific Passwords."),
    "yahoo": dict(host="imap.mail.yahoo.com", folders=["INBOX", "@archive"],
                  help="Create an app password at https://login.yahoo.com/account/security → "
                       "Generate app password."),
    "aol": dict(host="imap.aol.com", folders=["INBOX", "@archive"],
                help="Create an app password at https://login.aol.com/account/security."),
    "fastmail": dict(host="imap.fastmail.com", folders=["INBOX", "@archive"],
                     help="Create an app password in Fastmail → Settings → Privacy & Security → "
                          "Manage app passwords (choose IMAP)."),
}


class AuthError(Exception):
    """Credentials were rejected; the user has to act."""


class SourceError(Exception):
    """Anything else that stops an account from being read this run."""


@dataclass
class Fetched:
    raw: bytes
    folder: str
    key: str
    commit: Callable[[], None]


@dataclass
class Folder:
    name: str  # decoded, human readable
    wire: str  # as the server expects it (modified UTF-7)
    flags: set[str] = field(default_factory=set)


# --------------------------------------------------------------------------- protocol helpers


def decode_mutf7(text: str) -> str:
    out, i = [], 0
    while i < len(text):
        ch = text[i]
        if ch != "&":
            out.append(ch)
            i += 1
            continue
        end = text.index("-", i)
        if end == i + 1:
            out.append("&")
        else:
            chunk = text[i + 1:end].replace(",", "/")
            chunk += "=" * (-len(chunk) % 4)
            out.append(base64.b64decode(chunk).decode("utf-16-be"))
        i = end + 1
    return "".join(out)


def encode_mutf7(text: str) -> str:
    out: list[str] = []
    pending: list[str] = []

    def flush() -> None:
        if pending:
            encoded = base64.b64encode("".join(pending).encode("utf-16-be")).decode().rstrip("=")
            out.append("&" + encoded.replace("/", ",") + "-")
            pending.clear()

    for ch in text:
        if 0x20 <= ord(ch) <= 0x7E:
            flush()
            out.append("&-" if ch == "&" else ch)
        else:
            pending.append(ch)
    flush()
    return "".join(out)


def quote(text: str) -> str:
    return '"' + text.replace("\\", "\\\\").replace('"', '\\"') + '"'


def imap_date(when: datetime) -> str:
    return f"{when.day:02d}-{_MONTHS[when.month - 1]}-{when.year}"


_LIST_RE = re.compile(rb'^\((?P<flags>[^)]*)\)\s+(?P<delim>"(?:[^"\\]|\\.)*"|NIL)\s*(?P<name>.*)$')


def parse_list(data: list) -> list[Folder]:
    folders = []
    for item in data:
        if item is None:
            continue
        if isinstance(item, tuple):  # name sent as a literal
            line, name = item[0], item[1]
        else:
            line, name = item, None
        m = _LIST_RE.match(line.strip())
        if not m:
            continue
        if name is None:
            name = m.group("name").strip()
            if name.startswith(b'"') and name.endswith(b'"'):
                name = re.sub(rb"\\(.)", rb"\1", name[1:-1])
        wire = name.decode("utf-8", "replace")
        flags = {f.decode().lower() for f in m.group("flags").split()}
        folders.append(Folder(name=decode_mutf7(wire), wire=wire, flags=flags))
    return folders


def parse_fetch(data: list) -> list[tuple[int, int | None, bytes]]:
    """(uid, size, literal) for each message in a FETCH response.

    imaplib returns a tuple (metadata, literal) per message followed by a
    bytes trailer, and servers differ on whether UID comes before or after
    the literal — so metadata from both is combined.
    """
    records: list[list] = []
    for item in data:
        if isinstance(item, tuple):
            records.append([item[0], item[1]])
        elif isinstance(item, bytes):
            if re.match(rb"^\d+ \(", item):
                records.append([item, b""])
            elif records:
                records[-1][0] += b" " + item
    out = []
    for meta, literal in records:
        uid = re.search(rb"UID (\d+)", meta)
        if not uid:
            continue
        size = re.search(rb"RFC822\.SIZE (\d+)", meta)
        out.append((int(uid.group(1)), int(size.group(1)) if size else None, literal or b""))
    return out


# --------------------------------------------------------------------------- source


class ImapSource:
    def __init__(
        self,
        account: MailAccount,
        password: str,
        state: State,
        *,
        lookback_days: int,
        want: Callable[[HeaderInfo], bool],
        attachments_only: bool,
        connect: Callable[..., imaplib.IMAP4] | None = None,
    ):
        self.account = account
        self.password = password
        self.state = state
        self.lookback_days = lookback_days
        self.want = want
        self.attachments_only = attachments_only
        self._connect_fn = connect
        self.conn: imaplib.IMAP4 | None = None
        self.capabilities: set[str] = set()
        self._selected: Folder | None = None

    # ---- connection

    def _open(self) -> imaplib.IMAP4:
        acct = self.account
        try:
            if self._connect_fn:
                conn = self._connect_fn(acct.host, acct.port)
            elif acct.port == 143:
                conn = imaplib.IMAP4(acct.host, acct.port, timeout=60)
                conn.starttls(ssl_context=ssl.create_default_context())
            else:
                conn = imaplib.IMAP4_SSL(acct.host, acct.port, ssl_context=ssl.create_default_context(), timeout=60)
        except (OSError, imaplib.IMAP4.error) as exc:
            raise SourceError(f"could not connect to {acct.host}:{acct.port} ({exc})") from None
        try:
            conn.login(acct.username or acct.email, self.password)
        except imaplib.IMAP4.error as exc:
            msg = exc.args[0].decode() if exc.args and isinstance(exc.args[0], bytes) else str(exc)
            hint = ""
            if "gmail" in (acct.host or ""):
                hint = " Gmail needs an app password, not your normal password: https://myaccount.google.com/apppasswords"
            raise AuthError(f"{acct.host} rejected the login for {acct.username}: {msg}.{hint}") from None
        return conn

    def __enter__(self) -> "ImapSource":
        self.conn = self._open()
        self.capabilities = set(self.conn.capabilities)
        try:  # servers often advertise more after login
            typ, data = self.conn.capability()
            if typ == "OK" and data and data[0]:
                self.capabilities |= set(data[0].decode().upper().split())
        except imaplib.IMAP4.error:
            pass
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    def close(self) -> None:
        if self.conn is not None:
            try:
                self.conn.logout()
            except Exception:  # noqa: BLE001
                pass
            self.conn = None

    def _reconnect(self) -> None:
        log.info("%s: connection dropped, reconnecting", self.account.name)
        self.close()
        self.conn = self._open()
        if self._selected is not None:
            self._select(self._selected)

    def _retrying(self, fn: Callable[[], tuple]) -> tuple:
        try:
            try:
                return fn()
            except (imaplib.IMAP4.abort, socket.timeout, ConnectionError, ssl.SSLError):
                self._reconnect()
                return fn()
        except imaplib.IMAP4.abort as exc:
            raise SourceError(f"the server keeps dropping the connection ({exc})") from None
        except imaplib.IMAP4.error as exc:
            raise SourceError(f"the server refused a command: {exc}") from None
        except (socket.timeout, ConnectionError, ssl.SSLError) as exc:
            raise SourceError(f"network problem talking to {self.account.host}: {exc}") from None

    # ---- folders

    def list_folders(self) -> list[Folder]:
        typ, data = self._retrying(lambda: self.conn.list())
        if typ != "OK":
            raise SourceError("the server would not list folders")
        return parse_list(data)

    def resolve_folders(self) -> list[Folder]:
        available = self.list_folders()
        chosen: list[Folder] = []
        for spec in self.account.folders:
            match: Folder | None = None
            if spec.lower() in SPECIAL_FOLDERS:
                flag = SPECIAL_FOLDERS[spec.lower()].lower()
                match = next((f for f in available if flag in f.flags), None)
                if match is None:
                    log.warning("%s: no %s folder on this server; skipping %r", self.account.name, flag, spec)
                    continue
            elif spec.upper() == "INBOX":
                match = next((f for f in available if f.name.upper() == "INBOX"), Folder("INBOX", "INBOX"))
            else:
                match = next((f for f in available if f.name == spec), None)
                if match is None:
                    match = next((f for f in available if f.name.lower() == spec.lower()), None)
                if match is None:
                    log.warning("%s: folder %r not found; skipping", self.account.name, spec)
                    continue
            if "\\noselect" in match.flags:
                continue
            if all(m.wire != match.wire for m in chosen):
                chosen.append(match)
        return chosen

    def _select(self, folder: Folder) -> int:
        typ, data = self._retrying(lambda: self.conn.select(quote(folder.wire), readonly=True))
        if typ != "OK":
            raise SourceError(f"could not open folder {folder.name!r}: {data}")
        self._selected = folder
        _, values = self.conn.response("UIDVALIDITY")
        try:
            return int(values[0])
        except (TypeError, ValueError, IndexError):
            return 0

    # ---- messages

    def _search(self, last_uid: int) -> list[int]:
        criteria: list[str] = []
        if last_uid:
            criteria += ["UID", f"{last_uid + 1}:*"]
        elif self.lookback_days > 0:
            since = datetime.now(timezone.utc) - timedelta(days=self.lookback_days)
            criteria += ["SINCE", imap_date(since)]
        else:
            criteria.append("ALL")
        if self.attachments_only and "X-GM-EXT-1" in self.capabilities:
            criteria += ["X-GM-RAW", quote("has:attachment")]
        typ, data = self._retrying(lambda: self.conn.uid("SEARCH", *criteria))
        if typ != "OK":
            raise SourceError(f"search failed: {data}")
        uids = sorted({int(u) for u in (data[0] or b"").split()})
        return [u for u in uids if u > last_uid]  # "n:*" always returns the newest message

    def _wanted(self, uids: list[int]) -> Iterator[int]:
        for start in range(0, len(uids), HEADER_BATCH):
            chunk = uids[start:start + HEADER_BATCH]
            uid_set = ",".join(str(u) for u in chunk)
            typ, data = self._retrying(
                lambda: self.conn.uid(
                    "FETCH", uid_set, "(UID RFC822.SIZE BODY.PEEK[HEADER.FIELDS (FROM SUBJECT CONTENT-TYPE)])"
                )
            )
            if typ != "OK":
                raise SourceError(f"header fetch failed: {data}")
            for uid, _size, headers in sorted(parse_fetch(data)):
                try:
                    info = parse_headers(headers)
                except Exception:  # noqa: BLE001 - can't judge it; download it
                    yield uid
                    continue
                if self.want(info):
                    yield uid

    def _download(self, uid: int) -> bytes:
        typ, data = self._retrying(lambda: self.conn.uid("FETCH", str(uid), "(UID BODY.PEEK[])"))
        if typ != "OK":
            raise SourceError(f"could not download message {uid}: {data}")
        for got_uid, _size, raw in parse_fetch(data):
            if got_uid == uid:
                return raw
        raise SourceError(f"message {uid} vanished before it could be downloaded")

    def messages(self) -> Iterator[Fetched]:
        """Yield wanted messages oldest-first; call .commit() once each is handled."""
        for folder in self.resolve_folders():
            uidvalidity = self._select(folder)
            known_validity, last_uid = self.state.folder_state(self.account.name, folder.name)
            if known_validity is not None and known_validity != uidvalidity:
                log.info("%s/%s was renumbered by the server; rescanning it", self.account.name, folder.name)
                last_uid = 0
            uids = self._search(last_uid)
            log.info("%s/%s: %d new message(s) to check", self.account.name, folder.name, len(uids))
            for uid in self._wanted(uids):
                raw = self._download(uid)
                yield Fetched(
                    raw=raw,
                    folder=folder.name,
                    key=str(uid),
                    commit=lambda u=uid, f=folder.name, v=uidvalidity: self.state.set_folder_state(
                        self.account.name, f, v, u
                    ),
                )
            if uids:
                self.state.set_folder_state(self.account.name, folder.name, uidvalidity, uids[-1])
            elif known_validity is None:
                self.state.set_folder_state(self.account.name, folder.name, uidvalidity, last_uid)

    def test(self) -> list[str]:
        """Log in and return the folder names that will be scanned."""
        with self:
            return [f.name for f in self.resolve_folders()]
