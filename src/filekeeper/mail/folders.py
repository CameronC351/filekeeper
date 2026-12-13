"""Knowing which folders already exist, so files can go into them (and new ones only when needed).

FileKeeper looks two levels down inside the attachment folder. It then:
  * reuses a folder that exists under a slightly different spelling ("receipts" for "Receipts", "Bank of America"
    for "Bank-of-America") instead of creating a near-duplicate,
  * files a message into the existing folder named after its sender ("Chase" for mail from chase.com),
  * tells the AI sorter which folders exist so it picks one of them when it fits.
Year folders (2024) are the level underneath and are never treated as categories.
"""

from __future__ import annotations

import os
import re
import unicodedata
from pathlib import Path

MAX_FOLDERS = 600
MAX_DEPTH = 2
_YEARISH = re.compile(r"^(?:19|20)\d\d(?:[-_ ]\d\d)?$|^\d\d$")
_SYSTEM = {"system volume information", "lost+found", "node_modules", "desktop.ini", "thumbs.db"}
# Words that say nothing about who a sender is
_GENERIC = {"com", "net", "org", "edu", "gov", "co", "uk", "io", "www", "mail", "email", "emails", "noreply", "reply",
            "donotreply", "do", "not", "no", "info", "support", "billing", "service", "services", "notifications",
            "notification", "team", "inc", "llc", "ltd", "the", "help", "order", "orders", "account", "accounts",
            "alerts", "alert", "news", "newsletter", "online", "group", "corp", "company", "customer", "care"}


def _singular(word: str) -> str:
    if len(word) <= 3:
        return word
    if word.endswith("ies"):
        return word[:-3] + "y"
    if word.endswith(("sses", "xes", "zes", "ches", "shes")):
        return word[:-2]
    if word.endswith("s") and not word.endswith(("ss", "us", "is")):
        return word[:-1]
    return word


def norm(name: str) -> str:
    """'Receipts & Invoices' and 'receipts-and-invoice' compare equal."""
    text = unicodedata.normalize("NFKC", name).casefold().replace("&", " and ")
    return _singular(re.sub(r"[^\w]+", "", text, flags=re.UNICODE).replace("_", ""))


def _words(text: str) -> list[str]:
    out = []
    for w in re.findall(r"[^\W_]+", unicodedata.normalize("NFKC", text).casefold()):
        w = _singular(w)
        if w not in _GENERIC:
            out.append(w)
    return out


class FolderIndex:
    def __init__(self, root: Path, quarantine: str = "_Quarantine", skip_names: set[str] | None = None):
        self.root = Path(root)
        self.quarantine = quarantine.casefold()
        self.skip_norms = {norm(n) for n in (skip_names or ())}     # type/category names: not organisations
        self._kids: dict[str, dict[str, str]] = {}                  # parent path → {normalised name: real name}
        self.truncated = False
        self.scan()

    # ---- reading the disk

    def _ok(self, name: str) -> bool:
        low = name.casefold()
        return not (name.startswith((".", "$")) or low == self.quarantine or low in _SYSTEM or _YEARISH.match(name))

    def scan(self) -> None:
        self._kids, self.truncated, count = {}, False, 0
        stack = [("", self.root, 1)]
        while stack:
            rel, folder, depth = stack.pop()
            try:
                entries = sorted(os.scandir(folder), key=lambda e: e.name.casefold())
            except OSError:
                continue
            for entry in entries:
                try:
                    if not entry.is_dir(follow_symlinks=False) or not self._ok(entry.name):
                        continue
                except OSError:
                    continue
                if count >= MAX_FOLDERS:
                    self.truncated = True
                    return
                count += 1
                self._kids.setdefault(rel, {}).setdefault(norm(entry.name), entry.name)
                if depth < MAX_DEPTH:
                    stack.append((f"{rel}/{entry.name}".lstrip("/"), Path(entry.path), depth + 1))

    # ---- what exists

    @property
    def paths(self) -> list[str]:
        out: list[str] = []

        def walk(parent: str) -> None:
            for real in sorted(self._kids.get(parent, {}).values(), key=str.casefold):
                path = f"{parent}/{real}".lstrip("/")
                out.append(path)
                walk(path)

        walk("")
        return out

    def top_level(self) -> list[str]:
        return sorted(self._kids.get("", {}).values(), key=str.casefold)

    def subfolders(self, top: str) -> list[str]:
        return sorted(self._kids.get(top, {}).values(), key=str.casefold)

    def resolve(self, path: str) -> tuple[str, bool]:
        """The path spelled the way existing folders spell it, and whether all of it already exists."""
        out, parent, exists = [], "", True
        for part in [p for p in path.split("/") if p]:
            real = self._kids.get(parent, {}).get(norm(part)) if exists else None
            if real is None:
                exists = False
            out.append(real or part)
            parent = "/".join(out)
        return "/".join(out), exists

    def contains(self, path: str) -> bool:
        return self.resolve(path)[1]

    def existing_prefix(self, path: str) -> str:
        """The deepest part of `path` that already exists ('' when even the first folder is new)."""
        out, parent = [], ""
        for part in [p for p in path.split("/") if p]:
            real = self._kids.get(parent, {}).get(norm(part))
            if real is None:
                break
            out.append(real)
            parent = "/".join(out)
        return "/".join(out)

    def add(self, path: str) -> None:
        """Remember a folder this run just made, so later files reuse its exact spelling."""
        parent = ""
        for part in [p for p in path.split("/") if p]:
            self._kids.setdefault(parent, {}).setdefault(norm(part), part)
            real = self._kids[parent][norm(part)]
            parent = f"{parent}/{real}".lstrip("/")

    # ---- folders named after the sender

    def match_sender(self, sender_name: str, sender_email: str) -> str | None:
        """An existing folder named for the sender's organisation, or None (also None when it's ambiguous)."""
        domain = sender_email.rpartition("@")[2].casefold()
        labels = [lab for lab in re.split(r"[.\-]", domain) if lab]
        sender_words = set(_words(sender_name)) | {w for lab in labels for w in _words(lab)}
        sender_norms = {norm(sender_name)} | {norm(lab) for lab in labels} | {norm("".join(_words(sender_name)))}
        sender_norms.discard("")
        best: list[tuple[int, str]] = []
        for path in self.paths:
            leaf = path.rpartition("/")[2]
            n = norm(leaf)
            words = _words(leaf)
            if len(n) < 3 or n in self.skip_norms or not words:
                continue
            if n in sender_norms or norm("".join(words)) in sender_norms or set(words) <= sender_words:
                best.append((len(n), path))
        if not best:
            return None
        top = max(length for length, _ in best)
        winners = sorted({p for length, p in best if length == top})
        if len(winners) > 1:                       # same name in several places: the shallowest one, if it's unique
            shallow = min(p.count("/") for p in winners)
            winners = [p for p in winners if p.count("/") == shallow]
        return winners[0] if len(winners) == 1 else None
