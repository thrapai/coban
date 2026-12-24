"""Actions supported by the sheep request transport."""

from enum import StrEnum


class OutboxAction(StrEnum):
    """The sheep CLI commands carried by version one requests."""

    ASK = "ask"
    TASK_DONE = "task done"
    REVIEW_APPROVE = "review approve"
    REVIEW_CHANGES = "review request-changes"
    MEMORY_ADD = "memory add"
    SHOT = "shot"
    CLAUDE_PRE_TOOL = "hook claude-pre-tool"
    CLAUDE_BUSY = "hook claude-busy"
    CLAUDE_STOP = "hook claude-stop"
    CODEX_NOTIFY = "hook codex-notify"
