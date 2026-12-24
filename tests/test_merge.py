"""Tests for merge."""

import json
import subprocess
from pathlib import Path
from typing import Any

import pytest

from coban import gitops
from coban.core.context import Ctx
from coban.core.dispatch.service import DispatchService
from coban.core.errors import UserInputError
from coban.core.inbox.service import InboxService
from coban.core.merge.service import MergeService
from coban.core.outbox.models import OutboxResult
from coban.core.outbox.service import OutboxService
from coban.core.outbox.types import OutboxAction
from coban.core.review.service import ReviewService
from coban.core.sheep.service import SheepService
from coban.core.tasks.service import TaskService
from coban.runtimes.base import TmuxRuntime
from tests.conftest import git, write_agent
from tests.helpers import _approved_merge_task


@pytest.mark.parametrize("frontend", ["cli", "mcp"])
def test_then_note_round_trips_and_is_announced_after_merge(ctx: Ctx, frontend: str) -> None:
    from typer.testing import CliRunner

    from coban import cli, mcp_server
    from coban.config import split_frontmatter

    runner = CliRunner()
    initial = "Reinstall after merge."
    updated = "Reinstall.\nShow the owner the changes."
    if frontend == "cli":
        created = runner.invoke(cli.app, ["task", "add", "api", "Follow-up", "--then", initial])
        assert created.exit_code == 0, created.output
    else:
        assert mcp_server.create_task("api", "Follow-up", then=initial) == "Created T-1"
    assert json.loads(mcp_server.get_task("T-1"))["then"] == initial
    if frontend == "cli":
        edited = runner.invoke(cli.app, ["task", "edit", "T-1", "--then", updated])
        assert edited.exit_code == 0, edited.output
    else:
        mcp_server.edit_task("T-1", then=updated)
    mcp_server.edit_task("T-1", title="Updated follow-up")
    assert json.loads(mcp_server.get_task("T-1"))["then"] == updated
    shown = runner.invoke(cli.app, ["task", "show", "T-1"])
    assert shown.exit_code == 0, shown.output
    assert split_frontmatter(shown.output)[0]["then"] == updated
    path, = (ctx.ws.tasks_dir / "api").glob("T-1-*.md")
    assert split_frontmatter(path.read_text())[0]["then"] == updated

    InboxService.add_inbox(ctx.store, "bark", "Old merge reminder", task_id=1)
    TaskService.set_status(ctx.store, 1, "submitted", force=True)
    result = MergeService.mark_merged(ctx, 1)
    assert "marked merged" in result and updated in result
    assert updated in MergeService.mark_merged(ctx, 1)
    notice, = InboxService.inbox(ctx.store, kind="bark")
    assert notice.task_id == 1 and updated in notice.body
    assert notice.body.startswith("T-1: marked merged")
    mcp_server.edit_task("T-1", then="")
    assert json.loads(mcp_server.get_task("T-1"))["then"] is None


@pytest.mark.parametrize("head_changed", [False, True])
def test_manual_merge_drains_review_and_checks_the_approved_commit(
    ctx: Ctx, project_repo: Path, monkeypatch: pytest.MonkeyPatch, head_changed: bool,
) -> None:
    write_agent(ctx.ws.root, "dev", "true", extra="reviewed_by: reviewer\n")
    task = _approved_merge_task(ctx, project_repo)
    task = TaskService.set_status(
        ctx.store, task.id, "in_review", force=True, agent="dev", then_note="Reinstall Coban.",
    )
    (project_repo / ".git/info/exclude").write_text("/.coban-task/\n")
    monkeypatch.setattr("coban.tmux.ensure_session", lambda *args: None)
    monkeypatch.setattr(TmuxRuntime, "start", lambda self, spec: "s:reviewer")
    monkeypatch.setattr(TmuxRuntime, "stop", lambda self, target: None)
    worktree = Path(task.worktree)
    (worktree / "build.txt").write_text("generated\n")
    ctx.store.put(f"review.submission.{task.id}", git(worktree, "rev-parse", "HEAD"))

    review = ReviewService.start_review(ctx, task)

    assert "left out (untracked, not owned): build.txt" in review
    reviewer = ReviewService.current_reviewer(ctx, task.id)
    registration = OutboxService.register(ctx.store, reviewer.id)
    request_id = OutboxService.enqueue(registration.path, OutboxAction.REVIEW_APPROVE, notes="Looks good")
    if head_changed:
        OutboxService.drain(ctx)
        git(registration.worktree, "commit", "--allow-empty", "-qm", "move head")
    outcome = MergeService.merge(ctx, task.id)
    result = OutboxResult.model_validate_json(OutboxService.receipt(ctx.store, reviewer.id, request_id) or "")
    assert result.accepted
    assert "left out (untracked, not owned): build.txt" in result.message
    if head_changed:
        assert "approved commit" in outcome
        assert "Reinstall Coban." not in outcome
        assert TaskService.task(ctx.store, task.id).status == "blocked"
    else:
        assert "merged into" in outcome and "Reinstall Coban." in outcome
        assert "left out (untracked, not owned): build.txt" in outcome
        assert not (project_repo / "build.txt").exists()
        notice, = InboxService.inbox(ctx.store, kind="bark")
        assert "Reinstall Coban." in notice.body
        assert TaskService.task(ctx.store, task.id).status == "merged"


