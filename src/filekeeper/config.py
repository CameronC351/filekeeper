"""Loading and validating config.toml.

The file is meant to be edited by hand, so every error message names the
setting that is wrong and what it should look like.
"""

from __future__ import annotations

import re
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from . import paths
from .safety import SafetySettings

PROVIDERS = ("imap", "outlook", "applemail", "folder")
LOCAL_PROVIDERS = ("applemail", "folder")  # read mail already on this computer; no login
BACKUP_MODES = ("mirror", "copy")

DEFAULT_IGNORE_EXTENSIONS = [".ics", ".vcs", ".p7s", ".p7m", ".asc", ".sig", ".vcf"]
DEFAULT_IGNORE_FILENAMES = ["winmail.dat", "smime.p7s", "signature.asc"]

DEFAULT_CATEGORIES = [
    ("Receipts & Invoices", "purchase receipts, invoices, order confirmations, bills, payment confirmations"),
    ("Financial", "bank, credit card and investment statements, tax forms (W-2, 1099, returns), pay stubs, loans"),
    ("Work", "documents for a job or business: reports, presentations, contracts with clients, timesheets"),
    ("School", "coursework, assignments, syllabi, transcripts, report cards, school forms"),
    ("Travel", "tickets, boarding passes, itineraries, hotel and rental bookings"),
    ("Medical", "medical records, lab results, prescriptions, insurance claims and EOBs"),
    ("Legal & Government", "contracts, leases, IDs, licences, government letters, signed agreements"),
    ("Photos", "personal photos and videos"),
    ("Personal", "personal letters, hobbies, family documents and anything personal that fits nowhere else"),
]


class ConfigError(Exception):
    pass


@dataclass
class Rule:
    folder: str | None = None
    skip: bool = False
    save_email: bool = False
    from_: list[str] = field(default_factory=list)
    subject: str | None = None
    filename: list[str] = field(default_factory=list)
    extensions: list[str] = field(default_factory=list)
    accounts: list[str] = field(default_factory=list)

    @property
    def message_level(self) -> bool:
        """True when the rule can match without looking at a specific file."""
        return not self.filename and not self.extensions


@dataclass
class MailAccount:
    name: str
    provider: str
    email: str
    host: str | None = None
    port: int = 993
    username: str | None = None
    folders: list[str] = field(default_factory=lambda: ["INBOX"])
    client_id: str | None = None
    tenant: str = "common"
    enabled: bool = True
    path: str | None = None            # applemail: Mail's data folder (auto-detected if empty); folder: the folder
    account_id: str | None = None      # applemail: only this account's folder (a UUID); empty = every account
    exclude_folders: list[str] = field(default_factory=list)

    @property
    def secret_key(self) -> str:
        return f"mail:{self.name}"

    @property
    def local(self) -> bool:
        return self.provider in LOCAL_PROVIDERS

    @property
    def label(self) -> str:
        """What to show people: the address, or where local mail is read from."""
        if self.email:
            return self.email
        return self.path or ("Apple Mail" if self.provider == "applemail" else self.provider)


@dataclass
class Category:
    name: str
    description: str = ""


@dataclass
class AISettings:
    enabled: bool = False
    model: str = "claude-opus-5-5"
    effort: str = "low"
    send_body_snippet: bool = True
    subfolders: bool = True
    provider: str = "anthropic"                 # anthropic (Claude, needs a key) | ollama (a free model on this computer)
    ollama_model: str = "gemma3:12b"
    ollama_url: str = "http://127.0.0.1:11434"
    codex_model: str = "gpt-6-luna"             # for provider "codex": ChatGPT through the Codex app, using your plan
    plan_calls_per_run: int = 100               # codex only: stop after this many requests per run to spare the plan's limit
    categories: list[Category] = field(default_factory=lambda: [Category(n, d) for n, d in DEFAULT_CATEGORIES])


@dataclass
class MailSettings:
    root: Path = field(default_factory=lambda: Path.home() / "Documents" / "Email Attachments")
    path_template: str = "{category}/{year}/{filename}"
    email_filename: str = "{date} {subject}.eml"
    interval_minutes: int = 30
    lookback_days: int = 365
    dedupe: bool = True
    min_image_kb: int = 15
    min_inline_image_kb: int = 150
    max_attachment_mb: float = 0
    max_download_mb_per_run: float = 1500
    ignore_extensions: list[str] = field(default_factory=lambda: list(DEFAULT_IGNORE_EXTENSIONS))
    ignore_filenames: list[str] = field(default_factory=lambda: list(DEFAULT_IGNORE_FILENAMES))
    write_index: bool = True
    accounts: list[MailAccount] = field(default_factory=list)
    rules: list[Rule] = field(default_factory=list)


