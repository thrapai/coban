"""Persist tasks and dependencies without changing SQLite transaction boundaries."""

from __future__ import annotations

import json
import time
from typing import Any, cast

from coban.core.tasks.models import CobanDecision
from coban.core.tasks.types import TASK_STATUSES
from coban.store import Rec, SQLScalar, StateError, Store, tid


def add_task(
    store: Store,
    project: str,
    title: str,
    body: str = "",
    agent: str | None = None,
    owns: list[str] | None = None,
    depends_on: list[int] | None = None,
    workflow: str | None = None,
    effort: str | None = None,
    review_effort: str | None = None,
    *,
    status: str = "todo",
    then_note: str | None = None,
    runtime: str | None = None,
    review_runtime: str | None = None,
    profile: str | None = None,
    review_profile: str | None = None,
) -> Rec:
    """Insert a task with its initial status, leaving existing queued tasks unchanged."""
    if status not in TASK_STATUSES:
        raise StateError(f"unknown status {status!r}")
    now = time.time()
    with store.tx():
        task_id = cast(
            int,
            store.x(
                "INSERT INTO tasks (project, title, body, agent, owns, workflow, created_at,"
                " updated_at, effort, review_effort, status, then_note, runtime, review_runtime,"
                " profile, review_profile)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                project,
                title,
                body,
                agent,
                json.dumps(owns or []),
                workflow,
                now,
                now,
                effort,
                review_effort,
                status,
                then_note or None,
                runtime,
                review_runtime,
                profile,
                review_profile,
            ),
        )
        for dep in depends_on or []:
            if not store.one("SELECT id FROM tasks WHERE id=?", dep):
                raise StateError(f"dependency {tid(dep)} does not exist")
            store.x("INSERT INTO task_deps VALUES (?,?)", task_id, dep)
        store.event("task.created", task_id, title=title)
    _notify_task_change(store, task_id)
    return task(store, task_id)


def _notify_task_change(store: Store, task_id: int) -> None:
    if store.on_task_change:
        store.on_task_change(task_id)


def task(store: Store, task_id: int) -> Rec:
    """Read a task with decoded ownership patterns and dependency IDs."""
    t = store.one("SELECT * FROM tasks WHERE id=?", task_id)
    if not t:
        raise StateError(f"no task {tid(task_id)}")
    t["owns"] = json.loads(t["owns"])
    t["depends_on"] = [
        r.depends_on
        for r in store.q(
            "SELECT depends_on FROM task_deps WHERE task_id=? ORDER BY depends_on", task_id
        )
    ]
    return t


def tasks(store: Store, status: str | None = None, project: str | None = None) -> list[Rec]:
    """Read tasks in ID order, filtering by comma-separated statuses and project."""
    sql = "SELECT id FROM tasks WHERE 1=1"
    args: list[SQLScalar] = []
    if status:
        statuses = status.split(",")
        sql += f" AND status IN ({','.join('?' * len(statuses))})"
        args += statuses
    if project:
        sql += " AND project=?"
        args.append(project)
    return [task(store, r.id) for r in store.q(sql + " ORDER BY id", *args)]


def update_task(store: Store, task_id: int, **fields: Any) -> Rec:
    """Update task fields and dependencies, then notify within the caller's transaction."""
    if not fields:
        return task(store, task_id)
    if "owns" in fields:
        fields["owns"] = json.dumps(fields["owns"])
    deps = fields.pop("depends_on", None)
    with store.tx():
        if fields:
            cols = ", ".join(f"{k}=?" for k in fields)
            store.x(
                # Internal column names; values use placeholders.
                f"UPDATE tasks SET {cols}, updated_at=? WHERE id=?",  # nosec B608
                *fields.values(),
                time.time(),
                task_id,
            )
        if deps is not None:
            store.x("DELETE FROM task_deps WHERE task_id=?", task_id)
            for dep in deps:
                store.x("INSERT INTO task_deps VALUES (?,?)", task_id, dep)
    _notify_task_change(store, task_id)
    return task(store, task_id)


def ready_tasks(store: Store) -> list[Rec]:
    """Read todo tasks whose dependencies are all merged."""
    rows = store.q(
        "SELECT t.id FROM tasks t WHERE t.status='todo' AND NOT EXISTS ("
        " SELECT 1 FROM task_deps d JOIN tasks u ON u.id=d.depends_on"
        " WHERE d.task_id=t.id AND u.status!='merged') ORDER BY t.id"
    )
    return [task(store, r.id) for r in rows]


def dependents(store: Store, task_id: int) -> list[int]:
    """Read the IDs of tasks that depend on the given task."""
    return [r.task_id for r in store.q("SELECT task_id FROM task_deps WHERE depends_on=?", task_id)]


def recent_tasks(store: Store, agent: str, limit: int) -> list[Rec]:
    """Read an agent's most recent tasks with the caller's unchanged SQLite limit."""
    return [task(store, row.id) for row in store.q(
        "SELECT id FROM tasks WHERE agent=? ORDER BY id DESC LIMIT ?", agent, limit)]


def task_runs(store: Store, task_id: int) -> list[Rec]:
    """Read sheep names, roles, states, profiles and runtimes for the task display."""
    return store.q("SELECT name, role, state, profile, runtime FROM runs WHERE task_id=?", task_id)


def failed_in_review(store: Store, task_id: int) -> bool:
    """Find a reviewer failure belonging to the current status transition."""
    transition = store.one(
        "SELECT id, data FROM events WHERE task_id=? AND kind='task.status' ORDER BY id DESC LIMIT 1", task_id,
    )
    return bool(transition and json.loads(transition.data)["old"] == "in_review" and store.one(
        "SELECT 1 FROM events JOIN runs ON runs.id=events.run_id"
        " WHERE events.task_id=? AND events.id>? AND runs.role='reviewer'"
        " AND (events.kind IN ('bubi.fail', 'bubi.block_trust', 'bubi.stop_limit', 'bubi.block', 'bubi.launch')"
        # shortcut: launch errors have only a bark in history, use a typed event once sheep launch records one
        " OR (events.kind='bark' AND instr(json_extract(events.data, '$.text'), runs.name || ?)=1)) LIMIT 1",
        task_id, transition.id, f" ({tid(task_id)}) could not be started. ",
    ))


def decisions(store: Store, task_id: int) -> list[CobanDecision]:
    """Project Çoban's messages and replies from the task's append-only history."""
    rows = store.q(
        "SELECT ts, data FROM events WHERE task_id=? AND kind IN ('run.message', 'inbox.reply') ORDER BY id",
        task_id,
    )
    result = []
    for row in rows:
        message = json.loads(row.data)
        if message.get("sender") == "coban":
            result.append(CobanDecision(
                row.ts, message["text"], message.get("question_id"), message.get("question"),
            ))
    return result


def task_project(store: Store, task_id: int) -> str | None:
    """Read the task project while tolerating removed task references in usage history."""
    row = store.one("SELECT project FROM tasks WHERE id=?", task_id)
    return row.project if row else None


def set_markdown_hash(store: Store, task_id: int, content_hash: str) -> None:
    """Record a mirror hash without notifying the mirror recursively."""
    store.x("UPDATE tasks SET md_hash=? WHERE id=?", content_hash, task_id)
