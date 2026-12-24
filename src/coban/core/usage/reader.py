"""Normalize transcript token records and their UTC dates."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any


@dataclass(frozen=True)
class UsageRecord:
    """Carry parsed token counts and any earlier message total they replace."""

    model: str
    day: str
    tokens: list[int]
    previous: UsageRecord | None = None
    message_id: str | None = None


def usage_day(timestamp: float | str) -> str:
    """Resolve a transcript timestamp to its UTC calendar day."""
    if isinstance(timestamp, str):
        instant = datetime.fromisoformat(timestamp.replace("Z", "+00:00"))
        if instant.tzinfo is None:
            raise ValueError("usage timestamps must include a timezone")
    else:
        instant = datetime.fromtimestamp(timestamp, UTC)
    return instant.astimezone(UTC).date().isoformat()


def token_counts(usage: dict[str, Any], keys: tuple[str, ...]) -> list[int] | None:
    """Read nonnegative token counts when input and output totals are available."""
    if "input_tokens" not in usage or "output_tokens" not in usage:
        return None
    values = [usage.get(key, 0) for key in keys]
    if any(type(value) is not int or value < 0 for value in values):
        return None
    return values
