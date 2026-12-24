"""Describe hook payloads and protocol results without tightening accepted input."""

from dataclasses import dataclass
from typing import Literal, TypedDict

from pydantic import BaseModel, ConfigDict


class ClaudeToolInput(TypedDict, total=False):
    """Identify a file or notebook targeted by a Claude tool."""

    file_path: str
    notebook_path: str


class ClaudePreToolPayload(TypedDict, total=False):
    """Describe the edit target supplied by a PreToolUse hook."""

    tool_input: ClaudeToolInput


class CodexNotifyPayload(TypedDict, total=False):
    """Identify the Codex event; only agent-turn-complete marks a run idle."""

    type: str


class ClaimSnapshot(BaseModel):
    """Local edit policy captured by the host for one outbox generation."""

    model_config = ConfigDict(extra="forbid", strict=True)
    role: Literal["worker", "reviewer"]
    mode: Literal["off", "auto", "strict"]
    mine: list[str]
    others: dict[str, list[str]]


class PromptContext(TypedDict):
    """Attach inbox context to the owner's submitted prompt."""

    hookEventName: Literal["UserPromptSubmit"]
    additionalContext: str


class PromptOutput(TypedDict):
    """Wrap the Claude UserPromptSubmit protocol output."""

    hookSpecificOutput: PromptContext


@dataclass(frozen=True)
class HookResult:
    """Return a hook decision and optional protocol messages to its transport."""

    exit_code: Literal[0, 2] = 0
    stderr: str | None = None
    stdout: PromptOutput | None = None
