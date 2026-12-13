"""Interactive setup: `filekeeper setup`, `add-account`, `add-backup`, `setup-ai`."""

from __future__ import annotations

import getpass
import os
import re
import shutil
import subprocess
import sys
import tomllib
from pathlib import Path

from . import backup, config, paths, scheduler, secrets
from .config import BackupJob, Config, ConfigError, MailAccount, toml_value
from .fsutil import same_device, volume_missing
from .mail.imap import PRESETS, AuthError, ImapSource, SourceError

BOLD, DIM, GREEN, YELLOW, RED, RESET = (
    ("\033[1m", "\033[2m", "\033[32m", "\033[33m", "\033[31m", "\033[0m") if sys.stdout.isatty() else ("",) * 6
)


class Cancelled(Exception):
    pass


# --------------------------------------------------------------------------- prompts


def say(text: str = "") -> None:
    print(text, flush=True)


def heading(text: str) -> None:
    say(f"\n{BOLD}{text}{RESET}")


def ok(text: str) -> None:
    say(f"{GREEN}✓{RESET} {text}")


def warn(text: str) -> None:
    say(f"{YELLOW}!{RESET} {text}")


def fail(text: str) -> None:
    say(f"{RED}✗{RESET} {text}")


def _input(prompt: str) -> str:
    try:
        return input(prompt)
    except EOFError:
        raise Cancelled() from None


def ask(question: str, default: str | None = None, validate=None) -> str:
    suffix = f" {DIM}[{default}]{RESET}" if default else ""
    while True:
        answer = _input(f"{question}{suffix}: ").strip()
        if not answer and default is not None:
            answer = default
        if not answer:
            continue
        error = validate(answer) if validate else None
        if error:
            fail(error)
            continue
        return answer


def ask_yes(question: str, default: bool = True) -> bool:
    hint = "Y/n" if default else "y/N"
    while True:
        answer = _input(f"{question} {DIM}[{hint}]{RESET}: ").strip().lower()
        if not answer:
            return default
        if answer in ("y", "yes"):
            return True
        if answer in ("n", "no"):
            return False


def choose(question: str, options: list[tuple[str, str]], default: int = 1) -> str:
    say(question)
    for i, (_, label) in enumerate(options, 1):
        say(f"  {i}) {label}")
    answer = ask("Choose a number", str(default),
                 lambda a: None if a.isdigit() and 1 <= int(a) <= len(options) else f"Enter 1-{len(options)}")
    return options[int(answer) - 1][0]


def ask_secret(question: str) -> str:
    while True:
        try:
            value = getpass.getpass(f"{question}: ").strip()
        except EOFError:
            raise Cancelled() from None
        if value:
            return value


def ask_int(question: str, default: int, minimum: int = 0) -> int:
    answer = ask(question, str(default),
                 lambda a: None if a.isdigit() and int(a) >= minimum else f"Enter a whole number ≥ {minimum}")
    return int(answer)


# --------------------------------------------------------------------------- config file


