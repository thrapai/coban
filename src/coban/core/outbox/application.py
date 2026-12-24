"""Apply host-owned outboxes and resume committed effects."""

from __future__ import annotations

import errno
import logging
import os
import time
from contextlib import suppress
from pathlib import Path

from pydantic import BaseModel

from coban import gitops
from coban.core.context import Ctx
from coban.core.errors import UserInputError
from coban.core.hooks.service import HookService
from coban.core.inbox.service import InboxService
from coban.core.memory.service import MemoryService
from coban.core.outbox import crud, files
from coban.core.outbox.models import (
    AskRequest,
    DoneRequest,
    HookRequest,
    MemoryRequest,
    OutboxRegistration,
    OutboxResult,
    PendingRequest,
    ReviewRequest,
    ShotRequest,
)
from coban.core.outbox.service import unreceipted_requests
from coban.core.outbox.types import OutboxAction
from coban.core.review.service import ReviewService
from coban.core.review.types import ReviewDecision
from coban.core.sheep.service import SheepService
from coban.core.shot.service import ShotService
from coban.core.tasks.service import TaskService
from coban.locks import file_lock
from coban.store import Rec, tid

logger = logging.getLogger(__name__)
_CLAUDE_VERDICT_WAIT_SECONDS = 30
_MAX_APPLY_ATTEMPTS = 3


class _Completion(BaseModel):
    registration: OutboxRegistration
    request_id: str
    result: OutboxResult
    export_task: bool = False
    note: tuple[Path, str] | None = None
    retire_reviewer: bool = False
    worker_prompt: str | None = None
    notify_owner: bool = False


def drain(ctx: Ctx) -> None:
    """Poll without waiting on a different task's launch or review."""
    task_ids = {row.task_id for row in crud.registered(ctx.store) if row.path.is_dir()}
    task_ids.update(int(row.key.split(".")[2]) for row in crud.completions(ctx.store))
    task_ids.update(registration.task_id for _, registration in crud.superseded(ctx.store))
    for task_id in sorted(task_ids):
        try:
            with file_lock(ctx.ws.state_dir / f"review-{task_id}.lock", blocking=False) as acquired:
                if acquired:
                    drain_locked(ctx, task_id, blocking=False)
        except Exception as exc:  # noqa: BLE001 - an incomplete request remains retryable
            logger.warning("Outbox drain for %s failed (%s)", tid(task_id), type(exc).__name__)


def drain_locked(ctx: Ctx, task_id: int, *, blocking: bool = True, restart_worker: bool = True) -> None:
    """Process all visible requests while the caller owns the task's review lock."""
    if not crud.registered(ctx.store, task_id) and not crud.completions(ctx.store, task_id):
        return
    with file_lock(ctx.ws.state_dir / f"launch-{task_id}.lock", blocking=blocking) as acquired:
        if acquired is False:
            return
        for registration in crud.registered(ctx.store, task_id):
            for pending in unreceipted_requests(ctx.store, registration):
                _apply(ctx, pending)
        for key, registration in crud.superseded(ctx.store, task_id):
            for pending in unreceipted_requests(ctx.store, registration):
                _apply(ctx, pending)
            crud.finish_journal_entry(ctx.store, key)
    notify_owner = False
    for row in crud.completions(ctx.store, task_id):
        completion = _Completion.model_validate_json(row.value)
        _finish(ctx, completion, restart_worker=restart_worker)
        notify_owner |= completion.notify_owner
        crud.finish_journal_entry(ctx.store, row.key)
    if notify_owner:
        InboxService.flush(ctx)


def _apply(ctx: Ctx, pending: PendingRequest) -> None:
    registration, request = pending.registration, pending.request
    completion = _Completion(
        registration=registration, request_id=request.id, result=OutboxResult(accepted=True, message="Recorded."),
    )
    run: Rec | None = None
    original_callback = ctx.store.on_task_change

    def defer_export(task_id: int) -> None:
        if task_id != registration.task_id:
            raise RuntimeError(f"outbox request for {tid(registration.task_id)} tried to export {tid(task_id)}")
        completion.export_task = True

    ctx.store.on_task_change = defer_export
    try:
        if isinstance(request, ShotRequest) and crud.registration(ctx.store, registration.task_id) == registration:
            # shortcut: capture holds task lifecycle locks, move it to a worker if preview startup delays Bubi.
            run = SheepService.run(ctx.store, registration.run_id)
            paths = ShotService.capture(ctx, run.task_id, request.payload, request_id=request.id)
            completion.result.message = "Screenshots saved:\n" + "\n".join(paths)
        with ctx.store.tx():
            if crud.receipt(ctx.store, registration.run_id, request.id) is not None:
                return
            if crud.registration(ctx.store, registration.task_id) != registration:
                logger.debug("Skipping %s from ended launch or review round for run %s",
                             request.action, registration.run_id)
                completion.result = OutboxResult(accepted=False, message="this launch or review round has ended")
                _save(ctx, completion)
                return
            run = SheepService.run(ctx.store, registration.run_id)
            if _wait_for_claude_turn(ctx, run, pending):
                return
            _apply_request(ctx, run, pending, completion)
            if isinstance(request, ShotRequest):
                InboxService.queue_message(ctx, run, completion.result.message)
            _save(ctx, completion)
    except Exception as exc:
        if isinstance(exc, (UserInputError, gitops.GitError)):
            result_message = str(exc)
            worker_detail = bark_detail = f"rejected. {result_message}"
        else:
            key = f"outbox.attempts.{registration.run_id}.{request.id}"
            attempts = int(ctx.store.get(key, "0")) + 1
            if attempts < _MAX_APPLY_ATTEMPTS:
                ctx.store.put(key, str(attempts))
                # Lifecycle callers must leave this request available for retry.
                raise
            result_message = f"Internal error applying outbox request after {attempts} attempts."
            worker_detail = result_message
            bark_detail = f"failed after {attempts} attempts ({type(exc).__name__}): {exc}"
        run_name = run.name if run is not None else f"Run {registration.run_id}"
        with ctx.store.tx():
            InboxService.record_bark(
                ctx, f"{run_name}: {request.action} {bark_detail}", registration.task_id, registration.run_id,
            )
            if run is not None and run.state != "exited" and not isinstance(request, HookRequest):
                InboxService.queue_message(ctx, run, f"{run_name}: {request.action} {worker_detail}")
            _save(ctx, _Completion(
                registration=registration, request_id=request.id,
                result=OutboxResult(accepted=False, message=result_message), notify_owner=True,
            ))
    finally:
        ctx.store.on_task_change = original_callback


