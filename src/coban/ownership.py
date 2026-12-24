"""File ownership: tasks claim gitignore-style patterns; claims must not overlap."""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

import pathspec

_GLOB = re.compile(r"[*?\[]")


def _spec(patterns: list[str]) -> pathspec.PathSpec:
    return pathspec.PathSpec.from_lines("gitignore", patterns)


def literal_base(pattern: str) -> str:
    """Find the literal path prefix before the first glob component."""
    parts: list[str] = []
    for part in pattern.strip("/").split("/"):
        if _GLOB.search(part):
            break
        parts.append(part)
    return "/".join(parts)


def overlaps(a: list[str], b: list[str], files: list[str]) -> list[str]:
    """Paths (real or probe) matched by both pattern sets."""
    if not a or not b:
        return []
    sa, sb = _spec(a), _spec(b)
    probes = set(files)
    for p in a + b:
        base = literal_base(p)
        if base:
            probes |= {base, f"{base}/__probe__", f"{base}/x/__probe__"}
    hits = {f for f in probes if sa.match_file(f) and sb.match_file(f)}
    real = hits & set(files)
    if real:
        return sorted(real)
    return sorted({h.split("/__probe__")[0].removesuffix("/x") for h in hits})


@dataclass(frozen=True)
class Conflict:
    """Identify a task whose claims overlap the requested paths."""

    task_id: int
    paths: list[str]


def find_conflicts(
    mine: list[str], others: dict[int, list[str]], files: list[str]
) -> list[Conflict]:
    """Find tasks with overlapping claims, including paths that do not exist yet."""
    out: list[Conflict] = []
    for task_id, patterns in others.items():
        paths = overlaps(mine, patterns, files)
        if paths:
            out.append(Conflict(task_id, paths))
    return out


def owner_of(path: str, others: dict[int, list[str]]) -> int | None:
    """Find the first task whose claims match the path."""
    for task_id, patterns in others.items():
        if _spec(patterns).match_file(path):
            return task_id
    return None


@dataclass(frozen=True)
class Decision:
    """Describe whether a path edit is allowed, claimable or denied."""

    action: str  # allow | claim | deny
    owner: int | None = None
    reason: str = ""


def check_path(
    rel_path: str, mine: list[str], others: dict[int, list[str]], mode: str
) -> Decision:
    """Can a task with claims `mine` edit `rel_path`?"""
    if mode == "off" or (mine and _spec(mine).match_file(rel_path)):
        return Decision("allow")
    owner = owner_of(rel_path, others)
    if owner is not None:
        return Decision("deny", owner, f"{rel_path} is owned by T-{owner}")
    if mode == "auto":
        return Decision("claim")
    return Decision("deny", None, f"{rel_path} is outside this task's claims")


def relative_to(path: str, root: Path) -> str | None:
    """Path relative to the worktree root, or None if it lies outside."""
    p = Path(path)
    if not p.is_absolute():
        p = root / p
    try:
        return p.resolve().relative_to(root.resolve()).as_posix()
    except ValueError:
        return None
