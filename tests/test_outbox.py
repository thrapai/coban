"""Exercise durable delivery and validation at the worktree outbox boundary."""

import json
import os
import shutil
from collections.abc import Generator
from dataclasses import replace
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest

from coban.core.context import Ctx
from coban.core.errors import UserInputError
from coban.core.inbox.service import InboxService
from coban.core.outbox.files import MAX_REQUEST_BYTES
from coban.core.outbox.models import AskRequest, OutboxRegistration, OutboxResult, PendingRequest
from coban.core.outbox.service import OutboxService
from coban.core.outbox.types import OutboxAction
from coban.core.sheep.service import SheepService
from coban.core.tasks.service import TaskService
from coban.store import Rec, Store


@pytest.fixture
def store(tmp_path: Path) -> Generator[Store]:
    state = Store(tmp_path / "state.db")
    try:
        yield state
    finally:
        state.db.close()


def _register(store: Store, worktree: Path, role: str = "worker") -> OutboxRegistration:
    worktree.mkdir()
    task = TaskService.add_task(store, "api", worktree.name)
    TaskService.update_task(store, task.id, worktree=str(worktree))
    run = SheepService.add_run(store, task.id, "dev", role, "codex", "session")
    return OutboxService.register(store, run.id)


def _ask(request_id: str) -> dict[str, Any]:
    return {"version": 1, "id": request_id, "action": "ask", "payload": {"question": "Which database?"}}


def _pending(store: Store, registration: OutboxRegistration) -> PendingRequest:
    pending, = OutboxService.pending(store, registration)
    return pending


def test_reader_ignores_partial_writes_and_binds_requests_to_the_registration(store: Store, tmp_path: Path) -> None:
    registration = _register(store, tmp_path / "worktree")
    (registration.path / ".crashed.tmp").write_bytes(b'{"version":')
    (registration.path / ".unrenamed.tmp").write_text(json.dumps(_ask(uuid4().hex)))
    (registration.path / f"{uuid4().hex}.json").write_bytes(b'{"version":')
    assert OutboxService.pending(store, registration) == []

    request_id = OutboxService.enqueue(registration.path, OutboxAction.ASK, question="Which database?")
    pending = _pending(store, registration)

    assert pending.registration == registration
    assert isinstance(pending.request, AskRequest)
    assert pending.request.id == request_id
    assert pending.request.payload.question == "Which database?"


