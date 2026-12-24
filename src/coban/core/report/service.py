"""Read-only views: status of the flock, and an agent's retro."""

from __future__ import annotations

import json
import time
from collections import Counter
from dataclasses import asdict

from coban import memory
from coban.config import AgentDef, ConfigError
from coban.core.bubi import BubiService
from coban.core.context import Ctx
from coban.core.inbox.service import InboxService
from coban.core.mcp.service import McpService
from coban.core.profiles.service import ProfileService
from coban.core.prompts.service import PromptService
from coban.core.report import crud
from coban.core.report.models import (
    FullTask,
    ListedTask,
    StatusSheep,
    StatusTask,
    StatusView,
    TaskDetail,
    TaskRow,
)
from coban.core.review.service import ReviewService
from coban.core.sheep.service import SheepService
from coban.core.tasks.models import TaskDetails
from coban.core.tasks.service import TaskService
from coban.core.usage.service import UsageService
from coban.store import Rec, tid


def _ago(ts: float | None) -> str:
    if not ts:
        return "-"
    s = int(time.time() - ts)
    if s < 60:
        return f"{s}s"
    if s < 3600:
        return f"{s // 60}m"
    return f"{s // 3600}h{(s % 3600) // 60:02d}m"


class ReportService:
    """Own shared task projections, flock snapshots and agent retrospectives."""

    @staticmethod
    def profile_label(profile: str | None, runtime: str, *, compact: bool = False) -> str:
        """Format a run's profile and runtime for status tables or compact run lines."""
        if profile and profile != runtime:
            return f"{profile}/{runtime}" if compact else f"{profile} ({runtime})"
        return profile or runtime

    @staticmethod
    def _fallback_display(ctx: Ctx, task: Rec, role: str, agent: AgentDef | None) -> tuple[str, str | None]:
        task_effort = task.get("review_effort" if role == "reviewer" else "effort")
        if role == "reviewer":
            override = (
                task.get("review_profile")
                or task.get("review_runtime")
                or (task.get("runtime") if task.get("profile") is None else None)
            )
            effective_role = "reviewer"
        else:
            override = task.get("profile") or task.get("runtime")
            effective_role = "qa" if agent is not None and agent.role == "qa" else "worker"
        engine = (
            override
            or (agent.profile if agent is not None else None)
            or ProfileService.default_name(ctx.cfg, effective_role)
        )
        return engine, task_effort

    @staticmethod
    def _live_effort(ctx: Ctx, task: Rec, run: Rec, agent: AgentDef | None) -> str | None:
        run_profile = run.get("profile")
        task_effort = task.get("review_effort" if run.role == "reviewer" else "effort")
        try:
            resolved = TaskService.resolve_launch(
                ctx,
                run.role,
                task_profile=run_profile,
                task_runtime=None if run_profile else run.runtime,
                agent=agent,
                task_effort=task_effort,
            )
            return resolved.effort
        except ConfigError:
            return task_effort if run_profile else TaskService.effective_effort(task, agent, run.role)

    @staticmethod
    def agent_label(ctx: Ctx, task: Rec, agents: dict[str, AgentDef]) -> str:
        """Show the worker, reviewer, profiles and effort levels, tolerating stale references."""
        worker = agents.get(task.agent)
        reviewer_name = TaskService.resolve_reviewer(worker, ctx.cfg.review) if ctx.cfg.review.enabled else None
        labels = []
        for name, role in ((task.agent, "worker"), (reviewer_name, "reviewer")):
            if not name:
                continue
            agent = agents.get(name)
            try:
                resolved = TaskService.resolve_for_task(ctx, task, role, agent=agent)
                engine = resolved.profile_name or resolved.profile.runtime
                effort = resolved.effort
            except ConfigError:
                engine, effort = ReportService._fallback_display(ctx, task, role, agent)
            spec = f"{engine} @ {effort}" if effort else engine
            labels.append(f"{name} ({spec})")
        return " · ".join(labels) or "-"

    @staticmethod
    def status(ctx: Ctx) -> StatusView:
        """Show tasks and sheep even when their agent definitions have been removed."""
        agents = ctx.ws.agents()
        runs = []
        cleared_prompts = set()
        for r in SheepService.live_runs(ctx.store):
            t = TaskService.task(ctx.store, r.task_id)
            agent = agents.get(r.agent)
            run_profile = r.get("profile")
            effort = ReportService._live_effort(ctx, t, r, agent)
            alive = SheepService.is_alive(ctx, r)
            blocked = BubiService.blocked_prompt(ctx.store, r.id) if alive else None
            if blocked in ("permission", "trust prompt"):
                screen = SheepService.screen(ctx, r)
                if InboxService.screen_menu(ctx, r, screen) is None:
                    blocked = None
                    cleared_prompts.add(r.id)
            runs.append(
                StatusSheep(
                    sheep=r.name,
                    task=tid(t.id),
                    title=t.title,
                    role=r.role,
                    profile=run_profile,
                    runtime=r.runtime,
                    state=f"blocked: {blocked}" if blocked else r.state,
                    alive=alive,
                    age=_ago(r.started_at),
                    quiet=_ago(max(r.last_activity_at, SheepService.last_output_at(ctx, r))),
                    nudges=r.nudges,
                    agent=r.agent,
                    effort=effort,
                    agent_label=r.agent + (f" @ {effort}" if effort else ""),
                )
            )
        visible_tasks = TaskService.open_tasks(ctx.store)
        review_policy = ctx.cfg.review
        task_usage = {row.task: row for row in UsageService.totals(ctx, by="task")}
        last = ctx.store.get("bubi.last_pass")
        warnings = []
        if InboxService.coban_unreachable(ctx):
            warnings.append("Çoban not reachable")
        if not last or time.time() - float(last) >= 120:
            warnings.append("Bubi stopped: no completed pass in the last 2 minutes (or never started).")
        return StatusView(
            warnings=warnings,
            notes=(
                [McpService.RECONNECT_NOTE] if ctx.store.get("mcp.tools_changed") == "True" else []
            ),
            auto_approvals=PromptService.approvals(ctx),
            sheep=runs,
            tasks=[
                StatusTask(
                    id=tid(t.id),
                    project=t.project,
                    title=t.title,
                    status=t.status,
                    reviewer=review_policy.enabled
                    and TaskService.resolve_reviewer(agents.get(t.agent), review_policy) is not None,
                    checks=ReviewService.checks_status(ctx, t) if t.status == "in_review" else None,
                    agent=t.agent,
                    profile=t.get("profile"),
                    review_profile=t.get("review_profile"),
                    runtime=t.runtime,
                    effort=t.effort,
                    review_effort=t.review_effort,
                    agent_label=ReportService.agent_label(ctx, t, agents),
                    usage=task_usage.get(tid(t.id), {"total_tokens": None, "unknown_runs": 0}),
                    depends_on=[tid(d) for d in t.depends_on],
                )
                for t in visible_tasks
            ],
            counts=dict(Counter(t.status for t in TaskService.tasks(ctx.store))),
            inbox=[
                InboxService.render(ctx, item)
                for item in InboxService.inbox(ctx.store)
                if item.kind != "approval" or item.run_id not in cleared_prompts
            ],
            bubi_last_pass=_ago(float(last)) + " ago" if last else "never",
        )

    @staticmethod
    def retro(ctx: Ctx, agent_name: str, limit: int = 20) -> str:
        """Everything Çoban needs to suggest improvements to an agent."""
        agent = ctx.ws.agent(agent_name)
        out = [f"# Retro: {agent.name}", "", f"Definition: {agent.path}", ""]
        tasks = TaskService.recent_tasks(ctx.store, agent.name, limit)
        out.append("## Recent tasks and reviews")
        if not tasks:
            out.append("(none yet)")
        for t in tasks:
            out.append(f"- {tid(t.id)} [{t.status}, {t.review_round} change rounds] {t.title}")
            for r in ReviewService.reviews(ctx.store, t.id):
                note = " ".join(r.notes.split())[:300]
                out.append(f"  - round {r.round} {r.verdict}: {note}")
        out += ["", "## Bubi interventions"]
        rows = crud.interventions(ctx.store, agent.name, limit)
        out += [
            f"- {r.name}: {r.kind[5:]} ({json.loads(r.data).get('detail', '')})" for r in rows
        ] or ["(none)"]
        out += ["", "## Questions it asked"]
        asks = InboxService.questions_for_agent(ctx.store, agent.name, limit)
        out += [f"- {a.body} → {a.reply or '(unanswered)'}" for a in asks] or ["(none)"]
        out += ["", "## Its memory"]
        notes = memory.index(ctx.ws.memory_dir, None, agent.name)
        out += [f"- {title} ({path})" for title, path in notes] or ["(none)"]
        out += ["", "Suggest concrete edits to the definition or its skills; the user decides."]
        return "\n".join(out)

    @staticmethod
    def task_row(task: Rec, full: bool = True) -> TaskRow | FullTask:
        """Project a task in the existing MCP field order."""
        fields = {
            "id": tid(task.id),
            "project": task.project,
            "title": task.title,
            "status": task.status,
            "agent": task.agent,
            "profile": task.get("profile"),
            "review_profile": task.get("review_profile"),
            "runtime": task.runtime,
            "effort": task.effort,
            "review_effort": task.review_effort,
            "depends_on": [tid(dep) for dep in task.depends_on],
            "branch": task.branch,
        }
        if full:
            return FullTask(**fields, owns=task.owns, summary=task.summary, body=task.body)
        return TaskRow(**fields)

    @staticmethod
    def list_tasks(
        ctx: Ctx,
        status: str | None = None,
        project: str | None = None,
        full: bool = False,
    ) -> list[TaskRow | FullTask]:
        """List MCP tasks with the existing open/all/comma-status defaults."""
        tasks = (
            TaskService.open_tasks(ctx.store, project)
            if status is None
            else TaskService.tasks(ctx.store, None if status == "all" else status, project)
        )
        return [ReportService.task_row(task, full) for task in tasks]

    @staticmethod
    def task_list(
        ctx: Ctx,
        status: str | None = None,
        project: str | None = None,
        all_: bool = False,
    ) -> list[ListedTask]:
        """List CLI rows while preserving explicit status and all filters."""
        agents = ctx.ws.agents()
        return [
            ListedTask(
                ReportService.task_row(task, full=False),
                ReportService.agent_label(ctx, task, agents),
            )
            for task in TaskService.tasks(ctx.store, status, project)
            if all_ or status or task.status not in ("merged", "cancelled")
        ]

    @staticmethod
    def get_task(ctx: Ctx, task_id: int) -> TaskDetail:
        """Read a full task with worktree, usage and decisions for MCP."""
        from coban.core.shot.service import ShotService

        task = TaskService.task(ctx.store, task_id)
        return TaskDetail(
            **asdict(ReportService.task_row(task)),
            worktree=task.worktree,
            usage=dict(UsageService.task_total(ctx, task_id)),
            then=task.then_note,
            decisions=TaskService.decisions(ctx.store, task_id),
            shots=ShotService.list_artifacts(ctx.ws.root, task_id),
        )

    @staticmethod
    def task_details(ctx: Ctx, task_id: int) -> TaskDetails:
        """Read CLI task history with the same usage attached as the MCP detail."""
        details = TaskService.details(ctx.store, task_id)
        details.task["usage"] = dict(UsageService.task_total(ctx, task_id))
        return details
