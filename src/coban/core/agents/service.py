"""Create and read workspace agent definitions."""

from __future__ import annotations

import builtins
import json
from pathlib import Path

from coban.config import LEGACY_AGENT_FIELDS, AgentDef, ConfigError, resolve_agent_runtime
from coban.core.context import Ctx
from coban.core.errors import UserInputError
from coban.core.profiles.service import ProfileService
from coban.runtimes import runtime_names
from coban.store import tid
from coban.workspace import ValidationResult


class AgentService:
    """Manage agent definitions using the workspace's low-level readers."""

    @staticmethod
    def list(ctx: Ctx) -> dict[str, AgentDef]:
        """Read the available agent definitions."""
        return ctx.ws.agents()

    @staticmethod
    def runtime_names(ctx: Ctx) -> set[str]:
        """List runtime names without loading plugins or invoking their binaries."""
        return runtime_names(ctx.cfg)

    @staticmethod
    def validate(ctx: Ctx) -> ValidationResult:
        """Check model-map keys and legacy profile fields along with the workspace configuration."""
        from coban.core.tasks.service import TaskService

        result = ctx.ws.validate()
        try:
            names = AgentService.runtime_names(ctx)
            agents = ctx.ws.agents()
        except ConfigError:
            return result
        result.errors.extend(f"workspace models: unknown runtime {name!r}" for name in ctx.cfg.models.keys() - names)
        if ctx.cfg.models or "models" in ctx.cfg.model_fields_set:
            result.warnings.append(
                "Warning: coban.yaml uses legacy models:; run `coban migrate` to move to runtime profiles."
            )
        for agent in agents.values():
            result.errors.extend(
                f"agent {agent.name} models: unknown runtime {name!r}" for name in agent.models.keys() - names
            )
            if agent.profile is None:
                legacy_fields = sorted(LEGACY_AGENT_FIELDS & agent.model_fields_set)
                if legacy_fields:
                    result.warnings.append(
                        f"Warning: agent {agent.name} uses legacy frontmatter field(s): {', '.join(legacy_fields)}; "
                        "run `coban migrate` to move to runtime profiles."
                    )
                if agent.args and ProfileService.ignores_worktree_args(ctx.cfg, agent.runtime):
                    result.warnings.append(
                        f"Warning: agent {agent.name} sets args on confined runtime {agent.runtime!r}; "
                        "args are ignored on worktree-only launches. Run `coban migrate` to move to runtime profiles."
                    )
        for task in TaskService.open_tasks(ctx.store):
            legacy_task_fields = [field for field in ("runtime", "review_runtime") if task.get(field) is not None]
            if legacy_task_fields:
                result.warnings.append(
                    f"Warning: task {tid(task.id)} uses legacy {', '.join(legacy_task_fields)}; "
                    "run `coban migrate` to move to runtime profiles."
                )
        return result

    @staticmethod
    def model_for(ctx: Ctx, agent: AgentDef, runtime: str) -> str | None:
        """Use the role's model for this runtime before the workspace fallback."""
        return agent.models[runtime] if runtime in agent.models else ctx.cfg.models.get(runtime)

    @staticmethod
    def resolve_display(
        ctx: Ctx, agent: AgentDef,
    ) -> tuple[str | None, str, str | None, str | None, builtins.list[str]]:
        """Resolve an agent's profile, runtime, model and efforts without failing on stale references."""
        from coban.core.tasks.service import TaskService

        try:
            resolved = TaskService.resolve_launch(ctx, agent.role, agent=agent)
        except ConfigError:
            return (
                agent.profile,
                agent.runtime,
                AgentService.model_for(ctx, agent, agent.runtime),
                agent.effort,
                builtins.list(agent.efforts),
            )
        efforts = ProfileService.effective_efforts(ctx.cfg, resolved.profile)
        return (
            resolved.profile_name,
            resolved.profile.runtime,
            resolved.profile.model,
            resolved.effort,
            builtins.list(efforts),
        )

    @staticmethod
    def show(ctx: Ctx, name: str) -> str:
        """Read an agent's original Markdown definition."""
        return Path(ctx.ws.agent(name).path).read_text()

    @staticmethod
    def create(
        ctx: Ctx, name: str, runtime: str | None = None, model: str | None = None,
        role: str = "worker", owns: builtins.list[str] | None = None, description: str = "",
        *, profile: str | None = None,
    ) -> Path:
        """Write an agent starter without overwriting an existing definition."""
        path = ctx.ws.root / "agents" / f"{name}.md"
        if path.exists():
            raise UserInputError(f"{path} already exists")
        if profile is not None and (runtime is not None or model is not None):
            raise UserInputError("cannot combine profile with deprecated runtime or model")
        if runtime is not None or model is not None:
            resolved_runtime = resolve_agent_runtime(role, runtime)
            lines = ["---", f"description: {json.dumps(description)}", f"runtime: {resolved_runtime}"]
            if model:
                lines += ["models:", f"  {json.dumps(resolved_runtime)}: {json.dumps(model)}"]
            lines.append(f"role: {role}")
        else:
            default_profile = ProfileService.default_name(ctx.cfg, role)
            if profile is not None:
                ProfileService.get(ctx.cfg, profile)
            lines = ["---", f"description: {json.dumps(description)}", f"role: {role}"]
            if profile is not None and profile != default_profile:
                lines.append(f"profile: {profile}")
        lines.append(f"owns: {json.dumps(owns or [])}")
        lines += ["---", "", f"You are the {name} on this team.", "",
                  "- What you're responsible for: ...", "- How you work: ...",
                  "- What good looks like: ...", ""]
        path.write_text("\n".join(lines))
        return path
