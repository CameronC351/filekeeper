"""The app window: its backend actions and its local web server's access controls."""

import http.client
import json
import threading
import time
from pathlib import Path

import pytest
from conftest import PDF, make_email

from filekeeper import config, paths
from filekeeper.ui import server as ui_server
from filekeeper.ui.api import Controller, UserError

EXE = bytearray(512)
EXE[0:2], EXE[0x3C:0x40], EXE[0x80:0x84] = b"MZ", (0x80).to_bytes(4, "little"), b"PE\x00\x00"


@pytest.fixture
def mailbox(tmp_path):
    folder = tmp_path / "mail"
    folder.mkdir()
    (folder / "1.eml").write_bytes(make_email(sender="Teacher <t@school.edu>", subject="Report",
                                              attachments=[("report.pdf", PDF, "application/pdf")]))
    (folder / "2.eml").write_bytes(make_email(sender="x@evil.example", subject="Invoice", attachments=[
        ("invoice.pdf.exe", bytes(EXE), "application/octet-stream")]))
    (folder / "3.eml").write_bytes(make_email(sender="pat@example.org", subject="Budget", attachments=[
        ("budget.xlsm", b"PK\x03\x04" + b"0" * 300, "application/vnd.ms-excel.sheet.macroEnabled.12")]))
    return folder


@pytest.fixture
def ctl(tmp_path):
    c = Controller()
    c.first_run(str(tmp_path / "Saved"), lookback_days=3650)
    return c


def wait_for_job(c, seconds=20):
    deadline = time.time() + seconds
    while time.time() < deadline:
        job = c.job_status()
        if not job["running"] and job["result"]:
            return job
        time.sleep(0.05)
    raise AssertionError("job did not finish")


def test_first_run_and_snapshot(tmp_path):
    c = Controller()
    assert c.snapshot()["configured"] is False and "default_root" in c.snapshot()
    with pytest.raises(UserError, match="full folder path"):
        c.first_run("relative/path")
    snap = c.first_run(str(tmp_path / "Saved"), 90, 20)
    assert snap["configured"] and snap["accounts"] == [] and snap["interval_minutes"] == 20
    assert snap["safety"]["on_dangerous"] == "block" and snap["safety"]["held"] == 0
    assert {p["id"] for p in snap["providers"]} >= {"gmail", "outlook", "thunderbird", "folder"}
    with pytest.raises(UserError, match="already set up"):
        c.first_run(str(tmp_path / "Other"))


def test_add_check_review_keep_remove(ctl, mailbox, tmp_path):
    assert ctl.add_local("folder", str(mailbox))["found"] == ["3 message file(s)"]
    with pytest.raises(UserError, match="already an account"):
        ctl.add_local("folder", str(mailbox), name="mail-folder")
    with pytest.raises(UserError, match="doesn't exist"):
        ctl.add_local("folder", str(tmp_path / "nope"), name="other")

    ctl.run("mail")
    job = wait_for_job(ctl)
    assert job["result"]["ok"], job["result"]
    text = job["result"]["text"]
    assert "1 file(s) saved" in text and "1 unsafe file(s) blocked" in text and "1 suspicious file(s) held" in text
    assert any("Checking" in line for line in job["lines"])        # the window can show live progress

    snap = ctl.snapshot()
    assert snap["safety"]["blocked"] == 1 and snap["safety"]["held"] == 1
    [acct] = snap["accounts"]
    assert acct["saved_total"] == 1 and acct["last"]["status"] == "ok" and acct["last"]["blocked"] == 1

    items = ctl.unsafe_items()
    assert {(i["filename"], i["action"]) for i in items} == {("invoice.pdf.exe", "block"), ("budget.xlsm", "quarantine")}
    dangerous = next(i for i in items if i["action"] == "block")
    assert not dangerous["can_release"]
    with pytest.raises(UserError, match="never saved"):
        ctl.release(dangerous["id"])
    held = next(i for i in items if i["can_release"])
    moved = ctl.release(held["id"])["path"]
    root = Path(ctl.snapshot()["root"])
    assert (root / moved).is_file() and not list((root / "_Quarantine").rglob("*.unsafe"))
    assert ctl.snapshot()["safety"]["held"] == 0
    with pytest.raises(UserError, match="Only suspicious"):
        ctl.release(held["id"])                                       # already released

    ctl.set_account_enabled("mail-folder", False)
    assert ctl.snapshot()["accounts"][0]["enabled"] is False
    with pytest.raises(UserError, match="Add an email account first"):
        ctl.run("mail")
    ctl.remove_account("mail-folder")
    assert ctl.snapshot()["accounts"] == []
    with pytest.raises(UserError, match="No such account"):
        ctl.remove_account("mail-folder")


