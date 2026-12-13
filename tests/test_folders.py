"""Sorting into folders that already exist, and into new ones only when needed."""

import json
from datetime import datetime, timedelta, timezone

import anthropic
import httpx2
import pytest
from conftest import PDF, make_email

from filekeeper import config
from filekeeper.mail import runner as runner_mod
from filekeeper.mail.ai import Choice, Classifier
from filekeeper.mail.folders import FolderIndex, norm
from filekeeper.mail.message import parse_message
from filekeeper.mail.runner import run_mail
from filekeeper.state import State

RECENT = datetime.now(timezone.utc) - timedelta(days=2)
YEAR = RECENT.astimezone().year


def tree(root, *folders):
    for f in folders:
        (root / f).mkdir(parents=True, exist_ok=True)
    return root


# --------------------------------------------------------------------------- the index


def test_scan_skips_years_quarantine_hidden_and_files(tmp_path):
    tree(tmp_path, "Taxes/2024", "Taxes/2025", "Receipts/Amazon/2025", ".git", "_Quarantine/2025", "2023", "$RECYCLE.BIN",
         "Work/Clients")
    (tmp_path / "Notes").write_text("a file, not a folder")
    idx = FolderIndex(tmp_path)
    assert idx.paths == ["Receipts", "Receipts/Amazon", "Taxes", "Work", "Work/Clients"]
    assert idx.top_level() == ["Receipts", "Taxes", "Work"] and idx.subfolders("Receipts") == ["Amazon"]


def test_scan_is_bounded_and_survives_a_missing_root(tmp_path):
    assert FolderIndex(tmp_path / "nope").paths == []
    tree(tmp_path, "a/b/c/d")                                              # only two levels are read
    assert FolderIndex(tmp_path).paths == ["a", "a/b"]


def test_resolve_reuses_existing_spelling_and_reports_new_parts(tmp_path):
    tree(tmp_path, "Receipts & Invoices/Amazon", "Taxes")
    idx = FolderIndex(tmp_path)
    assert idx.resolve("receipts and invoices/amazon") == ("Receipts & Invoices/Amazon", True)
    assert idx.resolve("TAXES") == ("Taxes", True) and idx.resolve("Tax") == ("Taxes", True)
    assert idx.resolve("Taxes/Federal") == ("Taxes/Federal", False)
    assert idx.resolve("Car/Insurance") == ("Car/Insurance", False)
    assert idx.existing_prefix("Taxes/Federal") == "Taxes" and idx.existing_prefix("Car/Insurance") == ""
    idx.add("Car/Insurance")
    assert idx.contains("car/insurance") and idx.resolve("CAR") == ("Car", True)
    assert norm("Bank-of-America") == norm("bank of america") and norm("Receipts & Invoices") == norm("receipts and invoice")


@pytest.mark.parametrize("name,email,expected", [
    ("Chase", "no-reply@chase.com", "Chase"),
    ("Amazon.com Orders", "ship-confirm@email.amazon.com", "Receipts/Amazon"),
    ("Bank of America", "alerts@ealerts.bankofamerica.com", "Bank of America"),
    ("Target", "orders@target.com", None),                                  # "art"-style substrings never match
    ("Random Person", "rp@gmail.com", None),
    ("Lincoln High", "office@lincolnhigh.edu", "Schools/Lincoln High"),
])
def test_match_sender(tmp_path, name, email, expected):
    tree(tmp_path, "Chase", "Receipts/Amazon", "Bank of America", "Schools/Lincoln High", "Art", "Documents", "Other")
    assert FolderIndex(tmp_path, skip_names={"Documents", "Other"}).match_sender(name, email) == expected


