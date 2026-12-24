"""Memory: dated Markdown notes under memory/{shared,projects/<p>,agents/<a>}."""

from __future__ import annotations

import time
from pathlib import Path

from coban.gitops import slugify


def scope_dir(root: Path, scope: str, project: str | None = None, agent: str | None = None) -> Path:
    if scope == "shared":
        return root / "shared"
    if scope == "project":
        if not project:
            raise ValueError("project scope needs a project")
        return root / "projects" / project
    if scope == "agent":
        if not agent:
            raise ValueError("agent scope needs an agent")
        return root / "agents" / agent
    raise ValueError(f"unknown scope {scope!r} (shared, project, agent)")


def add(root: Path, scope: str, text: str, project=None, agent=None, source: str = "") -> Path:
    d = scope_dir(root, scope, project, agent)
    d.mkdir(parents=True, exist_ok=True)
    first = text.strip().splitlines()[0] if text.strip() else "note"
    path = d / f"{time.strftime('%Y-%m-%d')}-{slugify(first, 50)}.md"
    n = 2
    while path.exists():
        path = path.with_name(f"{path.stem.rsplit('~', 1)[0]}~{n}.md")
        n += 1
    footer = f"\n\n_— {source}, {time.strftime('%Y-%m-%d')}_\n" if source else "\n"
    path.write_text(text.strip() + footer)
    return path


def index(
    root: Path, project: str | None, agent: str | None, limit: int = 30
) -> list[tuple[str, Path]]:
    """(first line, path) for relevant notes, newest first."""
    dirs = [root / "shared"]
    if project:
        dirs.append(root / "projects" / project)
    if agent:
        dirs.append(root / "agents" / agent)
    files = [f for d in dirs if d.exists() for f in d.glob("*.md")]
    files.sort(key=lambda f: f.name, reverse=True)
    out = []
    for f in files[:limit]:
        lines = f.read_text().strip().splitlines()
        out.append(((lines[0].lstrip("# ") if lines else f.stem)[:120], f))
    return out