def _wait_for_claude_turn(ctx: Ctx, run: Rec, pending: PendingRequest) -> bool:
    if run.runtime != "claude" or run.state == "idle":
        return False
    # Claude creates protected-path placeholders while Bash is running.
    if isinstance(pending.request, DoneRequest) and SheepService.host_commits(ctx, run):
        return SheepService.is_alive(ctx, run)
    if run.role != "reviewer" or not isinstance(pending.request, ReviewRequest):
        return False
    try:
        with files.open_directory(pending.registration.path) as directory:
            published = os.stat(f"{pending.request.id}.json", dir_fd=directory, follow_symlinks=False).st_ctime
    except OSError:
        return False
    return time.time() < published + _CLAUDE_VERDICT_WAIT_SECONDS and SheepService.is_alive(ctx, run)


def _apply_request(ctx: Ctx, run: Rec, pending: PendingRequest, completion: _Completion) -> None:
    request = pending.request
    if isinstance(request, AskRequest):
        item = InboxService.record_ask(ctx, run, request.payload.question)
        completion.result.message = f"Question {InboxService.qid(item.id)} saved."
        completion.notify_owner = True
    elif isinstance(request, DoneRequest):
        completion.result.message = ReviewService.submit_outbox(
            ctx, run, request.payload.summary, request.payload.head, request.id,
        )
    elif isinstance(request, ReviewRequest):
        decision = ReviewDecision.APPROVE if request.action == OutboxAction.REVIEW_APPROVE else ReviewDecision.CHANGES
        verdict = ReviewService.record_outbox_verdict(ctx, run, decision, request.payload.notes)
        completion.result.message = verdict.message
        completion.worker_prompt = verdict.worker_prompt
        completion.retire_reviewer = True
        completion.notify_owner = True
    elif isinstance(request, MemoryRequest):
        note = request.payload
        completion.note = MemoryService.outbox_note(
            ctx, run, request.id, note.text, note.scope, note.project, note.agent,
        )
        completion.result.message = f"Memory saved as {completion.note[0].name}."
    elif isinstance(request, HookRequest):
        HookService.apply_outbox(ctx, run, request)


def _save(ctx: Ctx, completion: _Completion) -> None:
    reg = completion.registration
    crud.record_receipt(ctx.store, reg.run_id, completion.request_id, completion.result.model_dump_json())
    crud.finish_journal_entry(ctx.store, f"outbox.attempts.{reg.run_id}.{completion.request_id}")
    key = f"outbox.completion.{reg.task_id}.{reg.run_id}.{completion.request_id}"
    ctx.store.put(key, completion.model_dump_json())


def _finish(ctx: Ctx, completion: _Completion, *, restart_worker: bool) -> None:
    registration = completion.registration
    if completion.export_task:
        with ctx.store.tx():
            TaskService.export(ctx, registration.task_id)
    if completion.note:
        path, content = completion.note
        path.parent.mkdir(parents=True, exist_ok=True)
        directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            if not path.exists():
                files.publish(directory, path.name, content.encode())
        finally:
            os.close(directory)
    _publish_result(ctx, completion)
    if completion.retire_reviewer:
        run = SheepService.run(ctx.store, registration.run_id)
        if run.state != "exited":
            SheepService.stop_locked(ctx, run, "review verdict recorded", drain=False)
        # A final write during shutdown still belongs to this generation, even if a worker takes over.
        with file_lock(ctx.ws.state_dir / f"launch-{registration.task_id}.lock"):
            for pending in unreceipted_requests(ctx.store, registration):
                _apply(ctx, pending)
    if restart_worker and completion.worker_prompt:
        task = TaskService.task(ctx.store, registration.task_id)
        if task.status == "running" and not SheepService.live_runs(ctx.store, task.id, role="worker"):
            SheepService.start(ctx, task, task.agent, "worker", completion.worker_prompt)


def _publish_result(ctx: Ctx, completion: _Completion) -> None:
    filename = f"{completion.request_id}.json"
    try:
        with files.open_directory(completion.registration.path) as directory:
            with suppress(FileExistsError):
                os.mkdir(".results", mode=0o700, dir_fd=directory)
                os.fsync(directory)
            results = os.open(".results", os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=directory)
            try:
                files.publish(results, filename, completion.result.model_dump_json().encode())
            finally:
                os.close(results)
            with suppress(FileNotFoundError):
                os.unlink(filename, dir_fd=directory)
    except FileNotFoundError:
        # The receipt is still available after checkout cleanup.
        return
    except OSError as exc:
        if exc.errno not in (errno.ELOOP, errno.ENOTDIR):
            raise
        registration = completion.registration
        InboxService.record_bark(
            ctx, "Outbox result could not be published to an unsafe directory; the receipt is saved.",
            registration.task_id, registration.run_id,
        )
        completion.notify_owner = True