def test_match_sender_never_picks_between_equal_candidates_or_category_names(tmp_path):
    tree(tmp_path, "Amazon", "Receipts/Amazon", "Documents", "Roblox/Games", "Pictures/Roblox", "Pictures/Games/Roblox")
    idx = FolderIndex(tmp_path, skip_names={"Documents"})
    assert idx.match_sender("Amazon", "a@amazon.com") == "Amazon"          # same name twice: the shallowest wins
    assert idx.match_sender("Roblox", "a@roblox.com") == "Roblox"
    tree(tmp_path, "Work/Acme", "Home/Acme")
    assert FolderIndex(tmp_path, skip_names={"Documents"}).match_sender("Acme", "a@acme.example") is None   # tie: let the AI decide
    assert idx.match_sender("Documents Online", "a@documents.example") is None


# --------------------------------------------------------------------------- end to end


def make_cfg(tmp_path, mode=None, rules=None, ai=False):
    data = {"mail": {"root": str(tmp_path / "Attachments"), "lookback_days": 30, "rules": rules or [],
                     "accounts": [{"name": "x", "provider": "folder", "path": str(tmp_path / "mail")}]}}
    if mode:
        data["sorting"] = {"mode": mode}
    if ai:
        data["ai"] = {"enabled": True}
    cfg, warnings = config.parse(data)
    assert warnings == []
    return cfg


def send(tmp_path, n, sender, subject, name="a.pdf"):
    folder = tmp_path / "mail" / "2026"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / f"{n}.eml").write_bytes(make_email(sender=sender, subject=subject, date=RECENT,
                                                 attachments=[(name, PDF + str(n).encode(), "application/pdf")]))


def saved(cfg):
    return sorted(p.relative_to(cfg.mail.root).as_posix() for p in cfg.mail.root.rglob("*")
                  if p.is_file() and not p.name.startswith(("FileKeeper", ".")))


def run(cfg):
    stats = run_mail(cfg, State(), interactive=True)["x"]
    assert stats.error is None, stats.error
    return stats


def test_files_go_to_the_existing_folder_named_for_the_sender(tmp_path):
    cfg = make_cfg(tmp_path)
    tree(cfg.mail.root, "chase", "Receipts/Amazon")
    send(tmp_path, 1, "Chase <no-reply@chase.com>", "Statement")
    send(tmp_path, 2, "Amazon <ship@email.amazon.com>", "Your order", "invoice.pdf")
    send(tmp_path, 3, "Mom <mom@gmail.com>", "Recipe", "recipe.pdf")
    stats = run(cfg)
    assert saved(cfg) == [f"Documents/{YEAR}/recipe.pdf", f"Receipts/Amazon/{YEAR}/invoice.pdf", f"chase/{YEAR}/a.pdf"]
    assert stats.new_folders == 1 and "1 new folder(s) created" in stats.line()      # only Documents is new


def test_rules_still_win_over_existing_folders(tmp_path):
    rules = [{"from": ["chase.com"], "folder": "Banking"}]
    cfg = make_cfg(tmp_path, rules=rules)
    tree(cfg.mail.root, "Chase")
    send(tmp_path, 1, "Chase <a@chase.com>", "Statement")
    run(cfg)
    assert saved(cfg) == [f"Banking/{YEAR}/a.pdf"]


def test_classic_mode_ignores_existing_folders(tmp_path):
    cfg = make_cfg(tmp_path, mode="classic")
    tree(cfg.mail.root, "Chase")
    send(tmp_path, 1, "Chase <a@chase.com>", "Statement")
    run(cfg)
    assert saved(cfg) == [f"Documents/{YEAR}/a.pdf"]


def test_existing_only_never_makes_folders_except_other(tmp_path):
    cfg = make_cfg(tmp_path, mode="existing_only")
    tree(cfg.mail.root, "Documents", "Chase")
    send(tmp_path, 1, "Chase <a@chase.com>", "Statement")
    send(tmp_path, 2, "Bob <bob@x.org>", "Notes", "notes.pdf")                       # type folder Documents exists
    send(tmp_path, 3, "Bob <bob@x.org>", "Picture", "photo.xyz")                      # nothing fits: falls to Other
    stats = run(cfg)
    assert saved(cfg) == [f"Chase/{YEAR}/a.pdf", f"Documents/{YEAR}/notes.pdf", f"Other/{YEAR}/photo.xyz"]
    assert stats.new_folders == 1