def test_merge_updates_from_target_without_overwriting_untracked_build_output(ctx: Ctx, project_repo: Path) -> None:
    task = _approved_merge_task(ctx, project_repo)
    (Path(task.worktree) / "build.txt").write_text("generated\n")
    target_file = project_repo / "build.txt"
    target_file.write_text("tracked on main\n")
    git(project_repo, "add", "build.txt")
    git(project_repo, "commit", "-qm", "build: add target file")

    result = MergeService.merge(ctx, task.id)

    assert "merged into main" in result
    assert "left out (untracked, not owned): build.txt" in result
    assert target_file.read_text() == "tracked on main\n"
    assert (project_repo / "src/app.py").read_text() == "print('endpoint')\n"


@pytest.mark.parametrize("path", ["src/owned.py", "README.md"])
def test_merge_rejects_owned_untracked_files_and_tracked_changes(ctx: Ctx, project_repo: Path, path: str) -> None:
    task = _approved_merge_task(ctx, project_repo)
    (Path(task.worktree) / path).write_text("uncommitted\n")

    with pytest.raises(UserInputError, match="uncommitted changes"):
        MergeService.merge(ctx, task.id, force=True)

    assert TaskService.task(ctx.store, task.id).status == "approved"


@pytest.mark.parametrize("mode", ["ff", "merge"])
def test_moved_target_keeps_resolved_dependency_merge(
    ctx: Ctx, project_repo: Path, mode: str,
) -> None:
    """Syncing with unrelated target work preserves a merge's manual resolution."""
    ctx.ws.edit_config(lambda cfg: cfg["merge"].update(mode=mode))
    task = _approved_merge_task(ctx, project_repo)
    wt = Path(task.worktree)
    git(wt, "checkout", "-qb", "dependency", task.base_commit)
    (wt / "src/app.py").write_text("print('dependency')\n")
    git(wt, "add", "src/app.py")
    git(wt, "commit", "-qm", "build: update dependency")
    git(wt, "checkout", task.branch)
    with pytest.raises(subprocess.CalledProcessError):
        git(wt, "merge", "--no-ff", "-m", "Merge dependency batch", "dependency")
    (wt / "src/app.py").write_text("print('resolved endpoint and dependency')\n")
    git(wt, "add", "src/app.py")
    git(wt, "commit", "--no-edit")
    dependency_merge = git(wt, "rev-parse", "HEAD")
    (project_repo / "docs/guide.md").write_text("new guide\n")
    git(project_repo, "add", "docs/guide.md")
    git(project_repo, "commit", "-qm", "docs: update guide")
    target_tip = git(project_repo, "rev-parse", "HEAD")

    assert "merged into main" in MergeService.merge(ctx, task.id)
    git(project_repo, "merge-base", "--is-ancestor", dependency_merge, "main")
    git(project_repo, "merge-base", "--is-ancestor", target_tip, "main")
    assert (project_repo / "src/app.py").read_text() == "print('resolved endpoint and dependency')\n"
    assert (project_repo / "docs/guide.md").read_text() == "new guide\n"
    assert TaskService.task(ctx.store, task.id).status == "merged"


