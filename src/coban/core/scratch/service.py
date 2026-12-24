"""Inspect and clean one-off inputs without reading their contents."""

from __future__ import annotations

import os
import shutil
import time
from contextlib import closing, suppress
from dataclasses import dataclass
from fnmatch import fnmatch
from pathlib import Path

from pathspec import GitIgnoreSpec

from coban.config import parse_duration
from coban.core.errors import UserInputError
from coban.core.scratch import ATTACHMENTS_DIR, INBOX_DIR
from coban.core.tasks.service import TaskService
from coban.core.tasks.types import TERMINAL
from coban.store import Store, tid
from coban.workspace import Workspace

_README = Path("scratch/README.md")
_PLACEHOLDERS = {directory / ".gitkeep" for directory in (INBOX_DIR, ATTACHMENTS_DIR)}


@dataclass(frozen=True)
class ScratchFile:
    """A workspace-relative cleanup entry or input with its size and age in seconds."""

    path: str
    size: int
    age: float


def _entry(root: Path, path: Path, now: float) -> ScratchFile:
    info = path.lstat()
    return ScratchFile(str(path.relative_to(root)), info.st_size, max(0, now - info.st_mtime))


class ScratchService:
    """Manage scratch inputs while preserving the inbox and live task attachments."""

    @staticmethod
    def list_files(root: Path) -> list[ScratchFile]:
        """List files recursively without traversing directory symlinks."""
        scratch = root / "scratch"
        if scratch.is_symlink() or not scratch.is_dir():
            return []
        now = time.time()
        files = []
        for directory, dirs, names in os.walk(scratch, followlinks=False):
            names += [name for name in dirs if (Path(directory) / name).is_symlink()]
            for name in names:
                path = Path(directory) / name
                if path.relative_to(root) not in _PLACEHOLDERS:
                    with suppress(FileNotFoundError):
                        files.append(_entry(root, path, now))
        return sorted(files, key=lambda file: file.path)

    @staticmethod
    def warnings(root: Path) -> list[str]:
        """Report missing setup and secret-looking names, using names only."""
        warnings = []
        scratch = root / "scratch"
        ignore = root / ".gitignore"
        spec = GitIgnoreSpec.from_lines(ignore.read_text().splitlines() if ignore.is_file() else [])
        files = ScratchService.list_files(root)
        if (not scratch.is_dir() or scratch.is_symlink()
                or not spec.match_file("scratch/.coban-ignore-check")
                or any(not spec.match_file(directory / ".coban-ignore-check")
                       for directory in (INBOX_DIR, ATTACHMENTS_DIR))
                or any(not spec.match_file(file.path) for file in files if Path(file.path) != _README)):
            warnings.append(
                "Warning: scratch/ is missing or not ignored. Create scratch/ and add "
                "'scratch/*' and '!scratch/README.md' to .gitignore. Use a real directory, not a symlink."
            )
        for file in files:
            name = Path(file.path).name.lower()
            if (any(fnmatch(name, pattern) for pattern in (".env*", "*.pem", "*.key", "id_*"))
                    or any(word in name for word in ("secret", "token", "credential"))):
                warnings.append(
                    f"Warning: {file.path} looks like a secret. Keep secrets outside the workspace, "
                    "e.g. ~/.config/coban/secrets/ with mode 600."
                )
        return warnings

    @staticmethod
    def candidates(root: Path, older: str = "7d", all_files: bool = False) -> list[ScratchFile]:
        """Select finished task folders and loose scratch files old enough to remove."""
        try:
            seconds = parse_duration(older)
        except ValueError as exc:
            raise UserInputError(str(exc)) from exc
        candidates = [
            file for file in ScratchService.list_files(root)
            if (all_files or file.age > seconds)
            and Path(file.path) != _README
            and not Path(file.path).is_relative_to(INBOX_DIR)
            and not Path(file.path).is_relative_to(ATTACHMENTS_DIR)
        ]
        attachments = root / ATTACHMENTS_DIR
        if (root / "scratch").is_symlink() or attachments.is_symlink() or not attachments.is_dir():
            return candidates
        db_path = Workspace(root).db_path
        if db_path.is_file():
            store = Store(db_path)
            with closing(store.db):
                finished = TaskService.tasks(store, status=",".join(sorted(TERMINAL)))
            now = time.time()
            for task in finished:
                path = attachments / tid(task.id)
                if not path.is_symlink() and path.is_dir():
                    with suppress(FileNotFoundError):
                        candidates.append(_entry(root, path, now))
        return sorted(candidates, key=lambda entry: entry.path)

    @staticmethod
    def clean(root: Path, older: str = "7d", all_files: bool = False, yes: bool = False) -> list[str]:
        """Remove selected inputs only after explicit confirmation."""
        if not yes:
            raise UserInputError("Confirm scratch cleanup with yes=true (CLI: --yes).")
        removed = []
        for file in ScratchService.candidates(root, older, all_files):
            relative = Path(file.path)
            path = root / relative
            if path.parent.resolve() != root.resolve() / relative.parent:
                continue
            try:
                if relative.parent == ATTACHMENTS_DIR:
                    if path.is_symlink():
                        continue
                    shutil.rmtree(path)
                else:
                    path.unlink()
            except FileNotFoundError:
                continue
            removed.append(file.path)
        return removed
