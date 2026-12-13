"""One pass over every mail account: fetch new mail, sort and save files."""

from __future__ import annotations

import hashlib
import logging
from dataclasses import asdict, dataclass

from .. import secrets
from ..config import Config, MailAccount
from ..fsutil import volume_missing
from ..runtime import describe_permission_error, notify
from ..safety import DANGEROUS, SAFE, Finding, Scanner, Verdict
from ..state import ReadOnlyState, State
from .ai import Classifier, make_classifier
from .folders import FolderIndex
from .imap import AuthError, ImapSource, SourceError
from .message import Attachment, HeaderInfo, ParsedMessage, parse_message, strip_attachments
from .saver import Saver
from .sorting import (
    attachment_rule,
    clean_component,
    email_rule,
    render,
    render_folder,
    target_path,
    template_vars,
    TYPE_FOLDERS,
    type_folder,
)

log = logging.getLogger(__name__)


@dataclass
class MailStats:
    messages: int = 0
    files_saved: int = 0
    emails_saved: int = 0
    duplicates: int = 0
    skipped: int = 0
    blocked: int = 0       # unsafe attachments that were not written to disk
    quarantined: int = 0   # suspicious attachments held in the quarantine folder
    errors: int = 0
    mb_downloaded: float = 0.0
    ai_calls: int = 0
    new_folders: int = 0
    stopped_early: bool = False
    error: str | None = None

    def line(self, dry_run: bool = False) -> str:
        verb = "would be saved" if dry_run else "saved"
        parts = [f"{self.messages} email(s) checked", f"{self.files_saved} file(s) {verb}"]
        if self.emails_saved:
            parts.append(f"{self.emails_saved} email(s) {verb}")
        if self.duplicates:
            parts.append(f"{self.duplicates} duplicate(s)")
        if self.skipped:
            parts.append(f"{self.skipped} skipped")
        if self.blocked:
            parts.append(f"{self.blocked} unsafe file(s) {'would be ' if dry_run else ''}blocked")
        if self.quarantined:
            parts.append(f"{self.quarantined} suspicious file(s) {'would be ' if dry_run else ''}held in quarantine")
        if self.new_folders:
            parts.append(f"{self.new_folders} new folder(s) {'would be ' if dry_run else ''}created")
        if self.errors:
            parts.append(f"{self.errors} error(s)")
        if self.stopped_early:
            parts.append("download limit reached, continuing next run")
        return ", ".join(parts)


def skip_reason(att: Attachment, cfg: Config) -> str | None:
    m = cfg.mail
    if att.ext in m.ignore_extensions:
        return f"ignored type {att.ext}"
    if att.filename.lower() in m.ignore_filenames:
        return "ignored name"
    if att.is_image and att.size < m.min_image_kb * 1024:
        return "small image (logo/icon)"
    if att.is_image and att.inline and att.size < m.min_inline_image_kb * 1024:
        return "embedded image"
    if m.max_attachment_mb and att.size > m.max_attachment_mb * 1024 * 1024:
        return "larger than max_attachment_mb"
    return None