def test_dry_run_reports_new_folders_without_creating_them(tmp_path):
    cfg = make_cfg(tmp_path)
    send(tmp_path, 1, "Bob <bob@x.org>", "Notes")
    stats = run_mail(cfg, State(), dry_run=True, interactive=True)["x"]
    assert stats.new_folders == 1 and "would be created" in stats.line(dry_run=True)
    assert not cfg.mail.root.exists() or not any(cfg.mail.root.rglob("*.pdf"))


def test_a_folder_made_in_this_run_is_reused_not_respelled(tmp_path, monkeypatch):
    cfg = make_cfg(tmp_path, ai=True)
    seen = []

    class FakeAI:
        active, calls = True, 0

        def __init__(self, settings, key, folders, mode):
            seen.append((sorted(folders.paths), mode))
            self.names = iter(["Car/Geico", "car/GEICO"])

        def classify(self, msg, files):
            return [Choice(*next(self.names).split("/")) for _ in files]

    monkeypatch.setattr(runner_mod, "make_classifier", FakeAI)
    monkeypatch.setattr(runner_mod.secrets, "anthropic_key", lambda: "sk-ant-x")
    send(tmp_path, 1, "Geico <a@geico.example>", "Policy")
    send(tmp_path, 2, "Geico <a@geico.example>", "Bill", "bill.pdf")
    stats = run(cfg)
    assert saved(cfg) == [f"Car/Geico/{YEAR}/a.pdf", f"Car/Geico/{YEAR}/bill.pdf"]     # second spelling folded into the first
    assert seen == [([], "existing_and_new")] and stats.new_folders == 1


def test_ai_choice_outside_existing_folders_is_dropped_in_existing_only_mode(tmp_path, monkeypatch):
    cfg = make_cfg(tmp_path, mode="existing_only", ai=True)
    tree(cfg.mail.root, "Taxes", "Documents")

    class FakeAI:
        active, calls = True, 0

        def __init__(self, *a):
            pass

        def classify(self, msg, files):
            return [Choice("taxes", "Federal") if "tax" in msg.subject else Choice("Brand New", "") for _ in files]

    monkeypatch.setattr(runner_mod, "make_classifier", FakeAI)
    monkeypatch.setattr(runner_mod.secrets, "anthropic_key", lambda: "sk-ant-x")
    send(tmp_path, 1, "H&R <a@hrb.example>", "tax form")
    send(tmp_path, 2, "Someone <a@s.example>", "stuff", "b.pdf")
    run(cfg)
    assert saved(cfg) == [f"Documents/{YEAR}/b.pdf", f"Taxes/{YEAR}/a.pdf"]       # "Federal" is new, so it stops at Taxes


# --------------------------------------------------------------------------- what the AI is told


def reply(payload):
    return httpx2.Response(200, json={
        "id": "m", "type": "message", "role": "assistant", "model": "claude-opus-5-5",
        "content": [{"type": "text", "text": json.dumps(payload)}], "stop_reason": "end_turn", "stop_sequence": None,
        "usage": {"input_tokens": 1, "output_tokens": 1}})


def classifier(tmp_path, handler, mode):
    cfg, _ = config.parse({"ai": {"enabled": True}})
    clf = Classifier(cfg.ai, "sk-ant-test", FolderIndex(tmp_path), mode)
    clf.client = anthropic.Anthropic(api_key="x", max_retries=0, http_client=anthropic.DefaultHttpxClient(
        transport=httpx2.MockTransport(handler)))
    return clf