def test_release_will_not_touch_files_outside_quarantine(ctl, mailbox, tmp_path):
    from filekeeper.state import State

    ctl.add_local("folder", str(mailbox))
    ctl.run("mail")
    wait_for_job(ctl)
    victim = tmp_path / "precious.txt"
    victim.write_text("keep me")
    state = State()
    held = next(i for i in state.unsafe_items() if i["action"] == "quarantine")
    state.db.execute("UPDATE unsafe SET path=? WHERE id=?", (str(victim), held["id"]))
    state.db.commit()
    state.close()
    with pytest.raises(UserError, match="isn't there"):
        ctl.release(held["id"])
    assert victim.read_text() == "keep me"


def test_settings_validation_and_saving(ctl):
    snap = ctl.save_settings({"interval_minutes": 15, "lookback_days": 7, "notify_on_error": False,
                              "safety": {"on_suspicious": "block", "trusted_senders": ["irs.gov", "  ", "*@school.edu"],
                                         "check_sender_auth": False}})
    assert snap["interval_minutes"] == 15 and snap["lookback_days"] == 7 and snap["notify_on_error"] is False
    assert snap["safety"]["on_suspicious"] == "block" and snap["safety"]["trusted_senders"] == ["irs.gov", "*@school.edu"]
    assert snap["safety"]["check_sender_auth"] is False
    cfg = config.load()[0]
    assert cfg.safety.trusted_senders == ["irs.gov", "*@school.edu"]
    for bad, msg in [({"interval_minutes": 1}, "at least 5"), ({"interval_minutes": "x"}, "whole number"),
                     ({"root": "relative"}, "full path"), ({"safety": {"on_suspicious": "maybe"}}, "on_suspicious"),
                     ({"safety": {"clamav": "sometimes"}}, "clamav")]:
        with pytest.raises(UserError, match=msg):
            ctl.save_settings(bad)
    assert config.load()[0].mail.interval_minutes == 15           # a rejected change leaves the file valid and unchanged


def test_password_accounts_are_tested_before_saving(ctl, monkeypatch):
    from filekeeper import secrets
    from filekeeper.mail.imap import AuthError, ImapSource

    def reject(self):
        raise AuthError("imap.gmail.com rejected the login")

    monkeypatch.setattr(ImapSource, "test", reject)
    with pytest.raises(UserError, match="rejected the login"):
        ctl.add_imap("gmail", "me@gmail.com", "abcd efgh", None)
    assert ctl.snapshot()["accounts"] == [] and secrets.get("mail:gmail-me") is None

    monkeypatch.setattr(ImapSource, "test", lambda self: ["[Gmail]/All Mail"])
    assert ctl.add_imap("gmail", "Me@Gmail.com", "abcd efgh ijkl mnop")["name"] == "gmail-me"
    assert secrets.get("mail:gmail-me") == "abcdefghijklmnop"
    with pytest.raises(UserError, match="email address"):
        ctl.add_imap("gmail", "nope", "x")
    with pytest.raises(UserError, match="mail server"):
        ctl.add_imap("other", "me@example.com", "x")
    ctl.remove_account("gmail-me")
    assert secrets.get("mail:gmail-me") is None                    # the stored password goes with the account


def test_outlook_sign_in_flow(ctl, monkeypatch):
    from filekeeper.mail import graph

    class FakeAuth:
        def __init__(self, account):
            pass

        def begin_device_flow(self):
            return {"user_code": "ABCD-1234", "verification_uri": "https://microsoft.com/devicelogin"}

        def finish_device_flow(self, flow):
            return "token"

    monkeypatch.setattr(graph, "OutlookAuth", FakeAuth)
    monkeypatch.setattr(graph.OutlookSource, "test", lambda self: ["Inbox (3 messages)"])
    with pytest.raises(UserError, match="client\\) ID"):
        ctl.start_outlook("me@outlook.com", "not-a-guid")
    started = ctl.start_outlook("me@outlook.com", "12345678-1234-1234-1234-123456789abc")
    assert started["code"] == "ABCD-1234"
    deadline = time.time() + 5
    while ctl.outlook_status()["status"] == "waiting" and time.time() < deadline:
        time.sleep(0.05)
    assert ctl.outlook_status()["status"] == "ok"
    acct = config.load()[0].mail.accounts[0]
    assert (acct.provider, acct.tenant) == ("outlook", "consumers")


def test_only_one_job_at_a_time(ctl, mailbox, monkeypatch):
    ctl.add_local("folder", str(mailbox))
    gate = threading.Event()
    ctl.job.start("mail", lambda: (gate.wait(5) and "done", True))
    with pytest.raises(UserError, match="already running"):
        ctl.run("mail")
    gate.set()
    wait_for_job(ctl)


