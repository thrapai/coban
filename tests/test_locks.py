"""File locks exclude repeat acquisition and release on every exit path."""

import fcntl
from contextlib import nullcontext
from pathlib import Path

import pytest

from coban.locks import file_lock


def test_file_lock_is_not_reentrant(tmp_path: Path) -> None:
    path = tmp_path / "nested" / "task.lock"
    with file_lock(path), path.open("w") as contender:
        with pytest.raises(BlockingIOError):
            fcntl.flock(contender, fcntl.LOCK_EX | fcntl.LOCK_NB)


def test_nonblocking_file_lock_skips_held_lock(tmp_path: Path) -> None:
    path = tmp_path / "task.lock"
    with file_lock(path), file_lock(path, blocking=False) as acquired:
        assert acquired is False
    with file_lock(path, blocking=False) as acquired:
        assert acquired is True


@pytest.mark.parametrize("fail", [False, True])
def test_file_lock_releases_on_exit(tmp_path: Path, fail: bool) -> None:
    path = tmp_path / "task.lock"
    with path.open("w") as contender:
        with pytest.raises(ValueError) if fail else nullcontext():
            with file_lock(path):
                if fail:
                    raise ValueError("leave the protected operation")
        fcntl.flock(contender, fcntl.LOCK_EX | fcntl.LOCK_NB)
        fcntl.flock(contender, fcntl.LOCK_UN)