def test_ai_sees_existing_folders_and_may_name_a_new_one(tmp_path):
    tree(tmp_path, "Taxes", "Financial/Chase", "Financial/Fidelity")
    sent = {}

    def handler(request):
        sent["body"] = json.loads(request.content)
        return reply({"files": [
            {"index": 0, "category": "Taxes", "subfolder": "", "new_category": ""},
            {"index": 1, "category": "Other", "subfolder": "", "new_category": "Pets"}]})

    clf = classifier(tmp_path, handler, "existing_and_new")
    msg = parse_message(make_email(sender="a@b.c", subject="s", attachments=[("a.pdf", PDF, "application/pdf"),
                                                                            ("b.pdf", PDF + b"1", "application/pdf")]))
    choices = clf.classify(msg, msg.attachments)
    assert [c.path for c in choices] == ["Taxes", "Pets"]
    system = sent["body"]["system"]
    assert "- Taxes (existing)" in system and "Financial: Chase, Fidelity" in system and "Financial" in system
    schema = sent["body"]["output_config"]["format"]["schema"]["properties"]["files"]["items"]
    assert "Taxes" in schema["properties"]["category"]["enum"] and schema["properties"]["category"]["enum"][-1] == "Other"
    assert "new_category" in schema["required"]


def test_existing_only_mode_tells_the_ai_not_to_invent_and_ignores_a_new_name(tmp_path):
    tree(tmp_path, "Taxes")
    sent = {}

    def handler(request):
        sent["body"] = json.loads(request.content)
        return reply({"files": [{"index": 0, "category": "Other", "subfolder": "", "new_category": "Pets"}]})

    clf = classifier(tmp_path, handler, "existing_only")
    msg = parse_message(make_email(sender="a@b.c", subject="s", attachments=[("a.pdf", PDF, "application/pdf")]))
    assert [c.path for c in clf.classify(msg, msg.attachments)] == ["Other"]
    assert "never invent a folder" in sent["body"]["system"]


def test_hostile_new_folder_name_cannot_escape(tmp_path):
    def handler(request):
        return reply({"files": [{"index": 0, "category": "Other", "subfolder": "", "new_category": "../../etc/x:y"}]})

    clf = classifier(tmp_path, handler, "existing_and_new")
    msg = parse_message(make_email(sender="a@b.c", subject="s", attachments=[("a.pdf", PDF, "application/pdf")]))
    [choice] = clf.classify(msg, msg.attachments)
    assert "/" not in choice.category and ".." not in choice.category.split("/")


def test_settings_and_cli(tmp_path, capsys):
    import tomllib

    assert config.parse({})[0].sorting.mode == "existing_and_new"
    with pytest.raises(config.ConfigError, match="sorting.mode"):
        config.parse(tomllib.loads('[sorting]\nmode = "chaos"'))


def test_window_shows_folders_and_saves_the_mode(tmp_path):
    from filekeeper import paths, wizard
    from filekeeper.ui.api import Controller, UserError

    root = tmp_path / "Saved"
    tree(root, "Taxes/2025", "Receipts/Amazon", "_Quarantine")
    paths.config_file().parent.mkdir(parents=True, exist_ok=True)
    paths.config_file().write_text(wizard.base_config(root, 30, 30), encoding="utf-8")
    ctl = Controller()
    assert ctl.snapshot()["sorting"]["mode"] == "existing_and_new"
    assert ctl.folder_list()["folders"] == ["Receipts", "Receipts/Amazon", "Taxes"]
    assert ctl.save_settings({"sorting": {"mode": "existing_only"}})["sorting"]["mode"] == "existing_only"
    with pytest.raises(UserError, match="sorting mode"):
        ctl.save_settings({"sorting": {"mode": "chaos"}})


def test_folders_command(tmp_path, capsys):
    from filekeeper import cli, paths, wizard

    root = tmp_path / "Saved"
    tree(root, "Taxes", "Work/Clients")
    paths.config_file().parent.mkdir(parents=True, exist_ok=True)
    paths.config_file().write_text(wizard.base_config(root, 30, 30), encoding="utf-8")
    assert cli.main(["folders"]) == 0
    out = capsys.readouterr().out
    assert "make new ones when nothing fits" in out and "  Taxes" in out and "  Work/Clients" in out