@dataclass
class BackupJob:
    name: str
    remote: str
    destinations: list[Path]
    source_path: str = ""
    mode: str = "mirror"
    keep_versions_days: int = 90
    interval_hours: float = 24
    require_external: bool = True
    exclude: list[str] = field(default_factory=list)
    extra_rclone_args: list[str] = field(default_factory=list)
    enabled: bool = True

    @property
    def source(self) -> str:
        remote = self.remote if self.remote.endswith(":") else self.remote + ":"
        return remote + self.source_path.strip("/")


UPLOAD_KINDS = ("rclone", "folder", "mediafire")
SORT_MODES = ("existing_and_new", "existing_only", "classic")
UPDATE_MODES = ("notify", "auto", "off")
UPDATE_CHANNELS = ("stable", "beta")
DEFAULT_UPDATE_REPO = "CameronC351/filekeeper"


@dataclass
class SortingSettings:
    # existing_and_new: use folders that already exist when a file fits one, make new ones when nothing does
    # existing_only:    only ever use folders that already exist (plus "Other" for files that fit nowhere)
    # classic:          ignore what's on disk; use the built-in folders and the AI's own names
    mode: str = "existing_and_new"


@dataclass
class UpdateSettings:
    mode: str = "notify"             # notify = tell me and let me choose | auto = install by itself | off = never look
    channel: str = "stable"          # stable | beta (also offers pre-releases)
    repo: str = DEFAULT_UPDATE_REPO  # the GitHub project whose Releases hold the new versions
    check_hours: float = 24


@dataclass
class UploadTarget:
    """Somewhere FileKeeper copies the files it saves: a cloud drive, a MediaFire account or another folder."""

    name: str
    kind: str = "rclone"            # rclone (most cloud services) | folder (any folder or drive) | mediafire
    provider: str = ""              # which service (a key of uploads.PROVIDERS); "custom" = set up in rclone itself
    service: str = ""               # what to call it in the window: "Google Drive", "Dropbox"…
    remote: str = ""                # rclone: the remote's name in FileKeeper's own rclone.conf
    path: str = "FileKeeper"        # folder inside the service (kind=folder: the full folder path)
    email: str = ""                 # mediafire
    app_id: str = ""                # mediafire: the developer-app id
    only_new_since: float = 0       # 0 = also upload files saved before this was set up
    exclude: list[str] = field(default_factory=list)
    enabled: bool = True

    @property
    def secret_key(self) -> str:
        return f"upload:{self.name}"

    @property
    def api_key_secret(self) -> str:
        return f"upload-key:{self.name}"

    @property
    def label(self) -> str:
        where = self.path or "/"
        return f"{self.service or self.kind} · {where}"


@dataclass
class Config:
    mail: MailSettings = field(default_factory=MailSettings)
    ai: AISettings = field(default_factory=AISettings)
    safety: SafetySettings = field(default_factory=SafetySettings)
    updates: UpdateSettings = field(default_factory=UpdateSettings)
    sorting: SortingSettings = field(default_factory=SortingSettings)
    backups: list[BackupJob] = field(default_factory=list)
    uploads: list[UploadTarget] = field(default_factory=list)
    notify_on_error: bool = True
    notify_on_success: bool = False
    rclone_path: str | None = None
    path: Path | None = None

    def account(self, name: str) -> MailAccount | None:
        return next((a for a in self.mail.accounts if a.name == name), None)

    def backup(self, name: str) -> BackupJob | None:
        return next((b for b in self.backups if b.name == name), None)

    def upload(self, name: str) -> UploadTarget | None:
        return next((u for u in self.uploads if u.name == name), None)


# --------------------------------------------------------------------------- parsing


