"""Tests for sheep."""

from pathlib import Path

import pytest

from coban import tmux
from coban.config import (
    AgentDef,
)
from coban.core.context import Ctx
from coban.core.outbox.models import OutboxResult
from coban.core.outbox.service import OutboxService
from coban.core.outbox.types import OutboxAction
from coban.core.sheep.service import SheepService
from coban.core.tasks.service import TaskService
from coban.runtimes.base import LaunchSpec, TmuxRuntime
from coban.store import Rec
from tests.conftest import write_agent
from tests.helpers import _approved_merge_task


@pytest.mark.parametrize(("role", "runtime_line", "model_line", "override", "runtime", "model"), [
    ("worker", "", "models: {codex: worker-model}", None, "codex", "worker-model"),
    ("worker", "runtime: shell", "models: {shell: shell-model}", None, "shell", "shell-model"),
    ("worker", "runtime: shell", "models: {shell: shell-model}", "codex", "codex", "workspace-model"),
    ("worker", "runtime: shell", "models: {codex: alternate-model}", "codex", "codex", "alternate-model"),
    ("worker", "runtime: shell", "model: shell-model", None, "shell", "shell-model"),
    ("worker", "runtime: shell", "model: shell-model", "codex", "codex", "workspace-model"),
    ("worker", "runtime: codex", "", "shell", "shell", None),
    ("reviewer", "", "models: {claude: review-model}", None, "claude", "review-model"),
    ("reviewer", "", "models: {claude: review-model}", "codex", "codex", "workspace-model"),
])
def test_launch_selects_model_for_the_run_runtime(
    ctx: Ctx, project_repo: Path, monkeypatch: pytest.MonkeyPatch,
    role: str, runtime_line: str, model_line: str, override: str | None, runtime: str, model: str | None,
) -> None:
    ctx.ws.edit_config(lambda config: config.update(models={"codex": "workspace-model"}))
    (ctx.ws.root / "agents" / "dev.md").write_text(f"---\nrole: {role}\n{runtime_line}\n{model_line}\n---\n")
    task = TaskService.create(ctx, "api", "Choose a runtime", agent="dev", runtime=override)
    task = TaskService.update_task(ctx.store, task.id, worktree=str(project_repo))
    launched: list[tuple[str, str | None]] = []

    def start(adapter: TmuxRuntime, spec: LaunchSpec) -> str:
        launched.append((adapter.name, spec.agent.model))
        return "s:w"

    monkeypatch.setattr(tmux, "ensure_session", lambda *args: None)
    monkeypatch.setattr(TmuxRuntime, "start", start)
    run = SheepService.start(ctx, task, "dev", role, "Do it")

    assert run.runtime == runtime
    assert launched == [(runtime, model)]


@pytest.mark.parametrize("operation", ["stop", "cancel", "retry"])
def test_host_lifecycle_drains_requests_written_as_the_process_exits(
    ctx: Ctx, project_repo: Path, monkeypatch: pytest.MonkeyPatch, operation: str,
) -> None:
    task = _approved_merge_task(ctx, project_repo)
    TaskService.set_status(ctx.store, task.id, "running", force=True)
    run = SheepService.add_run(ctx.store, task.id, "dev", "worker", "shell", "session")
    run = SheepService.update_run(ctx.store, run.id, state="working", target="s:w")
    registration = OutboxService.register(ctx.store, run.id)
    request_ids: list[str] = []

    def stop_runtime(runtime: TmuxRuntime, target: str) -> None:
        if not request_ids:
            request_ids.append(OutboxService.enqueue(
                registration.path, OutboxAction.MEMORY_ADD, text="Remember the exit.", scope="shared",
            ))

    monkeypatch.setattr(TmuxRuntime, "stop", stop_runtime)
    if operation == "stop":
        SheepService.stop(ctx, run)
    elif operation == "cancel":
        TaskService.cancel(ctx, task.id)
    else:
        TaskService.retry(ctx, task.id)

    request_id, = request_ids
    result = OutboxResult.model_validate_json(OutboxService.receipt(ctx.store, run.id, request_id) or "")
    assert result.accepted
    assert SheepService.run(ctx.store, run.id).state == "exited"
    note, = (ctx.ws.memory_dir / "shared").glob("*.md")
    assert "Remember the exit." in note.read_text()
    if operation == "cancel":
        assert not registration.worktree.exists()


