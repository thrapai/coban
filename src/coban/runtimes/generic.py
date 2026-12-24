"""Any CLI agent, described in coban.yaml under `runtimes:`.

The {effort} placeholder is the effective effort, or empty when unset.

    runtimes:
      gemini:
        command: gemini -m {model} -i "$(cat {prompt_file})"
"""

from __future__ import annotations

import re
import shlex

from coban.config import RuntimeDef
from coban.core.sheep.staging import write_text
from coban.runtimes.base import LaunchSpec, TmuxRuntime, q

_ASSIGNMENT = re.compile(r"[A-Za-z_][A-Za-z_0-9]*=")
# Ignore quoted and escaped operators; those are arguments, not shell structure.
_SHELL_SYNTAX = re.compile(r"""'[^']*'|"(?:\\.|[^"\\])*"|\\.|(?P<operator>[;&|()\n])""")


class GenericRuntime(TmuxRuntime):
    """Run an open-ended YAML command template without runtime-specific hooks."""

    def __init__(self, name: str, spec: RuntimeDef) -> None:
        """Bind a runtime name to its YAML command and interaction settings."""
        self.name = name
        self.defn = spec
        self.interrupt_keys = spec.interrupt
        self.prompt_patterns = spec.prompt_patterns

    def _launch_options(self, spec: LaunchSpec) -> tuple[str | None, bool]:
        command = self.command(spec)
        words = shlex.split(command)
        executable = next((word for word in words if not _ASSIGNMENT.match(word)), None)
        compound = executable == "cd" or any(
            match.group("operator") for match in _SHELL_SYNTAX.finditer(command)
        )
        binary = self.defn.binary if self.defn.binary is not None else (
            None if compound else executable
        )
        return binary, not (compound or _ASSIGNMENT.match(command.lstrip()))

    def prepare(self, spec: LaunchSpec) -> None:
        """Write combined instructions and task text for command placeholders."""
        write_text(
            spec.input_dir / "full-prompt.md",
            f"{spec.system_prompt}\n\n---\n\n{spec.task_prompt}"
        )

    def command(self, spec: LaunchSpec) -> str:
        """Expand YAML placeholders, quoting paths while preserving command text."""
        d = spec.input_dir
        model = spec.profile.model if spec.profile is not None else spec.agent.model
        return self.defn.command.format(
            model=model or "",
            effort=spec.effort or "",
            prompt_file=q(d / "full-prompt.md"),
            task_file=q(d / "prompt.md"),
            system_file=q(d / "system.md"),
            workdir=q(spec.workdir),
            run=spec.run_name,
        )
