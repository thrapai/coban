"""Replies wait for safe input and are marked delivered only after confirmation."""

import json
import time
from pathlib import Path

import pytest

from coban.core.context import Ctx
from coban.core.inbox.service import InboxService
from coban.core.report.service import ReportService
from coban.core.review.service import ReviewService
from coban.core.sheep.service import SheepService
from coban.core.tasks.service import TaskService
from coban.runtimes.base import TmuxRuntime
from coban.store import Rec
from tests.conftest import wait_for, write_agent
from tests.helpers import _approved_merge_task, _prompt_screen

MODEL_MENU = ("Approaching rate limits\nSwitch to gpt-6-luna?\n"
              "› 1. Switch model\n  2. Keep current model\n"
              "Press enter to confirm")


def _worker(ctx: Ctx, runtime: str = "codex") -> Rec:
    task = TaskService.add_task(ctx.store, "api", "Reply delivery")
    TaskService.set_status(ctx.store, task.id, "running", force=True)
    run = SheepService.add_run(ctx.store, task.id, "removed-agent", "worker", runtime, "session")
    return SheepService.update_run(ctx.store, run.id, target="s:w", state="idle", prompted_at=1)


def test_flush_wraps_the_whole_inbox_batch(ctx: Ctx, monkeypatch: pytest.MonkeyPatch) -> None:
    from coban import tmux

    run = _worker(ctx)
    InboxService.add_inbox(ctx.store, "bark", "Merge with `coban merge T-311`")
    question = InboxService.add_inbox(ctx.store, "ask", "Which approach?\nKeep both?", run.task_id, run.id)
    sent: list[str] = []
    monkeypatch.setattr(tmux, "is_alive", lambda target: True)
    monkeypatch.setattr(tmux, "capture", lambda target, lines: "────────\n❯ \n────────\n")
    monkeypatch.setattr(tmux, "owner_is_typing", lambda target, quiet: False)

    def submit(target: str, text: str) -> None:
        sent.append(InboxService.prompt_context(ctx))

    monkeypatch.setattr(tmux, "paste", submit)

    assert InboxService.flush(ctx) == 2
    assert sent == [
        '<coban-inbox from="coban">\n'
        "🐕 Bubi: Merge with `coban merge T-311`\n"
        f"🐑 {run.name} (T-{run.task_id}) asks Q-{question.id}: Which approach?\nKeep both?\n"
        f'   → answer with: coban reply Q-{question.id} "..."\n'
        "(Handle these, then `coban inbox ack` the barks you dealt with.)\n"
        "</coban-inbox>"
    ]


def test_unreachable_warning_is_based_on_every_pending_item(ctx: Ctx, monkeypatch: pytest.MonkeyPatch) -> None:
    from coban import tmux

    question = InboxService.add_inbox(ctx.store, "ask", "which approach?")
    bark = InboxService.add_inbox(ctx.store, "bark", "waiting for Çoban")
    InboxService.update_inbox(ctx.store, question.id, reminded_at=bark.created_at + 45)
    monkeypatch.setattr(time, "time", lambda: bark.created_at + 119)
    assert "Çoban not reachable" not in ReportService.status(ctx).warnings
    monkeypatch.setattr(time, "time", lambda: bark.created_at + 120)
    assert "Çoban not reachable" in ReportService.status(ctx).warnings
    monkeypatch.setattr(tmux, "is_alive", lambda target: False)
    assert InboxService.flush(ctx) == 0
    event, = (event for event in ctx.store.events() if event.kind == "coban.unreachable")
    assert json.loads(event.data)["inbox_id"] == bark.id
    assert "waiting for Çoban" in InboxService.prompt_context(ctx)
    assert "Çoban not reachable" not in ReportService.status(ctx).warnings


@pytest.mark.parametrize("screen", [
    MODEL_MENU, _prompt_screen("codex", "git status"),
    _prompt_screen("claude", "git status"), "Working (esc to interrupt)\n› draft",
    "Working (esc to interrupt)\n›\n" + MODEL_MENU,
    "Choose a model\n› 1. gpt-6-luna\n2. gpt-6.1-sol\nenter select · esc back",
    "› unfinished input", "›\n  multiline draft\nGPT-6.1-Sol high", "",
])
def test_reply_queues_without_pasting_into_menu_or_draft(
    ctx: Ctx, monkeypatch: pytest.MonkeyPatch, screen: str,
) -> None:
    run = _worker(ctx)
    item = InboxService.ask(ctx, run, "May I continue?")
    monkeypatch.setattr(SheepService, "is_alive", lambda *args: True)
    monkeypatch.setattr(SheepService, "screen", lambda *args: screen)
    sent: list[str] = []
    monkeypatch.setattr(SheepService, "send", lambda ctx, run, text: sent.append(text))
    assert "queued" in InboxService.reply(ctx, item.id, "continue")
    assert not sent
    assert InboxService.inbox_item(ctx.store, item.id).status == "answered"


