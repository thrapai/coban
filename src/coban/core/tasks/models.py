"""Task command and Markdown import requests without input normalization."""

from dataclasses import dataclass
from typing import Any

from pydantic import BaseModel, ConfigDict, RootModel, field_validator

from coban.config import ProfileDef
from coban.core.review.models import ReviewVerdict
from coban.store import Rec


class CreateTaskRequest(BaseModel):
    """Carry task creation inputs while preserving ownership and effort defaults."""

    model_config = ConfigDict(extra="forbid")

    project: str
    # SQLite TEXT affinity converts legacy YAML scalars, including numbers and booleans.
    title: Any
    body: str = ""
    agent: str | None = None
    profile: str | None = None
    review_profile: str | None = None
    runtime: str | None = None
    # Legacy creation accepts arbitrary JSON ownership values; do not tighten it here.
    owns: Any = None
    depends_on: list[int] | None = None
    workflow: str | None = None
    effort: str | None = None
    review_effort: str | None = None
    review_runtime: str | None = None
    status: str = "draft"
    then_note: str | None = None


class EditTaskRequest(RootModel[dict[str, Any]]):
    """Keep explicit nulls and all legacy edit fields, including stored metadata."""

    @field_validator("root")
    @classmethod
    def _clear_overrides(cls, fields: dict[str, Any]) -> dict[str, Any]:
        cleaned = dict(fields)
        for field in ("effort", "review_effort"):
            if cleaned.get(field) == "default":
                cleaned[field] = None
        for field in ("profile", "review_profile"):
            if cleaned.get(field) in ("", "default"):
                cleaned[field] = None
        for field in ("runtime", "review_runtime", "then_note"):
            if cleaned.get(field) == "":
                cleaned[field] = None
        return cleaned


class MirrorImportRequest(BaseModel):
    """Validate parsed frontmatter while leaving per-field refusals independent."""

    model_config = ConfigDict(extra="forbid")

    metadata: dict[Any, Any]
    body: str


@dataclass(frozen=True)
class ResolvedLaunch:
    """Resolved profile or legacy runtime settings for one worker or reviewer launch."""

    profile_name: str | None
    profile: ProfileDef
    effort: str | None


@dataclass(frozen=True)
class CobanDecision:
    """A message from Çoban, with the original question excerpt for replies."""

    timestamp: float
    text: str
    question_id: str | None
    question: str | None


@dataclass(frozen=True)
class TaskDetails:
    """Task display data with its claims, reviews and sheep."""

    task: Rec
    claims: list[str]
    reviews: list[ReviewVerdict]
    runs: list[Rec]
    decisions: list[CobanDecision]
