"""Immutable results for session handoff checks."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class HandoffCheckResult:
    """Outcome of checking the workspace's session handoff file."""

    ok: bool
    path: Path
    problems: list[str]