@pytest.mark.parametrize("receipt", ["text", "working"])
@pytest.mark.parametrize("lands_on", [1, 2, None])
def test_reply_verifies_retries_once_then_barks(
    ctx: Ctx, monkeypatch: pytest.MonkeyPatch, lands_on: int | None, receipt: str,
) -> None:
    run = _worker(ctx)
    item = InboxService.ask(ctx, run, "May I continue?")
    screen = ["›"]
    sent: list[str] = []
    monkeypatch.setattr(SheepService, "is_alive", lambda *args: True)
    monkeypatch.setattr(SheepService, "screen", lambda *args: screen[0])
    monkeypatch.setattr(time, "sleep", lambda seconds: None)

    def send(ctx: Ctx, run: Rec, text: str) -> None:
        sent.append(text)
        if len(sent) == lands_on:
            screen[0] = text if receipt == "text" else "Working (esc to interrupt)"

    monkeypatch.setattr(SheepService, "send", send)
    InboxService.reply(ctx, item.id, "continue")
    assert len(sent) == (lands_on or 2)
    assert InboxService.inbox_item(ctx.store, item.id).status == (
        "delivered" if lands_on else "answered")
    assert bool(InboxService.inbox(ctx.store, kind="bark")) == (lands_on is None)
    if lands_on is None:
        InboxService.deliver_reply(ctx, InboxService.inbox_item(ctx.store, item.id))
        assert len(sent) == 2  # Later passes must not endlessly retry a failed delivery.


_SYNTHESIZED_CODEX_WORKING = (
    "• Working (28s • esc to interrupt)\n\n"
    "› Ask Codex to do anything\n\n"
    "GPT-6.1-Sol medium"
)
_SYNTHESIZED_CLAUDE_COMPOSER = (
    "────────────────────────────────────────\n"
    "❯\n"
    "────────────────────────────────────────\n"
)
_SYNTHESIZED_CLAUDE_WORKING = (
    "✻ Thinking…\n\n" + _SYNTHESIZED_CLAUDE_COMPOSER + "  ⏵⏵ auto mode on · esc to interrupt"
)


@pytest.mark.parametrize("runtime", ["claude", "codex"])
@pytest.mark.parametrize("receipt", ["working", "stuck", "gone", "paste_failed"])
def test_inbox_delivery_from_synthesized_pane_captures(
    ctx: Ctx, monkeypatch: pytest.MonkeyPatch, runtime: str, receipt: str,
) -> None:
    from coban import tmux

    run = _worker(ctx, runtime)
    message = "PLACEHOLDER REPLY T-408"
    if runtime == "claude":
        question = InboxService.add_inbox(ctx.store, "ask", "Continue?", run.task_id, run.id)
        sent_text = f"Çoban answers Q-{question.id}: {message}"
        before = _SYNTHESIZED_CLAUDE_COMPOSER + "  ? for shortcuts"
        working = _SYNTHESIZED_CLAUDE_WORKING
        stuck = working.replace("❯\n", f"❯ {sent_text}\n")
    else:
        sent_text = message
        before = _SYNTHESIZED_CODEX_WORKING
        working = "• I’ll continue with the regression tests.\n\n" + before.replace("28s", "1s")
        stuck = working.replace("Ask Codex to do anything", sent_text)
    screen = [before]
    sent: list[str] = []
    monkeypatch.setattr(tmux, "is_alive", lambda target: True)
    monkeypatch.setattr(tmux, "capture", lambda target, lines: screen[0])
    monkeypatch.setattr(time, "sleep", lambda seconds: None)
    monkeypatch.setattr(InboxService, "flush", lambda ctx: 0)

    def paste(target: str, text: str) -> None:
        sent.append(text)
        if receipt == "paste_failed":
            raise tmux.TmuxError("can't find pane")
        screen[0] = {"working": working, "stuck": stuck, "gone": ""}[receipt]

    monkeypatch.setattr(tmux, "paste", paste)
    if runtime == "claude":
        result = InboxService.reply(ctx, question.id, message)
    else:
        result = InboxService.send_safely(ctx, run, message)
    assert sent == [sent_text]
    if receipt == "working":
        assert result == f"delivered to {run.name}"
        assert not InboxService.inbox(ctx.store, kind="bark")
    else:
        assert result == f"queued; could not confirm delivery to {run.name}, barked to Çoban"
        bark, = InboxService.inbox(ctx.store, kind="bark")
        assert bark.run_id == run.id


