"""Discover Codex rollouts by launch marker and read cumulative token records."""

import json
import uuid
from pathlib import Path
from typing import Any, cast

from coban.core.context import Ctx
from coban.core.sheep.service import SheepService
from coban.core.usage.reader import UsageRecord, token_counts, usage_day
from coban.runtimes.codex import read_thread_id
from coban.store import Rec


def _codex_found(notification: Path, path: Path, cursor: dict[str, Any]) -> Path:
    thread_id = str(uuid.UUID(path.stem[-36:]))
    if read_thread_id(notification) != thread_id:
        notification.parent.mkdir(parents=True, exist_ok=True)
        notification.write_text(json.dumps({"thread-id": thread_id}))
    for field in ("search", "search_next", "search_pending"):
        cursor.pop(field, None)
    return path


def find_transcript(ctx: Ctx, run: Rec, cursor: dict[str, Any], read_bytes: int) -> Path | None:
    """Find a Codex rollout using notifications or a bounded launch-marker search."""
    runtime_dir = ctx.ws.runtime_dir / run.name
    prompt = runtime_dir / "codex-prompt.md"
    if prompt.exists():
        with prompt.open() as source:
            marker_line = source.readline().strip()
        if marker_line.startswith("coban-run-session:"):
            try:
                marker_id = str(uuid.UUID(marker_line.removeprefix("coban-run-session:")))
            except ValueError:
                marker_id = None
                if cursor.get("invalid_marker") != marker_line:
                    ctx.store.event(
                        "usage.error",
                        run.task_id,
                        run.id,
                        error="Invalid Codex marker; using stored session id",
                    )
                    cursor["invalid_marker"] = marker_line
            if marker_id and run.session_id != marker_id:
                # Older collectors replaced our launch marker with a notify thread id.
                run = SheepService.update_run(ctx.store, run.id, session_id=marker_id)
                cursor.pop("search", None)
                cursor.pop("search_next", None)
    cursor["marker_id"] = run.session_id
    notification = runtime_dir / "session.json"
    if run.usage_path and Path(run.usage_path).is_file():
        return _codex_found(notification, Path(run.usage_path), cursor)
    sessions = Path.home() / ".codex/sessions"
    marker = f"coban-run-session:{run.session_id}".encode()
    thread_hint = ctx.store.get(f"usage.codex_thread.{run.id}")
    if thread_hint:
        path = next(sessions.glob(f"**/*-{thread_hint}.jsonl"), None)
        if path and path.is_file():
            with path.open("rb") as transcript:
                if marker in transcript.read(read_bytes):
                    return _codex_found(notification, path, cursor)
    session_id = read_thread_id(notification)
    if session_id:
        path = next(sessions.glob(f"**/*-{session_id}.jsonl"), None)
        if path and path.is_file():
            return _codex_found(notification, path, cursor)
    # The prompt marker identifies a session even if it dies before its first notify.
    searched = cursor.setdefault("search", {})
    budget = read_bytes
    paths = sorted(
        path
        for path in sessions.glob("**/*.jsonl")
        if path.stat().st_mtime >= run.started_at
    )
    start = cursor.get("search_next", 0)
    for step in range(len(paths)):
        index = (start + step) % len(paths)
        path = paths[index]
        if searched.get(str(path), 0) == path.stat().st_size:
            continue
        with path.open("rb") as transcript:
            transcript.seek(max(0, searched.get(str(path), 0) - len(marker) + 1))
            chunk = transcript.read(budget)
            budget -= len(chunk)
            offset = transcript.tell()
            searched[str(path)] = offset
        cursor["search_next"] = index + 1
        if marker in chunk:
            return _codex_found(notification, path, cursor)
        if budget <= 0:
            break
    cursor["search_pending"] = run.state != "exited" or any(
        searched.get(str(path), 0) < path.stat().st_size for path in paths
    )
    return None


def parse_record(cursor: dict[str, Any], record: dict[str, Any]) -> UsageRecord | None:
    """Read token deltas while tracking the active model and resume baseline."""
    payload = record.get("payload") or {}
    if record.get("type") == "turn_context":
        cursor["model"] = payload.get("model") or "unknown"
        return
    if record.get("type") != "event_msg" or payload.get("type") != "token_count":
        return
    info = payload.get("info") or {}
    keys = ("input_tokens", "output_tokens", "cached_input_tokens", "cache_write_input_tokens")
    totals = token_counts(info.get("total_token_usage") or {}, keys)
    if totals is None or totals[0] < totals[2] + totals[3]:
        return
    previous = cursor.get("totals", [0] * 4)
    # Resumes append to the same file but restart cumulative counters at the first turn.
    if totals != previous and totals == token_counts(info.get("last_token_usage") or {}, keys):
        previous = [0] * 4
    # A repeated cumulative report contributes zero, including across model changes.
    if any(new < old for new, old in zip(totals, previous, strict=True)):
        return
    delta = [new - old for new, old in zip(totals, previous, strict=True)]
    tokens = [delta[0] - delta[2] - delta[3], *delta[1:]]
    if tokens[0] < 0:
        return
    day = usage_day(cast(float | str, record.get("timestamp")))
    cursor["totals"] = totals
    if not any(tokens):
        return
    model = cursor.get("model", "unknown")
    return UsageRecord(model, day, tokens)
