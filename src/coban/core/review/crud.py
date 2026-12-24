"""Append review verdicts and read task review history."""

import time

from coban.core.review.models import ReviewVerdict
from coban.store import Store


def add_review(
    store: Store,
    task_id: int,
    rnd: int,
    verdict: str,
    notes: str,
    run_id: int | None = None,
) -> None:
    """Append a review verdict and notes for a task's review round."""
    store.x(
        "INSERT INTO reviews (task_id, round, run_id, verdict, notes, created_at)"
        " VALUES (?,?,?,?,?,?)",
        task_id,
        rnd,
        run_id,
        verdict,
        notes,
        time.time(),
    )


def reviews(store: Store, task_id: int) -> list[ReviewVerdict]:
    """Read a task's review history in creation order."""
    return [
        ReviewVerdict(**row)
        for row in store.q(
            "SELECT * FROM reviews WHERE task_id=? ORDER BY id",
            task_id,
        )
    ]