def test_send_safely_queues_note(ctx: Ctx, monkeypatch: pytest.MonkeyPatch) -> None:
    run = _worker(ctx)
    monkeypatch.setattr(SheepService, "is_alive", lambda *args: True)
    monkeypatch.setattr(SheepService, "screen", lambda *args: MODEL_MENU)
    monkeypatch.setattr(SheepService, "send", lambda *args: pytest.fail("pasted into menu"))
    assert "queued" in InboxService.send_safely(ctx, run, "continue")
    item, = InboxService.inbox(ctx.store, kind="note", status="answered")
    assert item.reply == "continue" and item.status == "answered"


def test_replies_are_saved_on_the_task_before_delivery(ctx: Ctx, monkeypatch: pytest.MonkeyPatch) -> None:
    from typer.testing import CliRunner

    from coban import cli, mcp_server

    run = _worker(ctx)
    monkeypatch.setattr(SheepService, "is_alive", lambda *args: False)
    question = InboxService.ask(ctx, run, "May I continue?\n" + "More context. " * 30)
    InboxService.reply(ctx, question.id, "  Continue\nwith tests.")
    InboxService.reply(ctx, question.id, "Also update docs.")

    task_id = f"T-{run.task_id}"
    decisions = json.loads(mcp_server.get_task(task_id))["decisions"]
    assert [entry["text"] for entry in decisions] == ["  Continue\nwith tests.", "Also update docs."]
    assert all(entry["question_id"] == f"Q-{question.id}" for entry in decisions)
    assert decisions[0]["question"].startswith("May I continue?")
    assert len(decisions[0]["question"]) <= 120
    assert decisions[0]["timestamp"] <= decisions[1]["timestamp"]
    output = CliRunner().invoke(cli.app, ["task", "show", task_id]).output
    assert "## Çoban decisions" in output and f"Q-{question.id} May I continue?" in output
    assert "Also update docs." in output


@pytest.mark.parametrize("frontend", ["cli", "mcp"])
def test_new_work_after_approval_reopens_task_for_next_review_round(
    ctx: Ctx, project_repo: Path, monkeypatch: pytest.MonkeyPatch, frontend: str,
) -> None:
    from typer.testing import CliRunner

    from coban import cli, mcp_server, tmux

    write_agent(ctx.ws.root, "dev", "true")
    ctx.ws.edit_config(lambda cfg: cfg["projects"][0].update(checks=["touch checks-reran"]))
    task = _approved_merge_task(ctx, project_repo)
    TaskService.update_task(ctx.store, task.id, agent="dev", review_round=1)
    ReviewService.add_review(ctx.store, task.id, 1, "approve", "Previous approval")
    ctx.store.put(f"review.checks.{task.id}", json.dumps({
        "round": 1, "finished": True, "passed": True, "output": "old checks",
    }))
    worker = SheepService.add_run(ctx.store, task.id, "dev", "worker", "codex", "test")
    SheepService.update_run(ctx.store, worker.id, state="waiting_review", target="s:w", nudges=3)
    monkeypatch.setattr(tmux, "is_alive", lambda target: True)
    monkeypatch.setattr(tmux, "capture", lambda target, lines: MODEL_MENU)
    monkeypatch.setattr(tmux, "ensure_session", lambda *args: None)
    monkeypatch.setattr(TmuxRuntime, "start", lambda self, spec: "s:reviewer")
    if frontend == "cli":
        result = CliRunner().invoke(cli.app, ["send", worker.name, "More work"])
        assert result.exit_code == 0, result.output
        output = result.output
    else:
        output = mcp_server.message_sheep(worker.name, "More work")
    assert f"T-{task.id}: back to running (new work after approval)" in output
    assert "queued" in output
    task = TaskService.task(ctx.store, task.id)
    assert task.status == "running" and task.review_round == 2
    assert ReviewService.checks_status(ctx, task) is None
    worker = SheepService.run(ctx.store, worker.id)
    assert worker.state != "waiting_review" and worker.nudges == 0
    events = [json.loads(e.data) for e in ctx.store.events(task_id=task.id) if e.kind == "task.status"]
    assert {"old": "approved", "new": "running"} in events
    assert ReviewService.reviews(ctx.store, task.id)[0].notes == "Previous approval"
    assert "back to running" not in InboxService.send_safely(ctx, worker, "Another instruction")
    assert TaskService.task(ctx.store, task.id).review_round == 2

    assert "queued for checks and review" in ReviewService.task_done(ctx, worker, "Updated")
    task = TaskService.task(ctx.store, task.id)
    assert task.status == "in_review" and task.review_round == 2

    def review_started() -> bool:
        ReviewService.start_review(ctx, TaskService.task(ctx.store, task.id))
        return bool(SheepService.live_runs(ctx.store, task.id, role="reviewer"))

    wait_for(review_started, timeout=5)
    assert (Path(task.worktree) / "checks-reran").exists()
    assert ReviewService.checks_status(ctx, task)["round"] == 2


