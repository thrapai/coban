"""Immutable task and flock read projections in wire field order."""

from dataclasses import dataclass
from typing import Any

from coban.core.tasks.models import CobanDecision


@dataclass(frozen=True)
class TaskRow:
    """Common task fields shared by compact and detailed views."""

    id: str
    project: str
    title: str
    status: str
    agent: str | None
    profile: str | None
    review_profile: str | None
    runtime: str | None
    effort: str | None
    review_effort: str | None
    depends_on: list[str]
    branch: str | None


@dataclass(frozen=True)
class FullTask(TaskRow):
    """Task content added by full list and edit responses."""

    owns: Any
    summary: str | None
    body: str


@dataclass(frozen=True)
class TaskDetail(FullTask):
    """Full task with its worktree and recorded usage."""

    worktree: str | None
    usage: dict[str, Any]
    then: str | None
    decisions: list[CobanDecision]
    shots: list[str]


@dataclass(frozen=True)
class ListedTask:
    """Task row and effective agent label for the CLI table."""

    task: TaskRow
    agent_label: str


@dataclass(frozen=True)
class StatusTask:
    """Open task with its reviewer expectation and token totals."""

    id: str
    project: str
    title: str
    status: str
    agent: str | None
    profile: str | None
    review_profile: str | None
    runtime: str | None
    effort: str | None
    review_effort: str | None
    agent_label: str
    usage: dict[str, Any]
    depends_on: list[str]
    reviewer: bool
    checks: dict[str, Any] | None = None


@dataclass(frozen=True)
class StatusSheep:
    """Live run with liveness and activity ages."""

    sheep: str
    task: str
    title: str
    role: str
    profile: str | None
    runtime: str
    state: str
    alive: bool
    age: str
    quiet: str
    nudges: int
    agent: str
    effort: str | None
    agent_label: str


@dataclass(frozen=True)
class StatusView:
    """Flock snapshot including warnings and durable approval history."""

    warnings: list[str]
    notes: list[str]
    auto_approvals: dict[str, Any]
    sheep: list[StatusSheep]
    tasks: list[StatusTask]
    counts: dict[str, int]
    inbox: list[str]
    bubi_last_pass: str