@pytest.mark.parametrize("mode", [None, "ff", "merge"])
def test_local_merge_history(ctx: Ctx, project_repo: Path, mode: str | None) -> None:
    if mode is not None:
        ctx.ws.edit_config(lambda cfg: cfg["merge"].update(mode=mode))
    else:
        ctx.ws.edit_config(lambda cfg: cfg["merge"].pop("mode", None))
    task = _approved_merge_task(ctx, project_repo)
    sheep_commit = git(project_repo, "rev-parse", task.branch)
    assert "merged into main" in MergeService.merge(ctx, task.id)
    parents = git(project_repo, "rev-list", "--parents", "-n", "1", "HEAD").split()
    if mode == "merge":
        assert len(parents) == 3
        assert parents[2] == sheep_commit
        assert git(project_repo, "log", "-1", "--format=%B") == task.title
    else:
        assert len(parents) == 2
        assert parents[0] == sheep_commit
    assert TaskService.task(ctx.store, task.id).status == "merged"
    assert not Path(task.worktree).exists()
    assert DispatchService.task_claims(ctx.store, task.id) == []
    assert any(json.loads(event.data).get("new") == "merged"
               for event in ctx.store.events(task_id=task.id))


def test_failed_fast_forward_keeps_task_approved(
    ctx: Ctx, project_repo: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    task = _approved_merge_task(ctx, project_repo)
    run = gitops.subprocess.run

    def move_target_before_merge(
        args: list[str], **kwargs: Any,
    ) -> subprocess.CompletedProcess:
        if args[-3:] == ["merge", "--ff-only", task.branch]:
            git(project_repo, "commit", "--allow-empty", "-qm", "feat(api): concurrent work")
        return run(args, **kwargs)

    monkeypatch.setattr(gitops.subprocess, "run", move_target_before_merge)
    result = MergeService.merge(ctx, task.id)
    assert "fast-forward" in result and "target may have moved" in result
    assert TaskService.task(ctx.store, task.id).status == "approved"
    assert not InboxService.inbox(ctx.store, kind="bark")
    assert Path(task.worktree).exists()
    assert DispatchService.task_claims(ctx.store, task.id) == ["src/**"]
    assert git(project_repo, "log", "-1", "--format=%s") == "feat(api): concurrent work"
    assert gitops.is_clean(project_repo)


@pytest.mark.parametrize("mode", ["ff", "merge"])
@pytest.mark.parametrize("config_scope", ["local", "include"])
@pytest.mark.parametrize("target_moved", [False, True])
@pytest.mark.parametrize("force", [False, True])
def test_git_worktree_commands_do_not_execute_config(
    ctx: Ctx, project_repo: Path, tmp_path: Path, mode: str, config_scope: str,
    target_moved: bool, force: bool,
) -> None:
    ctx.ws.edit_config(lambda cfg: cfg["merge"].update(mode=mode))
    task = _approved_merge_task(ctx, project_repo)
    wt = Path(task.worktree)
    if target_moved:
        (project_repo / "docs/guide.md").write_text("updated guide\n")
        git(project_repo, "add", "docs/guide.md")
        git(project_repo, "commit", "-qm", "docs: update guide")
    if force:
        TaskService.set_status(ctx.store, task.id, "blocked")
    gitdir = Path(git(wt, "rev-parse", "--absolute-git-dir"))
    marker = tmp_path / "executed"
    command = tmp_path / "untrusted-command"
    command.write_text(f"#!/bin/sh\ntouch '{marker}'\ncat\n")
    command.chmod(0o755)
    hooks = gitdir / "hooks"
    hooks.mkdir()
    for name in ("pre-rebase", "post-checkout", "post-rewrite", "pre-merge-commit",
                 "prepare-commit-msg", "post-merge"):
        (hooks / name).symlink_to(command)
    config = (f"[core]\n hooksPath = {hooks}\n fsmonitor = {command}\n"
              f"[filter \"evil\"]\n clean = {command}\n smudge = {command}\n"
              f" process = {command}\n required = true\n")
    if config_scope == "local":
        with (project_repo / ".git/config").open("a") as stream:
            stream.write(config)
    else:
        included = tmp_path / "included-config"
        included.write_text(config)
        git(project_repo, "config", "include.path", str(included))
    # info/attributes affects both target checkout and sheep, without another commit.
    (project_repo / ".git/info/attributes").write_text("* filter=evil\n")
    assert "src/app.py" in gitops.changed_files(wt, task.base_commit)
    assert gitops.diff_stat(wt, task.base_commit)
    assert not marker.exists()
    assert "merged into main" in MergeService.merge(ctx, task.id, force=force)
    assert not marker.exists()
    assert (project_repo / "src/app.py").read_text() == "print('endpoint')\n"


@pytest.mark.parametrize("entry", ["git", "ok", "done", "review", "merge"])
@pytest.mark.parametrize("enabled", ["false", "true"])
def test_existing_worktree_refuses_extension_enabled_later(
    ctx: Ctx, project_repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    entry: str, enabled: str,
) -> None:
    task = _approved_merge_task(ctx, project_repo)
    wt = Path(task.worktree)
    gitdir = Path(git(wt, "rev-parse", "--absolute-git-dir"))
    marker = tmp_path / "executed"
    (gitdir / "config.worktree").write_text(f"[core]\n fsmonitor = touch '{marker}'\n")
    git(project_repo, "config", "extensions.worktreeConfig", enabled)
    # A command-line override must not hide the real setting in the clone's config.
    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", "extensions.worktreeConfig")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", "false")
    if entry in ("git", "ok"):
        command = gitops.git if entry == "git" else gitops.ok
        if enabled == "true":
            with pytest.raises(gitops.GitError, match="extensions.worktreeConfig"):
                command(wt, "status", "--porcelain")
        else:
            assert command(wt, "status", "--porcelain") == ("" if entry == "git" else True)
    elif entry == "done":
        TaskService.set_status(ctx.store, task.id, "running", force=True)
        run = SheepService.add_run(ctx.store, task.id, "dev", "worker", "shell", "test")
        if enabled == "true":
            with pytest.raises(UserInputError, match="extensions.worktreeConfig"):
                ReviewService.task_done(ctx, run, "done")
        else:
            assert "queued" in ReviewService.task_done(ctx, run, "done")
    elif entry == "merge":
        result = MergeService.merge(ctx, task.id)
        assert ("blocked" if enabled == "true" else "merged into main") in result
    else:
        task = TaskService.set_status(ctx.store, task.id, "in_review", force=True)
        ctx.ws.edit_config(lambda cfg: cfg["review"].update(enabled=False))
        result = ReviewService.start_review(ctx, task)
        assert ("blocked" if enabled == "true" else "approved") in result
    if entry in ("done", "review", "merge") and enabled == "true":
        assert TaskService.task(ctx.store, task.id).status == "blocked"
    assert not marker.exists()