@pytest.mark.parametrize("status,role", [
    ("running", "worker"), ("in_review", "worker"), ("blocked", "worker"),
    ("merged", "worker"), ("cancelled", "worker"), ("approved", "reviewer"),
])
def test_messages_leave_other_task_states_and_reviewers_unchanged(
    ctx: Ctx, monkeypatch: pytest.MonkeyPatch, status: str, role: str,
) -> None:
    run = _worker(ctx)
    SheepService.update_run(ctx.store, run.id, role=role)
    run = SheepService.run(ctx.store, run.id)
    TaskService.set_status(ctx.store, run.task_id, status, force=True, review_round=1)
    monkeypatch.setattr("coban.tmux.is_alive", lambda target: True)
    monkeypatch.setattr("coban.tmux.capture", lambda target, lines: MODEL_MENU)
    assert "back to running" not in InboxService.send_safely(ctx, run, "A message")
    task = TaskService.task(ctx.store, run.task_id)
    assert task.status == status and task.review_round == 1


@pytest.mark.parametrize("frontend", ["cli", "mcp"])
@pytest.mark.parametrize("receipt", ["menu", "busy", "missing", "delivered"])
def test_message_sheep_uses_confirmed_safe_delivery(
    ctx: Ctx, monkeypatch: pytest.MonkeyPatch, frontend: str, receipt: str,
) -> None:
    from typer.testing import CliRunner

    from coban import cli, mcp_server, tmux

    run = _worker(ctx)
    message = "  User instruction\n" + "keep all details " * 100
    screen = [MODEL_MENU if receipt == "menu" else
              "Working (esc to interrupt)\n›" if receipt == "busy" else "›"]
    sent: list[str] = []
    monkeypatch.setattr(tmux, "is_alive", lambda target: True)
    monkeypatch.setattr(tmux, "capture", lambda target, lines: screen[0])
    monkeypatch.setattr(time, "sleep", lambda seconds: None)
    monkeypatch.setattr(InboxService, "flush", lambda ctx: 0)

    def paste(target: str, text: str) -> None:
        sent.append(text)
        if receipt in ("delivered", "busy"):
            screen[0] = text + "\n" + screen[0]

    monkeypatch.setattr(tmux, "paste", paste)
    if frontend == "cli":
        result = CliRunner().invoke(cli.app, ["send", run.name, message])
        assert result.exit_code == 0, result.output
        output = result.output
    else:
        output = mcp_server.message_sheep(run.name, message)
    if receipt in ("delivered", "busy"):
        assert f"delivered to {run.name}" in output
    elif receipt == "missing":
        assert f"queued; could not confirm delivery to {run.name}" in output
    else:
        assert f"queued; {run.name} is busy or showing a menu" in output
    expected = {"menu": 0, "busy": 1, "missing": 2, "delivered": 1}[receipt]
    assert sent == [message] * expected
    item, = InboxService.inbox(ctx.store, kind="note", status="delivered" if receipt in ("delivered", "busy")
                          else "answered")
    assert item.reply == message
    assert bool(item.delivered_at) == (receipt in ("delivered", "busy"))
    decision, = json.loads(mcp_server.get_task(f"T-{run.task_id}"))["decisions"]
    assert decision["text"] == message and decision["question_id"] is None


def test_old_menu_in_scrollback_does_not_block_new_empty_prompt(
    ctx: Ctx, monkeypatch: pytest.MonkeyPatch,
) -> None:
    run = _worker(ctx)
    screen = [MODEL_MENU + "\n›\nGPT-6.1-Sol high · /worktree"]
    monkeypatch.setattr(SheepService, "is_alive", lambda *args: True)
    monkeypatch.setattr(SheepService, "screen", lambda *args: screen[0])
    monkeypatch.setattr(time, "sleep", lambda seconds: None)

    def send(ctx: Ctx, run: Rec, text: str) -> None:
        screen[0] += "\n" + text

    monkeypatch.setattr(SheepService, "send", send)
    assert "delivered" in InboxService.send_safely(ctx, run, "continue")


