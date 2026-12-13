"""Everything the app window can do, as plain Python (no HTTP in here, so it is easy to test).

Each method takes and returns JSON-friendly data. Problems the person can fix raise ``UserError`` with a
message written for them; the web layer shows it as-is.
"""

from __future__ import annotations

import collections
import logging
import os
import re
import shutil
import sys
import threading
import time
import tomllib
from dataclasses import asdict
from pathlib import Path

from .. import __version__, backup, config, paths, scheduler, secrets
from .. import updater
from ..mail.ai import CODEX_MODELS
from ..mail.folders import FolderIndex
from .. import uploads as uploads_mod
from ..backup import BackupError
from ..config import Config, ConfigError, MailAccount
from ..mail.imap import PRESETS, AuthError, ImapSource, SourceError
from ..runtime import AlreadyRunning, single_instance
from ..state import State


class UserError(Exception):
    """A problem to show to the person, in plain words."""


PROVIDERS = [
    {"id": "gmail", "label": "Gmail / Google Workspace", "kind": "password"},
    {"id": "icloud", "label": "iCloud Mail", "kind": "password"},
    {"id": "outlook", "label": "Outlook.com / Hotmail / Microsoft 365", "kind": "outlook"},
    {"id": "yahoo", "label": "Yahoo Mail", "kind": "password"},
    {"id": "aol", "label": "AOL Mail", "kind": "password"},
    {"id": "fastmail", "label": "Fastmail", "kind": "password"},
    {"id": "applemail", "label": "Apple Mail app (every account in it)", "kind": "local", "only": "darwin"},
    {"id": "thunderbird", "label": "Thunderbird", "kind": "local"},
    {"id": "folder", "label": "A folder of .eml / .emlx / .mbox files", "kind": "local"},
    {"id": "other", "label": "Other (any IMAP server)", "kind": "password"},
]


def ago(ts: float | None) -> str:
    if not ts:
        return "never"
    seconds = max(0, time.time() - ts)
    for limit, unit, size in ((90, "second", 1), (5400, "minute", 60), (129600, "hour", 3600)):
        if seconds < limit:
            n = max(1, round(seconds / size))
            return "just now" if unit == "second" else f"{n} {unit}{'s' if n != 1 else ''} ago"
    n = round(seconds / 86400)
    return f"{n} days ago"


def app_bundle_path() -> str:
    """What to give Full Disk Access on a Mac: the .app when installed as one, otherwise the Python."""
    exe = os.path.realpath(sys.executable)
    marker = exe.find(".app/Contents/")
    return exe[: marker + 4] if marker >= 0 else exe