def base_config(root: Path, lookback_days: int, interval_minutes: int) -> str:
    cats = "\n".join(
        f"[[ai.categories]]\nname = {toml_value(n)}\ndescription = {toml_value(d)}\n"
        for n, d in config.DEFAULT_CATEGORIES
    )
    home = str(Path.home())
    root_text = str(root).replace(home, "~", 1) if str(root).startswith(home) else str(root)
    return f"""# FileKeeper settings. Edit freely; `filekeeper doctor` checks the file.
# Full reference: README.md → "Configuration".

notify_on_error = true      # desktop notification when something needs your attention
notify_on_success = false

# =========================================================================== mail
[mail]
root = {toml_value(root_text)}
# Where each file goes, below root. Placeholders: {{category}} {{year}} {{month}} {{day}}
# {{date}} {{account}} {{sender_name}} {{sender_email}} {{sender_domain}} {{subject}} {{filename}}
path_template = "{{category}}/{{year}}/{{filename}}"
email_filename = "{{date}} {{subject}}.eml"   # used by save_email rules
interval_minutes = {interval_minutes}        # how often to check for new mail
lookback_days = {lookback_days}         # how far back the very first scan goes (0 = all mail)
dedupe = true               # the same file arriving twice is saved once
min_image_kb = 15           # ignore images smaller than this (logos, icons, tracking pixels)
min_inline_image_kb = 150   # ignore images embedded in the email body smaller than this
max_attachment_mb = 0       # 0 = no limit
max_download_mb_per_run = 1500   # big first scans continue on the next run
ignore_extensions = {toml_value(config.DEFAULT_IGNORE_EXTENSIONS)}
ignore_filenames = {toml_value(config.DEFAULT_IGNORE_FILENAMES)}
write_index = true          # keep "FileKeeper index.csv" in root listing every saved file

# Rules are checked top to bottom; the first match decides. Files no rule
# matches are sorted by AI (if on) or into folders by file type.
# Conditions: from (address, domain or pattern), subject (pattern),
# filename (wildcards), extensions, accounts.  Actions: folder, skip, save_email.
#
# [[mail.rules]]
# from = ["amazon.com"]
# folder = "Receipts/Amazon"
# save_email = true          # also keep the email itself (receipts often have no attachment)
#
# [[mail.rules]]
# subject = "statement"
# extensions = [".pdf"]
# folder = "Financial/Statements/{{sender_domain}}"
#
# [[mail.rules]]
# from = ["*@newsletter.example.com"]
# skip = true

# =========================================================================== safety
# Every attachment is checked before it is saved. Nothing is ever opened or run.
#   dangerous  = programs, scripts, disguised files (invoice.pdf.exe), booby-trapped archives -> never saved
#   suspicious = macros, password-protected zips, HTML attachments, forged senders        -> held in _Quarantine
[safety]
enabled = true
on_dangerous = "block"          # "block" (not saved, only logged) or "quarantine"
on_suspicious = "quarantine"    # "quarantine", "block" or "allow"
quarantine_folder = "_Quarantine"
check_sender_auth = true        # hold files from senders that fail SPF/DKIM/DMARC (possible forgery)
clamav = "auto"                 # also scan with ClamAV if it is installed: "auto", "off", "clamdscan", "clamscan"
# Senders you trust skip the *suspicious* checks (never the dangerous ones):
# trusted_senders = ["irs.gov", "*@myschool.edu"]
# Accept specific findings, e.g. fillable PDF forms or macro spreadsheets you rely on:
# allow = ["pdf-javascript", "macro-file", "macro"]

# =========================================================================== AI sorting
[ai]
enabled = false             # `filekeeper setup-ai` turns this on and stores the API key
model = "claude-opus-5-5"   # set "claude-haiku-5-5" for ~1/40th the cost
effort = "low"
send_body_snippet = true    # include the first ~600 characters of the email text
subfolders = true           # let the AI add a subfolder per company/school/doctor

{cats}
# =========================================================================== accounts & backups
# Added by `filekeeper add-account` / `filekeeper add-backup`; edit or remove freely.
"""


def set_key(path: Path, table: str, key: str, value) -> None:
    """Change `key` inside `[table]` of a config this wizard wrote, keeping comments."""
    text = path.read_text(encoding="utf-8")
    header = re.search(rf"(?m)^\[{re.escape(table)}\]\s*$", text)
    if not header:
        raise ConfigError(f"Could not find [{table}] in {path}; please set {table}.{key} by hand")
    next_header = re.search(r"(?m)^\[", text[header.end():])
    end = header.end() + (next_header.start() if next_header else len(text) - header.end())
    section = text[header.end():end]
    line = re.compile(rf"(?m)^{re.escape(key)}\s*=\s*[^#\n]*?(\s*#.*)?$")
    new_line = f"{key} = {toml_value(value)}"
    if line.search(section):
        section = line.sub(lambda m: new_line + (m.group(1) or ""), section, count=1)
    else:
        section = "\n" + new_line + section
    updated = text[:header.end()] + section + text[end:]
    config.parse(tomllib.loads(updated), path)
    path.write_text(updated, encoding="utf-8")


def load_or_none() -> Config | None:
    try:
        return config.load()[0]
    except ConfigError:
        return None


# --------------------------------------------------------------------------- accounts

PROVIDER_CHOICES = [
    ("gmail", "Gmail / Google Workspace"),
    ("icloud", "iCloud Mail"),
    ("outlook", "Outlook.com / Hotmail / Microsoft 365"),
    ("yahoo", "Yahoo Mail"),
    ("aol", "AOL Mail"),
    ("fastmail", "Fastmail"),
    ("applemail", "Apple Mail app (reads the mail already on this Mac, for every account you added to it)"),
    ("folder", "A folder of mail files (Thunderbird, or exported .eml / .emlx / .mbox files)"),
    ("other", "Other (any IMAP server)"),
]


