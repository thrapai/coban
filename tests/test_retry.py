"""Task retries preserve existing work and reject unrelated worktree paths."""

from pathlib import Path
from unittest.mock import Mock

import pytest

from coban import gitops
from coban.core.bubi import Action, ActionKind, BubiService, policy_for
from coban.core.context import Ctx
from coban.core.dispatch.service import DispatchService
from coban.core.errors import UserInputError
from coban.core.inbox.service import InboxService
from coban.core.review.service import ReviewService
from coban.core.review.types import ReviewDecision
from coban.core.sheep.service import SheepService
from coban.core.tasks.service import TaskService
from coban.runtimes.base import TmuxRuntime
from coban.store import Rec
from tests.conftest import git, write_agent
from tests.helpers import _approved_merge_task


@pytest.mark.parametrize(("role", "failure", "changed_commit"), [
    ("worker", ActionKind.FAIL, False),
    ("reviewer", ActionKind.FAIL, False),
    ("reviewer", ActionKind.FAIL, True),
    ("reviewer", ActionKind.BLOCK_TRUST, False),
    ("reviewer", ActionKind.STOP_LIMIT, False),
    ("reviewer", "launch_error", False),
    ("reviewer", "max_rounds", False),
])
def test_retry_resumes_the_failed_stage(
    ctx: Ctx, project_repo: Path, monkeypatch: pytest.MonkeyPatch, role: str,
    failure: ActionKind | str, changed_commit: bool,
) -> None:
    """Reviewer failures reuse the submitted commit; worker failures still dispatch work."""
    write_agent(ctx.ws.root, "dev", "true")
    task = _approved_merge_task(ctx, project_repo)
    task = TaskService.set_status(ctx.store, task.id, "running", force=True, agent="dev")
    worker = SheepService.add_run(ctx.store, task.id, "dev", "worker", "shell", "old")
    monkeypatch.setattr("coban.tmux.ensure_session", lambda *args: None)
    monkeypatch.setattr(TmuxRuntime, "start", lambda self, spec: "s:retry")
    monkeypatch.setattr(TmuxRuntime, "stop", lambda self, handle: None)
    run = worker
    if role == "reviewer":
        ReviewService.task_done(ctx, worker, "submitted")
        task = TaskService.task(ctx.store, task.id)
        if failure == "launch_error":
            with monkeypatch.context() as launch:
                launch.setattr(TmuxRuntime, "start", Mock(side_effect=UserInputError("Missing launch prerequisite")))
                ReviewService.start_review(ctx, task)
            assert TaskService.task(ctx.store, task.id).status == "blocked"
            assert SheepService.live_runs(ctx.store, task.id, role="reviewer") == []
        else:
            ReviewService.start_review(ctx, task)
            run, = SheepService.live_runs(ctx.store, task.id, role="reviewer")
    if failure == "max_rounds":
        monkeypatch.setattr(ctx.cfg.review, "max_rounds", task.review_round)
        ReviewService.verdict(ctx, run, ReviewDecision.CHANGES, "Fix the endpoint")
        assert TaskService.task(ctx.store, task.id).status == "blocked"
    elif isinstance(failure, ActionKind):
        BubiService.act(ctx, run, Action(failure), policy_for(ctx.cfg.bubi, ctx.ws.agent(run.agent).limits))
    if changed_commit:
        git(task.worktree, "commit", "--allow-empty", "-qm", "amend after reviewer exits")
    head = git(task.worktree, "rev-parse", "HEAD")

    retried = TaskService.retry(ctx, task.id)

    assert git(task.worktree, "rev-parse", "HEAD") == head
    if role == "reviewer" and not changed_commit and failure != "max_rounds":
        assert retried.status == "in_review"
        ReviewService.start_review(ctx, retried)
        reviewer, = SheepService.live_runs(ctx.store, task.id, role="reviewer")
        assert reviewer.id > run.id
        assert [r.id for r in SheepService.live_runs(ctx.store, task.id, role="worker")] == [worker.id]
    else:
        if failure == "max_rounds":
            assert retried.status == "running"
        else:
            assert retried.status == "todo"
            DispatchService.dispatch(ctx, only=task.id)
        replacement, = SheepService.live_runs(ctx.store, task.id, role="worker")
        assert replacement.id != worker.id
        assert SheepService.live_runs(ctx.store, task.id, role="reviewer") == []