class MailRun:
    def __init__(self, cfg: Config, state: State, *, dry_run: bool = False, use_ai: bool = True,
                 interactive: bool = False, limit: int | None = None, verbose_plan: bool = False):
        self.cfg = cfg
        self.state = state
        self.dry_run = dry_run
        self.interactive = interactive
        self.limit = limit
        self.verbose_plan = verbose_plan or dry_run
        self.saver = Saver(cfg.mail, state, dry_run=dry_run)
        self.scanner: Scanner | None = Scanner(cfg.safety) if cfg.safety.enabled else None
        self.classifier: Classifier | None = None
        self.mode = cfg.sorting.mode
        self.folders: FolderIndex | None = None
        if self.mode != "classic":
            # category and type names are not organisations, so a sender is never matched to them
            names = set(TYPE_FOLDERS) | {"Other"} | {c.name for c in cfg.ai.categories}
            self.folders = FolderIndex(cfg.mail.root, cfg.safety.quarantine_folder, skip_names=names)
        if cfg.ai.enabled and use_ai:
            key = secrets.anthropic_key()
            if cfg.ai.provider in ("ollama", "codex"):
                self.classifier = make_classifier(cfg.ai, None, self.folders, self.mode)
            elif key:
                self.classifier = make_classifier(cfg.ai, key, self.folders, self.mode)
            else:
                log.warning("AI sorting is on but no Anthropic API key is stored; run `filekeeper setup-ai`")

    # ---- where a file goes

    def _fit(self, folder: str) -> str | None:
        """Spell `folder` like the existing folders do; None when only existing folders are allowed and none fits."""
        if self.folders is None:
            return folder
        resolved, existed = self.folders.resolve(folder)
        if existed or self.mode != "existing_only":
            return resolved
        return self.folders.existing_prefix(folder) or None

    def _fallback(self, att: Attachment) -> str:
        """The built-in folder for a file nothing else claimed (a folder that exists is preferred)."""
        base = type_folder(att)
        if self.folders is None:
            return base
        resolved, existed = self.folders.resolve(base)
        if existed or self.mode != "existing_only":
            return resolved
        return self.folders.resolve("Other")[0]

    def _count_new(self, folder: str, result, stats: "MailStats") -> None:
        if self.folders is not None and result.status in ("saved", "planned") and not self.folders.contains(folder):
            stats.new_folders += 1
            log.info("  new folder: %s", folder)
            self.folders.add(folder)

    # ---- one message

    def _record(self, stats: MailStats, result, label: str) -> None:
        if result.status == "duplicate":
            stats.duplicates += 1
            log.debug("  duplicate of %s", result.path)
            return
        if result.status in ("saved", "planned"):
            if label == "email":
                stats.emails_saved += 1
            else:
                stats.files_saved += 1
        rel = result.path.relative_to(self.cfg.mail.root)
        verb = "would save" if self.dry_run else "saved"
        (log.info if self.verbose_plan else log.debug)("  %s %s", verb, rel)

    def _scan(self, msg: ParsedMessage, attachments: list[Attachment]) -> list[Verdict]:
        if not attachments or self.scanner is None:
            return [Verdict() for _ in attachments]
        common = dict(sender_email=msg.sender_email, sender_name=msg.sender_name, auth_results=msg.auth_results)
        try:
            return self.scanner.scan_many([(a.filename, a.content) for a in attachments], **common)
        except Exception:  # noqa: BLE001 - when the check itself breaks, hold the file rather than trust it
            log.exception("safety check failed; judging files one at a time")
        verdicts = []
        for att in attachments:
            try:
                verdicts.append(self.scanner.scan(att.filename, att.content, **common))
            except Exception:  # noqa: BLE001
                verdicts.append(Verdict([Finding("scan-error", "suspicious", "the safety check could not read this file")]))
        return verdicts

    def _unsafe_action(self, verdict: Verdict) -> str | None:
        """'block', 'quarantine', or None when the file may be saved normally."""
        if verdict.status == SAFE:
            return None
        if verdict.status == DANGEROUS:
            return self.cfg.safety.on_dangerous
        action = self.cfg.safety.on_suspicious
        return None if action == "allow" else action

    def _handle_unsafe(self, account: str, msg: ParsedMessage, att: Attachment, verdict: Verdict, action: str,
                       stats: MailStats) -> None:
        kept_as = None
        counted = True
        if action == "quarantine":
            folder = self.cfg.safety.quarantine_folder
            filename = clean_component(att.filename, fallback="attachment") + ".unsafe"
            target = target_path(self.cfg.mail, template_vars(account, msg, folder, filename))
            result = self.saver.save(att.content, att.sha256, target, msg, account=account, folder=folder,
                                     decided_by="quarantine", quarantine=True)
            kept_as = result.path
            counted = result.status != "duplicate"
        fresh = self.saver.log_unsafe(msg, account=account, filename=att.filename, sha256=att.sha256,
                                      verdict=verdict.status, action=action, reasons=verdict.reasons,
                                      kept_as=kept_as)
        if action == "quarantine":
            stats.quarantined += counted
        else:
            stats.blocked += fresh
        if counted and fresh:
            where = f" (held as {kept_as.relative_to(self.cfg.mail.root).as_posix()})" if kept_as else ""
            verb = "hold" if action == "quarantine" else "block"
            verb = f"would {verb}" if self.dry_run else ("held" if action == "quarantine" else "blocked")
            log.warning("  %s %s from %s: %s%s", verb, att.filename, msg.sender_email or "unknown sender",
                        verdict.reasons, where)

    def process(self, account: MailAccount, msg: ParsedMessage, stats: MailStats) -> None:
        rules = self.cfg.mail.rules
        log.debug("%s: %s — %s", account.name, msg.sender_email, msg.subject)

        erule = email_rule(rules, account.name, msg.sender_email, msg.sender_name, msg.subject)

        # Which files would be kept at all? (Junk and skip rules never reach the safety check.)
        kept: list[tuple[Attachment, object]] = []
        for att in msg.attachments:
            reason = skip_reason(att, self.cfg)
            if reason:
                stats.skipped += 1
                log.debug("  skip %s (%s)", att.filename, reason)
                continue
            rule = attachment_rule(rules, account.name, msg, att)
            if rule and rule.skip:
                stats.skipped += 1
                log.debug("  skip %s (rule)", att.filename)
                continue
            kept.append((att, rule))

        # A saved copy of the whole email must not bring a blocked file back, so when one will be
        # written, every attachment is checked, not only the ones that would be filed.
        to_check = list(msg.attachments) if erule else [a for a, _ in kept]
        verdicts = {id(a): v for a, v in zip(to_check, self._scan(msg, to_check), strict=True)}
        removed = {a.sha256: verdicts[id(a)].reasons for a in to_check if self._unsafe_action(verdicts[id(a)])}

        if erule:
            base = template_vars(account.name, msg, "", "email.eml")
            folder = render_folder(erule.folder, base)
            name_parts = render(self.cfg.mail.email_filename, base)
            filename = clean_component(name_parts[-1] if name_parts else "email.eml")
            if not filename.lower().endswith(".eml"):
                filename += ".eml"
            target = target_path(self.cfg.mail, template_vars(account.name, msg, folder, filename))
            raw = strip_attachments(msg.raw, removed) if removed else msg.raw
            sha = hashlib.sha256(raw).hexdigest()
            self._record(stats, self.saver.save(raw, sha, target, msg, account=account.name,
                                                folder=folder, decided_by="rule"), "email")

        decided: list[tuple[Attachment, str, str]] = []
        for_ai: list[Attachment] = []
        for att, rule in kept:
            verdict = verdicts[id(att)]
            action = self._unsafe_action(verdict)
            if action:
                self._handle_unsafe(account.name, msg, att, verdict, action, stats)
            elif rule:
                folder = render_folder(rule.folder, template_vars(account.name, msg, "", att.filename))
                decided.append((att, folder, "rule"))
            else:
                found = self.folders.match_sender(msg.sender_name, msg.sender_email) if self.folders else None
                if found:
                    decided.append((att, found, "match"))
                else:
                    for_ai.append(att)

        if for_ai:
            choices = [None] * len(for_ai)
            if self.classifier is not None and self.classifier.active:
                choices = self.classifier.classify(msg, for_ai)
            for att, choice in zip(for_ai, choices, strict=True):
                fitted = self._fit(choice.path) if choice is not None else None
                if fitted:
                    decided.append((att, fitted, "ai"))
                else:
                    decided.append((att, self._fallback(att), "type"))

        for att, folder, how in decided:
            filename = clean_component(att.filename, fallback="attachment")
            target = target_path(self.cfg.mail, template_vars(account.name, msg, folder, filename))
            result = self.saver.save(att.content, att.sha256, target, msg, account=account.name,
                                     folder=folder, decided_by=how)
            self._count_new(folder, result, stats)
            self._record(stats, result, "file")

    # ---- one account

    def _source(self, account: MailAccount, state):
        rules = [r for r in self.cfg.mail.rules if not r.accounts or account.name in r.accounts]
        attachments_only = not any(r.save_email for r in rules)

        def want(info: HeaderInfo) -> bool:
            if info.maybe_has_attachments:
                return True
            return email_rule(rules, account.name, info.sender_email, info.sender_name, info.subject) is not None

        common = dict(lookback_days=self.cfg.mail.lookback_days, want=want, attachments_only=attachments_only)
        if account.local:
            from .local import LocalSource

            return LocalSource(account, state, **common)
        if account.provider == "outlook":
            from .graph import OutlookSource

            return OutlookSource(account, state, interactive=self.interactive, **common)
        password = secrets.get(account.secret_key)
        if not password:
            raise AuthError(f"No password stored for {account.name}. Run `filekeeper reconnect {account.name}`.")
        return ImapSource(account, password, state, **common)

    def run_account(self, account: MailAccount) -> MailStats:
        stats = MailStats()
        source_state = ReadOnlyState(self.state) if self.dry_run else self.state
        budget = self.cfg.mail.max_download_mb_per_run * 1024 * 1024
        downloaded = 0
        with self._source(account, source_state) as source:
            for fetched in source.messages():
                downloaded += len(fetched.raw)
                stats.messages += 1
                try:
                    self.process(account, parse_message(fetched.raw), stats)
                except PermissionError:
                    raise
                except Exception:  # noqa: BLE001 - one bad email must not block the rest
                    stats.errors += 1
                    log.exception("%s: could not process message %s", account.name, fetched.key)
                if not self.dry_run:
                    fetched.commit()
                if self.limit and stats.messages >= self.limit:
                    break
                if budget and downloaded >= budget:
                    stats.stopped_early = True
                    break
        stats.mb_downloaded = round(downloaded / 1024 / 1024, 1)
        return stats