def _suggest_name(kind: str, email: str, taken: set[str]) -> str:
    local = re.sub(r"[^A-Za-z0-9_.-]+", "-", email.partition("@")[0]).strip("-") or "mail"
    base = f"{kind}-{local}" if kind != "other" else local
    name, n = base, 2
    while name in taken:
        name, n = f"{base}-{n}", n + 1
    return name


def _valid_email(value: str) -> str | None:
    return None if re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", value) else "That doesn't look like an email address"


def add_account(cfg: Config) -> MailAccount | None:
    heading("Add an email account")
    kind = choose("Which kind of account?", PROVIDER_CHOICES)
    if kind in ("applemail", "folder"):
        return _add_local_account(cfg, kind)
    email = ask("Email address", validate=_valid_email).lower()
    taken = {a.name for a in cfg.mail.accounts}
    name = ask("Short name for this account", _suggest_name(kind, email, taken),
               lambda v: "Already used" if v in taken else
               (None if re.fullmatch(r"[A-Za-z0-9_.-]+", v) else "Use letters, numbers, - _ ."))

    if kind == "outlook":
        account = _outlook_account(name, email)
    else:
        account = _imap_account(kind, name, email)
    if account is None:
        return None
    config.append_block(cfg.path, config.account_block(account))
    cfg.mail.accounts.append(account)
    ok(f"Added {name}")
    return account


def _add_local_account(cfg: Config, kind: str) -> MailAccount | None:
    from .mail.local import LocalSource, apple_mail_accounts

    taken = {a.name for a in cfg.mail.accounts}

    def new_name(default: str) -> str:
        base, n = default, 2
        while base in taken:
            base, n = f"{default}-{n}", n + 1
        return ask("Short name for this source", base,
                   lambda v: "Already used" if v in taken else
                   (None if re.fullmatch(r"[A-Za-z0-9_.-]+", v) else "Use letters, numbers, - _ ."))

    if kind == "applemail":
        say("\nThis reads the mail Apple Mail has already downloaded, so there's nothing to sign in to and it works\n"
            "for every account in Mail (iCloud, Gmail, Exchange, Outlook, school or work accounts…).\n"
            "Mail must be set to download attachments: Mail → Settings → Accounts → Account Information →\n"
            "Download Attachments → All. Messages Mail has not downloaded yet can't be read.\n")
        account_id = None
        try:
            found = apple_mail_accounts()
        except SourceError as exc:
            warn(str(exc))
            if sys.platform == "darwin":
                say(f"For this setup, give your Terminal app Full Disk Access too (System Settings → Privacy & Security).")
            if not ask_yes("Add Apple Mail anyway and fix the permission afterwards?", default=False):
                return None
            found = []
        if len(found) > 1:
            choice = choose("Which Mail account?", [("", "All accounts in Mail")] + [(a.id, a.label) for a in found])
            account_id = choice or None
        elif len(found) == 1:
            ok(f"Found one account folder: {found[0].label}")
        account = MailAccount(name=new_name("apple-mail"), provider="applemail", email="", account_id=account_id,
                              folders=[])
    else:
        say("\nPoint FileKeeper at a folder holding mail files. It looks through subfolders for .eml, .emlx and\n"
            "mbox files. In Thunderbird, find yours with Help → Troubleshooting Information → Profile Folder.\n"
            "Mail → ImapMail or Mail → Local Folders inside it has your messages.\n")
        raw = ask("Folder", validate=lambda v: None if Path(v).expanduser().is_dir() else "That folder doesn't exist")
        account = MailAccount(name=new_name("mail-folder"), provider="folder", email="",
                              path=str(Path(raw).expanduser()), folders=[])
    try:
        found_text = LocalSource(account, state=None, lookback_days=0, want=lambda _: True).test()
    except (SourceError, PermissionError) as exc:
        warn(str(exc))
        found_text = []
    if found_text:
        ok(f"Found {', '.join(found_text)}")
    else:
        warn("No messages found yet. Added anyway; run `filekeeper doctor` to check.")
    config.append_block(cfg.path, config.account_block(account))
    cfg.mail.accounts.append(account)
    ok(f"Added {account.name}")
    return account


