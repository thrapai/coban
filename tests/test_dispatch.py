"""Tests for dispatch."""

import json
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict
from pathlib import Path
from threading import Event
from typing import Any

import pytest

from coban.core.bubi import BubiService
from coban.core.context import Ctx
from coban.core.dispatch.service import DispatchService
from coban.core.inbox.service import InboxService
from coban.core.report.service import ReportService
from coban.core.review.service import ReviewService
from coban.core.sheep.service import SheepService
from coban.core.tasks.service import TaskService
from coban.runtimes.base import LaunchSpec, TmuxRuntime
from coban.store import Rec, StateError
from tests.conftest import git, write_agent


@pytest.mark.parametrize("failure", [None, "exit", "timeout"])
def test_setup_runs_before_worker_and_not_on_retry(
    ctx: Ctx, monkeypatch: pytest.MonkeyPatch, failure: str | None,
) -> None:
    write_agent(ctx.ws.root, "dev", "true")
    commands = ['printf "%s\\n" "$SETUP_TEST_VALUE" >> prepared.txt']
    if failure == "exit":
        commands.insert(0, "echo setup-error >&2; exit 1")
    elif failure == "timeout":
        commands.insert(0, "sleep 2")
    ctx.ws.edit_config(lambda config: config["projects"][0].update(setup=commands))
    ctx.ws.edit_config(lambda config: config["review"].update(check_timeout="1s"))
    monkeypatch.setenv("SETUP_TEST_VALUE", "ready")
    launches: list[LaunchSpec] = []

    def start_runtime(self: TmuxRuntime, spec: LaunchSpec) -> str:
        assert (spec.workdir / "prepared.txt").read_text() == "ready\n"
        launches.append(spec)
        return "s:worker"

    monkeypatch.setattr("coban.tmux.ensure_session", lambda *args: None)
    monkeypatch.setattr(TmuxRuntime, "start", start_runtime)
    monkeypatch.setattr(TmuxRuntime, "stop", lambda *args: None)
    task = TaskService.create(ctx, "api", "Prepare", agent="dev")
    assert DispatchService.dispatch(ctx, task.id)[-1].endswith("started")
    assert TaskService.task(ctx.store, task.id).status == "running"
    events = [event for event in ctx.store.events(task_id=task.id)
              if event.kind == "dispatch.setup"]
    results = [json.loads(event.data) for event in reversed(events)]
    assert [result["command"] for result in results] == commands
    assert results[-1]["passed"] is True
    if failure:
        assert results[0]["passed"] is False
        expected = "setup-error" if failure == "exit" else "timed out after 1s"
        assert expected in results[0]["output"]
        assert "Project setup failed" in launches[0].task_prompt
        assert commands[0] in launches[0].task_prompt
    else:
        assert "Project setup failed" not in launches[0].task_prompt

    TaskService.set_status(ctx.store, task.id, "failed")
    TaskService.retry(ctx, task.id)
    assert DispatchService.dispatch(ctx, task.id)[-1].endswith("started")
    assert len(launches) == 2
    assert [event for event in ctx.store.events(task_id=task.id)
            if event.kind == "dispatch.setup"] == events


def test_dispatch_without_setup(ctx: Ctx, monkeypatch: pytest.MonkeyPatch) -> None:
    write_agent(ctx.ws.root, "dev", "true")
    monkeypatch.setattr("coban.tmux.ensure_session", lambda *args: None)
    monkeypatch.setattr(TmuxRuntime, "start", lambda self, spec: "s:worker")
    task = TaskService.create(ctx, "api", "No setup", agent="dev")
    assert DispatchService.dispatch(ctx, task.id)[-1].endswith("started")
    assert not any(event.kind == "dispatch.setup"
                   for event in ctx.store.events(task_id=task.id))


@pytest.mark.parametrize("resume_worker", [False, True])
def test_dispatch_counts_reviewers_and_resumed_workers(
    ctx: Ctx, monkeypatch: pytest.MonkeyPatch, resume_worker: bool,
) -> None:
    write_agent(ctx.ws.root, "dev", "true")
    monkeypatch.setattr("coban.tmux.ensure_session", lambda *args: None)
    monkeypatch.setattr(TmuxRuntime, "start", lambda self, spec: "s:worker")

    def deny_send(self: TmuxRuntime, target: str, message: str) -> None:
        raise PermissionError("tmux unavailable")

    monkeypatch.setattr(TmuxRuntime, "send", deny_send)
    for number in range(2):
        task = TaskService.create(ctx, "api", f"Review {number}", agent="dev")
        TaskService.set_status(ctx.store, task.id, "in_review", force=True)
        worker = SheepService.add_run(ctx.store, task.id, "dev", "worker", "shell", "test")
        SheepService.update_run(ctx.store, worker.id, state="waiting_review")
        reviewer = SheepService.add_run(ctx.store, task.id, "reviewer", "reviewer", "shell", "test")
        SheepService.update_run(ctx.store, reviewer.id, state="working")
        if resume_worker and number == 0:
            assert "Bubi will pass" in ReviewService.verdict(ctx, reviewer, "changes", "Fix this")

    for status in ("approved", "submitted"):
        task = TaskService.create(ctx, "api", status, agent="dev")
        TaskService.set_status(ctx.store, task.id, status, force=True)
        worker = SheepService.add_run(ctx.store, task.id, "dev", "worker", "shell", "test")
        SheepService.update_run(ctx.store, worker.id, state="idle")

    ready = [TaskService.create(ctx, "api", f"Ready {number}", agent="dev").id for number in range(3)]
    for task_id in ready:
        TaskService.set_status(ctx.store, task_id, "todo")
    notes = DispatchService.dispatch(ctx)
    assert sum(note.endswith("started") for note in notes) == 2
    assert [TaskService.task(ctx.store, task_id).status for task_id in ready] == ["running", "running", "todo"]


