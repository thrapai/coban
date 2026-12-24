"""Merging approved work into the project's target branch (or opening a PR)."""

from __future__ import annotations

import errno
import os
import subprocess
from contextlib import ExitStack
from pathlib import Path
from tempfile import TemporaryDirectory

from coban import gitops
from coban.core.context import Ctx
from coban.core.dispatch.service import DispatchService
from coban.core.errors import UserInputError
from coban.core.inbox.service import InboxService
from coban.core.outbox.service import OutboxService
from coban.core.review.service import ReviewService
from coban.core.sheep.service import SheepService
from coban.core.sheep.staging import TASK_DIR
from coban.core.tasks.service import TaskService
from coban.locks import file_lock
from coban.store import Rec, tid


class MergeService:
    """Own local and PR integration, merge outcomes and terminal cleanup."""

    @staticmethod
    def merge(ctx: Ctx, task_id: int, force: bool = False) -> str:
        """Merge approved work, blocking tasks whose Git commands fail safely."""
        with file_lock(ctx.ws.state_dir / f"review-{task_id}.lock"):
            return MergeService.merge_locked(ctx, task_id, force)

    @staticmethod
    def merge_locked(ctx: Ctx, task_id: int, force: bool = False) -> str:
        """Drain reports and merge while the caller owns the review lock."""
        OutboxService.drain_locked(ctx, task_id)
        try:
            return MergeService._merge(ctx, task_id, force)
        except gitops.GitError as exc:
            return MergeService._blocked(ctx, TaskService.task(ctx.store, task_id), str(exc))

    @staticmethod
    def _merge(ctx: Ctx, task_id: int, force: bool) -> str:
        task = MergeService._mergeable_task(ctx, task_id, force)
        try:
            ReviewService.validate_worktree(ctx, task)
        except UserInputError as exc:
            return f"{tid(task.id)}: blocked ({exc})"
        if not force:
            bad = ReviewService.violations(ctx, task, claim_unowned=False)
            if bad:
                raise UserInputError(
                    f"{tid(task_id)} touches files it doesn't own: {'; '.join(bad)}."
                    " Use --force to merge anyway."
                )
        project = ctx.cfg.project(task.project)
        repo = ctx.ws.project_path(project)
        wt = Path(task.worktree)
        if ReviewService.worktree_changes(wt, task.owns).entries:
            raise UserInputError(f"{tid(task_id)}'s worktree has uncommitted changes")
        SheepService.stop_all_locked(ctx, task.id, "merging")
        task = MergeService._mergeable_task(ctx, task_id, force)
        approved_commit = ReviewService.approved_commit(ctx, task) if task.status == "approved" else None
        changes = ReviewService.worktree_changes(wt, task.owns)
        if approved_commit and (
            gitops.rev(wt, "HEAD") != approved_commit or gitops.rev(repo, task.branch) != approved_commit
            or changes.entries
        ):
            return MergeService._blocked(ctx, task, "the worktree changed after review of the approved commit")
        if changes.entries:
            raise UserInputError(f"{tid(task_id)}'s worktree has uncommitted changes")
        base = task.base_commit or project.target
        staged_commit = gitops.git(
            repo, "log", "-1", "--full-history", "-m", "--no-renames", "--diff-filter=AMT",
            "--format=%h", f"{base}..{task.branch}", "--", TASK_DIR,
        )
        if staged_commit:
            return MergeService._blocked(ctx, task, f"commit {staged_commit} contains files in {TASK_DIR}/")
        strategy = project.merge or ctx.cfg.merge.strategy
        if strategy == "pr":
            return MergeService._open_pr(ctx, task, project.target, repo) + changes.notice
        with file_lock(ctx.ws.state_dir / f"merge-{project.name}.lock"):
            result = MergeService._merge_local(ctx, task, repo, project.target, wt, bool(changes.left_out))
            return result + changes.notice

    @staticmethod
    def _mergeable_task(ctx: Ctx, task_id: int, force: bool) -> Rec:
        task = TaskService.task(ctx.store, task_id)
        if task.status != "approved" and not (force and task.status in ("blocked", "in_review")):
            raise UserInputError(
                f"{tid(task_id)} is {task.status}; only approved tasks merge"
                " (or use --force on blocked ones)"
            )
        return task

    @staticmethod
    def _merge_local(ctx: Ctx, task: Rec, repo: Path, target: str, wt: Path, has_left_out: bool) -> str:
        checkout = gitops.checkout_of(repo, target)
        if checkout and not gitops.is_clean(checkout):
            return (
                f"{tid(task.id)}: merge refused: {checkout} (on {target}) has uncommitted"
                " changes; commit or stash them, then merge again"
            )
        with ExitStack() as cleanup:
            if not checkout:
                checkout = ctx.ws.worktrees_dir / task.project / "_merge"
                gitops.worktree_remove(repo, checkout)
                gitops.git(repo, "worktree", "add", str(checkout), target)
                cleanup.callback(gitops.worktree_remove, repo, checkout)
            target_tip = gitops.rev(repo, target)
            merge_ref = task.branch
            if not gitops.ok(wt, "merge-base", "--is-ancestor", target_tip, "HEAD"):
                if has_left_out:
                    # Target changes can introduce a tracked path where the task has an untracked file.
                    wt = Path(cleanup.enter_context(TemporaryDirectory(dir=ctx.ws.worktrees_dir)))
                    gitops.git(repo, "worktree", "add", "--detach", str(wt), task.branch)
                    cleanup.callback(gitops.worktree_remove, repo, wt)
                merges = gitops.git(wt, "rev-list", "--merges", f"{target_tip}..HEAD")
                operation = "merge" if merges else "rebase"
                args = ["--no-edit"] if merges else []
                if not gitops.ok(wt, operation, *args, target_tip):
                    conflicts = gitops.git(wt, "diff", "--name-only", "--diff-filter=U")
                    gitops.git(wt, operation, "--abort", check=False)
                    return MergeService._blocked(
                        ctx, task, f"{operation} onto {target} has conflicts: {conflicts}"
                    )
                if has_left_out:
                    merge_ref = gitops.rev(wt, "HEAD")
            if gitops.rev(repo, target) != target_tip:
                return f"{tid(task.id)}: merge refused: target {target} moved; merge again"
            if ctx.cfg.merge.mode == "ff":
                if not gitops.ok(checkout, "merge", "--ff-only", merge_ref):
                    return (
                        f"{tid(task.id)}: merge refused: fast-forward into {target} failed; "
                        "target may have moved or checkout became dirty; merge again"
                    )
            elif not gitops.merge_no_ff(checkout, merge_ref, task.title):
                if gitops.rev(repo, target) != target_tip or not gitops.is_clean(checkout):
                    return (
                        f"{tid(task.id)}: merge refused: target {target} moved or checkout"
                        " became dirty; merge again"
                    )
                return MergeService._blocked(ctx, task, f"merge into {target} failed")
        msg = f"{tid(task.id)}: merged into {target}"
        follow_up = MergeService._record_merge(ctx, task.id, msg, force=True)
        MergeService.cleanup_locked(ctx, TaskService.task(ctx.store, task.id), delete_branch=True)
        return MergeService._after_merge(ctx, msg) + follow_up

    @staticmethod
    def _open_pr(ctx: Ctx, task: Rec, target: str, repo: Path) -> str:
        gitops.git(repo, "push", "-u", "origin", task.branch)
        reviews = "\n".join(
            f"- {r.verdict}: {r.notes}" for r in ReviewService.reviews(ctx.store, task.id)
        )
        body = f"{task.body}\n\n## Summary\n{task.summary or ''}\n\n## Çoban review\n{reviews}"
        p = subprocess.run(
            [
                "gh",
                "pr",
                "create",
                "--base",
                target,
                "--head",
                task.branch,
                "--title",
                f"{tid(task.id)}: {task.title}",
                "--body",
                body,
            ],
            cwd=repo,
            capture_output=True,
            text=True,
        )
        if p.returncode != 0:
            return MergeService._blocked(ctx, task, f"gh pr create failed: {p.stderr.strip()}")
        url = p.stdout.strip().splitlines()[-1]
        TaskService.set_status(ctx.store, task.id, "submitted", force=True, pr_url=url)
        MergeService.cleanup_locked(ctx, TaskService.task(ctx.store, task.id), delete_branch=False)
        return (
            f"{tid(task.id)}: PR opened {url} (mark merged with `coban task merged {tid(task.id)}`)"
        )

    @staticmethod
    def mark_merged(ctx: Ctx, task_id: int) -> str:
        """Record external integration and release newly ready tasks."""
        msg = f"{tid(task_id)}: marked merged"
        follow_up = MergeService._record_merge(ctx, task_id, msg)
        return MergeService._after_merge(ctx, msg) + follow_up

    @staticmethod
    def _record_merge(ctx: Ctx, task_id: int, msg: str, *, force: bool = False) -> str:
        with ctx.store.tx():
            task = TaskService.task(ctx.store, task_id)
            follow_up = f"\n\nThen\n{task.then_note}" if task.then_note else ""
            if task.status != "merged":
                TaskService.set_status(ctx.store, task_id, "merged", force=force)
                InboxService.resolve_barks(ctx.store, task_id)
                if follow_up:
                    InboxService.record_bark(ctx, msg + follow_up, task_id)
        return follow_up

    @staticmethod
    def _after_merge(ctx: Ctx, msg: str) -> str:
        TaskService.prune_terminal_locks(ctx)
        started = [n for n in DispatchService.dispatch(ctx) if n.endswith("started")]
        return msg + (f"; {', '.join(started)}" if started else "")

    @staticmethod
    def _blocked(ctx: Ctx, task: Rec, why: str) -> str:
        TaskService.set_status(ctx.store, task.id, "blocked")
        InboxService.bark(
            ctx,
            f"{tid(task.id)} could not merge: {why}. Fix it in {task.worktree} or "
            f"`coban task retry {tid(task.id)}` to let the sheep sort it out.",
            task.id,
        )
        return f"{tid(task.id)}: blocked ({why})"

    @staticmethod
    def cleanup(ctx: Ctx, task: Rec, delete_branch: bool) -> str:
        """Remove a worktree and empty parents, preserving cancelled branches with work."""
        if not OutboxService.has_registration(ctx.store, task.id):
            return MergeService.cleanup_locked(ctx, task, delete_branch)
        with file_lock(ctx.ws.state_dir / f"review-{task.id}.lock"):
            message = MergeService.cleanup_locked(ctx, task, delete_branch)
        if task.status in ("merged", "cancelled"):
            TaskService.prune_terminal_locks(ctx)
        return message

    @staticmethod
    def cleanup_locked(ctx: Ctx, task: Rec, delete_branch: bool) -> str:
        """Stop remaining writers and drain their reports before removing a worktree."""
        DispatchService.release_claims(ctx.store, task.id)
        own_run = os.environ.get("COBAN_RUN")
        if own_run and SheepService.run_by_name(ctx.store, own_run).task_id == task.id:
            return "worktree cleanup deferred until the sheep exits"
        SheepService.stop_all_locked(ctx, task.id, "worktree cleanup")
        message = ""
        repo = ctx.ws.project_path(ctx.cfg.project(task.project))
        if task.status == "cancelled":
            delete_branch = False
        if (
            task.status == "cancelled"
            and task.branch
            and gitops.ok(
                repo,
                "show-ref",
                "--verify",
                f"refs/heads/{task.branch}",
            )
        ):
            if task.base_commit:
                commits = int(
                    gitops.git(repo, "rev-list", "--count", f"{task.base_commit}..{task.branch}")
                )
                delete_branch = commits == 0
                if commits:
                    message = f"branch {task.branch} kept: {commits} commits"
            else:
                message = f"branch {task.branch} kept: unknown base"
        if task.worktree:
            worktree = Path(task.worktree)
            gitops.worktree_remove(repo, worktree)
            parent = worktree.parent
            root = ctx.ws.worktrees_dir
            while parent != root and parent.is_relative_to(root):
                try:
                    parent.rmdir()
                except OSError as exc:
                    if exc.errno in (errno.ENOTEMPTY, errno.EEXIST, errno.ENOENT):
                        break
                    raise
                parent = parent.parent
        if delete_branch and task.branch:
            gitops.delete_branch(repo, task.branch)
        return message
