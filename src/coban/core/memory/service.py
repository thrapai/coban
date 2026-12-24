"""Resolve memory defaults and delegate Markdown storage to the memory helpers."""

from __future__ import annotations

import builtins
import time
from pathlib import Path

from coban import memory
from coban.core.context import Ctx
from coban.core.errors import UserInputError
from coban.core.tasks.service import TaskService
from coban.gitops import slugify
from coban.store import Rec, tid


class MemoryService:
    """Save and list learnings in a workspace."""

    @staticmethod
    def add(
        ctx: Ctx, text: str, scope: str = "project", project: str | None = None,
        agent: str | None = None,
    ) -> Path:
        """Save a note with project, agent and attribution from the calling sheep."""
        run = ctx.current_run()
        source = ""
        if run:
            task = TaskService.task(ctx.store, run.task_id)
            project = project or task.project
            agent = agent or run.agent
            source = f"{run.name} on {tid(task.id)}"
        try:
            memory.scope_dir(ctx.ws.memory_dir, scope, project, agent)
        except ValueError as exc:
            raise UserInputError(str(exc)) from exc
        return memory.add(ctx.ws.memory_dir, scope, text, project, agent, source)

    @staticmethod
    def outbox_note(
        ctx: Ctx, run: Rec, request_id: str, text: str, scope: str, project: str | None, agent: str | None,
    ) -> tuple[Path, str]:
        """Resolve a run's authorized note destination and stable Markdown contents."""
        task = TaskService.task(ctx.store, run.task_id)
        allowed_agents = {run.agent, task.agent} if run.role == "reviewer" else {run.agent}
        if project is not None and project != task.project:
            raise UserInputError("memory notes must use this run's project")
        if agent is not None and agent not in allowed_agents:
            raise UserInputError("memory notes must use this run's agent or its assigned worker")
        directory = memory.scope_dir(ctx.ws.memory_dir, scope, task.project, agent or run.agent)
        day = time.strftime("%Y-%m-%d")
        heading = slugify(text.strip().splitlines()[0] if text.strip() else "note", 50)
        path = directory / f"{day}-{heading}~{run.id}-{request_id}.md"
        return path, f"{text.strip()}\n\n_— {run.name} on {tid(task.id)}, {day}_\n"

    @staticmethod
    def list(
        ctx: Ctx, project: str | None = None, agent: str | None = None,
    ) -> builtins.list[tuple[str, Path]]:
        """List up to 200 relevant notes without inferring filters from the calling sheep."""
        return memory.index(ctx.ws.memory_dir, project, agent, limit=200)
