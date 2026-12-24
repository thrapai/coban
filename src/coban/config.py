"""Workspace configuration: coban.yaml, agents/*.md, workflows/*.yaml."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Annotated, Any, Literal, TypeVar

import yaml
from pydantic import BaseModel, BeforeValidator, ConfigDict, Field, ValidationError, model_validator

_DURATION = re.compile(r"^\s*(\d+)\s*([smhd]?)\s*$")
_UNITS = {"": 1, "s": 1, "m": 60, "h": 3600, "d": 86400}


def parse_duration(value: Any) -> int:
    """Accept 90, "90s", "15m", "2h" and return seconds."""
    if isinstance(value, int | float):
        return int(value)
    m = _DURATION.match(str(value))
    if not m:
        raise ValueError(f"not a duration: {value!r} (use e.g. 60s, 15m, 2h)")
    return int(m.group(1)) * _UNITS[m.group(2)]


Duration = Annotated[int, BeforeValidator(parse_duration)]
Effort = Literal["none", "low", "medium", "high", "xhigh", "max"]
EFFORTS: tuple[Effort, ...] = ("none", "low", "medium", "high", "xhigh", "max")
DEFAULT_EFFORTS: tuple[Effort, ...] = ("low", "medium", "high")
LEGACY_AGENT_FIELDS: frozenset[str] = frozenset({
    "runtime", "model", "models", "effort", "efforts", "args", "permission_mode", "remote_control",
})


class ConfigError(ValueError):
    """A config file is missing or invalid. The message names the file."""


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid")


_ModelT = TypeVar("_ModelT", bound=_Model)


class PreviewDef(_Model):
    """Configure the host command and test login for a project's preview."""

    command: str = Field(min_length=1)
    ready: str = "/"
    env: dict[str, str] = Field(default_factory=dict)
    storage_state: str | None = None


class ProjectDef(_Model):
    """Locate a project and define how its changes are checked and merged."""

    name: str
    url: str | None = None
    path: str | None = None  # explicit local checkout; default is <projects_dir>/<name>
    target: str = "main"
    setup: list[str] = Field(default_factory=list)
    checks: list[str] = Field(default_factory=list)
    merge: Literal["local", "pr"] | None = None
    preview: PreviewDef | None = None


class BubiPolicy(_Model):
    """Set watchdog timing and the response to stalled or overlong runs."""

    interval: Duration = 15
    max_parallel_checks: int = Field(default=2, ge=1)
    typing_quiet: Duration = 10
    busy_bark_interval: Duration = 20
    idle_after: Duration = 180
    max_nudges: int = 3
    max_runtime: Duration = 5400
    grace: Duration = 120  # after an interrupt, time to wrap up before Bubi stops it
    startup_grace: Duration = 90  # a sheep that hasn't got its first prompt by then gets it again
    ask_reminder_after: Duration = 900
    prompt_reminder_after: Duration = 120
    stuck_after: Duration = 180
    on_limit: Literal["stop", "escalate"] = "stop"


class Limits(_Model):
    """Override watchdog limits for an individual agent or task."""

    max_runtime: Duration | None = None
    max_nudges: int | None = None
    idle_after: Duration | None = None


class ReviewPolicy(_Model):
    """Select the reviewer and bound review rounds and check duration."""

    enabled: bool = True
    max_rounds: int = 3
    reviewer: str = "reviewer"
    check_timeout: Duration = 900


class MergePolicy(_Model):
    """Choose how approved changes reach the target branch."""

    strategy: Literal["local", "pr"] = "local"
    mode: Literal["ff", "merge"] = "ff"
    auto: bool = False


class RemoteControl(_Model):
    """Control remote access to shepherd and sheep sessions independently."""

    coban: bool = False
    sheep: bool = False


class PromptRules(_Model):
    """Command prefixes Bubi may approve once, or must leave for a human."""

    approve: list[str] = Field(default_factory=list)
    read: list[str] = Field(default_factory=lambda: [
        "cat", "head", "tail", "sed -n", "wc", "cut", "sort", "uniq", "grep", "ls",
        "git show", "git log", "git diff", "date", "echo",
    ])
    deny: list[str] = Field(default_factory=list)
    ask: list[str] = Field(default_factory=list)


