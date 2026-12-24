"""Dispatch: start sheep on ready tasks, within limits and without claim conflicts."""

from __future__ import annotations

from collections import defaultdict
from pathlib import Path

from coban import gitops, ownership, prompt
from coban.config import ConfigError
from coban.core.context import Ctx
from coban.core.dispatch import crud
from coban.core.errors import StateError, UserInputError
from coban.core.inbox.service import InboxService
from coban.core.sheep.service import SheepService
from coban.core.tasks.service import RETRY_NOTE, TaskService
from coban.locks import file_lock
from coban.store import Rec, Store, tid


class DispatchService:
    """Own dispatch capacity, claims and task worktree creation or reuse."""

    @staticmethod
    def other_claims(ctx: Ctx, project: str, task_id: int) -> dict[int, list[str]]:
        """Group active project claims by task, excluding the task being checked."""
        out: dict[int, list[str]] = defaultdict(list)
        for claim in crud.active_claims(ctx.store, project, exclude_task=task_id):
            out[claim.task_id].append(claim.pattern)
        return dict(out)

    @staticmethod
    def dispatch(
        ctx: Ctx,
        only: int | list[int] | None = None,
        *,
        runtime: str | None = None,
        profile: str | None = None,
        review_profile: str | None = None,
    ) -> list[str]:
        """Release selected drafts and start ready tasks within capacity; no IDs skips drafts."""
        with file_lock(ctx.ws.state_dir / "dispatch.lock"):
            selected = [only] if isinstance(only, int) else only
            if runtime is not None and not selected:
                raise UserInputError("a runtime override requires selected task IDs")
            if (profile is not None or review_profile is not None) and not selected:
                raise UserInputError("a profile override requires selected task IDs")
            overrides: dict[str, str] = {}
            if runtime is not None:
                overrides["runtime"] = runtime
            if profile is not None:
                overrides["profile"] = profile
            if review_profile is not None:
                overrides["review_profile"] = review_profile
            notes = []
            if selected is not None:
                with ctx.store.tx():
                    selected_tasks = [TaskService.task(ctx.store, task_id) for task_id in selected]
                    planned = [
                        (task, TaskService.prepare_edit(ctx, task, overrides) if overrides else {})
                        for task in selected_tasks
                    ]
                    for task, updates in planned:
                        changed = {k: v for k, v in updates.items() if task.get(k) != v}
                        if changed:
                            TaskService.update_task(ctx.store, task.id, **changed)
                        if task.status == "draft":
                            TaskService.set_status(ctx.store, task.id, "todo")
                            notes.append(f"{tid(task.id)}: released to todo")
            return notes + DispatchService._dispatch(ctx, selected)

    @staticmethod
    def _dispatch(ctx: Ctx, only: list[int] | None) -> list[str]:
        notes = []
        with ctx.store.tx():
            # A reviewer keeps its slot while the old run is retired and the replacement is queued.
            pending_reviewers = sum(
                ctx.store.get(f"bubi.usage_stage.{task.id}") == "reviewer"
                and not SheepService.live_runs(ctx.store, task.id, role="reviewer")
                for task in TaskService.tasks(ctx.store, status="blocked,in_review")
            )
            capacity = ctx.cfg.max_parallel - crud.active_run_count(ctx.store) - pending_reviewers
        for task in TaskService.ready_tasks(ctx.store):
            if only is not None and task.id not in only:
                continue
            if capacity <= 0:
                notes.append(f"{tid(task.id)}: waiting (flock is full: {ctx.cfg.max_parallel})")
                break
            try:
                msg = DispatchService._start(ctx, task)
            except (ConfigError, gitops.GitError) as exc:
                notes.append(f"{tid(task.id)}: cannot start: {exc}")
                continue
            notes.append(msg)
            if msg.endswith("started"):
                capacity -= 1
        return notes

    @staticmethod
    def _start(ctx: Ctx, task: Rec) -> str:
        from coban.core.review.service import ReviewService

        if not task.agent:
            return f"{tid(task.id)}: no agent assigned"
        TaskService.validate_task_launch(ctx, task)
        ctx.ws.agent(task.agent)
        project = ctx.cfg.project(task.project)
        repo = ctx.ws.project_path(project)
        try:
            if not gitops.is_repo(repo):
                return (
                    f"{tid(task.id)}: cannot start: "
                    f"project {project.name} is not cloned at {repo} (run `coban sync`)"
                )
            gitops.check_worktree_config(repo)
        except gitops.GitError as exc:
            TaskService.set_status(ctx.store, task.id, "blocked")
            InboxService.bark(ctx, f"{tid(task.id)} cannot start: {exc}", task.id)
            return f"{tid(task.id)}: blocked ({exc})"

        with ctx.store.tx():
            others = DispatchService.other_claims(ctx, task.project, task.id)
            conflicts = ownership.find_conflicts(task.owns, others, gitops.ls_files(repo))
            if conflicts:
                who = ", ".join(
                    f"{tid(conflict.task_id)} ({', '.join(conflict.paths[:3])})"
                    for conflict in conflicts
                )
                return f"{tid(task.id)}: queued, its files overlap {who}"
            crud.add_claims(ctx.store, task.id, task.project, task.owns)

        branch = task.branch or f"coban/{tid(task.id)}-{gitops.slugify(task.title)}"
        wt = (
            Path(task.worktree)
            if task.worktree
            else ctx.ws.worktrees_dir / task.project / tid(task.id)
        )
        retry_note = ""
        setup_failures = []
        try:
            reuse = DispatchService.can_reuse_worktree(task, wt, repo)
        except StateError as exc:
            TaskService.set_status(ctx.store, task.id, "blocked")
            InboxService.bark(ctx, f"{tid(task.id)} cannot start: {exc}", task.id)
            return f"{tid(task.id)}: blocked ({exc})"
        if reuse:
            retry_note = RETRY_NOTE
        else:
            base = gitops.rev(repo, project.target)
            gitops.worktree_add(repo, wt, branch, base)
            task = TaskService.update_task(
                ctx.store, task.id, branch=branch, worktree=str(wt), base_commit=base
            )
            for command in project.setup:
                result = ReviewService.run_checks([command], wt, ctx.cfg.review.check_timeout)
                ctx.store.event(
                    "dispatch.setup", task.id, command=command,
                    passed=result.passed, output=result.output,
                )
                if not result.passed:
                    setup_failures.append(f"`{command}`")
        setup_note = (
            "\nProject setup failed: " + ", ".join(setup_failures)
            + "; ask Çoban for help before retrying inside the sandbox.\n"
            if setup_failures else ""
        )
        task = TaskService.set_status(ctx.store, task.id, "running")
        run = SheepService.start(
            ctx, task, task.agent, "worker", prompt.task_prompt(task) + retry_note + setup_note,
        )
        return f"{tid(task.id)}: {run.name} started"

    @staticmethod
    def can_reuse_worktree(task: Rec, worktree: Path, repo: Path) -> bool:
        """Validate an existing task worktree for dispatch or retry; return false if absent.

        Raises:
            StateError: The path exists but its metadata or branch is not the task's.
        """
        if not worktree.exists() and not worktree.is_symlink():
            return False
        try:
            gitops.validate_worktree(worktree, repo)
            if (
                not task.worktree
                or not task.branch
                or gitops.current_branch(worktree) != task.branch
            ):
                raise StateError(f"Worktree {worktree} is not on task branch {task.branch!r}")
        except gitops.GitError as exc:
            raise StateError(str(exc)) from exc
        return True

    @staticmethod
    def worktree_path(task: Rec) -> Path:
        """Read the saved worktree path, rejecting tasks that have not started."""
        if not task.worktree:
            raise UserInputError(f"{tid(task.id)} has no worktree yet")
        return Path(task.worktree)

    @staticmethod
    def task_claims(store: Store, task_id: int) -> list[str]:
        """Read a task's active ownership patterns in claim order."""
        return crud.task_claims(store, task_id)

    @staticmethod
    def add_claims(store: Store, task_id: int, project: str, patterns: list[str]) -> None:
        """Claim ownership patterns that this task does not already hold."""
        crud.add_claims(store, task_id, project, patterns)

    @staticmethod
    def release_claims(store: Store, task_id: int) -> None:
        """Release all active ownership claims for a task."""
        crud.release_claims(store, task_id)
