"""Background checks leave Bubi responsive and survive watchdog restarts."""

import json
import os
import shlex
import signal
import sys
import time
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

import coban
from coban.cli import app
from coban.core.bubi import BubiService
from coban.core.context import Ctx
from coban.core.review.service import ReviewService
from coban.core.sheep.service import SheepService
from coban.core.tasks.service import TaskService
from coban.store import Rec
from tests.conftest import write_agent
from tests.helpers import _approved_merge_task, _prompt_screen


def _queued(ctx: Ctx, repo: Path, command: str) -> Rec:
    write_agent(ctx.ws.root, "dev", "true")
    ctx.ws.edit_config(lambda cfg: cfg["projects"][0].update(checks=[command, "true"]))
    task = _approved_merge_task(ctx, repo)
    return TaskService.set_status(ctx.store, task.id, "in_review", force=True, agent="dev")


def _poll(ctx: Ctx, task: Rec, field: str) -> dict[str, Any]:
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        checks = ReviewService.checks_status(ctx, task)
        if checks and checks.get(field):
            return checks
    pytest.fail(f"checks never reached {field}")


def _gate(tmp_path: Path) -> tuple[str, Path]:
    gate = tmp_path / "release"
    script = f"from pathlib import Path; import time; p=Path({str(gate)!r}); "
    script += "\nwhile not p.exists(): time.sleep(0.01)"
    return f"{shlex.quote(sys.executable)} -c {shlex.quote(script)}", gate