class JobRunner:
    """Runs one mail or backup pass at a time on a background thread and keeps its log for the window."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.state: dict = {"running": False, "task": None, "lines": [], "result": None, "started": None}

    def snapshot(self) -> dict:
        with self.lock:
            return {**self.state, "lines": list(self.state["lines"])[-200:]}

    def start(self, task: str, work) -> None:
        with self.lock:
            if self.state["running"]:
                raise UserError("Something is already running. Wait for it to finish.")
            self.state = {"running": True, "task": task, "lines": [], "result": None, "started": time.time()}
        threading.Thread(target=self._run, args=(task, work), daemon=True).start()

    def _run(self, task: str, work) -> None:
        handler = _ListHandler(self)
        app_log = logging.getLogger("filekeeper")
        previous_level = app_log.level
        if app_log.getEffectiveLevel() > logging.INFO:
            app_log.setLevel(logging.INFO)  # progress lines are what the window shows while it works
        root = logging.getLogger()
        root.addHandler(handler)
        try:
            text, ok = work()
        except AlreadyRunning:
            text, ok = "That is already running in the background; it will finish on its own.", True
        except Exception as exc:  # noqa: BLE001 - shown to the person, details are in the log
            logging.getLogger("filekeeper").exception("%s failed", task)
            text, ok = f"It stopped with an error: {exc}", False
        finally:
            root.removeHandler(handler)
            app_log.setLevel(previous_level)
        with self.lock:
            self.state.update(running=False, result={"ok": ok, "text": text, "at": time.time()})


class _ListHandler(logging.Handler):
    def __init__(self, job: JobRunner):
        super().__init__(level=logging.INFO)
        self.job = job
        self.setFormatter(logging.Formatter("%(message)s"))

    def emit(self, record: logging.LogRecord) -> None:
        if record.name.split(".")[0] in ("filekeeper",):
            with self.job.lock:
                self.job.state["lines"].append(self.format(record))


class Controller:
    def __init__(self) -> None:
        self.job = JobRunner()
        self._outlook: dict | None = None
        self._upload_signin: dict | None = None
        self.request_quit = lambda: None          # the window's server sets this, so an update can close the app

    # ------------------------------------------------------------------ config access

    def _cfg(self) -> Config:
        try:
            return config.load()[0]
        except ConfigError as exc:
            raise UserError(str(exc)) from None

    def _path(self) -> Path:
        return paths.config_file()

    def configured(self) -> bool:
        return self._path().exists()

    def first_run(self, root: str, lookback_days: int = 365, interval_minutes: int = 30) -> dict:
        from ..wizard import base_config

        target = Path(root).expanduser()
        if not target.is_absolute():
            raise UserError("Please give a full folder path, for example C:\\Users\\you\\Documents\\Email Attachments")
        if self.configured():
            raise UserError("FileKeeper is already set up.")
        paths.ensure_private_dir(self._path().parent)
        self._path().write_text(base_config(target, max(0, int(lookback_days)), max(5, int(interval_minutes))),
                                encoding="utf-8")
        self._cfg()  # make sure what was written loads
        return self.snapshot()

    # ------------------------------------------------------------------ the overview

    def snapshot(self) -> dict:
        info: dict = {
            "version": __version__,
            "platform": sys.platform,
            "configured": self.configured(),
            "providers": [p for p in PROVIDERS if p.get("only", sys.platform) == sys.platform],
            "job": self.job.snapshot(),
            "config_path": str(self._path()),
            "full_disk_access_path": app_bundle_path() if sys.platform == "darwin" else None,
        }
        if not info["configured"]:
            info["default_root"] = str(Path.home() / "Documents" / "Email Attachments")
            return info
        try:
            cfg = self._cfg()
        except UserError as exc:
            info["config_error"] = str(exc)
            return info
        state = State()
        try:
            accounts = []
            for a in cfg.mail.accounts:
                last = state.last_run("mail", a.name)
                summary = last.summary if last else {}
                accounts.append({
                    "name": a.name, "provider": a.provider, "label": a.label, "enabled": a.enabled,
                    "saved_total": state.saved_count(a.name),
                    "last": None if last is None else {
                        "when": ago(last.started_at), "status": last.status, "error": last.error,
                        "messages": summary.get("messages", 0), "files_saved": summary.get("files_saved", 0),
                        "blocked": summary.get("blocked", 0), "quarantined": summary.get("quarantined", 0),
                    },
                })
            counts = state.unsafe_count()
            backups = []
            for job in cfg.backups:
                for dest in job.destinations:
                    last_ok = state.last_run("backup", f"{job.name}|{dest}", status="ok")
                    last = state.last_run("backup", f"{job.name}|{dest}")
                    backups.append({"name": job.name, "destination": str(dest),
                                    "last_ok": ago(last_ok.started_at) if last_ok else "never",
                                    "last_status": last.status if last else None, "error": last.error if last else None})
            uploads = []
            for t in cfg.uploads:
                last = state.last_run("upload", t.name)
                uploads.append({
                    "name": t.name, "provider": t.provider, "service": t.service, "kind": t.kind, "label": t.label,
                    "enabled": t.enabled, "sent_total": state.uploaded_count(t.name),
                    "last": None if last is None else {
                        "when": ago(last.started_at), "status": last.status, "error": last.error,
                        "uploaded": last.summary.get("uploaded", 0)},
                })
        finally:
            state.close()
        from ..safety import Scanner

        how, why = updater.install_method()
        info.update({
            "sorting": {"mode": cfg.sorting.mode},
            "updates": {"mode": cfg.updates.mode, "channel": cfg.updates.channel, "repo": cfg.updates.repo,
                        "can_install": bool(how), "problem": None if how else why},
            "uploads": uploads,
            "upload_providers": [
                {k: v for k, v in p.items() if k in ("id", "label", "short", "kind", "auth", "note", "fields", "path", "path_hint",
                                                     "path_required")} for p in uploads_mod.PROVIDERS],
            "root": str(cfg.mail.root),
            "interval_minutes": cfg.mail.interval_minutes,
            "lookback_days": cfg.mail.lookback_days,
            "notify_on_error": cfg.notify_on_error,
            "accounts": accounts,
            "backups": backups,
            "safety": {
                "enabled": cfg.safety.enabled, "on_dangerous": cfg.safety.on_dangerous,
                "on_suspicious": cfg.safety.on_suspicious, "trusted_senders": cfg.safety.trusted_senders,
                "check_sender_auth": cfg.safety.check_sender_auth, "clamav": cfg.safety.clamav,
                "clamav_found": Scanner(cfg.safety).clamav_path(),
                "blocked": counts.get("block", 0), "held": counts.get("quarantine", 0),
                "quarantine_folder": str(cfg.mail.root / cfg.safety.quarantine_folder),
            },
            "ai": {"enabled": cfg.ai.enabled, "has_key": bool(secrets.anthropic_key()), "model": cfg.ai.model,
                   "provider": cfg.ai.provider, "ollama_model": cfg.ai.ollama_model, "codex_model": cfg.ai.codex_model,
                   "codex_models": CODEX_MODELS},
            "schedule": {"supported": scheduler.supported() is None, "problem": scheduler.supported(),
                         "tasks": scheduler.status() if scheduler.supported() is None else {}},
            "thunderbird": [str(p) for p in _thunderbird()],
        })
        return info

    # ------------------------------------------------------------------ running things

    def run(self, task: str) -> dict:
        if task not in ("mail", "backup", "upload"):
            raise UserError("Unknown task")
        cfg = self._cfg()
        if task == "upload" and not any(u.enabled for u in cfg.uploads):
            raise UserError("Add an upload destination first.")
        if task == "mail" and not any(a.enabled for a in cfg.mail.accounts):
            raise UserError("Add an email account first.")
        if task == "backup" and not cfg.backups:
            raise UserError("No backups are set up. Use `filekeeper add-backup` (backups are set up from the command line for now).")

        def work() -> tuple[str, bool]:
            state = State()
            try:
                with single_instance(task):
                    if task == "mail":
                        from ..mail.runner import run_mail

                        results = run_mail(cfg, state, interactive=False)
                        bad = [f"{n}: {r.error}" for n, r in results.items() if r.error]
                        lines = [f"{n}: {r.line()}" for n, r in results.items() if not r.error]
                        ok = not bad
                        if cfg.uploads:
                            sent = uploads_mod.run_uploads(cfg, state, settle=0)
                            lines += uploads_mod.summary_line(sent).splitlines()
                            ok = ok and not any(r.status in ("error", "partial") for r in sent)
                        return "\n".join(lines + bad) or "Nothing to check.", ok
                    if task == "upload":
                        sent = uploads_mod.run_uploads(cfg, state)
                        return uploads_mod.summary_line(sent) or "Nothing to upload.", \
                            not any(r.status in ("error", "partial") for r in sent)
                    from ..backup import run_backups

                    results = run_backups(cfg, state, scheduled=False, progress=False)
                    bad = [r for r in results if r.status in ("error", "partial")]
                    return ("Backup finished." if not bad else "; ".join(f"{r.job}: {r.detail}" for r in bad)), not bad
            finally:
                state.close()

        self.job.start(task, work)
        return self.job.snapshot()

    def job_status(self) -> dict:
        return self.job.snapshot()

    # ------------------------------------------------------------------ accounts

    def _taken(self, cfg: Config) -> set[str]:
        return {a.name for a in cfg.mail.accounts}

    def _name_for(self, cfg: Config, wanted: str | None, fallback: str) -> str:
        name = (wanted or fallback).strip()
        if not re.fullmatch(r"[A-Za-z0-9_.-]+", name):
            raise UserError("The short name can only use letters, numbers, - _ and .")
        if name in self._taken(cfg):
            raise UserError(f"There is already an account called {name!r}.")
        return name

    def add_imap(self, kind: str, email: str, password: str, name: str | None = None, host: str | None = None,
                 port: int | None = None) -> dict:
        cfg = self._cfg()
        email = email.strip().lower()
        if not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", email):
            raise UserError("That doesn't look like an email address.")
        if not password.strip():
            raise UserError("Enter the app password.")
        preset = PRESETS.get(kind, {})
        host = preset.get("host") or (host or "").strip()
        if not host:
            raise UserError("Enter the mail server's address, for example imap.example.com.")
        from ..wizard import _suggest_name

        account = MailAccount(
            name=self._name_for(cfg, name, _suggest_name(kind, email, self._taken(cfg))), provider="imap",
            email=email, host=host, port=int(port or 993), username=email,
            folders=list(preset.get("folders", ["INBOX"])),
        )
        secret = password.replace(" ", "") if preset else password
        try:
            found = ImapSource(account, secret, state=None, lookback_days=0, want=lambda _: True,
                               attachments_only=False).test()
        except (AuthError, SourceError) as exc:
            raise UserError(str(exc)) from None
        if not found:
            account.folders = ["INBOX"]
        secrets.set(account.secret_key, secret)
        config.append_block(cfg.path, config.account_block(account))
        return {"name": account.name, "scanning": found or ["INBOX"]}

    def add_local(self, kind: str, path: str | None = None, account_id: str | None = None,
                  name: str | None = None) -> dict:
        from ..mail.local import LocalSource

        cfg = self._cfg()
        if kind == "applemail":
            account = MailAccount(name=self._name_for(cfg, name, "apple-mail"), provider="applemail", email="",
                                  account_id=account_id or None, folders=[])
        else:
            folder = Path((path or "").strip().strip('"')).expanduser()
            if not path or not folder.exists():
                raise UserError("That folder doesn't exist.")
            account = MailAccount(name=self._name_for(cfg, name, "thunderbird" if kind == "thunderbird" else "mail-folder"),
                                  provider="folder", email="", path=str(folder), folders=[])
        try:
            found = LocalSource(account, state=None, lookback_days=0, want=lambda _: True).test()
        except (SourceError, PermissionError) as exc:
            raise UserError(str(exc)) from None
        config.append_block(cfg.path, config.account_block(account))
        return {"name": account.name, "found": found}

    def apple_mail_accounts(self) -> list[dict]:
        from ..mail.local import apple_mail_accounts

        try:
            return [asdict(a) for a in apple_mail_accounts()]
        except SourceError as exc:
            raise UserError(str(exc)) from None

    def start_outlook(self, email: str, client_id: str, name: str | None = None) -> dict:
        from ..mail.graph import OutlookAuth

        cfg = self._cfg()
        email = email.strip().lower()
        client_id = client_id.strip()
        if not re.fullmatch(r"[A-Za-z0-9._-]+@[^@\s]+", email):
            raise UserError("That doesn't look like an email address.")
        if not re.fullmatch(r"[0-9a-fA-F-]{36}", client_id):
            raise UserError("The Application (client) ID is 36 characters like 1234abcd-…. See the steps on this page.")
        tenant = "consumers" if email.endswith(("@outlook.com", "@hotmail.com", "@live.com", "@msn.com")) else "common"
        from ..wizard import _suggest_name

        account = MailAccount(name=self._name_for(cfg, name, _suggest_name("outlook", email, self._taken(cfg))),
                              provider="outlook", email=email, client_id=client_id, tenant=tenant)
        auth = OutlookAuth(account)
        try:
            flow = auth.begin_device_flow()
        except AuthError as exc:
            raise UserError(str(exc)) from None
        entry = {"status": "waiting", "code": flow["user_code"],
                 "url": flow.get("verification_uri", "https://microsoft.com/devicelogin"), "account": account.name,
                 "message": None}
        self._outlook = entry

        def finish() -> None:
            from ..mail.graph import OutlookSource

            try:
                auth.finish_device_flow(flow)
                OutlookSource(account, state=None, lookback_days=0, want=lambda _: True, attachments_only=True,
                              interactive=False, auth=auth).test()
                config.append_block(cfg.path, config.account_block(account))
                entry.update(status="ok", message=f"{account.name} is connected.")
            except (AuthError, SourceError, ConfigError) as exc:
                entry.update(status="error", message=str(exc))
            except Exception as exc:  # noqa: BLE001
                entry.update(status="error", message=f"Sign-in failed: {exc}")

        threading.Thread(target=finish, daemon=True).start()
        return dict(entry)

    def outlook_status(self) -> dict:
        return dict(self._outlook or {"status": "none"})

    def update_password(self, name: str, password: str) -> dict:
        cfg = self._cfg()
        account = cfg.account(name)
        if account is None or account.provider != "imap":
            raise UserError("That account doesn't use a password.")
        preset = next((k for k, v in PRESETS.items() if v["host"] == account.host), None)
        secret = password.replace(" ", "") if preset else password
        try:
            ImapSource(account, secret, state=None, lookback_days=0, want=lambda _: True,
                       attachments_only=False).test()
        except (AuthError, SourceError) as exc:
            raise UserError(str(exc)) from None
        secrets.set(account.secret_key, secret)
        return {"ok": True}

    def remove_account(self, name: str) -> dict:
        cfg = self._cfg()
        if cfg.account(name) is None:
            raise UserError("No such account.")
        config.remove_account_block(cfg.path, name)
        secrets.delete(f"mail:{name}")
        paths.msal_cache_file(name).unlink(missing_ok=True)
        self._reschedule(self._cfg())
        return {"ok": True}

    def set_account_enabled(self, name: str, enabled: bool) -> dict:
        cfg = self._cfg()
        account = cfg.account(name)
        if account is None:
            raise UserError("No such account.")
        config.remove_account_block(cfg.path, name)
        account.enabled = bool(enabled)
        config.append_block(cfg.path, config.account_block(account))
        return {"ok": True}

    # ------------------------------------------------------------------ folders

    def folder_list(self) -> dict:
        cfg = self._cfg()
        index = FolderIndex(cfg.mail.root, cfg.safety.quarantine_folder)
        return {"root": str(cfg.mail.root), "folders": index.paths, "truncated": index.truncated}

    # ------------------------------------------------------------------ updates

    def update_info(self, force: bool = False) -> dict:
        cfg = self._cfg()
        state = State()
        try:
            return updater.check(cfg, state, force=bool(force))
        finally:
            state.close()

    def skip_update(self, version: str) -> dict:
        state = State()
        try:
            updater.skip_version(state, str(version))
        finally:
            state.close()
        return {"ok": True}

    def install_update(self) -> dict:
        cfg = self._cfg()
        how, why = updater.install_method()
        if not how:
            raise UserError(why)

        def work() -> tuple[str, bool]:
            state = State()
            shown = [0.0]

            def progress(got: int, total: int) -> None:
                if time.time() - shown[0] >= 2:
                    shown[0] = time.time()
                    logging.getLogger("filekeeper").info(
                        "Downloading the update… %s", f"{got * 100 // total}%" if total else f"{got // 1048576} MB")

            try:
                message = updater.apply(cfg, state, relaunch=True, progress=progress)
            except updater.UpdateError as exc:
                return str(exc), False
            finally:
                state.close()
            threading.Timer(2.5, self.request_quit).start()       # the installer takes over once FileKeeper has closed
            return message, True

        self.job.start("update", work)
        return self.job.snapshot()

    # ------------------------------------------------------------------ upload destinations

    def add_upload(self, provider_id: str, values: dict | None = None, path: str = "", name: str | None = None,
                   include_existing: bool = True) -> dict:
        """Connect a destination that doesn't need a browser sign-in (passwords, folders, MediaFire)."""
        try:
            p = uploads_mod.provider(provider_id)
        except BackupError as exc:
            raise UserError(str(exc)) from None
        if p["auth"] == "oauth":
            raise UserError("This service signs in through your browser.")
        cfg = self._cfg()
        try:
            target = uploads_mod.create_target(cfg, provider_id, values or {}, path, name, bool(include_existing))
        except BackupError as exc:
            raise UserError(str(exc)) from None
        return {"name": target.name}

    def start_upload_signin(self, provider_id: str, path: str = "", name: str | None = None,
                            include_existing: bool = True) -> dict:
        """Browser sign-in (Google Drive, OneDrive, Dropbox…). Runs in the background; poll upload_signin_status."""
        try:
            p = uploads_mod.provider(provider_id)
        except BackupError as exc:
            raise UserError(str(exc)) from None
        if p["auth"] != "oauth":
            raise UserError("This service doesn't use a browser sign-in.")
        cfg = self._cfg()
        self._claim_signin()
        entry = {"status": "waiting", "url": None, "message": None}
        self._upload_signin = entry

        def work() -> None:
            try:
                target = uploads_mod.create_target(cfg, provider_id, {}, path, name, bool(include_existing),
                                                   on_url=lambda url: entry.update(url=url))
                entry.update(status="ok", message=f"{target.name} is connected.")
            except BackupError as exc:
                entry.update(status="error", message=str(exc))
            except Exception as exc:  # noqa: BLE001
                entry.update(status="error", message=f"Sign-in failed: {exc}")

        threading.Thread(target=work, daemon=True).start()
        return dict(entry)

    def _claim_signin(self) -> None:
        if self._upload_signin and self._upload_signin["status"] == "waiting":
            raise UserError("A sign-in is already in progress. Finish it (or wait a few minutes) first.")

    def upload_signin_status(self) -> dict:
        return dict(self._upload_signin or {"status": "none"})

    def reconnect_upload(self, name: str, values: dict | None = None) -> dict:
        cfg = self._cfg()
        target = cfg.upload(name)
        if target is None:
            raise UserError("No such destination.")
        p = uploads_mod.PROVIDER_BY_ID.get(target.provider)
        if target.kind == "rclone" and not (p and p["auth"] == "fields"):
            self._claim_signin()
            entry = {"status": "waiting", "url": None, "message": None}
            self._upload_signin = entry

            def work() -> None:
                try:
                    uploads_mod.reconnect_target(cfg, target, None, on_url=lambda url: entry.update(url=url))
                    entry.update(status="ok", message=f"{target.name} is connected again.")
                except BackupError as exc:
                    entry.update(status="error", message=str(exc))

            threading.Thread(target=work, daemon=True).start()
            return dict(entry)
        try:
            uploads_mod.reconnect_target(cfg, target, values or {})
        except BackupError as exc:
            raise UserError(str(exc)) from None
        return {"status": "ok", "message": f"{target.name} is connected again."}

    def remove_upload(self, name: str) -> dict:
        cfg = self._cfg()
        state = State()
        try:
            if not uploads_mod.remove_target(cfg, name, state):
                raise UserError("No such destination.")
        finally:
            state.close()
        return {"ok": True}

    def set_upload_enabled(self, name: str, enabled: bool) -> dict:
        cfg = self._cfg()
        target = cfg.upload(name)
        if target is None:
            raise UserError("No such destination.")
        config.remove_block(cfg.path, "[[upload]]", name)
        target.enabled = bool(enabled)
        config.append_block(cfg.path, config.upload_block(target))
        return {"ok": True}

    # ------------------------------------------------------------------ safety review

    def unsafe_items(self) -> list[dict]:
        cfg = self._cfg()
        state = State()
        try:
            rows = state.unsafe_items()
        finally:
            state.close()
        out = []
        for r in rows:
            path = Path(r["path"]) if r["path"] else None
            out.append({
                "id": r["id"], "account": r["account"], "sender": r["sender"], "subject": r["subject"],
                "filename": r["filename"], "verdict": r["verdict"], "action": r["action"], "reasons": r["reasons"],
                "when": ago(r["created_at"]), "present": bool(path and path.is_file()),
                "can_release": r["verdict"] == "suspicious" and r["action"] == "quarantine"
                and bool(path and path.is_file()),
            })
        return out

    def release(self, item_id: int) -> dict:
        """The person has looked at a held file and wants to keep it: move it out of quarantine."""
        cfg = self._cfg()
        state = State()
        try:
            row = state.unsafe_item(int(item_id))
            if row is None:
                raise UserError("That item no longer exists.")
            if row["verdict"] != "suspicious" or row["action"] != "quarantine":
                raise UserError("Only suspicious files that were held can be kept. Dangerous files are never saved.")
            held = Path(row["path"] or "")
            quarantine = (cfg.mail.root / cfg.safety.quarantine_folder).resolve()
            if not held.is_file() or not held.resolve().is_relative_to(quarantine):
                raise UserError("The held file isn't there any more.")
            name = held.name.removesuffix(".unsafe")
            target = cfg.mail.root / "Released" / held.parent.name / name
            n = 2
            while target.exists():
                target = target.with_name(f"{Path(name).stem} ({n}){Path(name).suffix}")
                n += 1
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(held), str(target))
            os.chmod(target, 0o644)
            state.mark_released(int(item_id), str(target))
            return {"path": target.relative_to(cfg.mail.root).as_posix()}
        finally:
            state.close()

    # ------------------------------------------------------------------ settings

    def save_settings(self, data: dict) -> dict:
        cfg = self._cfg()
        path = cfg.path

        def put(table: str, key: str, value) -> None:
            try:
                config.set_value(path, table, key, value)
            except (ConfigError, tomllib.TOMLDecodeError) as exc:
                raise UserError(str(exc)) from None

        if "root" in data:
            root = Path(str(data["root"]).strip().strip('"')).expanduser()
            if not root.is_absolute():
                raise UserError("The attachment folder needs a full path.")
            put("mail", "root", str(root))
        for key, low in (("interval_minutes", 5), ("lookback_days", 0)):
            if key in data:
                try:
                    value = int(data[key])
                except (TypeError, ValueError):
                    raise UserError(f"{key.replace('_', ' ')} must be a whole number.") from None
                if value < low:
                    raise UserError(f"{key.replace('_', ' ')} must be at least {low}.")
                put("mail", key, value)
        safety = data.get("safety") or {}
        for key in ("on_suspicious", "on_dangerous", "clamav"):
            if key in safety:
                put("safety", key, str(safety[key]))
        if "check_sender_auth" in safety:
            put("safety", "check_sender_auth", bool(safety["check_sender_auth"]))
        if "trusted_senders" in safety:
            senders = [s.strip() for s in safety["trusted_senders"] if str(s).strip()]
            put("safety", "trusted_senders", senders)
        srt = data.get("sorting") or {}
        if "mode" in srt:
            if srt["mode"] not in config.SORT_MODES:
                raise UserError(f"sorting mode must be one of: {', '.join(config.SORT_MODES)}")
            put("sorting", "mode", str(srt["mode"]))
        upd = data.get("updates") or {}
        for key, allowed in (("mode", config.UPDATE_MODES), ("channel", config.UPDATE_CHANNELS)):
            if key in upd:
                if upd[key] not in allowed:
                    raise UserError(f"updates {key} must be one of: {', '.join(allowed)}")
                put("updates", key, str(upd[key]))
        if "notify_on_error" in data:
            text = path.read_text(encoding="utf-8")
            line = f"notify_on_error = {'true' if data['notify_on_error'] else 'false'}"
            text = re.sub(r"(?m)^notify_on_error\s*=\s*\w+", line, text, count=1) if re.search(
                r"(?m)^notify_on_error\s*=", text) else line + "\n" + text
            config.parse(tomllib.loads(text), path)
            path.write_text(text, encoding="utf-8")
        self._reschedule(self._cfg())
        return self.snapshot()

    def ai_models(self) -> dict:
        from ..mail.ai import ollama_models

        models, error = ollama_models(self._cfg().ai.ollama_url)
        return {"models": models or [], "error": error}

    def set_ai(self, enabled: bool, key: str | None = None, provider: str | None = None,
               model: str | None = None) -> dict:
        cfg = self._cfg()
        provider = provider or cfg.ai.provider
        if provider not in ("anthropic", "ollama", "codex"):
            raise UserError("Choose Claude, ChatGPT or a model on this computer.")
        if enabled and provider == "codex":
            from ..mail.ai import check_codex

            cfg.ai.codex_model = (model or "").strip() or cfg.ai.codex_model
            error = check_codex(cfg.ai)
            if error:
                raise UserError(error)
            try:
                config.set_value(cfg.path, "ai", "codex_model", cfg.ai.codex_model)
            except ConfigError as exc:
                raise UserError(str(exc)) from None
            config.set_value(cfg.path, "ai", "provider", "codex")
            config.set_value(cfg.path, "ai", "enabled", True)
            return self.snapshot()
        if enabled and provider == "ollama":
            from ..mail.ai import check_ollama

            cfg.ai.ollama_model = (model or "").strip() or cfg.ai.ollama_model
            error = check_ollama(cfg.ai)
            if error:
                raise UserError(error)
            config.set_value(cfg.path, "ai", "ollama_model", cfg.ai.ollama_model)
            config.set_value(cfg.path, "ai", "provider", "ollama")
            config.set_value(cfg.path, "ai", "enabled", True)
            return self.snapshot()
        if enabled:
            config.set_value(cfg.path, "ai", "provider", "anthropic")
            key = (key or "").strip() or secrets.anthropic_key()
            if not key:
                raise UserError("Paste your Anthropic API key (it starts with sk-ant-).")
            from ..mail.ai import check_key

            error = check_key(cfg.ai, key)
            if error:
                raise UserError(error)
            if key != secrets.anthropic_key():
                secrets.set("anthropic", key)
        config.set_value(cfg.path, "ai", "enabled", bool(enabled))
        return self.snapshot()

    # ------------------------------------------------------------------ schedule

    def _reschedule(self, cfg: Config) -> None:
        """Keep an installed schedule in step with accounts and settings."""
        if scheduler.supported() is None and any(v != "not installed" for v in scheduler.status().values()):
            try:
                scheduler.install(cfg)
            except (RuntimeError, OSError):
                logging.getLogger("filekeeper").warning("could not update the schedule", exc_info=True)

    def set_schedule(self, on: bool) -> dict:
        problem = scheduler.supported()
        if problem:
            raise UserError(problem)
        cfg = self._cfg()
        try:
            if on:
                if not (cfg.mail.accounts or cfg.backups):
                    raise UserError("Add an email account first.")
                scheduler.install(cfg)
            else:
                scheduler.remove()
        except RuntimeError as exc:
            raise UserError(str(exc)) from None
        return self.snapshot()

    # ------------------------------------------------------------------ logs

    def log_tail(self, lines: int = 200) -> str:
        path = paths.log_dir() / "filekeeper.log"
        if not path.exists():
            return ""
        with open(path, encoding="utf-8", errors="replace") as fh:
            return "".join(collections.deque(fh, maxlen=max(10, min(int(lines), 1000))))


def _thunderbird() -> list[Path]:
    from ..mail.local import thunderbird_mail_dirs

    return thunderbird_mail_dirs()
