"""Collect transcript usage atomically and report workspace token totals."""

from __future__ import annotations

import base64
import json
import time
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from coban.config import parse_duration
from coban.core.context import Ctx
from coban.core.errors import UserInputError
from coban.core.sheep.service import SheepService
from coban.core.tasks.service import TaskService
from coban.core.usage import claude, codex, crud
from coban.core.usage.reader import usage_day
from coban.store import Rec, tid

GROUP_FIELDS = {"runtime", "profile", "model", "agent", "role", "task", "project", "day", "week", "month"}


class UsageService:
    """Own transcript collection, durable cursors and token reporting."""

    INTERVAL = 180
    EXIT_GRACE = INTERVAL * 2
    READ_BYTES = 1024 * 1024
    TOKEN_FIELDS = crud.TOKEN_FIELDS

    @staticmethod
    def coban_run(ctx: Ctx) -> Rec | None:
        """Describe the shepherd's latest session without making it a task's sheep."""
        session_id = ctx.store.get("coban.session_id")
        return UsageService._coban_run(ctx, session_id) if session_id else None

    @staticmethod
    def _coban_run(ctx: Ctx, session_id: str) -> Rec:
        progress = json.loads(crud.coban_progress(ctx.store, session_id))
        return Rec(
            id=None,
            name="coban",
            agent="coban",
            role="coban",
            runtime="claude",
            profile=None,
            task_id=None,
            session_id=session_id,
            started_at=float(ctx.store.get("coban.started_at", "0")),
            usage_path=progress.get("usage_path"),
            usage_cursor=progress.get("usage_cursor", "{}"),
            usage_checked_at=progress.get("usage_checked_at"),
        )

    @staticmethod
    def coban_runs(ctx: Ctx) -> list[Rec]:
        """Include every recorded shepherd session, accepting the legacy latest-only state."""
        return [UsageService._coban_run(ctx, session_id) for session_id in crud.coban_session_ids(ctx.store)]

    @staticmethod
    def record_coban_session(ctx: Ctx, session_id: str, transcript_path: str | None = None) -> None:
        """Retain session IDs in KV JSON and update the latest ID and its transcript location."""
        with ctx.store.tx():
            session_ids = crud.coban_session_ids(ctx.store)
            if session_id not in session_ids:
                session_ids.append(session_id)
            ctx.store.put("coban.session_ids", json.dumps(session_ids))
            ctx.store.put("coban.session_id", session_id)
            if transcript_path:
                progress = json.loads(crud.coban_progress(ctx.store, session_id))
                progress["usage_path"] = transcript_path
                ctx.store.put(f"usage.coban.{session_id}", json.dumps(progress))

    @staticmethod
    def record_codex_thread(ctx: Ctx, run: Rec, thread_id: str) -> None:
        """Store a UUID hint for host transcript discovery without changing the launch marker."""
        try:
            thread_id = str(uuid.UUID(thread_id))
        except ValueError as exc:
            raise UserInputError("Codex thread ID must be a UUID") from exc
        key = f"usage.codex_thread.{run.id}"
        if ctx.store.get(key) != thread_id:
            ctx.store.put(key, thread_id)
            SheepService.update_run(ctx.store, run.id, usage_checked_at=None)

    @staticmethod
    def _add(ctx: Ctx, run: Rec, key: str, model: str, day: str, tokens: list[int] | None) -> None:
        project = TaskService.task_project(ctx.store, run.task_id)
        crud.add_usage(ctx.store, run, key, model, day, project, tokens)

    @staticmethod
    def _transcript(ctx: Ctx, run: Rec, cursor: dict[str, Any]) -> Path | None:
        if run.usage_path and run.runtime != "codex":
            return Path(run.usage_path)
        if run.runtime == "claude":
            return claude.find_transcript(run)
        if run.runtime == "codex":
            return codex.find_transcript(ctx, run, cursor, UsageService.READ_BYTES)
        return None

    @staticmethod
    def _record(
        ctx: Ctx, run: Rec, key: str, cursor: dict[str, Any], record: dict[str, Any],
        other_messages: set[str],
    ) -> None:
        parsed = (
            claude.parse_record(cursor, record)
            if run.runtime == "claude"
            else codex.parse_record(cursor, record)
        )
        if parsed is None:
            return
        if parsed.message_id in other_messages:
            # A copied transcript has known zero new usage, rather than unavailable usage.
            crud.clear_unknown(ctx.store, key)
            UsageService._add(ctx, run, key, parsed.model, parsed.day, [0, 0, 0, 0])
            return
        if parsed.previous:
            previous = parsed.previous
            UsageService._add(
                ctx,
                run,
                key,
                previous.model,
                previous.day,
                [-n for n in previous.tokens],
            )
        if parsed.message_id:
            cursor["messages"][parsed.message_id] = [parsed.model, parsed.day, parsed.tokens]
        crud.clear_unknown(ctx.store, key)
        UsageService._add(ctx, run, key, parsed.model, parsed.day, parsed.tokens)

    @staticmethod
    def collect(ctx: Ctx, run: Rec) -> bool:
        """Read one bounded chunk, atomically saving totals and cursor; report whether caught up."""
        key = f"run:{run.id}" if run.id is not None else f"coban:{run.session_id}"
        try:
            with ctx.store.tx():
                # Reload inside the write transaction so overlapping collectors cannot double count.
                run = (
                    SheepService.run(ctx.store, run.id)
                    if run.id is not None
                    else UsageService._coban_run(ctx, run.session_id)
                )
                if not crud.has_usage(ctx.store, key):
                    UsageService._add(ctx, run, key, "unknown", usage_day(run.started_at), None)
                cursor = json.loads(run.usage_cursor)
                other_messages: set[str] = set()
                if run.id is None and run.runtime == "claude":
                    for session_id in crud.coban_session_ids(ctx.store):
                        if session_id != run.session_id:
                            progress = json.loads(crud.coban_progress(ctx.store, session_id))
                            other_messages.update(json.loads(progress.get("usage_cursor", "{}")).get("messages", {}))
                path = UsageService._transcript(ctx, run, cursor)
                complete = not cursor.pop("search_pending", False)
                if path and path.exists():
                    offset = cursor.get("offset", 0)
                    if path.stat().st_size < offset:
                        cursor, offset = {}, 0
                        crud.clear_usage(ctx.store, key)
                        UsageService._add(ctx, run, key, "unknown", usage_day(run.started_at), None)
                    with path.open("rb") as transcript:
                        transcript.seek(offset)
                        chunk = transcript.read(UsageService.READ_BYTES)
                        cursor["offset"] = transcript.tell()
                    pending = base64.b64decode(cursor.pop("pending", "")) + chunk
                    lines = pending.split(b"\n")
                    cursor["pending"] = base64.b64encode(lines.pop()).decode("ascii")
                    for line in lines:
                        try:
                            record = json.loads(line)
                            if isinstance(record, dict):
                                UsageService._record(ctx, run, key, cursor, record, other_messages)
                        except (ValueError, TypeError, AttributeError):
                            continue  # unrelated or malformed records do not hide later usage
                    complete = cursor["offset"] >= path.stat().st_size
                cursor["complete"] = complete
                crud.save_progress(
                    ctx.store,
                    run,
                    usage_path=str(path) if path else run.usage_path,
                    usage_cursor=json.dumps(cursor),
                    usage_checked_at=time.time(),
                )
            if run.task_id:
                TaskService.export(ctx, run.task_id)
            return complete
        except (OSError, ValueError, TypeError) as exc:
            ctx.store.event("usage.error", run.task_id, run.id, error=str(exc)[:300])
            return False

    @staticmethod
    def collect_due(ctx: Ctx) -> None:
        """Poll live runs and drain exited backlogs with a short grace for late records."""
        now = time.time()
        runs = crud.due_runs(ctx.store, now - UsageService.INTERVAL, now - UsageService.EXIT_GRACE)
        for shepherd in UsageService.coban_runs(ctx):
            if not shepherd.usage_checked_at or shepherd.usage_checked_at <= now - UsageService.INTERVAL:
                runs.append(shepherd)
        for run in runs:
            UsageService.collect(ctx, run)

    @staticmethod
    def totals(
        ctx: Ctx,
        by: str = "runtime,model",
        since: str | None = None,
        project: str | None = None,
        task_id: int | None = None,
        runtime: str | None = None,
        model: str | None = None,
        role: str | None = None,
        profile: str | None = None,
    ) -> list[Rec]:
        """Group recorded tokens; Nd includes today and N-1 previous UTC days, retaining unknowns."""
        fields = list(dict.fromkeys(part.strip() for part in by.split(",")))
        if not fields or not set(fields) <= GROUP_FIELDS:
            raise ValueError("--by must use: " + ", ".join(sorted(GROUP_FIELDS)))
        since_day = UsageService._since_day(since)
        return UsageService._totals(ctx, fields, since_day, project, task_id, runtime, model, role, profile=profile)

    @staticmethod
    def _since_day(since: str | None) -> str | None:
        if since is None:
            return None
        duration = parse_duration(since)
        # Nd counts UTC calendar days, including today; shorter units keep their lookback.
        if since.strip().endswith("d") and duration:
            duration -= 86400
        return usage_day(time.time() - duration)

    @staticmethod
    def _totals(
        ctx: Ctx, fields: list[str], since_day: str | None, project: str | None,
        task_id: int | None, runtime: str | None, model: str | None, role: str | None,
        until_day: str | None = None, profile: str | None = None,
    ) -> list[Rec]:
        columns = ["task_id" if field == "task" else field for field in fields]
        rows = crud.totals(
            ctx.store, columns, since_day, project, task_id, runtime, model, role, until_day, profile=profile,
        )
        cumulative: int | None = None
        for row in rows:
            row["total_tokens"] = (
                None
                if row.input_tokens is None
                else sum(row[field] or 0 for field in UsageService.TOKEN_FIELDS)
            )
            if set(fields) & {"day", "week", "month"}:
                if row.total_tokens is not None:
                    cumulative = (cumulative or 0) + row.total_tokens
                row["cumulative_total"] = cumulative
            if "task_id" in row:
                task_id = row.pop("task_id")
                row["task"] = tid(task_id) if task_id is not None else None
        return rows

    @staticmethod
    def report(
        ctx: Ctx, by: str = "runtime,model", since: str | None = None,
        project: str | None = None, task_id: int | None = None,
        runtime: str | None = None, model: str | None = None, role: str | None = None,
        week: bool = False, profile: str | None = None,
    ) -> Rec:
        """Return grouped rows and distinct-run totals, or a bounded UTC ISO-week summary."""
        start = datetime.fromtimestamp(time.time() - (parse_duration(since) if since is not None else 0), UTC).date()
        since_day = UsageService._since_day(since)
        until_day = None
        if week:
            start -= timedelta(days=start.weekday())
            since_day, until_day = start.isoformat(), (start + timedelta(days=7)).isoformat()
            fields = ["runtime", "role"]
            rows = UsageService._totals(
                ctx, fields, since_day, project, task_id, runtime, model, role, until_day, profile=profile,
            )
        else:
            rows = UsageService.totals(ctx, by, since, project, task_id, runtime, model, role, profile=profile)
        total, = UsageService._totals(
            ctx, [], since_day, project, task_id, runtime, model, role, until_day, profile=profile,
        )
        report = Rec(rows=rows, totals=total)
        if week:
            iso_year, iso_week, _ = start.isocalendar()
            report["week"] = f"{iso_year}-W{iso_week:02d}"
            tasks = UsageService._totals(
                ctx, ["task"], since_day, project, task_id, runtime, model, role, until_day, profile=profile,
            )
            report["top_tasks"] = sorted(
                (row for row in tasks if row.task is not None),
                key=lambda row: -(row.total_tokens if row.total_tokens is not None else -1),
            )[:5]
        return report

    @staticmethod
    def task_total(ctx: Ctx, task_id: int) -> Rec:
        """Return a task's recorded total and how many runs have unavailable usage."""
        rows = UsageService.totals(ctx, by="task", task_id=task_id)
        return rows[0] if rows else Rec(total_tokens=None, unknown_runs=0)

    @staticmethod
    def label(total: dict[str, Any]) -> str:
        """Format a known total while keeping missing usage visible."""
        tokens = total["total_tokens"]
        text = f"{tokens:,}" if tokens is not None else "unknown"
        if tokens is not None and total["unknown_runs"]:
            text += f" + unknown ({total['unknown_runs']} runs)"
        return text
