"""AI sorting with a model on this computer (Ollama): no key, and every failure falls back to folder rules."""

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from conftest import PDF, make_email

from filekeeper import config, paths, wizard
from filekeeper.mail import runner as runner_mod
from filekeeper.mail.ai import Classifier, OllamaClassifier, check_ollama, make_classifier, ollama_models
from filekeeper.mail.message import parse_message


class FakeOllama(ThreadingHTTPServer):
    def __init__(self):
        super().__init__(("127.0.0.1", 0), self.H)
        self.models = ["gemma3:12b", "llama3.1:8b"]
        self.answer = lambda body: {"message": {"content": json.dumps({"files": [
            {"index": 0, "category": "Financial", "subfolder": "Chase", "new_category": ""}]})}, "done_reason": "stop"}
        self.status = 200
        self.requests = []
        threading.Thread(target=self.serve_forever, daemon=True).start()

    @property
    def url(self):
        return f"http://127.0.0.1:{self.server_address[1]}"

    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def reply(self, code, obj):
            data = json.dumps(obj).encode()
            self.send_response(code)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):  # noqa: N802
            self.reply(200, {"models": [{"name": m} for m in self.server.models]})

        def do_POST(self):  # noqa: N802
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            self.server.requests.append((self.path, body))
            if self.server.status != 200:
                return self.reply(self.server.status, {"error": "nope"})
            self.reply(200, self.server.answer(body))


@pytest.fixture
def ollama():
    srv = FakeOllama()
    yield srv
    srv.shutdown()
    srv.server_close()


def settings(url, model="gemma3:12b"):
    return config.parse({"ai": {"enabled": True, "provider": "ollama", "ollama_url": url, "ollama_model": model}})[0].ai


@pytest.fixture
def msg():
    return parse_message(make_email(sender="Chase <a@chase.com>", subject="Statement",
                                    attachments=[("s.pdf", PDF, "application/pdf")]))


def test_sorts_with_a_local_model_and_sends_the_right_request(ollama, msg):
    clf = make_classifier(settings(ollama.url), None, None, "classic")
    assert isinstance(clf, OllamaClassifier)
    assert type(make_classifier(config.parse({})[0].ai, 'k', None, 'classic')) is Classifier
    [choice] = clf.classify(msg, msg.attachments)
    assert choice.path == "Financial/Chase"
    path, body = ollama.requests[0]
    assert path == "/api/chat" and body["model"] == "gemma3:12b" and body["stream"] is False
    assert body["options"]["temperature"] == 0 and body["format"]["properties"]["files"]       # a JSON schema, so output is constrained
    assert body["messages"][0]["role"] == "system" and "untrusted" in body["messages"][0]["content"]
    assert "Statement" in body["messages"][1]["content"]


def test_provider_is_validated_and_anthropic_stays_the_default():
    assert config.parse({})[0].ai.provider == "anthropic"
    with pytest.raises(config.ConfigError, match="ai.provider"):
        config.parse({"ai": {"provider": "skynet"}})
    with pytest.raises(config.ConfigError, match="ollama_url"):
        config.parse({"ai": {"ollama_url": "file:///etc/passwd"}})


def test_ollama_not_running_turns_ai_off_for_the_run_without_crashing(msg):
    clf = make_classifier(settings("http://127.0.0.1:9"), None, None, "classic")        # nothing listens on port 9
    assert clf.classify(msg, msg.attachments) == [None]
    assert not clf.active and "isn't running" in clf.disabled_reason
    assert clf.classify(msg, msg.attachments) == [None] and clf.calls == 1               # doesn't keep retrying


def test_missing_model_and_bad_answers_fall_back(ollama, msg):
    ollama.status = 404
    clf = make_classifier(settings(ollama.url, "nope:1b"), None, None, "classic")
    assert clf.classify(msg, msg.attachments) == [None] and "ollama pull nope:1b" in clf.disabled_reason
    ollama.status = 200
    for answer in ({"message": {"content": "not json"}}, {"message": {"content": "[1,2]"}},
                   {"message": {"content": "{}"}, "done_reason": "length"}, {"message": {"content": json.dumps(
                       {"files": [{"index": 0, "category": "Hacked", "subfolder": "", "new_category": ""}]})}}):
        ollama.answer = lambda body, a=answer: a
        clf = make_classifier(settings(ollama.url), None, None, "classic")
        assert clf.classify(msg, msg.attachments) == [None]                              # never an invalid folder


def test_checks_and_model_listing(ollama):
    assert ollama_models(ollama.url) == (["gemma3:12b", "llama3.1:8b"], None)
    assert check_ollama(settings(ollama.url)) is None
    assert "ollama pull qwen3:8b" in check_ollama(settings(ollama.url, "qwen3:8b"))
    models, error = ollama_models("http://127.0.0.1:9")
    assert models is None and "isn't running" in error


def test_run_uses_ollama_without_any_key(ollama, tmp_path, monkeypatch):
    monkeypatch.setattr(runner_mod.secrets, "anthropic_key", lambda: None)
    cfg, _ = config.parse({"ai": {"enabled": True, "provider": "ollama", "ollama_url": ollama.url},
                           "mail": {"root": str(tmp_path / "Saved"), "lookback_days": 30,
                                    "accounts": [{"name": "x", "provider": "folder", "path": str(tmp_path / "mail")}]}})
    (tmp_path / "mail" / "2026").mkdir(parents=True)
    from datetime import datetime, timedelta, timezone
    (tmp_path / "mail" / "2026" / "1.eml").write_bytes(make_email(
        sender="Chase <a@bank.example>", subject="Statement", date=datetime.now(timezone.utc) - timedelta(days=1),
        attachments=[("s.pdf", PDF, "application/pdf")]))
    from filekeeper.state import State
    stats = runner_mod.run_mail(cfg, State(), interactive=True)["x"]
    assert stats.error is None and stats.ai_calls == 1
    assert [p.relative_to(cfg.mail.root).parts[:2] for p in cfg.mail.root.rglob("s.pdf")] == [("Financial", "Chase")]


def test_window_turns_it_on_and_lists_models(ollama, tmp_path):
    from filekeeper.ui.api import Controller, UserError

    paths.config_file().parent.mkdir(parents=True, exist_ok=True)
    paths.config_file().write_text(wizard.base_config(tmp_path / "Saved", 30, 30), encoding="utf-8")
    config.set_value(paths.config_file(), "ai", "ollama_url", ollama.url)
    ctl = Controller()
    assert ctl.ai_models() == {"models": ["gemma3:12b", "llama3.1:8b"], "error": None}
    snap = ctl.set_ai(True, provider="ollama", model="llama3.1:8b")
    assert (snap["ai"]["enabled"], snap["ai"]["provider"], snap["ai"]["ollama_model"]) == (True, "ollama", "llama3.1:8b")
    assert snap["ai"]["has_key"] is False
    with pytest.raises(UserError, match="ollama pull"):
        ctl.set_ai(True, provider="ollama", model="missing:7b")
    with pytest.raises(UserError, match="Claude, ChatGPT or a model"):
        ctl.set_ai(True, provider="other")
