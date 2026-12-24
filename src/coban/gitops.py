"""Thin wrappers over git. Every function takes the repo/worktree path explicitly."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from pathlib import Path


class GitError(RuntimeError):
    """Git failed, or its worktree metadata cannot be trusted."""


_SAFE_CONFIG: dict[str, str] = {
    "core.hooksPath": "/dev/null",
    "core.fsmonitor": "false",
    "core.alternateRefsCommand": "false",
    "credential.helper": "",
    "commit.gpgSign": "false",
    "push.gpgSign": "false",
    "log.showSignature": "false",
    "merge.verifySignatures": "false",
    "merge.autoStash": "false",
    "rebase.autoStash": "false",
    "rebase.instructionFormat": "%s",
    "rebase.updateRefs": "false",
    "rebase.rebaseMerges": "false",
    "submodule.recurse": "false",
    "fetch.recurseSubmodules": "false",
    "push.recurseSubmodules": "no",
    "gc.auto": "0",
    "maintenance.auto": "false",
}


def _linked_gitdir(worktree: Path) -> Path:
    gitfile = worktree / ".git"
    try:
        if gitfile.is_symlink() or not gitfile.is_file():
            raise ValueError(".git must be a regular gitdir pointer")
        prefix, path = gitfile.read_text().strip().split(": ", 1)
        if prefix != "gitdir":
            raise ValueError("invalid .git pointer")
        gitdir = (worktree / path).resolve(strict=True)
        common = gitdir.parent.parent
        if gitdir.parent.name != "worktrees":
            raise ValueError(".git must point into the project clone's worktrees directory")
        if (gitdir / "commondir").is_symlink() or (
            gitdir / (gitdir / "commondir").read_text().strip()
        ).resolve(strict=True) != common:
            raise ValueError("commondir must point to the project clone")
        if (gitdir / (gitdir / "gitdir").read_text().strip()).resolve() != gitfile.resolve():
            raise ValueError("gitdir backlink does not match the worktree")
        return gitdir
    except (OSError, ValueError) as exc:
        raise GitError(
            f"Untrusted git worktree {worktree}: {exc}. Restore its git metadata."
        ) from exc


def validate_worktree(worktree: Path, repo: Path) -> None:
    """Reject task metadata pointing outside its registered project clone."""
    gitdir = _linked_gitdir(worktree)
    common = common_dir(repo).resolve()
    if gitdir.parent != common / "worktrees":
        raise GitError(f"Untrusted git worktree {worktree}: .git points outside project {repo}.")
    _check_worktree_config(common, _git_env())


def _git_env() -> dict[str, str]:
    # Do not inherit repository redirection or command overrides from another git process.
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_") or k.startswith(
        ("GIT_AUTHOR_", "GIT_COMMITTER_", "GIT_CONFIG_GLOBAL")
    )}
    env.update(GIT_CONFIG_NOSYSTEM="1", GIT_PAGER="cat", GIT_EDITOR="true",
               GIT_SEQUENCE_EDITOR="true", GIT_ASKPASS="false", GIT_TERMINAL_PROMPT="0",
               GIT_SSH_COMMAND="ssh", GIT_PROXY_COMMAND="", GIT_ATTR_NOSYSTEM="1",
               GIT_ALLOW_PROTOCOL="file:ssh:https:http:git", GIT_NO_LAZY_FETCH="1")
    return env


def _check_worktree_config(common: Path, env: dict[str, str]) -> None:
    # -c cannot disable config.worktree: Git reads the extension during repository setup.
    config = subprocess.run(
        ["git", "--no-pager", "config", "--file", str(common / "config"), "--includes",
         "--type=bool", "--get", "extensions.worktreeConfig"],
        cwd=common, capture_output=True, text=True, env=env,
    )
    if config.returncode not in (0, 1):
        raise GitError(f"Cannot read git config in {common}: {config.stderr.strip()}")
    if config.stdout.strip() == "true":
        raise GitError(f"extensions.worktreeConfig=true in {common / 'config'}; "
                       "coban doesn't support it yet")


def check_worktree_config(repo: Path) -> None:
    """Refuse project clones that let sheep supply per-worktree configuration."""
    _check_worktree_config(common_dir(repo), _git_env())


def _run(cwd: Path | str, *args: str) -> subprocess.CompletedProcess[str]:
    path = Path(cwd)
    gitdir = None
    if (path / ".git").is_file() or (path / ".git").is_symlink():
        gitdir = _linked_gitdir(path)
    env = _git_env()
    if gitdir is not None:
        _check_worktree_config(gitdir.parent.parent, env)
        # Pin validated paths so Git cannot follow a pointer changed after validation.
        env.update(GIT_DIR=str(gitdir), GIT_COMMON_DIR=str(gitdir.parent.parent),
                   GIT_WORK_TREE=str(path.resolve()))
    command = ["git", "--no-pager", "-C", str(cwd)]
    for key, value in _SAFE_CONFIG.items():
        command.extend(["-c", f"{key}={value}"])
    # Config listing executes no drivers; include named drivers from trusted config too.
    config = subprocess.run(command + ["config", "--null", "--list", "--name-only"],
                            capture_output=True, text=True, env=env)
    if config.returncode:
        raise GitError(f"Cannot read git config in {cwd}: {config.stderr.strip()}")
    for key in sorted(set(config.stdout.split("\0")) - {""}):
        section, _, setting = key.partition(".")
        field = setting.rsplit(".", 1)[-1]
        value: str | None = None
        if section == "filter":
            if field in ("clean", "smudge", "process"):
                value = ""
            elif field == "required":
                value = "false"
        elif section == "merge" and field == "driver":
            value = "false"
        elif section == "diff" and field in ("external", "command", "textconv"):
            value = "false"
        elif section == "credential" and field == "helper":
            value = ""
        elif section == "branch" and field == "mergeoptions":
            value = ""
        elif section == "remote" and field == "vcs":
            value = ""
        if value is not None:
            command.extend(["-c", f"{key}={value}"])
    if args and args[0] == "diff":
        args = ("diff", "--no-ext-diff", "--no-textconv", *args[1:])
    elif args and args[0] in ("fetch", "pull", "ls-remote", "push"):
        # remote.*.{upload,receive}pack keeps the first config value, so -c cannot reset it.
        option = "--upload-pack=git-upload-pack" if args[0] != "push" else (
            "--receive-pack=git-receive-pack"
        )
        args = (args[0], option, *args[1:])
    return subprocess.run([*command, *args], capture_output=True, text=True, env=env)


def git(cwd: Path | str, *args: str, check: bool = True) -> str:
    """Run Git with command execution from configuration disabled."""
    p = _run(cwd, *args)
    if check and p.returncode != 0:
        raise GitError(f"git {' '.join(args)} failed in {cwd}:\n{p.stderr.strip() or p.stdout}")
    return p.stdout.strip()


def ok(cwd: Path | str, *args: str) -> bool:
    """Report command success, while refusing untrusted worktree metadata."""
    return _run(cwd, *args).returncode == 0


def slugify(text: str, max_len: int = 40) -> str:
    """Build a bounded branch-name component from a task title."""
    s = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
    return s[:max_len].rstrip("-") or "task"


def clone(url: str, dest: Path) -> None:
    """Clone a project with configuration-driven command execution disabled."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    p = _run(dest.parent, "clone", url, str(dest))
    if p.returncode != 0:
        raise GitError(f"git clone {url} failed:\n{p.stderr.strip()}")