def _imap_account(kind: str, name: str, email: str) -> MailAccount | None:
    preset = PRESETS.get(kind, {})
    if preset.get("help"):
        say(f"\n{preset['help']}\n")
    host = preset.get("host") or ask("IMAP server (e.g. imap.example.com)")
    port = 993 if preset else ask_int("IMAP port", 993, 1)
    username = email if preset else ask("Username", email)
    folders = list(preset.get("folders", ["INBOX"]))
    account = MailAccount(name=name, provider="imap", email=email, host=host, port=port,
                          username=username, folders=folders)
    while True:
        password = ask_secret("App password" if preset else "Password")
        if kind in ("gmail", "yahoo", "aol", "icloud", "fastmail"):
            password = password.replace(" ", "")
        say("Checking…")
        try:
            found = ImapSource(account, password, state=None, lookback_days=0, want=lambda _: True,
                               attachments_only=False).test()
        except (AuthError, SourceError) as exc:
            fail(str(exc))
            if ask_yes("Try again?"):
                continue
            return None
        if not found:
            warn("Logged in, but none of the default folders exist; scanning INBOX instead.")
            account.folders = ["INBOX"]
            found = ["INBOX"]
        ok(f"Logged in. Will scan: {', '.join(found)}")
        where = secrets.set(account.secret_key, password)
        ok("Password saved to the " + ("system keychain" if where == "keychain" else f"secrets file {where}"))
        return account


def _outlook_account(name: str, email: str) -> MailAccount | None:
    say(
        "\nMicrosoft requires OAuth for Outlook mail, and every app needs its own (free) registration.\n"
        "One-time steps (README → \"Outlook accounts\" has screenshots-level detail):\n"
        "  1. Go to https://entra.microsoft.com → App registrations → New registration\n"
        "  2. Name: FileKeeper. Supported accounts: \"Any Entra ID tenant + personal Microsoft accounts\"\n"
        "  3. Redirect URI: choose \"Public client/native\", enter https://login.microsoftonline.com/common/oauth2/nativeclient\n"
        "  4. Authentication → Advanced → \"Allow public client flows\" = Yes → Save\n"
        "  5. API permissions → Add → Microsoft Graph → Delegated → Mail.Read\n"
        "  6. Copy the \"Application (client) ID\" from the Overview page\n"
    )
    client_id = ask("Application (client) ID",
                    validate=lambda v: None if re.fullmatch(r"[0-9a-fA-F-]{36}", v) else "Expected a GUID like 1234abcd-…")
    tenant = "consumers" if email.endswith(("@outlook.com", "@hotmail.com", "@live.com", "@msn.com")) else "common"
    account = MailAccount(name=name, provider="outlook", email=email, client_id=client_id, tenant=tenant)
    from .mail.graph import OutlookAuth, OutlookSource

    try:
        OutlookAuth(account).token(interactive=True)
        found = OutlookSource(account, state=None, lookback_days=0, want=lambda _: True,
                              attachments_only=True, interactive=True).test()
    except (AuthError, SourceError) as exc:
        fail(str(exc))
        return None
    ok(f"Connected: {', '.join(found)}")
    return account


def reconnect_account(account: MailAccount) -> bool:
    if account.local:
        say(f"{account.name} reads files from {account.label} and has no password. If it stopped working, run "
            "`filekeeper doctor`; on a Mac the usual cause is Full Disk Access (`filekeeper doctor --open-settings`).")
        return True
    if account.provider == "outlook":
        from .mail.graph import OutlookAuth

        paths.msal_cache_file(account.name).unlink(missing_ok=True)
        try:
            OutlookAuth(account).token(interactive=True)
        except AuthError as exc:
            fail(str(exc))
            return False
        ok(f"{account.name} signed in again")
        return True
    preset = next((k for k, v in PRESETS.items() if v["host"] == account.host), None)
    if preset:
        say(PRESETS[preset]["help"])
    while True:
        password = ask_secret(f"New password for {account.email}")
        if preset:
            password = password.replace(" ", "")
        try:
            ImapSource(account, password, state=None, lookback_days=0, want=lambda _: True,
                       attachments_only=False).test()
        except (AuthError, SourceError) as exc:
            fail(str(exc))
            if ask_yes("Try again?"):
                continue
            return False
        secrets.set(account.secret_key, password)
        ok(f"{account.name} reconnected")
        return True


# --------------------------------------------------------------------------- AI