def test_reply_does_not_paste_into_multiline_claude_draft(
    ctx: Ctx, monkeypatch: pytest.MonkeyPatch,
) -> None:
    run = _worker(ctx, "claude")
    screen = "──────────\n❯\n  draft on second line\n──────────\n? for shortcuts"
    monkeypatch.setattr(SheepService, "is_alive", lambda *args: True)
    monkeypatch.setattr(SheepService, "screen", lambda *args: screen)
    monkeypatch.setattr(SheepService, "send", lambda *args: pytest.fail("pasted into draft"))
    assert "queued" in InboxService.send_safely(ctx, run, "continue")


def test_ack_all_keeps_undelivered_barks_open(ctx: Ctx) -> None:
    delivered = [InboxService.add_inbox(ctx.store, "bark", "handled") for _ in range(2)]
    for item in delivered:
        InboxService.update_inbox(ctx.store, item.id, notified_at=1)
    pending = InboxService.add_inbox(ctx.store, "bark", "waiting for delivery")
    assert InboxService.ack(ctx) == 2
    assert all(InboxService.inbox_item(ctx.store, item.id).status == "done" for item in delivered)
    assert InboxService.inbox_item(ctx.store, pending.id).status == "open"
    assert "waiting for delivery" in InboxService.prompt_context(ctx)


def test_ack_explicit_ids_handles_undelivered_barks(ctx: Ctx) -> None:
    item = InboxService.add_inbox(ctx.store, "bark", "read manually")
    assert InboxService.ack(ctx, [item.id]) == 1
    assert InboxService.inbox_item(ctx.store, item.id).status == "done"


@pytest.mark.parametrize("frontend", ["cli", "mcp"])
def test_ack_handles_read_barks_and_keeps_new_barks_open(ctx: Ctx, frontend: str) -> None:
    from typer.testing import CliRunner

    from coban import cli, mcp_server

    InboxService.add_inbox(ctx.store, "bark", "handled")
    InboxService.add_inbox(ctx.store, "ask", "question already seen")
    runner = CliRunner()
    if frontend == "cli":
        result = runner.invoke(cli.app, ["inbox"])
        assert result.exit_code == 0
        read_output = result.stdout
    else:
        read_output = mcp_server.read_inbox()
    assert "handled" in read_output and "question already seen" in read_output
    waiter = runner.invoke(cli.app, ["inbox", "wait", "--timeout", "0"])
    assert waiter.exit_code == 1 and waiter.output == ""

    InboxService.add_inbox(ctx.store, "bark", "not delivered")
    if frontend == "cli":
        result = runner.invoke(cli.app, ["inbox", "ack"])
        assert result.exit_code == 0
        output = result.stdout
    else:
        output = mcp_server.ack_inbox()
    assert "Acknowledged 1; 1 not yet delivered, kept open" in output


@pytest.mark.parametrize("runtime", ["codex", "claude"])
@pytest.mark.parametrize("receipt", ["echo", "unchanged", "draft", "cleared_draft", "menu", "other_queue"])
def test_working_delivery_requires_codex_and_a_visible_receipt(
    ctx: Ctx, monkeypatch: pytest.MonkeyPatch, runtime: str, receipt: str,
) -> None:
    run = _worker(ctx, runtime)
    working = _SYNTHESIZED_CODEX_WORKING
    screen = [working]
    transitions: list[str] = []
    sent: list[str] = []
    monkeypatch.setattr(SheepService, "is_alive", lambda *args: True)
    monkeypatch.setattr(SheepService, "screen", lambda *args: transitions.pop(0) if transitions else screen[0])
    monkeypatch.setattr(time, "sleep", lambda seconds: None)

    def send(ctx: Ctx, run: Rec, text: str) -> None:
        sent.append(text)
        if receipt == "echo":
            screen[0] = "› " + text + "\n" + screen[0]
        elif receipt == "draft":
            screen[0] = screen[0].replace("Ask Codex to do anything", text)
        elif receipt == "cleared_draft":
            transitions.append(working.replace("Ask Codex to do anything", text))
        elif receipt == "menu":
            screen[0] += "\n" + MODEL_MENU
        elif receipt == "other_queue":
            screen[0] = (
                "• Messages to be submitted after next tool call (press esc to interrupt and send immediately)\n"
                "  ↳ commit with the\n"
                "    alternate wrapper …\n\n" + screen[0]
            )

    monkeypatch.setattr(SheepService, "send", send)
    item = InboxService.queue_message(ctx, run, "commit with the wrapper")
    delivered = InboxService.deliver_answers(ctx)
    assert bool(delivered) == (runtime == "codex" and receipt in ("echo", "cleared_draft"))
    assert bool(sent) == (runtime == "codex")
    assert InboxService.inbox_item(ctx.store, item.id).status == (
        "delivered" if delivered else "answered")


