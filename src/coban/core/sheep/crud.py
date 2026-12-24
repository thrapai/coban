"""Read and persist sheep runs."""

import time
from typing import cast

from coban.core.errors import StateError
from coban.store import Rec, SQLScalar, Store


def add_run(
    store: Store,
    task_id: int,
    agent: str,
    role: str,
    runtime: str,
    session_id: str,
    profile: str | None = None,
) -> Rec:
    """Start a run with a unique agent-based name and record its creation."""
    now = time.time()
    with store.tx():
        number = (
            cast(Rec, store.one("SELECT COUNT(*) AS n FROM runs WHERE agent=?", agent))["n"] + 1
        )
        name = f"{agent}-{number}"
        while store.one("SELECT 1 FROM runs WHERE name=?", name):
            number += 1
            name = f"{agent}-{number}"
        run_id = cast(
            int,
            store.x(
                "INSERT INTO runs (name, task_id, agent, role, runtime, profile, session_id,"
                " started_at, last_activity_at) VALUES (?,?,?,?,?,?,?,?,?)",
                name,
                task_id,
                agent,
                role,
                runtime,
                profile,
                session_id,
                now,
                now,
            ),
        )
        store.event("run.started", task_id, run_id, name=name, role=role)
    return run(store, run_id)


def run(store: Store, run_id: int) -> Rec:
    """Read a run by ID, rejecting IDs absent from the workspace."""
    record = store.one("SELECT * FROM runs WHERE id=?", run_id)
    if not record:
        raise StateError(f"no run {run_id}")
    return record


def run_by_name(store: Store, name: str) -> Rec:
    """Read a sheep run by its unique name."""
    record = store.one("SELECT * FROM runs WHERE name=?", name)
    if not record:
        raise StateError(f"no sheep named {name!r}")
    return record


def live_runs(store: Store, task_id: int | None = None, role: str | None = None) -> list[Rec]:
    """Read runs that have not exited, optionally filtered by task and role."""
    sql = "SELECT * FROM runs WHERE state!='exited'"
    args: list[SQLScalar] = []
    if task_id is not None:
        sql += " AND task_id=?"
        args.append(task_id)
    if role:
        sql += " AND role=?"
        args.append(role)
    return store.q(sql + " ORDER BY id", *args)


def runs(store: Store, limit: int = 50) -> list[Rec]:
    """Read the most recently created runs first."""
    return store.q("SELECT * FROM runs ORDER BY id DESC LIMIT ?", limit)


def task_runs(store: Store, task_id: int, role: str | None = None) -> list[Rec]:
    """Include exited runs whose processes may still need stopping before cleanup."""
    if role is not None:
        return store.q("SELECT * FROM runs WHERE task_id=? AND role=? ORDER BY id", task_id, role)
    return store.q("SELECT * FROM runs WHERE task_id=? ORDER BY id", task_id)


def update_run(store: Store, run_id: int, **fields: SQLScalar) -> Rec:
    """Update run fields and return the stored run."""
    if fields:
        columns = ", ".join(f"{field}=?" for field in fields)
        # Internal column names; values use placeholders.
        store.x(f"UPDATE runs SET {columns} WHERE id=?", *fields.values(), run_id)  # nosec B608
    return run(store, run_id)


def touch_run(store: Store, run_id: int, state: str | None = None) -> None:
    """Refresh run activity, changing state only while the run has not exited."""
    if state:
        store.x(
            "UPDATE runs SET last_activity_at=?, state=? WHERE id=? AND state!='exited'",
            time.time(),
            state,
            run_id,
        )
    else:
        store.x("UPDATE runs SET last_activity_at=? WHERE id=?", time.time(), run_id)