def run_mail(cfg: Config, state: State, *, accounts: list[str] | None = None, dry_run: bool = False,
             use_ai: bool = True, interactive: bool = False, limit: int | None = None,
             rescan: bool = False) -> dict[str, MailStats]:
    results: dict[str, MailStats] = {}
    root = cfg.mail.root
    missing = volume_missing(root)
    if missing:
        log.warning("The drive for %s (%s) is not connected; skipping mail this run", root, missing)
        return results
    if not dry_run:
        root.mkdir(parents=True, exist_ok=True)

    selected = [a for a in cfg.mail.accounts if a.enabled and (not accounts or a.name in accounts)]
    if accounts:
        unknown = set(accounts) - {a.name for a in cfg.mail.accounts}
        if unknown:
            raise SystemExit(f"Unknown account(s): {', '.join(sorted(unknown))}")
    if not selected:
        log.info("No mail accounts configured. Add one with `filekeeper add-account`.")
        return results

    run = MailRun(cfg, state, dry_run=dry_run, use_ai=use_ai, interactive=interactive, limit=limit)
    for account in selected:
        if rescan and not dry_run:
            state.reset_account(account.name)
        run_id = None if dry_run else state.start_run("mail", account.name)
        log.info("Checking %s (%s)…", account.name, account.label)
        status, error = "ok", None
        try:
            stats = run.run_account(account)
        except AuthError as exc:
            stats, status, error = MailStats(), "auth_error", str(exc)
        except PermissionError as exc:
            stats, status, error = MailStats(), "error", describe_permission_error(exc.filename or root)
        except SourceError as exc:
            stats, status, error = MailStats(), "error", str(exc)
        except Exception as exc:  # noqa: BLE001
            log.exception("%s failed", account.name)
            stats, status, error = MailStats(), "error", f"{type(exc).__name__}: {exc}"
        if run.classifier is not None:
            stats.ai_calls = run.classifier.calls
            run.classifier.calls = 0

        stats.error = error
        results[account.name] = stats
        if error:
            log.error("%s: %s", account.name, error)
            if cfg.notify_on_error and not interactive:
                notify("FileKeeper: mail problem", f"{account.name}: {error}")
        else:
            log.info("%s: %s", account.name, stats.line(dry_run))
            if cfg.notify_on_error and not interactive and stats.blocked + stats.quarantined:
                notify("FileKeeper blocked unsafe attachments",
                       f"{account.name}: {stats.blocked} blocked, {stats.quarantined} held in {cfg.safety.quarantine_folder}")
            if cfg.notify_on_success and stats.files_saved + stats.emails_saved and not interactive:
                notify("FileKeeper", f"Saved {stats.files_saved + stats.emails_saved} file(s) from {account.name}")
        if run_id is not None:
            state.finish_run(run_id, status, asdict(stats), error)
    return results