@pytest.mark.parametrize("appears", ["before_send", "after_send", "before_retry"])
def test_codex_truncated_queue_prevents_duplicate_delivery(
    ctx: Ctx, monkeypatch: pytest.MonkeyPatch, appears: str,
) -> None:
    run = _worker(ctx)
    working = "• Working (28s • esc to interrupt)\n\n› Ask Codex to do anything\n\nGPT-6.1-Sol medium"
    queued = (
        "• Messages to be submitted after next tool call (press esc to interrupt and send immediately)\n"
        "  ↳ Spec change for T-42 from the owner: the sample catalog page will be ... (1)\n"
        "    store each generated sample\n"
        "    …\n"
        "  ↳ Another queued message\n\n"
    )
    message = (
        "Spec change for T-42 from the owner: the sample catalog page will be ... (1) "
        "store each generated sample in the test catalog and show its record count."
    )
    screens = {
        "before_send": [queued + working],
        "after_send": [working, queued + working],
        "before_retry": [working] * 7 + [queued + working],
    }[appears]
    captures = iter(screens)
    sent: list[str] = []
    monkeypatch.setattr(SheepService, "is_alive", lambda *args: True)
    monkeypatch.setattr(SheepService, "screen", lambda *args: next(captures, screens[-1]))
    monkeypatch.setattr(SheepService, "send", lambda ctx, run, text: sent.append(text))
    monkeypatch.setattr(time, "sleep", lambda seconds: None)

    item = InboxService.queue_message(ctx, run, message)
    assert InboxService.deliver_reply(ctx, item) == f"delivered to {run.name}"
    delivered = InboxService.inbox_item(ctx.store, item.id)
    assert delivered.status == "delivered" and delivered.delivered_at
    monkeypatch.setattr(SheepService, "screen", lambda *args: working)
    assert InboxService.deliver_reply(ctx, item) == f"already delivered to {run.name}"
    assert InboxService.deliver_answers(ctx) == []
    assert sent == ([] if appears == "before_send" else [message])
    assert not InboxService.inbox(ctx.store, kind="bark")


_AGY_BUSY_HEADER = (
    '● Ran 4 commands (+2 · git show --stat 67e0863 cd7efcc · git grep -n "...") (ctrl+o to expand)\n'
    "⢿  Running command...\n"
    "└ Tip: Use /diff to view uncommitted changes in your workspace.\n"
)
_AGY_COMPOSER = (
    "────────────────────────────────────────\n"
    ">\n"
    "────────────────────────────────────────"
)
_AGY_STATUS = "accept-edits · Gemini 4 Neon · medium"
_AGY_CAPTURE_BORDER = "─" * 187 + "\n"
_AGY_SPINNER_SCREEN = (
    "⣽  Searching web... 1s".ljust(187) + "\n"
    + _AGY_CAPTURE_BORDER
    + "> Accept-edits mode: file edits auto-approved (shift+tab to cycle)".ljust(187) + "\n"
    + _AGY_CAPTURE_BORDER
    + "esc to cancel" + " " * 137 + _AGY_STATUS
)


def _agy_screen(*queued_lines: str, header: str = _AGY_BUSY_HEADER, draft: str = "") -> str:
    composer = _AGY_COMPOSER.replace(">\n", f"> {draft}\n") if draft else _AGY_COMPOSER
    if not queued_lines:
        return header + composer
    return header + "\n".join(queued_lines) + "\n" + composer + "\n  Press up to edit queued messages"


@pytest.mark.parametrize(("screen", "idle"), [
    pytest.param(
        _agy_screen(header="⢿ Running command...\nThinking... (12s)\n● Done.\n") + "\n" + _AGY_STATUS,
        True, id="synthetic-idle",
    ),
    pytest.param(
        _agy_screen("▸ Continue (alt+m to send immediately)", header="Thinking... (12s)\n● Done.\n")
        + "\n" + _AGY_STATUS,
        True, id="synthetic-idle-with-queue",
    ),
    pytest.param(_AGY_SPINNER_SCREEN, False, id="captured-spinner"),
    pytest.param(_agy_screen(), False, id="captured-running-command"),
    pytest.param(
        _agy_screen("▸ Continue", header="⡿  1/4 steps · Running command...\n"),
        False, id="running-command-with-queue",
    ),
    pytest.param(_agy_screen(header="Waiting for command output...\n"), False, id="waiting"),
    pytest.param(_agy_screen(header="", draft="owner draft"), False, id="draft"),
    pytest.param("Launching…", False, id="no-prompt"),
])
def test_agy_screen_idle(ctx: Ctx, screen: str, idle: bool) -> None:
    """Only an empty composer with no live activity is idle."""
    assert InboxService.screen_idle(ctx, _worker(ctx, "agy"), screen) is idle