class _Section:
    """Typed accessors over one TOML table that report errors with their location."""

    def __init__(self, data: dict[str, Any], where: str):
        if not isinstance(data, dict):
            raise ConfigError(f"{where} must be a table")
        self.data = data
        self.where = where
        self.used: set[str] = set()

    def _get(self, key: str, default: Any, types: tuple[type, ...], type_name: str) -> Any:
        self.used.add(key)
        if key not in self.data:
            return default
        value = self.data[key]
        if isinstance(value, bool) and bool not in types:
            raise ConfigError(f"{self.where}.{key} must be {type_name}, not true/false")
        if not isinstance(value, types):
            raise ConfigError(f"{self.where}.{key} must be {type_name}")
        return value

    def str(self, key: str, default: str | None = None, required: bool = False) -> str | None:
        value = self._get(key, default, (str,), "text in quotes")
        if required and not value:
            raise ConfigError(f"{self.where}.{key} is required")
        return value

    def bool(self, key: str, default: bool) -> bool:
        return self._get(key, default, (bool,), "true or false")

    def int(self, key: str, default: int, minimum: int = 0) -> int:
        value = self._get(key, default, (int,), "a whole number")
        if value < minimum:
            raise ConfigError(f"{self.where}.{key} must be at least {minimum}")
        return value

    def num(self, key: str, default: float, minimum: float = 0) -> float:
        value = self._get(key, default, (int, float), "a number")
        if value < minimum:
            raise ConfigError(f"{self.where}.{key} must be at least {minimum}")
        return float(value)

    def str_list(self, key: str, default: list[str] | None = None) -> list[str]:
        value = self._get(key, default if default is not None else [], (list, str), "a list of text values")
        if isinstance(value, str):
            value = [value]
        if not all(isinstance(v, str) for v in value):
            raise ConfigError(f"{self.where}.{key} must only contain text values")
        return list(value)

    def tables(self, key: str) -> list[dict[str, Any]]:
        value = self._get(key, [], (list,), "a list of tables")
        return value

    def warn_unknown(self, warnings: list[str]) -> None:
        for key in self.data:
            if key not in self.used:
                warnings.append(f"Unknown setting {self.where}.{key} (ignored)")


def _expand(path: str) -> Path:
    return Path(path).expanduser()


def _normalise_ext(ext: str) -> str:
    ext = ext.strip().lower()
    return ext if ext.startswith(".") else "." + ext


def _parse_rule(data: dict[str, Any], where: str, warnings: list[str]) -> Rule:
    s = _Section(data, where)
    rule = Rule(
        folder=s.str("folder"),
        skip=s.bool("skip", False),
        save_email=s.bool("save_email", False),
        from_=s.str_list("from"),
        subject=s.str("subject"),
        filename=s.str_list("filename"),
        extensions=[_normalise_ext(e) for e in s.str_list("extensions")],
        accounts=s.str_list("accounts"),
    )
    s.warn_unknown(warnings)
    if not (rule.from_ or rule.subject or rule.filename or rule.extensions or rule.accounts):
        raise ConfigError(f"{where} needs at least one condition: from, subject, filename, extensions or accounts")
    if not rule.skip and not rule.folder:
        raise ConfigError(f'{where} needs folder = "..." (or skip = true)')
    if rule.save_email and not rule.message_level:
        raise ConfigError(f"{where}: save_email rules can only use from/subject/accounts conditions")
    if rule.subject:
        try:
            re.compile(rule.subject)
        except re.error as exc:
            raise ConfigError(f"{where}.subject is not a valid pattern: {exc}") from None
    return rule


def _parse_account(data: dict[str, Any], where: str, warnings: list[str]) -> MailAccount:
    s = _Section(data, where)
    provider = s.str("provider", "imap")
    if provider not in PROVIDERS:
        raise ConfigError(f"{where}.provider must be one of: {', '.join(PROVIDERS)}")
    local = provider in LOCAL_PROVIDERS
    account = MailAccount(
        name=s.str("name", required=True),
        provider=provider,
        email=s.str("email", "" if local else None, required=not local) or "",
        host=s.str("host"),
        port=s.int("port", 993, minimum=1),
        username=s.str("username"),
        folders=s.str_list("folders", [] if local else ["INBOX"]) or ([] if local else ["INBOX"]),
        client_id=s.str("client_id"),
        tenant=s.str("tenant", "common"),
        enabled=s.bool("enabled", True),
        path=s.str("path"),
        account_id=s.str("account_id"),
        exclude_folders=s.str_list("exclude_folders"),
    )
    s.warn_unknown(warnings)
    if not re.fullmatch(r"[A-Za-z0-9_.-]+", account.name):
        raise ConfigError(f"{where}.name may only use letters, numbers, '-', '_' and '.'")
    if provider == "imap" and not account.host:
        raise ConfigError(f'{where}.host is required for IMAP accounts (e.g. "imap.gmail.com")')
    if provider == "outlook" and not account.client_id:
        raise ConfigError(f"{where}.client_id is required for Outlook accounts (see README: Outlook accounts)")
    if provider == "folder" and not account.path:
        raise ConfigError(f'{where}.path is required for folder accounts (e.g. "~/Mail/Exports")')
    if account.path:
        account.path = str(_expand(account.path))
    account.username = account.username or account.email
    return account


