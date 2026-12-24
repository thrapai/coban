"""Tests for tasks."""

from pathlib import Path

import pytest

from coban import gitops
from coban.config import (
    ConfigError,
)
from coban.core.context import Ctx
from coban.core.dispatch.service import DispatchService
from coban.core.errors import UserInputError
from coban.core.tasks.service import TaskService
from coban.store import StateError
from tests.conftest import git, write_agent


def test_cancel_preserves_worktree_when_processes_survive(
    ctx: Ctx, project_repo: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import subprocess

    from coban import tmux
    from coban.core.sheep.service import SheepService

    task = TaskService.create(ctx, "api", "Unstoppable")
    wt = ctx.ws.worktrees_dir / "api" / f"T-{task.id}"
    gitops.worktree_add(project_repo, wt, f"coban/T-{task.id}", "main")
    TaskService.set_status(ctx.store, task.id, "running", force=True, worktree=str(wt))
    run = SheepService.add_run(ctx.store, task.id, "dev", "worker", "shell", "unstoppable")
    SheepService.update_run(ctx.store, run.id, target="s:w")
    with subprocess.Popen(["sleep", "60"]) as child:
        try:
            with monkeypatch.context() as sandbox:
                sandbox.setattr(tmux, "tmux", lambda *args, **kwargs: f"{child.pid}\t0")
                sandbox.setattr(tmux.os, "kill", lambda *args: None)
                ticks = iter(range(100))
                sandbox.setattr(tmux.time, "monotonic", lambda: next(ticks))
                with pytest.raises(tmux.TmuxError, match="cleanup is unsafe"):
                    TaskService.cancel(ctx, task.id)
            assert (wt / ".git").is_file()
            assert TaskService.task(ctx.store, task.id).status == "running"
            assert SheepService.run(ctx.store, run.id).state != "exited"
        finally:
            child.kill()


@pytest.mark.e2e
@pytest.mark.parametrize("ignore_term", [False, True])
@pytest.mark.parametrize("self_cancel", [False, True])
def test_cancel_waits_for_sheep_children_before_cleanup(
    ctx: Ctx, project_repo: Path, has_tmux: None, monkeypatch: pytest.MonkeyPatch, ignore_term: bool,
    self_cancel: bool,
) -> None:
    import os
    import shlex

    from coban import tmux
    from coban.core.sheep.service import SheepService
    from tests.conftest import wait_for

    pidfile = ctx.ws.root / "child.pid"
    trap = "trap '' TERM HUP; " if ignore_term else "trap '' HUP; "
    command = shlex.quote(trap + "echo $$ > " + str(pidfile) + "; exec sleep 600")
    write_agent(ctx.ws.root, "dev", f"bash -c {command} &\nwait")
    task = TaskService.create(ctx, "api", "Cancel child", agent="dev")
    wt = ctx.ws.worktrees_dir / "api" / f"T-{task.id}"
    gitops.worktree_add(project_repo, wt, f"coban/T-{task.id}", "main")
    task = TaskService.set_status(ctx.store, task.id, "running", force=True, worktree=str(wt))
    run = SheepService.start(ctx, task, "dev", "worker", "Sleep")
    wait_for(pidfile.exists)
    child = int(pidfile.read_text())
    original_remove = gitops.worktree_remove

    def remove(repo: Path, path: Path) -> None:
        stat = Path(f"/proc/{child}/stat")
        assert not stat.exists() or stat.read_text().rsplit(")", 1)[1].split()[0] == "Z"
        original_remove(repo, path)

    monkeypatch.setattr(gitops, "worktree_remove", remove)
    try:
        if self_cancel:
            monkeypatch.setenv("COBAN_RUN", run.name)
        result = TaskService.cancel(ctx, task.id)
        if self_cancel:
            assert "deferred" in result.cleanup_message
            assert wt.exists()
            wait_for(lambda: not tmux.window_exists(run.target))
            monkeypatch.delenv("COBAN_RUN")
            from coban.core.bubi import BubiService

            BubiService.run_pass(ctx)
        assert not wt.exists()
        assert not tmux.window_exists(run.target)
    finally:
        try:
            os.kill(child, 9)
        except ProcessLookupError:
            pass


def test_task_ignores_review_effort_without_reviewer(ctx: Ctx) -> None:
    write_agent(ctx.ws.root, "dev", "true", extra="reviewed_by: none\n")
    task = TaskService.create(ctx, "api", "Task", agent="dev", review_effort="high")
    assert task.review_effort == "high"
    assert TaskService.edit(ctx, task.id, review_effort="low").review_effort == "low"


@pytest.mark.parametrize("status", ["draft", "todo", "blocked", "failed", "running"])
@pytest.mark.parametrize("field", ["effort", "review_effort"])
def test_clear_task_effort(ctx: Ctx, status: str, field: str) -> None:
    write_agent(ctx.ws.root, "dev", "true")
    task = TaskService.create(ctx, "api", "Task", agent="dev", effort="high", review_effort="high")
    ctx.store.x("UPDATE tasks SET status=? WHERE id=?", status, task.id)
    if status == "running":
        with pytest.raises(StateError, match="only change before"):
            TaskService.edit(ctx, task.id, **{field: "default"})
        assert TaskService.task(ctx.store, task.id)[field] == "high"
    else:
        assert TaskService.edit(ctx, task.id, **{field: "default"})[field] is None


@pytest.mark.parametrize("field,level,allowed", [
    ("effort", "high", "low, medium"),
    ("effort", "max", "low, medium"),
    ("review_effort", "low", "medium, high"),
    ("review_effort", "max", "medium, high"),
])
@pytest.mark.parametrize("reviewed_by", [None, "specialist"])
def test_task_rejects_disallowed_effort(ctx: Ctx, field: str, level: str,
                                      allowed: str, reviewed_by: str | None) -> None:
    reviewer = reviewed_by or "reviewer"
    write_agent(ctx.ws.root, reviewer, "true", role="reviewer", extra="efforts: [medium, high]\n")
    extra = "efforts: [low, medium]\n"
    if reviewed_by:
        extra += f"reviewed_by: {reviewed_by}\n"
    write_agent(ctx.ws.root, "dev", "true", extra=extra)
    with pytest.raises(ConfigError, match=f"{field}.*allowed levels: {allowed}"):
        TaskService.create(ctx, "api", "Task", agent="dev", **{field: level})
    assert TaskService.tasks(ctx.store) == []
    task = TaskService.create(ctx, "api", "Task", agent="dev")
    with pytest.raises(ConfigError, match=f"{field}.*allowed levels: {allowed}"):
        TaskService.edit(ctx, task.id, **{field: level})
    assert TaskService.task(ctx.store, task.id)[field] is None
    task = TaskService.edit(ctx, task.id, effort="low", review_effort="high")
    assert (task.effort, task.review_effort) == ("low", "high")


@pytest.mark.parametrize("status", ["draft", "todo", "blocked", "failed", "running", "in_review"])
@pytest.mark.parametrize("field", ["effort", "review_effort"])
def test_edit_effort_only_when_stopped(ctx: Ctx, status: str, field: str) -> None:
    write_agent(ctx.ws.root, "dev", "true")
    task = TaskService.create(ctx, "api", "Task", agent="dev", effort="low", review_effort="medium")
    assert (task.effort, task.review_effort) == ("low", "medium")
    TaskService.set_status(ctx.store, task.id, status, force=True)
    if status in ("running", "in_review"):
        with pytest.raises(StateError, match=f"is {status}"):
            TaskService.edit(ctx, task.id, **{field: "high"})
    else:
        assert TaskService.edit(ctx, task.id, **{field: "high"})[field] == "high"


def test_changing_agent_revalidates_efforts(ctx: Ctx) -> None:
    write_agent(ctx.ws.root, "dev", "true")
    write_agent(ctx.ws.root, "limited", "true", extra="efforts: [low]\n")
    task = TaskService.create(ctx, "api", "Task", agent="dev", effort="high")
    with pytest.raises(ConfigError, match="allowed levels: low"):
        TaskService.edit(ctx, task.id, agent="limited")
    assert TaskService.task(ctx.store, task.id).agent == "dev"


@pytest.mark.parametrize("status", ["draft", "todo", "blocked", "failed", "in_review", "approved"])
def test_add_owns_reserves_claims_only_for_active_tasks(ctx: Ctx, status: str) -> None:
    task = TaskService.create(ctx, "api", "Widen", owns=["src/**"], status=status)
    if status in ("in_review", "approved"):
        DispatchService.add_claims(ctx.store, task.id, task.project, task.owns)

    updated = TaskService.edit(ctx, task.id, add_owns=["docs/**", "docs/**", "src/**"])
    assert updated.owns == ["src/**", "docs/**"]
    expected_claims = updated.owns if status in ("in_review", "approved") else []
    assert DispatchService.task_claims(ctx.store, task.id) == expected_claims


@pytest.mark.parametrize(("existing", "requested", "overlap"), [
    ("guide.*", "*.md", "docs/guide.md"),
    ("future/**/*.py", "future/**/*.py", "future/"),
])
def test_add_owns_refuses_conflict_without_partial_edit(
    ctx: Ctx, existing: str, requested: str, overlap: str,
) -> None:
    task = TaskService.create(ctx, "api", "Widen", owns=["src/**"], status="running")
    other = TaskService.create(ctx, "api", "Other", owns=[existing], status="running")
    for item in (task, other):
        DispatchService.add_claims(ctx.store, item.id, item.project, item.owns)

    with pytest.raises(StateError, match=rf"T-{other.id}.*{overlap}"):
        TaskService.edit(ctx, task.id, add_owns=["new.txt", requested], title="Refused")

    saved = TaskService.task(ctx.store, task.id)
    assert (saved.title, saved.owns) == ("Widen", ["src/**"])
    assert DispatchService.task_claims(ctx.store, task.id) == ["src/**"]


@pytest.mark.parametrize("status", ["merged", "cancelled"])
def test_add_owns_refuses_terminal_tasks(ctx: Ctx, status: str) -> None:
    task = TaskService.create(ctx, "api", "Finished", status=status)
    with pytest.raises(StateError, match=rf"T-{task.id} is {status}"):
        TaskService.edit(ctx, task.id, add_owns=["docs/**"])


@pytest.mark.parametrize("options,message", [
    ({"add_owns": ["!src/**"]}, "exclusion"),
    ({"add_owns": ["docs/**"], "owns": []}, "together"),
])
def test_add_owns_cannot_remove_patterns(ctx: Ctx, options: dict[str, list[str]], message: str) -> None:
    task = TaskService.create(ctx, "api", "Widen", owns=["src/**"])
    with pytest.raises(UserInputError, match=message):
        TaskService.edit(ctx, task.id, **options)
    assert TaskService.task(ctx.store, task.id).owns == ["src/**"]


def test_cli_add_owns_allows_host_commit_on_task_done(
    ctx: Ctx, project_repo: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from typer.testing import CliRunner

    from coban.cli import app
    from coban.core.outbox.service import OutboxService
    from coban.core.sheep.service import SheepService
    from tests.helpers import _approved_merge_task

    task = _approved_merge_task(ctx, project_repo)
    TaskService.set_status(ctx.store, task.id, "running", force=True)
    sheep = SheepService.add_run(ctx.store, task.id, "dev", "worker", "claude", "worker-session")
    registration = OutboxService.register(ctx.store, sheep.id)
    SheepService.update_run(ctx.store, sheep.id, state="idle")
    (registration.worktree / "docs/guide.md").write_text("Updated guide\n")
    runner = CliRunner()
    task_id = f"T-{task.id}"

    replaced = runner.invoke(app, ["task", "edit", task_id, "--owns", "docs/**"])
    assert isinstance(replaced.exception, StateError)
    assert "only change before" in str(replaced.exception)
    added = runner.invoke(app, ["task", "edit", task_id, "--add-owns", "docs/**,README.md"])
    assert added.exit_code == 0, added.output
    expected = ["src/**", "docs/**", "README.md"]
    assert TaskService.task(ctx.store, task.id).owns == expected
    assert DispatchService.task_claims(ctx.store, task.id) == expected

    monkeypatch.setenv("COBAN_RUN", sheep.name)
    monkeypatch.setenv("COBAN_OUTBOX", str(registration.path))
    monkeypatch.chdir(registration.worktree)
    done = runner.invoke(app, ["task", "done", "--summary", "docs(api): update guide"])
    assert done.exit_code == 0, done.output
    OutboxService.drain(ctx)
    assert TaskService.task(ctx.store, task.id).status == "in_review"
    assert git(registration.worktree, "show", "--format=", "--name-only", "HEAD") == "docs/guide.md"


@pytest.mark.parametrize("commits", [0, 3])
@pytest.mark.parametrize("frontend", ["cli", "mcp"])
def test_cancel_cleans_worktree_preserving_commits(
    ctx: Ctx, project_repo: Path, commits: int, frontend: str,
) -> None:
    from typer.testing import CliRunner

    from coban import mcp_server
    from coban.cli import app

    task = TaskService.create(ctx, "api", "Cancel")
    branch = f"coban/T-{task.id}"
    wt = ctx.ws.worktrees_dir / "api" / f"T-{task.id}"
    base = git(project_repo, "rev-parse", "HEAD")
    gitops.worktree_add(project_repo, wt, branch, base)
    for index in range(commits):
        git(wt, "commit", "--allow-empty", "-qm", f"work {index}")
    TaskService.update_task(ctx.store, task.id, worktree=str(wt), branch=branch, base_commit=base)
    if frontend == "cli":
        result = CliRunner().invoke(app, ["task", "cancel", f"T-{task.id}"])
        assert result.exit_code == 0, result.output
        output = result.output
    else:
        output = mcp_server.cancel_task(f"T-{task.id}")
    assert not wt.exists()
    assert not wt.parent.exists()
    assert gitops.ok(project_repo, "show-ref", "--verify", f"refs/heads/{branch}") == bool(commits)
    if commits:
        assert f"branch {branch} kept: {commits} commits" in output


@pytest.mark.parametrize("action", ["merge", "mark_merged", "cancel", "markdown_cancel"])
def test_terminal_tasks_prune_only_their_locks(ctx: Ctx, project_repo: Path, action: str) -> None:
    from coban.core.merge.service import MergeService
    from tests.helpers import _approved_merge_task

    task = _approved_merge_task(ctx, project_repo) if action == "merge" else TaskService.create(ctx, "api", "Finish")
    backlog = [TaskService.create(ctx, "api", status, status=status) for status in ("merged", "cancelled")]
    active = TaskService.create(ctx, "api", "Still active")
    removable = [
        ctx.ws.state_dir / f"{prefix}-{item.id}.lock"
        for item in [task, *backlog] for prefix in ("launch", "review", "checks")
    ]
    retained = [ctx.ws.state_dir / name for name in ("bubi.lock", "dispatch.lock", "checks-launch.lock")]
    retained += [ctx.ws.state_dir / f"{prefix}-{active.id}.lock" for prefix in ("launch", "review", "checks")]
    for path in removable + retained:
        path.touch()
    if action == "merge":
        MergeService.merge(ctx, task.id)
    elif action == "mark_merged":
        TaskService.set_status(ctx.store, task.id, "submitted", force=True)
        MergeService.mark_merged(ctx, task.id)
    elif action == "cancel":
        TaskService.cancel(ctx, task.id)
    else:
        path = next(ctx.ws.tasks_dir.glob(f"*/T-{task.id}*.md"))
        path.write_text(path.read_text().replace("status: draft", "status: cancelled"))
        TaskService.import_changes(ctx)
    assert TaskService.task(ctx.store, task.id).status in ("merged", "cancelled")
    assert not any(path.exists() for path in removable)
    assert all(path.exists() for path in retained)
    TaskService.prune_terminal_locks(ctx)


def _configure_profiles(ctx: Ctx) -> None:
    ctx.ws.edit_config(lambda config: config.update(
        profiles={
            "codex": {"runtime": "codex", "model": "gpt-6.2-sol", "effort": "medium",
                      "efforts": ["low", "medium", "high", "xhigh"]},
            "neon": {"runtime": "agy", "model": "gemini-4-neon", "efforts": []},
            "opus": {"runtime": "claude", "model": "claude-opus-5-5", "effort": "high",
                     "efforts": ["medium", "high", "max"]},
            "fast": {"runtime": "claude", "model": "claude-sonnet-5", "effort": "low",
                     "efforts": ["low", "medium"]},
        },
        defaults={"worker": "codex", "qa": "neon", "reviewer": "opus"},
    ))
    (ctx.ws.root / "agents/dev.md").write_text("---\nrole: worker\n---\nWork\n")
    (ctx.ws.root / "agents/qa.md").write_text("---\nrole: qa\n---\nVerify\n")
    (ctx.ws.root / "agents/docs.md").write_text("---\nrole: worker\nprofile: fast\n---\nWrite docs\n")
    (ctx.ws.root / "agents/reviewer.md").write_text("---\nrole: reviewer\n---\nReview\n")


def test_task_profile_and_effort_resolution_across_create_edit_dispatch_retry(
    ctx: Ctx, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _configure_profiles(ctx)

    with pytest.raises(ConfigError, match="unknown profile 'missing'"):
        TaskService.create(ctx, "api", "Bad profile", agent="dev", profile="missing")
    with pytest.raises(ConfigError, match="unknown profile 'missing'"):
        TaskService.create(ctx, "api", "Bad review profile", agent="dev", review_profile="missing")
    with pytest.raises(ConfigError, match="effort 'low' for profile 'neon' is not allowed"):
        TaskService.create(ctx, "api", "Unsupported QA effort", agent="qa", effort="low")
    with pytest.raises(ConfigError, match="effort 'high' for profile 'fast' is not allowed"):
        TaskService.create(ctx, "api", "Unsupported hint effort", agent="docs", effort="high")
    with pytest.raises(ConfigError, match="review_effort 'max' for profile 'fast' is not allowed"):
        TaskService.create(ctx, "api", "Bad review effort", agent="dev", review_profile="fast", review_effort="max")

    qa_task = TaskService.create(ctx, "api", "QA check", agent="qa")
    assert qa_task.profile is None
    task = TaskService.create(
        ctx, "api", "Heavy work", agent="docs", profile="opus", effort="max", review_effort="max",
    )
    assert (task.profile, task.effort, task.review_effort) == ("opus", "max", "max")

    with pytest.raises(ConfigError, match="effort 'max' for profile 'fast' is not allowed"):
        TaskService.edit(ctx, task.id, profile="fast")
    with pytest.raises(ConfigError, match="effort 'max' for profile 'fast' is not allowed"):
        TaskService.edit(ctx, task.id, profile="default")
    with pytest.raises(ConfigError, match="review_effort 'max' for profile 'fast' is not allowed"):
        TaskService.edit(ctx, task.id, review_profile="fast")
    assert TaskService.task(ctx.store, task.id).profile == "opus"

    edited = TaskService.edit(ctx, task.id, profile="fast", effort="low", review_profile="fast", review_effort="medium")
    assert (edited.profile, edited.effort, edited.review_profile, edited.review_effort) == (
        "fast", "low", "fast", "medium",
    )
    overridden = TaskService.edit(ctx, task.id, runtime="codex", review_runtime="claude")
    assert (overridden.runtime, overridden.profile, overridden.review_runtime, overridden.review_profile) == (
        "codex", None, "claude", None,
    )
    restored = TaskService.edit(ctx, task.id, profile="fast", review_profile="fast")
    assert (restored.runtime, restored.profile, restored.review_runtime, restored.review_profile) == (
        None, "fast", None, "fast",
    )
    cleared = TaskService.edit(ctx, restored.id, profile="default", review_profile="")
    assert (cleared.runtime, cleared.profile, cleared.review_runtime, cleared.review_profile) == (
        None, None, None, None,
    )

    monkeypatch.setattr(DispatchService, "_dispatch", lambda *args: [])
    with pytest.raises(UserInputError, match="profile override requires selected task IDs"):
        DispatchService.dispatch(ctx, profile="opus")
    with pytest.raises(ConfigError, match="effort 'low' for profile 'opus' is not allowed"):
        DispatchService.dispatch(ctx, only=task.id, profile="opus")
    assert TaskService.task(ctx.store, task.id).status == "draft"

    # Explicit runtime override during dispatch clears any stored profile, and vice versa.
    TaskService.edit(ctx, task.id, profile="fast")
    DispatchService.dispatch(ctx, only=task.id, runtime="codex")
    dispatched = TaskService.task(ctx.store, task.id)
    assert (dispatched.status, dispatched.runtime, dispatched.profile) == ("todo", "codex", None)
    DispatchService.dispatch(ctx, only=task.id, profile="fast")
    reprofiled = TaskService.task(ctx.store, task.id)
    assert (reprofiled.runtime, reprofiled.profile) == (None, "fast")

    TaskService.set_status(ctx.store, task.id, "running", force=True)
    with pytest.raises(StateError, match="profile.*only change before"):
        TaskService.edit(ctx, task.id, profile="codex")
    with pytest.raises(StateError, match="review_profile.*only change before"):
        TaskService.edit(ctx, task.id, review_profile="opus")

    TaskService.set_status(ctx.store, task.id, "blocked", force=True)
    with pytest.raises(ConfigError, match="effort 'low' for profile 'neon' is not allowed"):
        TaskService.retry(ctx, task.id, profile="neon")
    retried = TaskService.retry(ctx, task.id, profile="codex", review_profile="opus")
    assert (retried.status, retried.profile, retried.review_profile) == ("todo", "codex", "opus")
