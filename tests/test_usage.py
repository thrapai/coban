"""Codex rollout discovery preserves launch markers and resumes verified threads."""

import json
import time
from pathlib import Path

import pytest

from coban.config import AgentDef
from coban.core.context import Ctx
from coban.core.sheep.service import SheepService
from coban.core.tasks.service import TaskService
from coban.core.usage.service import UsageService
from coban.runtimes.base import LaunchSpec
from coban.runtimes.codex import CodexRuntime
from coban.store import Rec

MARKER_ID = "a5883dce-59eb-4d5a-929e-e5c14c8c3f86"
THREAD_ID = "01a1a71b-a0d2-7622-bf08-c2214f16cf1d"
MISSING_ID = "01a1a71b-a53c-7ed1-8d39-7b43db3af7ec"
FIXTURE = Path(__file__).parent / "fixtures/usage-lookup/rollout.jsonl"


def _run(ctx: Ctx, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Rec, Path]:
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    task = TaskService.add_task(ctx.store, "api", "Find the run's rollout")
    run = SheepService.add_run(ctx.store, task.id, "dev", "worker", "codex", MARKER_ID)
    run = SheepService.update_run(ctx.store, run.id, started_at=1793804967)
    runtime_dir = ctx.ws.runtime_dir / run.name
    runtime_dir.mkdir()
    (runtime_dir / "codex-prompt.md").write_text(f"coban-run-session:{MARKER_ID}\n\nTask")
    _notify(runtime_dir, MISSING_ID)
    path = tmp_path / ".codex/sessions/2026/11/04" / f"rollout-test-{THREAD_ID}.jsonl"
    path.parent.mkdir(parents=True)
    path.write_text(FIXTURE.read_text())
    return run, path


def _notify(runtime_dir: Path, thread_id: str) -> None:
    (runtime_dir / "session.json").write_text(json.dumps({"thread-id": thread_id}))


def _resume_spec(runtime_dir: Path, workdir: Path) -> LaunchSpec:
    return LaunchSpec(
        run_name="dev-1", session_id=MARKER_ID, tmux_session="test", workdir=workdir,
        runtime_dir=runtime_dir, log_path=workdir / "log", agent=AgentDef(name="dev"),
        system_prompt="System", task_prompt="Task", env={}, coban_cmd="coban", resume=True,
    )


