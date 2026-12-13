"""Writing files into the attachment folders."""

from __future__ import annotations

import csv
import hashlib
import logging
import os
import plistlib
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path

from ..config import MailSettings
from ..state import State
from .message import ParsedMessage

log = logging.getLogger(__name__)

INDEX_NAME = "FileKeeper index.csv"
INDEX_FIELDS = ["saved_at", "email_date", "account", "from", "subject", "file", "folder", "sorted_by"]
SAFETY_LOG_NAME = "FileKeeper safety log.csv"
SAFETY_LOG_FIELDS = ["logged_at", "email_date", "account", "from", "subject", "file", "verdict", "action",
                     "reasons", "kept_as"]


@dataclass
class SaveResult:
    status: str  # "saved", "duplicate", "planned"
    path: Path


def _file_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for block in iter(lambda: fh.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def _numbered(path: Path, n: int) -> Path:
    return path.with_name(f"{path.stem} ({n}){path.suffix}")


def _tag_where_from(path: Path, values: list[str]) -> None:
    """macOS: fill Finder's "Where from" so Spotlight can find files by sender/subject."""
    if sys.platform != "darwin":
        return
    data = plistlib.dumps([v for v in values if v], fmt=plistlib.FMT_BINARY).hex()
    try:
        subprocess.run(
            ["/usr/bin/xattr", "-wx", "com.apple.metadata:kMDItemWhereFroms", data, str(path)],
            capture_output=True, timeout=10, check=False,
        )
    except (OSError, subprocess.SubprocessError):
        pass


class Saver:
    def __init__(self, settings: MailSettings, state: State, dry_run: bool = False):
        self.settings = settings
        self.state = state
        self.dry_run = dry_run
        self._planned: set[Path] = set()
        self._planned_hashes: dict[str, Path] = {}

    def save(self, content: bytes, sha256: str, target: Path, msg: ParsedMessage, *, account: str,
             folder: str, decided_by: str, quarantine: bool = False) -> SaveResult:
        """Write one file. Quarantined files stay out of the duplicate table and the main index, so approving
        one later (a trusted sender, an `allow` entry) saves it normally instead of calling it a duplicate."""
        if self.settings.dedupe and not quarantine:
            known = self.state.file_by_hash(sha256)
            if known and Path(known).exists():
                return SaveResult("duplicate", Path(known))
            if sha256 in self._planned_hashes:
                return SaveResult("duplicate", self._planned_hashes[sha256])

        path = self._free_path(target, sha256, len(content), track=not quarantine)
        if isinstance(path, SaveResult):
            return path
        if self.dry_run:
            self._planned.add(path)
            self._planned_hashes[sha256] = path
            return SaveResult("planned", path)

        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix=".filekeeper-", dir=path.parent)
        try:
            with os.fdopen(fd, "wb") as fh:
                fh.write(content)
            os.replace(tmp, path)
        except BaseException:
            Path(tmp).unlink(missing_ok=True)
            raise
        when = msg.date.timestamp()
        os.utime(path, (when, when))
        _tag_where_from(path, [f"{msg.sender_name} <{msg.sender_email}>".strip(), msg.subject])
        if quarantine:
            os.chmod(path, 0o600)  # no execute bit, readable only by you; recorded by log_unsafe, not as "saved"
            return SaveResult("saved", path)
        self.state.record_file(sha256, path, len(content))
        self.state.record_saved(
            account=account, message_id=msg.message_id, sender=msg.sender_email, subject=msg.subject,
            msg_date=msg.date.isoformat(), filename=path.name, sha256=sha256, path=str(path),
            category=folder, decided_by=decided_by,
        )
        if self.settings.write_index and not quarantine:
            self._index(path, msg, account, folder, decided_by)
        return SaveResult("saved", path)

    def log_unsafe(self, msg: ParsedMessage, *, account: str, filename: str, sha256: str, verdict: str,
                   action: str, reasons: str, kept_as: Path | None) -> bool:
        """Record a blocked or held file (state + CSV). False when this message already reported it."""
        if self.dry_run:
            return True
        fresh = self.state.record_unsafe(
            account=account, message_id=msg.message_id, sender=msg.sender_email, subject=msg.subject,
            filename=filename, sha256=sha256, verdict=verdict, action=action, reasons=reasons,
            path=str(kept_as) if kept_as else None,
        )
        if fresh and self.settings.write_index:
            log_path = self.settings.root / SAFETY_LOG_NAME
            new = not log_path.exists()
            try:
                self.settings.root.mkdir(parents=True, exist_ok=True)
                with open(log_path, "a", newline="", encoding="utf-8") as fh:
                    writer = csv.writer(fh)
                    if new:
                        writer.writerow(SAFETY_LOG_FIELDS)
                    writer.writerow([
                        time.strftime("%Y-%m-%d %H:%M"), msg.date.astimezone().strftime("%Y-%m-%d %H:%M"), account,
                        f"{msg.sender_name} <{msg.sender_email}>".strip(), msg.subject, filename, verdict, action,
                        reasons, kept_as.relative_to(self.settings.root).as_posix() if kept_as else "",
                    ])
            except OSError as exc:
                log.warning("Could not update %s: %s", log_path, exc)
        return fresh

    def _free_path(self, target: Path, sha256: str, size: int, track: bool = True) -> Path | SaveResult:
        candidate, n = target, 1
        while True:
            if candidate in self._planned:
                pass
            elif not candidate.exists():
                return candidate
            elif candidate.stat().st_size == size and _file_sha256(candidate) == sha256:
                if track and not self.dry_run:
                    self.state.record_file(sha256, candidate, size)
                return SaveResult("duplicate", candidate)
            n += 1
            candidate = _numbered(target, n)

    def _index(self, path: Path, msg: ParsedMessage, account: str, folder: str, decided_by: str) -> None:
        index = self.settings.root / INDEX_NAME
        new = not index.exists()
        try:
            with open(index, "a", newline="", encoding="utf-8") as fh:
                writer = csv.writer(fh)
                if new:
                    writer.writerow(INDEX_FIELDS)
                writer.writerow([
                    time.strftime("%Y-%m-%d %H:%M"),
                    msg.date.astimezone().strftime("%Y-%m-%d %H:%M"),
                    account,
                    f"{msg.sender_name} <{msg.sender_email}>".strip(),
                    msg.subject,
                    path.relative_to(self.settings.root).as_posix(),
                    folder,
                    decided_by,
                ])
        except OSError as exc:
            log.warning("Could not update %s: %s", index, exc)
