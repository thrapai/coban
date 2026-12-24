"""Queue sheep reports and recover validated pending requests on the host."""

import logging
import os
import re
from pathlib import Path
from uuid import uuid4

from pydantic import ValidationError

from coban import gitops
from coban.core.context import Ctx
from coban.core.errors import UserInputError
from coban.core.outbox import crud, files
from coban.core.outbox.models import HEX_ID, OUTBOX_PATH, REQUEST_SCHEMA, OutboxRegistration, PendingRequest
from coban.core.outbox.types import OutboxAction
from coban.core.sheep.service import SheepService
from coban.core.tasks.service import TaskService
from coban.store import Store

OUTBOX_ENV = "COBAN_OUTBOX"
logger = logging.getLogger(__name__)


class OutboxService:
    """Write local requests and bind them to trusted host registrations and receipts."""

    @staticmethod
    def register(store: Store, run_id: int) -> OutboxRegistration:
        """Provision a fresh generation after the prior process has stopped and its outbox has drained."""
        with store.tx():
            run = SheepService.run(store, run_id)
            task = TaskService.task(store, run.task_id)
            if run.state == "exited" or run.role not in ("worker", "reviewer") or not task.worktree:
                raise UserInputError("an outbox needs a live sheep run with an assigned worktree")
            registration = OutboxRegistration(
                task.id, run.id, run.role, Path(task.worktree), uuid4().hex, task.review_round,
            )
            _validate_path(registration.path)
            try:
                with files.open_directory(registration.path, create=True):
                    crud.register(store, registration, task.worktree)
            except OSError as exc:
                raise UserInputError("cannot create the sheep outbox in its assigned worktree") from exc
        return registration

    @staticmethod
    def registrations(store: Store) -> list[OutboxRegistration]:
        """Recover the live registrations after a host restart."""
        return crud.registrations(store)

    @staticmethod
    def enqueue(path: Path, action: OutboxAction, **payload: object) -> str:
        """Publish a request in the launch's local outbox and return its request ID."""
        _validate_path(path)
        try:
            with files.open_directory(path) as directory:
                if action == OutboxAction.TASK_DONE:
                    payload["head"] = gitops.rev(path.parents[2], "HEAD")
                request = REQUEST_SCHEMA.validate_python({
                    "version": 1, "id": uuid4().hex, "action": action, "payload": payload,
                })
                content = request.model_dump_json().encode()
                if len(content) > files.MAX_REQUEST_BYTES:
                    raise UserInputError(f"outbox request exceeds {files.MAX_REQUEST_BYTES} bytes")
                files.publish(directory, f"{request.id}.json", content)
        except ValidationError as exc:
            raise UserInputError(f"invalid payload for {action}") from exc
        except OSError as exc:
            raise UserInputError("cannot write the sheep outbox for this launch") from exc
        return request.id

    @staticmethod
    def pending(store: Store, registration: OutboxRegistration) -> list[PendingRequest]:
        """Read valid unreceipted requests from the current generation, oldest file first.

        Apply and record receipts under the task's lifecycle lock so the run cannot change between steps.
        """
        if crud.registration(store, registration.task_id) != registration:
            return []
        requests = unreceipted_requests(store, registration)
        if crud.registration(store, registration.task_id) != registration:
            return []
        return requests

    @staticmethod
    def receipt(store: Store, run_id: int, request_id: str) -> str | None:
        """Look up the outcome even after the outbox has been cleaned up."""
        return crud.receipt(store, run_id, request_id)

    @staticmethod
    def record_receipt(store: Store, run_id: int, request_id: str, outcome: str) -> None:
        """Record an outcome in the caller's transaction alongside the state change."""
        crud.record_receipt(store, run_id, request_id, outcome)

    @staticmethod
    def has_registration(store: Store, task_id: int) -> bool:
        """Check whether a task has an outbox to drain before changing its lifecycle."""
        return bool(crud.registered(store, task_id))

    @staticmethod
    def drain(ctx: Ctx) -> None:
        """Apply ready requests and finish durable effects for any registered task.

        After three unexpected application failures, record a failed receipt and notify Çoban.
        """
        from coban.core.outbox import application

        application.drain(ctx)

    @staticmethod
    def drain_locked(ctx: Ctx, task_id: int, *, restart_worker: bool = True) -> None:
        """Drain a task while the caller holds its review lock."""
        from coban.core.outbox import application

        application.drain_locked(ctx, task_id, restart_worker=restart_worker)


def unreceipted_requests(store: Store, registration: OutboxRegistration) -> list[PendingRequest]:
    """Read from a host-owned binding under the task lifecycle locks."""
    requests: list[tuple[int, str, PendingRequest]] = []
    try:
        with files.open_directory(registration.path) as directory:
            for filename in os.listdir(directory):
                if not re.fullmatch(rf"{HEX_ID}\.json", filename):
                    continue
                request_id = filename.removesuffix(".json")
                if crud.receipt(store, registration.run_id, request_id) is not None:
                    continue
                try:
                    modified_at, content = files.read(directory, filename)
                    request = REQUEST_SCHEMA.validate_json(content)
                    if request.id != request_id:
                        raise ValueError("request ID does not match its filename")
                except (OSError, ValueError):
                    logger.debug("Rejected an invalid outbox file for run %s", registration.run_id)
                    continue
                requests.append((modified_at, request_id, PendingRequest(registration, request)))
    except OSError:
        logger.debug("Cannot read the outbox for run %s", registration.run_id)
        return []
    return [pending for _, _, pending in sorted(requests)]


def _validate_path(path: Path) -> None:
    if (not path.is_absolute() or len(path.parts) < 5 or ".." in path.parts
            or path.parts[-3:-1] != OUTBOX_PATH or not re.fullmatch(HEX_ID, path.name)):
        raise UserInputError("invalid sheep outbox path for this launch")
