"""Persist Bubi maintenance state behind its service boundary."""

from coban.store import Rec, Store


def prune_prompt_timestamps(store: Store) -> None:
    """Remove prompt timestamps and reminder flags for exited runs."""
    store.x(
        "DELETE FROM kv WHERE key IN "
        "(SELECT 'bubi.prompt_seen_at.' || id FROM runs WHERE state='exited' "
        "UNION ALL SELECT 'bubi.prompt_answered_at.' || id FROM runs WHERE state='exited' "
        "UNION ALL SELECT 'bubi.prompt_reminded.' || id FROM runs WHERE state='exited')"
    )


def exited_runs(store: Store, since: float) -> list[Rec]:
    """Read recently exited runs whose tmux windows may need closing."""
    return store.q(
        "SELECT * FROM runs WHERE state='exited' AND target IS NOT NULL AND ended_at > ?",
        since,
    )
