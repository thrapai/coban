"""Build the bubblewrap command for a worktree-only Qwen launch."""

import shutil
from pathlib import Path

from coban.core.errors import UserInputError
from coban.runtimes.base import LaunchSpec, reviewer_writable_dirs, validate_linked_worktree, worktree_tool_reads


def qwen_sandbox_prefix(spec: LaunchSpec) -> list[str]:
    """Grant Qwen only its state, the checkout and the read-only paths it needs."""
    binary = shutil.which("bwrap", path=spec.env.get("PATH"))
    if binary is None:
        raise UserInputError("Qwen sandbox dependencies missing. Install bubblewrap (bwrap).")

    common, _ = validate_linked_worktree(spec.workdir)
    home = Path.home()
    state = home / ".qwen"
    if state.is_symlink() or (state.exists() and not state.is_dir()):
        raise UserInputError("The Qwen sandbox requires a real directory at ~/.qwen.")
    state.mkdir(mode=0o700, exist_ok=True)

    argv = [
        binary, "--die-with-parent", "--unshare-pid", "--proc", "/proc", "--dev", "/dev",
        "--tmpfs",
        "/tmp",  # nosec B108 # Private tmpfs mount point.
    ]
    for path in ("/usr", "/bin", "/sbin", "/lib", "/lib64", "/etc", str(home / ".gitconfig")):
        argv += ["--ro-bind-try", path, path]
    # Some systems provide /etc/resolv.conf through a symlink into /run.
    resolver = Path("/etc/resolv.conf").resolve()
    if resolver.is_relative_to("/run"):
        target = str(resolver)
        argv += ["--ro-bind-try", target, target]
    for path in worktree_tool_reads(spec):
        argv += ["--ro-bind", path, path]

    worktree = str(spec.workdir)
    if spec.role == "reviewer":
        argv += ["--ro-bind", worktree, worktree]
        for path in map(str, reviewer_writable_dirs(spec.workdir)):
            argv += ["--bind", path, path]
    else:
        argv += ["--bind", worktree, worktree]
    for path in map(str, (common, spec.workdir / ".git", spec.input_dir)):
        argv += ["--ro-bind", path, path]
    return [
        *argv, "--bind", str(state), str(state),
        "--chdir", worktree,
        "--setenv", "HOME", str(home),
        "--setenv", "QWEN_HOME", str(state),
        "--setenv", "GIT_OPTIONAL_LOCKS", "0",
        "--",
    ]
