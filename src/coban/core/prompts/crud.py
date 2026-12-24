"""Read approval counts and recent commands from durable event history."""

import json
from typing import Any

from coban.store import Store


def approvals(store: Store, task_id: int | None = None) -> dict[str, Any]:
    """Count approvals and show the last five without loading the whole event history."""
    where = "kind IN ('bubi.approve_prompt', 'coban.approve_prompt')"
    args = () if task_id is None else (task_id,)
    if task_id is not None:
        where += " AND task_id=?"
    # Fixed WHERE fragments; values use placeholders.
    counts = store.q(
        f"SELECT kind, count(*) AS n FROM events WHERE {where} GROUP BY kind", *args,  # nosec B608
    )
    recent = store.q(
        # Fixed WHERE fragments; values use placeholders.
        f"SELECT task_id, kind, data FROM events WHERE {where} ORDER BY id DESC LIMIT 5", *args)  # nosec B608
    return {
        "count": sum(row.n for row in counts),
        "automatic_count": next((row.n for row in counts if row.kind == "bubi.approve_prompt"), 0),
        "recent": [
            {**json.loads(row.data), "task": f"T-{row.task_id}", "actor": row.kind.split(".")[0]}
            for row in recent
        ],
    }
