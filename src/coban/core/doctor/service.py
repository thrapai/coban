"""Check whether the machine and workspace are ready to run Coban."""

from __future__ import annotations

import os
import platform
import re
import shlex
import shutil
from dataclasses import dataclass, field
from pathlib import Path

from yaml import YAMLError

from coban.config import LEGACY_AGENT_FIELDS, AgentDef, ConfigError, WorkspaceConfig
from coban.core.doctor.checks import Check, package_fix, probe, version_check
from coban.core.doctor.runtimes import runtime_checks, sandbox_checks, trust_check
from coban.core.profiles.service import ProfileService
from coban.workspace import CONFIG_FILE, Workspace


@dataclass(frozen=True)
class DoctorReport:
    """Group diagnostics by severity for the CLI and MCP tool."""

    ok: list[Check] = field(default_factory=list)
    warn: list[Check] = field(default_factory=list)
    fail: list[Check] = field(default_factory=list)


def _edit(path: Path) -> str:
    return shlex.join(("vi", str(path)))


def _platform_check(workspace_paths: list[Path]) -> Check:
    system = platform.system()
    if system == "Linux":
        release = platform.release().lower()
        if "microsoft" in release or os.environ.get("WSL_INTEROP") or os.environ.get("WSL_DISTRO_NAME"):
            if "wsl2" not in release and "microsoft-standard" not in release:
                return Check("platform", "warn", "WSL detected. Run Coban in WSL2.")
            windows_paths = [str(path) for path in workspace_paths if re.match(r"^/mnt/[a-zA-Z](?:/|$)", str(path))]
            if windows_paths:
                return Check("platform", "warn", f"WSL2 has paths on Windows mounts: {', '.join(windows_paths)}. "
                             "Move the workspace and project checkouts to the Linux filesystem.")
            return Check("platform", "ok", "WSL2 detected.")
        return Check("platform", "ok", "Linux detected.")
    name = "macOS" if system == "Darwin" else system
    return Check("platform", "warn", f"{name} detected. Run Linux-only worktree sandboxes on Linux or WSL2.")


def _git_output(directory: Path, *args: str) -> str | None:
    # Ignore repository redirections and command overrides, as Coban's Git operations do.
    env = {key: value for key, value in os.environ.items()
           if not key.startswith("GIT_") or key in {"GIT_CONFIG_GLOBAL", "GIT_CEILING_DIRECTORIES"}}
    env.update(GIT_CONFIG_NOSYSTEM="1", GIT_OPTIONAL_LOCKS="0")
    result = probe("git", "-C", str(directory), *args, env=env)
    return result.stdout.strip() if result and result.returncode == 0 else None


def _identity_checks(directory: Path, *, local: bool) -> list[Check]:
    checks = []
    for key, prompt in (("user.name", "Commit name: "), ("user.email", "Commit email: ")):
        destination = shlex.join(("git", "-C", str(directory), "config", "--local")) if local else "git config --global"
        if _git_output(directory, "config", "--get", key):
            checks.append(Check(f"git.{key}", "ok", f"Git {key} is configured for {directory}."))
        else:
            fix = f'printf \'%s\' {shlex.quote(prompt)} && IFS= read -r identity && {destination} {key} "$identity"'
            checks.append(Check(f"git.{key}", "fail", f"Git {key} is missing for {directory}.", fix))
    return checks


def _project_check(name: str, path: Path, config_path: Path, has_git: bool) -> Check:
    check = f"project.{name}"
    if not path.is_dir():
        return Check(check, "fail", f"Project {name} has no directory at {path}. "
                     "Set projects[].path to an existing checkout.", _edit(config_path))
    if not has_git:
        return Check(check, "warn", f"Install Git to verify the checkout at {path}.")
    if (path / ".git").exists() and (
        _git_output(path, "config", "--local", "--type=bool", "--get", "core.bare") == "true"
    ):
        fix = shlex.join(("git", "-C", str(path), "config", "--local", "core.bare", "false"))
        return Check(check, "fail", f"{path} has a working tree but Git reports core.bare true.", fix)
    top_level = _git_output(path, "rev-parse", "--show-toplevel")
    if top_level and Path(top_level).resolve() == path:
        return Check(check, "ok", f"{path} is a Git checkout.")
    if top_level:
        return Check(check, "fail", f"{path} is inside a Git working tree. Set projects[].path to {top_level}.",
                     _edit(config_path))
    return Check(check, "fail", f"{path} is not the root of a Git working tree. "
                 "Set projects[].path to a working checkout.", _edit(config_path))


