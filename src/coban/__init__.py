"""Çoban — a shepherd for your AI coding agents."""

from pathlib import Path

__version__ = "0.1.0"


def install_stamp() -> str:
    """Identify the install, including same-version reinstalls from cached wheels."""
    try:
        stat = Path(__file__).stat()
    except FileNotFoundError:  # A reinstall can briefly remove the package.
        return f"{__version__}:missing"
    # uv may preserve mtimes; inode replacement distinguishes cached-wheel reinstalls.
    return f"{__version__}:{stat.st_ino}:{stat.st_mtime_ns}:{stat.st_size}"


STARTED_INSTALL = install_stamp()