def test_checks_leave_pass_responsive_and_result_is_consumed_later(
    ctx: Ctx, project_repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    command, gate = _gate(tmp_path)
    task = _queued(ctx, project_repo, command)
    ctx.ws.edit_config(lambda cfg: cfg["review"].update(enabled=False, check_timeout=5))
    ctx.ws.edit_config(lambda cfg: cfg.update(prompts={"approve": ["git commit"]}))
    other = TaskService.create(ctx, "api", "Other sheep", agent="dev")
    TaskService.set_status(ctx.store, other.id, "running", force=True, worktree=str(ctx.ws.root))
    run = SheepService.add_run(ctx.store, other.id, "dev", "worker", "claude", "other")
    SheepService.update_run(ctx.store, run.id, target="s:other", state="working")
    monkeypatch.setattr("coban.tmux.is_alive", lambda target: True)
    monkeypatch.setattr("coban.tmux.capture", lambda *args: "")
    monkeypatch.setattr("coban.tmux.paste", lambda *args: None)
    monkeypatch.setattr("coban.tmux.send_keys", lambda *args: None)
    try:
        start = time.monotonic()
        BubiService.run_pass(ctx)
        assert time.monotonic() - start < 2
        checks = _poll(ctx, task, "command")
        assert checks["step"] == 1 and checks["total"] == 2
        assert checks["command"] == command
        monkeypatch.setattr("coban.tmux.capture", lambda *args: _prompt_screen("claude"))
        BubiService.run_pass(ctx)
        assert TaskService.task(ctx.store, task.id).status == "in_review"
        assert any(e.kind == "bubi.approve_prompt" for e in ctx.store.events(task_id=other.id))
        status = CliRunner().invoke(app, ["status", "--json"])
        row = next(t for t in json.loads(status.output)["tasks"] if t["id"] == f"T-{task.id}")
        assert row["checks"]["command"] == command
        text = CliRunner().invoke(app, ["status"])
        assert "checks running" in text.output
    finally:
        gate.touch()
    _poll(ctx, task, "finished")
    BubiService.run_pass(ctx)
    assert TaskService.task(ctx.store, task.id).status == "approved"
    assert len([e for e in ctx.store.events(task_id=task.id) if e.kind == "review.checks"]) == 1


def test_restart_does_not_duplicate_live_checks(ctx: Ctx, project_repo: Path, tmp_path: Path) -> None:
    command, gate = _gate(tmp_path)
    task = _queued(ctx, project_repo, command)
    try:
        ReviewService.start_review(ctx, task)
        first = _poll(ctx, task, "command")
        restarted = Ctx.open(ctx.ws.root, sync_markdown=False)
        try:
            ReviewService.start_review(restarted, task)
            assert ReviewService.checks_status(restarted, task)["pid"] == first["pid"]
        finally:
            restarted.store.db.close()
    finally:
        gate.touch()
    _poll(ctx, task, "finished")


@pytest.mark.parametrize("limit", [1, 2])
def test_parallel_limit_queues_next_task(ctx: Ctx, project_repo: Path, tmp_path: Path, limit: int) -> None:
    command, gate = _gate(tmp_path)
    tasks = [_queued(ctx, project_repo, command) for _ in range(limit + 1)]
    ctx.ws.edit_config(lambda cfg: cfg["bubi"].update(max_parallel_checks=limit))
    try:
        for task in tasks:
            ReviewService.start_review(ctx, task)
        assert all(_poll(ctx, t, "pid") for t in tasks[:limit])
        assert ReviewService.checks_status(ctx, tasks[limit]) is None
    finally:
        gate.touch()
    for task in tasks[:limit]:
        _poll(ctx, task, "finished")
    ReviewService.start_review(ctx, tasks[limit])
    _poll(ctx, tasks[limit], "finished")


@pytest.mark.parametrize("reinstalled", [False, True])
def test_dead_worker_retries_per_install(
    ctx: Ctx, project_repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, reinstalled: bool,
) -> None:
    marker = tmp_path / "install.py"
    marker.touch()
    monkeypatch.setattr(coban, "__file__", str(marker))
    (tmp_path / "sitecustomize.py").write_text(
        'import sys\nprint("Detached worker diagnostic", file=sys.stderr)\n'
    )
    monkeypatch.setenv("PYTHONPATH", str(tmp_path), prepend=os.pathsep)
    command, gate = _gate(tmp_path)
    task = _queued(ctx, project_repo, command)
    ctx.ws.edit_config(lambda cfg: cfg["review"].update(enabled=False, check_timeout=5))
    try:
        for attempt in range(2):
            ReviewService.start_review(ctx, task)
            checks = _poll(ctx, task, "command")
            assert checks["attempt"] == attempt
            os.killpg(checks["pid"], signal.SIGKILL)
            if attempt == 1 and reinstalled:
                marker.write_text("replacement")
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                ReviewService.start_review(ctx, task)
                current = ReviewService.checks_status(ctx, task)
                if current and (current.get("pid") != checks["pid"] or current["finished"]):
                    break
            else:
                pytest.fail("dead check run was not recovered")
        if reinstalled:
            assert current["attempt"] == 0 and not current["finished"]
        else:
            assert current["finished"] and not current["passed"]
            assert "Project checks worker exited twice without a result." in current["output"]
            assert "Detached worker diagnostic" in current["output"]
    finally:
        gate.touch()
    if reinstalled:
        assert _poll(ctx, task, "finished")["passed"]
        ReviewService.start_review(ctx, task)
        assert TaskService.task(ctx.store, task.id).status == "approved"


def test_new_completion_discards_previous_result(ctx: Ctx, project_repo: Path) -> None:
    task = _queued(ctx, project_repo, "true")
    worker = SheepService.add_run(ctx.store, task.id, "dev", "worker", "shell", "worker")
    ReviewService.start_review(ctx, task)
    first = _poll(ctx, task, "finished")
    TaskService.set_status(ctx.store, task.id, "running", force=True)
    ctx.ws.edit_config(lambda cfg: cfg["projects"][0].update(checks=["false", "true"]))
    ReviewService.task_done(ctx, worker, "reworked")
    assert ReviewService.checks_status(ctx, task) is None
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        ReviewService.start_review(ctx, task)
        current = ReviewService.checks_status(ctx, task)
        if current and current.get("finished"):
            break
    else:
        pytest.fail("new completion did not run checks")
    assert first["passed"] and not current["passed"]
    assert "`false`: FAILED" in current["output"]
    assert "`true`: skipped (earlier check failed)" in current["output"]