def test_codex_unchanged_notification_is_not_rewritten(
    ctx: Ctx, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    run, _ = _run(ctx, tmp_path, monkeypatch)
    assert UsageService.collect(ctx, run)
    notification = ctx.ws.runtime_dir / run.name / "session.json"
    before = notification.stat().st_mtime_ns
    assert UsageService.collect(ctx, run)
    assert notification.stat().st_mtime_ns == before


def test_codex_malformed_marker_uses_stored_id_and_logs_once(
    ctx: Ctx, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    run, path = _run(ctx, tmp_path, monkeypatch)
    (ctx.ws.runtime_dir / run.name / "codex-prompt.md").write_text(
        "coban-run-session:not-a-uuid\n")
    assert UsageService.collect(ctx, run)
    assert UsageService.collect(ctx, run)
    assert SheepService.run(ctx.store, run.id).usage_path == str(path)
    assert SheepService.run(ctx.store, run.id).session_id == MARKER_ID
    assert len([event for event in ctx.store.events() if event.kind == "usage.error"]) == 1


@pytest.mark.parametrize("notify_id", [MISSING_ID, THREAD_ID, "not-a-uuid", "*"])
def test_codex_lookup_keeps_marker_and_falls_back_from_missing_notify(
    ctx: Ctx, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, notify_id: str,
) -> None:
    """Only a notify backed by a rollout can bypass marker discovery."""
    run, path = _run(ctx, tmp_path, monkeypatch)
    _notify(ctx.ws.runtime_dir / run.name, notify_id)
    assert UsageService.collect(ctx, run)
    saved = SheepService.run(ctx.store, run.id)
    assert saved.session_id == MARKER_ID
    assert saved.usage_path == str(path)
    assert UsageService.task_total(ctx, run.task_id).total_tokens == 110
    assert UsageService.collect(ctx, saved)
    assert UsageService.task_total(ctx, run.task_id).total_tokens == 110


@pytest.mark.parametrize("cached_path", [False, True])
def test_codex_repairs_old_completed_runs_on_next_poll(
    ctx: Ctx, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cached_path: bool,
) -> None:
    """Legacy completed lookups are revisited even after the exit grace."""
    run, path = _run(ctx, tmp_path, monkeypatch)
    SheepService.update_run(ctx.store,
        run.id, session_id=THREAD_ID if cached_path else MISSING_ID,
        state="exited", ended_at=run.started_at,
        usage_path=str(path) if cached_path else None,
        usage_cursor=json.dumps({"search": {}, "complete": True}),
        usage_checked_at=0,
    )
    UsageService.collect_due(ctx)
    saved = SheepService.run(ctx.store, run.id)
    assert saved.session_id == MARKER_ID
    assert saved.usage_path == str(path)
    assert UsageService.task_total(ctx, run.task_id).total_tokens == 110
    checked = saved.usage_checked_at
    monkeypatch.setattr(time, "time", lambda: checked + UsageService.INTERVAL * 10)
    UsageService.collect_due(ctx)
    assert SheepService.run(ctx.store, run.id).usage_checked_at == checked


def test_codex_missing_prompt_skips_marker_repair(
    ctx: Ctx, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An absent launch prompt cannot supply a replacement marker."""
    run, path = _run(ctx, tmp_path, monkeypatch)
    (ctx.ws.runtime_dir / run.name / "codex-prompt.md").unlink()
    SheepService.update_run(ctx.store, run.id, session_id=MISSING_ID, usage_path=str(path))
    assert UsageService.collect(ctx, run)
    assert SheepService.run(ctx.store, run.id).session_id == MISSING_ID


@pytest.mark.parametrize("cached_path", [False, True])
def test_codex_respawn_resumes_found_rollout_despite_later_invalid_notify(
    ctx: Ctx, tmp_path: Path, project_repo: Path, monkeypatch: pytest.MonkeyPatch,
    cached_path: bool,
) -> None:
    """Respawns use the discovered thread while their prompt retains the marker."""
    run, _ = _run(ctx, tmp_path, monkeypatch)
    runtime_dir = ctx.ws.runtime_dir / run.name
    if cached_path:
        assert UsageService.collect(ctx, run)
        _notify(runtime_dir, MISSING_ID)
    assert UsageService.collect(ctx, run)
    spec = _resume_spec(runtime_dir, project_repo)
    runtime = CodexRuntime()
    runtime.prepare(spec)
    assert f" resume {THREAD_ID} " in runtime.command(spec)
    assert spec.session_id == MARKER_ID
    assert (runtime_dir / "codex-prompt.md").read_text().startswith(
        f"coban-run-session:{MARKER_ID}\n"
    )


@pytest.mark.parametrize("notify_id", [MISSING_ID, "invalid", "*"])
def test_codex_respawn_without_rollout_starts_fresh(
    ctx: Ctx, tmp_path: Path, project_repo: Path, monkeypatch: pytest.MonkeyPatch, notify_id: str,
) -> None:
    """A notification alone is not a resumable session."""
    run, path = _run(ctx, tmp_path, monkeypatch)
    path.unlink()
    runtime_dir = ctx.ws.runtime_dir / run.name
    _notify(runtime_dir, notify_id)
    assert not UsageService.collect(ctx, run)
    runtime = CodexRuntime()
    spec = _resume_spec(runtime_dir, project_repo)
    runtime.prepare(spec)
    assert " resume " not in runtime.command(spec)


@pytest.mark.parametrize("exited", [False, True])
def test_codex_marker_search_drains_all_candidates_before_completing(
    ctx: Ctx, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, exited: bool,
) -> None:
    """Exhausting a read budget cannot hide unsearched tails in earlier files."""
    run, path = _run(ctx, tmp_path, monkeypatch)
    path.write_text("x" * 600 + "\n" + path.read_text())
    other = path.with_name("rollout-z-00000000-0000-0000-0000-000000000000.jsonl")
    other.write_text("x" * 500 + "\n")
    monkeypatch.setattr(UsageService, "READ_BYTES", 173)
    if exited:
        SheepService.update_run(ctx.store, run.id, state="exited", ended_at=run.started_at)
    assert not UsageService.collect(ctx, run)
    for _ in range(40):
        if UsageService.collect(ctx, run):
            break
    else:
        pytest.fail("lookup did not finish")
    assert SheepService.run(ctx.store, run.id).usage_path == str(path)
    assert UsageService.task_total(ctx, run.task_id).total_tokens == 110


def test_codex_live_missing_session_stays_pending_until_finished(
    ctx: Ctx, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An exhaustive empty lookup is final only after the run exits."""
    run, path = _run(ctx, tmp_path, monkeypatch)
    path.unlink()
    assert not UsageService.collect(ctx, run)
    SheepService.update_run(ctx.store, run.id, state="exited", ended_at=run.started_at)
    assert UsageService.collect(ctx, run)
    assert SheepService.run(ctx.store, run.id).session_id == MARKER_ID


def test_codex_live_search_finds_later_appended_marker(
    ctx: Ctx, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An already searched file can gain the marker across a chunk boundary."""
    run, path = _run(ctx, tmp_path, monkeypatch)
    content = path.read_bytes()
    split = content.index(b"coban-run-session:") + 25
    path.write_bytes(content[:split])
    assert not UsageService.collect(ctx, run)
    with path.open("ab") as transcript:
        transcript.write(content[split:])
    assert UsageService.collect(ctx, run)
    assert SheepService.run(ctx.store, run.id).usage_path == str(path)
    assert UsageService.task_total(ctx, run.task_id).total_tokens == 110


def test_codex_exited_search_without_match_covers_all_files_then_stops(
    ctx: Ctx, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Finished runs stop polling only after all candidate tails were read."""
    run, path = _run(ctx, tmp_path, monkeypatch)
    path.write_text("x" * 600 + "\n")
    other = path.with_name("rollout-z-00000000-0000-0000-0000-000000000000.jsonl")
    other.write_text("x" * 500 + "\n")
    monkeypatch.setattr(UsageService, "READ_BYTES", 173)
    SheepService.update_run(ctx.store, run.id, state="exited", ended_at=run.started_at)
    for _ in range(40):
        if UsageService.collect(ctx, run):
            break
    else:
        pytest.fail("exhaustive search did not finish")
    saved = SheepService.run(ctx.store, run.id)
    cursor = json.loads(saved.usage_cursor)
    assert saved.usage_path is None
    assert all(cursor["search"][str(candidate)] == candidate.stat().st_size
               for candidate in (path, other))
    monkeypatch.setattr(time, "time", lambda: saved.usage_checked_at + UsageService.INTERVAL * 10)
    UsageService.collect_due(ctx)
    assert SheepService.run(ctx.store, run.id).usage_checked_at == saved.usage_checked_at
