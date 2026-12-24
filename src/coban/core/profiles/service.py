"""List, resolve and validate workspace runtime profiles."""

from __future__ import annotations

import builtins
import re
from dataclasses import dataclass

from coban.config import (
    DEFAULT_EFFORTS,
    LEGACY_AGENT_FIELDS,
    AgentDef,
    ConfigError,
    Effort,
    ProfileDef,
    WorkspaceConfig,
)
from coban.runtimes import BUILTIN, is_confined_builtin, runtime_names, runtime_supported_efforts
from coban.workspace import ValidationResult

IMPLICIT_PROFILES: dict[str, ProfileDef] = {
    "codex": ProfileDef(runtime="codex"),
    "claude": ProfileDef(runtime="claude"),
}
_EFFORT_SUFFIX = re.compile(r"-(?:none|low|medium|high|xhigh|max)$", re.IGNORECASE)
_ROLES = ("worker", "qa", "reviewer")


@dataclass(frozen=True)
class ResolvedProfile:
    """Resolved profile name, definition and effective effort for one launch."""

    name: str
    profile: ProfileDef
    effort: Effort | None
    efforts: tuple[Effort, ...]


class ProfileService:
    """Manage named runtime profiles and resolve role defaults and overrides."""

    @staticmethod
    def list(cfg: WorkspaceConfig) -> dict[str, ProfileDef]:
        """Return declared profiles, or implicit codex/claude profiles when omitted."""
        if cfg.profiles or "profiles" in cfg.model_fields_set:
            return dict(cfg.profiles)
        return dict(IMPLICIT_PROFILES)

    @staticmethod
    def get(cfg: WorkspaceConfig, name: str) -> ProfileDef:
        """Look up a profile by name or list the available profiles."""
        profiles = ProfileService.list(cfg)
        if name not in profiles:
            defined = ", ".join(profiles) or "none"
            raise ConfigError(f"unknown profile {name!r} (defined: {defined})")
        return profiles[name]

    @staticmethod
    def default_name(cfg: WorkspaceConfig, role: str) -> str:
        """Return the workspace default profile name for a worker, QA or reviewer role."""
        if role == "reviewer":
            return cfg.defaults.reviewer
        if role == "qa":
            return cfg.defaults.qa or cfg.defaults.worker
        if role == "worker":
            return cfg.defaults.worker
        raise ConfigError(f"unknown role {role!r}")

    @staticmethod
    def effective_efforts(
        cfg: WorkspaceConfig,
        profile: ProfileDef,
        *,
        supported_efforts: tuple[Effort, ...] | None = None,
    ) -> builtins.list[Effort]:
        """Return a profile's allowed efforts, intersecting defaults with runtime support."""
        if profile.efforts is not None:
            return builtins.list(profile.efforts)
        supported = (
            supported_efforts
            if supported_efforts is not None
            else runtime_supported_efforts(profile.runtime, cfg)
        )
        if supported is None:
            return builtins.list(DEFAULT_EFFORTS)
        return [level for level in DEFAULT_EFFORTS if level in supported]

    @staticmethod
    def resolve(
        cfg: WorkspaceConfig,
        role: str,
        *,
        task_profile: str | None = None,
        agent: AgentDef | None = None,
        task_effort: Effort | str | None = None,
    ) -> ResolvedProfile:
        """Resolve profile and effort from task override, agent hint and workspace defaults."""
        if role not in _ROLES:
            raise ConfigError(f"unknown role {role!r}")
        if role == "reviewer":
            effective_role = "reviewer"
        elif role == "qa" or (agent is not None and agent.role == "qa"):
            effective_role = "qa"
        else:
            effective_role = "worker"

        name = (
            task_profile
            or (agent.profile if agent is not None else None)
            or ProfileService.default_name(cfg, effective_role)
        )
        profile = ProfileService.get(cfg, name)
        allowed = ProfileService.effective_efforts(cfg, profile)
        if task_effort is not None:
            if task_effort not in allowed:
                field = "review_effort" if effective_role == "reviewer" else "effort"
                levels = ", ".join(allowed) or "none"
                raise ConfigError(
                    f"{field} {task_effort!r} for profile {name!r} is not allowed; allowed levels: {levels}"
                )
            effort: Effort | None = task_effort
        else:
            effort = profile.effort
            if effort is not None and effort not in allowed:
                levels = ", ".join(allowed) or "none"
                raise ConfigError(
                    f"effort {effort!r} for profile {name!r} is not allowed; allowed levels: {levels}"
                )
        return ResolvedProfile(name=name, profile=profile, effort=effort, efforts=tuple(allowed))

    @staticmethod
    def ignores_worktree_args(cfg: WorkspaceConfig, runtime: str) -> bool:
        """Check whether a confined built-in drops configured args."""
        return is_confined_builtin(runtime, cfg) and not BUILTIN[runtime].accepts_worktree_args

    @staticmethod
    def validate(
        cfg: WorkspaceConfig,
        agents: dict[str, AgentDef] | None = None,
    ) -> ValidationResult:
        """Validate profiles, runtime effort support, default references and agent profile links."""
        errors: builtins.list[str] = []
        warnings: builtins.list[str] = []
        known_runtimes = runtime_names(cfg)

        for name, profile in cfg.profiles.items():
            if profile.runtime not in known_runtimes:
                errors.append(f"profile {name}: unknown runtime {profile.runtime!r}")
                continue
            supported = runtime_supported_efforts(profile.runtime, cfg)
            if supported is not None:
                declared = (
                    profile.efforts
                    if profile.efforts is not None
                    else ([profile.effort] if profile.effort is not None else [])
                )
                unsupported = [level for level in declared if level not in supported]
                if unsupported:
                    supported_text = ", ".join(supported) or "none"
                    bad_text = ", ".join(repr(level) for level in dict.fromkeys(unsupported))
                    errors.append(
                        f"profile {name}: runtime {profile.runtime!r} does not support effort "
                        f"{bad_text} (supported: {supported_text})"
                    )
            if profile.args and ProfileService.ignores_worktree_args(cfg, profile.runtime):
                warnings.append(
                    f"Warning: profile {name!r} sets args on confined runtime {profile.runtime!r}; "
                    "args are ignored on worktree-only launches."
                )
            if (
                profile.runtime == "agy"
                and "agy" not in cfg.runtimes
                and profile.model
                and profile.effort is not None
                and _EFFORT_SUFFIX.search(profile.model.strip())
            ):
                warnings.append(
                    f"Warning: profile {name!r} model {profile.model!r} already carries an effort suffix "
                    f"alongside effort {profile.effort!r}."
                )

        profiles = ProfileService.list(cfg)
        default_targets = [("worker", cfg.defaults.worker), ("reviewer", cfg.defaults.reviewer)]
        if cfg.defaults.qa is not None:
            default_targets.insert(1, ("qa", cfg.defaults.qa))
        for role_name, target in default_targets:
            if target not in profiles:
                errors.append(f"defaults.{role_name}: unknown profile {target!r}")

        for agent in (agents or {}).values():
            if agent.profile is not None:
                if agent.profile not in profiles:
                    errors.append(f"agent {agent.name}: unknown profile {agent.profile!r}")
                mixed = sorted(LEGACY_AGENT_FIELDS & agent.model_fields_set)
                if mixed:
                    errors.append(
                        f"agent {agent.name}: cannot mix profile with legacy field(s): {', '.join(mixed)}"
                    )

        return ValidationResult(errors, warnings)
