"""Read and publish outbox files relative to symlink-safe directory descriptors."""

import os
import stat
from collections.abc import Generator
from contextlib import contextmanager, suppress
from pathlib import Path
from uuid import uuid4

from coban.core.outbox.models import OUTBOX_PATH

MAX_REQUEST_BYTES = 64 * 1024
_DIRECTORY_FLAGS = os.O_DIRECTORY | os.O_NOFOLLOW


@contextmanager
def open_directory(path: Path, *, create: bool = False) -> Generator[int]:
    """Open a registered path without following links in any component."""
    parts = path.parts[1:]
    worktree_index = len(parts) - len(OUTBOX_PATH) - 2
    directory = os.open(path.anchor, os.O_PATH | _DIRECTORY_FLAGS)
    try:
        for index, part in enumerate(parts):
            if create and index > worktree_index:
                with suppress(FileExistsError):
                    os.mkdir(part, mode=0o700, dir_fd=directory)
                os.fsync(directory)
            # O_PATH needs traversal permission only on the checkout's ancestors.
            mode = os.O_RDONLY if index == len(parts) - 1 or (create and index >= worktree_index) else os.O_PATH
            child = os.open(part, mode | _DIRECTORY_FLAGS, dir_fd=directory)
            os.close(directory)
            directory = child
        yield directory
    finally:
        os.close(directory)


def publish(directory: int, filename: str, content: bytes) -> None:
    """Make a fully synced request visible with one atomic rename."""
    temporary = f".{uuid4().hex}.tmp"
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=directory)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, filename, src_dir_fd=directory, dst_dir_fd=directory)
        os.fsync(directory)
    finally:
        with suppress(FileNotFoundError):
            os.unlink(temporary, dir_fd=directory)


def read(directory: int, filename: str) -> tuple[int, bytes]:
    """Read a bounded regular file and its modification time without following links."""
    fd = os.open(filename, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
    try:
        metadata = os.fstat(fd)
        if not stat.S_ISREG(metadata.st_mode) or metadata.st_nlink != 1 or metadata.st_size > MAX_REQUEST_BYTES:
            raise ValueError("unsafe outbox file")
        with os.fdopen(fd, "rb", closefd=False) as stream:
            content = stream.read(MAX_REQUEST_BYTES + 1)
    finally:
        os.close(fd)
    if len(content) > MAX_REQUEST_BYTES:
        raise ValueError("oversized outbox file")
    return metadata.st_mtime_ns, content
