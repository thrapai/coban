"""Hook services preserve ownership decisions, lifecycle state and fail-open results."""

import json
from pathlib import Path

import pytest
from typer.testing import CliRunner

from coban.cli import app
from coban.core.context import Ctx
from coban.core.dispatch.service import DispatchService
from coban.core.hooks.models import HookResult
from coban.core.hooks.service import HookService
from coban.core.inbox.service import InboxService
from coban.core.outbox.service import OUTBOX_ENV, OutboxService
from coban.core.sheep.service import SheepService
from coban.core.tasks.service import TaskService
from tests.conftest import write_agent


@pytest.fixture
def worker(ctx: Ctx, monkeypatch: pytest.MonkeyPatch) -> int:
    write_agent(ctx.ws.root, "dev", "true", owns=["src/**"])
    task = TaskService.create(ctx, "api", "Code", agent="dev")
    TaskService.update_task(ctx.store, task.id, worktree=str(ctx.ws.worktrees_dir / "api/T-1"))
    DispatchService.add_claims(ctx.store, task.id, "api", ["src/**"])
    run = SheepService.add_run(ctx.store, task.id, "dev", "worker", "claude", "sid")
    monkeypatch.setenv("COBAN_RUN", run.name)
    return run.id


def test_outbox_claude_hooks_check_local_claims_and_apply_host_lifecycle(
    ctx: Ctx, worker: int, monkeypatch: pytest.MonkeyPatch,
) -> None:
    run = SheepService.run(ctx.store, worker)
    task = TaskService.task(ctx.store, run.task_id)
    Path(task.worktree).mkdir(parents=True)
    registration = OutboxService.register(ctx.store, worker)
    other = TaskService.add_task(ctx.store, "api", "Docs")
    DispatchService.add_claims(ctx.store, other.id, "api", ["docs/**"])
    HookService.stage_claims(ctx, registration)
    monkeypatch.setenv(OUTBOX_ENV, str(registration.path))
    monkeypatch.setenv("COBAN_WORKSPACE", "/missing")
    cli = CliRunner()
    assert cli.invoke(app, ["hook", "claude-busy"]).exit_code == 0
    edit = cli.invoke(app, ["hook", "claude-pre-tool"], input='{"tool_input":{"file_path":"lib/new.py"}}')
    assert edit.exit_code == 0, edit.output
    denied = cli.invoke(app, ["hook", "claude-pre-tool"], input='{"tool_input":{"file_path":"docs/a.md"}}')
    assert denied.exit_code == 2 and "owned by T-" in denied.output
    assert cli.invoke(app, ["hook", "claude-stop"]).exit_code == 0
    assert SheepService.run(ctx.store, worker).state == "starting"
    assert "lib/new.py" not in DispatchService.task_claims(ctx.store, task.id)
    OutboxService.drain(ctx)
    assert "lib/new.py" in DispatchService.task_claims(ctx.store, task.id)
    run = SheepService.run(ctx.store, worker)
    assert run.state == "idle" and run.prompted_at


@pytest.mark.parametrize("field", ["file_path", "notebook_path"])
def test_ownership_allow_claim_deny_and_outside(ctx: Ctx, worker: int, field: str) -> None:
    task = TaskService.task(ctx.store, SheepService.run(ctx.store, worker).task_id)
    other = TaskService.add_task(ctx.store, "api", "Docs")
    DispatchService.add_claims(ctx.store, other.id, "api", ["docs/**"])

    def call(path: str) -> HookResult:
        return HookService.claude_pre_tool(ctx, {"tool_input": {field: path}})

    assert call(str(Path(task.worktree) / "src/app.py")) == HookResult()
    denied = call("docs/guide.md")
    assert denied == HookResult(2, (
        "Çoban: you can't edit docs/guide.md: docs/guide.md is owned by T-2. "
        'T-2 is working on it. If you really need it, run `coban ask "I need to change '
        'docs/guide.md because ..."` and wait.'
    ))
    assert call("lib/new.py") == HookResult()
    assert "lib/new.py" in DispatchService.task_claims(ctx.store, task.id)
    assert call("/tmp/scratch.txt") == HookResult()
    events = [e for e in ctx.store.events() if e.kind.startswith("claim.")]
    assert [(e.kind, json.loads(e.data)) for e in events] == [
        ("claim.auto", {"path": "lib/new.py"}),
        ("claim.denied", {"path": "docs/guide.md", "owner": other.id}),
    ]
    assert all(e.task_id == task.id and e.run_id == worker for e in events)
    assert SheepService.run(ctx.store, worker).state == "working"


def test_strict_ownership_denies_unclaimed_file(ctx: Ctx, worker: int) -> None:
    ctx.ws.edit_config(lambda cfg: cfg.update(ownership="strict"))
    result = HookService.claude_pre_tool(ctx, {"tool_input": {"file_path": "new.py"}})
    assert result == HookResult(2, (
        "Çoban: you can't edit new.py: new.py is outside this task's claims. "
        'If you really need it, run `coban ask "I need to change new.py because ..."` and wait.'
    ))


