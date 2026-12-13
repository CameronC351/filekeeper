"""Updates: finding a newer release, refusing anything unsafe, and handing the download to each system's installer."""

import hashlib
import io
import json
import sys
import tarfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from filekeeper import cli, config, paths, updater, wizard
from filekeeper.state import State
from filekeeper.ui.api import Controller

PAYLOAD = b"installer-bytes" * 1000


def sums_for(files: dict[str, bytes]) -> str:
    return "".join(f"{hashlib.sha256(data).hexdigest()}  {name}\n" for name, data in files.items())


class FakeGitHub(ThreadingHTTPServer):
    """Serves release listings and download files like api.github.com / github.com do (including a redirect)."""

    def __init__(self):
        super().__init__(("127.0.0.1", 0), self.Handler)
        self.releases: list[dict] = []
        self.files: dict[str, bytes] = {}
        self.hits: list[str] = []
        self.redirect_to: str | None = None        # make asset downloads redirect somewhere
        threading.Thread(target=self.serve_forever, daemon=True).start()

    @property
    def url(self):
        return f"http://127.0.0.1:{self.server_address[1]}"

    def publish(self, tag, *, prerelease=False, with_sums=True, tamper=False, notes="Fixes and polish."):
        version = tag.lstrip("v")
        name = updater.asset_name(version)
        data = PAYLOAD
        sums = {name: data}
        assets = {name: data}
        if with_sums:
            assets[updater.SUMS_NAME] = sums_for({name: b"something else" if tamper else data}).encode()
        for fname, content in assets.items():
            self.files[f"/dl/{tag}/{fname}"] = content
        self.releases.insert(0, {
            "tag_name": tag, "prerelease": prerelease, "draft": False, "body": notes,
            "html_url": f"{self.url}/releases/{tag}",
            "assets": [{"name": n, "browser_download_url": f"{self.url}/dl/{tag}/{n}"} for n in assets],
        })
        return name, sums

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def send(self, code, body=b"", ctype="application/json", extra=None):
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            for k, v in (extra or {}).items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):  # noqa: N802
            srv = self.server
            srv.hits.append(self.path)
            path = self.path.split("?")[0]
            if path.endswith("/releases/latest"):
                stable = [r for r in srv.releases if not r["prerelease"]]
                return self.send(200, json.dumps(stable[0]).encode()) if stable else self.send(404, b"{}")
            if path.endswith("/releases"):
                return self.send(200, json.dumps(srv.releases).encode())
            if path in srv.files:
                if srv.redirect_to and not path.endswith(updater.SUMS_NAME):
                    return self.send(302, extra={"Location": srv.redirect_to})
                return self.send(200, srv.files[path], "application/octet-stream")
            self.send(404, b"{}")


@pytest.fixture
def gh(monkeypatch):
    srv = FakeGitHub()
    monkeypatch.setattr(updater, "API", srv.url)
    monkeypatch.setattr(updater, "EXTRA_ALLOWED_HOSTS", {"127.0.0.1"})
    monkeypatch.setattr(updater, "__version__", "1.4.0")
    yield srv
    srv.shutdown()
    srv.server_close()


@pytest.fixture
def cfg(tmp_path):
    root = tmp_path / "Saved"
    root.mkdir()
    paths.config_file().parent.mkdir(parents=True, exist_ok=True)
    paths.config_file().write_text(wizard.base_config(root, 30, 30), encoding="utf-8")
    return config.load()[0]


@pytest.fixture
def state():
    s = State()
    yield s
    s.close()


# --------------------------------------------------------------------------- versions


def test_version_ordering():
    order = ["1.4.0", "1.4.1-beta1", "1.4.1-beta2", "1.4.1-rc1", "1.4.1", "1.4.10", "1.5.0", "2.0.0"]
    assert sorted(order, key=updater.parse_version, reverse=True) == order[::-1]
    assert updater.is_newer("v1.4.1", "1.4.0") and not updater.is_newer("1.4.0", "1.4.0")
    assert not updater.is_newer("1.4.1-beta1", "1.4.1") and updater.is_newer("1.4.1", "1.4.1-beta1")
    assert not updater.is_newer("garbage", "1.4.0")
    with pytest.raises(ValueError):
        updater.parse_version("1.4")


