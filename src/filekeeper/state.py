"""SQLite state: what has been scanned, saved and backed up."""

from __future__ import annotations

import json
import sqlite3
import time
from dataclasses import dataclass
from pathlib import Path

from . import paths

SCHEMA = """
CREATE TABLE IF NOT EXISTS mail_folders (
    account TEXT NOT NULL,
    folder TEXT NOT NULL,
    uidvalidity INTEGER,
    last_uid INTEGER NOT NULL DEFAULT 0,
    updated_at REAL,
    PRIMARY KEY (account, folder)
);
CREATE TABLE IF NOT EXISTS cursors (
    name TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS seen_messages (
    account TEXT NOT NULL,
    key TEXT NOT NULL,
    PRIMARY KEY (account, key)
);
CREATE TABLE IF NOT EXISTS files (
    sha256 TEXT PRIMARY KEY,
    path TEXT NOT NULL,
    size INTEGER NOT NULL,
    created_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS saved (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    account TEXT NOT NULL,
    message_id TEXT,
    sender TEXT,
    subject TEXT,
    msg_date TEXT,
    filename TEXT,
    sha256 TEXT,
    path TEXT,
    category TEXT,
    decided_by TEXT,
    created_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS unsafe (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    account TEXT NOT NULL,
    message_id TEXT NOT NULL,
    sender TEXT,
    subject TEXT,
    filename TEXT,
    sha256 TEXT NOT NULL,
    verdict TEXT NOT NULL,
    action TEXT NOT NULL,
    reasons TEXT,
    path TEXT,
    created_at REAL NOT NULL,
    UNIQUE (account, message_id, sha256, filename)
);
CREATE TABLE IF NOT EXISTS runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    task TEXT NOT NULL,
    target TEXT NOT NULL,
    started_at REAL NOT NULL,
    finished_at REAL,
    status TEXT,
    summary TEXT,
    error TEXT
);
CREATE TABLE IF NOT EXISTS uploaded (
    target TEXT NOT NULL,
    relpath TEXT NOT NULL,
    size INTEGER NOT NULL,
    mtime_ns INTEGER NOT NULL,
    uploaded_at REAL NOT NULL,
    PRIMARY KEY (target, relpath)
);
CREATE INDEX IF NOT EXISTS runs_by_target ON runs (task, target, started_at);
"""


@dataclass
class RunRecord:
    task: str
    target: str
    started_at: float
    finished_at: float | None
    status: str | None
    summary: dict
    error: str | None


