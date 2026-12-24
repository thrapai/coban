"""Tests for gitops."""

import subprocess
from pathlib import Path
from typing import Any

import pytest

from coban import gitops
from coban.core.context import Ctx
from coban.core.merge.service import MergeService
from coban.core.tasks.service import TaskService
from tests.conftest import git
from tests.helpers import _approved_merge_task


def test_worktree_remove_reports_failure_without_deleting_files(project_repo: Path, tmp_path: Path) -> None:
    wt = tmp_path / "locked"
    gitops.worktree_add(project_repo, wt, "locked", "main")
    git(project_repo, "worktree", "lock", str(wt))
    with pytest.raises(gitops.GitError):
        gitops.worktree_remove(project_repo, wt)
    assert (wt / ".git").is_file()
    assert (wt / "README.md").is_file()


def test_worktree_cannot_redirect_to_another_project(
    ctx: Ctx, project_repo: Path, tmp_path: Path,
) -> None:
    task = _approved_merge_task(ctx, project_repo)
    foreign = tmp_path / "foreign"
    git(tmp_path, "clone", str(project_repo), str(foreign))
    other_wt = tmp_path / "other-worktree"
    git(foreign, "worktree", "add", "-b", "other", str(other_wt))
    gitdir = Path(git(other_wt, "rev-parse", "--absolute-git-dir"))
    (Path(task.worktree) / ".git").write_text(f"gitdir: {gitdir}\n")
    (gitdir / "gitdir").write_text(str(Path(task.worktree) / ".git"))
    assert "outside project" in MergeService.merge(ctx, task.id)
    assert TaskService.task(ctx.store, task.id).status == "blocked"


def test_worktree_pointer_is_pinned_during_git_command(
    ctx: Ctx, project_repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    task = _approved_merge_task(ctx, project_repo)
    wt = Path(task.worktree)
    original = (wt / ".git").read_text()
    foreign = tmp_path / "foreign"
    foreign.mkdir()
    git(foreign, "init", "-q")
    run = subprocess.run

    def rewrite_pointer(args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        if args[-3:] == ["rev-parse", "--verify", "HEAD"]:
            (wt / ".git").write_text(f"gitdir: {foreign / '.git'}\n")
        return run(args, **kwargs)

    monkeypatch.setattr(subprocess, "run", rewrite_pointer)
    try:
        assert gitops.git(wt, "rev-parse", "--verify", "HEAD") == git(
            project_repo, "rev-parse", task.branch,
        )
    finally:
        (wt / ".git").write_text(original)


def test_git_push_ignores_custom_receive_pack(
    ctx: Ctx, project_repo: Path, tmp_path: Path,
) -> None:
    task = _approved_merge_task(ctx, project_repo)
    remote = tmp_path / "remote"
    git(tmp_path, "init", "--bare", str(remote))
    marker = tmp_path / "receive-pack-executed"
    git(project_repo, "config", "remote.local.url", str(remote))
    git(project_repo, "config", "remote.local.receivepack", f"touch '{marker}'")
    assert gitops.ok(Path(task.worktree), "push", "local", task.branch)
    assert not marker.exists()
    assert git(remote, "rev-parse", task.branch) == git(project_repo, "rev-parse", task.branch)


def test_git_builtin_aliases_and_diff_commands_cannot_execute(
    ctx: Ctx, project_repo: Path, tmp_path: Path,
) -> None:
    task = _approved_merge_task(ctx, project_repo)
    wt = Path(task.worktree)
    marker = tmp_path / "diff-executed"
    command = f"touch '{marker}'"
    for key in ("alias.diff", "alias.status", "diff.external", "diff.evil.command",
                "diff.evil.textconv", "pager.diff", "pager.status"):
        git(project_repo, "config", key, "!" + command if key.startswith("alias") else command)
    (project_repo / ".git/info/attributes").write_text("* diff=evil\n")
    assert "endpoint" in gitops.git(wt, "diff", f"{task.base_commit}...HEAD")
    assert gitops.is_clean(wt)
    assert not marker.exists()


def test_git_transport_cannot_run_ext_helper(
    ctx: Ctx, project_repo: Path, tmp_path: Path,
) -> None:
    task = _approved_merge_task(ctx, project_repo)
    marker = tmp_path / "transport-executed"
    git(project_repo, "config", "protocol.ext.allow", "always")
    git(project_repo, "config", "remote.evil.url", f"ext::touch {marker}")
    assert not gitops.ok(Path(task.worktree), "push", "evil", task.branch)
    assert not marker.exists()


@pytest.mark.parametrize("command", ["pull", "ls-remote"])
def test_git_reads_ignore_custom_upload_pack(project_repo: Path, tmp_path: Path, command: str) -> None:
    remote = tmp_path / "remote.git"
    git(tmp_path, "clone", "--bare", str(project_repo), str(remote))
    git(project_repo, "remote", "add", "origin", str(remote))
    marker = tmp_path / "upload-pack-executed"
    git(project_repo, "config", "remote.origin.uploadpack", f"touch '{marker}'")
    args = ("--ff-only", "origin", "main") if command == "pull" else ("origin", "HEAD")
    gitops.git(project_repo, command, *args)
    assert not marker.exists()