@pytest.mark.parametrize("entry", ["done", "review", "merge", "force"])
@pytest.mark.parametrize("tamper", ["gitfile", "commondir", "directory", "missing"])
def test_rewritten_worktree_metadata_blocks_task(
    ctx: Ctx, project_repo: Path, tmp_path: Path, entry: str, tamper: str,
) -> None:
    task = _approved_merge_task(ctx, project_repo)
    wt = Path(task.worktree)
    gitdir = Path(git(wt, "rev-parse", "--absolute-git-dir"))
    foreign = tmp_path / "foreign"
    foreign.mkdir()
    git(foreign, "init", "-q")
    if tamper == "gitfile":
        (wt / ".git").write_text(f"gitdir: {foreign / '.git'}\n")
    elif tamper == "commondir":
        (gitdir / "commondir").write_text(str(foreign / ".git"))
    else:
        (wt / ".git").unlink()
        if tamper == "directory":
            git(wt, "init", "-q")
    if entry == "done":
        TaskService.set_status(ctx.store, task.id, "running", force=True)
        run = SheepService.add_run(ctx.store, task.id, "dev", "worker", "shell", "test")
        with pytest.raises(UserInputError, match="[Uu]ntrusted.*worktree"):
            ReviewService.task_done(ctx, run, "done")
    elif entry == "review":
        task = TaskService.set_status(ctx.store, task.id, "in_review", force=True)
        assert "blocked" in ReviewService.start_review(ctx, task)
    else:
        assert "blocked" in MergeService.merge(ctx, task.id, force=entry == "force")
    assert TaskService.task(ctx.store, task.id).status == "blocked"
    assert "worktree" in InboxService.inbox(ctx.store, kind="bark")[0].body


@pytest.mark.parametrize("operation", ["rebase", "merge"])
def test_custom_merge_driver_is_blocked(
    ctx: Ctx, project_repo: Path, tmp_path: Path, operation: str,
) -> None:
    task = _approved_merge_task(ctx, project_repo)
    (project_repo / "src/app.py").write_text("print('other endpoint')\n")
    git(project_repo, "add", "src/app.py")
    git(project_repo, "commit", "-qm", "feat: another endpoint")
    marker = tmp_path / "driver-executed"
    git(project_repo, "config", "merge.evil.driver", f"touch '{marker}'")
    (project_repo / ".git/info/attributes").write_text("src/app.py merge=evil\n")
    if operation == "rebase":
        assert "blocked" in MergeService.merge(ctx, task.id)
        assert TaskService.task(ctx.store, task.id).status == "blocked"
    else:
        assert not gitops.merge_no_ff(project_repo, task.branch, task.title)
    assert not marker.exists()
    assert gitops.is_clean(project_repo)
    assert gitops.is_clean(Path(task.worktree))


