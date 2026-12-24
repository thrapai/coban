"""Expand workflow definitions into dependent tasks."""

from coban.core.context import Ctx
from coban.core.errors import UserInputError
from coban.core.tasks.service import TaskService
from coban.store import Rec


class WorkflowService:
    """Create ordered tasks from workspace workflow definitions."""

    @staticmethod
    def run(
        ctx: Ctx, name: str, project: str, goal: str, dispatch_now: bool = True,
    ) -> list[Rec]:
        """Expand ordered workflow steps into dependent tasks, released by default.

        dispatch_now releases tasks as todo; callers dispatch them after expansion.
        """
        workflows = ctx.ws.workflows()
        if name not in workflows:
            raise UserInputError(
                f"unknown workflow {name!r} (have: {', '.join(workflows) or 'none'})"
            )
        wf = workflows[name]
        ids: dict[str, int] = {}
        created: list[Rec] = []
        for step in wf.steps:  # steps are listed in dependency order
            missing = [d for d in step.after if d not in ids]
            if missing:
                raise UserInputError(
                    f"workflow {name}: step {step.id} runs after unknown or later step(s) {missing}"
                )
            task = TaskService.create(
                ctx, project, step.title.format(goal=goal),
                step.body.format(goal=goal) if step.body else f"Goal: {goal}",
                agent=step.agent, owns=step.owns or None,
                depends_on=[ids[d] for d in step.after], workflow=name,
                status="todo" if dispatch_now else "draft",
            )
            ids[step.id] = task.id
            created.append(task)
        return created
