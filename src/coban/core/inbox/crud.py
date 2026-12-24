"""Persist inbox items and delivery state without changing workspace storage."""

import time
from typing import cast

from coban.core.errors import StateError
from coban.store import Rec, SQLScalar, Store

_UNREACHABLE_AFTER = 120


def add_inbox(
    store: Store,
    kind: str,
    body: str,
    task_id: int | None = None,
    run_id: int | None = None,
) -> Rec:
    """Create an inbox item, optionally associated with a task and run."""
    item_id = cast(
        int,
        store.x(
            "INSERT INTO inbox (kind, task_id, run_id, body, created_at) VALUES (?,?,?,?,?)",
            kind,
            task_id,
            run_id,
            body,
            time.time(),
        ),
    )
    return cast(Rec, store.one("SELECT * FROM inbox WHERE id=?", item_id))


def inbox_item(store: Store, item_id: int) -> Rec:
    """Read an inbox item, rejecting IDs absent from the workspace."""
    r = store.one("SELECT * FROM inbox WHERE id=?", item_id)
    if not r:
        raise StateError(f"no inbox item Q-{item_id}")
    return r


def open_approval(store: Store, run_id: int) -> Rec | None:
    """Find the permission request awaiting an answer for this run."""
    return store.one("SELECT * FROM inbox WHERE run_id=? AND kind='approval' AND status='open'", run_id)


def expire_approval(store: Store, item_id: int, reason: str) -> None:
    """Retire an unanswered approval without overwriting a concurrent decision."""
    store.x("UPDATE inbox SET status='expired', reply=? WHERE id=? AND status='open'", reason, item_id)


def expire_exited_approvals(store: Store, reason: str) -> None:
    """Retire requests whose runs have already exited."""
    store.x(
        "UPDATE inbox SET status='expired', reply=? WHERE kind='approval' AND status='open'"
        " AND run_id IN (SELECT id FROM runs WHERE state='exited')", reason,
    )


def inbox(store: Store, status: str | None = "open", kind: str | None = None) -> list[Rec]:
    """Read inbox items in ID order, optionally filtered by status and kind."""
    sql = "SELECT * FROM inbox WHERE 1=1"
    args: list[SQLScalar] = []
    if status:
        sql += " AND status=?"
        args.append(status)
    if kind:
        sql += " AND kind=?"
        args.append(kind)
    return store.q(sql + " ORDER BY id", *args)


def update_inbox(store: Store, item_id: int, **fields: SQLScalar) -> None:
    """Update the supplied inbox fields."""
    cols = ", ".join(f"{k}=?" for k in fields)
    # Internal column names; values use placeholders.
    store.x(f"UPDATE inbox SET {cols} WHERE id=?", *fields.values(), item_id)  # nosec B608


def pending(store: Store) -> list[Rec]:
    """Read open items that have not been delivered to Çoban."""
    return store.q("SELECT * FROM inbox WHERE notified_at IS NULL AND status='open' ORDER BY id")


def has_pending(store: Store) -> bool:
    """Check whether any open item still needs delivery to Çoban."""
    return store.one("SELECT 1 FROM inbox WHERE notified_at IS NULL AND status='open'") is not None


def overdue(store: Store) -> Rec | None:
    """Find an inbox item that has been waiting at least two minutes for delivery."""
    return store.one(
        "SELECT * FROM inbox WHERE status='open' AND notified_at IS NULL"
        " AND MAX(created_at, COALESCE(reminded_at, created_at)) <= ? ORDER BY id LIMIT 1",
        time.time() - _UNREACHABLE_AFTER,
    )


def questions_for_run(store: Store, run_id: int) -> list[Rec]:
    """Read all questions associated with a sheep run."""
    return store.q("SELECT * FROM inbox WHERE run_id=? AND kind='ask'", run_id)


def questions_for_agent(store: Store, agent: str, limit: int) -> list[Rec]:
    """Read an agent's most recent questions and answers."""
    return store.q(
        "SELECT i.body, i.reply FROM inbox i JOIN runs r ON r.id=i.run_id"
        " WHERE r.agent=? AND i.kind='ask' ORDER BY i.id DESC LIMIT ?",
        agent,
        limit,
    )


def resolve_barks(store: Store, task_id: int) -> None:
    """Mark a merged task's bark history as done."""
    store.x("UPDATE inbox SET status='done' WHERE task_id=? AND kind='bark'", task_id)


def coban_state(store: Store) -> str | None:
    """Read Çoban's delivery state, defaulting to idle for a new workspace."""
    return store.get("coban.state", "idle")


def set_coban_state(store: Store, state: str) -> None:
    """Persist whether Çoban is busy or idle."""
    store.put("coban.state", state)


def coban_unreachable(store: Store) -> bool:
    """Read whether the current delivery stall has been recorded."""
    return store.get("coban.unreachable") == "1"


def set_coban_unreachable(store: Store, unreachable: bool) -> None:
    """Persist or clear the marker used to deduplicate delivery stall events."""
    if unreachable != coban_unreachable(store):
        store.put("coban.unreachable", "1" if unreachable else "")


def last_bark_at(store: Store) -> str | None:
    """Read the timestamp of the last pasted inbox batch."""
    return store.get("coban.last_bark_at")


def set_last_bark_at(store: Store, timestamp: str) -> None:
    """Persist the timestamp of a pasted inbox batch."""
    store.put("coban.last_bark_at", timestamp)


def delivery_failed(store: Store, item_id: int) -> str | None:
    """Read whether an item's delivery needs Çoban's attention."""
    return store.get(f"inbox.delivery_failed.{item_id}")


def set_delivery_failed(store: Store, item_id: int, value: str) -> None:
    """Persist or clear an item's failed-delivery marker."""
    store.put(f"inbox.delivery_failed.{item_id}", value)