def _parse_backup(data: dict[str, Any], where: str, warnings: list[str]) -> BackupJob:
    s = _Section(data, where)
    job = BackupJob(
        name=s.str("name", required=True),
        remote=s.str("remote", required=True),
        destinations=[_expand(d) for d in s.str_list("destinations")],
        source_path=s.str("source_path", "") or "",
        mode=s.str("mode", "mirror"),
        keep_versions_days=s.int("keep_versions_days", 90),
        interval_hours=s.num("interval_hours", 24),
        require_external=s.bool("require_external", True),
        exclude=s.str_list("exclude"),
        extra_rclone_args=s.str_list("extra_rclone_args"),
        enabled=s.bool("enabled", True),
    )
    s.warn_unknown(warnings)
    if not re.fullmatch(r"[A-Za-z0-9 _.-]+", job.name):
        raise ConfigError(f"{where}.name may only use letters, numbers, spaces, '-', '_' and '.'")
    if job.mode not in BACKUP_MODES:
        raise ConfigError(f"{where}.mode must be one of: {', '.join(BACKUP_MODES)}")
    if not job.destinations:
        raise ConfigError(f'{where}.destinations needs at least one folder, e.g. ["/Volumes/My Drive/Backups"]')
    for dest in job.destinations:
        if not dest.is_absolute():
            raise ConfigError(f"{where}.destinations: {dest} must be a full path")
    return job


def _parse_upload(data: dict[str, Any], where: str, warnings: list[str]) -> UploadTarget:
    s = _Section(data, where)
    target = UploadTarget(
        name=s.str("name", required=True),
        kind=s.str("kind", "rclone"),
        provider=s.str("provider", "") or "",
        service=s.str("service", "") or "",
        remote=s.str("remote", "") or "",
        path=s.str("path", "FileKeeper") or "",
        email=s.str("email", "") or "",
        app_id=s.str("app_id", "") or "",
        only_new_since=s.num("only_new_since", 0),
        exclude=s.str_list("exclude"),
        enabled=s.bool("enabled", True),
    )
    s.warn_unknown(warnings)
    if not re.fullmatch(r"[A-Za-z0-9 _.-]+", target.name):
        raise ConfigError(f"{where}.name may only use letters, numbers, spaces, '-', '_' and '.'")
    if target.kind not in UPLOAD_KINDS:
        raise ConfigError(f"{where}.kind must be one of: {', '.join(UPLOAD_KINDS)}")
    if target.kind == "rclone" and not target.remote:
        raise ConfigError(f"{where}.remote is required (the name of the rclone remote)")
    if target.kind == "folder":
        target.path = str(_expand(target.path))
        if not Path(target.path).is_absolute():
            raise ConfigError(f"{where}.path must be a full folder path")
    if target.kind == "mediafire" and not (target.email and target.app_id):
        raise ConfigError(f"{where}: MediaFire needs email and app_id")
    if target.kind != "folder":
        target.path = target.path.strip("/\\")
        if ".." in target.path.replace("\\", "/").split("/"):
            raise ConfigError(f"{where}.path must not contain '..'")
    return target


