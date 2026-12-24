"""Validate the wire format and carry host-owned outbox identity."""

from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter

from coban.core.outbox.types import OutboxAction
from coban.core.shot.models import ShotOptions

HEX_ID = r"[0-9a-f]{32}"
OUTBOX_PATH = (".coban-task", "outbox")


class _WireModel(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)


class _Envelope(_WireModel):
    version: Annotated[int, Field(ge=1, le=1)]
    id: Annotated[str, Field(pattern=f"^{HEX_ID}$")]


class _AskPayload(_WireModel):
    question: str


class _DonePayload(_WireModel):
    summary: str
    head: Annotated[str, Field(pattern=r"^(?:[0-9a-f]{40}|[0-9a-f]{64})$")]


class _ReviewPayload(_WireModel):
    notes: str


class _MemoryPayload(_WireModel):
    text: str
    scope: Literal["shared", "project", "agent"]
    project: str | None = None
    agent: str | None = None


class AskRequest(_Envelope):
    """A question to deliver to Çoban."""

    action: Literal[OutboxAction.ASK]
    payload: _AskPayload


class DoneRequest(_Envelope):
    """A task submission bound to the checkout's HEAD at submission."""

    action: Literal[OutboxAction.TASK_DONE]
    payload: _DonePayload


class ReviewRequest(_Envelope):
    """An approval or request for changes with optional notes."""

    action: Literal[OutboxAction.REVIEW_APPROVE, OutboxAction.REVIEW_CHANGES]
    payload: _ReviewPayload


class MemoryRequest(_Envelope):
    """A note with the scope and selectors supplied by the sheep."""

    action: Literal[OutboxAction.MEMORY_ADD]
    payload: _MemoryPayload


class _HookPayload(_WireModel):
    edit_path: str | None = None
    thread_id: str | None = None


class HookRequest(_Envelope):
    """Report a local lifecycle, edit or Codex session event."""

    action: Literal[
        OutboxAction.CLAUDE_PRE_TOOL, OutboxAction.CLAUDE_BUSY, OutboxAction.CLAUDE_STOP, OutboxAction.CODEX_NOTIFY,
    ]
    payload: _HookPayload


class ShotRequest(_Envelope):
    """Request screenshots from the assigned task worktree."""

    action: Literal[OutboxAction.SHOT]
    payload: ShotOptions


OutboxRequest = Annotated[
    AskRequest | DoneRequest | ReviewRequest | MemoryRequest | HookRequest | ShotRequest, Field(discriminator="action")
]
REQUEST_SCHEMA: TypeAdapter[OutboxRequest] = TypeAdapter(OutboxRequest)


@dataclass(frozen=True)
class OutboxRegistration:
    """The host's binding of an outbox directory to a run and review round."""

    task_id: int
    run_id: int
    role: str
    worktree: Path
    generation: str
    review_round: int

    @property
    def path(self) -> Path:
        """The absolute directory to pass to the launch in COBAN_OUTBOX."""
        return self.worktree.joinpath(*OUTBOX_PATH, self.generation)


@dataclass(frozen=True)
class PendingRequest:
    """A validated request paired with its host-owned registration."""

    registration: OutboxRegistration
    request: OutboxRequest


class OutboxResult(BaseModel):
    """The durable answer published back to the submitting outbox."""

    accepted: bool
    message: str
