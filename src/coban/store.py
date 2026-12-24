"""SQLite state for tasks, runs, claims, reviews, asks, inbox and events."""

from __future__ import annotations

import json
import sqlite3
import time
from collections.abc import Callable, Generator
from contextlib import contextmanager
from pathlib import Path
from typing import Any, TypeAlias, cast, overload

from coban.core.errors import StateError as StateError

SQLScalar: TypeAlias = str | int | float | bytes | None
SQLRow: TypeAlias = tuple[SQLScalar, ...]

RUN_STATES = ("starting", "working", "idle", "waiting_on_coban", "waiting_review", "exited")
LIVE_RUN_STATES = set(RUN_STATES) - {"exited"}

SCHEMA = [
    # v1
    """
    CREATE TABLE tasks (
        id INTEGER PRIMARY KEY,
        project TEXT NOT NULL,
        title TEXT NOT NULL,
        body TEXT NOT NULL DEFAULT '',
        agent TEXT,
        status TEXT NOT NULL DEFAULT 'todo',
        owns TEXT NOT NULL DEFAULT '[]',
        branch TEXT,
        worktree TEXT,
        base_commit TEXT,
        review_round INTEGER NOT NULL DEFAULT 0,
        summary TEXT,
        workflow TEXT,
        pr_url TEXT,
        md_hash TEXT,
        created_at REAL NOT NULL,
        updated_at REAL NOT NULL
    );
    CREATE TABLE task_deps (
        task_id INTEGER NOT NULL,
        depends_on INTEGER NOT NULL,
        PRIMARY KEY (task_id, depends_on)
    );
    CREATE TABLE runs (
        id INTEGER PRIMARY KEY,
        name TEXT UNIQUE NOT NULL,
        task_id INTEGER NOT NULL,
        agent TEXT NOT NULL,
        role TEXT NOT NULL,
        runtime TEXT NOT NULL,
        state TEXT NOT NULL DEFAULT 'starting',
        target TEXT,
        session_id TEXT,
        started_at REAL NOT NULL,
        last_activity_at REAL NOT NULL,
        ended_at REAL,
        nudges INTEGER NOT NULL DEFAULT 0,
        respawns INTEGER NOT NULL DEFAULT 0,
        interrupted_at REAL,
        barked_prompt TEXT
    );
    CREATE TABLE claims (
        id INTEGER PRIMARY KEY,
        task_id INTEGER NOT NULL,
        project TEXT NOT NULL,
        pattern TEXT NOT NULL,
        created_at REAL NOT NULL,
        released_at REAL
    );
    CREATE TABLE reviews (
        id INTEGER PRIMARY KEY,
        task_id INTEGER NOT NULL,
        round INTEGER NOT NULL,
        run_id INTEGER,
        verdict TEXT NOT NULL,
        notes TEXT NOT NULL DEFAULT '',
        created_at REAL NOT NULL
    );
    CREATE TABLE inbox (
        id INTEGER PRIMARY KEY,
        kind TEXT NOT NULL,
        task_id INTEGER,
        run_id INTEGER,
        body TEXT NOT NULL,
        reply TEXT,
        status TEXT NOT NULL DEFAULT 'open',
        created_at REAL NOT NULL,
        answered_at REAL,
        notified_at REAL,
        delivered_at REAL,
        reminded_at REAL
    );
    CREATE TABLE events (
        id INTEGER PRIMARY KEY,
        ts REAL NOT NULL,
        kind TEXT NOT NULL,
        task_id INTEGER,
        run_id INTEGER,
        data TEXT NOT NULL DEFAULT '{}'
    );
    CREATE TABLE kv (key TEXT PRIMARY KEY, value TEXT);
    """,
    # v2
    "ALTER TABLE runs ADD COLUMN prompted_at REAL",
    # v3
    "ALTER TABLE tasks ADD COLUMN effort TEXT;"
    "ALTER TABLE tasks ADD COLUMN review_effort TEXT;",
    # v4: transcript cursors and token totals survive session/worktree cleanup.
    """
    ALTER TABLE runs ADD COLUMN usage_path TEXT;
    ALTER TABLE runs ADD COLUMN usage_cursor TEXT NOT NULL DEFAULT '{}';
    ALTER TABLE runs ADD COLUMN usage_checked_at REAL;
    CREATE TABLE usage (
        run_key TEXT NOT NULL,
        model TEXT NOT NULL,
        day TEXT NOT NULL,
        runtime TEXT NOT NULL,
        agent TEXT NOT NULL,
        role TEXT NOT NULL,
        task_id INTEGER,
        project TEXT,
        input_tokens INTEGER,
        output_tokens INTEGER,
        cache_read_tokens INTEGER,
        cache_write_tokens INTEGER,
        PRIMARY KEY (run_key, model, day)
    );
    """,
    # v5: discard synthetic messages and legacy unavailable usage totals.
    """
    DELETE FROM usage WHERE model='<synthetic>'
        OR input_tokens IS NULL OR output_tokens IS NULL
        OR cache_read_tokens IS NULL OR cache_write_tokens IS NULL;
    """,
    # v6: host-owned registrations and receipts for worktree outboxes.
    """
    CREATE TABLE outbox_registrations (
        task_id INTEGER PRIMARY KEY REFERENCES tasks(id),
        run_id INTEGER NOT NULL REFERENCES runs(id),
        role TEXT NOT NULL,
        worktree TEXT NOT NULL,
        generation TEXT UNIQUE NOT NULL,
        review_round INTEGER NOT NULL
    );
    CREATE TABLE outbox_receipts (
        run_id INTEGER NOT NULL REFERENCES runs(id),
        request_id TEXT NOT NULL,
        outcome TEXT NOT NULL,
        PRIMARY KEY (run_id, request_id)
    );
    """,
    # v7: post-merge notes and indexed Çoban decision history.
    """
    ALTER TABLE tasks ADD COLUMN then_note TEXT;
    CREATE INDEX events_task_decisions ON events(task_id, id)
        WHERE kind IN ('run.message', 'inbox.reply');
    """,
    # v8
    "ALTER TABLE tasks ADD COLUMN runtime TEXT;",
    # v9: Owner asks and their answers survive workspace sessions.
    """
    CREATE TABLE owner_asks (
        id INTEGER PRIMARY KEY,
        kind TEXT NOT NULL,
        project TEXT,
        headline TEXT NOT NULL,
        text TEXT NOT NULL,
        questions TEXT NOT NULL,
        status TEXT NOT NULL,
        answer TEXT,
        note TEXT,
        created_at REAL NOT NULL,
        updated_at REAL NOT NULL,
        answered_at REAL
    );
    """,
    # v10
    "ALTER TABLE tasks ADD COLUMN review_runtime TEXT;",
    # v11: named runtime profiles on tasks, runs and usage.
    """
    ALTER TABLE tasks ADD COLUMN profile TEXT;
    ALTER TABLE tasks ADD COLUMN review_profile TEXT;
    ALTER TABLE runs ADD COLUMN profile TEXT;
    ALTER TABLE usage ADD COLUMN profile TEXT;
    """,
]


