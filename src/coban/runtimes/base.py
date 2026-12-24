"""The Runtime interface: how Çoban starts, talks to and stops one sheep.

Built-in runtimes run interactive CLIs in tmux (TmuxRuntime). A future runtime
that calls an LLM API directly implements Runtime without tmux.
"""

from __future__ import annotations

import errno
import re
import shlex
import shutil
from abc import ABC, abstractmethod
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from coban import gitops, tmux
from coban.config import AgentDef, Effort, ProfileDef, SkillRef
from coban.core.errors import UserInputError
from coban.core.sheep.staging import TASK_DIR, write_text
from coban.locks import file_lock

REVIEWER_TASK_WRITES = ("outbox", "tmp", "scratch")


@dataclass
class LaunchSpec:
    """Carry launch inputs and writable paths discovered during runtime preparation."""

    run_name: str
    session_id: str
    tmux_session: str
    workdir: Path
    runtime_dir: Path  # .coban/runtime/<run>: launch.sh, prompts, settings
    log_path: Path
    agent: AgentDef
    system_prompt: str
    task_prompt: str
    env: dict[str, str]
    coban_cmd: str  # absolute command that runs coban (for hooks)
    writable_dirs: list[Path] = field(default_factory=list)
    skills: list[SkillRef] = field(default_factory=list)
    remote_control: bool = False
    resume: bool = False
    effort: str | None = None
    staged_dir: Path | None = None
    worktree_only: bool = False
    role: str = "worker"
    profile: ProfileDef | None = None

    @property
    def input_dir(self) -> Path:
        """Locate the prepared inputs, including for stand-alone runtime callers."""
        if self.worktree_only and (
            self.staged_dir is None or self.workdir.resolve() not in self.staged_dir.resolve().parents
        ):
            raise UserInputError("Worktree-only launches require staged inputs in the checkout")
        return self.staged_dir if self.staged_dir is not None else self.runtime_dir


def update_trust_store(path: Path, update: Callable[[str], str]) -> None:
    """Serialize Coban trust updates and publish a complete file only when it changes."""
    path = path.resolve()

    def read() -> str:
        try:
            return path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return ""

    before = read()
    if update(before) == before:
        return
    with file_lock(path.with_name(f"{path.name}.coban.lock")):
        before = read()
        after = update(before)
        if after != before:
            if path.exists():
                # Atomic replacement also works on read-only files in writable directories.
                with path.open("r+"):
                    pass
            write_text(path, after)


def reviewer_writable_dirs(workdir: Path) -> list[Path]:
    """Return the checkout-local task directories a read-only reviewer may write to."""
    task_dir = workdir / TASK_DIR
    return [task_dir / name for name in REVIEWER_TASK_WRITES]


def validate_linked_worktree(workdir: Path) -> tuple[Path, Path]:
    """Verify workdir is a linked Git worktree and return its common and worktree Git dirs."""
    common = gitops.common_dir(workdir).resolve()
    git_dir = (workdir / gitops.git(workdir, "rev-parse", "--git-dir")).resolve()
    if git_dir.parent != common / "worktrees" or not (workdir / ".git").is_file():
        raise UserInputError("Worktree-only launches require a linked Git worktree")
    return common, git_dir


def prepare_git_dirs(spec: LaunchSpec) -> None:
    """Replace the common git grant with worktree metadata and sheep branch roots."""
    writable: list[Path] = []
    if spec.worktree_only:
        common, git_dir = validate_linked_worktree(spec.workdir)
        spec.writable_dirs = []
    else:
        common = gitops.common_dir(spec.workdir).resolve()
        git_dir = (spec.workdir / gitops.git(spec.workdir, "rev-parse", "--git-dir")).resolve()
        spec.writable_dirs = [path for path in spec.writable_dirs if path.resolve() != common]
    if git_dir != common:
        writable.append(git_dir)
    # Linked worktree commits need the common object store and Coban branch ref and reflog directories.
    writable.append(common / "objects")
    ref = gitops.git(spec.workdir, "symbolic-ref", "HEAD", check=False)
    if ref.startswith("refs/heads/coban/"):
        for directory in ((common / ref).parent, (common / "logs" / ref).parent):
            directory.mkdir(parents=True, exist_ok=True)
            writable.append(directory)
    for path in writable:
        if path not in [parent.resolve() for parent in spec.writable_dirs]:
            spec.writable_dirs.append(path)


