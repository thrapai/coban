"""Finding, creating and reading a Çoban workspace."""

from __future__ import annotations

import os
import shutil
import sys
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from functools import cached_property
from importlib import resources
from pathlib import Path

from ruamel.yaml import YAML
from ruamel.yaml.comments import CommentedMap, CommentedSeq
from ruamel.yaml.emitter import RoundTripEmitter
from ruamel.yaml.error import CommentMark
from ruamel.yaml.events import SequenceEndEvent
from ruamel.yaml.tokens import CommentToken

from coban.config import (
    AgentDef,
    ConfigError,
    ProjectDef,
    SkillRef,
    WorkflowDef,
    WorkspaceConfig,
    load_agent,
    load_skill,
    load_workflow,
    load_workspace_config,
)
from coban.core.prompts.matcher import rule_errors

CONFIG_FILE = "coban.yaml"
_LEGACY_APPROVAL_POLICY = ".claude/skills/coban/approvals.md"


@dataclass(frozen=True)
class ValidationResult:
    """Workspace errors and advisory warnings, kept separate for callers."""

    errors: list[str]
    warnings: list[str]


class Workspace:
    """Access workspace files and cached configuration without owning business operations."""

    def __init__(self, root: Path) -> None:
        """Bind the resource to an absolute workspace root."""
        self.root = root.resolve()

    # -------------------------------------------------------------- discovery

    @classmethod
    def find(cls, start: Path | None = None) -> Workspace:
        """Find the nearest workspace, falling back to COBAN_WORKSPACE outside one."""
        env = os.environ.get("COBAN_WORKSPACE")
        here = (start or Path.cwd()).resolve()
        for directory in (here, *here.parents):
            config = directory / CONFIG_FILE
            if config.exists():
                # The panel can invoke Coban directly from an unrendered template.
                if (directory.parts[-3:] == ("coban", "templates", "workspace")
                        and "name: {{name}}" in config.read_text().splitlines()):
                    continue
                if env and Path(env).resolve() != directory:
                    print(
                        f"Warning: COBAN_WORKSPACE={env!r} differs from the current workspace "
                        f"{str(directory)!r}. Using the current workspace.",
                        file=sys.stderr,
                    )
                return cls(directory)
        if env:
            root = Path(env)
            if not (root / CONFIG_FILE).exists():
                raise ConfigError(f"COBAN_WORKSPACE={env} has no {CONFIG_FILE}")
            return cls(root)
        raise ConfigError(f"no {CONFIG_FILE} here or above. Run `coban init <dir>` first.")

    # -------------------------------------------------------------- paths

    @property
    def state_dir(self) -> Path:
        """Keep local runtime state separate from workspace definitions."""
        return self.root / ".coban"

    @property
    def db_path(self) -> Path:
        """Locate the durable task and run store."""
        return self.state_dir / "state.db"

    @property
    def worktrees_dir(self) -> Path:
        """Locate isolated sheep checkouts outside the workspace instructions."""
        # Outside the workspace on purpose: agents read CLAUDE.md/.mcp.json from parent
        # folders, and a sheep must not pick up Çoban's.
        return Path(self.config.worktrees_dir).expanduser().resolve() / self.config.name

    @property
    def logs_dir(self) -> Path:
        """Locate worker and watchdog logs."""
        return self.state_dir / "logs"

    @property
    def runtime_dir(self) -> Path:
        """Locate generated launch scripts and runtime assets."""
        return self.state_dir / "runtime"

    @property
    def bin_dir(self) -> Path:
        """Locate workspace command shims."""
        return self.state_dir / "bin"

    @property
    def approval_policy_path(self) -> Path:
        """Find the configured policy, falling back to the old default when needed."""
        configured = self.config.prompts.policy
        path = self.root / Path(configured).expanduser()
        legacy = self.root / _LEGACY_APPROVAL_POLICY
        if configured == "approvals.md" and not path.exists() and legacy.is_file():
            return legacy
        return path

    @property
    def tasks_dir(self) -> Path:
        """Locate the Markdown mirrors of tasks."""
        return self.root / "tasks"

    @property
    def memory_dir(self) -> Path:
        """Locate shared agent and project notes."""
        return self.root / "memory"

    @property
    def tmux_session(self) -> str:
        """Identify the tmux session shared by this workspace."""
        return f"coban-{self.config.name}"

    # -------------------------------------------------------------- config

    @cached_property
    def config(self) -> WorkspaceConfig:
        """Load configuration once until reload invalidates the cache."""
        return load_workspace_config(self.root / CONFIG_FILE)

    def reload(self) -> None:
        """Invalidate cached configuration so the next read sees disk changes."""
        self.__dict__.pop("config", None)

    def project_path(self, project: ProjectDef) -> Path:
        """Resolve an explicit checkout path or the managed project location."""
        if project.path:
            return Path(project.path).expanduser().resolve()
        return Path(self.config.projects_dir).expanduser().resolve() / project.name

    def agents(self) -> dict[str, AgentDef]:
        """Read agent definitions in filename order, indexed by declared name."""
        out: dict[str, AgentDef] = {}
        for f in sorted((self.root / "agents").glob("*.md")):
            agent = load_agent(f)
            out[agent.name] = agent
        return out

    def agent(self, name: str) -> AgentDef:
        """Resolve an agent by name or report the available definitions."""
        agents = self.agents()
        if name not in agents:
            raise ConfigError(f"unknown agent {name!r} (have: {', '.join(agents) or 'none'})")
        return agents[name]

    def skills(self) -> dict[str, SkillRef]:
        """Read skill definitions from the workspace skill directories."""
        base = self.root / "skills"
        if not base.exists():
            return {}
        return {d.name: load_skill(d) for d in sorted(base.iterdir()) if d.is_dir()}

    def workflows(self) -> dict[str, WorkflowDef]:
        """Read workflow definitions in filename order, indexed by declared name."""
        out: dict[str, WorkflowDef] = {}
        for f in sorted((self.root / "workflows").glob("*.y*ml")):
            wf = load_workflow(f)
            out[wf.name] = wf
        return out

    def validate(self) -> ValidationResult:
        """Report configuration errors separately from migration warnings."""
        from coban.core.profiles.service import ProfileService
        from coban.core.scratch.service import ScratchService
        from coban.runtimes import runtime_names

        warnings = self.coban_warnings() + ScratchService.warnings(self.root)
        problems: list[str] = []
        try:
            cfg = self.config
        except ConfigError as e:
            return ValidationResult([str(e)], warnings)
        try:
            agents = self.agents()
        except ConfigError as e:
            return ValidationResult([str(e)], warnings)
        skills = self.skills()
        problems.extend(f"workspace: {error}" for error in rule_errors(cfg.prompts))
        known_runtimes = runtime_names(cfg)
        profile_result = ProfileService.validate(cfg, agents)
        problems.extend(profile_result.errors)
        warnings.extend(profile_result.warnings)
        for a in agents.values():
            problems.extend(f"agent {a.name}: {error}" for error in rule_errors(a.prompts))
            if a.profile is None and a.runtime not in known_runtimes:
                problems.append(f"agent {a.name}: unknown runtime {a.runtime!r}")
            for s in a.skills:
                if s not in skills:
                    problems.append(f"agent {a.name}: unknown skill {s!r}")
            if a.reviewed_by and a.reviewed_by != "none" and a.reviewed_by not in agents:
                problems.append(f"agent {a.name}: reviewer {a.reviewed_by!r} not found")
        if cfg.review.enabled and cfg.review.reviewer not in agents:
            problems.append(f"review.reviewer {cfg.review.reviewer!r} is not an agent")
        try:
            for wf in self.workflows().values():
                ids = {s.id for s in wf.steps}
                for s in wf.steps:
                    if s.agent not in agents:
                        problems.append(f"workflow {wf.name}: step {s.id}: unknown agent {s.agent}")
                    for dep in s.after:
                        if dep not in ids:
                            problems.append(f"workflow {wf.name}: step {s.id}: unknown step {dep}")
        except ConfigError as e:
            problems.append(str(e))
        return ValidationResult(problems, warnings)

    def coban_warnings(self) -> list[str]:
        """Identify stale workspace instructions and deprecated policy paths."""
        warnings: list[str] = []
        if (self.root / ".claude/skills/coban/SKILL.md").exists():
            warnings.append(
                "Warning: remove the stale workspace .claude/skills/coban/SKILL.md; "
                "the coban skill now ships with coban."
            )
        try:
            policy_path = self.approval_policy_path
        except ConfigError:
            policy_path = None  # The configuration validator reports this error.
        if policy_path == self.root / _LEGACY_APPROVAL_POLICY:
            warnings.append(
                f"Warning: {_LEGACY_APPROVAL_POLICY} is deprecated. "
                "Move it to approvals.md or set prompts.policy in coban.yaml."
            )
        role = self.root / "CLAUDE.md"
        if role.exists() and "# You are Çoban" in role.read_text():
            warnings.append(
                "Warning: remove the old Çoban role text from CLAUDE.md; "
                "the role now ships with coban. Keep your notes and preferences."
            )
        return warnings

    # -------------------------------------------------------------- editing coban.yaml

    def edit_config(self, fn: Callable[[CommentedMap], object]) -> None:
        """Mutate config in place while preserving quotes and comments above top-level keys."""
        path = self.root / CONFIG_FILE
        yaml, data = load_roundtrip_yaml(path.read_text())
        fn(data)
        with path.open("w") as f:
            yaml.dump(data, f)
        self.reload()

    # -------------------------------------------------------------- helpers

    def ensure_dirs(self) -> None:
        """Create runtime directories and refresh the shim for this Python install."""
        for d in (self.logs_dir, self.runtime_dir, self.bin_dir):  # worktrees: made on demand
            d.mkdir(parents=True, exist_ok=True)
        shim = self.bin_dir / "coban"
        content = f'#!/bin/sh\nexec {sys.executable} -m coban "$@"\n'
        if not shim.exists() or shim.read_text() != content:
            shim.write_text(content)
            shim.chmod(0o755)


