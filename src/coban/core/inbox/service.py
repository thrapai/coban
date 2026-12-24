"""Own questions, replies, barks and safe inbox delivery."""

from __future__ import annotations

import fcntl
import json
import math
import time
from uuid import uuid4

from coban import tmux
from coban.core.context import Ctx
from coban.core.errors import UserInputError
from coban.core.inbox import crud, delivery
from coban.core.inbox.approvals import GONE, ApprovalRequest, displayed_command
from coban.core.sheep.service import SheepService
from coban.core.tasks.service import TaskService
from coban.locks import file_lock
from coban.runtimes.base import PendingPrompt
from coban.store import Rec, SQLScalar, StateError, Store, tid


class InboxService:
    """Coordinate persisted inbox messages and delivery to Çoban and sheep."""

    COBAN_WINDOW = "coban"
    OWNER_ANSWER = "owner_answer"

    @staticmethod
    def add_inbox(
        store: Store,
        kind: str,
        body: str,
        task_id: int | None = None,
        run_id: int | None = None,
    ) -> Rec:
        """Persist an inbox item before any delivery attempt."""
        return crud.add_inbox(store, kind, body, task_id, run_id)

    @staticmethod
    def inbox_item(store: Store, item_id: int) -> Rec:
        """Read an inbox item, rejecting IDs absent from the workspace."""
        return crud.inbox_item(store, item_id)

    @staticmethod
    def inbox(store: Store, status: str | None = "open", kind: str | None = None) -> list[Rec]:
        """Read inbox items in ID order, optionally filtered by status and kind."""
        return crud.inbox(store, status, kind)

    @staticmethod
    def update_inbox(store: Store, item_id: int, **fields: SQLScalar) -> None:
        """Update the supplied inbox fields."""
        crud.update_inbox(store, item_id, **fields)

    @staticmethod
    def questions_for_run(store: Store, run_id: int) -> list[Rec]:
        """Read a run's questions, including answered and delivered ones."""
        return crud.questions_for_run(store, run_id)

    @staticmethod
    def questions_for_agent(store: Store, agent: str, limit: int) -> list[Rec]:
        """Read an agent's recent questions for retrospective reporting."""
        return crud.questions_for_agent(store, agent, limit)

    @staticmethod
    def resolve_barks(store: Store, task_id: int) -> None:
        """Mark a merged task's bark history as done."""
        crud.resolve_barks(store, task_id)

    @staticmethod
    def set_coban_state(store: Store, state: str) -> None:
        """Persist whether Çoban is busy or idle."""
        crud.set_coban_state(store, state)

    @staticmethod
    def coban_idle(ctx: Ctx) -> None:
        """Mark Çoban idle and schedule delivery of any waiting inbox items."""
        crud.set_coban_state(ctx.store, "idle")
        if crud.has_pending(ctx.store):
            InboxService.flush_later()

    @staticmethod
    def screen_menu(ctx: Ctx, run: Rec, screen: str) -> str | None:
        """Recognise runtime menus and popups before sending text or Enter."""
        return delivery.screen_menu(ctx, run, screen)

    @staticmethod
    def screen_working(screen: str) -> bool:
        """Recognise an active turn's interrupt hint."""
        return delivery.screen_working(screen)

    @staticmethod
    def screen_idle(ctx: Ctx, run: Rec, screen: str) -> bool:
        """Require an empty interactive prompt with no active turn or popup."""
        return delivery.screen_idle(ctx, run, screen)

    @staticmethod
    def deliver_reply(ctx: Ctx, item: Rec) -> str:
        """Attempt safe delivery, retaining queued replies until confirmed."""
        return delivery.deliver_reply(ctx, item)

    @staticmethod
    def coban_target(ctx: Ctx) -> str:
        """Locate Çoban's tmux window."""
        return delivery.coban_target(ctx)

    @staticmethod
    def flush(ctx: Ctx) -> int:
        """Wake Çoban for waiting items when its session can accept input."""
        return delivery.flush(ctx)

    @staticmethod
    def flush_later(delay: float = 1.5) -> None:
        """Flush from a detached process after Çoban's Stop hook."""
        delivery.flush_later(delay)

    @staticmethod
    def deliver_answers(ctx: Ctx) -> list[str]:
        """Retry saved answers and report confirmed deliveries to Bubi."""
        out = []
        for item in crud.inbox(ctx.store, status="answered"):
            msg = InboxService.deliver_reply(ctx, item)
            if msg.startswith("delivered"):
                out.append(f"answer       Q-{item.id} {msg}")
        return out

    @staticmethod
    def remind_asks(ctx: Ctx, now: float) -> list[str]:
        """Report overdue unanswered questions in the watchdog log."""
        after = ctx.cfg.bubi.ask_reminder_after
        out = []
        for item in crud.inbox(ctx.store, status="open", kind="ask"):
            last = item.reminded_at or item.created_at
            if now - last >= after:
                crud.update_inbox(ctx.store, item.id, reminded_at=now)
                out.append(f"remind       Q-{item.id} is still unanswered")
        return out

    @staticmethod
    def qid(item_id: int) -> str:
        """Format an inbox ID for display."""
        return f"Q-{item_id}"

    @staticmethod
    def ask(ctx: Ctx, run: Rec, question: str) -> Rec:
        """Save a sheep question before notifying Çoban."""
        with ctx.store.tx():
            item = InboxService.record_ask(ctx, run, question)
        InboxService.flush(ctx)
        return item

    @staticmethod
    def record_ask(ctx: Ctx, run: Rec, question: str) -> Rec:
        """Record a question and its waiting state in the caller's transaction."""
        item = crud.add_inbox(ctx.store, "ask", question, run.task_id, run.id)
        SheepService.update_run(
            ctx.store,
            run.id,
            state="waiting_on_coban",
            last_activity_at=time.time(),
        )
        ctx.store.event("ask", run.task_id, run.id, id=item.id)
        return item

    @staticmethod
    def reply(ctx: Ctx, item_id: int, text: str) -> str:
        """Save an answer before attempting safe delivery to the sheep."""
        with ctx.store.tx():
            item = crud.inbox_item(ctx.store, item_id)
            question_id = InboxService.qid(item_id)
            if item.kind != "ask":
                raise StateError(f"{question_id} is not a question")
            crud.set_delivery_failed(ctx.store, item_id, "")
            crud.update_inbox(
                ctx.store, item_id, reply=text, status="answered", answered_at=time.time()
            )
            if item.task_id is not None:
                question = " ".join(item.body.split())
                if len(question) > 120:
                    question = question[:119] + "…"
                ctx.store.event(
                    "inbox.reply", item.task_id, item.run_id, sender="coban", text=text,
                    question_id=question_id, question=question,
                )
                TaskService.export(ctx, item.task_id)
        return InboxService.deliver_reply(ctx, crud.inbox_item(ctx.store, item_id))

    @staticmethod
    def expire_approval(store: Store, run: Rec, prompt: PendingPrompt | None) -> None:
        """Retire the open request if Bubi observes a different or missing prompt."""
        item = crud.open_approval(store, run.id)
        if item and not ApprovalRequest.model_validate_json(item.body).matches(run, prompt):
            crud.expire_approval(store, item.id, GONE)

    @staticmethod
    def expire_exited_approvals(store: Store) -> None:
        """Remove exited sheep's approvals from the open inbox."""
        crud.expire_exited_approvals(store, GONE)

    @staticmethod
    def approval_pending(store: Store, run: Rec, prompt: PendingPrompt) -> bool:
        """Check whether the current menu already has an open request."""
        item = crud.open_approval(store, run.id)
        return bool(item and ApprovalRequest.model_validate_json(item.body).matches(run, prompt))

    @staticmethod
    def record_approval(ctx: Ctx, run: Rec, prompt: PendingPrompt, policy_reason: str) -> Rec:
        """Queue one request per visible prompt, inside the caller's lock and transaction."""
        InboxService.expire_approval(ctx.store, run, prompt)
        if item := crud.open_approval(ctx.store, run.id):
            return item
        task = TaskService.task(ctx.store, run.task_id)
        request = ApprovalRequest(
            menu=prompt.text, command=displayed_command(prompt), path=prompt.path, reason=prompt.reason,
            options=prompt.options, sheep=run.name, task=tid(task.id), owns=task.owns,
            runtime=run.runtime, target=run.target, respawns=run.respawns, policy_reason=policy_reason,
        )
        return crud.add_inbox(ctx.store, "approval", request.model_dump_json(), task.id, run.id)

    @staticmethod
    def remind_approval(store: Store, run_id: int) -> None:
        """Notify Çoban again using the original approval item."""
        with store.tx():
            if item := crud.open_approval(store, run_id):
                crud.update_inbox(store, item.id, notified_at=None, reminded_at=time.time())

    @staticmethod
    def answer_approval(ctx: Ctx, item_id: int, *, why: str | None = None) -> str:
        """Approve once, or deny and queue an explanation, after checking the live menu."""
        item = crud.inbox_item(ctx.store, item_id)
        qid = InboxService.qid(item_id)
        if item.kind != "approval":
            raise UserInputError(f"{qid} is not an approval request")
        if why is not None and not why.strip():
            raise UserInputError("Give a reason for denying the request")
        with file_lock(ctx.ws.state_dir / f"review-{item.task_id}.lock"):
            with ctx.store.tx():
                item = crud.inbox_item(ctx.store, item_id)
                if item.status == "expired":
                    raise UserInputError(f"{qid}: {GONE}")
                if item.status != "open":
                    raise UserInputError(f"{qid} is already handled")
                run = SheepService.run(ctx.store, item.run_id)
                prompt = InboxService._visible_approval(ctx, item, run)
                if prompt is None:
                    crud.expire_approval(ctx.store, item.id, GONE)
                else:
                    note = InboxService._send_approval_keys(ctx, item, run, prompt, why)
            if prompt is None:
                raise UserInputError(f"{qid}: {GONE}")
            TaskService.export(ctx, item.task_id)
        if note is None:
            return f"Approved once for {run.name} ({qid})."
        return f"Denied {qid}; {InboxService.deliver_reply(ctx, note)}"

    @staticmethod
    def _visible_approval(ctx: Ctx, item: Rec, run: Rec) -> PendingPrompt | None:
        if run.state == "exited" or not SheepService.is_alive(ctx, run):
            return None
        request = ApprovalRequest.model_validate_json(item.body)
        rt = SheepService.runtime_of(ctx, run)
        prompt = rt.pending_prompt(SheepService.screen(ctx, run))
        return prompt if request.matches(run, prompt) else None

    @staticmethod
    def _send_approval_keys(ctx: Ctx, item: Rec, run: Rec, prompt: PendingPrompt, why: str | None) -> Rec | None:
        # shortcut: tmux cannot condition key delivery on a screen, use a runtime API when available.
        tmux.send_keys(run.target, *(prompt.once_keys if why is None else prompt.deny_keys))
        answered_at = time.time()
        ctx.store.put(f"bubi.prompt_answered_at.{run.id}", str(answered_at))
        SheepService.update_run(ctx.store, run.id, barked_prompt=prompt.text)
        crud.update_inbox(
            ctx.store, item.id, status="done", reply="Approved once" if why is None else why, answered_at=answered_at,
        )
        if why is None:
            ctx.store.event(
                "coban.approve_prompt", item.task_id, run.id, sheep=run.name,
                command=displayed_command(prompt) or prompt.path, rule="", inbox_id=item.id,
            )
            return None
        text = f"Çoban denied {InboxService.qid(item.id)}: {why}"
        note = InboxService.queue_message(ctx, run, text)
        ctx.store.event("run.message", item.task_id, run.id, sender="coban", text=text)
        return note

    @staticmethod
    def queue_message(ctx: Ctx, run: Rec, text: str) -> Rec:
        """Queue a message for Bubi to deliver when the sheep is ready."""
        item = crud.add_inbox(ctx.store, "note", text, run.task_id, run.id)
        crud.update_inbox(
            ctx.store,
            item.id,
            reply=text,
            status="answered",
            answered_at=time.time(),
            notified_at=time.time(),
        )
        return item

    @staticmethod
    def send_safely(ctx: Ctx, run: Rec, text: str) -> str:
        """Reopen approved worker tasks for new work and save instructions before safe delivery."""
        from coban.core.outbox.service import OutboxService

        with file_lock(ctx.ws.state_dir / f"review-{run.task_id}.lock"):
            OutboxService.drain_locked(ctx, run.task_id)
            item, reopened = InboxService._save_message(ctx, run, text)
        return reopened + InboxService.deliver_reply(ctx, crud.inbox_item(ctx.store, item.id))

    @staticmethod
    def _save_message(ctx: Ctx, run: Rec, text: str) -> tuple[Rec, str]:
        reopened = ""
        with ctx.store.tx():
            item = InboxService.queue_message(ctx, run, text)
            ctx.store.event("run.message", run.task_id, run.id, sender="coban", text=text)
            task = TaskService.task(ctx.store, run.task_id)
            if run.role == "worker" and task.status == "approved":
                # This explicit reopening keeps the general transition rules unchanged.
                TaskService.set_status(
                    ctx.store, task.id, "running", force=True, review_round=task.review_round + 1,
                )
                ctx.store.put(f"review.checks.{task.id}", "null")
                worker = SheepService.run(ctx.store, run.id)
                if worker.state != "exited":
                    SheepService.update_run(
                        ctx.store, run.id, state="working", nudges=0, last_activity_at=time.time(),
                    )
                reopened = f"{tid(task.id)}: back to running (new work after approval)\n"
            else:
                TaskService.export(ctx, task.id)
        return item, reopened

    @staticmethod
    def bark(ctx: Ctx, text: str, task_id: int | None = None, run_id: int | None = None) -> Rec:
        """Save a watchdog message before notifying Çoban."""
        item = InboxService.record_bark(ctx, text, task_id, run_id)
        InboxService.flush(ctx)
        return item

    @staticmethod
    def record_bark(ctx: Ctx, text: str, task_id: int | None = None, run_id: int | None = None) -> Rec:
        """Queue a watchdog message for delivery after the caller commits."""
        item = crud.add_inbox(ctx.store, "bark", text, task_id, run_id)
        ctx.store.event("bark", task_id, run_id, text=text)
        return item

    @staticmethod
    def ack(ctx: Ctx, ids: list[int] | None = None) -> int:
        """Handle explicit items, or only delivered barks when no ids are given."""
        items = (
            [crud.inbox_item(ctx.store, i) for i in ids]
            if ids
            else crud.inbox(ctx.store, kind="bark")
        )
        if not ids:
            items = [item for item in items if item.notified_at is not None]
        for item in items:
            if item.kind == "approval" and item.status == "open":
                raise UserInputError(f"Use approve or deny to handle {InboxService.qid(item.id)}")
        for item in items:
            crud.update_inbox(ctx.store, item.id, status="done")
        return len(items)

    @staticmethod
    def ack_summary(ctx: Ctx, ids: list[int] | None = None) -> str:
        """Acknowledge items and report any barks still waiting for delivery."""
        with ctx.store.tx():
            skipped = (
                sum(item.notified_at is None for item in crud.inbox(ctx.store, kind="bark"))
                if not ids
                else 0
            )
            count = InboxService.ack(ctx, ids)
        summary = f"Acknowledged {count}"
        if skipped:
            summary += f"; {skipped} not yet delivered, kept open"
        return summary

    @staticmethod
    def render(ctx: Ctx, item: Rec) -> str:
        """Render an inbox item with its reply instructions."""
        text = item.body
        if item.kind == "approval":
            request = ApprovalRequest.model_validate_json(item.body)
            approval_id = InboxService.qid(item.id)
            details = json.dumps(request.model_dump(exclude={"menu", "target", "respawns"}), ensure_ascii=False)
            text = f"Approval {approval_id} · {details}"
        # Only the inbox can mark an item as coming from the owner.
        body = text.replace("<coban-inbox", "&lt;coban-inbox").replace("</coban-inbox", "&lt;/coban-inbox")
        if item.kind == "approval":
            if item.status != "open":
                return body
            return (
                f"{body}\n"
                f"   → Read policy at {ctx.ws.approval_policy_path}. "
                f"Use approve or deny with {InboxService.qid(item.id)}."
            )
        if item.kind == InboxService.OWNER_ANSWER:
            return f"{InboxService.qid(item.id)} · {body}"
        who = ""
        if item.run_id:
            who = SheepService.run(ctx.store, item.run_id).name
        where = f" ({tid(item.task_id)})" if item.task_id else ""
        if item.kind == "ask":
            return (
                f"🐑 {who}{where} asks {InboxService.qid(item.id)}: {body}\n"
                f'   → answer with: coban reply {InboxService.qid(item.id)} "..."'
            )
        return f"🐕 Bubi{where}: {body}"

    @staticmethod
    def read(ctx: Ctx, include_handled: bool = False) -> list[tuple[Rec, str]]:
        """Render the inbox and record delivery of the open items shown."""
        with ctx.store.tx():
            items = crud.inbox(ctx.store, status=None if include_handled else "open")
            rendered = [(item, InboxService.render(ctx, item)) for item in items]
            InboxService._mark_notified(ctx.store, items)
            return rendered

    @staticmethod
    def coban_is_idle(ctx: Ctx) -> bool:
        """Read whether Çoban is between turns."""
        return crud.coban_state(ctx.store) == "idle"

    @staticmethod
    def coban_unreachable(ctx: Ctx) -> bool:
        """Show a delivery warning when an inbox item has waited too long."""
        return crud.overdue(ctx.store) is not None

    @staticmethod
    def _message(ctx: Ctx, pending: list[Rec]) -> str:
        reports = []
        owner_answers = []
        for item in pending:
            batch = owner_answers if item.kind == InboxService.OWNER_ANSWER else reports
            batch.append(InboxService.render(ctx, item))
        batches = []
        if reports:
            batches.append("\n".join([
                '<coban-inbox from="coban">', *reports,
                "(Handle these, then `coban inbox ack` the barks you dealt with.)", "</coban-inbox>",
            ]))
        if owner_answers:
            batches.append("\n".join([
                '<coban-inbox from="owner">', *owner_answers,
                "(After acting, close the A-ask and acknowledge the Q-item.)", "</coban-inbox>",
            ]))
        return "\n".join(batches)

    @staticmethod
    def _consume_pending(ctx: Ctx) -> str:
        crud.set_coban_unreachable(ctx.store, False)
        if ctx.store.get("coban.wake_attempt"):
            ctx.store.put("coban.wake_attempt", "")
        pending = crud.pending(ctx.store)
        if not pending:
            return ""
        text = InboxService._message(ctx, pending)
        InboxService._mark_notified(ctx.store, pending)
        return text

    @staticmethod
    def _mark_notified(store: Store, items: list[Rec]) -> None:
        now = time.time()
        for item in items:
            if item.status == "open" and item.notified_at is None:
                crud.update_inbox(store, item.id, notified_at=now)

    @staticmethod
    def prompt_context(ctx: Ctx) -> str:
        """Deliver waiting items as context when the owner submits their message."""
        with ctx.store.tx():
            crud.set_coban_state(ctx.store, "busy")
            return InboxService._consume_pending(ctx)

    @staticmethod
    def wait(ctx: Ctx, timeout: float | None = None) -> str | None:
        """Wait for an inbox batch, returning empty text on timeout or None if replaced."""
        if timeout is not None and (not math.isfinite(timeout) or timeout < 0):
            raise UserInputError("inbox wait timeout must be a finite, non-negative number of seconds")
        deadline = None if timeout is None else time.monotonic() + timeout
        waiter_lock = delivery.waiter_lock(ctx)
        owner_path = waiter_lock.with_suffix(".owner")
        owner = uuid4().hex
        with waiter_lock.open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_SH)
            with file_lock(owner_path):
                owner_path.write_text(owner)
            while True:
                # Serialize ownership changes with consumption so a replaced waiter leaves items untouched.
                with file_lock(owner_path):
                    if owner_path.read_text() != owner:
                        return None
                    if crud.has_pending(ctx.store):
                        with ctx.store.tx():
                            text = InboxService._consume_pending(ctx)
                        if text:
                            return text
                delay = 2 if deadline is None else min(2, deadline - time.monotonic())
                if delay <= 0:
                    return ""
                time.sleep(delay)