def worktree_tool_reads(spec: LaunchSpec) -> list[str]:
    """Find read-only tool installs from the host launch environment."""
    local = Path.home().resolve() / ".local"
    data = local / "share"
    mise = data / "mise/installs"
    uv_python = data / "uv/python"
    paths = {uv_python} if uv_python.is_dir() and uv_python.resolve() == uv_python else set()

    coban = Path(shlex.split(spec.coban_cmd)[0])
    if coban.is_absolute() and coban.is_file():
        install = coban.parent.parent
        paths.add(install if (install / "pyvenv.cfg").is_file() else coban)
    if workspace := spec.env.get("COBAN_WORKSPACE"):
        shim = Path(workspace) / ".coban/bin/coban"
        if shim.is_file() and shim.resolve() == shim:
            paths.add(shim)

    for name in ("coban", "uv", "python", "python3", "node", "npm"):
        binary = shutil.which(name, path=spec.env.get("PATH"))
        if binary is None or not Path(binary).is_absolute():
            continue
        launcher = Path(binary)
        resolved = launcher.resolve()
        if resolved.is_relative_to(mise):
            install = mise.joinpath(*resolved.relative_to(mise).parts[:2])
            paths.add(install)
            if launcher.is_relative_to(mise):
                # PATH may use a mise version alias such as node/24.
                alias = mise.joinpath(*launcher.relative_to(mise).parts[:2])
                if alias.resolve() == install:
                    paths.add(alias)
        elif launcher.parent == local / "bin" and (
            launcher == resolved or any(resolved.is_relative_to(path) for path in paths)
        ):
            paths.add(launcher)

    return sorted(str(path) for path in paths if not path.is_relative_to(spec.workdir))


@dataclass(frozen=True)
class PendingPrompt:
    """A visible menu, with a command and one-time keys only when unambiguous."""

    text: str
    command: str | None = None
    approve_keys: tuple[str, ...] = ()
    command_alternates: tuple[str, ...] = ()
    kind: str = "permission"
    terminal_wrap: bool = False
    deny_keys: tuple[str, ...] = ()
    path: str | None = None
    reason: str = ""
    options: tuple[str, ...] = ()
    manual_approve_keys: tuple[str, ...] = ()

    @property
    def once_keys(self) -> tuple[str, ...]:
        """Return the one-time keys available to Çoban."""
        return self.manual_approve_keys or self.approve_keys

    @property
    def can_answer(self) -> bool:
        """Require a readable subject and explicit shortcuts for both decisions."""
        return bool(self.kind == "permission" and (self.command or self.path)
                    and self.once_keys and self.deny_keys and self.options)


def unselect_option(line: str) -> str:
    """Remove a selection marker from a numbered option."""
    return re.sub(r"^[›❯>]\s*(?=\d+[.)]\s)", "", line)


def permission_options(lines: list[str]) -> tuple[str, ...]:
    """Read numbered options and join their wrapped labels."""
    choices: list[str] = []
    for line in lines:
        line = unselect_option(line)
        if re.match(r"^\d+[.)]\s+\S", line):
            choices.append(line)
        elif line and choices:
            choices[-1] += " " + line
    return tuple(choices)