class WorkspacePrompts(PromptRules):
    """Configure Bubi's rules and Çoban's approval policy file."""

    policy: str = "approvals.md"


class CobanSession(_Model):
    """Configure the shepherd's model and extra CLI arguments."""

    model: str | None = None
    args: list[str] = Field(default_factory=list)


class RuntimeDef(_Model):
    """Define a YAML command template and optional launch preflight executable."""

    command: str
    binary: str | None = None
    interrupt: list[str] = Field(default_factory=lambda: ["C-c"])
    prompt_patterns: list[str] = Field(default_factory=list)


class ProfileDef(_Model):
    """Define a named runtime profile: engine, opaque model, efforts and session toggles."""

    runtime: str
    model: str | None = None
    effort: Effort | None = None
    efforts: list[Effort] | None = None
    args: list[str] = Field(default_factory=list)
    permission_mode: str | None = None
    remote_control: bool | None = None

    @model_validator(mode="after")
    def validate_effort(self) -> ProfileDef:
        """Require the default effort to be one of the profile's allowed levels."""
        allowed = self.efforts if self.efforts is not None else list(DEFAULT_EFFORTS)
        if self.effort is not None and self.effort not in allowed:
            raise ValueError(
                f"effort {self.effort!r} is not allowed; allowed levels: {', '.join(allowed) or 'none'}"
            )
        return self


class DefaultsDef(_Model):
    """Choose workspace default profiles by role."""

    worker: str = "codex"
    qa: str | None = None
    reviewer: str = "claude"


class WorkspaceUI(_Model):
    """Enable optional shepherd workflows and the tmux side panel."""

    owner_asks: bool = False
    handoff: bool = False
    handoff_tokens: int = Field(default=200_000, ge=1)
    panel: bool = False
    panel_usage: bool = False
    panel_bell: bool = True


class WorkspaceConfig(_Model):
    """Validate workspace definitions without normalizing user commands or identifiers."""

    name: str = "coban"
    projects_dir: str = "~/.coban/projects"
    worktrees_dir: str = "~/.coban/worktrees"  # must be outside the workspace
    max_parallel: int = 4
    ownership: Literal["auto", "strict", "off"] = "auto"
    projects: list[ProjectDef] = Field(default_factory=list)
    review: ReviewPolicy = Field(default_factory=ReviewPolicy)
    merge: MergePolicy = Field(default_factory=MergePolicy)
    bubi: BubiPolicy = Field(default_factory=BubiPolicy)
    remote_control: RemoteControl = Field(default_factory=RemoteControl)
    coban: CobanSession = Field(default_factory=CobanSession)
    runtimes: dict[str, RuntimeDef] = Field(default_factory=dict)
    profiles: dict[str, ProfileDef] = Field(default_factory=dict)
    defaults: DefaultsDef = Field(default_factory=DefaultsDef)
    models: dict[str, str] = Field(default_factory=dict)
    prompts: WorkspacePrompts = Field(default_factory=WorkspacePrompts)
    ui: WorkspaceUI = Field(default_factory=WorkspaceUI)

    def project(self, name: str) -> ProjectDef:
        """Find a registered project or name the available choices."""
        for p in self.projects:
            if p.name == name:
                return p
        known = ", ".join(p.name for p in self.projects) or "none"
        raise ConfigError(f"unknown project {name!r} (registered: {known})")


def resolve_agent_runtime(role: object, runtime: str | None = None) -> str:
    """Use the starter runtime for the role when no runtime is supplied."""
    if runtime is not None:
        return runtime
    return "claude" if role == "reviewer" else "codex"


