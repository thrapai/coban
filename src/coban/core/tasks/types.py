"""Task lifecycle values and permitted transitions."""

from enum import StrEnum


class TaskStatus(StrEnum):
    """Persisted task lifecycle states."""

    DRAFT = "draft"
    TODO = "todo"
    RUNNING = "running"
    IN_REVIEW = "in_review"
    CHANGES_REQUESTED = "changes_requested"
    APPROVED = "approved"
    SUBMITTED = "submitted"
    MERGED = "merged"
    BLOCKED = "blocked"
    FAILED = "failed"
    CANCELLED = "cancelled"


TASK_STATUSES = tuple(TaskStatus)
TERMINAL = {TaskStatus.MERGED, TaskStatus.CANCELLED}

TRANSITIONS: dict[str, set[str]] = {
    "draft": {"todo", "cancelled"},
    "todo": {"draft", "running", "blocked", "cancelled"},
    "running": {"in_review", "approved", "blocked", "failed", "cancelled", "todo"},
    "in_review": {"approved", "changes_requested", "blocked", "failed", "cancelled"},
    "changes_requested": {"running", "blocked", "failed", "cancelled"},
    "approved": {"merged", "submitted", "blocked", "cancelled"},
    "submitted": {"merged", "blocked", "cancelled"},
    "blocked": {"todo", "running", "in_review", "approved", "failed", "cancelled"},
    "failed": {"todo", "cancelled"},
    "merged": set(),
    "cancelled": set(),
}