class State:
    def __init__(self, path: Path | None = None):
        path = path or paths.state_db()
        paths.ensure_private_dir(path.parent)
        self.db = sqlite3.connect(path, timeout=30)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.executescript(SCHEMA)

    def close(self) -> None:
        self.db.close()

    # ---- IMAP folders

    def folder_state(self, account: str, folder: str) -> tuple[int | None, int]:
        row = self.db.execute(
            "SELECT uidvalidity, last_uid FROM mail_folders WHERE account=? AND folder=?", (account, folder)
        ).fetchone()
        return (row["uidvalidity"], row["last_uid"]) if row else (None, 0)

    def set_folder_state(self, account: str, folder: str, uidvalidity: int, last_uid: int) -> None:
        with self.db:
            self.db.execute(
                "INSERT INTO mail_folders (account, folder, uidvalidity, last_uid, updated_at) VALUES (?,?,?,?,?) "
                "ON CONFLICT(account, folder) DO UPDATE SET uidvalidity=excluded.uidvalidity, "
                "last_uid=excluded.last_uid, updated_at=excluded.updated_at",
                (account, folder, uidvalidity, last_uid, time.time()),
            )

    def reset_account(self, account: str) -> None:
        with self.db:
            self.db.execute("DELETE FROM mail_folders WHERE account=?", (account,))
            self.db.execute("DELETE FROM cursors WHERE name LIKE ?", (f"mail:{account}:%",))
            self.db.execute("DELETE FROM seen_messages WHERE account=?", (account,))

    # ---- generic cursors (Graph uses a timestamp)

    def cursor(self, name: str) -> str | None:
        row = self.db.execute("SELECT value FROM cursors WHERE name=?", (name,)).fetchone()
        return row["value"] if row else None

    def set_cursor(self, name: str, value: str) -> None:
        with self.db:
            self.db.execute(
                "INSERT INTO cursors (name, value) VALUES (?,?) ON CONFLICT(name) DO UPDATE SET value=excluded.value",
                (name, value),
            )

    def seen(self, account: str, key: str) -> bool:
        return self.db.execute(
            "SELECT 1 FROM seen_messages WHERE account=? AND key=?", (account, key)
        ).fetchone() is not None

    def mark_seen(self, account: str, key: str) -> None:
        with self.db:
            self.db.execute("INSERT OR IGNORE INTO seen_messages (account, key) VALUES (?,?)", (account, key))

    # ---- saved files

    def file_by_hash(self, sha256: str) -> str | None:
        row = self.db.execute("SELECT path FROM files WHERE sha256=?", (sha256,)).fetchone()
        return row["path"] if row else None

    def record_file(self, sha256: str, path: Path, size: int) -> None:
        with self.db:
            self.db.execute(
                "INSERT INTO files (sha256, path, size, created_at) VALUES (?,?,?,?) "
                "ON CONFLICT(sha256) DO UPDATE SET path=excluded.path",
                (sha256, str(path), size, time.time()),
            )

    def forget_file(self, sha256: str) -> None:
        with self.db:
            self.db.execute("DELETE FROM files WHERE sha256=?", (sha256,))

    def record_saved(self, **row) -> None:
        row.setdefault("created_at", time.time())
        cols = ",".join(row)
        with self.db:
            self.db.execute(f"INSERT INTO saved ({cols}) VALUES ({','.join('?' * len(row))})", tuple(row.values()))

    def record_unsafe(self, **row) -> bool:
        """Remember a blocked/held file. False if this message already reported it (e.g. after --rescan)."""
        row.setdefault("created_at", time.time())
        cols = ",".join(row)
        with self.db:
            cur = self.db.execute(
                f"INSERT OR IGNORE INTO unsafe ({cols}) VALUES ({','.join('?' * len(row))})", tuple(row.values())
            )
        return cur.rowcount > 0

    def unsafe_items(self, limit: int = 300) -> list[dict]:
        rows = self.db.execute("SELECT * FROM unsafe ORDER BY created_at DESC, id DESC LIMIT ?", (limit,))
        return [dict(r) for r in rows]

    def unsafe_item(self, item_id: int) -> dict | None:
        row = self.db.execute("SELECT * FROM unsafe WHERE id=?", (item_id,)).fetchone()
        return dict(row) if row else None

    def mark_released(self, item_id: int, new_path: str) -> None:
        with self.db:
            self.db.execute("UPDATE unsafe SET action='released', path=? WHERE id=?", (new_path, item_id))

    def unsafe_count(self, account: str | None = None, since: float = 0.0) -> dict[str, int]:
        sql, args = "SELECT action, COUNT(*) AS n FROM unsafe WHERE created_at>=?", [since]
        if account:
            sql += " AND account=?"
            args.append(account)
        return {r["action"]: r["n"] for r in self.db.execute(sql + " GROUP BY action", args)}

    def saved_count(self, account: str | None = None) -> int:
        if account:
            return self.db.execute("SELECT COUNT(*) FROM saved WHERE account=?", (account,)).fetchone()[0]
        return self.db.execute("SELECT COUNT(*) FROM saved").fetchone()[0]

    # ---- uploads (what has already been copied to each destination)

    def uploaded_map(self, target: str) -> dict[str, tuple[int, int]]:
        rows = self.db.execute("SELECT relpath, size, mtime_ns FROM uploaded WHERE target=?", (target,)).fetchall()
        return {r["relpath"]: (r["size"], r["mtime_ns"]) for r in rows}

    def record_uploaded(self, target: str, items: list[tuple[str, int, int]]) -> None:
        now = time.time()
        with self.db:
            self.db.executemany(
                "INSERT OR REPLACE INTO uploaded (target, relpath, size, mtime_ns, uploaded_at) VALUES (?,?,?,?,?)",
                [(target, rel, size, mtime, now) for rel, size, mtime in items],
            )

    def uploaded_count(self, target: str) -> int:
        return self.db.execute("SELECT COUNT(*) FROM uploaded WHERE target=?", (target,)).fetchone()[0]

    def forget_uploads(self, target: str) -> None:
        with self.db:
            self.db.execute("DELETE FROM uploaded WHERE target=?", (target,))

    # ---- runs

    def start_run(self, task: str, target: str) -> int:
        with self.db:
            cur = self.db.execute(
                "INSERT INTO runs (task, target, started_at) VALUES (?,?,?)", (task, target, time.time())
            )
        return cur.lastrowid

    def finish_run(self, run_id: int, status: str, summary: dict | None = None, error: str | None = None) -> None:
        with self.db:
            self.db.execute(
                "UPDATE runs SET finished_at=?, status=?, summary=?, error=? WHERE id=?",
                (time.time(), status, json.dumps(summary or {}), error, run_id),
            )

    def last_run(self, task: str, target: str, status: str | None = None) -> RunRecord | None:
        sql = "SELECT * FROM runs WHERE task=? AND target=? AND finished_at IS NOT NULL"
        args: list = [task, target]
        if status:
            sql += " AND status=?"
            args.append(status)
        row = self.db.execute(sql + " ORDER BY started_at DESC LIMIT 1", args).fetchone()
        if not row:
            return None
        return RunRecord(
            task=row["task"],
            target=row["target"],
            started_at=row["started_at"],
            finished_at=row["finished_at"],
            status=row["status"],
            summary=json.loads(row["summary"] or "{}"),
            error=row["error"],
        )


class ReadOnlyState:
    """Reads progress from the real state but never moves it (for --dry-run)."""

    def __init__(self, inner: State):
        self._inner = inner

    def folder_state(self, account: str, folder: str):
        return self._inner.folder_state(account, folder)

    def cursor(self, name: str):
        return self._inner.cursor(name)

    def seen(self, account: str, key: str) -> bool:
        return self._inner.seen(account, key)

    def set_folder_state(self, *args) -> None:
        pass

    def set_cursor(self, *args) -> None:
        pass

    def mark_seen(self, *args) -> None:
        pass
