"""Check outcomes and durable review verdicts without input normalization."""

from dataclasses import dataclass


@dataclass(frozen=True)
class CheckResult:
    """Report whether project checks passed with their existing rendered output."""

    passed: bool
    output: str


@dataclass(frozen=True)
class ReviewVerdict:
    """Carry a saved verdict and its complete notes for one review round."""

    id: int
    task_id: int
    round: int
    run_id: int | None
    verdict: str
    notes: str
    created_at: float
