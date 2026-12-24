"""Immutable results of permission rule matching."""

from dataclasses import dataclass


@dataclass(frozen=True)
class Match:
    """A rule decision; only approve permits a one-time keypress."""

    outcome: str
    rule: str = ""
    reason: str = ""
