"""Outlook (Microsoft Graph) source with a fake HTTP session."""

from conftest import PDF, make_email

from filekeeper import config
from filekeeper.mail.graph import GRAPH, OutlookSource
from filekeeper.mail.imap import AuthError
from filekeeper.state import State


class FakeResponse:
    def __init__(self, status=200, data=None, content=b"", headers=None):
        self.status_code = status
        self._data = data
        self.content = content
        self.headers = headers or {}
        self.ok = status < 400
        self.text = str(data)

    def json(self):
        return self._data


class FakeSession:
    def __init__(self, routes):
        self.routes = routes
        self.calls = []

    def get(self, url, params=None, headers=None, timeout=None):
        self.calls.append((url, params))
        handler = self.routes[url]
        return handler(params) if callable(handler) else handler

    def close(self):
        pass


class FakeAuth:
    def __init__(self, fail=False):
        self.fail = fail
        self.calls = 0

    def token(self, interactive):
        self.calls += 1
        if self.fail:
            raise AuthError("expired")
        return "tok"


def item(i, received, attachments=True, folder="inbox-id", sender="Shop <s@shop.example>"):
    name, addr = sender.split(" <")
    return {"id": f"id{i}", "internetMessageId": f"<m{i}@x>", "receivedDateTime": received,
            "subject": f"s{i}", "hasAttachments": attachments, "parentFolderId": folder,
            "from": {"emailAddress": {"name": name, "address": addr.rstrip(">")}}}


def account():
    cfg, _ = config.parse({"mail": {"accounts": [{
        "name": "work", "provider": "outlook", "email": "me@contoso.com",
        "client_id": "00000000-0000-0000-0000-000000000000"}]}})
    return cfg.mail.accounts[0]


def test_pages_skips_junk_and_resumes():
    raw = make_email(attachments=[("a.pdf", PDF, "application/pdf")])
    page2 = f"{GRAPH}/me/messages?page=2"
    routes = {
        f"{GRAPH}/me/mailFolders/junkemail": FakeResponse(data={"id": "junk-id"}),
        f"{GRAPH}/me/mailFolders/deleteditems": FakeResponse(data={"id": "trash-id"}),
        f"{GRAPH}/me/mailFolders/drafts": FakeResponse(404, data={}),
        f"{GRAPH}/me/messages": FakeResponse(data={
            "value": [item(1, "2026-10-01T10:00:00Z"), item(2, "2026-10-01T11:00:00Z", folder="junk-id")],
            "@odata.nextLink": page2}),
        page2: FakeResponse(data={"value": [item(3, "2026-10-02T09:00:00Z")]}),
        f"{GRAPH}/me/messages/id1/$value": FakeResponse(content=raw),
        f"{GRAPH}/me/messages/id3/$value": FakeResponse(content=raw),
    }
    session = FakeSession(routes)
    state = State()
    src = OutlookSource(account(), state, lookback_days=30, want=lambda info: True, attachments_only=True,
                        interactive=False, session=session, auth=FakeAuth())
    got = []
    with src:
        for fetched in src.messages():
            got.append(fetched.key)
            fetched.commit()
    assert got == ["<m1@x>", "<m3@x>"]
    params = session.calls[3][1]
    assert params["$filter"].endswith("and hasAttachments eq true")
    assert params["$orderby"] == "receivedDateTime asc"
    assert state.cursor("mail:work:received") == "2026-10-02T09:00:00Z"

    # second run asks from the cursor and skips what it has seen
    session.routes[f"{GRAPH}/me/messages"] = lambda p: FakeResponse(data={"value": [item(3, "2026-10-02T09:00:00Z")]})
    with src:
        assert [f.key for f in src.messages()] == []
    assert "receivedDateTime ge 2026-10-02T09:00:00Z" in session.calls[-1][1]["$filter"]
    state.close()


def test_throttling_is_retried(monkeypatch):
    monkeypatch.setattr("filekeeper.mail.graph.time.sleep", lambda s: None)
    responses = iter([FakeResponse(429, headers={"Retry-After": "1"}), FakeResponse(data={"id": "x"})])
    session = FakeSession({f"{GRAPH}/me/mailFolders/inbox": lambda p: next(responses)})
    src = OutlookSource(account(), None, lookback_days=0, want=lambda i: True, attachments_only=True,
                        interactive=False, session=session, auth=FakeAuth())
    src._token = "tok"
    assert src._get(f"{GRAPH}/me/mailFolders/inbox")["id"] == "x"


def test_expired_sign_in_in_background():
    src = OutlookSource(account(), None, lookback_days=0, want=lambda i: True, attachments_only=True,
                        interactive=False, session=FakeSession({}), auth=FakeAuth(fail=True))
    try:
        with src:
            pass
    except AuthError as exc:
        assert "expired" in str(exc)
    else:
        raise AssertionError("expected AuthError")
