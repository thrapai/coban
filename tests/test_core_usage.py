"""Tests for core usage."""

import json
import sqlite3
import subprocess
import time
from dataclasses import asdict
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

import pytest

from coban.core.context import Ctx
from coban.core.hooks.service import HookService
from coban.core.outbox.service import OUTBOX_ENV, OutboxService
from coban.core.report.service import ReportService
from coban.core.sheep.service import SheepService
from coban.core.tasks.service import TaskService
from coban.core.usage.service import UsageService
from coban.runtimes.codex import read_thread_id
from coban.store import SCHEMA, Rec, Store


def test_coban_usage_collects_old_and_new_sessions_without_double_counting(
    ctx: Ctx, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    ctx.store.put("coban.session_id", "morning")
    ctx.store.put("coban.started_at", "1793577600")
    morning = tmp_path / ".claude/projects/workspace/morning.jsonl"
    morning.parent.mkdir(parents=True)
    fixture = (Path(__file__).parent / "fixtures/usage/claude.jsonl").read_text()
    morning.write_text(fixture)
    old_run = UsageService.coban_run(ctx)
    afternoon = tmp_path / "custom-transcript.jsonl"
    afternoon.write_text(fixture)
    HookService.handle("coban-busy", json.dumps({
        "session_id": "afternoon", "transcript_path": str(afternoon),
    }))
    # A collector holding the old run must reload that session's cursor, not the latest one.
    assert UsageService.collect(ctx, old_run)
    UsageService.collect_due(ctx)
    row, = UsageService.totals(ctx, by="role")
    assert row.role == "coban" and row.runs == 2 and row.total_tokens == 58
    assert row.unknown_runs == 0
    ctx.store.db.close()
    reopened = Ctx(ctx.ws)
    time_checked = float(json.loads(reopened.store.get("usage.coban.afternoon"))["usage_checked_at"])
    monkeypatch.setattr(time, "time", lambda: time_checked + UsageService.INTERVAL)
    HookService.handle("coban-stop", json.dumps({
        "session_id": "afternoon", "transcript_path": str(afternoon),
    }))
    UsageService.collect_due(reopened)
    assert UsageService.totals(reopened, by="role") == [row]


def _usage_run(ctx: Ctx, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
               runtime: str, role: str = "worker") -> tuple[Rec, Path]:
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    task = TaskService.add_task(ctx.store, "api", "Account for tokens")
    session_id = "12345678-1234-1234-1234-123456789abc"
    run = SheepService.add_run(ctx.store, task.id, "dev", role, runtime, session_id)
    run = SheepService.update_run(ctx.store, run.id, started_at=1793577600)  # 2026-11-02 UTC
    if runtime == "claude":
        path = tmp_path / ".claude/projects/unrelated-directory" / f"{session_id}.jsonl"
    else:
        path = tmp_path / ".codex/sessions/2026/11/02" / f"rollout-any-name-{session_id}.jsonl"
        notification = ctx.ws.runtime_dir / run.name / "session.json"
        notification.parent.mkdir(parents=True)
        notification.write_text(json.dumps({"thread-id": session_id}))
        SheepService.update_run(ctx.store, run.id, session_id="generated-launch-id")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text((Path(__file__).parent / f"fixtures/usage/{runtime}.jsonl").read_text())
    return SheepService.run(ctx.store, run.id), path


@pytest.mark.parametrize("runtime,expected", [
    ("claude", {"claude-opus": (11, 8, 20, 4), "claude-sonnet": (2, 9, 4, 0)}),
    ("codex", {"gpt-a": (70, 10, 30, 0), "gpt-b": (36, 15, 20, 4)}),
])
def test_usage_transcripts_and_idempotent_reopen(
    ctx: Ctx, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    runtime: str, expected: dict[str, tuple[int, ...]],
) -> None:
    run, path = _usage_run(ctx, tmp_path, monkeypatch, runtime)
    assert UsageService.collect(ctx, run)
    rows = UsageService.totals(ctx)
    assert {
        r.model: tuple(r[field] for field in UsageService.TOKEN_FIELDS) for r in rows
    } == expected
    assert len(ctx.store.q("SELECT * FROM usage")) == (3 if runtime == "claude" else 2)
    assert all(r.unknown_runs == 0 for r in rows)
    assert UsageService.collect(ctx, run)
    assert UsageService.totals(ctx) == rows
    assert SheepService.run(ctx.store, run.id).usage_path == str(path)
    assert SheepService.run(ctx.store, run.id).session_id == run.session_id
    ctx.store.db.close()
    ctx = Ctx(ctx.ws)
    assert UsageService.collect(ctx, SheepService.run(ctx.store, run.id))
    assert UsageService.totals(ctx) == rows


def test_codex_outbox_hint_requires_the_run_marker_before_enabling_resume(
    ctx: Ctx, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    task = TaskService.add_task(ctx.store, "api", "Account for tokens")
    worktree = tmp_path / "worktree"
    worktree.mkdir()
    TaskService.update_task(ctx.store, task.id, worktree=str(worktree))
    marker_id, thread_id = str(uuid4()), str(uuid4())
    run = SheepService.add_run(ctx.store, task.id, "dev", "worker", "codex", marker_id)
    registration = OutboxService.register(ctx.store, run.id)
    transcript = tmp_path / ".codex/sessions" / f"rollout-test-{thread_id}.jsonl"
    transcript.parent.mkdir(parents=True)
    usage_data = (Path(__file__).parent / "fixtures/usage/codex.jsonl").read_text()
    transcript.write_text(usage_data)
    notification = ctx.ws.runtime_dir / run.name / "session.json"
    monkeypatch.setenv(OUTBOX_ENV, str(registration.path))
    HookService.handle("codex-notify", json.dumps({"type": "agent-turn-complete", "thread-id": thread_id}))
    OutboxService.drain(ctx)
    assert SheepService.run(ctx.store, run.id).state == "idle"
    assert not UsageService.collect(ctx, run)
    assert read_thread_id(notification) is None

    transcript.write_text(json.dumps({"prompt": f"coban-run-session:{marker_id}"}) + "\n" + usage_data)
    assert UsageService.collect(ctx, run)
    assert read_thread_id(notification) == thread_id
    assert SheepService.run(ctx.store, run.id).session_id == marker_id
    assert sum(row.output_tokens for row in UsageService.totals(ctx)) == 25


def test_usage_ignores_claude_synthetic_messages(
    ctx: Ctx, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    run, path = _usage_run(ctx, tmp_path, monkeypatch, "claude")
    synthetic = {"type": "assistant", "timestamp": "2026-11-02T13:00:00Z", "message": {
        "id": "interrupted", "model": "<synthetic>", "usage": {
            "input_tokens": 0, "output_tokens": 0,
            "cache_read_input_tokens": 0, "cache_creation_input_tokens": 0}}}
    path.write_text(json.dumps(synthetic) + "\n" + path.read_text())
    assert UsageService.collect(ctx, run)
    report = UsageService.report(ctx)
    assert {row.model for row in report.rows} == {"claude-opus", "claude-sonnet"}
    assert report.totals.total_tokens == 58
    assert report.totals.unknown_runs == 0
    assert UsageService.collect(ctx, run)
    assert UsageService.report(ctx) == report


def test_usage_incremental_codex_and_partial_line(
    ctx: Ctx, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    run, path = _usage_run(ctx, tmp_path, monkeypatch, "codex")
    UsageService.collect(ctx, run)
    record = json.dumps({"type": "event_msg", "timestamp": "2026-11-03T13:00:00Z",
                         "payload": {"type": "token_count", "info": {
                             "total_token_usage": {"input_tokens": 180, "output_tokens": 30,
                                                   "cached_input_tokens": 60,
                                                   "cache_write_input_tokens": 4}}}})
    with path.open("a") as transcript:
        transcript.write(record[:30])
    UsageService.collect(ctx, run)
    assert UsageService.task_total(ctx, run.task_id).total_tokens == 185
    with path.open("a") as transcript:
        transcript.write(record[30:] + "\n")
    UsageService.collect(ctx, run)
    assert UsageService.task_total(ctx, run.task_id).total_tokens == 210
    UsageService.collect(ctx, run)
    assert UsageService.task_total(ctx, run.task_id).total_tokens == 210


@pytest.mark.parametrize("exited", [False, True])
def test_usage_finds_codex_before_first_notify_without_guessing_other_sessions(
    ctx: Ctx, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, exited: bool,
) -> None:
    run, path = _usage_run(ctx, tmp_path, monkeypatch, "codex")
    notification = ctx.ws.runtime_dir / run.name / "session.json"
    notification.unlink()
    marker = {"type": "response_item", "payload": {"role": "user", "content": [
        {"type": "input_text", "text": f"coban-run-session:{run.session_id}"}]}}
    path.write_text(json.dumps({"padding": "x" * 300}) + "\n" + json.dumps(marker) + "\n"
                    + path.read_text())
    other = path.with_name("rollout-00000000-0000-0000-0000-000000000000.jsonl")
    other.write_text('{"type":"session_meta","payload":{"cwd":"/work/api"}}\n')
    monkeypatch.setattr(UsageService, "READ_BYTES", 173)
    if exited:
        stopped_at = time.time() - UsageService.INTERVAL * 10
        SheepService.update_run(ctx.store, run.id, state="exited", ended_at=stopped_at)
    for step in range(100):
        if exited:
            now = stopped_at + UsageService.INTERVAL * (10 + step)
            monkeypatch.setattr(time, "time", lambda now=now: now)
            UsageService.collect_due(ctx)
        else:
            UsageService.collect(ctx, run)
        if UsageService.task_total(ctx, run.task_id).total_tokens == 185:
            break
    else:
        pytest.fail("session discovery/collection did not catch up")
    assert SheepService.run(ctx.store, run.id).usage_path == str(path)
    assert SheepService.run(ctx.store, run.id).session_id == run.session_id
    assert UsageService.task_total(ctx, run.task_id).total_tokens == 185
    assert json.loads(notification.read_text())["thread-id"] == path.stem[-36:]


def test_usage_codex_resume_resets_baseline_but_ignores_small_decreases(
    ctx: Ctx, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    run, path = _usage_run(ctx, tmp_path, monkeypatch, "codex")
    fixture = Path(__file__).parent / "fixtures/usage/codex-resumed.jsonl"
    records = fixture.read_text().splitlines()
    path.write_text("\n".join(records[:4]) + "\n")
    assert UsageService.collect(ctx, run)
    assert UsageService.task_total(ctx, run.task_id).total_tokens == 16972615 + 51770
    with path.open("a") as transcript:
        transcript.write("\n".join(records[4:]) + "\n")
    assert UsageService.collect(ctx, run)
    row, = UsageService.totals(ctx)
    assert tuple(row[field] for field in UsageService.TOKEN_FIELDS) == (1113463, 52270, 16309152, 0)
    assert row.total_tokens == 16972615 + 51770 + 450000 + 500
    assert UsageService.collect(ctx, run)
    assert UsageService.totals(ctx) == [row]


@pytest.mark.parametrize("runtime", ["claude", "codex"])
def test_usage_splits_one_models_tokens_by_event_utc_day(
    ctx: Ctx, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, runtime: str,
) -> None:
    run, path = _usage_run(ctx, tmp_path, monkeypatch, runtime)
    records = []
    if runtime == "codex":
        records.append({"type": "turn_context", "payload": {"model": "model"}})
    timestamps = ["2026-11-03T00:30:00+02:00", "2026-11-03T00:30:00Z"]
    for index, timestamp in enumerate(timestamps):
        if runtime == "claude":
            tokens = {"input_tokens": 80 if index == 0 else 40, "output_tokens": 10,
                      "cache_read_input_tokens": 20 if index == 0 else 10}
            record = {"type": "assistant", "timestamp": timestamp, "message": {
                "id": f"msg-{index}", "model": "model", "usage": tokens}}
        else:
            tokens = {"input_tokens": 100 if index == 0 else 150,
                      "output_tokens": 10 if index == 0 else 20,
                      "cached_input_tokens": 20 if index == 0 else 30}
            record = {"type": "event_msg", "timestamp": timestamp, "payload": {
                "type": "token_count", "info": {"total_token_usage": tokens}}}
        records.append(record)
    path.write_text("".join(json.dumps(record) + "\n" for record in records))
    UsageService.collect(ctx, run)
    rows = UsageService.totals(ctx, by="model,day")
    assert [(row.model, row.day, row.total_tokens) for row in rows] == [
        ("model", "2026-11-02", 110), ("model", "2026-11-03", 60)]
    monkeypatch.setattr(time, "time", lambda: 1793750400)  # Nov 4 UTC
    assert UsageService.totals(ctx, by="model,day", since="1d") == []
    with path.open("a") as transcript:
        transcript.write(json.dumps(records[-1]) + "\n")
    UsageService.collect(ctx, run)
    assert UsageService.totals(ctx, by="model,day") == rows


def test_usage_chunks_are_bounded_and_survive_utf8_splits(
    ctx: Ctx, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    run, path = _usage_run(ctx, tmp_path, monkeypatch, "claude")
    path.write_text('{"type":"user","text":"Çoban 🐑"}\n' + path.read_text())
    monkeypatch.setattr(UsageService, "READ_BYTES", 37)
    assert not UsageService.collect(ctx, run)
    assert json.loads(SheepService.run(ctx.store, run.id).usage_cursor)["offset"] == 37
    for _ in range(100):
        if UsageService.collect(ctx, run):
            break
    else:
        pytest.fail("collector did not catch up")
    assert UsageService.task_total(ctx, run.task_id).total_tokens == 58


@pytest.mark.parametrize("runtime", ["shell", "yaml-tool", "claude", "codex"])
def test_usage_missing_sources_are_unknown(
    ctx: Ctx, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, runtime: str,
) -> None:
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    task = TaskService.add_task(ctx.store, "api", "No transcript")
    run = SheepService.add_run(ctx.store, task.id, "gone-agent", "reviewer", runtime, "session")
    UsageService.collect(ctx, run)
    UsageService.collect(ctx, run)
    row, = UsageService.totals(ctx)
    assert row.runtime == runtime and row.runs == row.unknown_runs == 1
    assert row.total_tokens is None
    assert all(row[field] is None for field in UsageService.TOKEN_FIELDS)
    assert UsageService.label(row) == "unknown"


def test_usage_groups_filters_and_partial_totals(
    ctx: Ctx, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    run, _ = _usage_run(ctx, tmp_path, monkeypatch, "claude")
    UsageService.collect(ctx, run)
    unknown = SheepService.add_run(ctx.store, run.task_id, "reviewer", "reviewer", "shell", "other")
    UsageService.collect(ctx, unknown)
    assert UsageService.totals(ctx, by="agent")[0].agent == "dev"
    assert {r.role for r in UsageService.totals(ctx, by="role")} == {"worker", "reviewer"}
    row, = UsageService.totals(ctx, by="project", project="api", task_id=run.task_id)
    assert row.total_tokens == 58 and row.unknown_runs == 1 and row.runs == 2
    assert UsageService.label(row) == "58 + unknown (1 runs)"
    assert UsageService.totals(ctx, project="other") == []
    assert UsageService.totals(ctx, task_id=999) == []
    assert UsageService.totals(ctx, by="task")[0].task == f"T-{run.task_id}"
    # 2026-11-04 UTC: a one-day window includes only today's messages.
    monkeypatch.setattr(time, "time", lambda: 1793750400)
    rows = UsageService.totals(ctx, by="day", since="1d", project="api")
    known = [r for r in rows if r.total_tokens is not None]
    assert known == []
    known = [r for r in UsageService.totals(ctx, by="day", since="3d")
             if r.total_tokens is not None]
    assert [(r.day, r.total_tokens) for r in known] == [("2026-11-02", 40), ("2026-11-03", 18)]
    assert UsageService.totals(ctx, since="7d")
    with pytest.raises(ValueError, match="--by"):
        UsageService.totals(ctx, by="task_id; DROP TABLE usage")
    with pytest.raises(ValueError, match="duration"):
        UsageService.totals(ctx, since="yesterday")


def test_usage_stop_and_late_records_polling(
    ctx: Ctx, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    run, path = _usage_run(ctx, tmp_path, monkeypatch, "claude")
    SheepService.stop(ctx, run)
    assert SheepService.run(ctx.store, run.id).state == "exited"
    assert UsageService.task_total(ctx, run.task_id).total_tokens == 58
    with path.open("a") as transcript:
        transcript.write(json.dumps({"type": "assistant", "timestamp": "2026-11-04T00:00:00Z",
                                     "message": {"id": "late", "model": "claude-opus",
                                                 "usage": {"input_tokens": 1,
                                                           "output_tokens": 2}}}) + "\n")
    checked = SheepService.run(ctx.store, run.id).usage_checked_at
    monkeypatch.setattr(time, "time", lambda: checked + UsageService.INTERVAL - 1)
    UsageService.collect_due(ctx)
    assert UsageService.task_total(ctx, run.task_id).total_tokens == 58
    monkeypatch.setattr(time, "time", lambda: checked + UsageService.INTERVAL)
    UsageService.collect_due(ctx)
    assert UsageService.task_total(ctx, run.task_id).total_tokens == 61


def test_usage_finished_caught_up_run_is_not_polled_again(
    ctx: Ctx, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    run, _ = _usage_run(ctx, tmp_path, monkeypatch, "claude")
    SheepService.stop(ctx, run)
    checked = SheepService.run(ctx.store, run.id).usage_checked_at
    monkeypatch.setattr(time, "time", lambda: checked + UsageService.INTERVAL * 10)
    UsageService.collect_due(ctx)
    assert SheepService.run(ctx.store, run.id).usage_checked_at == checked
    assert UsageService.task_total(ctx, run.task_id).total_tokens == 58


@pytest.mark.parametrize("runtime", ["shell", "yaml-tool"])
def test_usage_does_not_poll_runtimes_without_a_source(
    ctx: Ctx, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, runtime: str,
) -> None:
    task = TaskService.add_task(ctx.store, "api", "Unknown usage")
    run = SheepService.add_run(ctx.store, task.id, "dev", "worker", runtime, "session")
    UsageService.collect(ctx, run)
    checked = SheepService.run(ctx.store, run.id).usage_checked_at
    monkeypatch.setattr(time, "time", lambda: checked + UsageService.INTERVAL)
    UsageService.collect_due(ctx)
    assert SheepService.run(ctx.store, run.id).usage_checked_at == checked
    assert UsageService.task_total(ctx, task.id).unknown_runs == 1


def test_usage_exited_backlog_drains_after_grace_then_stops_polling(
    ctx: Ctx, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    run, _ = _usage_run(ctx, tmp_path, monkeypatch, "claude")
    monkeypatch.setattr(UsageService, "READ_BYTES", 37)
    SheepService.stop(ctx, run)
    stopped_at = SheepService.run(ctx.store, run.id).ended_at
    for step in range(100):
        now = stopped_at + UsageService.INTERVAL * (10 + step)
        monkeypatch.setattr(time, "time", lambda now=now: now)
        UsageService.collect_due(ctx)
        if UsageService.task_total(ctx, run.task_id).total_tokens == 58:
            break
    else:
        pytest.fail("exited run did not drain its backlog")
    checked = SheepService.run(ctx.store, run.id).usage_checked_at
    monkeypatch.setattr(time, "time", lambda: checked + UsageService.INTERVAL)
    UsageService.collect_due(ctx)
    assert SheepService.run(ctx.store, run.id).usage_checked_at == checked


def test_usage_status_markdown_cli_and_mcp(
    ctx: Ctx, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from typer.testing import CliRunner

    from coban import mcp_server
    from coban.cli import app

    run, _ = _usage_run(ctx, tmp_path, monkeypatch, "claude")
    UsageService.collect(ctx, run)
    TaskService.update_task(ctx.store, run.task_id, summary="Finished")
    path = next((ctx.ws.tasks_dir / "api").glob(f"T-{run.task_id}-*.md"))
    assert "total_tokens: 58" in path.read_text()
    with monkeypatch.context() as patch:
        patch.setattr(subprocess, "run", lambda *a, **kw: subprocess.CompletedProcess(a, 1))
        assert asdict(ReportService.status(ctx))["tasks"][0]["usage"]["total_tokens"] == 58
    cli = CliRunner()
    result = cli.invoke(app, ["usage", "-p", "api", "--task", f"T-{run.task_id}",
                              "--by", "role", "--json"])
    assert result.exit_code == 0, result.output
    assert json.loads(result.output)["rows"][0]["total_tokens"] == 58
    monkeypatch.setattr(mcp_server, "_c", lambda: ctx)
    assert json.loads(mcp_server.usage(project="api", task=f"T-{run.task_id}",
                                     by="role")) == json.loads(result.output)
    assert cli.invoke(app, ["usage", "--by", "day"]).exit_code == 0


def test_usage_migrates_v3_without_losing_tasks_or_runs(tmp_path: Path) -> None:
    path = tmp_path / "v3.db"
    with sqlite3.connect(path) as db:
        for script in SCHEMA[:3]:
            db.executescript(script)
        db.execute("PRAGMA user_version=3")
        db.execute("INSERT INTO tasks (project,title,created_at,updated_at,effort)"
                   " VALUES ('api','Existing',1,1,'high')")
        db.execute("INSERT INTO runs (name,task_id,agent,role,runtime,session_id,"
                   "started_at,last_activity_at) VALUES ('dev-1',1,'dev','worker',"
                   "'claude','existing-session',1,1)")
    store = Store(path)
    assert store.one("PRAGMA user_version").user_version == len(SCHEMA)
    assert TaskService.task(store, 1).effort == "high"
    assert SheepService.run(store, 1).session_id == "existing-session"
    assert SheepService.run(store, 1).usage_cursor == "{}"
    assert store.q("SELECT * FROM usage") == []
    store.x("INSERT INTO usage (run_key,model,day,runtime,agent,role)"
            " VALUES ('run:1','unknown','2026-11-04','claude','dev','worker')")
    store.db.close()
    reopened = Store(path)
    assert len(reopened.q("SELECT * FROM usage")) == 1
    reopened.db.close()



def _record_usage(
    ctx: Ctx, key: str, day: str, tokens: int | None,
    runtime: str = "claude", model: str = "opus", role: str = "worker",
    task_id: int | None = 1, project: str = "api",
) -> None:
    ctx.store.x(
        "INSERT INTO usage (run_key,model,day,runtime,agent,role,task_id,project,"
        "input_tokens,output_tokens,cache_read_tokens,cache_write_tokens) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
        key, model, day, runtime, "dev", role, task_id, project,
        tokens, 0 if tokens is not None else None, 0 if tokens is not None else None,
        0 if tokens is not None else None,
    )


def test_usage_day_window_includes_today_and_six_previous_utc_days(
    ctx: Ctx, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(time, "time", lambda: datetime(2026, 11, 19, 17, tzinfo=UTC).timestamp())
    _record_usage(ctx, "excluded", "2026-11-12", 1000)
    _record_usage(ctx, "first", "2026-11-13", 10)
    _record_usage(ctx, "today", "2026-11-19", 20)
    rows = UsageService.totals(ctx, by="day", since="7d")
    assert [(row.day, row.total_tokens) for row in rows] == [("2026-11-13", 10), ("2026-11-19", 20)]
    report = UsageService.report(ctx, by="day", since="7d")
    assert report.rows == rows
    assert report.totals.total_tokens == 30


@pytest.mark.parametrize("by,expected", [
    ("week", [("2020-W53", 30), ("2021-W01", 30), ("2026-W53", 90)]),
    ("month", [("2020-12", 10), ("2021-01", 50), ("2026-12", 40), ("2027-01", 50)]),
])
def test_usage_iso_time_groups(ctx: Ctx, by: str, expected: list[tuple[str, int]]) -> None:
    for index, day in enumerate(["2020-12-31", "2021-01-01", "2021-01-04", "2026-12-31", "2027-01-01"]):
        _record_usage(ctx, str(index), day, (index + 1) * 10)
    report = UsageService.report(ctx, by=by)
    assert [(row[by], row.total_tokens) for row in report.rows] == expected
    assert [row.cumulative_total for row in report.rows] == [
        sum(total for _, total in expected[:index + 1]) for index in range(len(expected))
    ]
    assert report.totals.total_tokens == 150


def test_usage_cumulative_orders_time_before_other_groups_and_counts_distinct_runs(ctx: Ctx) -> None:
    _record_usage(ctx, "same-run", "2026-11-02", 10, runtime="codex")
    _record_usage(ctx, "same-run", "2026-11-03", 20, runtime="codex")
    _record_usage(ctx, "other", "2026-11-03", 30)
    _record_usage(ctx, "unknown", "2026-11-01", None)
    report = UsageService.report(ctx, by="runtime,day")
    assert [(row.day, row.runtime, row.cumulative_total) for row in report.rows] == [
        ("2026-11-01", "claude", None), ("2026-11-02", "codex", 10),
        ("2026-11-03", "claude", 40), ("2026-11-03", "codex", 60),
    ]
    assert report.totals.runs == 3 and report.totals.unknown_runs == 1
    assert UsageService.label(report.totals) == "60 + unknown (1 runs)"
    assert tuple(report.totals[field] for field in UsageService.TOKEN_FIELDS) == (60, 0, 0, 0)
    assert UsageService.report(ctx, runtime="missing").totals.total_tokens is None


@pytest.mark.parametrize("filters,expected", [
    ({"runtime": "codex"}, 20), ({"model": "opus"}, 40),
    ({"role": "reviewer"}, 30), ({"role": "coban"}, 40),
    ({"runtime": "claude", "model": "opus", "role": "worker", "project": "api", "task_id": 1}, 10),
    ({"runtime": "claude' OR 1=1 --"}, None),
    ({"model": "opus' OR 1=1 --"}, None), ({"role": "worker' OR 1=1 --"}, None),
])
def test_usage_exact_filters(ctx: Ctx, filters: dict[str, str | int], expected: int | None) -> None:
    _record_usage(ctx, "one", "2026-11-02", 10)
    _record_usage(ctx, "two", "2026-11-02", 20, runtime="codex", model="gpt")
    _record_usage(ctx, "three", "2026-11-02", 30, role="reviewer", task_id=2)
    _record_usage(ctx, "four", "2026-11-02", 40, role="coban", model="sonnet", task_id=None)
    report = UsageService.report(ctx, **filters)
    assert report.totals.total_tokens == expected


def test_usage_week_summary_bounds_top_five_and_filters(ctx: Ctx, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(time, "time", lambda: datetime(2027, 1, 6, tzinfo=UTC).timestamp())
    _record_usage(ctx, "before", "2026-12-27", 999)
    _record_usage(ctx, "after", "2027-01-04", 999)
    for task_id in range(1, 8):
        _record_usage(ctx, str(task_id), "2026-12-28", task_id * 10, task_id=task_id)
    _record_usage(ctx, "unknown", "2027-01-03", None, runtime="codex", role="reviewer")
    _record_usage(ctx, "shepherd", "2027-01-01", 5, role="coban", task_id=None)
    report = UsageService.report(ctx, since="7d", week=True)
    assert report.week == "2026-W53"
    assert report.totals.total_tokens == 285 and report.totals.unknown_runs == 1
    assert [(row.runtime, row.role) for row in report.rows] == [
        ("claude", "coban"), ("claude", "worker"), ("codex", "reviewer"),
    ]
    assert [row.task for row in report.top_tasks] == ["T-7", "T-6", "T-5", "T-4", "T-3"]
    filtered = UsageService.report(ctx, since="7d", week=True, runtime="codex", role="reviewer")
    assert filtered.totals.total_tokens is None and filtered.totals.unknown_runs == 1
    assert len(filtered.rows) == 1
    assert UsageService.report(ctx, week=True).week == "2027-W01"


def test_usage_empty_week_and_cli_mcp_parity(ctx: Ctx, monkeypatch: pytest.MonkeyPatch) -> None:
    from typer.testing import CliRunner

    from coban import mcp_server
    from coban.cli import app

    monkeypatch.setattr(time, "time", lambda: datetime(2026, 11, 11, tzinfo=UTC).timestamp())
    monkeypatch.setattr(mcp_server, "_c", lambda: ctx)
    cli = CliRunner()
    report = UsageService.report(ctx, week=True)
    assert report.week == "2026-W46" and report.rows == report.top_tasks == []
    assert report.totals.total_tokens is None and report.totals.unknown_runs == report.totals.runs == 0
    result = cli.invoke(app, ["usage", "--week"])
    assert result.exit_code == 0 and "none" in result.output and "unknown" in result.output
    _record_usage(ctx, "known", "2026-11-09", 42)
    _record_usage(ctx, "unknown", "2026-11-10", None)
    for week in (False, True):
        options = ["usage", "--json", "--by", "month,week,day", "--runtime", "claude",
                   "--model", "opus", "--role", "worker", "--project", "api", "--task", "T-1",
                   "--since", "7d"] + (["--week"] if week else [])
        result = cli.invoke(app, options)
        assert result.exit_code == 0, result.output
        assert json.loads(result.output) == json.loads(mcp_server.usage(
            by="month,week,day", runtime="claude", model="opus", role="worker", project="api",
            task="T-1", since="7d", week=week,
        ))
    result = cli.invoke(app, ["usage", "--by", "week"])
    assert result.exit_code == 0 and "Total" in result.output and "cumulative" in result.output
    result = cli.invoke(app, ["usage", "--week"])
    assert result.exit_code == 0 and "claude/worker: 42 + unknown" in result.output
    assert "T-1: 42 + unknown" in result.output


def test_usage_records_groups_and_filters_by_profile(
    ctx: Ctx, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from typer.testing import CliRunner

    from coban import mcp_server
    from coban.cli import app

    run, _ = _usage_run(ctx, tmp_path, monkeypatch, "claude")
    SheepService.update_run(ctx.store, run.id, profile="opus")
    assert UsageService.collect(ctx, SheepService.run(ctx.store, run.id))

    other_task = TaskService.add_task(ctx.store, "api", "Other profile")
    other_run = SheepService.add_run(ctx.store, other_task.id, "dev", "worker", "shell", "s2", profile="fast")
    UsageService.collect(ctx, other_run)

    grouped = UsageService.totals(ctx, by="profile")
    assert {(row.profile, row.total_tokens, row.unknown_runs) for row in grouped} == {
        ("opus", 58, 0),
        ("fast", None, 1),
    }

    cli = CliRunner()
    monkeypatch.setattr(mcp_server, "_c", lambda: ctx)
    result = cli.invoke(app, ["usage", "--by", "profile", "--profile", "opus", "--json"])
    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert payload["rows"][0]["profile"] == "opus" and payload["totals"]["total_tokens"] == 58
    assert payload == json.loads(mcp_server.usage(by="profile", profile="opus"))
    assert UsageService.report(ctx, profile="opus' OR 1=1 --").totals.total_tokens is None