@pytest.mark.parametrize("error_type", [FileNotFoundError, PermissionError, tmux.TmuxError])
def test_start_defers_transport_failure_and_launch_reuses_run(
    ctx: Ctx, monkeypatch: pytest.MonkeyPatch, error_type: type[Exception],
) -> None:
    write_agent(ctx.ws.root, "dev", "true")
    task = TaskService.create(ctx, "api", "Deferred launch", agent="dev")
    task = TaskService.update_task(ctx.store, task.id, worktree=str(ctx.ws.root))
    instruction = "  preserve this instruction\n"

    def unavailable(self: TmuxRuntime, spec: LaunchSpec) -> str:
        raise error_type("runtime unavailable")

    monkeypatch.setattr(tmux, "ensure_session", lambda *args: None)
    monkeypatch.setattr(TmuxRuntime, "start", unavailable)
    run = SheepService.start(ctx, task, "dev", "worker", instruction)
    assert run.state == "starting" and run.target is None
    assert any(event.kind == "run.launch_deferred" for event in ctx.store.events())
    captured: list[LaunchSpec] = []

    def available(self: TmuxRuntime, spec: LaunchSpec) -> str:
        captured.append(spec)
        return "s:w"

    monkeypatch.setattr(TmuxRuntime, "start", available)
    launched = SheepService.launch(ctx, run)
    assert launched.id == run.id and launched.session_id == run.session_id
    assert launched.state == "working" and launched.target == "s:w"
    assert captured[0].task_prompt == instruction
    assert [live.id for live in SheepService.live_runs(ctx.store, task.id)] == [run.id]


@pytest.mark.parametrize("error_type", [TypeError, ValueError, RuntimeError])
def test_start_surfaces_programming_failure_to_bubi(
    ctx: Ctx, monkeypatch: pytest.MonkeyPatch, error_type: type[Exception],
) -> None:
    from coban.core.bubi import BubiService

    write_agent(ctx.ws.root, "dev", "true")
    task = TaskService.create(ctx, "api", "Broken launch", agent="dev")
    task = TaskService.set_status(ctx.store, task.id, "running", force=True,
                                  worktree=str(ctx.ws.root))

    def broken(self: TmuxRuntime, spec: LaunchSpec) -> str:
        raise error_type("broken runtime")

    monkeypatch.setattr(tmux, "ensure_session", lambda *args: None)
    monkeypatch.setattr(TmuxRuntime, "start", broken)
    with pytest.raises(error_type, match="broken runtime"):
        SheepService.start(ctx, task, "dev", "worker", "Do it")
    assert not any(event.kind == "run.launch_deferred" for event in ctx.store.events())
    run, = SheepService.live_runs(ctx.store, task.id)
    assert any(run.name in line and "broken runtime" in line for line in BubiService.run_pass(ctx))


