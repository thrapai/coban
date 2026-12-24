"""Real-repository regressions for merging task histories safely."""

import subprocess
from pathlib import Path
from typing import Any

import pytest

from coban import gitops
from coban.core.context import Ctx
from coban.core.dispatch.service import DispatchService
from coban.core.inbox.service import InboxService
from coban.core.merge.service import MergeService
from coban.core.tasks.service import TaskService
from coban.store import Rec
from tests.conftest import git
from tests.helpers import _approved_merge_task


def _merge_task(ctx: Ctx, repo: Path) -> Rec:
    task = _approved_merge_task(ctx, repo)
    worktree = Path(task.worktree)
    git(worktree, "checkout", "-qb", "dependency", task.base_commit)
    (worktree / "src/dependency.py").write_text("dependency = 1\n")
    git(worktree, "add", "src/dependency.py")
    git(worktree, "commit", "-qm", "build: update dependency")
    git(worktree, "checkout", task.branch)
    git(worktree, "merge", "--no-ff", "-m", "Merge dependency batch", "dependency")
    return task


@pytest.mark.parametrize("force", [False, True])
@pytest.mark.parametrize("temporary_checkout", [False, True])
def test_merge_history_fast_forwards_without_rebase(
    ctx: Ctx, project_repo: Path, monkeypatch: pytest.MonkeyPatch,
    force: bool, temporary_checkout: bool,
) -> None:
    """An ancestor target needs no history rewrite, including forced merges."""
    task = _merge_task(ctx, project_repo)
    tip = git(project_repo, "rev-parse", task.branch)
    if temporary_checkout:
        git(project_repo, "checkout", "--detach")
    if force:
        TaskService.set_status(ctx.store, task.id, "blocked")
    run = subprocess.run
    rebases: list[list[str]] = []

    def record_rebase(args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        if "rebase" in args:
            rebases.append(args)
        return run(args, **kwargs)

    monkeypatch.setattr(subprocess, "run", record_rebase)
    assert "merged into main" in MergeService.merge(ctx, task.id, force=force)
    assert rebases == []
    assert git(project_repo, "rev-parse", "main") == tip
    assert len(git(project_repo, "rev-list", "--parents", "-n", "1", "main").split()) == 3
    assert TaskService.task(ctx.store, task.id).status == "merged"


def test_moved_target_preserves_task_merge_commits(ctx: Ctx, project_repo: Path) -> None:
    """Merging the target into divergent work retains dependency merges and both sides' changes."""
    task = _merge_task(ctx, project_repo)
    dependency_merge = git(project_repo, "rev-parse", task.branch)
    (project_repo / "docs/guide.md").write_text("new guide\n")
    git(project_repo, "add", "docs/guide.md")
    git(project_repo, "commit", "-qm", "docs: update guide")
    target = git(project_repo, "rev-parse", "HEAD")
    assert "merged into main" in MergeService.merge(ctx, task.id)
    assert git(project_repo, "rev-list", "--merges", f"{target}..main")
    git(project_repo, "merge-base", "--is-ancestor", dependency_merge, "main")
    assert (project_repo / "docs/guide.md").read_text() == "new guide\n"
    assert (project_repo / "src/dependency.py").read_text() == "dependency = 1\n"
    assert (project_repo / "src/app.py").read_text() == "print('endpoint')\n"


@pytest.mark.parametrize("has_merges", [False, True])
def test_rebase_conflicts_block_with_files(
    ctx: Ctx, project_repo: Path, has_merges: bool,
) -> None:
    """Conflict files survive aborting a rebase and the branch remains recoverable."""
    task = _merge_task(ctx, project_repo) if has_merges else _approved_merge_task(ctx, project_repo)
    worktree = Path(task.worktree)
    tip = git(worktree, "rev-parse", "HEAD")
    (project_repo / "src/app.py").write_text("print('target')\n")
    git(project_repo, "add", "src/app.py")
    git(project_repo, "commit", "-qm", "feat: target endpoint")
    result = MergeService.merge(ctx, task.id)
    assert "blocked" in result and "src/app.py" in result
    assert TaskService.task(ctx.store, task.id).status == "blocked"
    assert "src/app.py" in InboxService.inbox(ctx.store, kind="bark")[0].body
    assert git(worktree, "rev-parse", "HEAD") == tip
    assert gitops.is_clean(worktree)
    assert gitops.is_clean(project_repo)
    assert DispatchService.task_claims(ctx.store, task.id) == ["src/**"]


def test_dirty_target_keeps_task_approved(ctx: Ctx, project_repo: Path) -> None:
    """A target checkout can be cleaned and retried without another approval."""
    task = _approved_merge_task(ctx, project_repo)
    (project_repo / "docs/guide.md").write_text("uncommitted\n")
    result = MergeService.merge(ctx, task.id)
    assert "uncommitted changes" in result
    assert TaskService.task(ctx.store, task.id).status == "approved"
    assert Path(task.worktree).exists()
    assert DispatchService.task_claims(ctx.store, task.id) == ["src/**"]
    assert (project_repo / "docs/guide.md").read_text() == "uncommitted\n"


def test_cleanup_keeps_workspace_worktrees_root(ctx: Ctx, project_repo: Path) -> None:
    """Cleaning the final task removes empty project parents but keeps the root."""
    task = _approved_merge_task(ctx, project_repo)
    root = ctx.ws.worktrees_dir
    assert "merged into main" in MergeService.merge(ctx, task.id)
    assert root.is_dir()
    assert list(root.iterdir()) == []


@pytest.mark.parametrize("mode", ["ff", "merge"])
def test_target_moved_during_rebase_keeps_task_approved(
    ctx: Ctx, project_repo: Path, monkeypatch: pytest.MonkeyPatch, mode: str,
) -> None:
    """Both merge modes refuse a target that advances after the rebase snapshot."""
    ctx.ws.edit_config(lambda cfg: cfg["merge"].update(mode=mode))
    task = _approved_merge_task(ctx, project_repo)
    git(project_repo, "commit", "--allow-empty", "-qm", "target work")
    run = subprocess.run

    def move_target_after_rebase(
        args: list[str], **kwargs: Any,
    ) -> subprocess.CompletedProcess[str]:
        result = run(args, **kwargs)
        if "rebase" in args and "--abort" not in args:
            git(project_repo, "commit", "--allow-empty", "-qm", "concurrent work")
        return result

    monkeypatch.setattr(subprocess, "run", move_target_after_rebase)
    result = MergeService.merge(ctx, task.id)
    assert "target main moved" in result
    assert TaskService.task(ctx.store, task.id).status == "approved"
    assert git(project_repo, "log", "-1", "--format=%s") == "concurrent work"
    assert Path(task.worktree).exists()
    assert DispatchService.task_claims(ctx.store, task.id) == ["src/**"]
