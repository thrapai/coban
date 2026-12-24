"""Tests for review."""

import json
import subprocess
import time
from pathlib import Path
from typing import Any

import pytest
from ruamel.yaml.scalarstring import DoubleQuotedScalarString

from coban.core.bubi import BubiService
from coban.core.context import Ctx
from coban.core.dispatch.service import DispatchService
from coban.core.inbox.service import InboxService
from coban.core.outbox.models import OutboxRegistration, OutboxResult
from coban.core.outbox.service import OutboxService
from coban.core.outbox.types import OutboxAction
from coban.core.review.service import ReviewService
from coban.core.sheep.service import SheepService
from coban.core.tasks.service import TaskService
from coban.runtimes.base import LaunchSpec, TmuxRuntime
from coban.store import Rec
from tests.conftest import git, write_agent
from tests.helpers import _approved_merge_task


def _claude_worker(ctx: Ctx, repo: Path, *, owns: list[str] | None = None) -> OutboxRegistration:
    task = _approved_merge_task(ctx, repo)
    if owns is not None:
        TaskService.update_task(ctx.store, task.id, owns=owns)
        DispatchService.release_claims(ctx.store, task.id)
        DispatchService.add_claims(ctx.store, task.id, task.project, owns)
    TaskService.set_status(ctx.store, task.id, "running", force=True)
    run = SheepService.add_run(ctx.store, task.id, "dev", "worker", "claude", "worker-session")
    return OutboxService.register(ctx.store, run.id)