class Runtime(ABC):
    """Define the instance-method contract for built-in and plugin sheep runtimes."""

    name: str = ""
    #: Accept worktree-only launches and enforce their filesystem restrictions.
    supports_worktree_only: bool = False
    #: Accept configured args on worktree-only launches.
    accepts_worktree_args: bool = False
    #: Grant a confined worker the Git writes it needs to stage and commit.
    narrow_git_writes: bool = False
    #: True if out-of-claim edits are blocked while the sheep works (hooks).
    live_ownership: bool = False
    #: True if the runtime reports "turn finished" itself (hooks/notify).
    reports_idle: bool = False
    #: True if the runtime confirms (via hook) that the first prompt arrived.
    confirms_prompt: bool = False
    #: Regexes that mean "waiting for a human" on screen.
    prompt_patterns: list[str] = []
    #: Canonical effort levels accepted by this runtime, or None when unchecked.
    supported_efforts: tuple[Effort, ...] | None = None

    def ensure_folder_trust(
        self, paths: tuple[Path, ...], *, launch_env: dict[str, str] | None = None,
    ) -> str | None:
        """Record trust for these folders or raise UserInputError with the manual fix."""
        return None

    def folder_trust_warning(self, path: Path) -> str | None:
        """Report missing folder trust without writing to the runtime's store."""
        return None

    def exited_trust_prompt(self, screen: str) -> PendingPrompt | None:
        """Recognize a retained trust menu on an exited pane."""
        screen = re.sub(r"(?m)^Pane is dead(?: \(.*\))?\s*$", "", screen)
        menu = self.pending_prompt(screen)
        return menu if menu and menu.kind == "trust" else None

    def pending_prompt(self, screen: str) -> PendingPrompt | None:
        """Require a live menu footer and options, rather than phrases in tool output."""
        lines = [line.strip() for line in screen.strip().splitlines()[-60:]]
        footers = [i for i, line in enumerate(lines) if re.search(
            r"(?i)^(?:(?:press )?enter to (?:confirm|continue)|esc(?:ape)? to cancel)", line)]
        if not footers:
            return None
        footer = footers[-1]
        if any(line and not re.match(r"^[─━\-]{3,}", line) for line in lines[footer + 1:]):
            return None
        for pattern in self.prompt_patterns:
            for start in range(footer - 1, -1, -1):
                if not re.match(pattern, lines[start]):
                    continue
                menu = lines[start:footer + 1]
                options = [line for line in menu if re.match(
                    r"^[›❯>]?\s*\d+[.)]\s+\S", line)]
                if len(options) >= 2:
                    return PendingPrompt("\n".join(menu))
        return None

    @abstractmethod
    def start(self, spec: LaunchSpec) -> str:
        """Start the sheep and return a handle (tmux target)."""

    @abstractmethod
    def send(self, handle: str, text: str) -> None:
        """Deliver text to a running sheep's input."""

    @abstractmethod
    def interrupt(self, handle: str) -> None:
        """Ask the sheep to interrupt its current operation."""

    @abstractmethod
    def stop(self, handle: str) -> None:
        """Terminate the sheep's session."""

    @abstractmethod
    def is_alive(self, handle: str) -> bool:
        """Report whether the sheep's session still exists."""

    @abstractmethod
    def screen(self, handle: str, lines: int = 60) -> str:
        """Read recent visible output for watchdog decisions."""


class TmuxRuntime(Runtime):
    """Runs `command(spec)` in a tmux window via a generated launch.sh."""

    interrupt_keys: list[str] = ["Escape"]
    binary: str = ""

    @abstractmethod
    def command(self, spec: LaunchSpec) -> str:
        """Build the shell command to run inside launch.sh."""

    def prepare(self, spec: LaunchSpec) -> None:
        """Write any extra files the command needs."""

    def _launch_options(self, spec: LaunchSpec) -> tuple[str | None, bool]:
        """Return the preflight binary and whether the script can use exec."""
        return self.binary or shlex.split(self.command(spec))[0], True

    def start(self, spec: LaunchSpec) -> str:
        """Write launch files and start the sheep after checking its executable."""
        d = spec.runtime_dir
        d.mkdir(parents=True, exist_ok=True)
        write_text(spec.input_dir / "system.md", spec.system_prompt)
        write_text(spec.input_dir / "prompt.md", spec.task_prompt)
        binary, use_exec = self._launch_options(spec)
        if binary is not None and shutil.which(binary, path=spec.env.get("PATH")) is None:
            raise FileNotFoundError(errno.ENOENT, "Runtime binary not found", binary)
        self.prepare(spec)
        env = "\n".join(f"export {k}={shlex.quote(v)}" for k, v in spec.env.items())
        script = d / "launch.sh"
        script.write_text(
            "#!/usr/bin/env bash\n"
            f"{env}\n"
            f"cd {shlex.quote(str(spec.workdir))}\n"
            f"{'exec ' if use_exec else ''}{self.command(spec)}\n"
        )
        script.chmod(0o755)
        return tmux.new_window(
            spec.tmux_session, spec.run_name, spec.workdir, str(script), log=spec.log_path
        )

    def send(self, handle: str, text: str) -> None:
        """Paste text into the sheep's tmux window."""
        tmux.paste(handle, text)

    def interrupt(self, handle: str) -> None:
        """Send the runtime's interrupt keys to its tmux window."""
        tmux.send_keys(handle, *self.interrupt_keys)

    def stop(self, handle: str) -> None:
        """Close the sheep's tmux window."""
        tmux.kill_window(handle)

    def is_alive(self, handle: str) -> bool:
        """Report whether tmux still has the sheep's window."""
        return tmux.is_alive(handle)

    def screen(self, handle: str, lines: int = 60) -> str:
        """Capture recent output from the sheep's tmux pane."""
        return tmux.capture(handle, lines)


def q(path: Path | str) -> str:
    """Quote a path or value as one shell argument."""
    return shlex.quote(str(path))


def file_arg(path: Path) -> str:
    """Shell snippet that expands to a file's contents as one argument."""
    return f'"$(cat {q(path)})"'