def test_reviewer_refuses_edits_even_outside_worktree(ctx: Ctx, worker: int) -> None:
    SheepService.update_run(ctx.store, worker, role="reviewer")
    assert HookService.claude_pre_tool(ctx, {"tool_input": {"file_path": "/tmp/file"}}) == (
        HookResult(2, "Reviewers don't edit files. Give your verdict with `coban review ...`.")
    )
    assert HookService.claude_pre_tool(ctx, {}) == HookResult()


def test_no_current_run_allows_tools_and_state_hooks(ctx: Ctx) -> None:
    assert HookService.claude_pre_tool(ctx, {"tool_input": {"file_path": "file"}}) == HookResult()
    assert HookService.sheep_idle(ctx) == HookResult()
    assert HookService.sheep_busy(ctx) == HookResult()


@pytest.mark.parametrize("state", ["starting", "working", "idle", "exited"])
def test_idle_and_busy_transitions(ctx: Ctx, worker: int, state: str) -> None:
    SheepService.update_run(ctx.store, worker, state=state)
    assert HookService.sheep_idle(ctx) == HookResult()
    assert SheepService.run(ctx.store, worker).state == ("exited" if state == "exited" else "idle")
    assert HookService.sheep_busy(ctx) == HookResult()
    run = SheepService.run(ctx.store, worker)
    assert run.state == ("exited" if state == "exited" else "working")
    assert (run.prompted_at is None) == (state == "exited")
    HookService.sheep_busy(ctx)
    assert SheepService.run(ctx.store, worker).prompted_at == run.prompted_at


@pytest.mark.parametrize("state", ["starting", "working"])
def test_busy_preserves_nonidle_state(ctx: Ctx, worker: int, state: str) -> None:
    SheepService.update_run(ctx.store, worker, state=state)
    HookService.sheep_busy(ctx)
    assert SheepService.run(ctx.store, worker).state == state
    assert SheepService.run(ctx.store, worker).prompted_at is not None


@pytest.mark.parametrize("event", ["agent-turn-complete", "other", None])
def test_codex_notify_filters_events(ctx: Ctx, worker: int, event: str | None) -> None:
    SheepService.update_run(ctx.store, worker, state="working")
    assert HookService.handle("codex-notify", json.dumps({"type": event})) == HookResult()
    assert SheepService.run(ctx.store, worker).state == (
        "idle" if event == "agent-turn-complete" else "working"
    )


def test_coban_busy_output_and_idle(ctx: Ctx) -> None:
    InboxService.add_inbox(ctx.store, "bark", "review approved")
    result = HookService.coban_busy(ctx)
    assert result.exit_code == 0 and result.stderr is None
    assert result.stdout["hookSpecificOutput"]["hookEventName"] == "UserPromptSubmit"
    assert "review approved" in result.stdout["hookSpecificOutput"]["additionalContext"]
    assert ctx.store.get("coban.state") == "busy"
    assert HookService.coban_busy(ctx) == HookResult()
    assert HookService.coban_idle(ctx) == HookResult()
    assert ctx.store.get("coban.state") == "idle"


def test_fail_open_returns_error_without_streams() -> None:
    def fail() -> HookResult:
        raise RuntimeError("unavailable")

    assert HookService.safe(fail) == HookResult(stderr="coban hook error (ignored): unavailable")


@pytest.mark.parametrize("name", ["coban-busy", "coban-stop"])
def test_coban_hook_tracks_sessions_from_stdin(ctx: Ctx, name: str) -> None:
    from typer.testing import CliRunner

    from coban.cli import app

    ctx.store.put("coban.session_id", "morning")
    ctx.store.put("coban.started_at", "123")
    payload = json.dumps({"session_id": "afternoon", "transcript_path": "/custom/afternoon.jsonl"})
    for _ in range(2):
        result = CliRunner().invoke(app, ["hook", name], input=payload)
        assert result.exit_code == 0, result.output
    assert ctx.store.get("coban.session_id") == "afternoon"
    assert json.loads(ctx.store.get("coban.session_ids")) == ["morning", "afternoon"]
    assert ctx.store.get("coban.started_at") == "123"
    progress = json.loads(ctx.store.get("usage.coban.afternoon"))
    assert progress["usage_path"] == "/custom/afternoon.jsonl"


@pytest.mark.parametrize("payload", ["", "{}", "null", "[]", "broken", '{"session_id": 12}',
                                     '{"transcript_path": "/other"}'])
def test_coban_hook_bad_or_missing_payload_keeps_session(ctx: Ctx, payload: str) -> None:
    ctx.store.put("coban.session_id", "morning")
    assert HookService.safe(lambda: HookService.handle("coban-busy", payload)).exit_code == 0
    assert ctx.store.get("coban.session_id") == "morning"
    assert ctx.store.get("coban.session_ids") is None


@pytest.mark.parametrize("name", ["claude-busy", "claude-stop", "coban-busy", "coban-stop"])
def test_sheep_hook_cannot_switch_coban_session(ctx: Ctx, worker: int, name: str) -> None:
    ctx.store.put("coban.session_id", "morning")
    HookService.handle(name, json.dumps({"session_id": "sheep", "transcript_path": "/sheep"}))
    assert ctx.store.get("coban.session_id") == "morning"
    assert ctx.store.get("coban.session_ids") is None
