"""Prepare the checkout-local inputs and working directories for a sheep."""

import os
import re
import shutil
import stat
from collections.abc import Generator
from contextlib import contextmanager
from os import stat_result
from pathlib import Path
from tempfile import NamedTemporaryFile

from coban import gitops
from coban.config import AgentDef, SkillRef, load_skill
from coban.core.errors import UserInputError
from coban.core.scratch import ATTACHMENTS_DIR
from coban.store import Rec

TASK_DIR = ".coban-task"


def _directory(path: Path) -> Path:
    if path.is_symlink() or (path.exists() and not path.is_dir()):
        raise UserInputError(f"Staging requires a real directory at {path}")
    path.mkdir(exist_ok=True, mode=0o700)
    return path


def task_directory(worktree: Path) -> Path:
    """Reserve an ignored directory for generated files without editing the project."""
    if (worktree / ".git").exists() or (worktree / ".git").is_symlink():
        if gitops.git(worktree, "ls-files", "--", TASK_DIR):
            raise UserInputError(f"Git already tracks {TASK_DIR} in {worktree}")
        gitops.add_exclude(worktree, [f"/{TASK_DIR}/"])
        if not gitops.ok(worktree, "check-ignore", "--no-index", "--", f"{TASK_DIR}/"):
            raise UserInputError(f"Git must ignore {TASK_DIR} in {worktree}")
    return _directory(worktree / TASK_DIR)


def working_directories(task_dir: Path) -> dict[str, str]:
    """Create reusable per-task scratch, temporary and package cache directories."""
    _directory(task_dir / "scratch")
    temp = str(_directory(task_dir / "tmp"))
    return {
        "TMPDIR": temp,
        "TMP": temp,
        "TEMP": temp,
        "UV_CACHE_DIR": str(_directory(task_dir / "uv-cache")),
        "npm_config_cache": str(_directory(task_dir / "npm-cache")),
    }


def _regular_stat(path: Path) -> stat_result | None:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    return info if stat.S_ISREG(info.st_mode) else None


@contextmanager
def _replace_file(destination: Path) -> Generator[Path]:
    # Replace the directory entry so a link in the checkout can't redirect a write.
    with NamedTemporaryFile(dir=destination.parent, delete=False) as handle:
        temporary = Path(handle.name)
    try:
        yield temporary
        temporary.replace(destination)
    finally:
        temporary.unlink(missing_ok=True)


def write_text(destination: Path, text: str) -> None:
    """Write generated UTF-8 input only when its contents have changed."""
    info = _regular_stat(destination)
    contents = text.encode("utf-8")
    if info is not None and info.st_nlink == 1 and destination.read_bytes() == contents:
        return
    with _replace_file(destination) as temporary:
        temporary.write_bytes(contents)


def _copy_file(source: Path, destination: Path) -> None:
    original = source.stat()
    current = _regular_stat(destination)
    if current is not None and current.st_nlink == 1 and (
        current.st_size, current.st_mtime_ns, current.st_mode
    ) == (original.st_size, original.st_mtime_ns, original.st_mode):
        with source.open("rb") as source_file, destination.open("rb") as staged_file:
            while chunk := source_file.read(1024 * 1024):
                if staged_file.read(len(chunk)) != chunk:
                    break
            else:
                return
    with _replace_file(destination) as temporary:
        shutil.copy2(source, temporary)
        if not destination.is_symlink() and destination.is_dir():
            shutil.rmtree(destination)


def _remove_entry(path: Path) -> None:
    if not path.is_symlink() and path.is_dir():
        shutil.rmtree(path)
    else:
        path.unlink(missing_ok=True)


def _remove_stale(directory: Path, names: set[str]) -> None:
    for child in directory.iterdir():
        if child.name not in names:
            _remove_entry(child)


def _skill_link(source: Path, destination: Path, source_root: Path, staged_root: Path) -> None:
    try:
        target = source.resolve(strict=True).relative_to(source_root)
    except (OSError, RuntimeError, ValueError) as exc:
        raise UserInputError(f"Invalid skill link {source}: target must exist within {source_root}") from exc
    local_target = Path(os.path.relpath(staged_root / target, destination.parent))
    if destination.is_symlink() and destination.readlink() == local_target:
        return
    _remove_entry(destination)
    destination.symlink_to(local_target)


def _copy_tree(
    source: Path, destination: Path, skill_roots: tuple[Path, Path] | None = None,
) -> list[Path]:
    copied = []
    names = set()
    for child in source.iterdir():
        local = destination / child.name
        mode = child.lstat().st_mode
        if stat.S_ISDIR(mode):
            if local.is_symlink() or not local.is_dir():
                local.unlink(missing_ok=True)
            copied.extend(_copy_tree(child, _directory(local), skill_roots))
        elif stat.S_ISREG(mode):
            _copy_file(child, local)
            copied.append(local)
        elif stat.S_ISLNK(mode) and skill_roots is not None:
            _skill_link(child, local, *skill_roots)
        else:
            continue
        names.add(child.name)
    _remove_stale(destination, names)
    return copied


