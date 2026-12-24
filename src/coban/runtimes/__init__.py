"""Runtime lookup: built-ins, YAML-defined CLIs, then `coban.runtimes` entry points."""

from __future__ import annotations

from importlib.metadata import entry_points

from coban.config import ConfigError, Effort, WorkspaceConfig
from coban.runtimes.agy import AgyRuntime
from coban.runtimes.base import LaunchSpec, Runtime, TmuxRuntime
from coban.runtimes.claude import ClaudeRuntime
from coban.runtimes.codex import CodexRuntime
from coban.runtimes.generic import GenericRuntime
from coban.runtimes.qwen import QwenRuntime
from coban.runtimes.shell import ShellRuntime

BUILTIN: dict[str, type[Runtime]] = {
    "agy": AgyRuntime,
    "claude": ClaudeRuntime,
    "codex": CodexRuntime,
    "qwen": QwenRuntime,
    "shell": ShellRuntime,
}

__all__ = [
    "LaunchSpec",
    "Runtime",
    "TmuxRuntime",
    "get_runtime",
    "is_confined_builtin",
    "runtime_names",
    "runtime_supported_efforts",
]


def runtime_names(config: WorkspaceConfig) -> set[str]:
    """List known runtime names without loading entry-point plugins."""
    return {*BUILTIN, *config.runtimes, *(ep.name for ep in entry_points(group="coban.runtimes"))}


def runtime_supported_efforts(name: str, config: WorkspaceConfig) -> tuple[Effort, ...] | None:
    """Return declared effort support for a runtime without loading entry-point plugins."""
    if name in config.runtimes:
        return GenericRuntime.supported_efforts
    if name in BUILTIN:
        return BUILTIN[name].supported_efforts
    return None


def is_confined_builtin(name: str, config: WorkspaceConfig) -> bool:
    """Report whether name resolves to a confined built-in runtime."""
    return name not in config.runtimes and name in BUILTIN and BUILTIN[name].supports_worktree_only


def get_runtime(name: str, config: WorkspaceConfig) -> Runtime:
    """Resolve an open runtime name, preferring YAML overrides over built-ins and plugins."""
    if name in config.runtimes:
        return GenericRuntime(name, config.runtimes[name])
    if name in BUILTIN:
        return BUILTIN[name]()
    for ep in entry_points(group="coban.runtimes"):
        if ep.name == name:
            return ep.load()()
    raise ConfigError(f"unknown runtime {name!r}")
