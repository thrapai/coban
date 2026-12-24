"""Cross-process locks (sheep, Bubi and Çoban all run coban concurrently)."""

from __future__ import annotations

import fcntl
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path


def remove_task_locks(state_dir: Path, task_id: int) -> None:
    """Remove only per-task locks after the caller confirms the task is terminal."""
    for prefix in ("launch", "review", "checks"):
        (state_dir / f"{prefix}-{task_id}.lock").unlink(missing_ok=True)


@contextmanager
def file_lock(path: Path, *, blocking: bool = True) -> Generator[bool | None]:
    """Hold an exclusive process lock until exit.

    With blocking=False, yield whether the lock was acquired.

    This lock is not reentrant: locking the same path again blocks, even in the
    same process. Acquire it once at the public entry point, before private helpers.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a") as fh:
        try:
            fcntl.flock(fh, fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB))
        except BlockingIOError:
            if blocking:
                raise
            yield False
            return
        try:
            yield None if blocking else True
        finally:
            fcntl.flock(fh, fcntl.LOCK_UN)