def test_enqueue_retry_after_interrupted_rename(
    store: Store, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    registration = _register(store, tmp_path / "worktree")

    def interrupt_rename(source: str, destination: str, *, src_dir_fd: int, dst_dir_fd: int) -> None:
        temporary, = registration.path.iterdir()
        assert temporary.name == source
        assert json.loads(temporary.read_bytes())["id"] == Path(destination).stem
        assert OutboxService.pending(store, registration) == []
        raise OSError("rename interrupted")

    with monkeypatch.context() as filesystem:
        filesystem.setattr(os, "replace", interrupt_rename)
        with pytest.raises(UserInputError, match="cannot write"):
            OutboxService.enqueue(registration.path, OutboxAction.ASK, question="Which database?")
    assert list(registration.path.iterdir()) == []

    request_id = OutboxService.enqueue(registration.path, OutboxAction.ASK, question="Which database?")
    assert _pending(store, registration).request.id == request_id


def test_crash_retries_pending_request_and_receipt_survives_cleanup(store: Store, tmp_path: Path) -> None:
    registration = _register(store, tmp_path / "worktree")
    request_id = OutboxService.enqueue(registration.path, OutboxAction.ASK, question="Which database?")
    first_read = _pending(store, registration)
    with pytest.raises(KeyboardInterrupt), store.tx():
        store.put("applied", request_id)
        OutboxService.record_receipt(store, registration.run_id, request_id, "saved")
        raise KeyboardInterrupt

    reopened = Store(tmp_path / "state.db")
    try:
        assert OutboxService.registrations(reopened) == [registration]
        assert _pending(reopened, registration) == first_read
        assert reopened.get("applied") is None
        with reopened.tx():
            reopened.put("applied", request_id)
            OutboxService.record_receipt(reopened, registration.run_id, request_id, "saved")
        OutboxService.record_receipt(reopened, registration.run_id, request_id, "duplicate")
    finally:
        reopened.db.close()

    assert store.get("applied") == request_id
    assert OutboxService.pending(store, registration) == []
    shutil.rmtree(registration.worktree)
    assert OutboxService.pending(store, registration) == []
    assert OutboxService.receipt(store, registration.run_id, request_id) == "saved"


def test_receipts_deduplicate_by_run_and_request_id(store: Store, tmp_path: Path) -> None:
    first = _register(store, tmp_path / "first")
    second = _register(store, tmp_path / "second")
    request_id = OutboxService.enqueue(first.path, OutboxAction.ASK, question="Which database?")
    filename = f"{request_id}.json"
    shutil.copyfile(first.path / filename, second.path / filename)
    shutil.copyfile(first.path / filename, first.path / f"{uuid4().hex}.json")
    assert _pending(store, first).request.id == request_id

    OutboxService.record_receipt(store, first.run_id, request_id, "saved")
    assert OutboxService.pending(store, first) == []
    assert _pending(store, second).registration == second
    assert OutboxService.receipt(store, second.run_id, request_id) is None


@pytest.mark.parametrize("fields", [
    {"version": 2}, {"version": True}, {"action": "merge"}, {"task_id": 21}, {"run_id": 13},
    {"role": "reviewer"}, {"generation": "previous"}, {"payload": {"question": 42}},
    {"payload": {"question": "Which database?", "task_id": 21}},
])
def test_reader_rejects_bad_schema_and_claimed_identity(
    store: Store, tmp_path: Path, fields: dict[str, Any],
) -> None:
    registration = _register(store, tmp_path / "worktree")
    request_id = uuid4().hex
    (registration.path / f"{request_id}.json").write_text(json.dumps({**_ask(request_id), **fields}))
    assert OutboxService.pending(store, registration) == []


def test_reader_rejects_stale_generations_and_misrouted_registrations(store: Store, tmp_path: Path) -> None:
    old = _register(store, tmp_path / "worker")
    OutboxService.enqueue(old.path, OutboxAction.ASK, question="Old generation")
    current = OutboxService.register(store, old.run_id)
    OutboxService.enqueue(current.path, OutboxAction.ASK, question="New generation")
    other = _register(store, tmp_path / "other")

    assert OutboxService.registrations(store) == [current, other]
    assert OutboxService.pending(store, old) == []
    assert OutboxService.pending(store, replace(current, run_id=other.run_id)) == []
    assert OutboxService.pending(store, replace(current, worktree=other.worktree)) == []
    assert _pending(store, current).registration == current


def test_host_rejects_queued_requests_in_a_replaced_generation_without_barking(ctx: Ctx, tmp_path: Path) -> None:
    old = _register(ctx.store, tmp_path / "old-worktree")
    request_id = OutboxService.enqueue(old.path, OutboxAction.ASK, question="This launch has ended.")
    OutboxService.register(ctx.store, old.run_id)
    OutboxService.drain(ctx)
    result = OutboxResult.model_validate_json(OutboxService.receipt(ctx.store, old.run_id, request_id) or "")
    assert not result.accepted and "round has ended" in result.message
    assert not InboxService.inbox(ctx.store, kind="bark")


@pytest.mark.parametrize("persistent_failure", [False, True])
def test_host_limits_failed_request_attempts(
    ctx: Ctx, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, persistent_failure: bool,
) -> None:
    registration = _register(ctx.store, tmp_path / "worktree")
    request_id = OutboxService.enqueue(registration.path, OutboxAction.ASK, question="Can I continue?")
    record_ask = InboxService.record_ask
    attempts = 0

    def apply_ask(context: Ctx, run: Rec, question: str) -> Rec:
        nonlocal attempts
        attempts += 1
        item = record_ask(context, run, question)
        if attempts < 3 or persistent_failure:
            raise RuntimeError("application failed")
        return item

    monkeypatch.setattr(InboxService, "record_ask", apply_ask)
    OutboxService.drain(ctx)
    resumed = Ctx(ctx.ws, sync_markdown=False)
    try:
        OutboxService.drain(resumed)
        assert attempts == 2
        assert OutboxService.receipt(resumed.store, registration.run_id, request_id) is None
        assert InboxService.inbox(resumed.store, kind="bark") == []
        assert InboxService.inbox(resumed.store, kind="ask") == []

        OutboxService.drain(resumed)
        OutboxService.drain(resumed)
        assert attempts == 3
        result = OutboxResult.model_validate_json((registration.path / ".results" / f"{request_id}.json").read_bytes())
        assert result.accepted == (not persistent_failure)
        assert OutboxService.receipt(resumed.store, registration.run_id, request_id) == result.model_dump_json()
        assert OutboxService.pending(resumed.store, registration) == []
        barks = InboxService.inbox(resumed.store, kind="bark")
        if persistent_failure:
            bark, = barks
            assert "application failed" in bark.body
            assert InboxService.inbox(resumed.store, kind="ask") == []
        else:
            assert barks == []
            assert len(InboxService.inbox(resumed.store, kind="ask")) == 1
    finally:
        resumed.store.db.close()


def test_host_keeps_the_receipt_when_result_directory_is_symlinked(ctx: Ctx, tmp_path: Path) -> None:
    registration = _register(ctx.store, tmp_path / "worktree")
    request_id = OutboxService.enqueue(registration.path, OutboxAction.ASK, question="Can I continue?")
    outside = tmp_path / "outside"
    outside.mkdir()
    (registration.path / ".results").symlink_to(outside, target_is_directory=True)
    OutboxService.drain(ctx)
    result = OutboxResult.model_validate_json(OutboxService.receipt(ctx.store, registration.run_id, request_id) or "")
    assert result.accepted
    assert not list(outside.iterdir())
    bark, = InboxService.inbox(ctx.store, kind="bark")
    assert "unsafe directory" in bark.body


def test_reader_rejects_requests_from_an_old_review_round(store: Store, tmp_path: Path) -> None:
    registration = _register(store, tmp_path / "worktree", role="reviewer")
    request_id = OutboxService.enqueue(registration.path, OutboxAction.REVIEW_APPROVE, notes="Reviewed")
    assert _pending(store, registration).request.id == request_id

    TaskService.update_task(store, registration.task_id, review_round=1)

    assert OutboxService.registrations(store) == []
    assert OutboxService.pending(store, registration) == []


def test_writer_and_reader_limit_request_size_in_bytes(store: Store, tmp_path: Path) -> None:
    registration = _register(store, tmp_path / "worktree")
    question = "é" * (MAX_REQUEST_BYTES // 2)
    with pytest.raises(UserInputError, match="request exceeds"):
        OutboxService.enqueue(registration.path, OutboxAction.ASK, question=question)
    assert list(registration.path.iterdir()) == []

    request_id = uuid4().hex
    request = {**_ask(request_id), "payload": {"question": question}}
    (registration.path / f"{request_id}.json").write_bytes(json.dumps(request, ensure_ascii=False).encode())
    assert OutboxService.pending(store, registration) == []


@pytest.mark.parametrize("level", [0, 1, 2, 3])
def test_outbox_rejects_symlinked_directories(store: Store, tmp_path: Path, level: int) -> None:
    registration = _register(store, tmp_path / "worktree")
    request_id = OutboxService.enqueue(registration.path, OutboxAction.ASK, question="Which database?")
    directory = (registration.path, *registration.path.parents)[level]
    relocated = directory.with_name("relocated")
    directory.rename(relocated)
    directory.symlink_to(relocated, target_is_directory=True)

    assert OutboxService.pending(store, registration) == []
    with pytest.raises(UserInputError, match="cannot write"):
        OutboxService.enqueue(registration.path, OutboxAction.ASK, question="Another question")
    assert [path.stem for path in registration.path.iterdir()] == [request_id]


def test_reader_skips_linked_and_nonregular_request_files(store: Store, tmp_path: Path) -> None:
    registration = _register(store, tmp_path / "worktree")
    for link in (Path.symlink_to, Path.hardlink_to):
        request_id = uuid4().hex
        target = tmp_path / request_id
        target.write_text(json.dumps(_ask(request_id)))
        link(registration.path / f"{request_id}.json", target)
    os.mkfifo(registration.path / f"{uuid4().hex}.json")
    (registration.path / f"{uuid4().hex}.json").mkdir()

    assert OutboxService.pending(store, registration) == []