def stage_skills(source: Path, inputs: Path, agent: AgentDef) -> tuple[list[SkillRef], dict[str, str]]:
    """Copy the selected skills and keep Claude's plugin pointed inside the checkout."""
    plugin = _directory(inputs / "plugin")
    _directory(plugin / ".claude-plugin")
    plugin_skills = _directory(plugin / "skills")
    skills_dir = _directory(inputs / "skills")
    skills, paths = [], {}
    for name in dict.fromkeys(agent.skills):
        skill = source / name
        if skill.parent != source or name in ("", ".", ".."):
            raise UserInputError(f"Invalid skill directory name {name!r}")
        if source.is_symlink() or skill.is_symlink():
            raise UserInputError(f"Invalid skill link {skill}: skill directories must be real")
        if not skill.is_dir():
            continue
        local = _directory(skills_dir / name)
        _copy_tree(skill, local, (skill, local))
        ref = load_skill(local)
        if Path(ref.name).name != ref.name or ref.name in ("", ".", ".."):
            raise UserInputError(f"Invalid staged skill name {ref.name!r}")
        skills.append(ref)
        paths[str(skill)] = str(local)
    _remove_stale(skills_dir, {Path(skill.path).parent.name for skill in skills})
    _remove_stale(plugin_skills, {skill.name for skill in skills})
    return skills, paths


def stage_memory(source: Path, inputs: Path, project: str, agent: str) -> dict[str, str]:
    """Copy the same thirty current notes the system prompt can list."""
    relative_scopes = (
        Path("shared"),
        Path("projects") / project,
        Path("agents") / agent,
    )
    candidates = []
    for scope in relative_scopes:
        directory = source / scope
        if not directory.is_relative_to(source) or directory.resolve() != directory:
            continue
        if directory.is_dir():
            candidates.extend(path for path in directory.glob("*.md") if _regular_stat(path) is not None)
    notes = sorted(candidates, key=lambda path: path.name, reverse=True)[:30]
    root = _directory(inputs / "memory")
    paths = {}
    keep: dict[Path, set[str]] = {root: set()}
    for note in notes:
        local = root
        for part in note.relative_to(source).parts[:-1]:
            keep[local].add(part)
            local = _directory(local / part)
            keep.setdefault(local, set())
        keep[local].add(note.name)
        destination = local / note.name
        _copy_file(note, destination)
        paths[str(note)] = str(destination)
    for directory, names in keep.items():
        _remove_stale(directory, names)
    return paths


def stage_references(workspace: Path, task_name: str, inputs: Path) -> tuple[list[Path], dict[str, str]]:
    """Copy regular files explicitly attached under workspace scratch/sheep/<task>."""
    source = workspace / ATTACHMENTS_DIR / task_name
    destination = _directory(inputs / "references")
    relative = source.relative_to(workspace).as_posix()
    paths = {str(source): str(destination), relative: str(destination), f"./{relative}": str(destination)}
    if source.is_relative_to(Path.home()):
        paths[f"~/{source.relative_to(Path.home())}"] = str(destination)
    if (
        (workspace / ATTACHMENTS_DIR.parent).is_symlink()
        or source.parent.is_symlink()
        or source.is_symlink()
        or not source.is_dir()
    ):
        _remove_stale(destination, set())
        return [], paths
    return sorted(_copy_tree(source, destination)), paths


def stage_worker_logs(logs_dir: Path, worker_runs: list[Rec], inputs: Path) -> list[Path]:
    """Copy existing worker logs and transcripts into the reviewer's read-only input directory."""
    destination = _directory(inputs / "worker-logs")
    staged: list[Path] = []
    names: set[str] = set()
    for worker in worker_runs:
        log_name = f"{worker.name}.log"
        if Path(log_name).name == log_name:
            log_source = logs_dir / log_name
            if _regular_stat(log_source) is not None:
                target = destination / log_name
                _copy_file(log_source, target)
                staged.append(target)
                names.add(log_name)
        usage_path = worker.get("usage_path")
        if usage_path:
            transcript = Path(usage_path)
            transcript_name = f"{worker.name}-transcript{transcript.suffix}"
            if Path(transcript_name).name == transcript_name and _regular_stat(transcript) is not None:
                target = destination / transcript_name
                _copy_file(transcript, target)
                staged.append(target)
                names.add(transcript_name)
    _remove_stale(destination, names)
    return staged


def run_directory(task_dir: Path, run_id: int) -> Path:
    """Find the managed input area for one worker or reviewer launch."""
    return _directory(_directory(task_dir / "runs") / str(run_id))


def localize_paths(text: str, paths: dict[str, str]) -> str:
    """Substitute only paths for copied inputs in host-provided instructions."""
    if not paths:
        return text
    sources = "|".join(re.escape(path) for path in sorted(paths, key=len, reverse=True))
    pattern = rf"(?<![\w/.-])(?:{sources})(?=$|\.(?![\w/.-])|[\s/`'\"()\[\]{{}}<>:;,!?])"
    return re.sub(pattern, lambda match: paths[match[0]], text)