def setup_ai(cfg: Config) -> bool:
    heading("AI sorting (optional)")
    say(
        "Claude can read each email's sender, subject, file names and the first few lines of text\n"
        "and file attachments into folders like Receipts, Financial, School or Medical, with a\n"
        "subfolder per company. File contents are never sent. Without it, files are sorted by\n"
        "your rules and then by file type (Documents, Images, …).\n"
        f"It needs an Anthropic API key from https://console.anthropic.com (paid per use; with the\n"
        f"default model {cfg.ai.model} expect roughly a cent per email that has attachments, so a\n"
        f"first scan of a year of mail can cost a few dollars; later runs only see new mail).\n"
    )
    say(
        "You can use a free model that runs on this computer through Ollama (https://ollama.com): no key,\n"
        "no cost, and nothing leaves your computer. It's a little less sharp than Claude.\n"
    )
    if not ask_yes("Turn on AI sorting?", default=False):
        return False
    how = choose("Which AI should sort?", [
        ("ollama", "A free model on this computer (Ollama), no key needed"),
        ("codex", "ChatGPT through the Codex app, using your ChatGPT plan (no key, nothing heavy runs here)"),
        ("anthropic", "Claude (needs an Anthropic API key, paid per use)")])
    if how == "codex":
        from .mail.ai import CODEX_MODELS, check_codex

        say("Models: " + ", ".join(CODEX_MODELS))
        cfg.ai.codex_model = ask("Model to use", default=cfg.ai.codex_model)
        error = check_codex(cfg.ai)
        if error:
            fail(error)
            return False
        set_key(cfg.path, "ai", "provider", "codex")
        set_key(cfg.path, "ai", "codex_model", cfg.ai.codex_model)
        set_key(cfg.path, "ai", "enabled", True)
        cfg.ai.enabled, cfg.ai.provider = True, "codex"
        ok("AI sorting is on, using ChatGPT through Codex. Requests count against your plan's Codex limit.")
        return True
    if how == "ollama":
        from .mail.ai import check_ollama, ollama_models

        models, error = ollama_models(cfg.ai.ollama_url)
        if models:
            say("Installed models: " + ", ".join(models))
        cfg.ai.ollama_model = ask("Model to use", default=cfg.ai.ollama_model)
        error = check_ollama(cfg.ai)
        if error:
            fail(error)
            return False
        set_key(cfg.path, "ai", "provider", "ollama")
        set_key(cfg.path, "ai", "ollama_model", cfg.ai.ollama_model)
        set_key(cfg.path, "ai", "enabled", True)
        cfg.ai.enabled, cfg.ai.provider = True, "ollama"
        ok("AI sorting is on, using Ollama on this computer. Keep Ollama running when FileKeeper checks mail.")
        return True
    from .mail.ai import check_key

    existing = secrets.anthropic_key()
    if existing and ask_yes("An API key is already stored. Use it?"):
        key = existing
    else:
        key = ask_secret("Anthropic API key (starts with sk-ant-)")
    say("Checking the key…")
    error = check_key(cfg.ai, key)
    if error:
        fail(error)
        return False
    if key != existing:
        secrets.set("anthropic", key)
    set_key(cfg.path, "ai", "provider", "anthropic")
    set_key(cfg.path, "ai", "enabled", True)
    cfg.ai.enabled = True
    ok("AI sorting is on. Edit the [[ai.categories]] list in the config to change the folders.")
    return True


# --------------------------------------------------------------------------- backups

CLOUD_CHOICES = [
    ("onedrive", "OneDrive (personal, family, work or school)"),
    ("drive", "Google Drive"),
    ("dropbox", "Dropbox"),
    ("existing", "A remote I already set up in rclone (advanced)"),
]
CLOUD_NAMES = {"onedrive": "OneDrive", "drive": "Google Drive", "dropbox": "Dropbox"}


def ensure_rclone(cfg: Config) -> str | None:
    rclone = backup.find_rclone(cfg)
    if rclone:
        return rclone
    warn("Backups use the free tool rclone (https://rclone.org), which isn't installed.")
    if sys.platform == "win32":
        winget = shutil.which("winget")
        if winget and ask_yes("Install it now with winget (winget install Rclone.Rclone)?"):
            subprocess.run([winget, "install", "--id", "Rclone.Rclone", "-e", "--accept-source-agreements",
                            "--accept-package-agreements"], check=False)
            rclone = backup.find_rclone(cfg)
            if rclone:
                ok(f"rclone installed at {rclone}")
                return rclone
        say("Download rclone from https://rclone.org/downloads/ and put rclone.exe on your PATH, then run "
            "`filekeeper add-backup` again.")
        return None
    brew = shutil.which("brew") or next((p for p in ("/opt/homebrew/bin/brew", "/usr/local/bin/brew")
                                         if Path(p).exists()), None)
    if sys.platform == "darwin" and brew:
        if ask_yes("Install it now with Homebrew (brew install rclone)?"):
            subprocess.run([brew, "install", "rclone"], check=False)
            rclone = backup.find_rclone(cfg)
            if rclone:
                ok(f"rclone installed at {rclone}")
                return rclone
            fail("Homebrew did not finish installing rclone.")
    elif sys.platform == "darwin":
        say("Install Homebrew from https://brew.sh, then run: brew install rclone")
    else:
        say("Install it with your package manager (e.g. sudo apt install rclone) or see https://rclone.org/install/")
    say("Then run `filekeeper add-backup` again.")
    return None