def test_settings_validation():
    import tomllib

    cfg = config.parse(tomllib.loads('[updates]\nmode = "auto"\nchannel = "beta"\ncheck_hours = 6'))[0]
    assert (cfg.updates.mode, cfg.updates.channel, cfg.updates.check_hours) == ("auto", "beta", 6)
    assert config.parse({})[0].updates.mode == "notify"                       # asks first by default
    for bad, msg in [('mode = "sometimes"', "updates.mode"), ('channel = "nightly"', "updates.channel"),
                     ('repo = "no slash"', "owner/project"), ("check_hours = 0", "at least")]:
        with pytest.raises(config.ConfigError, match=msg):
            config.parse(tomllib.loads("[updates]\n" + bad))


# --------------------------------------------------------------------------- checking


def test_check_finds_newer_and_ignores_same_or_older(cfg, state, gh):
    assert updater.check(cfg, state, force=True)["available"] is False            # nothing published yet
    gh.publish("v1.3.0")
    assert updater.check(cfg, state, force=True)["available"] is False            # older
    gh.publish("v1.4.0")
    assert updater.check(cfg, state, force=True)["available"] is False            # same
    gh.publish("v1.5.0", notes="New things")
    info = updater.check(cfg, state, force=True)
    assert (info["available"], info["latest"], info["current"], info["notes"]) == (True, "1.5.0", "1.4.0", "New things")
    assert info["url"].endswith("/releases/v1.5.0")


def test_checks_at_most_once_a_day_unless_asked(cfg, state, gh):
    gh.publish("v1.5.0")
    t0 = 1_000_000.0
    assert updater.check(cfg, state, now=t0)["latest"] == "1.5.0"
    hits = len(gh.hits)
    assert updater.check(cfg, state, now=t0 + 3600)["latest"] == "1.5.0" and len(gh.hits) == hits
    assert updater.check(cfg, state, force=True, now=t0 + 3700) and len(gh.hits) > hits
    hits = len(gh.hits)
    updater.check(cfg, state, now=t0 + 3700 + 25 * 3600)
    assert len(gh.hits) > hits                                                     # a day later it looks again


def test_off_never_looks_unless_you_press_check(cfg, state, gh):
    config.set_value(cfg.path, "updates", "mode", "off")
    cfg = config.load()[0]
    gh.publish("v1.5.0")
    info = updater.check(cfg, state)
    assert info["available"] is False and gh.hits == []
    assert updater.check(cfg, state, force=True)["latest"] == "1.5.0"              # the Check now button still works


def test_beta_channel_sees_prereleases_and_stable_does_not(cfg, state, gh):
    gh.publish("v1.5.0")
    gh.publish("v1.6.0-beta1", prerelease=True)
    assert updater.check(cfg, state, force=True)["latest"] == "1.5.0"
    config.set_value(cfg.path, "updates", "channel", "beta")
    info = updater.check(config.load()[0], state)                                  # changing channel ignores the old answer
    assert (info["latest"], info["prerelease"]) == ("1.6.0-beta1", True)


def test_offline_or_broken_server_is_reported_not_raised(cfg, state, gh, monkeypatch):
    gh.publish("v1.5.0")
    updater.check(cfg, state, force=True)
    monkeypatch.setattr(updater, "API", "http://127.0.0.1:9")                      # nothing listens there
    info = updater.check(cfg, state, force=True)
    assert "Couldn't reach" in info["error"] and info["latest"] == "1.5.0"         # last known answer is kept


def test_skipping_a_version(cfg, state, gh):
    gh.publish("v1.5.0")
    updater.skip_version(state, "1.5.0")
    assert updater.check(cfg, state, force=True)["skipped"] is True
    gh.publish("v1.5.1")
    assert updater.check(cfg, state, force=True)["skipped"] is False               # the next one is offered again


# --------------------------------------------------------------------------- downloading safely


def release_dict(gh, tag="v1.5.0"):
    return updater._release_from_api(next(r for r in gh.releases if r["tag_name"] == tag)).to_dict()


