"""Shared result and process probing for the setup checks."""

from __future__ import annotations

import platform
import re
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

Status = Literal["ok", "warn", "fail"]


@dataclass(frozen=True)
class Check:
    """One diagnostic and its suggested repair command, when applicable."""

    name: str
    status: Status
    message: str
    fix: str | None = None


def probe(
    *command: str, cwd: Path | None = None, env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str] | None:
    """Run a bounded read-only command without prompting or forwarding its output."""
    try:
        return subprocess.run(
            command, cwd=cwd, env=env, stdin=subprocess.DEVNULL,
            capture_output=True, text=True, errors="replace", timeout=5, check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None


def package_fix(package: str) -> str:
    """Choose an install command for a supported package manager."""
    if platform.system() == "Darwin":
        if package == "git" and not shutil.which("brew"):
            return "xcode-select --install"
        return f"brew install {package}"
    for binary, command, names in (
        ("apt-get", "sudo apt-get install", {"unshare": "util-linux"}),
        ("dnf", "sudo dnf install", {"unshare": "util-linux"}),
        ("pacman", "sudo pacman -S", {"unshare": "util-linux"}),
        ("zypper", "sudo zypper install", {"unshare": "util-linux"}),
        ("apk", "sudo apk add", {"unshare": "util-linux"}),
        ("brew", "brew install", {}),
    ):
        if shutil.which(binary):
            return f"{command} {names.get(package, package)}"
    return f"sudo apt-get install {'util-linux' if package == 'unshare' else package}"


def version_check(name: str, flag: str, fix: str, *, minimum: tuple[int, ...] = ()) -> Check:
    """Check that the executable runs and returns a supported version."""
    binary = shutil.which(name)
    if not binary:
        return Check(name, "fail", f"{name} is missing from PATH.", fix)
    result = probe(binary, flag, cwd=Path.home())
    if not result or result.returncode or not result.stdout.strip():
        return Check(name, "fail", f"Could not read the {name} version.", fix)
    version = result.stdout.strip().splitlines()[0]
    if minimum:
        match = re.search(r"\b(\d+)\.(\d+)\.(\d+)\b", version)
        if match and tuple(map(int, match.groups())) < minimum:
            required = ".".join(map(str, minimum))
            return Check(name, "fail", f"{version} is installed. Coban needs {name} {required} or newer.", fix)
    return Check(name, "ok", version)
