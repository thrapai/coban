"""Apply hook ownership and lifecycle rules without writing protocol streams."""

from __future__ import annotations

import json
import os
import time
from collections.abc import Callable
from pathlib import Path
from typing import cast

from coban import ownership
from coban.core.context import Ctx
from coban.core.dispatch.service import DispatchService
from coban.core.errors import UserInputError
from coban.core.hooks.models import ClaimSnapshot, ClaudePreToolPayload, CodexNotifyPayload, HookResult
from coban.core.inbox.service import InboxService
from coban.core.outbox import files
from coban.core.outbox.models import HookRequest, OutboxRegistration
from coban.core.outbox.service import OUTBOX_ENV, OutboxService
from coban.core.outbox.types import OutboxAction
from coban.core.sheep.service import SheepService
from coban.core.tasks.service import TaskService
from coban.core.usage.service import UsageService
from coban.store import Rec, tid

_CLAIMS_FILE = ".claims.json"


def _ctx() -> Ctx:
    return Ctx.open(sync_markdown=False)


class HookService:
    """Handle hooks while preserving intentional fail-open recovery."""

    @staticmethod
    def handle(name: str, payload: str = "") -> HookResult:
        """Decode hook input and open a context only for events that need one."""
        if OUTBOX_ENV in os.environ:
            return HookService._local_hook(Path(os.environ[OUTBOX_ENV]), name, payload)
        if name == "codex-notify":
            notification = cast(CodexNotifyPayload, json.loads(payload or "{}"))
            if notification.get("type") != "agent-turn-complete":
                return HookResult()
            return HookService.sheep_idle(_ctx())
        if name == "claude-pre-tool":
            tool_payload = cast(ClaudePreToolPayload, json.loads(payload or "{}"))
            return HookService.claude_pre_tool(_ctx(), tool_payload)
        ctx = _ctx()
        if name in ("coban-busy", "coban-stop") and not os.environ.get("COBAN_RUN"):
            # Both events carry these common fields: https://code.claude.com/docs/en/hooks
            try:
                session = json.loads(payload or "{}")
            except ValueError:
                session = {}
            if isinstance(session, dict):
                session_id = session.get("session_id")
                transcript_path = session.get("transcript_path")
                if isinstance(session_id, str) and session_id:
                    UsageService.record_coban_session(
                        ctx, session_id, transcript_path if isinstance(transcript_path, str) else None,
                    )
        handlers = {
            "claude-stop": HookService.sheep_idle,
            "claude-busy": HookService.sheep_busy,
            "coban-stop": HookService.coban_idle,
            "coban-busy": HookService.coban_busy,
        }
        return handlers[name](ctx)

    @staticmethod
    def stage_claims(ctx: Ctx, registration: OutboxRegistration) -> None:
        """Publish the Claude edit snapshot before launching the registered generation."""
        task = TaskService.task(ctx.store, registration.task_id)
        snapshot = ClaimSnapshot.model_validate({
            "role": registration.role,
            "mode": ctx.cfg.ownership,
            "mine": DispatchService.task_claims(ctx.store, task.id),
            "others": {
                str(owner): paths for owner, paths in DispatchService.other_claims(ctx, task.project, task.id).items()
            },
        })
        with files.open_directory(registration.path) as directory:
            files.publish(directory, _CLAIMS_FILE, snapshot.model_dump_json().encode())

    @staticmethod
    def _local_hook(outbox: Path, name: str, payload: str) -> HookResult:
        if name == "claude-pre-tool":
            tool = cast(ClaudePreToolPayload, json.loads(payload or "{}")).get("tool_input") or {}
            path = tool.get("file_path") or tool.get("notebook_path")
            if not path:
                return HookResult()
            try:
                with files.open_directory(outbox) as directory:
                    _, content = files.read(directory, _CLAIMS_FILE)
                snapshot = ClaimSnapshot.model_validate_json(content)
            except (OSError, ValueError):
                return HookResult(2, "Çoban: the local claim snapshot is unavailable. Ask Çoban to relaunch this run.")
            if snapshot.role == "reviewer":
                return HookResult(2, "Reviewers don't edit files. Give your verdict with `coban review ...`.")
            relative = ownership.relative_to(path, outbox.parents[2])
            if relative is None:
                return HookResult()
            decision = ownership.check_path(
                relative, snapshot.mine, {int(owner): paths for owner, paths in snapshot.others.items()}, snapshot.mode,
            )
            if decision.action == "deny":
                return HookResult(2, f"Çoban: you can't edit {relative}: {decision.reason}.")
            OutboxService.enqueue(outbox, OutboxAction.CLAUDE_PRE_TOOL, edit_path=relative)
        elif name == "codex-notify":
            notification = json.loads(payload or "{}")
            if notification.get("type") == "agent-turn-complete":
                thread_id = notification.get("thread-id")
                OutboxService.enqueue(
                    outbox, OutboxAction.CODEX_NOTIFY,
                    thread_id=thread_id if isinstance(thread_id, str) else None,
                )
        elif name in ("claude-busy", "claude-stop"):
            OutboxService.enqueue(outbox, OutboxAction(f"hook {name}"))
        else:
            raise UserInputError("this hook is only available to Çoban")
        return HookResult()

    @staticmethod
    def apply_outbox(ctx: Ctx, run: Rec, request: HookRequest) -> None:
        """Apply a queued event using the runtime and identity from the registration."""
        action = request.action
        expected = "codex" if action == OutboxAction.CODEX_NOTIFY else "claude"
        if run.runtime != expected:
            raise UserInputError(f"{action} requires the {expected} runtime")
        if action == OutboxAction.CODEX_NOTIFY and request.payload.thread_id is not None:
            UsageService.record_codex_thread(ctx, run, request.payload.thread_id)
        if action in (OutboxAction.CLAUDE_STOP, OutboxAction.CODEX_NOTIFY):
            HookService._idle(ctx, run)
        else:
            HookService._busy(ctx, run)
        if action == OutboxAction.CLAUDE_PRE_TOOL:
            if not request.payload.edit_path:
                raise UserInputError("an edit event needs a file path")
            result = HookService._check_edit(ctx, run, request.payload.edit_path)
            if result.exit_code == 2:
                raise UserInputError(result.stderr or "edit outside the run's claims")

    @staticmethod
    def safe(handler: Callable[[], HookResult]) -> HookResult:
        """Let the agent continue when hook input or handling unexpectedly fails."""
        try:
            return handler()
        except Exception as exc:  # noqa: BLE001
            return HookResult(stderr=f"coban hook error (ignored): {exc}")

    @staticmethod
    def claude_pre_tool(ctx: Ctx, payload: ClaudePreToolPayload) -> HookResult:
        """Ownership gate for edits. Exit 2 blocks the tool; stderr goes to the model."""
        run = ctx.current_run()
        if not run:
            return HookResult()
        SheepService.touch_run(ctx.store, run.id, "working")
        tool_input = payload.get("tool_input") or {}
        path = tool_input.get("file_path") or tool_input.get("notebook_path")
        if not path:
            return HookResult()
        return HookService._check_edit(ctx, run, path)

    @staticmethod
    def _check_edit(ctx: Ctx, run: Rec, path: str) -> HookResult:
        task = TaskService.task(ctx.store, run.task_id)
        if run.role == "reviewer":
            return HookResult(
                2, "Reviewers don't edit files. Give your verdict with `coban review ...`."
            )
        rel = ownership.relative_to(path, Path(task.worktree))
        if rel is None:
            return HookResult()  # outside the worktree (scratch files etc.)
        decision = ownership.check_path(
            rel, DispatchService.task_claims(ctx.store, task.id),
            DispatchService.other_claims(ctx, task.project, task.id), ctx.cfg.ownership,
        )
        if decision.action == "claim":
            DispatchService.add_claims(ctx.store, task.id, task.project, [rel])
            ctx.store.event("claim.auto", task.id, run.id, path=rel)
        elif decision.action == "deny":
            ctx.store.event("claim.denied", task.id, run.id, path=rel, owner=decision.owner)
            hint = (f" {tid(decision.owner)} is working on it." if decision.owner else "")
            return HookResult(2, (
                f"Çoban: you can't edit {rel}: {decision.reason}.{hint} If you really need it, "
                f"run `coban ask \"I need to change {rel} because ...\"` and wait."
            ))
        return HookResult()

    @staticmethod
    def sheep_idle(ctx: Ctx) -> HookResult:
        """Mark starting or working sheep idle after a completed turn."""
        run = ctx.current_run()
        if run:
            HookService._idle(ctx, run)
        return HookResult()

    @staticmethod
    def _idle(ctx: Ctx, run: Rec) -> None:
        if run.state in ("working", "starting"):
            SheepService.touch_run(ctx.store, run.id, "idle")

    @staticmethod
    def sheep_busy(ctx: Ctx) -> HookResult:
        """Record activity and stamp the first prompt once for live sheep."""
        run = ctx.current_run()
        if run:
            HookService._busy(ctx, run)
        return HookResult()

    @staticmethod
    def _busy(ctx: Ctx, run: Rec) -> None:
        if run.state != "exited":
            SheepService.touch_run(
                ctx.store, run.id, "working" if run.state == "idle" else run.state,
            )
            if not run.prompted_at:
                SheepService.update_run(ctx.store, run.id, prompted_at=time.time())

    @staticmethod
    def coban_idle(ctx: Ctx) -> HookResult:
        """Mark the owner idle and flush waiting inbox notifications."""
        InboxService.coban_idle(ctx)
        return HookResult()

    @staticmethod
    def coban_busy(ctx: Ctx) -> HookResult:
        """Mark the owner's turn busy and attach any waiting inbox items."""
        context = InboxService.prompt_context(ctx)
        if context:
            return HookResult(stdout={"hookSpecificOutput": {
                "hookEventName": "UserPromptSubmit", "additionalContext": context,
            }})
        return HookResult()