def test_download_verifies_checksum(gh):
    name, _ = gh.publish("v1.5.0")
    seen = []
    pkg = updater.download(release_dict(gh), lambda got, total: seen.append((got, total)))
    assert pkg.name == name and pkg.read_bytes() == PAYLOAD
    assert seen and seen[-1][0] == len(PAYLOAD) and seen[-1][1] == len(PAYLOAD)


def test_download_refuses_tampered_missing_or_unlisted(gh):
    gh.publish("v1.5.0", tamper=True)
    with pytest.raises(updater.UpdateError, match="checksum doesn't match"):
        updater.download(release_dict(gh))
    assert not list((paths.data_dir() / "updates").glob("FileKeeper-*"))          # the bad file is deleted
    gh.publish("v1.5.1", with_sums=False)
    with pytest.raises(updater.UpdateError, match="no checksum file"):
        updater.download(release_dict(gh, "v1.5.1"))
    rel = release_dict(gh, "v1.5.1")
    rel["assets"] = {k: v for k, v in rel["assets"].items() if k == updater.SUMS_NAME}
    with pytest.raises(updater.UpdateError, match="no download for this computer"):
        updater.download(rel)


def test_download_will_not_follow_a_redirect_off_github(gh):
    gh.publish("v1.5.0")
    gh.redirect_to = "http://evil.example/steal.exe"
    with pytest.raises(updater.UpdateError, match="doesn't trust"):
        updater.download(release_dict(gh))
    assert not updater._allowed("http://api.github.com/x")                         # plain http is never fine
    assert not updater._allowed("https://github.com.evil.example/x")
    assert updater._allowed("https://objects.githubusercontent.com/x") and updater._allowed("https://github.com/x")


# --------------------------------------------------------------------------- who can update themselves


def fake_system(monkeypatch, platform, frozen=True):
    monkeypatch.setattr(sys, "platform", platform)
    monkeypatch.setattr(sys, "frozen", frozen, raising=False)


def test_source_installs_and_portable_copies_do_not_self_update(monkeypatch, tmp_path):
    how, why = updater.install_method()
    assert how is None and "source" in why                                          # running tests = not frozen
    fake_system(monkeypatch, "win32")
    monkeypatch.setattr(sys, "executable", str(tmp_path / "FileKeeper.exe"))
    assert updater.install_method()[0] is None and "portable" in updater.install_method()[1]
    (tmp_path / "unins000.exe").write_text("")
    assert updater.install_method() == ("installer", "")
    fake_system(monkeypatch, "darwin")
    app = tmp_path / "FileKeeper.app" / "Contents" / "MacOS"
    app.mkdir(parents=True)
    monkeypatch.setattr(sys, "executable", str(app / "FileKeeper"))
    assert updater.install_method() == ("app", "")


def test_info_says_when_a_release_has_no_download_for_this_computer(cfg, state, gh):
    gh.publish("v1.5.0")
    info = updater.check(cfg, state, force=True)
    assert info["available"] and info["can_install"] is False and "source" in info["install_problem"]   # not frozen here


# --------------------------------------------------------------------------- handing over to the installer


@pytest.fixture
def spawned(monkeypatch):
    calls = []
    monkeypatch.setattr(updater, "_spawn_detached", lambda cmd: calls.append(cmd))
    return calls


def test_windows_installer_runs_silently_for_the_right_user(monkeypatch, tmp_path, spawned):
    fake_system(monkeypatch, "win32")
    monkeypatch.setattr(sys, "executable", str(tmp_path / "Programs" / "FileKeeper" / "FileKeeper.exe"))
    monkeypatch.setenv("ProgramFiles", str(tmp_path / "Program Files"))
    pkg = tmp_path / "setup.exe"
    msg = updater.install(pkg, "installer", relaunch=True)
    [cmd] = spawned
    assert cmd[0] == str(pkg) and {"/SILENT", "/CURRENTUSER", "/CLOSEAPPLICATIONS", "/relaunch=1"} <= set(cmd)
    assert "/ALLUSERS" not in cmd and "closing" not in msg and "reopen" in msg
    spawned.clear()
    monkeypatch.setattr(sys, "executable", str(tmp_path / "Program Files" / "FileKeeper" / "FileKeeper.exe"))
    updater.install(pkg, "installer", relaunch=False)
    assert "/ALLUSERS" in spawned[0] and "/relaunch=0" in spawned[0]               # a machine-wide install stays machine-wide