def mounted_drives() -> list[Path]:
    from .fsutil import external_drives

    return external_drives()


def _ask_destination(job_name: str) -> tuple[Path, bool] | None:
    drives = mounted_drives()
    options = [(str(d), f"{d.name}  {DIM}({d}){RESET}") for d in drives]
    options.append(("custom", "Type a folder path"))
    if drives:
        picked = choose("Where should the backup go?", options)
    else:
        warn(f"No external drives are plugged in right now. {backup.platform_note()}")
        picked = "custom"
    if picked == "custom":
        picked = ask("Folder path (the drive must be plugged in)")
        dest = Path(picked).expanduser()
    else:
        sub = ask("Folder on that drive", "Backups")
        dest = Path(picked) / sub
    if not dest.is_absolute():
        fail("Please give a full path, e.g. " + ("E:\\Backups" if sys.platform == "win32" else "/Volumes/MyDrive/Backups"))
        return None
    if not dest.exists():
        parent_ok = dest.parent.exists() and not volume_missing(dest)
        if parent_ok and ask_yes(f"{dest} doesn't exist. Create it?"):
            dest.mkdir(parents=True)
        else:
            fail(f"{dest} isn't available. Plug in the drive and try again.")
            return None
    require_external = True
    if same_device(dest, Path.home()):
        warn(f"{dest} is on your internal disk, not an external drive.")
        if not ask_yes("Back up there anyway?", default=False):
            return None
        require_external = False
    say(f"Files will be kept in {dest / job_name / 'Current'}")
    return dest, require_external


def _ask_fields(p: dict, current: dict[str, str] | None = None) -> dict[str, str]:
    values: dict[str, str] = {}
    for f in p.get("fields", []):
        label = f["label"] + (f"  ({f['hint']})" if f.get("hint") else "")
        if f.get("options"):
            values[f["key"]] = choose(f["label"] + "?", [(o, o) for o in f["options"]])
        elif f.get("secret"):
            values[f["key"]] = ask_secret(label + (" (optional)" if not f.get("required") else ""))
        elif f.get("required"):
            values[f["key"]] = ask(label, validate=lambda v: bool(v.strip()) or "Please enter something")
        else:
            values[f["key"]] = ask(label + " (optional)", default="")
    return values


def add_upload(cfg: Config):
    """Link a place to copy saved files to: Google Drive, OneDrive, Dropbox, MediaFire, a folder…"""
    from . import uploads

    heading("Upload saved files to another place")
    say("FileKeeper copies each file it saves to every place you add. It never deletes anything there,")
    say("and files held for safety are never uploaded.\n")
    options = [(p["id"], p["label"]) for p in uploads.PROVIDERS] + [("custom", "Another service (rclone's own setup menu)")]
    pid = choose("Where should files be uploaded?", options)
    if pid == "custom":
        return _add_custom_upload(cfg)
    p = uploads.provider(pid)
    if p.get("note"):
        say(p["note"] + "\n")
    values: dict[str, str] = {}
    path = ""
    if p["auth"] == "folder":
        values["folder"] = ask("Full path of the folder, e.g. D:\\Backups or /Volumes/Drive/Attachments",
                               validate=lambda v: bool(v.strip()) or "Please enter a folder")
    else:
        values = _ask_fields(p)
        path = ask(f"Folder inside {p['label'].split(' (')[0]}" + (f" ({p['path_hint']})" if p.get("path_hint") else ""),
                   default=p.get("path") or None, validate=None if not p.get("path_required") else
                   (lambda v: bool(v.strip()) or "Please enter the bucket name"))
    include = ask_yes("Also upload the files you've already saved?", True)
    if p["auth"] == "oauth":
        say("\nA browser window will open so you can sign in. Come back here when it says it's done.")
    try:
        target = uploads.create_target(cfg, pid, values, path, None, include,
                                       on_url=lambda url: say(f"If no browser opened, go to: {url}"))
    except backup.BackupError as exc:
        fail(str(exc))
        return None
    ok(f"Added {target.name} ({target.label}). Files are copied after each mail check, or run `filekeeper run upload`.")
    return target