class _ConfigEmitter(RoundTripEmitter):
    def expect_first_flow_sequence_item(self) -> None:
        """Keep the next mapping's indentation after writing an empty sequence."""
        super().expect_first_flow_sequence_item()
        # A comment on an empty sequence can leave ruamel suppressing the next newline.
        if isinstance(self.event, SequenceEndEvent):
            self.no_newline = False


def _post_comments(root: CommentedMap) -> Iterator[CommentToken]:
    pending: list[CommentedMap | CommentedSeq] = [root]
    visited: set[int] = set()
    while pending:
        node = pending.pop()
        if id(node) in visited:
            continue
        visited.add(id(node))
        yield from node.ca.end
        for slots in node.ca.items.values():
            for index in (0, 2):
                if isinstance(slots[index], CommentToken):
                    yield slots[index]
        children = node.values() if isinstance(node, CommentedMap) else node
        pending.extend(child for child in children
                       if isinstance(child, (CommentedMap, CommentedSeq)))


def _attach_key_comments(config: CommentedMap, source: str) -> None:
    # Ruamel can attach a following key's comments to the preceding nested scalar.
    lines = source.splitlines(keepends=True)
    comments = list(_post_comments(config))
    for key, _value in config.non_merged_items():
        end = config.lc.key(key)[0]
        start = end
        while start and (not lines[start - 1].strip()
                         or lines[start - 1].lstrip().startswith("#")):
            start -= 1
        block = "".join(lines[start:end])
        if "#" not in block:
            continue
        moved_start = end
        moved_comment = False
        # Flow collections can split a block across several end-comment tokens.
        for token in comments:
            if not start - 1 <= token.start_mark.line < end:
                continue
            first = max(start, token.start_mark.line)
            for stop in range(end, first, -1):
                fragment = "".join(lines[first:stop])
                suffix = fragment if token.value.endswith(fragment) else fragment.lstrip(" ")
                if token.value.endswith(suffix):
                    token.value = token.value[:-len(suffix)]
                    moved_start = min(moved_start, first)
                    moved_comment = moved_comment or "#" in suffix
                    break
        if moved_comment:
            slots = config.ca.items.setdefault(key, [None, None, None, None])
            if slots[1] is None:
                slots[1] = []
            block = "".join(lines[moved_start:end])
            slots[1].insert(0, CommentToken(block, CommentMark(0)))


