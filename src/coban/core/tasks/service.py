"""Creating and editing tasks."""

from __future__ import annotations

from contextlib import nullcontext
from typing import Any

from coban import gitops, ownership
from coban.config import (
    DEFAULT_EFFORTS,
    LEGACY_AGENT_FIELDS,
    AgentDef,
    ConfigError,
    ProfileDef,
    ReviewPolicy,
    WorkspaceConfig,
)
from coban.core.agents.service import AgentService
from coban.core.context import Ctx
from coban.core.errors import UserInputError
from coban.core.profiles.service import ProfileService
from coban.core.review.crud import reviews
from coban.core.tasks import crud
from coban.core.tasks.models import (
    CobanDecision,
    CreateTaskRequest,
    EditTaskRequest,
    ResolvedLaunch,
    TaskDetails,
)
from coban.core.tasks.types import TASK_STATUSES, TERMINAL, TRANSITIONS
from coban.locks import file_lock, remove_task_locks
from coban.store import Rec, StateError, Store, tid

RETRY_NOTE = (
    "\n(This task is being retried. Check `git log` and `git status` for earlier progress.)\n"
)


def _uses_profiles(cfg: WorkspaceConfig) -> bool:
    return bool(cfg.profiles) or "profiles" in cfg.model_fields_set or bool(cfg.defaults.model_fields_set)


def _is_legacy_agent(agent: AgentDef | None) -> bool:
    return agent is not None and agent.profile is None and bool(LEGACY_AGENT_FIELDS & agent.model_fields_set)


def _effective_review_runtime(
    review_profile: str | None,
    review_runtime: str | None,
    profile: str | None,
    runtime: str | None,
) -> str | None:
    if review_profile is None and review_runtime is None and profile is None:
        return runtime
    return review_runtime


