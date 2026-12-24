"""Persist and describe the exact permission menu that Çoban can answer."""

from pydantic import BaseModel, ConfigDict

from coban.runtimes.base import PendingPrompt
from coban.store import Rec

GONE = "The prompt is gone or changed."


def displayed_command(prompt: PendingPrompt) -> str | None:
    """Keep the rendered command rows when the runtime may have wrapped them."""
    return prompt.command_alternates[-1] if prompt.command_alternates else prompt.command


class ApprovalRequest(BaseModel):
    """Snapshot of the permission prompt, its sheep and the task's file claims."""

    model_config = ConfigDict(extra="forbid")

    menu: str
    command: str | None
    path: str | None
    reason: str
    options: tuple[str, ...]
    sheep: str
    task: str
    owns: list[str]
    runtime: str
    target: str
    respawns: int
    policy_reason: str

    def matches(self, run: Rec, prompt: PendingPrompt | None) -> bool:
        """Check that the same request is still visible in the same session."""
        return bool(
            prompt and prompt.can_answer
            and (run.target, run.runtime, run.respawns) == (self.target, self.runtime, self.respawns)
            and (prompt.text, displayed_command(prompt), prompt.path, prompt.options)
            == (self.menu, self.command, self.path, self.options)
        )