def is_repo(path: Path) -> bool:
    """Report whether an existing path belongs to a Git repository."""
    return path.exists() and ok(path, "rev-parse", "--git-dir")


def rev(repo: Path, ref: str) -> str:
    """Resolve a revision in the given repository."""
    return git(repo, "rev-parse", ref)


def current_branch(repo: Path) -> str:
    """Read the checked-out branch name, or HEAD for a detached checkout."""
    return git(repo, "rev-parse", "--abbrev-ref", "HEAD")


def is_clean(repo: Path, untracked: bool = False) -> bool:
    """Check for uncommitted changes, optionally including untracked files."""
    args = ["status", "--porcelain"] + ([] if untracked else ["--untracked-files=no"])
    return git(repo, *args) == ""


def dirty_files(repo: Path) -> list[str]:
    """List files reported as changed or untracked in the worktree."""
    out = git(repo, "status", "--porcelain")
    return [line[3:] for line in out.splitlines() if line.strip()]


def common_dir(repo: Path) -> Path:
    """Locate the shared Git metadata directory for a clone or linked worktree."""
    d = Path(git(repo, "rev-parse", "--git-common-dir"))
    return d if d.is_absolute() else (repo / d).resolve()


def add_exclude(repo: Path, patterns: list[str]) -> None:
    """Hide generated files from git without touching tracked config."""
    f = common_dir(repo) / "info" / "exclude"
    f.parent.mkdir(parents=True, exist_ok=True)
    have = set(f.read_text().splitlines()) if f.exists() else set()
    new = [p for p in patterns if p not in have]
    if new:
        with f.open("a") as fh:
            fh.write("\n".join(["# coban", *new]) + "\n")


