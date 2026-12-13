"""A small in-memory IMAP server (Twisted) for integration tests.

Good enough to exercise imaplib end to end: LIST with special-use flags,
EXAMINE + UIDVALIDITY, UID SEARCH (UID ranges, SINCE), UID FETCH of header
fields and BODY.PEEK[], and \\Seen tracking so tests can prove we never mark
mail as read.
"""

from __future__ import annotations

import email
import email.utils
import threading
from datetime import datetime, timezone
from io import BytesIO

from twisted.cred import checkers, portal
from twisted.internet import protocol, reactor
from twisted.mail import imap4
from zope.interface import implementer


@implementer(imap4.IMessage)
class Message:
    def __init__(self, raw: bytes, uid: int):
        self.raw = raw
        self.uid = uid
        self.flags: list[str] = []
        head, _, body = raw.partition(b"\r\n\r\n")
        self._head = head
        self._body = body
        parsed = email.message_from_bytes(raw)
        self._headers = list(parsed.items())
        date = parsed.get("Date")
        self.date = date or email.utils.formatdate()

    def getHeaders(self, negate, *names):
        wanted = {n.lower() if isinstance(n, str) else n.decode().lower() for n in names}
        out = {}
        for key, value in self._headers:
            match = key.lower() in wanted
            if not names or match != negate:
                out[key] = str(value)
        return out

    def getBodyFile(self):
        return BytesIO(self._body)

    def getSize(self):
        return len(self.raw)

    def isMultipart(self):
        return False

    def getSubPart(self, part):
        raise IndexError(part)

    def getUID(self):
        return self.uid

    def getFlags(self):
        return self.flags

    def getInternalDate(self):
        return self.date


def _imap_date(text: bytes) -> datetime:
    return datetime.strptime(text.decode(), "%d-%b-%Y").replace(tzinfo=timezone.utc)


@implementer(imap4.IMailboxInfo, imap4.IMailbox, imap4.ISearchableMailbox)
class Mailbox:
    def __init__(self, flags=(), uidvalidity=1):
        self.list_flags = list(flags)
        self.messages: list[Message] = []
        self.next_uid = 1
        self.uidvalidity = uidvalidity
        self.listeners = []
        self.gmail_raw_queries: list[bytes] = []

    def add(self, raw: bytes) -> int:
        msg = Message(raw, self.next_uid)
        self.messages.append(msg)
        self.next_uid += 1
        return msg.uid

    # IMailboxInfo / IMailbox
    def getFlags(self):
        return self.list_flags + ["\\Seen"]

    def getHierarchicalDelimiter(self):
        return "/"

    def getUIDValidity(self):
        return self.uidvalidity

    def getUIDNext(self):
        return self.next_uid

    def getUID(self, message):
        return self.messages[message - 1].uid

    def getMessageCount(self):
        return len(self.messages)

    def getRecentCount(self):
        return 0

    def getUnseenCount(self):
        return sum(1 for m in self.messages if "\\Seen" not in m.flags)

    def isWriteable(self):
        return True

    def destroy(self):
        pass

    def requestStatus(self, names):
        return {}

    def addListener(self, listener):
        self.listeners.append(listener)

    def removeListener(self, listener):
        self.listeners.remove(listener)

    def addMessage(self, message, flags=(), date=None):
        raise NotImplementedError

    def expunge(self):
        return []

    def fetch(self, messages, uid):
        if uid:
            messages.last = self.messages[-1].uid if self.messages else 0
            return [(i, m) for i, m in enumerate(self.messages, 1) if m.uid in messages]
        messages.last = len(self.messages)
        return [(i, m) for i, m in enumerate(self.messages, 1) if i in messages]

    def search(self, query, uid):
        """Supports what FileKeeper sends: ALL, UID <set>, SINCE <date>, X-GM-RAW."""
        tokens = [t if isinstance(t, bytes) else str(t).encode() for t in query]
        matches = list(range(1, len(self.messages) + 1))
        i = 0
        while i < len(tokens):
            key = tokens[i].upper()
            if key == b"ALL":
                i += 1
            elif key == b"UID":
                ids = imap4.parseIdList(tokens[i + 1])
                ids.last = self.messages[-1].uid if self.messages else 0
                matches = [n for n in matches if self.messages[n - 1].uid in ids]
                i += 2
            elif key == b"SINCE":
                since = _imap_date(tokens[i + 1])
                matches = [n for n in matches
                           if email.utils.parsedate_to_datetime(self.messages[n - 1].date) >= since]
                i += 2
            elif key == b"X-GM-RAW":
                self.gmail_raw_queries.append(tokens[i + 1])
                i += 2
            else:
                raise ValueError(f"unsupported search key {key!r}")
        return matches

    def store(self, messages, flags, mode, uid):
        raise AssertionError("FileKeeper must never change message flags")

    def close(self):
        pass


class Account(imap4.MemoryAccount):
    def _emptyMailbox(self, name, id):
        return Mailbox()


@implementer(portal.IRealm)
class Realm:
    def __init__(self, account):
        self.account = account

    def requestAvatar(self, avatar_id, mind, *interfaces):
        return imap4.IAccount, self.account, lambda: None


class _Factory(protocol.Factory):
    def __init__(self, portal_):
        self.portal = portal_

    def buildProtocol(self, addr):
        proto = imap4.IMAP4Server()
        proto.portal = self.portal
        proto.factory = self
        return proto


class Server:
    """Start once per test session; reactor runs in a daemon thread."""

    _reactor_thread = None

    def __init__(self, user="test@example.com", password="secret"):
        self.account = Account(user)
        checker = checkers.InMemoryUsernamePasswordDatabaseDontUse(**{user: password.encode()})
        self.portal = portal.Portal(Realm(self.account), [checker])
        self.port = None

    def mailbox(self, name: str, flags=(), uidvalidity=1) -> Mailbox:
        box = Mailbox(flags, uidvalidity)
        self.account.addMailbox(name, box)
        return box

    def start(self) -> int:
        ready = threading.Event()

        def listen():
            self.port = reactor.listenTCP(0, _Factory(self.portal), interface="127.0.0.1")
            ready.set()

        if Server._reactor_thread is None:
            Server._reactor_thread = threading.Thread(
                target=lambda: reactor.run(installSignalHandlers=False), daemon=True
            )
            Server._reactor_thread.start()
        reactor.callFromThread(listen)
        ready.wait(5)
        return self.port.getHost().port

    def stop(self) -> None:
        if self.port is not None:
            done = threading.Event()
            reactor.callFromThread(lambda: self.port.stopListening().addBoth(lambda _: done.set()))
            done.wait(5)