def test_claude_worker_launches_with_the_host_commit_workflow(
    ctx: Ctx, project_repo: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    (ctx.ws.root / "agents/dev.md").write_text("---\nruntime: claude\n---\n")
    task = _approved_merge_task(ctx, project_repo)
    task = TaskService.set_status(ctx.store, task.id, "running", force=True)
    monkeypatch.setattr(tmux, "ensure_session", lambda *args: None)
    monkeypatch.setattr(tmux, "new_window", lambda *args, **kwargs: "s:w")
    monkeypatch.setattr("shutil.which", lambda *args, **kwargs: "/bin/true")

    run = SheepService.start(ctx, task, "dev", "worker", "Do it")

    assert run.state == "working" and run.target == "s:w"
    registration, = OutboxService.registrations(ctx.store)
    assert registration.run_id == run.id and registration.role == "worker"
    assert (registration.path / ".claims.json").is_file()
    runtime_dir = ctx.ws.runtime_dir / run.name
    assert "Do not stage or commit." in (runtime_dir / "system.md").read_text()
    assert "--add-dir" not in (runtime_dir / "launch.sh").read_text()


def test_respawn_keeps_legacy_transport(
    ctx: Ctx, project_repo: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    agent = ctx.ws.root / "agents/dev.md"
    agent.write_text("---\nruntime: codex\n---\n")
    task = TaskService.create(ctx, "api", "Continue existing run", agent="dev")
    TaskService.set_status(ctx.store, task.id, "running", force=True, worktree=str(project_repo))
    run = SheepService.add_run(ctx.store, task.id, "dev", "worker", "codex", "session")
    run = SheepService.update_run(ctx.store, run.id, state="working", target="s:w")
    host = ctx.ws.runtime_dir / run.name
    host.mkdir()
    (host / "source-prompt.md").write_text("Continue")
    captured: list[LaunchSpec] = []

    def start_runtime(self: TmuxRuntime, spec: LaunchSpec) -> str:
        captured.append(spec)
        return "s:new"

    monkeypatch.setattr(tmux, "ensure_session", lambda *args: None)
    monkeypatch.setattr(TmuxRuntime, "start", start_runtime)
    SheepService.respawn(ctx, run)

    spec, = captured
    assert not spec.worktree_only
    assert "COBAN_OUTBOX" not in spec.env
    assert ctx.ws.state_dir in spec.writable_dirs


@pytest.mark.parametrize("role,override,default,reviewed_by,missing,expected", [
    ("worker", "high", "medium", "custom", False, "high"),
    ("reviewer", "low", "high", "custom", False, "low"),
    ("worker", None, "medium", None, False, "medium"),
    ("reviewer", None, None, None, False, None),
    ("worker", "high", None, None, True, "high"),
    ("reviewer", None, None, None, True, None),
])
def test_effective_effort_and_reviewer(
    ctx: Ctx, role: str, override: str | None, default: str | None,
    reviewed_by: str | None, missing: bool, expected: str | None,
) -> None:
    worker = None if missing else AgentDef(name="dev", effort=default, reviewed_by=reviewed_by)
    task = Rec(effort=override if role == "worker" else "medium",
               review_effort=override if role == "reviewer" else "medium")
    assert TaskService.effective_effort(task, worker, role) == expected
    assert TaskService.resolve_reviewer(worker, ctx.cfg.review) == (reviewed_by or "reviewer")


@pytest.mark.parametrize("role", ["worker", "reviewer"])
@pytest.mark.parametrize("task_effort,agent_effort,expected", [
    ("high", "medium", "high"),
    ("low", None, "low"),
    (None, "medium", "medium"),
    (None, None, None),
])
def test_sheep_effort_fallback(ctx: Ctx, monkeypatch: pytest.MonkeyPatch,
                             role: str, task_effort: str | None,
                             agent_effort: str | None, expected: str | None) -> None:
    extra = f"effort: {agent_effort}\n" if agent_effort else ""
    write_agent(ctx.ws.root, "dev", "true", extra=extra if role == "worker" else "effort: high\n")
    write_agent(ctx.ws.root, "reviewer", "true", role="reviewer",
                extra=extra if role == "reviewer" else "effort: high\n")
    field = "effort" if role == "worker" else "review_effort"
    other = "review_effort" if role == "worker" else "effort"
    task = TaskService.create(ctx, "api", "Task", agent="dev", **{field: task_effort, other: "low"})
    task = TaskService.update_task(ctx.store, task.id,
                                  worktree=str(ctx.ws.project_path(ctx.cfg.project("api"))))
    captured: list[LaunchSpec] = []

    def start_runtime(self: TmuxRuntime, spec: LaunchSpec) -> str:
        captured.append(spec)
        return "s:w"

    monkeypatch.setattr(TmuxRuntime, "start", start_runtime)
    monkeypatch.setattr("coban.tmux.ensure_session", lambda *args: None)
    agent = "dev" if role == "worker" else "reviewer"
    run = SheepService.start(ctx, task, agent, role, "Do it")
    assert run.state == "working"
    assert captured[0].effort == expected
    assert captured[0].writable_dirs == [
        ctx.ws.state_dir, ctx.ws.tasks_dir, ctx.ws.memory_dir, ctx.ws.root / "skills",
    ]


@pytest.mark.parametrize("frontend", ["cli", "mcp"])
@pytest.mark.parametrize("status", ["running", "changes_requested", "in_review", "approved"])
def test_stop_blocks_only_after_last_live_run(
    ctx: Ctx, frontend: str, status: str,
) -> None:
    from typer.testing import CliRunner

    from coban import mcp_server
    from coban.cli import app

    task = TaskService.add_task(ctx.store, "api", "Task")
    TaskService.set_status(ctx.store, task.id, status, force=True)
    first = SheepService.add_run(ctx.store, task.id, "dev", "worker", "shell", "first")
    last = SheepService.add_run(ctx.store, task.id, "dev", "worker", "shell", "last")
    final_status = "approved" if status == "approved" else "blocked"
    for run, expected in ((first, status), (last, final_status)):
        if frontend == "cli":
            result = CliRunner().invoke(app, ["stop", run.name])
            assert result.exit_code == 0, result.output
            output = result.output
        else:
            output = mcp_server.stop_sheep(run.name)
        assert SheepService.run(ctx.store, run.id).state == "exited"
        assert TaskService.task(ctx.store, task.id).status == expected
        assert f"T-{task.id} is {expected}" in output


def test_launch_resolves_profiles_snapshots_run_and_avoids_reviewer_spillover(
    ctx: Ctx, project_repo: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    ctx.ws.edit_config(lambda config: config.update(
        profiles={
            "codex": {"runtime": "codex", "model": "gpt-6.2-sol", "effort": "medium",
                      "efforts": ["low", "medium", "high", "xhigh"]},
            "neon": {"runtime": "agy", "model": "gemini-4-neon", "efforts": []},
            "opus": {"runtime": "claude", "model": "claude-opus-5-5", "effort": "high",
                     "efforts": ["medium", "high", "max"], "remote_control": True},
            "fast": {"runtime": "claude", "model": "claude-sonnet-5", "effort": "low",
                     "efforts": ["low", "medium"]},
        },
        defaults={"worker": "codex", "qa": "neon", "reviewer": "opus"},
    ))
    (ctx.ws.root / "agents/dev.md").write_text("---\nrole: worker\n---\nWork\n")
    (ctx.ws.root / "agents/qa.md").write_text("---\nrole: qa\n---\nVerify\n")
    (ctx.ws.root / "agents/docs.md").write_text("---\nrole: worker\nprofile: fast\n---\nDocs\n")
    (ctx.ws.root / "agents/reviewer.md").write_text("---\nrole: reviewer\n---\nReview\n")

    specs: list[LaunchSpec] = []

    def start(adapter: TmuxRuntime, spec: LaunchSpec) -> str:
        specs.append(spec)
        return f"s:{spec.run_name}"

    monkeypatch.setattr(tmux, "ensure_session", lambda *args: None)
    monkeypatch.setattr(TmuxRuntime, "start", start)

    qa_task = TaskService.create(ctx, "api", "QA run", agent="qa")
    qa_task = TaskService.update_task(ctx.store, qa_task.id, worktree=str(project_repo))
    qa_run = SheepService.start(ctx, qa_task, "qa", "worker", "Verify")
    assert (qa_run.role, qa_run.profile, qa_run.runtime) == ("worker", "neon", "agy")
    assert specs[-1].profile is not None and specs[-1].profile.model == "gemini-4-neon"
    assert specs[-1].effort is None

    docs_task = TaskService.create(ctx, "api", "Docs run", agent="docs")
    docs_task = TaskService.update_task(ctx.store, docs_task.id, worktree=str(project_repo))
    docs_run = SheepService.start(ctx, docs_task, "docs", "worker", "Write")
    assert (docs_run.profile, docs_run.runtime) == ("fast", "claude")
    assert (specs[-1].profile.model if specs[-1].profile else None, specs[-1].effort) == ("claude-sonnet-5", "low")

    # task.profile overrides worker without spilling over to the reviewer.
    task = TaskService.create(ctx, "api", "Split profile", agent="dev", profile="fast")
    task = TaskService.update_task(ctx.store, task.id, worktree=str(project_repo))
    worker_run = SheepService.start(ctx, task, "dev", "worker", "Work")
    reviewer_run = SheepService.start(ctx, task, "reviewer", "reviewer", "Review")
    assert (worker_run.profile, worker_run.runtime) == ("fast", "claude")
    assert (reviewer_run.profile, reviewer_run.runtime) == ("opus", "claude")
    assert specs[-1].profile is not None and specs[-1].profile.model == "claude-opus-5-5"
    assert specs[-1].effort == "high" and specs[-1].remote_control is True

    # Editing defaults or removing a profile after launch does not change the snapshotted run.
    ctx.ws.edit_config(lambda config: config["defaults"].update(reviewer="fast"))
    SheepService.respawn(ctx, reviewer_run)
    assert SheepService.run(ctx.store, reviewer_run.id).profile == "opus"
    assert specs[-1].profile is not None and specs[-1].profile.model == "claude-opus-5-5"

    ctx.ws.edit_config(lambda config: config["profiles"].pop("opus"))
    SheepService.respawn(ctx, reviewer_run)
    assert SheepService.run(ctx.store, reviewer_run.id).profile == "opus"
    assert specs[-1].profile is not None and specs[-1].profile.runtime == "claude" and specs[-1].profile.model is None


def test_legacy_task_runtime_dispatches_and_reviews_without_profile(
    ctx: Ctx, project_repo: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from coban.core.dispatch.service import DispatchService
    from coban.core.review.service import ReviewService

    write_agent(ctx.ws.root, "dev", "true")
    write_agent(ctx.ws.root, "reviewer", "true", role="reviewer")
    task = TaskService.create(
        ctx, "api", "Legacy task", agent="dev", runtime="codex", review_runtime="claude", status="todo",
    )
    assert (task.profile, task.review_profile, task.runtime, task.review_runtime) == (None, None, "codex", "claude")
    launched: list[tuple[str, str, str | None]] = []

    def start(adapter: TmuxRuntime, spec: LaunchSpec) -> str:
        launched.append((spec.role, adapter.name, spec.profile.runtime if spec.profile else None))
        return f"s:{spec.run_name}"

    monkeypatch.setattr(tmux, "ensure_session", lambda *args: None)
    monkeypatch.setattr(TmuxRuntime, "start", start)
    monkeypatch.setattr(TmuxRuntime, "stop", lambda *args: None)

    DispatchService.dispatch(ctx, only=task.id)
    worker, = SheepService.live_runs(ctx.store, task.id, role="worker")
    assert (worker.runtime, worker.profile) == ("codex", None)

    TaskService.set_status(ctx.store, task.id, "in_review", force=True)
    ReviewService.start_review(ctx, TaskService.task(ctx.store, task.id))
    reviewer, = SheepService.live_runs(ctx.store, task.id, role="reviewer")
    assert (reviewer.runtime, reviewer.profile) == ("claude", None)
    assert launched == [("worker", "codex", "codex"), ("reviewer", "claude", "claude")]