@pytest.mark.skipif(sys.platform == "win32", reason="uses a shell script")
def test_mac_update_replaces_the_app_after_it_closes(monkeypatch, tmp_path, spawned):
    fake_system(monkeypatch, "darwin")
    apps = tmp_path / "Applications"
    (apps / "FileKeeper.app" / "Contents" / "MacOS").mkdir(parents=True)
    monkeypatch.setattr(sys, "executable", str(apps / "FileKeeper.app" / "Contents" / "MacOS" / "FileKeeper"))
    dmg = tmp_path / "FileKeeper.dmg"
    updater.install(dmg, "app", relaunch=True)
    [cmd] = spawned
    script = Path(cmd[1]).read_text()
    assert cmd[0] == "/bin/sh" and f'TARGET="{apps / "FileKeeper.app"}"' in script and f'DMG="{dmg}"' in script
    assert "kill -0 $PID" in script and "RELAUNCH=1" in script and "mv \"$TARGET\" \"$TARGET.old\"" in script
    assert (Path(cmd[1]).stat().st_mode & 0o777) == 0o700


def test_mac_update_opens_the_disk_image_when_it_cannot_replace_itself(monkeypatch, tmp_path, spawned):
    fake_system(monkeypatch, "darwin")
    locked = tmp_path / "Locked"
    (locked / "FileKeeper.app" / "Contents" / "MacOS").mkdir(parents=True)
    monkeypatch.setattr(sys, "executable", str(locked / "FileKeeper.app" / "Contents" / "MacOS" / "FileKeeper"))
    monkeypatch.setattr(updater.os, "access", lambda p, mode: False)
    opened = []
    monkeypatch.setattr(updater.subprocess, "run", lambda cmd, **kw: opened.append(cmd))
    with pytest.raises(updater.UpdateError, match="drag FileKeeper onto Applications"):
        updater.install(tmp_path / "x.dmg", "app", relaunch=True)
    assert opened == [["open", str(tmp_path / "x.dmg")]] and spawned == []


@pytest.mark.skipif(sys.platform == "win32", reason="uses a shell script")
def test_linux_update_unpacks_and_runs_its_installer(monkeypatch, tmp_path, spawned):
    fake_system(monkeypatch, "linux")
    pkg = tmp_path / "FileKeeper-1.5.0-linux-x64.tar.gz"
    with tarfile.open(pkg, "w:gz") as tf:
        data = b"#!/bin/sh\necho hi\n"
        info = tarfile.TarInfo("FileKeeper-1.5.0/install.sh")
        info.size, info.mode = len(data), 0o755
        tf.addfile(info, io.BytesIO(data))
    updater.install(pkg, "linux", relaunch=False)
    [cmd] = spawned
    script = Path(cmd[1]).read_text()
    assert "./install.sh" in script and str(tmp_path / "unpacked" / "FileKeeper-1.5.0") in script
    assert (tmp_path / "unpacked" / "FileKeeper-1.5.0" / "install.sh").exists()


def test_apply_never_installs_an_older_or_same_version(cfg, state, gh, monkeypatch, spawned):
    fake_system(monkeypatch, "linux")
    monkeypatch.setattr(sys, "executable", str(Path.home() / ".local/share/FileKeeper-app/FileKeeper"))
    gh.publish("v1.3.0")
    with pytest.raises(updater.UpdateError, match="newest version"):
        updater.apply(cfg, state, relaunch=False)
    assert spawned == []


# --------------------------------------------------------------------------- unattended runs


@pytest.fixture
def notices(monkeypatch):
    seen = []
    monkeypatch.setattr(updater, "notify", lambda title, text: seen.append((title, text)))
    return seen


def test_background_notifies_once_per_version(cfg, state, gh, notices):
    gh.publish("v1.5.0")
    assert "Update available" in updater.background(cfg, state, window_open=False)
    assert updater.background(cfg, state, window_open=False) is None and len(notices) == 1
    gh.publish("v1.5.1")
    updater.check(cfg, state, force=True)
    assert updater.background(cfg, state, window_open=False) and len(notices) == 2