class TaskService:
    """Own task commands, lifecycle rules, projections and Markdown synchronization."""

    @staticmethod
    def validate_runtime(ctx: Ctx, runtime: object) -> str | None:
        """Require a known runtime when the task has an override."""
        if runtime is None:
            return None
        if not isinstance(runtime, str) or runtime not in AgentService.runtime_names(ctx):
            raise ConfigError(f"unknown runtime {runtime!r}")
        return runtime

    @staticmethod
    def validate_profile(ctx: Ctx, profile: object) -> str | None:
        """Require a declared or implicit profile when the task has an override."""
        if profile is None:
            return None
        if not isinstance(profile, str):
            raise ConfigError(f"unknown profile {profile!r}")
        ProfileService.get(ctx.cfg, profile)
        return profile

    @staticmethod
    def legacy_profile(ctx: Ctx, runtime: str, agent: AgentDef | None) -> ProfileDef:
        """Synthesize a ProfileDef from legacy workspace models and agent frontmatter."""
        model = AgentService.model_for(ctx, agent, runtime) if agent is not None else ctx.cfg.models.get(runtime)
        return ProfileDef(
            runtime=runtime,
            model=model,
            effort=agent.effort if agent is not None else None,
            efforts=list(agent.efforts) if agent is not None else list(DEFAULT_EFFORTS),
            args=list(agent.args) if agent is not None else [],
            permission_mode=agent.permission_mode if agent is not None else None,
            remote_control=agent.remote_control if agent is not None else None,
        )

    @staticmethod
    def resolve_launch(
        ctx: Ctx,
        role: str,
        *,
        task_profile: str | None = None,
        task_runtime: str | None = None,
        agent: AgentDef | None = None,
        task_effort: str | None = None,
    ) -> ResolvedLaunch:
        """Resolve profile or legacy runtime settings and validate any task effort override."""
        if task_profile is not None:
            TaskService.validate_profile(ctx, task_profile)
            resolved = ProfileService.resolve(
                ctx.cfg, role, task_profile=task_profile, agent=agent, task_effort=task_effort,
            )
            return ResolvedLaunch(resolved.name, resolved.profile, resolved.effort)
        if task_runtime is not None:
            TaskService.validate_runtime(ctx, task_runtime)
            return TaskService._resolve_legacy(ctx, role, task_runtime, agent, task_effort)
        if agent is not None and agent.profile is not None:
            resolved = ProfileService.resolve(ctx.cfg, role, agent=agent, task_effort=task_effort)
            return ResolvedLaunch(resolved.name, resolved.profile, resolved.effort)
        if _is_legacy_agent(agent):
            assert agent is not None
            return TaskService._resolve_legacy(ctx, role, agent.runtime, agent, task_effort)
        if not _uses_profiles(ctx.cfg) and ctx.cfg.models:
            runtime = ProfileService.default_name(ctx.cfg, role)
            return TaskService._resolve_legacy(ctx, role, runtime, agent, task_effort)
        resolved = ProfileService.resolve(ctx.cfg, role, agent=agent, task_effort=task_effort)
        return ResolvedLaunch(resolved.name, resolved.profile, resolved.effort)

    @staticmethod
    def _resolve_legacy(
        ctx: Ctx,
        role: str,
        runtime: str,
        agent: AgentDef | None,
        task_effort: str | None,
    ) -> ResolvedLaunch:
        profile = TaskService.legacy_profile(ctx, runtime, agent)
        allowed = profile.efforts if profile.efforts is not None else list(DEFAULT_EFFORTS)
        if task_effort is not None and task_effort not in allowed:
            field = "review_effort" if role == "reviewer" else "effort"
            name = f" for agent {agent.name!r}" if agent is not None else ""
            raise ConfigError(
                f"{field} {task_effort!r}{name} is not allowed; allowed levels: {', '.join(allowed) or 'none'}"
            )
        effort = task_effort if task_effort is not None else profile.effort
        return ResolvedLaunch(None, profile, effort)

    @staticmethod
    def resolve_for_task(
        ctx: Ctx,
        task: Rec,
        role: str,
        *,
        agent: AgentDef | None = None,
    ) -> ResolvedLaunch:
        """Resolve launch settings for a task's worker or reviewer without profile spillover."""
        if role == "reviewer":
            task_profile = task.get("review_profile")
            task_runtime = _effective_review_runtime(
                task_profile, task.get("review_runtime"), task.get("profile"), task.get("runtime"),
            )
            task_effort = task.get("review_effort")
        else:
            task_profile = task.get("profile")
            task_runtime = task.get("runtime")
            task_effort = task.get("effort")
        return TaskService.resolve_launch(
            ctx,
            role,
            task_profile=task_profile,
            task_runtime=task_runtime,
            agent=agent,
            task_effort=task_effort,
        )

    @staticmethod
    def validate_task_launch(ctx: Ctx, task: Rec) -> None:
        """Validate a stored task's runtime, profile and effort configuration before launch."""
        TaskService.validate_launch_settings(
            ctx,
            agent=task.agent,
            profile=task.get("profile"),
            review_profile=task.get("review_profile"),
            runtime=task.get("runtime"),
            review_runtime=task.get("review_runtime"),
            effort=task.effort,
            review_effort=task.review_effort,
        )

    @staticmethod
    def effective_effort(task: Rec, agent: AgentDef | None, role: str) -> str | None:
        """Use the task's role override before the agent's default, even for stale agents."""
        return task.get("review_effort" if role == "reviewer" else "effort") or (
            agent.effort if agent else None
        )

    @staticmethod
    def resolve_reviewer(worker: AgentDef | None, policy: ReviewPolicy) -> str | None:
        """Use the worker's reviewer before the workspace default; none opts out."""
        if worker and worker.reviewed_by == "none":
            return None
        return (worker.reviewed_by if worker else None) or policy.reviewer

    @staticmethod
    def create(
        ctx: Ctx,
        project: str,
        title: str,
        body: str = "",
        agent: str | None = None,
        owns: list[str] | None = None,
        depends_on: list[int] | None = None,
        workflow: str | None = None,
        effort: str | None = None,
        review_effort: str | None = None,
        *,
        status: str = "draft",
        then_note: str | None = None,
        runtime: str | None = None,
        review_runtime: str | None = None,
        profile: str | None = None,
        review_profile: str | None = None,
    ) -> Rec:
        """Create a task, held as a draft unless an initial status is supplied."""
        request = CreateTaskRequest(
            project=project,
            title=title,
            body=body,
            agent=agent,
            profile=None if profile == "" else profile,
            review_profile=None if review_profile == "" else review_profile,
            runtime=None if runtime == "" else runtime,
            owns=owns,
            depends_on=depends_on,
            workflow=workflow,
            effort=effort,
            review_effort=review_effort,
            review_runtime=None if review_runtime == "" else review_runtime,
            status=status,
            then_note=then_note,
        )
        ctx.cfg.project(request.project)
        if agent:
            agent_def = ctx.ws.agent(agent)
            if owns is None:
                request.owns = list(agent_def.owns)
        TaskService.validate_launch_settings(
            ctx,
            agent=request.agent,
            profile=request.profile,
            review_profile=request.review_profile,
            runtime=request.runtime,
            review_runtime=request.review_runtime,
            effort=request.effort,
            review_effort=request.review_effort,
        )
        return crud.add_task(ctx.store, **request.model_dump())

    @staticmethod
    def validate_launch_settings(
        ctx: Ctx,
        *,
        agent: str | None,
        profile: object,
        review_profile: object,
        runtime: object,
        review_runtime: object,
        effort: str | None,
        review_effort: str | None,
    ) -> None:
        """Resolve worker and reviewer profiles and validate effort overrides against them."""
        validated_runtime = TaskService.validate_runtime(ctx, runtime)
        validated_review_runtime = TaskService.validate_runtime(ctx, review_runtime)
        validated_profile = TaskService.validate_profile(ctx, profile)
        validated_review_profile = TaskService.validate_profile(ctx, review_profile)

        worker = ctx.ws.agent(agent) if agent else None
        TaskService.resolve_launch(
            ctx,
            "worker",
            task_profile=validated_profile,
            task_runtime=validated_runtime,
            agent=worker,
            task_effort=effort,
        )
        reviewer_name = TaskService.resolve_reviewer(worker, ctx.cfg.review)
        if reviewer_name is None:
            if validated_review_profile is not None:
                TaskService.resolve_launch(
                    ctx, "reviewer", task_profile=validated_review_profile, task_effort=review_effort,
                )
            return
        reviewer_agent = (
            ctx.ws.agent(reviewer_name)
            if review_effort is not None
            else ctx.ws.agents().get(reviewer_name)
        )
        if reviewer_agent is None and validated_review_profile is None and not ctx.cfg.review.enabled:
            return
        effective_review_runtime = _effective_review_runtime(
            validated_review_profile, validated_review_runtime, validated_profile, validated_runtime,
        )
        TaskService.resolve_launch(
            ctx,
            "reviewer",
            task_profile=validated_review_profile,
            task_runtime=effective_review_runtime,
            agent=reviewer_agent,
            task_effort=review_effort,
        )

    @staticmethod
    def prepare_edit(ctx: Ctx, task: Rec, fields: dict[str, Any]) -> dict[str, Any]:
        """Normalize and validate explicit field edits for a task, returning effective updates."""
        updates = EditTaskRequest.model_validate(fields).root.copy()
        TaskService.check_launch_edit(task, set(updates))
        for runtime_field, profile_field in (("runtime", "profile"), ("review_runtime", "review_profile")):
            if (
                updates.get(runtime_field) is not None
                and profile_field not in updates
                and task.get(profile_field) is not None
            ):
                updates[profile_field] = None
            elif (
                updates.get(profile_field) is not None
                and runtime_field not in updates
                and task.get(runtime_field) is not None
            ):
                updates[runtime_field] = None
        for field in ("runtime", "review_runtime"):
            if field in updates:
                TaskService.validate_runtime(ctx, updates[field])
        for field in ("profile", "review_profile"):
            if field in updates:
                TaskService.validate_profile(ctx, updates[field])
        if "agent" in updates and updates["agent"]:
            ctx.ws.agent(updates["agent"])
        if set(updates) & {
            "agent", "effort", "review_effort", "profile", "review_profile", "runtime", "review_runtime",
        }:
            TaskService.validate_launch_settings(
                ctx,
                agent=updates.get("agent", task.agent),
                profile=updates.get("profile", task.get("profile")),
                review_profile=updates.get("review_profile", task.get("review_profile")),
                runtime=updates.get("runtime", task.get("runtime")),
                review_runtime=updates.get("review_runtime", task.get("review_runtime")),
                effort=updates.get("effort", task.effort),
                review_effort=updates.get("review_effort", task.review_effort),
            )
        return updates

    @staticmethod
    def edit(ctx: Ctx, task_id: int, *, add_owns: list[str] | None = None, **fields: Any) -> Rec:
        """Edit a task, ignoring omitted options."""
        return TaskService.edit_fields(
            ctx, task_id, {k: v for k, v in fields.items() if v is not None}, add_owns=add_owns,
        )

    @staticmethod
    def edit_fields(
        ctx: Ctx, task_id: int, fields: dict[str, Any], *, add_owns: list[str] | None = None,
    ) -> Rec:
        """Apply explicit field edits, where None clears the field."""
        if add_owns is not None and "owns" in fields:
            raise UserInputError("owns and add_owns cannot be used together")
        # Dispatch reads queued ownership before starting its claim transaction.
        dispatch_lock = file_lock(ctx.ws.state_dir / "dispatch.lock") if add_owns else nullcontext()
        with dispatch_lock, ctx.store.tx():
            task = TaskService.task(ctx.store, task_id)
            updates = TaskService.prepare_edit(ctx, task, fields)
            if add_owns:
                TaskService._extend_ownership(ctx, task, updates, add_owns)
            return TaskService.update_task(ctx.store, task_id, **updates)

    @staticmethod
    def _extend_ownership(ctx: Ctx, task: Rec, fields: dict[str, Any], add_owns: list[str]) -> None:
        from coban.core.dispatch.service import DispatchService

        if task.status in TERMINAL:
            raise StateError(f"{tid(task.id)} is {task.status}; cannot add ownership patterns")
        if any(pattern.startswith("!") for pattern in add_owns):
            raise UserInputError("add_owns does not accept exclusion patterns")

        owns: list[str] = task.owns or []
        added = [pattern for pattern in dict.fromkeys(add_owns) if pattern not in owns]
        if not added:
            return
        others = DispatchService.other_claims(ctx, task.project, task.id)
        if others:
            for owner, patterns in others.items():
                shared = [pattern for pattern in added if pattern in patterns]
                if shared:
                    raise StateError(f"{tid(task.id)}: added ownership overlaps {tid(owner)} ({', '.join(shared[:3])})")
            repo = ctx.ws.project_path(ctx.cfg.project(task.project))
            files = gitops.ls_files(repo) if gitops.is_repo(repo) else []
            conflicts = ownership.find_conflicts(added, others, files)
            if conflicts:
                who = ", ".join(f"{tid(hit.task_id)} ({', '.join(hit.paths[:3])})" for hit in conflicts)
                raise StateError(f"{tid(task.id)}: added ownership overlaps {who}")
        if task.status in ("running", "in_review", "changes_requested", "approved", "submitted") or (
            DispatchService.task_claims(ctx.store, task.id)
        ):
            DispatchService.add_claims(ctx.store, task.id, task.project, added)
        fields["owns"] = [*owns, *added]

    @staticmethod
    def check_launch_edit(task: Rec, fields: set[str]) -> None:
        """Require an editable task state before changing launch settings."""
        if task.status not in ("draft", "todo", "blocked", "failed") and fields & {
            "owns", "agent", "effort", "review_effort", "profile", "review_profile", "runtime", "review_runtime",
        }:
            settings = "/".join((
                "agent", "owns", "effort", "review_effort",
                *(field for field in ("profile", "review_profile", "runtime", "review_runtime") if field in fields),
            ))
            raise StateError(
                f"{tid(task.id)} is {task.status}; {settings} can only change before it starts (or when blocked/failed)"
            )

    @staticmethod
    def cancel(ctx: Ctx, task_id: int) -> Rec:
        """Stop a task, clean up its worktree and dispatch newly ready work."""
        from coban.core.dispatch.service import DispatchService
        from coban.core.merge.service import MergeService
        from coban.core.sheep.service import SheepService

        SheepService.stop_all_for(ctx, task_id, "cancelled")
        task = TaskService.set_status(ctx.store, task_id, "cancelled")
        TaskService.prune_terminal_locks(ctx)
        cleanup_message = MergeService.cleanup(ctx, task, delete_branch=False)
        DispatchService.dispatch(ctx)
        return Rec(task, cleanup_message=cleanup_message)

    @staticmethod
    def prune_terminal_locks(ctx: Ctx) -> None:
        """Remove terminal tasks' locks, including the backlog from older versions."""
        for task in TaskService.tasks(ctx.store, status="merged,cancelled"):
            remove_task_locks(ctx.ws.state_dir, task.id)

    @staticmethod
    def retry(
        ctx: Ctx,
        task_id: int,
        *,
        runtime: str | None = None,
        profile: str | None = None,
        review_profile: str | None = None,
    ) -> Rec:
        """Retry a task on its existing branch from the stage that failed."""
        with file_lock(ctx.ws.state_dir / f"review-{task_id}.lock"):
            return TaskService.retry_locked(
                ctx, task_id, runtime=runtime, profile=profile, review_profile=review_profile,
            )

    @staticmethod
    def retry_locked(
        ctx: Ctx,
        task_id: int,
        *,
        runtime: str | None = None,
        profile: str | None = None,
        review_profile: str | None = None,
    ) -> Rec:
        """Retry while the caller holds the task's review lock."""
        from coban.core.review.service import ReviewService
        from coban.core.sheep.service import SheepService

        task = TaskService.task(ctx.store, task_id)
        if task.status == "in_review":
            raise StateError(f"{tid(task_id)}: cannot go from {task.status} to todo")
        edits: dict[str, Any] = {}
        if runtime is not None:
            edits["runtime"] = runtime
        if profile is not None:
            edits["profile"] = profile
        if review_profile is not None:
            edits["review_profile"] = review_profile
        if edits:
            task = TaskService.edit_fields(ctx, task_id, edits)
        else:
            TaskService.validate_task_launch(ctx, task)
        stage_key = f"bubi.usage_stage.{task_id}"
        if task.status == "blocked" and not ctx.store.get(stage_key) and any(
            ctx.store.get(f"bubi.usage_reset_at.{run.id}")
            for run in SheepService.live_runs(ctx.store, task_id, role="reviewer")
        ):
            ctx.store.put(stage_key, "reviewer")  # Usage blocks saved before stage tracking.
        if task.status in ("failed", "blocked") and not ctx.store.get(stage_key) and crud.failed_in_review(
            ctx.store, task_id,
        ):
            if commit := ReviewService.retry_commit(ctx, task):
                SheepService.stop_all_locked(ctx, task_id, "retry", role="reviewer")
                with ctx.store.tx():
                    ctx.store.put(f"review.submission.{task_id}", commit)
                    return TaskService.set_status(ctx.store, task_id, "in_review", force=task.status == "failed")
        SheepService.stop_all_locked(ctx, task_id, "retry")
        task = TaskService.task(ctx.store, task_id)
        if task.status == "blocked" and ctx.store.get(stage_key) in ("reviewer", "check"):
            return TaskService.set_status(ctx.store, task_id, "in_review")
        if ctx.store.get(stage_key):
            ctx.store.put(stage_key, "")
        if task.status == "blocked" and task.worktree:
            return TaskService._resume_blocked(ctx, task)
        return TaskService.set_status(ctx.store, task_id, "todo", force=task.status == "blocked")

    @staticmethod
    def _resume_blocked(ctx: Ctx, task: Rec) -> Rec:
        from pathlib import Path

        from coban import prompt
        from coban.core.dispatch.service import DispatchService
        from coban.core.sheep.service import SheepService

        repo = ctx.ws.project_path(ctx.cfg.project(task.project))
        try:
            reuse = DispatchService.can_reuse_worktree(task, Path(task.worktree), repo)
        except StateError:
            reuse = False
        if not reuse:
            return TaskService.set_status(ctx.store, task.id, "todo", force=True)

        task = TaskService.set_status(ctx.store, task.id, "running")
        SheepService.start(ctx, task, task.agent, "worker", prompt.task_prompt(task) + RETRY_NOTE)
        return task

    @staticmethod
    def set_status(
        store: Store, task_id: int, status: str, force: bool = False, **fields: Any
    ) -> Rec:
        """Apply a permitted status transition and record changes in event history."""
        t = crud.task(store, task_id)
        if status not in TASK_STATUSES:
            raise StateError(f"unknown status {status!r}")
        if not force and status != t.status and status not in TRANSITIONS[t.status]:
            raise StateError(f"{tid(task_id)}: cannot go from {t.status} to {status}")
        with store.tx():
            crud.update_task(store, task_id, status=status, **fields)
            if status != t.status:
                store.event("task.status", task_id, old=t.status, new=status)
        return crud.task(store, task_id)

    @staticmethod
    def task(store: Store, task_id: int) -> Rec:
        """Read a task with ownership patterns and dependency IDs."""
        return crud.task(store, task_id)

    @staticmethod
    def tasks(store: Store, status: str | None = None, project: str | None = None) -> list[Rec]:
        """Read tasks in ID order with the existing optional filters."""
        return crud.tasks(store, status, project)

    @staticmethod
    def open_tasks(store: Store, project: str | None = None) -> list[Rec]:
        """Read tasks that have not been merged or cancelled."""
        return [task for task in crud.tasks(store, project=project) if task.status not in TERMINAL]

    @staticmethod
    def details(store: Store, task_id: int) -> TaskDetails:
        """Read all data needed to show a task's state and history."""
        from coban.core.dispatch.service import DispatchService

        return TaskDetails(
            task=crud.task(store, task_id), claims=DispatchService.task_claims(store, task_id),
            reviews=reviews(store, task_id), runs=crud.task_runs(store, task_id),
            decisions=crud.decisions(store, task_id),
        )

    @staticmethod
    def decisions(store: Store, task_id: int) -> list[CobanDecision]:
        """Read Çoban's decisions in the order they were recorded."""
        return crud.decisions(store, task_id)

    @staticmethod
    def recent_tasks(store: Store, agent: str, limit: int = 20) -> list[Rec]:
        """Read an agent's tasks in reverse ID order without changing limit semantics."""
        return crud.recent_tasks(store, agent, limit)

    @staticmethod
    def task_project(store: Store, task_id: int) -> str | None:
        """Read a task's project, tolerating a stale reference in usage history."""
        return crud.task_project(store, task_id)

    @staticmethod
    def update_task(store: Store, task_id: int, **fields: Any) -> Rec:
        """Persist lifecycle metadata and notify the Markdown mirror."""
        return crud.update_task(store, task_id, **fields)

    @staticmethod
    def ready_tasks(store: Store) -> list[Rec]:
        """Read queued tasks whose dependencies are all merged."""
        return crud.ready_tasks(store)

    @staticmethod
    def dependents(store: Store, task_id: int) -> list[int]:
        """Read IDs of tasks that depend on the given task."""
        return crud.dependents(store, task_id)

    @staticmethod
    def add_task(
        store: Store,
        project: str,
        title: str,
        body: str = "",
        agent: str | None = None,
        owns: list[str] | None = None,
        depends_on: list[int] | None = None,
        workflow: str | None = None,
        effort: str | None = None,
        review_effort: str | None = None,
        *,
        status: str = "todo",
        then_note: str | None = None,
        runtime: str | None = None,
        review_runtime: str | None = None,
        profile: str | None = None,
        review_profile: str | None = None,
    ) -> Rec:
        """Insert a resolved task without workspace/effort validation, defaulting to todo."""
        request = CreateTaskRequest(
            project=project,
            title=title,
            body=body,
            agent=agent,
            profile=profile,
            review_profile=review_profile,
            runtime=runtime,
            owns=owns,
            depends_on=depends_on,
            workflow=workflow,
            effort=effort,
            review_effort=review_effort,
            review_runtime=review_runtime,
            status=status,
            then_note=then_note,
        )
        return crud.add_task(store, **request.model_dump())

    @staticmethod
    def render(task: Rec, decisions: list[CobanDecision] | None = None) -> str:
        """Render a task in the editable Markdown format."""
        from coban.core.tasks import markdown

        return markdown.render(task, decisions)

    @staticmethod
    def export(ctx: Ctx, task_id: int) -> None:
        """Refresh a task's Markdown mirror after a state change."""
        from coban.core.tasks import markdown

        markdown.export(ctx, task_id)

    @staticmethod
    def import_changes(ctx: Ctx) -> list[str]:
        """Import human Markdown edits, keeping valid fields when others fail."""
        from coban.core.tasks import markdown

        return markdown.import_changes(ctx)
