"""Tests for launch inputs stored in a sheep's checkout."""

import os
from pathlib import Path

import pytest

from coban import gitops, tmux
from coban.core.context import Ctx
from coban.core.inbox.service import InboxService
from coban.core.sheep.service import SheepService
from coban.core.tasks.service import TaskService
from coban.runtimes.base import LaunchSpec, TmuxRuntime
from tests.conftest import git, write_agent


def test_launch_stages_inputs_and_reuses_unchanged_files(
    ctx: Ctx, project_repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    worktree = tmp_path / "checkout"
    gitops.worktree_add(project_repo, worktree, "coban/task", "HEAD")
    write_agent(ctx.ws.root, "dev", "true", extra="skills: [selected]\n")
    task = TaskService.create(ctx, "api", "Stage inputs", agent="dev")
    task = TaskService.update_task(ctx.store, task.id, worktree=str(worktree))

    skill = ctx.ws.root / "skills/selected"
    (skill / "scripts").mkdir(parents=True)
    (skill / "SKILL.md").write_text("Use scripts/check.sh")
    (skill / "scripts/check.sh").write_text("true\n")
    (skill / "scripts/check.sh").chmod(0o755)
    (skill / "local.md").symlink_to("SKILL.md")
    unrelated = skill.parent / "unrelated"
    unrelated.mkdir()
    (unrelated / "SKILL.md").write_text("Do not stage")

    note = ctx.ws.memory_dir / "projects/api/2026-01-01-note.md"
    note.parent.mkdir(parents=True, exist_ok=True)
    note.write_text("# Project note\n")
    reference = ctx.ws.root / "scratch/sheep" / f"T-{task.id}" / "nested/reference.txt"
    reference.parent.mkdir(parents=True)
    reference.write_text("first version")
    (reference.parent / "outside.txt").symlink_to(note)
    os.mkfifo(reference.parent / "pipe")

    specs: list[LaunchSpec] = []

    def start_runtime(self: TmuxRuntime, spec: LaunchSpec) -> str:
        specs.append(spec)
        return "s:w"

    monkeypatch.setattr(TmuxRuntime, "start", start_runtime)
    monkeypatch.setattr(tmux, "ensure_session", lambda *args: None)
    task_text = f"Read `{reference}` and `./{reference.relative_to(ctx.ws.root)}`.\n"
    run = SheepService.start(ctx, task, "dev", "worker", task_text)

    spec, = specs
    staged = spec.input_dir
    assert staged.is_relative_to(worktree / ".coban-task")
    task_prompt = (staged / "prompt.md").read_text()
    system_prompt = (staged / "system.md").read_text()
    staged_reference = staged / "references/nested/reference.txt"
    assert task_prompt.count(f"`{staged_reference}`") == 3
    assert staged_reference.read_text() == "first version"
    assert sorted(p.name for p in staged_reference.parent.iterdir()) == ["reference.txt"]
    assert str(ctx.ws.root) not in task_prompt + system_prompt
    staged_skill = Path(spec.skills[0].path)
    assert staged_skill.is_relative_to(staged)
    assert str(staged_skill) in system_prompt
    assert (staged_skill.parent / "scripts/check.sh").stat().st_mode & 0o111
    assert (staged_skill.parent / "local.md").resolve() == staged_skill
    assert {p.name for p in staged_skill.parent.parent.iterdir()} == {"selected"}
    staged_note = staged / note.relative_to(ctx.ws.root)
    assert str(staged_note) in system_prompt and staged_note.read_text() == "# Project note\n"

    for key in ("TMPDIR", "UV_CACHE_DIR", "npm_config_cache"):
        directory = Path(spec.env[key])
        assert directory.is_relative_to(worktree / ".coban-task") and directory.is_dir()
    assert (worktree / ".coban-task/scratch").is_dir()
    assert git(worktree, "status", "--porcelain") == ""
    git(worktree, "check-ignore", str(worktree / ".coban-task/outbox/probe.json"))

    unchanged = [(path, path.stat().st_ino) for path in (staged_skill, staged_note, staged / "prompt.md")]
    reference.write_text("updated version")
    SheepService.launch(ctx, run, resume=True)
    assert staged_reference.read_text() == "updated version"
    assert all(path.stat().st_ino == inode for path, inode in unchanged)

    original = staged_reference.stat()
    staged_reference.write_text("changed version")
    os.utime(staged_reference, ns=(original.st_atime_ns, original.st_mtime_ns))
    SheepService.launch(ctx, run, resume=True)
    assert staged_reference.read_text() == "updated version"

    staged_reference.unlink()
    staged_reference.symlink_to(note)
    SheepService.launch(ctx, run, resume=True)
    assert not staged_reference.is_symlink()
    assert note.read_text() == "# Project note\n"

    reference.unlink()
    SheepService.launch(ctx, run, resume=True)
    assert not staged_reference.exists()
    assert str(ctx.ws.root) not in (staged / "prompt.md").read_text()


@pytest.mark.parametrize("deferred", [False, True])
def test_invalid_staging_blocks_the_task_and_notifies_the_owner(
    ctx: Ctx, project_repo: Path, monkeypatch: pytest.MonkeyPatch, deferred: bool,
) -> None:
    write_agent(ctx.ws.root, "dev", "true", extra="skills: [selected]\n")
    skill = ctx.ws.root / "skills/selected"
    skill.mkdir()
    (skill / "SKILL.md").write_text("Use the support files")
    (skill / "escape").symlink_to(ctx.ws.root / "coban.yaml")
    task = TaskService.create(ctx, "api", "Reject escaping skills", agent="dev")
    task = TaskService.set_status(ctx.store, task.id, "running", force=True, worktree=str(project_repo))

    def fail_session(*args: object) -> None:
        raise tmux.TmuxError("tmux unavailable")

    monkeypatch.setattr(tmux, "ensure_session", fail_session if deferred else lambda *args: None)
    monkeypatch.setattr(TmuxRuntime, "start", lambda *args: pytest.fail("started an invalid task"))

    run = SheepService.start(ctx, task, "dev", "worker", "Work\n")
    if deferred:
        assert run.state == "starting"
        monkeypatch.setattr(tmux, "ensure_session", lambda *args: None)
        run = SheepService.launch(ctx, run)

    assert run.state == "exited" and run.target is None
    assert TaskService.task(ctx.store, task.id).status == "blocked"
    alert, = InboxService.inbox(ctx.store, kind="bark")
    assert alert.task_id == task.id and alert.run_id == run.id
    assert "Invalid skill link" in alert.body
    assert str(skill / "escape") in alert.body


@pytest.mark.parametrize("linked_root", [False, True])
def test_launch_leaves_the_owner_inbox_out_of_staging(
    ctx: Ctx, project_repo: Path, monkeypatch: pytest.MonkeyPatch, linked_root: bool,
) -> None:
    write_agent(ctx.ws.root, "dev", "true")
    task = TaskService.create(ctx, "api", "Use attachments only", agent="dev")
    task = TaskService.update_task(ctx.store, task.id, worktree=str(project_repo))
    scratch = ctx.ws.root / "scratch"
    inbox = scratch / "inbox" / f"T-{task.id}"
    inbox.mkdir()
    (inbox / "owner.txt").write_text("Owner's drop folder")
    old_drop = scratch / f"T-{task.id}"
    old_drop.mkdir()
    (old_drop / "old.txt").write_text("Outside the attachment directory")
    if linked_root:
        (scratch / "sheep/.gitkeep").unlink()
        (scratch / "sheep").rmdir()
        (scratch / "sheep").symlink_to(inbox.parent)

    monkeypatch.setattr(tmux, "ensure_session", lambda *args: None)
    monkeypatch.setattr(TmuxRuntime, "start", lambda *args: "s:w")
    run = SheepService.start(ctx, task, "dev", "worker", "Work\n")
    inputs = project_repo / ".coban-task/runs" / str(run.id)
    assert list((inputs / "references").iterdir()) == []
    assert (inputs / "prompt.md").read_text() == "Work\n"
