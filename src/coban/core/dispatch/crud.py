"""Persist ownership claims and query dispatch capacity."""

import time
from typing import cast

from coban.store import Rec, Store


def active_run_count(store: Store) -> int:
    """Count live runs that still have work to do."""
    # A worker's run state can lag a change request until Bubi delivers the feedback.
    return cast(Rec, store.one("""
        SELECT COUNT(*) AS n FROM runs JOIN tasks ON tasks.id = runs.task_id
        WHERE runs.state != 'exited'
          AND tasks.status NOT IN ('approved', 'submitted', 'merged', 'cancelled')
          AND (runs.role = 'reviewer'
               OR tasks.status IN ('running', 'changes_requested')
               OR (tasks.status != 'in_review' AND runs.state != 'waiting_review'))
    """))["n"]


def active_claims(store: Store, project: str, exclude_task: int | None = None) -> list[Rec]:
    """Read unreleased project claims, optionally excluding one task."""
    return store.q(
        "SELECT * FROM claims WHERE project=? AND released_at IS NULL AND task_id!=?",
        project,
        exclude_task or -1,
    )


def task_claims(store: Store, task_id: int) -> list[str]:
    """Read a task's unreleased ownership patterns in claim order."""
    return [
        claim.pattern
        for claim in store.q(
            "SELECT pattern FROM claims WHERE task_id=? AND released_at IS NULL ORDER BY id",
            task_id,
        )
    ]


def add_claims(store: Store, task_id: int, project: str, patterns: list[str]) -> None:
    """Add ownership patterns that the task does not already claim."""
    have = set(task_claims(store, task_id))
    for pattern in patterns:
        if pattern not in have:
            store.x(
                "INSERT INTO claims (task_id, project, pattern, created_at) VALUES (?,?,?,?)",
                task_id,
                project,
                pattern,
                time.time(),
            )
            have.add(pattern)


def release_claims(store: Store, task_id: int) -> None:
    """Mark all active claims for a task as released."""
    store.x(
        "UPDATE claims SET released_at=? WHERE task_id=? AND released_at IS NULL",
        time.time(),
        task_id,
    )
