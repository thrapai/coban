"""Persist active outbox registrations and durable request receipts."""

from pathlib import Path

from pydantic import TypeAdapter

from coban.core.outbox.models import OutboxRegistration
from coban.store import Rec, Store

_ACTIVE_REGISTRATIONS = """
    SELECT outbox.* FROM outbox_registrations AS outbox
    JOIN tasks ON tasks.id = outbox.task_id AND tasks.worktree = outbox.worktree
    JOIN runs ON runs.id = outbox.run_id AND runs.task_id = outbox.task_id AND runs.role = outbox.role
    WHERE runs.state != 'exited' AND (outbox.role != 'reviewer' OR tasks.review_round = outbox.review_round)
"""
_REGISTRATION_SCHEMA = TypeAdapter(OutboxRegistration)


def _registration(row: Rec) -> OutboxRegistration:
    return OutboxRegistration(row.task_id, row.run_id, row.role, Path(row.worktree), row.generation, row.review_round)


def registrations(store: Store) -> list[OutboxRegistration]:
    """List the current registrations of live runs."""
    return [_registration(row) for row in store.q(_ACTIVE_REGISTRATIONS + "ORDER BY outbox.task_id")]


def registration(store: Store, task_id: int) -> OutboxRegistration | None:
    """Read the current registration for one task, if still valid."""
    row = store.one(_ACTIVE_REGISTRATIONS + "AND outbox.task_id = ?", task_id)
    return _registration(row) if row is not None else None


def registered(store: Store, task_id: int | None = None) -> list[OutboxRegistration]:
    """Recover the last trusted directory even just after a run exits or its round changes."""
    if task_id is not None:
        rows = store.q("SELECT * FROM outbox_registrations WHERE task_id=?", task_id)
    else:
        rows = store.q("SELECT * FROM outbox_registrations ORDER BY task_id")
    return [_registration(row) for row in rows]


def completions(store: Store, task_id: int | None = None) -> list[Rec]:
    """Read committed requests with unfinished host effects or result publication."""
    return _journal(store, "completion", task_id)


def superseded(store: Store, task_id: int | None = None) -> list[tuple[str, OutboxRegistration]]:
    """Keep retired generations available for one final rejection pass."""
    return [
        (row.key, _REGISTRATION_SCHEMA.validate_json(row.value))
        for row in _journal(store, "superseded", task_id)
    ]


def _journal(store: Store, kind: str, task_id: int | None) -> list[Rec]:
    prefix = f"outbox.{kind}." if task_id is None else f"outbox.{kind}.{task_id}."
    return store.q("SELECT key, value FROM kv WHERE key >= ? AND key < ?", prefix, prefix[:-1] + "/")


def finish_journal_entry(store: Store, key: str) -> None:
    """Discard retry state after an entry has been processed."""
    store.x("DELETE FROM kv WHERE key=?", key)


def register(store: Store, registration: OutboxRegistration, worktree: str) -> None:
    """Replace the previous registration for this task with a fresh generation."""
    for previous in registered(store, registration.task_id):
        key = f"outbox.superseded.{previous.task_id}.{previous.generation}"
        store.put(key, _REGISTRATION_SCHEMA.dump_json(previous).decode())
    store.x(
        "INSERT INTO outbox_registrations (task_id, run_id, role, worktree, generation, review_round) "
        "VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT(task_id) DO UPDATE SET "
        "run_id=excluded.run_id, role=excluded.role, worktree=excluded.worktree, "
        "generation=excluded.generation, review_round=excluded.review_round",
        registration.task_id, registration.run_id, registration.role, worktree, registration.generation,
        registration.review_round,
    )


def receipt(store: Store, run_id: int, request_id: str) -> str | None:
    """Read the first recorded outcome of a request from a given run."""
    row = store.one("SELECT outcome FROM outbox_receipts WHERE run_id = ? AND request_id = ?", run_id, request_id)
    return row.outcome if row is not None else None


def record_receipt(store: Store, run_id: int, request_id: str, outcome: str) -> None:
    """Save the outcome while preserving the original receipt on retry."""
    store.x(
        "INSERT INTO outbox_receipts (run_id, request_id, outcome) VALUES (?, ?, ?) "
        "ON CONFLICT(run_id, request_id) DO NOTHING",
        run_id, request_id, outcome,
    )