def test_host_commits_claude_submission_after_stop(
    ctx: Ctx, project_repo: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    registration = _claude_worker(ctx, project_repo)
    wt = registration.worktree
    initial = git(wt, "rev-parse", "HEAD")
    main = git(project_repo, "rev-parse", "main")
    SheepService.update_run(ctx.store, registration.run_id, state="working", target="s:w")
    monkeypatch.setattr(TmuxRuntime, "is_alive", lambda self, handle: True)
    app = wt / "src/app.py"
    app.rename(wt / "src/[new name].py")
    (wt / "src/[new name].py").write_text("print('renamed')\n")
    placeholder = wt / ".gitmodules"
    placeholder.touch()
    message = "fix(api): rename the app\n\nUse the new entry point."
    request_id = OutboxService.enqueue(registration.path, OutboxAction.TASK_DONE, summary=message)

    OutboxService.drain(ctx)
    assert OutboxService.receipt(ctx.store, registration.run_id, request_id) is None
    assert git(wt, "rev-parse", "HEAD") == initial

    placeholder.unlink()
    OutboxService.enqueue(registration.path, OutboxAction.CLAUDE_STOP)
    OutboxService.drain(ctx)
    OutboxService.drain(ctx)

    result = OutboxResult.model_validate_json(OutboxService.receipt(ctx.store, registration.run_id, request_id) or "")
    assert result.accepted, result.message
    head = git(wt, "rev-parse", "HEAD")
    assert git(wt, "rev-parse", "HEAD^") == initial
    assert git(wt, "log", "-1", "--format=%B") == message
    assert git(wt, "diff", "--name-only", initial, head).splitlines() == ["src/[new name].py", "src/app.py"]
    assert git(project_repo, "rev-parse", "main") == main
    assert git(wt, "status", "--porcelain") == ""
    assert ctx.store.get(f"review.submission.{registration.task_id}") == head
    assert TaskService.task(ctx.store, registration.task_id).status == "in_review"


def test_host_commit_leaves_unowned_untracked_files_out_of_submission(ctx: Ctx, project_repo: Path) -> None:
    ctx.ws.edit_config(lambda cfg: cfg.update(ownership="strict"))
    registration = _claude_worker(ctx, project_repo)
    worktree = registration.worktree
    (worktree / "src/new.py").write_text("print('owned')\n")
    generated = worktree / "build output" / "metadata.txt"
    generated.parent.mkdir()
    generated.write_text("generated\n")
    request_id = OutboxService.enqueue(registration.path, OutboxAction.TASK_DONE, summary="fix(api): update app")

    OutboxService.drain(ctx)

    result = OutboxResult.model_validate_json(OutboxService.receipt(ctx.store, registration.run_id, request_id) or "")
    assert result.accepted, result.message
    assert "left out (untracked, not owned)" in result.message
    assert "build output/metadata.txt" in result.message
    assert git(worktree, "diff", "--name-only", "HEAD^", "HEAD") == "src/new.py"
    assert generated.read_text() == "generated\n"
    assert TaskService.task(ctx.store, registration.task_id).status == "in_review"


def test_submission_ignores_generated_files(ctx: Ctx, project_repo: Path) -> None:
    """Caches cannot become claims, block submission, or enter the host commit."""
    ctx.ws.edit_config(lambda cfg: cfg.update(ownership="auto"))
    registration = _claude_worker(ctx, project_repo)
    wt = registration.worktree
    (wt / "src/app.py").write_text("print('updated')\n")
    generated_paths = [
        "src/__pycache__/cached",
        "src/app.pyc",
        ".pytest_cache/value",
        "docs/.mypy_cache/value",
        ".ruff_cache/value",
        "client/node_modules/.cache/value",
    ]
    for path in generated_paths:
        generated = wt / path
        generated.parent.mkdir(parents=True, exist_ok=True)
        generated.write_text("cache\n")
    git(wt, "add", "-f", "--", "src/app.pyc")
    request_id = OutboxService.enqueue(registration.path, OutboxAction.TASK_DONE, summary="fix(api): update app")

    OutboxService.drain(ctx)

    result = OutboxResult.model_validate_json(OutboxService.receipt(ctx.store, registration.run_id, request_id) or "")
    assert result.accepted, result.message
    assert git(wt, "diff", "--name-only", "HEAD^", "HEAD") == "src/app.py"
    assert DispatchService.task_claims(ctx.store, registration.task_id) == ["src/**"]
    assert all((wt / path).read_text() == "cache\n" for path in generated_paths)


def test_committed_worker_can_submit_with_generated_files_under_another_claim(ctx: Ctx, project_repo: Path) -> None:
    """A committed worker can submit even when another task claims the cache's parent."""
    ctx.ws.edit_config(lambda cfg: cfg.update(ownership="strict"))
    other = TaskService.create(ctx, "api", "Docs task", owns=["docs/**"])
    DispatchService.add_claims(ctx.store, other.id, other.project, other.owns)
    task = _approved_merge_task(ctx, project_repo)
    TaskService.set_status(ctx.store, task.id, "running", force=True)
    worker = SheepService.add_run(ctx.store, task.id, "dev", "worker", "codex", "test")
    cache = Path(task.worktree) / "docs" / "__pycache__"
    cache.mkdir()
    (cache / "generated").touch()

    ReviewService.task_done(ctx, worker, "submitted")

    assert TaskService.task(ctx.store, task.id).status == "in_review"
    assert ReviewService.violations(ctx, TaskService.task(ctx.store, task.id)) == []


@pytest.mark.parametrize(("path", "owns", "message", "reason"), [
    ("README.md", ["src/**"], "fix(api): update the app", "outside this task's claims"),
    (".coban-task/private", ["**"], "fix(api): update the app", "Coban internal path"),
    ("src/app.py", ["src/**"], "Update the app", "Conventional Commit"),
    ("src/app.py", ["src/**"], "fix(api): update the app\n\nCo-authored-by: Agent", "trailers"),
])
def test_host_commit_rejects_unowned_files_internal_files_and_invalid_messages(
    ctx: Ctx, project_repo: Path, path: str, owns: list[str], message: str, reason: str,
) -> None:
    ctx.ws.edit_config(lambda cfg: cfg.update(ownership="strict"))
    registration = _claude_worker(ctx, project_repo, owns=owns)
    wt = registration.worktree
    initial = git(wt, "rev-parse", "HEAD")
    changed = wt / path
    changed.write_text("changed\n")
    if path.startswith(".coban-task/"):
        git(wt, "add", "-f", "--", path)
    before = git(wt, "status", "--porcelain")
    request_id = OutboxService.enqueue(registration.path, OutboxAction.TASK_DONE, summary=message)

    OutboxService.drain(ctx)

    result = OutboxResult.model_validate_json(OutboxService.receipt(ctx.store, registration.run_id, request_id) or "")
    assert not result.accepted and reason in result.message
    assert git(wt, "rev-parse", "HEAD") == initial
    assert git(wt, "status", "--porcelain") == before
    assert TaskService.task(ctx.store, registration.task_id).status == "running"


def test_host_commit_auto_mode_claims_tracked_and_untracked_edits(ctx: Ctx, project_repo: Path) -> None:
    ctx.ws.edit_config(lambda cfg: cfg.update(ownership="auto"))
    registration = _claude_worker(ctx, project_repo, owns=[])
    worktree = registration.worktree
    (worktree / "README.md").write_text("# updated\n")
    (worktree / "docs/new.md").write_text("new guide\n")
    request_id = OutboxService.enqueue(registration.path, OutboxAction.TASK_DONE, summary="docs(api): update docs")

    OutboxService.drain(ctx)

    result = OutboxResult.model_validate_json(OutboxService.receipt(ctx.store, registration.run_id, request_id) or "")
    assert result.accepted, result.message
    assert sorted(git(worktree, "diff", "--name-only", "HEAD^", "HEAD").splitlines()) == ["README.md", "docs/new.md"]
    assert sorted(DispatchService.task_claims(ctx.store, registration.task_id)) == ["README.md", "docs/new.md"]
    assert git(worktree, "status", "--porcelain") == ""
    assert TaskService.task(ctx.store, registration.task_id).status == "in_review"


@pytest.mark.parametrize("path", ["docs/guide.md", "docs/new.md"])
def test_host_commit_auto_mode_rejects_path_owned_by_another_task(
    ctx: Ctx, project_repo: Path, path: str,
) -> None:
    ctx.ws.edit_config(lambda cfg: cfg.update(ownership="auto"))
    other = TaskService.create(ctx, "api", "Docs task", owns=["docs/**"])
    DispatchService.add_claims(ctx.store, other.id, "api", ["docs/**"])
    registration = _claude_worker(ctx, project_repo, owns=[])
    worktree = registration.worktree
    initial = git(worktree, "rev-parse", "HEAD")
    (worktree / "README.md").write_text("# updated\n")
    (worktree / path).write_text("changed\n")
    request_id = OutboxService.enqueue(registration.path, OutboxAction.TASK_DONE, summary="docs(api): update docs")

    OutboxService.drain(ctx)

    result = OutboxResult.model_validate_json(OutboxService.receipt(ctx.store, registration.run_id, request_id) or "")
    assert not result.accepted
    assert f"{path} is owned by T-{other.id}" in result.message
    assert git(worktree, "rev-parse", "HEAD") == initial
    assert DispatchService.task_claims(ctx.store, registration.task_id) == []
    assert TaskService.task(ctx.store, registration.task_id).status == "running"


def test_host_commit_off_mode_allows_unowned_and_other_tasks_paths(ctx: Ctx, project_repo: Path) -> None:
    ctx.ws.edit_config(lambda cfg: cfg.update(ownership=DoubleQuotedScalarString("off")))
    other = TaskService.create(ctx, "api", "Docs task", owns=["docs/**"])
    DispatchService.add_claims(ctx.store, other.id, "api", ["docs/**"])
    registration = _claude_worker(ctx, project_repo, owns=[])
    worktree = registration.worktree
    (worktree / "docs/guide.md").write_text("updated\n")
    (worktree / "notes.txt").write_text("notes\n")
    request_id = OutboxService.enqueue(registration.path, OutboxAction.TASK_DONE, summary="docs(api): update notes")

    OutboxService.drain(ctx)

    result = OutboxResult.model_validate_json(OutboxService.receipt(ctx.store, registration.run_id, request_id) or "")
    assert result.accepted, result.message
    assert sorted(git(worktree, "diff", "--name-only", "HEAD^", "HEAD").splitlines()) == ["docs/guide.md", "notes.txt"]
    assert DispatchService.task_claims(ctx.store, registration.task_id) == []
    assert git(worktree, "status", "--porcelain") == ""
    assert TaskService.task(ctx.store, registration.task_id).status == "in_review"


def test_host_commit_strict_mode_honours_active_claims(ctx: Ctx, project_repo: Path) -> None:
    ctx.ws.edit_config(lambda cfg: cfg.update(ownership="strict"))
    registration = _claude_worker(ctx, project_repo, owns=[])
    DispatchService.add_claims(ctx.store, registration.task_id, "api", ["README.md", "docs/new.md"])
    worktree = registration.worktree
    (worktree / "README.md").write_text("# updated\n")
    (worktree / "docs/new.md").write_text("new guide\n")
    request_id = OutboxService.enqueue(registration.path, OutboxAction.TASK_DONE, summary="docs(api): update docs")

    OutboxService.drain(ctx)

    result = OutboxResult.model_validate_json(OutboxService.receipt(ctx.store, registration.run_id, request_id) or "")
    assert result.accepted, result.message
    assert sorted(git(worktree, "diff", "--name-only", "HEAD^", "HEAD").splitlines()) == ["README.md", "docs/new.md"]
    assert TaskService.task(ctx.store, registration.task_id).status == "in_review"


def test_host_commit_retries_the_receipt_without_creating_a_second_commit(
    ctx: Ctx, project_repo: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    registration = _claude_worker(ctx, project_repo)
    worktree = registration.worktree
    before = git(worktree, "rev-parse", "HEAD")
    (worktree / "src/app.py").write_text("print('fix')\n")
    request_id = OutboxService.enqueue(registration.path, OutboxAction.TASK_DONE, summary="fix(api): update app")

    def crash(*args: Any, **kwargs: Any) -> None:
        raise KeyboardInterrupt

    with monkeypatch.context() as interrupted:
        interrupted.setattr(TaskService, "update_task", crash)
        with pytest.raises(KeyboardInterrupt):
            OutboxService.drain(ctx)
    assert OutboxService.receipt(ctx.store, registration.run_id, request_id) is None
    assert TaskService.task(ctx.store, registration.task_id).status == "running"
    commit = git(worktree, "rev-parse", "HEAD")
    assert git(worktree, "rev-parse", "HEAD^") == before

    OutboxService.drain(ctx)

    result = OutboxResult.model_validate_json(OutboxService.receipt(ctx.store, registration.run_id, request_id) or "")
    assert result.accepted, result.message
    assert git(worktree, "rev-parse", "HEAD") == commit
    assert TaskService.task(ctx.store, registration.task_id).status == "in_review"


@pytest.mark.parametrize("resolve_conflict", [False, True])
def test_ownership_after_merging_target(ctx: Ctx, project_repo: Path, resolve_conflict: bool) -> None:
    ctx.ws.edit_config(lambda cfg: cfg.update(ownership="strict"))
    task = _approved_merge_task(ctx, project_repo)
    worktree = Path(task.worktree)
    if resolve_conflict:
        (worktree / "docs/guide.md").write_text("task version\n")
        git(worktree, "commit", "-qam", "edit guide on task branch")
    (project_repo / "docs/guide.md").write_text("target version\n")
    (project_repo / "docs/notes.md").write_text("target notes\n")
    git(project_repo, "add", "docs")
    git(project_repo, "commit", "-qm", "update docs on target")

    if resolve_conflict:
        with pytest.raises(subprocess.CalledProcessError):
            git(worktree, "merge", "--no-edit", "main")
        assert git(worktree, "diff", "--name-only", "--diff-filter=U") == "docs/guide.md"
        (worktree / "docs/guide.md").write_text("resolved version\n")
        git(worktree, "add", "docs/guide.md")
        git(worktree, "commit", "-qm", "resolve merge conflict")
    else:
        git(worktree, "merge", "--no-edit", "main")

    (project_repo / "README.md").write_text("# api updated after the merge\n")
    git(project_repo, "commit", "-qam", "update target readme")

    expected = ["docs/guide.md is outside this task's claims"] if resolve_conflict else []
    assert ReviewService.violations(ctx, task) == expected


def _outbox_review(
    ctx: Ctx, project_repo: Path, monkeypatch: pytest.MonkeyPatch, runtime: str = "shell",
) -> tuple[Rec, OutboxRegistration]:
    write_agent(ctx.ws.root, "dev", "true", extra="reviewed_by: reviewer\n")
    if runtime == "claude":
        (ctx.ws.root / "agents/reviewer.md").write_text("---\nruntime: claude\nrole: reviewer\n---\n")
    task = _approved_merge_task(ctx, project_repo)
    TaskService.set_status(ctx.store, task.id, "in_review", force=True, agent="dev")
    worker = SheepService.add_run(ctx.store, task.id, "dev", "worker", "shell", "worker-session")
    (project_repo / ".git/info/exclude").write_text("/.coban-task/\n")
    monkeypatch.setattr("coban.tmux.ensure_session", lambda *args: None)
    monkeypatch.setattr("coban.tmux.kill_window", lambda *args: None)
    monkeypatch.setattr(TmuxRuntime, "start", lambda self, spec: "s:reviewer")
    ReviewService.start_review(ctx, TaskService.task(ctx.store, task.id))
    reviewer = ReviewService.current_reviewer(ctx, task.id)
    if runtime == "claude":
        registration, = OutboxService.registrations(ctx.store)
        return worker, registration
    return worker, OutboxService.register(ctx.store, reviewer.id)


@pytest.mark.parametrize("stale", [None, "head", "new reviewer", "review round", "exited"])
def test_outbox_verdict_requires_the_active_reviewer_round_and_checked_commit(
    ctx: Ctx, project_repo: Path, monkeypatch: pytest.MonkeyPatch, stale: str | None,
) -> None:
    _, registration = _outbox_review(ctx, project_repo, monkeypatch)
    request_id = OutboxService.enqueue(registration.path, OutboxAction.REVIEW_APPROVE, notes="Looks good")
    if stale == "head":
        git(registration.worktree, "commit", "--allow-empty", "-qm", "move head")
    elif stale == "new reviewer":
        SheepService.add_run(ctx.store, registration.task_id, "reviewer", "reviewer", "shell", "replacement")
    elif stale == "review round":
        TaskService.set_status(ctx.store, registration.task_id, "in_review", review_round=registration.review_round + 1)
    elif stale == "exited":
        SheepService.update_run(ctx.store, registration.run_id, state="exited")

    OutboxService.drain(ctx)
    result = OutboxResult.model_validate_json(OutboxService.receipt(ctx.store, registration.run_id, request_id) or "")
    assert result.accepted == (stale is None)
    if stale:
        assert not ReviewService.reviews(ctx.store, registration.task_id)
        barks = InboxService.inbox(ctx.store, kind="bark")
        if stale in ("review round", "exited"):
            assert "round has ended" in result.message and not barks
        else:
            assert any("review approve rejected" in bark.body for bark in barks)
    else:
        verdict, = ReviewService.reviews(ctx.store, registration.task_id)
        assert verdict.notes == "Looks good"
        assert TaskService.task(ctx.store, registration.task_id).status == "approved"
        assert SheepService.run(ctx.store, registration.run_id).state == "exited"


@pytest.mark.parametrize("outcome", ["clean", "real edit", "owned untracked", "deadline"])
def test_claude_outbox_verdict_waits_for_the_turn_before_validating(
    ctx: Ctx, project_repo: Path, monkeypatch: pytest.MonkeyPatch, outcome: str,
) -> None:
    _, registration = _outbox_review(ctx, project_repo, monkeypatch, runtime="claude")
    monkeypatch.setattr(TmuxRuntime, "is_alive", lambda self, handle: True)
    placeholder = registration.worktree / ".gitmodules"
    placeholder.touch()
    request_id = OutboxService.enqueue(registration.path, OutboxAction.REVIEW_APPROVE, notes="Looks good")

    OutboxService.drain(ctx)

    assert OutboxService.receipt(ctx.store, registration.run_id, request_id) is None
    assert not ReviewService.reviews(ctx.store, registration.task_id)
    if outcome == "deadline":
        later = time.time() + 60
        monkeypatch.setattr(time, "time", lambda: later)
    else:
        placeholder.unlink()
        if outcome == "real edit":
            (registration.worktree / "src/app.py").write_text("print('uncommitted edit')\n")
        elif outcome == "owned untracked":
            (registration.worktree / "src/owned.py").write_text("print('uncommitted file')\n")
        OutboxService.enqueue(registration.path, OutboxAction.CLAUDE_STOP)
        OutboxService.drain(ctx)
    OutboxService.drain(ctx)

    result = OutboxResult.model_validate_json(OutboxService.receipt(ctx.store, registration.run_id, request_id) or "")
    accepted = outcome in ("clean", "deadline")
    assert result.accepted == accepted
    if outcome == "deadline":
        assert "left out (untracked, not owned): .gitmodules" in result.message
    elif not accepted:
        assert "no longer matches the checked review commit" in result.message
    assert TaskService.task(ctx.store, registration.task_id).status == ("approved" if accepted else "in_review")


def test_outbox_applies_changes_and_reports_requests_left_behind_by_round_bump(
    ctx: Ctx, project_repo: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    worker, registration = _outbox_review(ctx, project_repo, monkeypatch)
    first = OutboxService.enqueue(registration.path, OutboxAction.REVIEW_CHANGES, notes="Add an explanation.")
    second = OutboxService.enqueue(registration.path, OutboxAction.REVIEW_APPROVE, notes="Retract my feedback.")
    OutboxService.drain(ctx)
    assert OutboxResult.model_validate_json(OutboxService.receipt(ctx.store, registration.run_id, first) or "").accepted
    result = OutboxResult.model_validate_json(OutboxService.receipt(ctx.store, registration.run_id, second) or "")
    assert not result.accepted and "round has ended" in result.message
    assert not InboxService.inbox(ctx.store, kind="bark")
    task = TaskService.task(ctx.store, registration.task_id)
    assert task.review_round == registration.review_round + 1 and task.status == "running"
    feedback, = [
        item for item in InboxService.inbox(ctx.store, kind="note", status="answered") if item.run_id == worker.id
    ]
    assert "Add an explanation." in feedback.reply
    verdict, = ReviewService.reviews(ctx.store, task.id)
    assert verdict.notes == "Add an explanation."


@pytest.mark.parametrize("failure", [
    PermissionError("git blocked"), subprocess.CalledProcessError(1, "git"),
    TypeError("bad merge argument"), RuntimeError("merge bug"), IndexError("missing output"),
])
def test_automatic_merge_only_defers_expected_failures(
    ctx: Ctx, project_repo: Path, monkeypatch: pytest.MonkeyPatch, failure: Exception,
) -> None:
    task = _approved_merge_task(ctx, project_repo)
    task = TaskService.set_status(ctx.store, task.id, "in_review", force=True)
    ctx.ws.edit_config(lambda cfg: cfg["merge"].update(auto=True))
    original_run = subprocess.run

    def fail_merge(args: list[str], **kwargs: Any) -> subprocess.CompletedProcess:
        if "merge-base" in args:
            raise failure
        return original_run(args, **kwargs)

    monkeypatch.setattr(subprocess, "run", fail_merge)
    if isinstance(failure, (OSError, subprocess.SubprocessError)):
        assert "Bubi will merge" in ReviewService.approve(ctx, task, "lgtm", by="reviewer")
        assert TaskService.task(ctx.store, task.id).status == "approved"
        assert any(e.kind == "merge.deferred" for e in ctx.store.events(task_id=task.id))
    else:
        with pytest.raises(type(failure), match=str(failure)):
            ReviewService.approve(ctx, task, "lgtm", by="reviewer")
        assert not any(e.kind == "merge.deferred" for e in ctx.store.events(task_id=task.id))


def test_verdict_keeps_reviewer_live_until_recorded(ctx: Ctx, project_repo: Path) -> None:
    task = _approved_merge_task(ctx, project_repo)
    TaskService.set_status(ctx.store, task.id, "in_review", force=True)
    reviewer = SheepService.add_run(ctx.store, task.id, "reviewer", "reviewer", "shell", "test")
    SheepService.update_run(ctx.store, reviewer.id, state="working")
    observed: list[str] = []

    def observe(query: str) -> None:
        if query.startswith("INSERT INTO reviews"):
            observed.append(SheepService.run(ctx.store, reviewer.id).state)

    ctx.store.db.set_trace_callback(observe)
    try:
        ReviewService.verdict(ctx, reviewer, "approve", "lgtm")
    finally:
        ctx.store.db.set_trace_callback(None)
    assert observed == ["working"]
    assert SheepService.run(ctx.store, reviewer.id).state == "exited"
    assert TaskService.task(ctx.store, task.id).status == "approved"


@pytest.mark.parametrize("finished", [False, True])
def test_start_review_rechecks_current_state(
    ctx: Ctx, project_repo: Path, monkeypatch: pytest.MonkeyPatch, finished: bool,
) -> None:
    write_agent(ctx.ws.root, "dev", "true")
    task = _approved_merge_task(ctx, project_repo)
    stale = TaskService.set_status(ctx.store, task.id, "in_review", force=True, agent="dev")
    if finished:
        TaskService.set_status(ctx.store, task.id, "approved")
    else:
        SheepService.add_run(ctx.store, task.id, "reviewer", "reviewer", "shell", "test")
    before = SheepService.runs(ctx.store)
    monkeypatch.setattr("coban.tmux.ensure_session", lambda *args: None)
    monkeypatch.setattr(TmuxRuntime, "start", lambda self, spec: "s:reviewer")
    ReviewService.start_review(ctx, stale)
    assert SheepService.runs(ctx.store) == before
    assert not any(e.kind == "review.checks" for e in ctx.store.events(task_id=task.id))


@pytest.mark.parametrize("passes", [False, True])
@pytest.mark.parametrize("reviewed_by", [None, "none"])
def test_task_done_defers_checks_to_bubi(
    ctx: Ctx, project_repo: Path, monkeypatch: pytest.MonkeyPatch, passes: bool, reviewed_by: str | None,
) -> None:
    from typer.testing import CliRunner

    from coban.cli import app

    extra = f"reviewed_by: {reviewed_by}\n" if reviewed_by else ""
    write_agent(ctx.ws.root, "dev", "true", extra=extra)
    ctx.ws.edit_config(lambda cfg: cfg.update(max_parallel=1))
    ctx.ws.edit_config(lambda cfg: cfg["projects"][0].update(
        checks=["test -f src/ok.txt"]))
    task = _approved_merge_task(ctx, project_repo)
    task = TaskService.set_status(ctx.store, task.id, "running", force=True, agent="dev")
    worker = SheepService.add_run(ctx.store, task.id, "dev", "worker", "shell", "test")
    SheepService.update_run(ctx.store, worker.id, target="s:w", state="working")
    ready = TaskService.create(ctx, "api", "Ready for freed slot", agent="dev")
    TaskService.set_status(ctx.store, ready.id, "todo")
    if passes:
        (Path(task.worktree) / "src/ok.txt").touch()
        git(Path(task.worktree), "add", "src/ok.txt")
        git(Path(task.worktree), "commit", "-qm", "fix checks")
    original_run = subprocess.run

    def sandboxed_run(args: Any, **kwargs: Any) -> subprocess.CompletedProcess:
        if not isinstance(args, list) or args[0] != "git":
            raise PermissionError("uv cache is read-only and tmux sockets are unavailable")
        return original_run(args, **kwargs)

    with monkeypatch.context() as sandbox:
        sandbox.setenv("COBAN_RUN", worker.name)
        sandbox.setattr(subprocess, "run", sandboxed_run)
        result = CliRunner().invoke(app, ["task", "done", "--summary", "finished"])
    assert result.exit_code == 0, result.output
    assert "Bubi" in result.output
    assert TaskService.task(ctx.store, task.id).status == "in_review"
    assert TaskService.task(ctx.store, task.id).summary == "finished"
    assert SheepService.run(ctx.store, worker.id).state == "waiting_review"
    assert SheepService.live_runs(ctx.store, task.id, role="reviewer") == []
    assert ReviewService.reviews(ctx.store, task.id) == []
    assert not any(e.kind == "review.checks" for e in ctx.store.events(task_id=task.id))
    assert TaskService.task(ctx.store, ready.id).status == "todo"

    monkeypatch.setattr("coban.tmux.is_alive", lambda target: True)
    monkeypatch.setattr("coban.tmux.capture", lambda target, lines: "")
    monkeypatch.setattr("coban.tmux.paste", lambda target, text: None)
    monkeypatch.setattr("coban.tmux.ensure_session", lambda *args: None)
    monkeypatch.setattr(TmuxRuntime, "start", lambda self, spec: "s:reviewer")
    lines = BubiService.run_pass(ctx)
    assert any(line.startswith("review") for line in lines), lines
    assert TaskService.task(ctx.store, ready.id).status == "running"
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        BubiService.run_pass(ctx)
        checks = [e for e in ctx.store.events(task_id=task.id) if e.kind == "review.checks"]
        if checks and (SheepService.live_runs(ctx.store, task.id, role="reviewer")
                       or TaskService.task(ctx.store, task.id).status != "in_review"):
            break
    assert [json.loads(e.data)["passed"] for e in checks] == [passes]
    assert len(SheepService.live_runs(ctx.store, task.id, role="worker")) == 1
    if passes and reviewed_by == "none":
        assert TaskService.task(ctx.store, task.id).status == "approved"
        assert SheepService.live_runs(ctx.store, task.id, role="reviewer") == []
        review, = ReviewService.reviews(ctx.store, task.id)
        assert review.verdict == "approve" and review.notes == "no reviewer for agent dev"
        assert any("approved by config" in i.body for i in InboxService.inbox(ctx.store))
    elif passes:
        assert TaskService.task(ctx.store, task.id).status == "in_review"
        assert len(SheepService.live_runs(ctx.store, task.id, role="reviewer")) == 1
        assert ReviewService.reviews(ctx.store, task.id) == []
    else:
        assert TaskService.task(ctx.store, task.id).status == "running"
        assert TaskService.task(ctx.store, task.id).review_round == 1
        assert SheepService.live_runs(ctx.store, task.id, role="reviewer") == []
        assert [r.verdict for r in ReviewService.reviews(ctx.store, task.id)] == ["changes"]


@pytest.mark.parametrize("raises", [False, True])
def test_request_changes_trusts_stored_worker(
    ctx: Ctx, monkeypatch: pytest.MonkeyPatch, raises: bool,
) -> None:
    from coban import tmux

    write_agent(ctx.ws.root, "dev", "true")
    task = TaskService.create(ctx, "api", "Task", agent="dev")
    task = TaskService.set_status(ctx.store, task.id, "in_review", force=True)
    worker = SheepService.add_run(ctx.store, task.id, "dev", "worker", "shell", "test")
    SheepService.update_run(ctx.store, worker.id, target="s:w", state="waiting_review", nudges=2)

    def inaccessible_alive(target: str) -> bool:
        if raises:
            raise PermissionError("tmux socket blocked")
        return False

    def inaccessible_paste(target: str, text: str) -> None:
        raise PermissionError("tmux socket blocked")

    monkeypatch.setattr(tmux, "is_alive", inaccessible_alive)
    monkeypatch.setattr(tmux, "paste", inaccessible_paste)
    result = ReviewService.request_changes(ctx, task, "Fix this", by="reviewer")
    assert "Bubi" in result and worker.name in result
    assert [r.id for r in SheepService.live_runs(ctx.store, task.id, role="worker")] == [worker.id]
    assert SheepService.run(ctx.store, worker.id).nudges == 0
    queued = InboxService.inbox(ctx.store, status="answered", kind="note")
    assert len(queued) == 1 and queued[0].run_id == worker.id
    assert "Fix this" in queued[0].reply


@pytest.mark.parametrize("round_number", [0, 1, 2])
@pytest.mark.parametrize("frontend", ["cli", "mcp"])
def test_review_prompt_includes_task_history(
    ctx: Ctx, project_repo: Path, monkeypatch: pytest.MonkeyPatch,
    round_number: int, frontend: str,
) -> None:
    from typer.testing import CliRunner

    from coban import cli, mcp_server

    write_agent(ctx.ws.root, "dev", "true")
    task = _approved_merge_task(ctx, project_repo)
    task = TaskService.set_status(ctx.store, task.id, "in_review", force=True, agent="dev",
                                review_round=round_number)
    worker = SheepService.add_run(ctx.store, task.id, "dev", "worker", "shell", "worker")
    old_worker = SheepService.add_run(ctx.store, task.id, "dev", "worker", "shell", "old")
    SheepService.update_run(ctx.store, old_worker.id, state="exited")
    reviewer = SheepService.add_run(ctx.store, task.id, "reviewer", "reviewer", "shell", "reviewer")
    SheepService.update_run(ctx.store, reviewer.id, state="exited")
    monkeypatch.setattr(TmuxRuntime, "send", lambda *args: None)
    monkeypatch.setattr("coban.tmux.ensure_session", lambda *args: None)
    monkeypatch.setattr(TmuxRuntime, "start", lambda self, spec: "s:reviewer")
    ReviewService.start_review(ctx, task)
    first = SheepService.live_runs(ctx.store, task.id, role="reviewer")[0]
    initial = (ctx.ws.runtime_dir / first.name / "prompt.md").read_text()
    assert "## Earlier rounds" not in initial
    assert "## Çoban decisions" not in initial
    SheepService.update_run(ctx.store, first.id, state="exited")
    for rnd in range(round_number):
        ReviewService.add_review(ctx.store, task.id, rnd, "changes", f"Checklist {rnd}: fix this")
    message = "User decision: " + "full instruction " * 100 + "END"
    if frontend == "cli":
        result = CliRunner().invoke(cli.app, ["send", old_worker.name, message])
        assert result.exit_code == 0, result.output
    else:
        mcp_server.message_sheep(old_worker.name, message)
    question = InboxService.ask(ctx, worker, "Is the expanded scope agreed?")
    InboxService.reply(ctx, question.id, "Yes, include the docs.")
    SheepService.send(ctx, worker, "Bubi nudge")
    SheepService.send(ctx, worker, "Delivered answer")
    ctx.store.event("run.message", task.id, worker.id, text="Legacy message")
    ctx.store.event("run.message", task.id, reviewer.id, sender="coban", text="Reviewer only")
    for _ in range(60):
        ctx.store.event("noise", task.id)
    ReviewService.start_review(ctx, task)
    current = SheepService.live_runs(ctx.store, task.id, role="reviewer")[0]
    text = (ctx.ws.runtime_dir / current.name / "prompt.md").read_text()
    assert ("## Earlier rounds" in text) == (round_number > 0)
    for rnd in range(round_number):
        assert f"Checklist {rnd}: fix this" in text
    if round_number == 2:
        assert text.index("Checklist 0") < text.index("Checklist 1")
    assert "## Çoban decisions" in text
    assert message in text
    assert f"Q-{question.id} Is the expanded scope agreed?" in text
    assert "Yes, include the docs." in text
    assert "Reviewer only" in text
    for excluded in ("Bubi nudge", "Delivered answer", "Legacy message"):
        assert excluded not in text


def test_review_stages_readonly_worker_logs_and_transcript(
    ctx: Ctx, project_repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    write_agent(ctx.ws.root, "dev", "true")
    (ctx.ws.root / "agents/reviewer.md").write_text("---\nrole: reviewer\nruntime: claude\n---\nReview\n")
    task = _approved_merge_task(ctx, project_repo)
    task = TaskService.set_status(ctx.store, task.id, "in_review", force=True, agent="dev")
    worker = SheepService.add_run(ctx.store, task.id, "dev", "worker", "claude", "worker-session")
    worker_log = ctx.ws.logs_dir / f"{worker.name}.log"
    worker_log.write_text("worker output line\n")
    transcript_dir = tmp_path / "external-sessions"
    transcript_dir.mkdir()
    transcript = transcript_dir / "session.jsonl"
    transcript.write_text('{"type": "assistant"}\n')
    SheepService.update_run(ctx.store, worker.id, usage_path=str(transcript))

    # A symlinked transcript outside the worktree must not be copied.
    linked_worker = SheepService.add_run(ctx.store, task.id, "dev", "worker", "claude", "linked-session")
    symlink_transcript = transcript_dir / "link.jsonl"
    symlink_transcript.symlink_to(transcript)
    SheepService.update_run(ctx.store, linked_worker.id, usage_path=str(symlink_transcript))

    specs: list[LaunchSpec] = []

    def start(self: TmuxRuntime, spec: LaunchSpec) -> str:
        specs.append(spec)
        return "s:reviewer"

    monkeypatch.setattr("coban.tmux.ensure_session", lambda *args: None)
    monkeypatch.setattr(TmuxRuntime, "start", start)
    ReviewService.start_review(ctx, task)

    spec, = specs
    staged_dir = spec.input_dir / "worker-logs"
    staged_log = staged_dir / f"{worker.name}.log"
    staged_transcript = staged_dir / f"{worker.name}-transcript.jsonl"
    assert staged_dir.is_relative_to(Path(task.worktree) / ".coban-task")
    assert sorted(path.name for path in staged_dir.iterdir()) == sorted([staged_log.name, staged_transcript.name])
    assert staged_log.read_text() == "worker output line\n"
    assert staged_transcript.read_text() == '{"type": "assistant"}\n'
    assert "## Worker logs" in spec.task_prompt
    assert f"`{staged_log}`" in spec.task_prompt and f"`{staged_transcript}`" in spec.task_prompt
    assert str(ctx.ws.logs_dir) not in spec.task_prompt
    assert str(transcript_dir) not in spec.task_prompt
    assert spec.writable_dirs == []