@pytest.mark.parametrize("already_queued", [False, True])
@pytest.mark.parametrize("submits", [False, True])
def test_agy_flushes_matching_queue_on_synthetic_idle_screen(
    ctx: Ctx, monkeypatch: pytest.MonkeyPatch, already_queued: bool, submits: bool,
) -> None:
    """Flush a matching queued message once and confirm it leaves the queue."""
    run = _worker(ctx, "agy")
    message = "Continue with the tests"
    idle = _agy_screen(header="") + "\n" + _AGY_STATUS
    queued = _agy_screen(f"▸ {message} (alt+m to send immediately)", header="") + "\n" + _AGY_STATUS
    screen = [queued if already_queued else idle]
    sent: list[str] = []
    keys_pressed: list[list[str]] = []
    monkeypatch.setattr(SheepService, "is_alive", lambda *args: True)
    monkeypatch.setattr(SheepService, "screen", lambda *args: screen[0])
    monkeypatch.setattr(time, "sleep", lambda seconds: None)

    def send(ctx: Ctx, run: Rec, text: str) -> None:
        sent.append(text)
        screen[0] = queued

    def press(ctx: Ctx, run: Rec, keys: list[str]) -> None:
        keys_pressed.append(keys)
        if submits:
            screen[0] = f"> {message}\n\n" + _AGY_SPINNER_SCREEN

    monkeypatch.setattr(SheepService, "send", send)
    monkeypatch.setattr(SheepService, "press", press)
    item = InboxService.queue_message(ctx, run, message)
    result = InboxService.deliver_reply(ctx, item)
    assert sent == ([] if already_queued else [message])
    assert keys_pressed == [["M-m"]]
    assert result.startswith("delivered" if submits else "queued")
    assert InboxService.inbox_item(ctx.store, item.id).status == ("delivered" if submits else "answered")
    assert not InboxService.inbox(ctx.store, kind="bark")
    if not submits:
        submits = True
        assert InboxService.deliver_answers(ctx) == [f"answer       Q-{item.id} delivered to {run.name}"]
        assert sent == ([] if already_queued else [message])
        assert keys_pressed == [["M-m"], ["M-m"]]


@pytest.mark.parametrize(("queue", "draft"), [
    (["▸ Continue"], ""),
    (["▸ Different message (alt+m to send immediately)", "▸ Continue (alt+m to send immediately)"], ""),
    (["▸ Continue (alt+m to send immediately)"], "owner draft"),
])
def test_agy_leaves_queue_alone_without_a_safe_shortcut(
    ctx: Ctx, monkeypatch: pytest.MonkeyPatch, queue: list[str], draft: str,
) -> None:
    """Wait for a matching queue head, its shortcut, and an empty composer."""
    run = _worker(ctx, "agy")
    screen = _agy_screen(*queue, header="", draft=draft)
    monkeypatch.setattr(SheepService, "is_alive", lambda *args: True)
    monkeypatch.setattr(SheepService, "screen", lambda *args: screen)
    monkeypatch.setattr(SheepService, "send", lambda *args: pytest.fail("repasted queued message"))
    monkeypatch.setattr(SheepService, "press", lambda *args: pytest.fail("pressed without a safe shortcut"))

    item = InboxService.queue_message(ctx, run, "Continue")
    assert InboxService.deliver_reply(ctx, item).startswith("queued")
    assert InboxService.inbox_item(ctx.store, item.id).status == "answered"