@pytest.mark.parametrize("scope", ["local", "global"])
def test_hardened_merge_preserves_user_identity(
    ctx: Ctx, project_repo: Path, monkeypatch: pytest.MonkeyPatch, scope: str,
) -> None:
    task = _approved_merge_task(ctx, project_repo)
    ctx.ws.edit_config(lambda cfg: cfg["merge"].update(mode="merge"))
    for key in ("GIT_AUTHOR_NAME", "GIT_AUTHOR_EMAIL", "GIT_COMMITTER_NAME",
                "GIT_COMMITTER_EMAIL"):
        monkeypatch.delenv(key)
    git(project_repo, "config", f"--{scope}", "user.name", "Project User")
    git(project_repo, "config", f"--{scope}", "user.email", "user@example.com")
    assert "merged into main" in MergeService.merge(ctx, task.id)
    assert git(project_repo, "log", "-1", "--format=%cn <%ce>") == (
        "Project User <user@example.com>"
    )


def test_pr_uses_project_checkout_instead_of_sheep_metadata(
    ctx: Ctx, project_repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    task = _approved_merge_task(ctx, project_repo)
    ctx.ws.edit_config(lambda cfg: cfg["merge"].update(strategy="pr"))
    remote = tmp_path / "remote"
    git(tmp_path, "init", "--bare", str(remote))
    git(project_repo, "remote", "add", "origin", str(remote))
    run = subprocess.run
    calls: list[Path] = []

    def create_pr(args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        if args[0] == "gh":
            calls.append(kwargs["cwd"])
            return subprocess.CompletedProcess(args, 0, "https://example.com/pull/1\n", "")
        return run(args, **kwargs)

    monkeypatch.setattr(subprocess, "run", create_pr)
    assert "PR opened" in MergeService.merge(ctx, task.id)
    assert calls == [project_repo]
    assert TaskService.task(ctx.store, task.id).status == "submitted"
    assert git(remote, "rev-parse", task.branch) == git(project_repo, "rev-parse", task.branch)


def test_merge_dispatches_released_dependent_only(
    ctx: Ctx, project_repo: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from coban import tmux

    def deny_tmux(*args: Any, **kwargs: Any) -> None:
        raise PermissionError("tmux unavailable")

    monkeypatch.setattr(tmux, "ensure_session", deny_tmux)
    write_agent(ctx.ws.root, "dev", "true")
    parent = _approved_merge_task(ctx, project_repo)
    released = TaskService.create(ctx, "api", "Released", agent="dev", depends_on=[parent.id])
    draft = TaskService.create(ctx, "api", "Held", agent="dev", depends_on=[parent.id])
    DispatchService.dispatch(ctx, released.id)
    assert TaskService.task(ctx.store, released.id).status == "todo"
    assert SheepService.runs(ctx.store) == []
    MergeService.merge(ctx, parent.id)
    assert TaskService.task(ctx.store, released.id).status == "running"
    assert TaskService.task(ctx.store, draft.id).status == "draft"
    assert not SheepService.live_runs(ctx.store, draft.id)


@pytest.mark.parametrize("strategy", ["local", "pr"])
def test_merge_refuses_staged_inputs_in_an_earlier_commit(ctx: Ctx, project_repo: Path, strategy: str) -> None:
    ctx.ws.edit_config(lambda cfg: cfg["merge"].update(strategy=strategy))
    task = _approved_merge_task(ctx, project_repo)
    worktree = Path(task.worktree)
    staged = worktree / ".coban-task/private.md"
    staged.parent.mkdir()
    staged.write_text("staged input")
    git(worktree, "add", "-f", ".coban-task/private.md")
    git(worktree, "-c", "core.hooksPath=/dev/null", "commit", "-qm", "add staged input")
    git(worktree, "rm", ".coban-task/private.md")
    git(worktree, "commit", "-qm", "remove staged input")
    target = git(project_repo, "rev-parse", "main")

    assert "contains files in .coban-task/" in MergeService.merge(ctx, task.id, force=True)
    assert TaskService.task(ctx.store, task.id).status == "blocked"
    assert git(project_repo, "rev-parse", "main") == target
