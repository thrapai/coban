"""Memory services preserve sheep defaults, note formats and explicit list filters."""

import time

import pytest

from coban.core.context import Ctx
from coban.core.errors import UserInputError
from coban.core.memory.service import MemoryService
from coban.core.outbox import files
from coban.core.outbox.models import OutboxResult
from coban.core.outbox.service import OutboxService
from coban.core.outbox.types import OutboxAction
from coban.core.sheep.service import SheepService
from coban.core.tasks.service import TaskService


def test_outbox_review_note_uses_worker_scope_and_retries_once(
    ctx: Ctx, monkeypatch: pytest.MonkeyPatch,
) -> None:
    task = TaskService.add_task(ctx.store, "api", "Keep learnings", agent="dev")
    worktree = ctx.ws.worktrees_dir / "note"
    worktree.mkdir(parents=True)
    TaskService.update_task(ctx.store, task.id, worktree=str(worktree))
    run = SheepService.add_run(ctx.store, task.id, "reviewer", "reviewer", "shell", "session")
    registration = OutboxService.register(ctx.store, run.id)
    monkeypatch.setenv("COBAN_RUN", "fake-agent")
    request_id = OutboxService.enqueue(
        registration.path, OutboxAction.MEMORY_ADD, text="  # Keep this  ", scope="agent", agent="dev",
    )
    unauthorized = OutboxService.enqueue(
        registration.path, OutboxAction.MEMORY_ADD, text="Wrong agent", scope="agent", agent="someone-else",
    )
    publish = files.publish

    def interrupt_result(directory: int, filename: str, content: bytes) -> None:
        if filename == f"{request_id}.json":
            raise KeyboardInterrupt
        publish(directory, filename, content)

    with monkeypatch.context() as interrupted:
        interrupted.setattr(files, "publish", interrupt_result)
        with pytest.raises(KeyboardInterrupt):
            OutboxService.drain(ctx)
    directory = ctx.ws.memory_dir / "agents" / "dev"
    note, = directory.glob("*.md")
    assert f"# Keep this\n\n_— {run.name} on T-{task.id}, " in note.read_text()
    ctx.store.db.close()
    reopened = Ctx(ctx.ws)
    try:
        OutboxService.drain(reopened)
        assert list(directory.glob("*.md")) == [note]
        assert not (ctx.ws.memory_dir / "agents" / "someone-else").exists()
        result = OutboxResult.model_validate_json(OutboxService.receipt(reopened.store, run.id, unauthorized) or "")
        assert not result.accepted
        assert (registration.path / ".results" / f"{request_id}.json").exists()
    finally:
        reopened.store.db.close()


@pytest.mark.parametrize("scope", ["project", "agent", "shared"])
@pytest.mark.parametrize("override", [False, True])
def test_memory_uses_sheep_defaults_and_preserves_notes(
    ctx: Ctx, monkeypatch: pytest.MonkeyPatch, scope: str, override: bool,
) -> None:
    task = TaskService.add_task(ctx.store, "api", "Keep learnings")
    run = SheepService.add_run(ctx.store, task.id, "dev", "worker", "shell", "session")
    monkeypatch.setenv("COBAN_RUN", run.name)
    project, agent = ("other-project", "other-agent") if override else (None, None)
    paths = [MemoryService.add(ctx, "  # Keep this\n\n Details  ", scope, project, agent)
             for _ in range(2)]
    directory = {
        "shared": ctx.ws.memory_dir / "shared",
        "project": ctx.ws.memory_dir / "projects" / (project or "api"),
        "agent": ctx.ws.memory_dir / "agents" / (agent or "dev"),
    }[scope]
    date = time.strftime("%Y-%m-%d")
    assert paths == [directory / f"{date}-keep-this.md", directory / f"{date}-keep-this~2.md"]
    for path in paths:
        assert path.read_text() == (
            f"# Keep this\n\n Details\n\n_— {run.name} on T-{task.id}, {date}_\n"
        )
    assert MemoryService.list(ctx, project or "api", agent or "dev") == [
        ("Keep this", path) for path in reversed(paths)
    ]
    assert MemoryService.list(ctx) == (
        [("Keep this", path) for path in reversed(paths)] if scope == "shared" else []
    )


@pytest.mark.parametrize(("scope", "message"), [
    ("project", "project scope needs a project"),
    ("agent", "agent scope needs an agent"),
    ("bad", "unknown scope 'bad' (shared, project, agent)"),
])
def test_memory_rejects_invalid_scopes(ctx: Ctx, scope: str, message: str) -> None:
    with pytest.raises(UserInputError) as error:
        MemoryService.add(ctx, "A note", scope)
    assert str(error.value) == message


def test_memory_without_sheep_has_no_attribution(ctx: Ctx) -> None:
    path = MemoryService.add(ctx, "  A note  ", "shared")
    assert path.read_text() == "A note\n"


def test_memory_list_keeps_200_note_limit(ctx: Ctx) -> None:
    directory = ctx.ws.memory_dir / "shared"
    directory.mkdir(exist_ok=True)
    for number in range(201):
        (directory / f"{number:03}.md").write_text(f"# Note {number}\n")
    notes = MemoryService.list(ctx)
    assert len(notes) == 200
    assert notes[0] == ("Note 200", directory / "200.md")
    assert notes[-1] == ("Note 1", directory / "001.md")