def _add_custom_upload(cfg: Config):
    from . import uploads

    rclone = ensure_rclone(cfg)
    if not rclone:
        return None
    say("rclone's menu will open. Choose 'n' to make a new remote, pick your service and follow its questions,")
    say("then choose 'q' to come back here. (More than 70 services are supported: https://rclone.org/overview/)\n")
    subprocess.run(backup.rclone_base(rclone) + ["config"], check=False)
    names = uploads.list_remote_names(rclone)
    if not names:
        fail("No remotes were set up.")
        return None
    remote = choose("Which one should files be uploaded to?", [(n, n) for n in names])
    path = ask("Folder inside it", default="FileKeeper")
    try:
        path = uploads.clean_path(path)
        uploads.test_remote(rclone, remote, path)
    except backup.BackupError as exc:
        fail(str(exc))
        return None
    target = config.UploadTarget(name=uploads.unique_name(cfg, remote), kind="rclone", provider="custom", service=remote,
                                 remote=remote, path=path, only_new_since=0 if ask_yes(
                                     "Also upload the files you've already saved?", True) else __import__("time").time())
    config.append_block(paths.config_file(), config.upload_block(target))
    ok(f"Added {target.name}.")
    return target


def reconnect_upload(cfg: Config, target) -> bool:
    from . import uploads

    p = uploads.PROVIDER_BY_ID.get(target.provider)
    values = _ask_fields(p) if p and p.get("auth") == "fields" else {}
    if target.kind == "mediafire":
        values = {k: v for k, v in _ask_fields(p).items() if k in ("password", "api_key")}
    try:
        uploads.reconnect_target(cfg, target, values, on_url=lambda url: say(f"If no browser opened, go to: {url}"))
    except backup.BackupError as exc:
        fail(str(exc))
        return False
    ok(f"{target.name} is connected again.")
    return True


def add_backup(cfg: Config) -> BackupJob | None:
    heading("Back up a cloud drive")
    rclone = ensure_rclone(cfg)
    if not rclone:
        return None
    kind = choose("What do you want to back up?", CLOUD_CHOICES)
    existing = backup.list_remotes(rclone)

    if kind == "existing":
        if not existing:
            fail("No rclone remotes are set up in FileKeeper's rclone config yet.")
            return None
        remote = choose("Which remote?", [(r, r) for r in existing])
        label = remote.rstrip(":")
    else:
        label = CLOUD_NAMES[kind]
        base = kind
        remote_name, n = base, 2
        while f"{remote_name}:" in existing:
            remote_name, n = f"{base}{n}", n + 1
        say(f"\nA browser window will open. Sign in to the {label} account you want to back up.")
        say("FileKeeper asks for read-only access, so backups can never change your cloud files.")
        if not ask_yes("Ready?"):
            return None
        try:
            backup.create_remote(rclone, remote_name, kind)
        except backup.BackupError as exc:
            fail(str(exc))
            return None
        remote = remote_name + ":"
        about = backup.remote_about(rclone, remote)
        if about is None:
            fail(f"Signed in, but {label} didn't answer. Try `filekeeper doctor` later.")
        else:
            ok(f"{label} connected ({about})")

    taken = {b.name for b in cfg.backups}
    default_name, n = label, 2
    while default_name in taken:
        default_name, n = f"{label} {n}", n + 1
    name = ask("Name for this backup (used as the folder name)", default_name,
               lambda v: "Already used" if v in taken else
               (None if re.fullmatch(r"[A-Za-z0-9 _.-]+", v) else "Use letters, numbers, spaces, - _ ."))
    source_path = ""
    if not ask_yes(f"Back up everything in {label}?"):
        source_path = ask("Folder inside it to back up (e.g. Documents)")

    destinations, require_external = [], True
    while True:
        picked = _ask_destination(name)
        if picked:
            destinations.append(picked[0])
            require_external = require_external and picked[1]
        if destinations and not ask_yes("Add another destination (e.g. a second drive)?", default=False):
            break
        if not destinations and not ask_yes("Try a different destination?"):
            return None

    hours = ask_int("Back up how often, in hours", 24, 1)
    mirror = ask_yes("Mirror deletions? (files deleted from the cloud move to a dated Versions folder "
                     "and are removed after 90 days; 'no' keeps every file forever)")
    job = BackupJob(
        name=name, remote=remote, destinations=destinations, source_path=source_path,
        mode="mirror" if mirror else "copy", interval_hours=hours, require_external=require_external,
        exclude=list(backup.DEFAULT_EXCLUDES.get(kind, [])),
    )
    config.append_block(cfg.path, config.backup_block(job))
    cfg.backups.append(job)
    ok(f"Added backup {name!r}")
    return job