def test_cancel_dispatches_after_releasing_capacity_and_claims(ctx: Ctx, monkeypatch: pytest.MonkeyPatch) -> None:
    ctx.ws.edit_config(lambda cfg: cfg.update(max_parallel=1))
    write_agent(ctx.ws.root, "dev", "true")
    monkeypatch.setattr("coban.tmux.ensure_session", lambda *args: None)
    monkeypatch.setattr(TmuxRuntime, "start", lambda self, spec: "s:worker")
    monkeypatch.setattr(TmuxRuntime, "stop", lambda self, target: None)
    first = TaskService.create(ctx, "api", "First", agent="dev", owns=["src/**"])
    second = TaskService.create(ctx, "api", "Second", agent="dev", owns=["src/**"])
    assert DispatchService.dispatch(ctx, first.id)[-1].endswith("started")
    assert "flock is full" in DispatchService.dispatch(ctx, second.id)[-1]

    TaskService.cancel(ctx, first.id)

    assert TaskService.task(ctx.store, second.id).status == "running"
    assert DispatchService.task_claims(ctx.store, second.id) == ["src/**"]


def test_concurrent_launch_does_not_restart_initializing_worker(
    ctx: Ctx, project_repo: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    write_agent(ctx.ws.root, "dev", "true")
    task = TaskService.create(ctx, "api", "Task", agent="dev")
    TaskService.set_status(ctx.store, task.id, "todo")
    task = TaskService.set_status(ctx.store, task.id, "running", worktree=str(project_repo))
    starting, retrying, release = Event(), Event(), Event()
    launches: list[str] = []

    def start_runtime(self: TmuxRuntime, spec: LaunchSpec) -> str:
        launches.append(spec.run_name)
        starting.set()
        assert release.wait(5)
        return "s:worker"

    def start_worker() -> Rec:
        other = Ctx.open(sync_markdown=False)
        try:
            return SheepService.start(other, task, "dev", "worker", "Do it")
        finally:
            other.store.db.close()

    def retry_launch(run: Rec) -> Rec:
        other = Ctx.open(sync_markdown=False)
        try:
            retrying.set()
            return SheepService.launch(other, run)
        finally:
            other.store.db.close()

    monkeypatch.setattr("coban.tmux.ensure_session", lambda *args: None)
    monkeypatch.setattr(TmuxRuntime, "start", start_runtime)
    with ThreadPoolExecutor(max_workers=2) as pool:
        initial = pool.submit(start_worker)
        try:
            assert starting.wait(5)
            run = SheepService.live_runs(ctx.store, task.id)[0]
            assert run.target is None
            retry = pool.submit(retry_launch, run)
            assert retrying.wait(5)
        finally:
            release.set()
        assert initial.result(timeout=5).target == retry.result(timeout=5).target
    assert launches == [run.name]


def test_draft_waits_for_explicit_dispatch(ctx: Ctx, monkeypatch: pytest.MonkeyPatch) -> None:
    from coban import tmux

    def deny_tmux(*args: Any, **kwargs: Any) -> None:
        raise PermissionError("tmux unavailable")

    monkeypatch.setattr(tmux, "ensure_session", deny_tmux)
    write_agent(ctx.ws.root, "dev", "true")
    task = TaskService.create(ctx, "api", "Wait for approval", agent="dev")
    assert task.status == "draft"
    with pytest.raises(StateError):
        TaskService.set_status(ctx.store, task.id, "running")
    assert asdict(ReportService.status(ctx))["tasks"][0]["status"] == "draft"
    assert DispatchService.dispatch(ctx) == []
    BubiService.run_pass(ctx)
    assert TaskService.task(ctx.store, task.id).status == "draft"
    assert SheepService.runs(ctx.store) == []
    assert any(note.endswith("started") for note in DispatchService.dispatch(ctx, task.id))
    assert TaskService.task(ctx.store, task.id).status == "running"
    assert len(SheepService.live_runs(ctx.store, task.id)) == 1


@pytest.mark.parametrize("enabled", [None, "false", "true"])
def test_dispatch_refuses_worktree_config_extension(
    ctx: Ctx, project_repo: Path, monkeypatch: pytest.MonkeyPatch, enabled: str | None,
) -> None:
    write_agent(ctx.ws.root, "dev", "true")
    task = TaskService.create(ctx, "api", "Task", agent="dev", owns=["src/**"])
    if enabled is not None:
        git(project_repo, "config", "extensions.worktreeConfig", enabled)
    monkeypatch.setattr("coban.tmux.ensure_session", lambda *args: None)
    monkeypatch.setattr(TmuxRuntime, "start", lambda self, spec: "s:worker")
    result = "\n".join(DispatchService.dispatch(ctx, task.id))
    if enabled == "true":
        assert "extensions.worktreeConfig" in result
        assert "doesn't support it yet" in result
        assert TaskService.task(ctx.store, task.id).status == "blocked"
        assert "extensions.worktreeConfig" in InboxService.inbox(ctx.store, kind="bark")[0].body
        assert SheepService.runs(ctx.store) == []
        assert DispatchService.task_claims(ctx.store, task.id) == []
        assert TaskService.task(ctx.store, task.id).worktree is None
    else:
        assert result.endswith("started")
        assert TaskService.task(ctx.store, task.id).status == "running"