def worktree_add(repo: Path, path: Path, branch: str, base: str) -> None:
    """Check out an existing branch, or create it from base, in a linked worktree."""
    path.parent.mkdir(parents=True, exist_ok=True)
    if ok(repo, "show-ref", "--verify", f"refs/heads/{branch}"):
        git(repo, "worktree", "add", str(path), branch)
    else:
        git(repo, "worktree", "add", "-b", branch, str(path), base)


def worktree_remove(repo: Path, path: Path) -> None:
    """Validate and remove a linked worktree, then prune stale metadata."""
    if path.exists():
        validate_worktree(path, repo)
        git(repo, "worktree", "remove", "--force", str(path))
        if path.exists():
            shutil.rmtree(path)
    git(repo, "worktree", "prune", check=False)


def worktrees(repo: Path) -> list[dict[str, str]]:
    """Read worktree metadata, retaining all porcelain fields as strings."""
    worktrees: list[dict[str, str]] = []
    current: dict[str, str] = {}
    for line in git(repo, "worktree", "list", "--porcelain").splitlines():
        if not line:
            if current:
                worktrees.append(current)
            current = {}
            continue
        key, _, value = line.partition(" ")
        current[key] = value
    if current:
        worktrees.append(current)
    return worktrees


def checkout_of(repo: Path, branch: str) -> Path | None:
    """The worktree that has `branch` checked out, if any."""
    for wt in worktrees(repo):
        if wt.get("branch") == f"refs/heads/{branch}":
            return Path(wt["worktree"])
    return None


def delete_branch(repo: Path, branch: str) -> None:
    """Attempt to delete a local branch even when it has unmerged commits."""
    git(repo, "branch", "-D", branch, check=False)


def changed_files(worktree: Path, base: str) -> list[str]:
    """Files changed on this branch since `base`, plus uncommitted changes."""
    committed = git(worktree, "diff", "--name-only", f"{base}...HEAD").splitlines()
    return sorted(set(committed) | set(dirty_files(worktree)))


def diff_stat(worktree: Path, base: str) -> str:
    """Summarize committed changes since the merge base with base."""
    return git(worktree, "diff", "--stat", f"{base}...HEAD")


def commits_since(worktree: Path, base: str) -> int:
    """Count commits reachable from HEAD but not from base."""
    return int(git(worktree, "rev-list", "--count", f"{base}..HEAD") or 0)


def ls_files(repo: Path) -> list[str]:
    """List tracked paths in the repository."""
    return git(repo, "ls-files").splitlines()


def rebase(worktree: Path, onto: str) -> bool:
    """Rebase onto a revision, aborting the rebase on failure."""
    if ok(worktree, "rebase", onto):
        return True
    git(worktree, "rebase", "--abort", check=False)
    return False


def merge_no_ff(checkout: Path, branch: str, message: str) -> bool:
    """Merge with an explicit commit, aborting the merge on failure."""
    if ok(checkout, "merge", "--no-ff", "-m", message, branch):
        return True
    git(checkout, "merge", "--abort", check=False)
    return False