class Rec(dict[str, Any]):
    """A row with attribute access, including decoded JSON and derived fields."""

    def __getattr__(self, name: str) -> Any:
        try:
            return self[name]
        except KeyError:
            raise AttributeError(name) from None


def _record_row(cursor: sqlite3.Cursor, values: SQLRow) -> Rec:
    return Rec(zip([column[0] for column in cursor.description], values, strict=True))


def tid(task_id: int) -> str:
    """Format a numeric task ID for display."""
    return f"T-{task_id}"


def parse_tid(s: str | int) -> int:
    """Accept a numeric task ID or its T-prefixed display form."""
    s = str(s).strip().upper()
    return int(s[2:] if s.startswith("T-") else s)


def parse_qid(s: str | int) -> int:
    """Accept a numeric inbox ID or its Q-prefixed display form."""
    s = str(s).strip().upper()
    return int(s[2:] if s.startswith("Q-") else s)


class Store:
    """Own a SQLite connection and persist workspace state with immediate transactions."""

    def __init__(self, path: Path, on_task_change: Callable[[int], None] | None = None) -> None:
        """Open or migrate the database and install an optional task-change callback."""
        self.on_task_change = on_task_change
        path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(path, timeout=30, isolation_level=None)
        self.db.row_factory = _record_row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA foreign_keys=ON")
        self._migrate()

    def _migrate(self) -> None:
        with self.tx():
            version = self.db.execute("PRAGMA user_version").fetchone()["user_version"]
            for next_version, script in enumerate(SCHEMA[version:], start=version + 1):
                for statement in script.split(";"):
                    if statement.strip():
                        self.db.execute(statement)
                self.db.execute(f"PRAGMA user_version={next_version}")

    @contextmanager
    def tx(self) -> Generator[None]:
        """Start an immediate write transaction, or share the active outer transaction."""
        if self.db.in_transaction:
            yield
            return
        self.db.execute("BEGIN IMMEDIATE")
        try:
            yield
            self.db.execute("COMMIT")
        except BaseException:
            self.db.execute("ROLLBACK")
            raise

    def q(self, sql: str, *args: SQLScalar) -> list[Rec]:
        """Read all matching rows using positional SQL parameters."""
        return cast(list[Rec], self.db.execute(sql, args).fetchall())

    def one(self, sql: str, *args: SQLScalar) -> Rec | None:
        """Read the first matching row, or return None when no row matches."""
        return cast(Rec | None, self.db.execute(sql, args).fetchone())

    def x(self, sql: str, *args: SQLScalar) -> int | None:
        """Execute a statement and return the cursor's last row ID, if available."""
        return self.db.execute(sql, args).lastrowid

    # ------------------------------------------------------------ events

    def event(
        self, kind: str, task_id: int | None = None, run_id: int | None = None, **data: Any,
    ) -> None:
        """Append an event with its JSON payload to durable workspace history."""
        self.x(
            "INSERT INTO events (ts, kind, task_id, run_id, data) VALUES (?,?,?,?,?)",
            time.time(), kind, task_id, run_id, json.dumps(data),
        )

    def events(self, limit: int = 50, task_id: int | None = None) -> list[Rec]:
        """Read recent events, optionally restricted to a task."""
        if task_id:
            return self.q(
                "SELECT * FROM events WHERE task_id=? ORDER BY id DESC LIMIT ?", task_id, limit
            )
        return self.q("SELECT * FROM events ORDER BY id DESC LIMIT ?", limit)
    # ------------------------------------------------------------ kv

    @overload
    def get(self, key: str, default: str) -> str: ...

    @overload
    def get(self, key: str, default: str | None = None) -> str | None: ...

    def get(self, key: str, default: str | None = None) -> str | None:
        """Read a workspace value, using the default only when the key is absent."""
        r = self.one("SELECT value FROM kv WHERE key=?", key)
        return r.value if r else default

    def put(self, key: str, value: str) -> None:
        """Insert or replace a workspace value."""
        self.x("INSERT INTO kv VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
               key, value)
