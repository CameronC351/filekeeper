"""Upload destinations: settings, what gets sent (and what never does), folders, rclone services, MediaFire."""

import hashlib
import json
import os
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse

import pytest

from filekeeper import config, paths, secrets, uploads, wizard
from filekeeper.backup import BackupError
from filekeeper.config import ConfigError, UploadTarget
from filekeeper.mediafire import MediaFire, MediaFireError
from filekeeper.state import State
from filekeeper.ui.api import Controller, UserError

posix = pytest.mark.skipif(sys.platform == "win32", reason="uses a shell-style stand-in program")


def parse(text):
    import tomllib

    return config.parse(tomllib.loads(text))[0]


@pytest.fixture
def cfg(tmp_path):
    root = tmp_path / "Saved"
    root.mkdir()
    paths.config_file().parent.mkdir(parents=True, exist_ok=True)
    paths.config_file().write_text(wizard.base_config(root, 30, 30), encoding="utf-8")
    return config.load()[0]


def old(path: Path, name: str = "x", data: bytes = b"data") -> Path:
    """A saved file old enough to be sent (very recent files may still be being written)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    past = time.time() - 3600
    os.utime(path, (past, past))
    return path


def fill(cfg):
    root = cfg.mail.root
    old(root / "Documents/2026/report.pdf", data=b"report")
    old(root / "Receipts/Amazon/2026/shop receipt.pdf", data=b"receipt")
    old(root / "FileKeeper index.csv", data=b"index")
    old(root / "_Quarantine/2026/budget.xlsm.unsafe", data=b"HELD")
    old(root / "FileKeeper safety log.csv", data=b"log")
    old(root / ".DS_Store", data=b"junk")
    old(root / "Thumbs.db", data=b"junk")
    old(root / "Documents/~$lock.docx", data=b"junk")


def target(cfg_, **kw) -> UploadTarget:
    return UploadTarget(name=kw.pop("name", "T"), **kw)


# --------------------------------------------------------------------------- settings


def test_upload_settings_round_trip_and_validation():
    t = UploadTarget(name="My Drive", kind="rclone", provider="drive", service="Google Drive", remote="fk-my-drive",
                     path="FileKeeper", only_new_since=1700000000.4, exclude=["*.tmp"], enabled=False)
    text = config.upload_block(t)
    cfg = parse(text)
    got = cfg.uploads[0]
    assert (got.name, got.kind, got.provider, got.remote, got.path, got.enabled) == (
        "My Drive", "rclone", "drive", "fk-my-drive", "FileKeeper", False)
    assert got.only_new_since == 1700000000 and got.exclude == ["*.tmp"]
    assert config.upload_block(got) == text

    for bad, msg in [('[[upload]]\nname = "a"\nkind = "ftp"\n', "kind must be"),
                     ('[[upload]]\nname = "a"\nkind = "rclone"\n', "remote is required"),
                     ('[[upload]]\nname = "a"\nkind = "folder"\npath = "relative"\n', "full folder path"),
                     ('[[upload]]\nname = "a"\nkind = "mediafire"\n', "needs email and app_id"),
                     ('[[upload]]\nname = "a"\nkind = "rclone"\nremote = "r"\npath = "../x"\n', "'..'"),
                     ('[[upload]]\nname = "a/b"\nkind = "rclone"\nremote = "r"\n', "may only use"),
                     ('[[upload]]\nname = "a"\nremote = "r"\n[[upload]]\nname = "a"\nremote = "r"\n', "same name")]:
        with pytest.raises(ConfigError, match=msg):
            parse(bad)
    assert parse('[[upload]]\nname = "a"\nremote = "r"\npath = "/FileKeeper/x/"\n').uploads[0].path == "FileKeeper/x"


def test_removing_one_destination_keeps_the_others(cfg):
    for name in ("One", "Two"):
        config.append_block(paths.config_file(), config.upload_block(
            UploadTarget(name=name, kind="rclone", remote="r-" + name, provider="drive")))
    assert config.remove_block(paths.config_file(), "[[upload]]", "One")
    assert [u.name for u in config.load()[0].uploads] == ["Two"]
    assert not config.remove_block(paths.config_file(), "[[upload]]", "One")


# --------------------------------------------------------------------------- what is sent


def test_exclusion_patterns():
    pats = ["/_Quarantine/**", "*.unsafe", "/FileKeeper safety log.csv", ".DS_Store", "~$*"]
    for rel in ["_Quarantine/2026/a.pdf", "_Quarantine", "x.pdf.unsafe", "A/b/c.unsafe", "FileKeeper safety log.csv",
                ".DS_Store", "A/.DS_Store", "A/~$lock.docx"]:
        assert uploads.is_excluded(rel, pats), rel
    for rel in ["Documents/_Quarantine/a.pdf", "FileKeeper index.csv", "Documents/safety log.csv", "_Quarantine2/a.pdf",
                "Receipts/a.pdf"]:
        assert not uploads.is_excluded(rel, pats), rel


def test_held_and_blocked_files_are_never_pending(cfg):
    fill(cfg)
    st = State()
    names = sorted(rel for rel, *_ in uploads.pending_files(cfg, target(cfg), st))
    assert names == ["Documents/2026/report.pdf", "FileKeeper index.csv", "Receipts/Amazon/2026/shop receipt.pdf"]
    # a custom quarantine folder name is honoured too
    cfg.safety.quarantine_folder = "Held"
    old(cfg.mail.root / "Held/x.pdf")
    assert "Held/x.pdf" not in [rel for rel, *_ in uploads.pending_files(cfg, target(cfg), st)]


def test_symlinks_and_fresh_files_are_skipped(cfg, tmp_path):
    outside = tmp_path / "secret.txt"
    outside.write_text("private")
    (cfg.mail.root / "link.txt").symlink_to(outside)
    (cfg.mail.root / "linkdir").symlink_to(tmp_path, target_is_directory=True)
    (cfg.mail.root / "fresh.pdf").write_bytes(b"being written")           # modified just now
    old(cfg.mail.root / "ok.pdf")
    assert [rel for rel, *_ in uploads.pending_files(cfg, target(cfg), State())] == ["ok.pdf"]


def test_only_files_since_setup_and_changed_files_are_sent(cfg):
    st = State()
    a = old(cfg.mail.root / "a.pdf", data=b"1")
    since = time.time() - 600
    t = target(cfg, only_new_since=since)
    assert uploads.pending_files(cfg, t, st) == []                           # saved before the destination existed
    new = cfg.mail.root / "b.pdf"
    new.write_bytes(b"2")
    os.utime(new, (time.time() - 100, time.time() - 100))
    pending = uploads.pending_files(cfg, t, st)
    assert [p[0] for p in pending] == ["b.pdf"]
    st.record_uploaded("T", [(rel, size, mtime) for rel, _, size, mtime in pending])
    assert uploads.pending_files(cfg, t, st) == []
    new.write_bytes(b"22")                                                    # edited later: sent again
    os.utime(new, (time.time() - 50, time.time() - 50))
    assert [p[0] for p in uploads.pending_files(cfg, t, st)] == ["b.pdf"]
    assert a.exists()


# --------------------------------------------------------------------------- folder destinations


def test_folder_destination_copies_once_and_never_overwrites(cfg, tmp_path):
    fill(cfg)
    drive = tmp_path / "drive"
    made = uploads.create_target(cfg, "folder", {"folder": str(drive)}, name="Drive")
    assert made.kind == "folder" and made.provider == "folder" and made.service == "Folder"
    cfg = config.load()[0]
    st = State()
    [res] = uploads.run_uploads(cfg, st)
    assert (res.status, res.uploaded) == ("ok", 3)
    sent = sorted(p.relative_to(drive).as_posix() for p in drive.rglob("*") if p.is_file())
    assert sent == ["Documents/2026/report.pdf", "FileKeeper index.csv", "Receipts/Amazon/2026/shop receipt.pdf"]
    assert (drive / "Documents/2026/report.pdf").read_bytes() == b"report"
    assert uploads.run_uploads(cfg, st)[0].detail == "nothing new"
    # something else already sits at that path: it is left alone and the new file gets a numbered name
    (drive / "Documents/2026/report.pdf").write_bytes(b"MINE")
    edited = cfg.mail.root / "Documents/2026/report.pdf"
    edited.write_bytes(b"report v2")
    os.utime(edited, (time.time() - 30, time.time() - 30))
    uploads.run_uploads(cfg, st)
    assert (drive / "Documents/2026/report.pdf").read_bytes() == b"MINE"
    assert (drive / "Documents/2026/report (1).pdf").read_bytes() == b"report v2"


def test_folder_must_not_be_the_attachments_folder_or_unplugged(cfg, tmp_path, monkeypatch):
    for bad in (cfg.mail.root, cfg.mail.root / "Sub", tmp_path):                # equal, inside, or containing it
        with pytest.raises(BackupError, match="attachments folder"):
            uploads.create_target(cfg, "folder", {"folder": str(bad)})
    with pytest.raises(BackupError, match="full folder path"):
        uploads.create_target(cfg, "folder", {"folder": "relative/dir"})
    drive = tmp_path / "ext"
    uploads.create_target(cfg, "folder", {"folder": str(drive)}, name="Ext")
    cfg = config.load()[0]
    monkeypatch.setattr(uploads, "volume_missing", lambda p: Path("E:/"))
    [res] = uploads.run_uploads(cfg, State())
    assert res.status == "skipped" and "isn't connected" in res.detail


# --------------------------------------------------------------------------- rclone services (stand-in program)

FAKE = r'''#!__PY__
import json, os, sys, shutil, re
args = sys.argv[1:]
conf = None
if args[:1] == ["--config"]:
    conf, args = args[1], args[2:]
log = os.environ["FAKE_LOG"]
with open(log, "a") as fh:
    fh.write(json.dumps(args) + "\n")
def sections():
    return re.findall(r"(?m)^\[(.+?)\]", open(conf).read()) if conf and os.path.exists(conf) else []
cmd = args[0]
if cmd == "obscure":
    print("obs:" + sys.stdin.read()[::-1])
elif cmd == "listremotes":
    print("".join(s + ":\n" for s in sections()))
elif cmd in ("mkdir", "lsd"):
    if os.environ.get("FAKE_FAIL") == "auth":
        sys.stderr.write("2026/01/01 ERROR : Failed to create file system: 401 Unauthorized\n"); sys.exit(1)
elif cmd == "copy":
    if os.environ.get("FAKE_FAIL") == "copy":
        sys.stderr.write("2026/01/01 ERROR : boom: couldn't copy\n"); sys.exit(1)
    src, dest = args[1], args[2]
    listing = args[args.index("--files-from-raw") + 1]
    out = os.path.join(os.environ["FAKE_DEST"], dest.replace(":", "/"))
    for rel in open(listing, encoding="utf-8").read().splitlines():
        if rel:
            os.makedirs(os.path.dirname(os.path.join(out, rel)), exist_ok=True)
            shutil.copy2(os.path.join(src, rel), os.path.join(out, rel))
elif cmd == "config" and args[1] == "delete":
    text = open(conf).read() if os.path.exists(conf) else ""
    open(conf, "w").write(re.sub(r"(?ms)^\[" + re.escape(args[2]) + r"\]\n.*?(?=^\[|\Z)", "", text))
elif cmd == "config" and args[1] in ("create", "reconnect"):
    print("2026/01/01 NOTICE: If your browser doesn't open automatically go to the following link: http://127.0.0.1:53682/auth?state=abc123")
    sys.stdout.flush()
    if os.environ.get("FAKE_FAIL") == "signin":
        print("Failed to configure token: user cancelled"); sys.exit(1)
    if args[1] == "create":
        with open(conf, "a") as fh:
            fh.write("\n[%s]\ntype = %s\ntoken = {\"x\":1}\n" % (args[2], args[3]))
sys.exit(0)
'''


@pytest.fixture
def rclone(tmp_path, monkeypatch):
    prog = tmp_path / "fake-rclone"
    prog.write_text(FAKE.replace("__PY__", sys.executable))
    prog.chmod(0o755)
    monkeypatch.setenv("FAKE_LOG", str(tmp_path / "rclone-calls.log"))
    monkeypatch.setenv("FAKE_DEST", str(tmp_path / "cloud"))
    monkeypatch.setattr(uploads, "find_rclone", lambda cfg=None: str(prog))
    (tmp_path / "rclone-calls.log").write_text("")

    class Fake:
        cloud = tmp_path / "cloud"

        def calls(self):
            return [json.loads(line) for line in (tmp_path / "rclone-calls.log").read_text().splitlines()]

    return Fake()


@posix
def test_password_service_is_tested_obscured_and_uploaded(cfg, rclone):
    fill(cfg)
    t = uploads.create_target(cfg, "webdav", {"url": "https://dav.example", "vendor": "other", "user": "al",
                                               "pass": "my pass"}, path="FileKeeper/Mail")
    assert (t.kind, t.remote, t.path, t.provider) == ("rclone", "fk-webdav", "FileKeeper/Mail", "webdav")
    conf = paths.rclone_config_file().read_text()
    assert "pass = obs:ssap ym" in conf and "my pass" not in conf              # only the protected form is stored
    assert oct(paths.rclone_config_file().stat().st_mode & 0o777) == "0o600"
    assert not any("my pass" in " ".join(c) for c in rclone.calls())             # never on a command line
    assert ["mkdir", "fk-webdav:FileKeeper/Mail"] in rclone.calls()              # connection tested by making the folder
    cfg = config.load()[0]
    st = State()
    [res] = uploads.run_uploads(cfg, st)
    assert (res.status, res.uploaded) == ("ok", 3)
    sent = sorted(p.relative_to(rclone.cloud / "fk-webdav/FileKeeper/Mail").as_posix()
                  for p in rclone.cloud.rglob("*") if p.is_file())
    assert sent == ["Documents/2026/report.pdf", "FileKeeper index.csv", "Receipts/Amazon/2026/shop receipt.pdf"]
    copy = next(c for c in rclone.calls() if c[0] == "copy")
    assert copy[1] == str(cfg.mail.root) and copy[2] == "fk-webdav:FileKeeper/Mail"
    assert uploads.run_uploads(cfg, st)[0].detail == "nothing new"


@posix
def test_failed_connection_leaves_nothing_behind(cfg, rclone, monkeypatch):
    monkeypatch.setenv("FAKE_FAIL", "auth")
    before = paths.config_file().read_text()
    with pytest.raises(BackupError, match="username or password"):
        uploads.create_target(cfg, "sftp", {"host": "h", "user": "u", "pass": "p"}, name="Box")
    assert paths.config_file().read_text() == before
    assert "fk-box" not in paths.rclone_config_file().read_text()
    with pytest.raises(BackupError, match="Backblaze|Key ID|required"):
        uploads.create_target(cfg, "b2", {"account": "", "key": ""})
    with pytest.raises(BackupError, match="bucket"):
        uploads.create_target(cfg, "s3", {"provider": "AWS", "access_key_id": "a", "secret_access_key": "b"}, path="")


@posix
def test_two_destinations_with_the_same_service_get_separate_names(cfg, rclone):
    a = uploads.create_target(cfg, "dropbox", {}, name=None)
    b = uploads.create_target(config.load()[0], "dropbox", {}, name=None)
    assert (a.name, b.name) == ("Dropbox", "Dropbox 2") and a.remote != b.remote
    assert [u.name for u in config.load()[0].uploads] == ["Dropbox", "Dropbox 2"]


@posix
def test_browser_sign_in_reports_the_link_and_failures(cfg, rclone, monkeypatch):
    seen = []
    t = uploads.create_target(cfg, "drive", {}, on_url=seen.append)
    assert seen == ["http://127.0.0.1:53682/auth?state=abc123"]
    create = next(c for c in rclone.calls() if c[:2] == ["config", "create"])
    assert create[2:] == ["fk-google-drive", "drive", "scope=drive.file"]          # only files FileKeeper makes
    assert t.name == "Google Drive"
    monkeypatch.setenv("FAKE_FAIL", "signin")
    with pytest.raises(BackupError, match="could not finish signing in"):
        uploads.create_target(config.load()[0], "onedrive", {})
    assert "fk-onedrive" not in paths.rclone_config_file().read_text()
    assert [u.name for u in config.load()[0].uploads] == ["Google Drive"]


@posix
def test_failed_copy_is_reported_and_retried_next_time(cfg, rclone, monkeypatch):
    fill(cfg)
    uploads.create_target(cfg, "dropbox", {})
    cfg = config.load()[0]
    st = State()
    monkeypatch.setenv("FAKE_FAIL", "copy")
    [res] = uploads.run_uploads(cfg, st)
    assert res.status == "error" and "couldn't copy" in res.detail and st.uploaded_count("Dropbox") == 0
    assert st.last_run("upload", "Dropbox").status == "error"
    monkeypatch.delenv("FAKE_FAIL")
    [res] = uploads.run_uploads(cfg, st)
    assert (res.status, res.uploaded) == ("ok", 3) and st.last_run("upload", "Dropbox").status == "ok"


@posix
def test_reconnect_and_remove(cfg, rclone, monkeypatch):
    t = uploads.create_target(cfg, "mega", {"user": "me@x.com", "pass": "pw1"})
    cfg = config.load()[0]
    uploads.reconnect_target(cfg, t, {"user": "me@x.com", "pass": "pw2"})
    assert "obs:2wp" in paths.rclone_config_file().read_text() and "obs:1wp" not in paths.rclone_config_file().read_text()
    st = State()
    st.record_uploaded("MEGA", [("a", 1, 1)])
    assert uploads.remove_target(cfg, "MEGA", st)
    assert not config.load()[0].uploads and "fk-mega" not in paths.rclone_config_file().read_text()
    assert st.uploaded_count("MEGA") == 0
    assert not uploads.remove_target(config.load()[0], "MEGA", st)            # already gone


def test_friendly_messages():
    assert "rejected" in uploads.friendly("read metadata failed: 401 Unauthorized")
    assert "reach the server" in uploads.friendly("dial tcp: lookup dav.example: no such host")
    assert uploads.friendly("something odd") == "something odd"


# --------------------------------------------------------------------------- MediaFire (fake server built from the documented API)


class FakeMediaFire(ThreadingHTTPServer):
    def __init__(self):
        super().__init__(("127.0.0.1", 0), self.Handler)
        self.folders: dict[str, str] = {}          # path → key
        self.files: dict[tuple[str, str], bytes] = {}
        self.requests: list[dict] = []
        self.logins = 0
        self.expire_next = False
        self.polls: dict[str, int] = {}
        self.refuse_login = False
        threading.Thread(target=self.serve_forever, daemon=True).start()

    @property
    def url(self):
        return f"http://127.0.0.1:{self.server_address[1]}"

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def reply(self, **fields):
            body = json.dumps({"response": {"result": "Success", **fields}}).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def error(self, code, message):
            body = json.dumps({"response": {"result": "Error", "error": code, "message": message}}).encode()
            self.send_response(400)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self):  # noqa: N802
            srv = self.server
            url = urlparse(self.path)
            query = {k: v[0] for k, v in parse_qs(url.query).items()}
            raw = self.rfile.read(int(self.headers.get("Content-Length", 0)))
            form = {k: v[0] for k, v in parse_qs(raw.decode("utf-8", "ignore")).items()} if \
                "x-www-form-urlencoded" in (self.headers.get("Content-Type") or "") else {}
            srv.requests.append({"path": url.path, "query": query, "form": form, "headers": dict(self.headers), "len": len(raw)})
            if url.path.endswith("get_session_token.php"):
                expected = hashlib.sha1((form["email"] + form["password"] + form["application_id"] + "KEY").encode()).hexdigest()
                if srv.refuse_login or form.get("signature") != expected:
                    return self.error(127, "invalid signature")
                srv.logins += 1
                return self.reply(session_token=f"tok{srv.logins}")
            token = query.get("session_token", "")
            if not token or (srv.expire_next and token == f"tok{srv.logins}"):
                srv.expire_next = False
                return self.error(105, "invalid session token")
            if url.path.endswith("folder/get_info.php"):
                path = query["folder_path"]
                return self.reply(folder_info={"folderkey": srv.folders[path]}) if path in srv.folders \
                    else self.error(259, "invalid folder path")
            if url.path.endswith("folder/create.php"):
                parent = next((p for p, k in srv.folders.items() if k == query.get("parent_key")), "")
                path = (parent + "/" if parent else "") + query["foldername"]
                srv.folders.setdefault(path, f"key{len(srv.folders) + 1}")
                return self.reply(folder_key=srv.folders[path])
            if url.path.endswith("upload/simple.php"):
                srv.files[(query.get("folder_key", ""), unquote(self.headers["x-filename"]))] = raw
                return self.reply(doupload={"result": "0", "key": "upk" + str(len(srv.files))})
            if url.path.endswith("poll_upload.php"):
                n = srv.polls[query["key"]] = srv.polls.get(query["key"], 0) + 1
                done = {"result": "0", "status": "99", "fileerror": "", "quickkey": "qk1"}
                return self.reply(doupload=done if n > 1 else {"result": "0", "status": "17"})
            self.error(1, "unknown call")


@pytest.fixture
def mf_server(monkeypatch):
    srv = FakeMediaFire()
    monkeypatch.setattr("filekeeper.mediafire.BASE", srv.url)
    monkeypatch.setattr("filekeeper.mediafire.POLL_SECONDS", 0)
    real_init = MediaFire.__init__

    def init(self, *a, **kw):
        kw.setdefault("base", srv.url)
        real_init(self, *a, **kw)

    monkeypatch.setattr(MediaFire, "__init__", init)
    yield srv
    srv.shutdown()
    srv.server_close()


def test_mediafire_login_signature_and_password_in_body(mf_server):
    client = MediaFire("me@x.com", "pw", "APP", "KEY")
    client.login()
    req = mf_server.requests[0]
    assert req["form"]["password"] == "pw" and "pw" not in json.dumps(req["query"])
    assert req["form"]["token_version"] == "1" and req["form"]["application_id"] == "APP"
    with pytest.raises(MediaFireError, match="invalid signature") as exc:
        MediaFire("me@x.com", "pw", "APP", "WRONGKEY").login()
    assert exc.value.code == 127


def test_mediafire_creates_folders_uploads_and_waits(mf_server, tmp_path):
    f = tmp_path / "résumé 1.pdf"
    f.write_bytes(b"hello world")
    client = MediaFire("me@x.com", "pw", "APP", "KEY")
    quick = client.upload(f, ("FileKeeper", "Documents", "2026"))
    assert quick == "qk1"
    assert set(mf_server.folders) == {"FileKeeper", "FileKeeper/Documents", "FileKeeper/Documents/2026"}
    up = next(r for r in mf_server.requests if r["path"].endswith("simple.php"))
    assert up["headers"]["x-filehash"] == hashlib.sha256(b"hello world").hexdigest()
    assert up["headers"]["x-filesize"] == "11" and unquote(up["headers"]["x-filename"]) == "résumé 1.pdf"
    assert up["query"]["folder_key"] == mf_server.folders["FileKeeper/Documents/2026"]
    assert up["len"] == 11 and "pw" not in json.dumps(up["query"])
    assert next(iter(mf_server.files.values())) == b"hello world"
    client.upload(f, ("FileKeeper", "Documents", "2026"))                       # folders are remembered, not remade
    assert sum(r["path"].endswith("create.php") for r in mf_server.requests) == 3


def test_mediafire_signs_in_again_when_the_token_expires(mf_server, tmp_path):
    f = tmp_path / "a.txt"
    f.write_bytes(b"a")
    client = MediaFire("me@x.com", "pw", "APP", "KEY")
    client.login()
    mf_server.expire_next = True
    client.upload(f, ("FileKeeper",))
    assert mf_server.logins == 2


def test_mediafire_destination_end_to_end(cfg, mf_server):
    fill(cfg)
    with pytest.raises(BackupError, match="MediaFire said"):
        uploads.create_target(cfg, "mediafire", {"email": "me@x.com", "password": "pw", "app_id": "APP", "api_key": "BAD"})
    assert not config.load()[0].uploads and secrets.get("upload:MediaFire") is None
    t = uploads.create_target(cfg, "mediafire", {"email": "me@x.com", "password": "pw", "app_id": "APP", "api_key": "KEY"})
    assert (t.kind, t.email, t.app_id, t.path) == ("mediafire", "me@x.com", "APP", "FileKeeper")
    assert secrets.get("upload:MediaFire") == "pw" and secrets.get("upload-key:MediaFire") == "KEY"
    text = paths.config_file().read_text()
    assert "pw" not in text.split("[[upload]]")[1] and "KEY" not in text                 # secrets stay out of the settings file
    cfg = config.load()[0]
    st = State()
    [res] = uploads.run_uploads(cfg, st)
    assert (res.status, res.uploaded) == ("ok", 3)
    names = sorted(name for _, name in mf_server.files)
    assert names == ["FileKeeper index.csv", "report.pdf", "shop receipt.pdf"]
    assert uploads.run_uploads(cfg, st)[0].detail == "nothing new"
    # one file failing doesn't lose the rest, and it is retried next time
    old(cfg.mail.root / "Docs/new.pdf", data=b"new")
    old(cfg.mail.root / "Docs/bad.pdf", data=b"bad")
    orig = MediaFire.upload

    def flaky(self, local, folder, **kw):
        if local.name == "bad.pdf":
            raise MediaFireError("storage full", 162)
        return orig(self, local, folder, **kw)

    MediaFire.upload = flaky
    try:
        [res] = uploads.run_uploads(cfg, st)
    finally:
        MediaFire.upload = orig
    assert (res.status, res.uploaded, res.failed) == ("partial", 1, 1) and "storage full" in res.detail
    [res] = uploads.run_uploads(cfg, st)
    assert (res.status, res.uploaded) == ("ok", 1)
    uploads.remove_target(cfg, "MediaFire", st)
    assert secrets.get("upload:MediaFire") is None and secrets.get("upload-key:MediaFire") is None


# --------------------------------------------------------------------------- the app window's actions


def test_window_actions(cfg, tmp_path):
    ctl = Controller()
    drive = tmp_path / "usb"
    assert ctl.add_upload("folder", {"folder": str(drive)}, name="USB")["name"] == "USB"
    snap = ctl.snapshot()
    assert [u["name"] for u in snap["uploads"]] == ["USB"] and snap["uploads"][0]["kind"] == "folder"
    ids = {p["id"] for p in snap["upload_providers"]}
    assert ids >= {"drive", "onedrive", "dropbox", "mediafire", "webdav", "folder"}
    assert not any("rtype" in p or "extra" in p for p in snap["upload_providers"])            # internals stay internal
    with pytest.raises(UserError, match="browser"):
        ctl.add_upload("drive", {})
    with pytest.raises(UserError, match="doesn't use a browser"):
        ctl.start_upload_signin("folder")
    with pytest.raises(UserError, match="Unknown service"):
        ctl.add_upload("nope", {})
    old(cfg.mail.root / "a.pdf")
    ctl.run("upload")
    deadline = time.time() + 10
    while ctl.job_status()["running"] or not ctl.job_status()["result"]:
        assert time.time() < deadline
        time.sleep(0.05)
    assert ctl.job_status()["result"]["ok"] and (drive / "a.pdf").exists()
    assert ctl.snapshot()["uploads"][0]["sent_total"] == 1
    ctl.set_upload_enabled("USB", False)
    assert ctl.snapshot()["uploads"][0]["enabled"] is False
    with pytest.raises(UserError, match="Add an upload destination"):
        ctl.run("upload")
    ctl.remove_upload("USB")
    assert ctl.snapshot()["uploads"] == []
    with pytest.raises(UserError, match="No such destination"):
        ctl.remove_upload("USB")


@posix
def test_window_browser_sign_in_flow(cfg, rclone):
    ctl = Controller()
    started = ctl.start_upload_signin("dropbox", "Mail", include_existing=False)
    assert started["status"] == "waiting"
    deadline = time.time() + 10
    while ctl.upload_signin_status()["status"] == "waiting":
        assert time.time() < deadline
        time.sleep(0.05)
    status = ctl.upload_signin_status()
    assert status["status"] == "ok" and status["url"].startswith("http://127.0.0.1:53682/")
    [t] = config.load()[0].uploads
    assert (t.name, t.path) == ("Dropbox", "Mail") and t.only_new_since > 0          # "only new files" was honoured


def test_mail_check_also_uploads(cfg, tmp_path):
    from conftest import PDF, make_email

    mail = tmp_path / "mail"
    mail.mkdir()
    (mail / "1.eml").write_bytes(make_email(sender="a@school.edu", subject="Report",
                                            attachments=[("report.pdf", PDF, "application/pdf")]))
    ctl = Controller()
    ctl.save_settings({"lookback_days": 3650})
    ctl.add_local("folder", str(mail))
    ctl.add_upload("folder", {"folder": str(tmp_path / "usb")}, name="USB")
    ctl.run("mail")
    deadline = time.time() + 20
    while ctl.job_status()["running"] or not ctl.job_status()["result"]:
        assert time.time() < deadline
        time.sleep(0.05)
    result = ctl.job_status()["result"]
    assert result["ok"], result
    assert "USB" in result["text"]
    assert [p.name for p in (tmp_path / "usb").rglob("*.pdf")] == ["report.pdf"]       # saved, then sent straight away