def parse(data: dict[str, Any], path: Path | None = None) -> tuple[Config, list[str]]:
    warnings: list[str] = []
    top = _Section(data, "config")
    cfg = Config(
        notify_on_error=top.bool("notify_on_error", True),
        notify_on_success=top.bool("notify_on_success", False),
        rclone_path=top.str("rclone_path"),
        path=path,
    )

    m = _Section(top._get("mail", {}, (dict,), "a table"), "mail")
    defaults = MailSettings()
    mail = cfg.mail
    mail.root = _expand(m.str("root", str(defaults.root)))
    mail.path_template = m.str("path_template", defaults.path_template)
    mail.email_filename = m.str("email_filename", defaults.email_filename)
    mail.interval_minutes = m.int("interval_minutes", defaults.interval_minutes, minimum=5)
    mail.lookback_days = m.int("lookback_days", defaults.lookback_days)
    mail.dedupe = m.bool("dedupe", defaults.dedupe)
    mail.min_image_kb = m.int("min_image_kb", defaults.min_image_kb)
    mail.min_inline_image_kb = m.int("min_inline_image_kb", defaults.min_inline_image_kb)
    mail.max_attachment_mb = m.num("max_attachment_mb", defaults.max_attachment_mb)
    mail.max_download_mb_per_run = m.num("max_download_mb_per_run", defaults.max_download_mb_per_run)
    mail.ignore_extensions = [_normalise_ext(e) for e in m.str_list("ignore_extensions", defaults.ignore_extensions)]
    mail.ignore_filenames = [f.lower() for f in m.str_list("ignore_filenames", defaults.ignore_filenames)]
    mail.write_index = m.bool("write_index", defaults.write_index)
    mail.accounts = [_parse_account(a, f"mail.accounts[{i + 1}]", warnings) for i, a in enumerate(m.tables("accounts"))]
    mail.rules = [_parse_rule(r, f"mail.rules[{i + 1}]", warnings) for i, r in enumerate(m.tables("rules"))]
    m.warn_unknown(warnings)
    if not mail.root.is_absolute():
        raise ConfigError("mail.root must be a full path, e.g. \"~/Documents/Email Attachments\"")
    if "{filename}" not in mail.path_template:
        raise ConfigError("mail.path_template must contain {filename}")
    names = [a.name for a in mail.accounts]
    if len(names) != len(set(names)):
        raise ConfigError("Two mail accounts share the same name; names must be unique")

    a = _Section(top._get("ai", {}, (dict,), "a table"), "ai")
    ai = cfg.ai
    ai.enabled = a.bool("enabled", False)
    ai.model = a.str("model", ai.model)
    ai.effort = a.str("effort", ai.effort)
    ai.send_body_snippet = a.bool("send_body_snippet", True)
    ai.subfolders = a.bool("subfolders", True)
    ai.provider = a.str("provider", ai.provider)
    ai.ollama_model = a.str("ollama_model", ai.ollama_model)
    ai.ollama_url = a.str("ollama_url", ai.ollama_url)
    ai.codex_model = a.str("codex_model", ai.codex_model)
    ai.plan_calls_per_run = int(a.num("plan_calls_per_run", ai.plan_calls_per_run, minimum=1))
    if ai.provider not in ("anthropic", "ollama", "codex"):
        raise ConfigError("ai.provider must be one of: anthropic, ollama, codex")
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:-]*", ai.codex_model):
        raise ConfigError("ai.codex_model has characters a model name can't have")
    if not re.fullmatch(r"https?://[^\s/]+(?::\d+)?/?", ai.ollama_url):
        raise ConfigError('ai.ollama_url must look like "http://127.0.0.1:11434"')
    cats = a.tables("categories")
    if cats:
        ai.categories = []
        for i, c in enumerate(cats):
            cs = _Section(c, f"ai.categories[{i + 1}]")
            ai.categories.append(Category(cs.str("name", required=True), cs.str("description", "") or ""))
            cs.warn_unknown(warnings)
    if ai.effort not in ("low", "medium", "high", "xhigh", "max"):
        raise ConfigError("ai.effort must be one of: low, medium, high, xhigh, max")
    a.warn_unknown(warnings)

    sf = _Section(top._get("safety", {}, (dict,), "a table"), "safety")
    d = SafetySettings()
    cfg.safety = SafetySettings(
        enabled=sf.bool("enabled", d.enabled),
        on_dangerous=sf.str("on_dangerous", d.on_dangerous),
        on_suspicious=sf.str("on_suspicious", d.on_suspicious),
        quarantine_folder=sf.str("quarantine_folder", d.quarantine_folder),
        trusted_senders=sf.str_list("trusted_senders"),
        allow=sf.str_list("allow"),
        allow_extensions=[_normalise_ext(e) for e in sf.str_list("allow_extensions")],
        extra_dangerous_extensions=[_normalise_ext(e) for e in sf.str_list("extra_dangerous_extensions")],
        check_sender_auth=sf.bool("check_sender_auth", d.check_sender_auth),
        clamav=sf.str("clamav", d.clamav),
        max_unpacked_mb=sf.num("max_unpacked_mb", d.max_unpacked_mb, minimum=1),
    )
    sf.warn_unknown(warnings)
    if cfg.safety.on_dangerous not in ("block", "quarantine"):
        raise ConfigError("safety.on_dangerous must be \"block\" or \"quarantine\"")
    if cfg.safety.on_suspicious not in ("quarantine", "block", "allow"):
        raise ConfigError("safety.on_suspicious must be \"quarantine\", \"block\" or \"allow\"")
    if cfg.safety.clamav not in ("auto", "off", "clamdscan", "clamscan"):
        raise ConfigError("safety.clamav must be one of: auto, off, clamdscan, clamscan")
    if not cfg.safety.quarantine_folder.strip() or re.search(r"[\\/]|^\.\.?$", cfg.safety.quarantine_folder):
        raise ConfigError("safety.quarantine_folder must be a single folder name such as \"_Quarantine\"")

    so = _Section(top._get("sorting", {}, (dict,), "a table"), "sorting")
    cfg.sorting = SortingSettings(mode=so.str("mode", SortingSettings.mode))
    so.warn_unknown(warnings)
    if cfg.sorting.mode not in SORT_MODES:
        raise ConfigError(f"sorting.mode must be one of: {', '.join(SORT_MODES)}")

    up = _Section(top._get("updates", {}, (dict,), "a table"), "updates")
    du = UpdateSettings()
    cfg.updates = UpdateSettings(
        mode=up.str("mode", du.mode), channel=up.str("channel", du.channel), repo=up.str("repo", du.repo),
        check_hours=up.num("check_hours", du.check_hours, minimum=1),
    )
    up.warn_unknown(warnings)
    if cfg.updates.mode not in UPDATE_MODES:
        raise ConfigError(f"updates.mode must be one of: {', '.join(UPDATE_MODES)}")
    if cfg.updates.channel not in UPDATE_CHANNELS:
        raise ConfigError(f"updates.channel must be one of: {', '.join(UPDATE_CHANNELS)}")
    if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", cfg.updates.repo):
        raise ConfigError('updates.repo must look like "owner/project"')

    cfg.backups = [_parse_backup(b, f"backup[{i + 1}]", warnings) for i, b in enumerate(top.tables("backup"))]
    jobs = [b.name for b in cfg.backups]
    if len(jobs) != len(set(jobs)):
        raise ConfigError("Two backups share the same name; names must be unique")
    cfg.uploads = [_parse_upload(u, f"upload[{i + 1}]", warnings) for i, u in enumerate(top.tables("upload"))]
    names = [u.name for u in cfg.uploads]
    if len(names) != len(set(names)):
        raise ConfigError("Two upload destinations share the same name; names must be unique")
    top.warn_unknown(warnings)
    return cfg, warnings


