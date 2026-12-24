"""Shell sheep: the agent's instructions are a bash script. Used for tests and
for scripted chores that need no LLM."""

from __future__ import annotations

from coban.core.sheep.staging import write_text
from coban.runtimes.base import LaunchSpec, TmuxRuntime, q


class ShellRuntime(TmuxRuntime):
    """Run agent instructions as a Bash script for scripted work."""

    name = "shell"
    interrupt_keys = ["C-c"]
    supported_efforts = ()

    def prepare(self, spec: LaunchSpec) -> None:
        """Write the agent's instructions verbatim with a final newline."""
        write_text(spec.input_dir / "script.sh", spec.agent.instructions + "\n")

    def command(self, spec: LaunchSpec) -> str:
        """Invoke Bash on the prepared instruction script."""
        return f"bash {q(spec.input_dir / 'script.sh')}"