# --------------------------------------------------------------------------- schedule & permissions


def offer_schedule(cfg: Config) -> None:
    heading("Run automatically")
    problem = scheduler.supported()
    if problem:
        warn(problem)
        return
    if not (cfg.mail.accounts or cfg.backups):
        return
    if not ask_yes(f"Check mail every {cfg.mail.interval_minutes} minutes and back up on schedule, in the background?"):
        say("You can turn this on later with `filekeeper schedule install`.")
        return
    for line in scheduler.install(cfg):
        ok(f"Scheduled {line}")
    if sys.platform == "darwin":
        mac_permissions()


def mac_permissions() -> None:
    exe = os.path.realpath(sys.executable)
    say(
        "\nmacOS protects Documents and external drives from background apps. So the scheduled\n"
        "runs can save files there, give FileKeeper's Python Full Disk Access:\n"
        "  System Settings → Privacy & Security → Full Disk Access → + → add this file:\n"
        f"  {exe}\n"
        "(If you skip this, macOS may ask \"python would like to access…\" — click Allow.)"
    )
    if ask_yes("Open that settings page and show the file in Finder now?"):
        subprocess.run(["open", "x-apple.systempreferences:com.apple.preference.security?Privacy_AllFiles"],
                       check=False)
        subprocess.run(["open", "-R", exe], check=False)
        say("Drag the highlighted Python file from Finder into the Full Disk Access list.")


# --------------------------------------------------------------------------- full setup


def setup() -> int:
    say(f"{BOLD}FileKeeper setup{RESET}")
    say("Saves email attachments into folders and backs up your cloud drive to external drives.")
    say(f"{DIM}Press Ctrl-C at any time to stop; nothing is changed until each step finishes.{RESET}")

    path = paths.config_file()
    cfg = load_or_none()
    if path.exists() and cfg is None:
        try:
            config.load()
        except ConfigError as exc:
            fail(str(exc))
        if not ask_yes(f"{path} has a problem. Move it aside and start over?", default=False):
            return 1
        path.rename(path.with_suffix(".toml.broken"))
    elif cfg is not None:
        say(f"\nExisting setup found ({len(cfg.mail.accounts)} mail account(s), {len(cfg.backups)} backup(s)).")
        if not ask_yes("Keep it and add to it?"):
            if not ask_yes("Start over with a fresh config? (the old one is kept as config.toml.bak)", default=False):
                return 0
            path.replace(path.with_suffix(".toml.bak"))
            cfg = None

    if cfg is None:
        heading("Step 1 — Where to save email attachments")
        root = Path(ask("Folder for saved attachments", "~/Documents/Email Attachments")).expanduser()
        lookback = ask_int("On the first run, look back how many days? (0 = all mail ever)", 365)
        interval = ask_int("Check for new mail every how many minutes?", 30, 5)
        paths.ensure_private_dir(path.parent)
        path.write_text(base_config(root.absolute(), lookback, interval), encoding="utf-8")
        cfg = config.load()[0]
        ok(f"Created {path}")

    heading("Step 2 — Email accounts")
    if cfg.mail.accounts:
        say("Current: " + ", ".join(f"{a.name} ({a.label})" for a in cfg.mail.accounts))
    while ask_yes("Add an email account?", default=not cfg.mail.accounts):
        add_account(cfg)

    if cfg.mail.accounts and not cfg.ai.enabled:
        setup_ai(cfg)

    heading("Step 3 — Cloud drive backup")
    if cfg.backups:
        say("Current: " + ", ".join(b.name for b in cfg.backups))
    while ask_yes("Set up a OneDrive (or other cloud) backup?", default=not cfg.backups):
        add_backup(cfg)

    offer_schedule(cfg)

    heading("All set")
    say(f"Config:  {cfg.path}")
    say(f"Files:   {cfg.mail.root}")
    say(f"Logs:    {paths.log_dir()}")
    say("Useful commands:")
    say("  filekeeper run mail --dry-run --limit 20   preview where files would go")
    say("  filekeeper run all                         run everything now")
    say("  filekeeper status                          what happened recently")
    say("  filekeeper doctor                          check that everything works")
    if cfg.mail.accounts and ask_yes("\nPreview the first 20 emails now (nothing is saved)?"):
        from .runtime import setup_logging
        from .mail.runner import run_mail
        from .state import State

        setup_logging()
        state = State()
        try:
            run_mail(cfg, state, dry_run=True, interactive=True, limit=20)
        finally:
            state.close()
    return 0
