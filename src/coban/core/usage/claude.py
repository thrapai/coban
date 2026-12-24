"""Read Claude transcript locations and deduplicated assistant token records."""

from pathlib import Path
from typing import Any, cast

from coban.core.usage.reader import UsageRecord, token_counts, usage_day
from coban.store import Rec


def find_transcript(run: Rec) -> Path | None:
    """Find the Claude transcript matching the run's session ID."""
    return next((Path.home() / ".claude/projects").glob(f"**/{run.session_id}.jsonl"), None)


def parse_record(cursor: dict[str, Any], record: dict[str, Any]) -> UsageRecord | None:
    """Read assistant token counts while ignoring unchanged message totals."""
    if record.get("type") != "assistant":
        return
    message = record.get("message") or {}
    if message.get("model") == "<synthetic>":
        return
    tokens = token_counts(
        message.get("usage") or {},
        ("input_tokens", "output_tokens", "cache_read_input_tokens", "cache_creation_input_tokens"),
    )
    message_id = message.get("id") or record.get("uuid")
    if tokens is None or not message_id:
        return
    model = message.get("model") or "unknown"
    day = usage_day(cast(float | str, record.get("timestamp")))
    messages = cursor.setdefault("messages", {})
    previous = messages.get(message_id)
    if previous == [model, day, tokens]:
        return
    return UsageRecord(
        model,
        day,
        tokens,
        UsageRecord(previous[0], previous[1], previous[2]) if previous else None,
        message_id,
    )