class AgentDef(_Model):
    """Define an agent's runtime, permissions and instruction frontmatter."""

    name: str
    description: str = ""
    profile: str | None = None
    runtime: str = "codex"
    model: str | None = None
    models: dict[str, str] = Field(default_factory=dict)
    effort: Effort | None = None
    efforts: list[Effort] = Field(default_factory=lambda: list(DEFAULT_EFFORTS))
    role: Literal["worker", "reviewer", "qa"] = "worker"
    skills: list[str] = Field(default_factory=list)
    owns: list[str] = Field(default_factory=list)
    reviewed_by: str | None = None
    permission_mode: str = "acceptEdits"
    remote_control: bool | None = None
    limits: Limits = Field(default_factory=Limits)
    prompts: PromptRules = Field(default_factory=PromptRules)
    args: list[str] = Field(default_factory=list)
    instructions: str = ""
    path: str = ""

    @model_validator(mode="after")
    def normalize_models(self) -> AgentDef:
        """Apply the role runtime default and associate a legacy model with it."""
        if "runtime" not in self.model_fields_set:
            object.__setattr__(self, "runtime", resolve_agent_runtime(self.role))
        if {"model", "models"} <= self.model_fields_set:
            raise ValueError("use either model or models")
        if self.model is not None:
            self.models[self.runtime] = self.model
        return self

    @model_validator(mode="after")
    def validate_effort(self) -> AgentDef:
        """Require the default effort to be one of the agent's allowed levels."""
        if self.effort is not None and self.effort not in self.efforts:
            raise ValueError(f"effort {self.effort!r} is not allowed; allowed levels: "
                             f"{', '.join(self.efforts) or 'none'}")
        return self


class WorkflowStep(_Model):
    """Describe a workflow task and its dependencies on earlier steps."""

    id: str
    agent: str
    title: str
    body: str = ""
    owns: list[str] = Field(default_factory=list)
    after: list[str] = Field(default_factory=list)


class WorkflowDef(_Model):
    """Group ordered task definitions into a reusable workflow."""

    name: str
    description: str = ""
    steps: list[WorkflowStep]


class SkillRef(_Model):
    """Identify an instruction skill and its source file."""

    name: str
    description: str = ""
    path: str


# ---------------------------------------------------------------- loading


def split_frontmatter(text: str) -> tuple[dict[str, Any], str]:
    """Split '---\\nyaml\\n---\\nbody' into (dict, body)."""
    if not text.startswith("---"):
        return {}, text
    parts = text.split("\n---", 1)
    if len(parts) < 2:
        return {}, text
    meta = yaml.safe_load(parts[0][3:]) or {}
    body = parts[1].split("\n", 1)[1] if "\n" in parts[1] else ""
    if not isinstance(meta, dict):
        raise ValueError("frontmatter must be a YAML mapping")
    return meta, body.lstrip("\n")


def _validate(model: type[_ModelT], data: object, path: Path) -> _ModelT:
    try:
        return model.model_validate(data)
    except ValidationError as e:
        lines = [f"{'.'.join(str(x) for x in err['loc'])}: {err['msg']}" for err in e.errors()]
        raise ConfigError(f"{path}:\n  " + "\n  ".join(lines)) from e


def load_workspace_config(path: Path) -> WorkspaceConfig:
    """Load workspace YAML and report validation errors with its path."""
    try:
        data = yaml.safe_load(path.read_text()) or {}
    except FileNotFoundError as e:
        raise ConfigError(f"{path} not found") from e
    except yaml.YAMLError as e:
        raise ConfigError(f"{path}: invalid YAML: {e}") from e
    return _validate(WorkspaceConfig, data, path)


def load_agent(path: Path) -> AgentDef:
    """Load agent frontmatter and retain its instruction body and source path."""
    try:
        meta, body = split_frontmatter(path.read_text())
    except (yaml.YAMLError, ValueError) as e:
        raise ConfigError(f"{path}: invalid frontmatter: {e}") from e
    meta.setdefault("name", path.stem)
    meta["instructions"] = body.strip()
    meta["path"] = str(path)
    return _validate(AgentDef, meta, path)


def load_workflow(path: Path) -> WorkflowDef:
    """Load workflow YAML, defaulting its name to the file stem."""
    try:
        data = yaml.safe_load(path.read_text()) or {}
    except yaml.YAMLError as e:
        raise ConfigError(f"{path}: invalid YAML: {e}") from e
    data.setdefault("name", path.stem)
    return _validate(WorkflowDef, data, path)


def load_skill(skill_dir: Path) -> SkillRef:
    """Describe a skill from optional SKILL.md frontmatter."""
    md = skill_dir / "SKILL.md"
    meta, _ = split_frontmatter(md.read_text()) if md.exists() else ({}, "")
    return SkillRef(
        name=meta.get("name", skill_dir.name),
        description=meta.get("description", ""),
        path=str(md),
    )
