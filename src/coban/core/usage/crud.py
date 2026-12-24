"""Persist usage totals, run collection progress and shepherd usage state."""

import json

from coban.store import Rec, SQLScalar, Store

TOKEN_FIELDS = ("input_tokens", "output_tokens", "cache_read_tokens", "cache_write_tokens")


def coban_session_ids(store: Store) -> list[str]:
    """Read shepherd session history, including the latest ID from legacy state."""
    session_ids = json.loads(store.get("coban.session_ids", "[]"))
    latest = store.get("coban.session_id")
    if latest:
        session_ids.append(latest)
    return list(dict.fromkeys(session_ids))


def coban_progress(store: Store, session_id: str) -> str:
    """Read the stored shepherd progress string, defaulting to an empty JSON object."""
    return store.get(f"usage.coban.{session_id}", "{}")


def save_progress(store: Store, run: Rec, **fields: SQLScalar) -> None:
    """Save a collector's cursor alongside totals in the caller's transaction."""
    if run.id is None:
        store.put(f"usage.coban.{run.session_id}", json.dumps(fields))
    else:
        columns = ", ".join(f"{field}=?" for field in fields)
        # Internal column names; values use placeholders.
        store.x(f"UPDATE runs SET {columns} WHERE id=?", *fields.values(), run.id)  # nosec B608


def has_usage(store: Store, key: str) -> bool:
    """Check whether a run already has a recorded or unknown total."""
    return store.one("SELECT 1 FROM usage WHERE run_key=?", key) is not None


def clear_usage(store: Store, key: str) -> None:
    """Discard totals when the transcript has been truncated."""
    store.x("DELETE FROM usage WHERE run_key=?", key)


def clear_unknown(store: Store, key: str) -> None:
    """Replace unavailable totals once the run yields a valid token record."""
    store.x("DELETE FROM usage WHERE run_key=? AND input_tokens IS NULL", key)


def add_usage(
    store: Store,
    run: Rec,
    key: str,
    model: str,
    day: str,
    project: str | None,
    tokens: list[int] | None,
) -> None:
    """Accumulate a run's tokens while retaining NULL for unavailable usage."""
    store.x(
        # TOKEN_FIELDS is fixed.
        "INSERT INTO usage (run_key, model, day, runtime, profile, agent, role, task_id, project,"  # nosec B608
        " input_tokens, output_tokens, cache_read_tokens, cache_write_tokens)"
        " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(run_key,model,day) DO UPDATE SET "
        + ", ".join(
            f"{field}=COALESCE(usage.{field},0)+excluded.{field}" for field in TOKEN_FIELDS
        ),
        key,
        model,
        day,
        run.runtime,
        run.get("profile"),
        run.agent,
        run.role,
        run.task_id,
        project,
        *(tokens if tokens is not None else [None] * 4),
    )


def due_runs(store: Store, checked_before: float, exited_since: float) -> list[Rec]:
    """Read supported runs needing another bounded collection pass."""
    return store.q(
        "SELECT * FROM runs WHERE runtime IN ('claude','codex')"
        " AND (usage_checked_at IS NULL OR usage_checked_at<=?)"
        " AND (state!='exited' OR ended_at>=?"
        " OR COALESCE(json_extract(usage_cursor,'$.complete'),0)=0"
        " OR (runtime='codex' AND json_extract(usage_cursor,'$.marker_id') IS NULL))",
        checked_before,
        exited_since,
    )


def totals(
    store: Store,
    columns: list[str],
    since_day: str | None,
    project: str | None,
    task_id: int | None,
    runtime: str | None = None,
    model: str | None = None,
    role: str | None = None,
    until_day: str | None = None,
    profile: str | None = None,
) -> list[Rec]:
    """Group recorded totals using service-validated columns and bound filters."""
    where: list[str] = []
    args: list[SQLScalar] = []
    if since_day is not None:
        where.append("day>=?")
        args.append(since_day)
    for column, value in (("project", project), ("task_id", task_id),
                          ("runtime", runtime), ("profile", profile), ("model", model), ("role", role)):
        if value is not None:
            where.append(f"{column}=?")
            args.append(value)
    if until_day is not None:
        where.append("day<?")
        args.append(until_day)
    # Thursday determines the ISO year and week, including week 53 on older SQLite.
    thursday = "date(day, '-3 days', 'weekday 4')"
    expressions = {
        "week": f"printf('%s-W%02d', strftime('%Y', {thursday}),"
                f" (CAST(strftime('%j', {thursday}) AS INTEGER)-1)/7+1)",
        "month": "substr(day, 1, 7)",
    }
    selected = [f"{expressions[column]} AS {column}" if column in expressions else column
                for column in columns]
    sql = "SELECT " + (", ".join(selected) + ", " if columns else "")
    sql += ", ".join(f"SUM({field}) AS {field}" for field in TOKEN_FIELDS)
    sql += (
        ", COUNT(DISTINCT run_key) AS runs,"
        " COUNT(DISTINCT CASE WHEN input_tokens IS NULL THEN run_key END) AS unknown_runs"
        " FROM usage"
    )
    if where:
        sql += " WHERE " + " AND ".join(where)
    if columns:
        time_columns = [column for column in ("month", "week", "day") if column in columns]
        ordering = list(dict.fromkeys(time_columns + columns))
        sql += " GROUP BY " + ", ".join(columns) + " ORDER BY " + ", ".join(ordering)
    return store.q(sql, *args)