@pytest.mark.parametrize("status", ["failed", "blocked"])
def test_retry_preserves_worktree(
    ctx: Ctx, project_repo: Path, monkeypatch: pytest.MonkeyPatch, status: str,
) -> None:
    """Both retry paths launch with the earlier commits and base intact."""
    write_agent(ctx.ws.root, "dev", "true")
    task = TaskService.create(
        ctx, "api", "retry me", agent="dev", owns=["src/**"], then_note="Do this after merge.",
    )
    branch = f"coban/T-{task.id}-original-title"
    worktree = ctx.ws.worktrees_dir / "api" / f"T-{task.id}"
    base = git(project_repo, "rev-parse", "HEAD")
    gitops.worktree_add(project_repo, worktree, branch, base)
    (worktree / "src/app.py").write_text("print('finished')\n")
    git(worktree, "add", "src/app.py")
    git(worktree, "commit", "-qm", "earlier progress")
    head = git(worktree, "rev-parse", "HEAD")
    (worktree / "unfinished.txt").write_text("earlier uncommitted progress")
    git(project_repo, "commit", "--allow-empty", "-qm", "advance target")
    TaskService.set_status(ctx.store, task.id, status, force=True, branch=branch,
                         worktree=str(worktree), base_commit=base)
    worker = SheepService.add_run(ctx.store, task.id, "dev", "worker", "shell", "old")
    question = InboxService.ask(ctx, worker, "Keep the earlier work?")
    InboxService.reply(ctx, question.id, "Keep the earlier commit.")
    InboxService.send_safely(ctx, worker, "Include the migration.")
    monkeypatch.setattr("coban.tmux.ensure_session", lambda *args: None)
    monkeypatch.setattr(TmuxRuntime, "start", lambda self, spec: "s:retry")

    TaskService.retry(ctx, task.id)
    DispatchService.dispatch(ctx, only=task.id)

    task = TaskService.task(ctx.store, task.id)
    assert task.status == "running"
    assert task.worktree == str(worktree)
    assert task.branch == branch
    assert task.base_commit == base
    assert git(worktree, "rev-parse", "HEAD") == head
    assert (worktree / "unfinished.txt").read_text() == "earlier uncommitted progress"
    retry, = SheepService.live_runs(ctx.store, task.id, role="worker")
    assert retry.id != worker.id
    prompt = (ctx.ws.runtime_dir / retry.name / "prompt.md").read_text()
    assert "being retried" in prompt
    assert "`git log` and `git status`" in prompt
    assert "## Çoban decisions" in prompt
    assert f"Q-{question.id} Keep the earlier work?" in prompt
    assert "Keep the earlier commit." in prompt and "Include the migration." in prompt
    assert "Do this after merge." not in prompt


@pytest.mark.parametrize("kind", ["directory", "wrong-branch", "other-repo"])
def test_retry_blocks_unrelated_worktree(
    ctx: Ctx, project_repo: Path, monkeypatch: pytest.MonkeyPatch, kind: str,
) -> None:
    """An occupied path is preserved and reported instead of recreated or launched."""
    write_agent(ctx.ws.root, "dev", "true")
    task = TaskService.create(ctx, "api", "retry me", agent="dev", owns=["src/**"])
    branch = f"coban/T-{task.id}-retry-me"
    worktree = ctx.ws.worktrees_dir / "api" / f"T-{task.id}"
    if kind == "directory":
        worktree.mkdir(parents=True)
    elif kind == "wrong-branch":
        gitops.worktree_add(project_repo, worktree, "unrelated", "main")
    else:
        other = worktree.parent / "other"
        other.mkdir(parents=True)
        git(other, "init", "-q")
        git(other, "commit", "--allow-empty", "-qm", "init")
        gitops.worktree_add(other, worktree, branch, "HEAD")
    marker = worktree / "keep.txt"
    marker.write_text("keep me")
    TaskService.set_status(ctx.store, task.id, "failed", force=True, branch=branch,
                         worktree=str(worktree), base_commit=git(project_repo, "rev-parse", "HEAD"))
    start = Mock()
    monkeypatch.setattr(SheepService, "start", start)

    TaskService.retry(ctx, task.id)
    notes = DispatchService.dispatch(ctx, only=task.id)

    assert TaskService.task(ctx.store, task.id).status == "blocked"
    assert "blocked" in notes[0]
    assert str(worktree) in notes[0]
    assert marker.read_text() == "keep me"
    start.assert_not_called()

    task = TaskService.retry(ctx, task.id)
    assert task.status == "todo"
    start.assert_not_called()
    retry_notes = DispatchService.dispatch(ctx, only=task.id)

    assert TaskService.task(ctx.store, task.id).status == "blocked"
    assert retry_notes == notes
    assert marker.read_text() == "keep me"
    start.assert_not_called()

    if kind == "directory":
        marker.unlink()
        worktree.rmdir()
        start.return_value = Rec(name="dev")

        task = TaskService.retry(ctx, task.id)

        assert task.status == "todo"
        start.assert_not_called()
        DispatchService.dispatch(ctx, only=task.id)
        assert TaskService.task(ctx.store, task.id).status == "running"
        gitops.validate_worktree(worktree, project_repo)
        assert gitops.current_branch(worktree) == branch
        start.assert_called_once()
