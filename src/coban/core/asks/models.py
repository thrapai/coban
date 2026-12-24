"""Validate owner ask choices and describe the persisted record."""

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, computed_field, field_validator

AskKind = Literal["decide", "test", "approve", "merge"]
AskStatus = Literal["open", "parked", "answered", "closed"]
CHAT_LABEL = "💬 Chat about it"
HEADLINE_LIMIT = 60


class AskOption(BaseModel):
    """A labelled answer with optional guidance for the owner."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    label: str = Field(min_length=1)
    description: str | None = None
    recommended: bool = False

    @field_validator("label", "description")
    @classmethod
    def one_line(cls, value: str | None) -> str | None:
        """Keep choice labels and descriptions short enough for a question dialog."""
        if value is not None and len(value.splitlines()) > 1:
            raise ValueError("use one line for an option label or description")
        return value

    @computed_field
    @property
    def display_label(self) -> str:
        """Display a recommendation without changing the answer label."""
        return f"{self.label} (Recommended)" if self.recommended else self.label


class AskQuestion(BaseModel):
    """One question and its choices, with an empty list allowing free text."""

    model_config = ConfigDict(extra="forbid")

    text: str
    options: list[AskOption] | None = None


QUESTIONS = TypeAdapter(list[AskQuestion])


class OwnerAsk(BaseModel):
    """An owner ask as shown by the CLI and MCP tools."""

    id: str
    kind: AskKind
    project: str | None
    headline: str
    text: str
    questions: list[AskQuestion]
    status: AskStatus
    answer: str | list[str] | None
    note: str | None
    created_at: float
    updated_at: float
    answered_at: float | None
    chat_option: str = CHAT_LABEL