def _agent_checks(ws: Workspace, cfg: WorkspaceConfig) -> tuple[list[Check], dict[str, AgentDef]]:
    config_path = ws.root / CONFIG_FILE
    agents: dict[str, AgentDef] | None = None
    try:
        agents = ws.agents()
        validation = ws.validate()
    except (OSError, ValueError, YAMLError) as exc:
        # Invalid frontmatter and unreadable files are reported without initializing the store.
        validation_error = str(exc)
    else:
        validation_error = "\n".join(validation.errors)
    checks = []
    if validation_error:
        agent_files = sorted((ws.root / "agents").glob("*.md"))
        fix = shlex.join(("vi", str(config_path), *(str(path) for path in agent_files)))
        checks.append(Check("workspace.agents", "fail", validation_error, fix))
    else:
        checks.append(Check("workspace.agents", "ok", "Workspace agents and definitions validate."))
    if agents is None:
        checks.append(Check("workspace.reviewer", "warn", "Reviewer availability could not be verified. "
                            "Fix the invalid agent definitions and rerun doctor."))
    elif any(agent.role == "reviewer" for agent in agents.values()):
        checks.append(Check("workspace.reviewer", "ok", "At least one reviewer agent is configured."))
    else:
        reviewer = cfg.review.reviewer
        if reviewer in agents:
            fix = _edit(Path(agents[reviewer].path))
        elif re.fullmatch(r"[a-zA-Z0-9_][a-zA-Z0-9_.-]*", reviewer):
            add_reviewer = shlex.join(("coban", "agent", "add", reviewer, "--role", "reviewer"))
            fix = f"cd {shlex.quote(str(ws.root))} && {add_reviewer}"
        else:
            fix = _edit(config_path)
        checks.append(Check("workspace.reviewer", "fail", "No agent has role: reviewer.", fix))
    return checks, agents or {}


def _configured_runtimes(cfg: WorkspaceConfig, agents: dict[str, AgentDef]) -> set[str]:
    runtimes = {profile.runtime for profile in cfg.profiles.values()}
    profiles = ProfileService.list(cfg)
    for agent in agents.values():
        if agent.profile is None and LEGACY_AGENT_FIELDS & agent.model_fields_set:
            runtimes.add(agent.runtime)
        else:
            name = agent.profile or ProfileService.default_name(cfg, agent.role)
            if name in profiles:
                runtimes.add(profiles[name].runtime)
            elif name in cfg.models:
                runtimes.add(name)
    return runtimes


class DoctorService:
    """Run host and workspace setup checks without opening Coban state."""

    @staticmethod
    def check(start: Path | None = None) -> DoctorReport:
        """Return readiness diagnostics for the current machine and any discovered workspace."""
        git = version_check("git", "--version", package_fix("git"))
        checks = [
            version_check("tmux", "-V", package_fix("tmux")),
            git,
            version_check("uv", "--version", "curl -LsSf https://astral.sh/uv/install.sh | sh"),
        ]
        ws, runtimes, workspace_paths = DoctorService._workspace_checks(start, git.status == "ok", checks)
        checks.insert(0, _platform_check(workspace_paths))
        for runtime in sorted({"claude"} | (runtimes & {"codex", "agy", "qwen"})):
            checks.extend(runtime_checks(runtime))
        checks.extend(sandbox_checks(runtimes))
        if ws is None and git.status == "ok":
            checks.extend(_identity_checks(start or Path.cwd(), local=False))
        return DoctorReport(
            ok=[check for check in checks if check.status == "ok"],
            warn=[check for check in checks if check.status == "warn"],
            fail=[check for check in checks if check.status == "fail"],
        )

    @staticmethod
    def _workspace_checks(
        start: Path | None, has_git: bool, checks: list[Check],
    ) -> tuple[Workspace | None, set[str], list[Path]]:
        try:
            ws = Workspace.find(start)
        except (ConfigError, OSError, UnicodeError) as exc:
            if os.environ.get("COBAN_WORKSPACE"):
                checks.append(Check("workspace.config", "fail", f"{exc}. Unset the override and run doctor inside "
                                    "your workspace.", "unset COBAN_WORKSPACE"))
            else:
                checks.append(Check("workspace.config", "warn", "No workspace found. Workspace checks were skipped."))
            return None, set(), []

        config_path = ws.root / CONFIG_FILE
        workspace_paths = [ws.root]
        try:
            cfg = ws.config
        except (ConfigError, OSError, UnicodeError) as exc:
            checks.append(Check("workspace.config", "fail", str(exc), _edit(config_path)))
            if has_git:
                checks.extend(_identity_checks(ws.root, local=False))
            return ws, set(), workspace_paths
        checks.append(Check("workspace.config", "ok", f"{config_path} matches Coban's config schema."))
        agent_checks, agents = _agent_checks(ws, cfg)
        checks.extend(agent_checks)
        runtimes = _configured_runtimes(cfg, agents)
        builtins = runtimes - cfg.runtimes.keys()
        for runtime in sorted(runtimes & cfg.runtimes.keys()):
            binary = cfg.runtimes[runtime].binary
            if binary and not shutil.which(binary):
                checks.append(Check(runtime, "fail", f"{binary} for runtime {runtime} is missing from PATH. "
                                    "Install the binary or update the runtime command.", _edit(config_path)))
            elif binary:
                checks.append(Check(runtime, "ok", f"{binary} for runtime {runtime} is on PATH."))

        has_checkout = False
        for project in cfg.projects:
            try:
                path = ws.project_path(project)
                workspace_paths.append(path.resolve())
                result = _project_check(project.name, path, config_path, has_git)
            except (OSError, RuntimeError, ValueError):
                result = Check(f"project.{project.name}", "fail", f"Cannot resolve the path for {project.name}.",
                               _edit(config_path))
            checks.append(result)
            if result.status == "ok":
                has_checkout = True
                checks.extend(_identity_checks(path, local=True))
            if result.status != "fail":
                for runtime in sorted(builtins & {"claude", "codex", "agy", "qwen"}):
                    if trust := trust_check(runtime, project.name, path):
                        checks.append(trust)
        if has_git and not has_checkout:
            checks.extend(_identity_checks(ws.root, local=False))
        return ws, builtins, workspace_paths
