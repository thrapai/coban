"""Canonical verdict strings written by the review gate."""

from enum import StrEnum


class ReviewDecision(StrEnum):
    """Keep persisted verdict spellings stable across review rounds."""

    APPROVE = "approve"
    CHANGES = "changes"
