"""Read reporting events without changing their durable history."""

from coban.store import Rec, Store


def interventions(store: Store, agent: str, limit: int) -> list[Rec]:
    """Read recent Bubi events for an agent in reverse event order."""
    return store.q(
        "SELECT e.kind, e.data, r.name FROM events e JOIN runs r ON r.id=e.run_id"
        " WHERE r.agent=? AND e.kind LIKE 'bubi.%' ORDER BY e.id DESC LIMIT ?",
        agent,
        limit,
    )