def load(path: Path | None = None) -> tuple[Config, list[str]]:
    path = path or paths.config_file()
    if not path.exists():
        raise ConfigError(f"No config at {path}. Run `filekeeper setup` first.")
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(f"{path} is not valid TOML: {exc}") from None
    return parse(data, path)


# --------------------------------------------------------------------------- writing


def toml_value(value: Any) -> str:
    """Serialise the small set of value types the wizard writes."""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return repr(value)
    if isinstance(value, Path):
        value = str(value)
    if isinstance(value, str):
        escaped = (
            value.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n").replace("\t", "\\t")
        )
        return f'"{escaped}"'
    if isinstance(value, (list, tuple)):
        return "[" + ", ".join(toml_value(v) for v in value) + "]"
    raise TypeError(f"cannot write {type(value).__name__} to TOML")


def toml_table(header: str, values: dict[str, Any], comment: str | None = None) -> str:
    lines = []
    if comment:
        lines += [f"# {line}" if line else "#" for line in comment.splitlines()]
    lines.append(header)
    for key, value in values.items():
        if value is None:
            continue
        lines.append(f"{key} = {toml_value(value)}")
    return "\n".join(lines) + "\n"


def account_block(account: MailAccount) -> str:
    values: dict[str, Any] = {"name": account.name, "provider": account.provider}
    if not account.enabled:
        values["enabled"] = False
    if account.email:
        values["email"] = account.email
    if account.local:
        values |= {"path": account.path, "account_id": account.account_id}
        if account.folders:
            values["folders"] = account.folders
        if account.exclude_folders:
            values["exclude_folders"] = account.exclude_folders
    elif account.provider == "imap":
        values |= {"host": account.host, "port": account.port}
        if account.username and account.username != account.email:
            values["username"] = account.username
        values["folders"] = account.folders
    else:
        values |= {"client_id": account.client_id, "tenant": account.tenant}
    return toml_table("[[mail.accounts]]", values)