@pytest.mark.parametrize("appears", ["before_send", "after_send", "before_retry"])
def test_agy_queued_message_counts_as_delivered(
    ctx: Ctx, monkeypatch: pytest.MonkeyPatch, appears: str,
) -> None:
    run = _worker(ctx, "agy")
    working = _agy_screen()
    queued = _agy_screen(
        "▸ Another queued message (alt+m to send immediately)",
        "▸ Spec change for T-42 from the owner: the sample catalog page will be ... (1)\n"
        "  store each generated sample … (alt+m to send immediately)",
    )
    message = (
        "Spec change for T-42 from the owner: the sample catalog page will be ... (1) "
        "store each generated sample in the test catalog and show its record count."
    )
    screens = {
        "before_send": [queued],
        "after_send": [working, queued],
        "before_retry": [working] * 7 + [queued],
    }[appears]
    captures = iter(screens)
    sent: list[str] = []
    monkeypatch.setattr(SheepService, "is_alive", lambda *args: True)
    monkeypatch.setattr(SheepService, "screen", lambda *args: next(captures, screens[-1]))
    monkeypatch.setattr(SheepService, "send", lambda ctx, run, text: sent.append(text))
    monkeypatch.setattr(time, "sleep", lambda seconds: None)

    item = InboxService.queue_message(ctx, run, message)
    assert InboxService.deliver_reply(ctx, item) == f"delivered to {run.name}"
    delivered = InboxService.inbox_item(ctx.store, item.id)
    assert delivered.status == "delivered" and delivered.delivered_at
    assert sent == ([] if appears == "before_send" else [message])
    assert not InboxService.inbox(ctx.store, kind="bark")


@pytest.mark.parametrize("case", ["verbatim_queued", "working_indicator", "other_queue", "draft"])
def test_agy_delivery_handles_verbatim_queue_and_guards(
    ctx: Ctx, monkeypatch: pytest.MonkeyPatch, case: str,
) -> None:
    run = _worker(ctx, "agy")
    message = "No action needed: Çoban is capturing how agy shows a queued message, for another task. Carry on."
    header = "Thinking... (12s)\n" if case == "working_indicator" else _AGY_BUSY_HEADER
    before = _agy_screen(header=header, draft="unfinished draft" if case == "draft" else "")
    screen = [before]
    sent: list[str] = []
    monkeypatch.setattr(SheepService, "is_alive", lambda *args: True)
    monkeypatch.setattr(SheepService, "screen", lambda *args: screen[0])
    monkeypatch.setattr(time, "sleep", lambda seconds: None)

    def send(ctx: Ctx, run: Rec, text: str) -> None:
        sent.append(text)
        if case in ("verbatim_queued", "working_indicator"):
            screen[0] = _agy_screen(f"▸ {text} (alt+m to send immediately)", header=header)
        elif case == "other_queue":
            screen[0] = _agy_screen("▸ Different queued message (alt+m to send immediately)", header=header)

    monkeypatch.setattr(SheepService, "send", send)
    item = InboxService.queue_message(ctx, run, message)
    result = InboxService.deliver_reply(ctx, item)
    if case in ("verbatim_queued", "working_indicator"):
        assert result == f"delivered to {run.name}"
        assert sent == [message]
        assert not InboxService.inbox(ctx.store, kind="bark")
    elif case == "draft":
        assert result == f"queued; {run.name} is busy or showing a menu"
        assert sent == []
    else:
        assert result == f"queued; could not confirm delivery to {run.name}, barked to Çoban"
        assert InboxService.inbox_item(ctx.store, item.id).status == "answered"
        assert InboxService.inbox(ctx.store, kind="bark")


@pytest.mark.parametrize("receipt", ["delivered", "stuck", "menu"])
def test_idle_claude_reply_retries_enter_without_pasting_twice(
    ctx: Ctx, monkeypatch: pytest.MonkeyPatch, receipt: str,
) -> None:
    run = _worker(ctx, "claude")
    screen = ["──────────\n❯\n──────────\n? for shortcuts"]
    sent: list[str] = []
    pressed: list[list[str]] = []
    monkeypatch.setattr(SheepService, "is_alive", lambda *args: True)
    monkeypatch.setattr(SheepService, "screen", lambda *args: screen[0])
    monkeypatch.setattr(time, "sleep", lambda seconds: None)

    def send(ctx: Ctx, run: Rec, text: str) -> None:
        sent.append(text)
        screen[0] = f"──────────\n❯ {text}\n──────────\n? for shortcuts"
        if receipt == "menu":
            screen[0] += "\n" + _prompt_screen("claude", "git status")

    def press(ctx: Ctx, run: Rec, keys: list[str]) -> None:
        pressed.append(keys)
        if receipt == "delivered":
            screen[0] = "❯ continue\nWorking (esc to interrupt)\n──────────\n❯\n──────────"

    monkeypatch.setattr(SheepService, "send", send)
    monkeypatch.setattr(SheepService, "press", press)
    result = InboxService.send_safely(ctx, run, "continue")
    assert result.startswith("delivered" if receipt == "delivered" else "queued")
    assert sent == ["continue"]
    assert pressed == ([] if receipt == "menu" else [["Enter"]])