def test_log_tail(ctl):
    assert ctl.log_tail() == ""
    log = paths.log_dir()
    log.mkdir(parents=True, exist_ok=True)
    (log / "filekeeper.log").write_text("\n".join(f"line {i}" for i in range(500)))
    assert ctl.log_tail(10).splitlines() == [f"line {i}" for i in range(490, 500)]


# --------------------------------------------------------------------------- the web server


@pytest.fixture
def web(ctl):
    srv = ui_server.Server(ctl, token="s3cret-token")
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield srv
    srv.shutdown()
    srv.server_close()


def call(srv, method, path, headers=None, body=None):
    conn = http.client.HTTPConnection("127.0.0.1", srv.port, timeout=5)
    hdrs = {"Host": f"127.0.0.1:{srv.port}", **(headers or {})}
    conn.request(method, path, body=body, headers=hdrs)
    resp = conn.getresponse()
    data = resp.read()
    conn.close()
    return resp.status, data, dict(resp.getheaders())


def test_every_request_needs_the_secret(web):
    ok = {"X-FK-Token": "s3cret-token"}
    assert call(web, "GET", "/api/state")[0] == 403
    assert call(web, "GET", "/api/state", {"X-FK-Token": "wrong"})[0] == 403
    status, body, _ = call(web, "GET", "/api/state", ok)
    assert status == 200 and json.loads(body)["configured"] is True
    assert call(web, "GET", "/")[0] == 403                                         # the page itself is protected too
    assert call(web, "GET", "/api/state", {**ok, "Host": "evil.example"})[0] == 403    # DNS rebinding
    post = {**ok, "Content-Type": "application/json"}
    assert call(web, "POST", "/api/schedule", {**post, "Origin": "https://evil.example"}, b"{}")[0] == 403
    assert call(web, "POST", "/api/schedule", {**ok, "Content-Type": "text/plain"}, b"{}")[0] == 403   # no "simple" cross-site posts
    assert call(web, "POST", "/api/settings", {"Content-Type": "application/json"}, b"{}")[0] == 403
    status, body, _ = call(web, "POST", "/api/run", post, b'{"task": "nope"}')
    assert status == 400 and "Unknown task" in json.loads(body)["error"]


def test_opening_link_sets_cookie_and_hides_the_secret(web):
    status, _, headers = call(web, "GET", "/?t=s3cret-token")
    assert status == 302 and headers["Location"] == "/"
    cookie = headers["Set-Cookie"]
    assert "HttpOnly" in cookie and "SameSite=Strict" in cookie
    status, body, headers = call(web, "GET", "/", {"Cookie": cookie.split(";")[0]})
    assert status == 200 and b"FileKeeper" in body
    assert "frame-ancestors 'none'" in headers["Content-Security-Policy"]
    assert call(web, "GET", "/?t=wrong")[0] == 403


def test_page_never_injects_email_text_as_html():
    page = ui_server._index_html().decode()
    assert "innerHTML" not in page and "document.write" not in page and "insertAdjacentHTML" not in page


def test_window_closing_stops_the_server(ctl, monkeypatch):
    monkeypatch.setattr(ui_server, "IDLE_SECONDS", 0.2)
    srv = ui_server.Server(ctl)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    srv.seen_ping, srv.last_ping = True, time.time()
    original = srv.stopping.wait
    srv.stopping.wait = lambda timeout=None: original(0.05)       # poll quickly in the test
    watcher = threading.Thread(target=srv.watch_window, daemon=True)
    watcher.start()
    watcher.join(5)
    assert srv.stopping.is_set() and not watcher.is_alive()
    srv.server_close()


def test_second_launch_reuses_the_running_window(web):
    info = paths.data_dir() / "ui.json"
    info.parent.mkdir(parents=True, exist_ok=True)
    info.write_text(json.dumps({"port": web.port, "token": "s3cret-token", "pid": 1}))
    assert ui_server.existing_instance() == f"http://127.0.0.1:{web.port}/?t=s3cret-token"
    info.write_text(json.dumps({"port": web.port, "token": "stale", "pid": 1}))
    assert ui_server.existing_instance() is None
    info.unlink()
    assert ui_server.existing_instance() is None


def test_starting_the_server_never_does_a_dns_lookup(ctl, monkeypatch):
    """The stock HTTP server resolves its own name on start-up, which can hang on a slow network."""
    import socket

    def no_dns(*a, **k):
        raise AssertionError("the server tried a name lookup")

    monkeypatch.setattr(socket, "getfqdn", no_dns)
    monkeypatch.setattr(socket, "gethostbyaddr", no_dns)
    srv = ui_server.Server(ctl)
    assert srv.server_name == "127.0.0.1" and srv.port > 0
    srv.server_close()