def backup_block(job: BackupJob) -> str:
    return toml_table(
        "[[backup]]",
        {
            "name": job.name,
            "remote": job.remote,
            "source_path": job.source_path,
            "destinations": [str(d) for d in job.destinations],
            "mode": job.mode,
            "keep_versions_days": job.keep_versions_days,
            "interval_hours": job.interval_hours,
            "require_external": job.require_external,
            "exclude": job.exclude,
        },
    )


def upload_block(target: UploadTarget) -> str:
    values: dict[str, Any] = {"name": target.name, "kind": target.kind, "provider": target.provider,
                              "service": target.service}
    if not target.enabled:
        values["enabled"] = False
    if target.kind == "rclone":
        values["remote"] = target.remote
    if target.kind == "mediafire":
        values |= {"email": target.email, "app_id": target.app_id}
    values["path"] = target.path
    if target.only_new_since:
        values["only_new_since"] = round(target.only_new_since)
    if target.exclude:
        values["exclude"] = target.exclude
    return toml_table("[[upload]]", values)


def _blocks(text: str) -> list[tuple[int, int, str]]:
    """(start, end, header) for each [table] / [[table]] section of the file."""
    starts = [m.start() for m in re.finditer(r"(?m)^\[", text)] + [len(text)]
    return [(starts[i], starts[i + 1], text[starts[i]:text.index("\n", starts[i])].strip() if "\n" in text[starts[i]:]
             else text[starts[i]:].strip()) for i in range(len(starts) - 1)]


def remove_account_block(path: Path, name: str) -> bool:
    """Delete one [[mail.accounts]] entry (by name). Comments elsewhere in the file are kept."""
    return remove_block(path, "[[mail.accounts]]", name)


def remove_block(path: Path, table: str, name: str) -> bool:
    """Delete one `[[table]]` entry by its name. Comments elsewhere in the file are kept."""
    text = path.read_text(encoding="utf-8")
    for start, end, header in _blocks(text):
        if header == table and re.search(rf'(?m)^name\s*=\s*"{re.escape(name)}"\s*$', text[start:end]):
            updated = text[:start].rstrip("\n") + "\n\n" + text[end:].lstrip("\n") if text[end:].strip() else \
                text[:start].rstrip("\n") + "\n"
            parse(tomllib.loads(updated), path)
            path.write_text(updated, encoding="utf-8")
            return True
    return False


def set_value(path: Path, table: str, key: str, value: Any) -> None:
    """Set `key` in `[table]`, creating the table if an older config doesn't have it yet. Keeps comments."""
    text = path.read_text(encoding="utf-8")
    header = re.search(rf"(?m)^\[{re.escape(table)}\][ \t]*$", text)
    new_line = f"{key} = {toml_value(value)}"
    if not header:
        updated = text.rstrip("\n") + f"\n\n[{table}]\n{new_line}\n"
    else:
        nxt = re.search(r"(?m)^\[", text[header.end():])
        end = header.end() + (nxt.start() if nxt else len(text) - header.end())
        section = text[header.end():end]
        line = re.compile(rf"(?m)^{re.escape(key)}\s*=\s*[^#\n]*?(\s*#.*)?$")
        if line.search(section):
            section = line.sub(lambda m: new_line + (m.group(1) or ""), section, count=1)
        else:
            section = "\n" + new_line + section
        updated = text[:header.end()] + section + text[end:]
    parse(tomllib.loads(updated), path)
    path.write_text(updated, encoding="utf-8")


def append_block(path: Path, block: str) -> None:
    """Append a [[...]] block, then re-parse so a broken file is never left behind."""
    original = path.read_text(encoding="utf-8")
    updated = original.rstrip("\n") + "\n\n" + block
    parse(tomllib.loads(updated), path)
    path.write_text(updated, encoding="utf-8")