def test_background_respects_skip_and_off(cfg, state, gh, notices):
    gh.publish("v1.5.0")
    updater.skip_version(state, "1.5.0")
    assert updater.background(cfg, state, window_open=False) is None and notices == []
    config.set_value(cfg.path, "updates", "mode", "off")
    assert updater.background(config.load()[0], state, window_open=False) is None


def test_auto_mode_installs_only_when_the_window_is_closed_and_gives_up_after_failures(cfg, state, gh, notices, monkeypatch):
    gh.publish("v1.5.0")
    config.set_value(cfg.path, "updates", "mode", "auto")
    cfg = config.load()[0]
    monkeypatch.setattr(updater, "install_method", lambda: ("installer", ""))
    applied = []
    monkeypatch.setattr(updater, "apply", lambda c, s, **kw: applied.append(kw) or "ok")
    assert "Updating" in updater.background(cfg, state, window_open=False) and applied == [{"relaunch": False}]
    applied.clear()
    assert updater.background(cfg, state, window_open=True) and applied == []       # window open: just tell them
    boom = []

    def failing(c, s, **kw):
        boom.append(1)
        raise updater.UpdateError("nope")

    monkeypatch.setattr(updater, "apply", failing)
    for _ in range(6):
        updater.background(cfg, state, window_open=False)
    assert len(boom) == updater.MAX_AUTO_FAILURES                                    # doesn't retry forever


# --------------------------------------------------------------------------- the window and the command line


def test_window_actions(cfg, gh, monkeypatch):
    ctl = Controller()
    gh.publish("v1.5.0")
    info = ctl.update_info(force=True)
    assert info["available"] and info["latest"] == "1.5.0"
    assert ctl.snapshot()["updates"]["mode"] == "notify"
    ctl.skip_update("1.5.0")
    assert ctl.update_info()["skipped"] is True
    snap = ctl.save_settings({"updates": {"mode": "auto", "channel": "beta"}})
    assert (snap["updates"]["mode"], snap["updates"]["channel"]) == ("auto", "beta")
    from filekeeper.ui.api import UserError

    with pytest.raises(UserError, match="mode must be one of"):
        ctl.save_settings({"updates": {"mode": "whenever"}})
    with pytest.raises(UserError, match="source"):
        ctl.install_update()                                                         # this copy can't update itself


def test_window_install_runs_as_a_job_and_closes_the_app(cfg, gh, monkeypatch):
    ctl = Controller()
    quit_calls = []
    ctl.request_quit = lambda: quit_calls.append(1)
    monkeypatch.setattr(updater, "install_method", lambda: ("installer", ""))
    monkeypatch.setattr(updater, "apply", lambda c, s, **kw: "The update is installing.")
    monkeypatch.setattr("filekeeper.ui.api.threading.Timer", lambda delay, fn: type("T", (), {"start": staticmethod(fn)}))
    ctl.install_update()
    deadline = time.time() + 5
    while ctl.job_status()["running"] or not ctl.job_status()["result"]:
        assert time.time() < deadline
        time.sleep(0.02)
    assert ctl.job_status()["result"] == {**ctl.job_status()["result"], "ok": True, "text": "The update is installing."}
    assert quit_calls == [1]
    monkeypatch.setattr(updater, "apply", lambda c, s, **kw: (_ for _ in ()).throw(updater.UpdateError("checksum")))
    ctl.install_update()
    while ctl.job_status()["running"]:
        time.sleep(0.02)
    assert ctl.job_status()["result"]["ok"] is False and quit_calls == [1]           # a failed update keeps the app open


def test_command_line(cfg, gh, capsys):
    assert cli.main(["update", "--check"]) == 0
    assert "No update has been published" in capsys.readouterr().out
    gh.publish("v1.5.0", notes="- Faster\n- Safer")
    assert cli.main(["update", "--check"]) == 0
    out = capsys.readouterr().out
    assert "1.5.0 is available (you have 1.4.0)" in out and "Faster" in out
    assert cli.main(["update", "-y"]) == 1                                           # not installable from source
    assert "source" in capsys.readouterr().out
    gh.releases.clear()
    gh.publish("v1.4.0")
    assert cli.main(["update"]) == 0 and "newest version" in capsys.readouterr().out