def load_roundtrip_yaml(source: str) -> tuple[YAML, CommentedMap]:
    """Parse a YAML mapping for round-trip edits, preserving quotes and key comments."""
    yaml = YAML()
    yaml.Emitter = _ConfigEmitter
    yaml.preserve_quotes = True
    loaded = yaml.load(source) if source.strip() else None
    data = loaded if isinstance(loaded, CommentedMap) else CommentedMap()
    if source.strip() and data:
        _attach_key_comments(data, source if source.endswith("\n") else source + "\n")
    return yaml, data


def coban_cmd() -> str:
    """Absolute command line that runs this coban install."""
    return f"{sys.executable} -m coban"


# ------------------------------------------------------------------ init


def init_workspace(dest: Path, name: str | None = None) -> Workspace:
    """Create a workspace from packaged defaults and prepare its runtime directories."""
    ws, _ = init_workspace_with_paths(dest, name)
    return ws


def init_workspace_with_paths(dest: Path, name: str | None = None) -> tuple[Workspace, list[str]]:
    """Create a workspace and return the generated file paths relative to its root."""
    dest = dest.resolve()
    if (dest / CONFIG_FILE).exists():
        raise ConfigError(f"{dest} is already a Çoban workspace")
    dest.mkdir(parents=True, exist_ok=True)
    src = resources.files("coban") / "templates" / "workspace"
    default_policy = dest / "approvals.md"
    skipped: set[Path] = set()
    if default_policy.exists() or default_policy.is_symlink():
        skipped.add(Path(default_policy.name))
    generated_paths: list[str] = []
    with resources.as_file(src) as src_path:
        def ignore_policies(directory: str, names: list[str]) -> set[str]:
            relative = Path(directory).relative_to(src_path)
            return {name for name in names if relative / name in skipped}

        shutil.copytree(src_path, dest, dirs_exist_ok=True, ignore=ignore_policies)
        for template in sorted(src_path.rglob("*"), key=lambda path: -len(path.parts)):
            relative = template.relative_to(src_path)
            if relative in skipped:
                continue
            # Rename children before their packaged dot directories.
            target = Path(*(
                "." + part[4:] if part.startswith("dot-") else part
                for part in relative.parts
            ))
            if relative.name != target.name:
                copied = dest / relative
                copied.rename(copied.with_name(target.name))
            if template.is_file():
                generated_paths.append(target.as_posix())
    cfg = dest / CONFIG_FILE
    cfg.write_text(cfg.read_text().replace("{{name}}", name or _slug(dest.name)))
    ws = Workspace(dest)
    ws.ensure_dirs()
    return ws, generated_paths


def _slug(s: str) -> str:
    import re

    return re.sub(r"[^a-z0-9]+", "-", s.lower()).strip("-") or "coban"
