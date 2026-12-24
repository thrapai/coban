"""Inbox delivery wakes Claude and waits for a submission receipt."""

import json
import subprocess
import time
from typing import Any

import pytest

from coban import tmux
from coban.config import BubiPolicy
from coban.core.context import Ctx
from coban.core.hooks.service import HookService
from coban.core.inbox.service import InboxService
from coban.core.report.service import ReportService

NOW = 2_000_000_000
SESSION = "aaf293bb-e81d-4b90-8f68-31a70439a54a"


def _screen(text: str = "", marker: str = "❯") -> str:
    return (f"❯ previous message\n● Finished.\n{'─' * 60}\n"
            f"{marker} {text}\n{'─' * 60}\n  ? for shortcuts\n")


@pytest.fixture
def terminal(ctx: Ctx, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    state: dict[str, Any] = {
        "screen": _screen(), "activity": str(NOW - 60), "pastes": [], "pane_targets": [],
        "background": [], "resumed": [], "contexts": [], "accept": True, "window": True,
    }
    original_run = subprocess.run

    def submit() -> None:
        if state["accept"]:
            result = HookService.coban_busy(ctx)
            state["contexts"].append(result.stdout["hookSpecificOutput"]["additionalContext"])

    def run(args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        if args == ["claude", "agents", "--json"]:
            return subprocess.CompletedProcess(args, 0, stdout=json.dumps(state["background"]), stderr="")
        if args == ["claude", "--version"]:
            return subprocess.CompletedProcess(args, 0, stdout=state.get("version", "2.1.335 (Claude Code)"))
        if args[0] != "tmux":
            return original_run(args, **kwargs)
        output = ""
        if "list-panes" in args:
            if not state["window"]:
                return subprocess.CompletedProcess(args, 1, stdout="", stderr="")
            output = "0"
        elif "capture-pane" in args:
            target = args[args.index("-t") + 1]
            state["pane_targets"].append(target)
            output = state.get("active_screen", state["screen"]) if "." not in target else state["screen"]
        elif "list-clients" in args:
            output = state["activity"]
        elif "load-buffer" in args:
            state["pastes"].append(kwargs["input"])
        elif "paste-buffer" in args or "send-keys" in args:
            state["pane_targets"].append(args[args.index("-t") + 1])
            if "send-keys" in args:
                submit()
        elif "new-window" in args:
            state["resumed"].append(args[args.index("--resume") + 1:])
            submit()
        return subprocess.CompletedProcess(args, 0, stdout=output, stderr="")

    monkeypatch.setattr(subprocess, "run", run)
    monkeypatch.setattr(tmux.time, "time", lambda: NOW)
    monkeypatch.setattr(tmux.time, "sleep", lambda _: None)
    return state


@pytest.mark.parametrize("draft", ["", "owner's unfinished message"])
def test_flush_targets_coban_when_flock_pane_is_active(
    ctx: Ctx, terminal: dict[str, Any], draft: str,
) -> None:
    ctx.store.put("coban.state", "idle")
    terminal["active_screen"] = "Flock\nNo sheep running\n"
    terminal["screen"] = _screen(draft)
    item = InboxService.bark(ctx, "review approved")
    assert len(terminal["pastes"]) == (0 if draft else 1)
    assert (InboxService.inbox_item(ctx.store, item.id).notified_at is None) == bool(draft)
    assert terminal["pane_targets"]
    assert set(terminal["pane_targets"]) == {f"{InboxService.coban_target(ctx)}.{{top-left}}"}


@pytest.mark.parametrize("state", ["idle", "busy"])
@pytest.mark.parametrize("text", ["half typed", "\n  second line", "text\n❯ quoted line"])
def test_flush_waits_for_nonempty_prompt(
    ctx: Ctx, terminal: dict[str, Any], text: str, state: str,
) -> None:
    ctx.store.put("coban.state", state)
    terminal["screen"] = _screen(text)
    item = InboxService.add_inbox(ctx.store, "bark", "review approved")
    assert InboxService.flush(ctx) == 0
    assert terminal["pastes"] == []
    assert InboxService.inbox_item(ctx.store, item.id).notified_at is None
    assert ctx.store.get("coban.state") == state


@pytest.mark.parametrize("attached", [False, True])
def test_flush_uses_documented_resume_for_idle_background_session(
    ctx: Ctx, terminal: dict[str, Any], attached: bool,
) -> None:
    ctx.store.put("coban.session_id", SESSION)
    terminal["background"] = [
        {"sessionId": "unrelated", "kind": "background", "status": "idle", "pid": 42},
        {"sessionId": SESSION, "kind": "background", "status": "idle", "pid": 43},
    ]
    terminal["window"] = attached
    ctx.store.put("coban.state", "busy")
    item = InboxService.bark(ctx, "review approved")
    assert terminal["pastes"] == []
    assert len(terminal["resumed"]) == 1
    session_id, separator, prompt = terminal["resumed"][0]
    assert (session_id, separator) == (SESSION, "--")
    assert prompt.startswith("Bubi has pending inbox items.")
    assert "review approved" in terminal["contexts"][0]
    assert InboxService.inbox_item(ctx.store, item.id).notified_at == NOW


@pytest.mark.parametrize("status", ["busy", "waiting"])
def test_flush_defers_until_background_session_is_idle(
    ctx: Ctx, terminal: dict[str, Any], status: str,
) -> None:
    ctx.store.put("coban.session_id", SESSION)
    job = {"sessionId": SESSION, "kind": "background", "status": status, "pid": 43}
    terminal["background"] = [job]
    item = InboxService.bark(ctx, "review approved")
    assert not terminal["pastes"] and not terminal["resumed"]
    assert InboxService.inbox_item(ctx.store, item.id).notified_at is None
    job["status"] = "idle"
    assert InboxService.flush(ctx) == 1
    assert "review approved" in terminal["contexts"][0]


@pytest.mark.parametrize("reason", ["missing", "busy", "unconfirmed-paste", "unconfirmed-resume"])
def test_unreachable_is_recorded_and_clears_after_submission(
    ctx: Ctx, terminal: dict[str, Any], monkeypatch: pytest.MonkeyPatch, reason: str,
) -> None:
    terminal["window"] = reason != "missing"
    terminal["accept"] = False
    if reason == "busy":
        terminal["screen"] = _screen() + "  ⏵⏵ auto mode on · esc to interrupt\n"
    if reason == "unconfirmed-resume":
        ctx.store.put("coban.session_id", SESSION)
        terminal["background"] = [{"sessionId": SESSION, "kind": "background", "status": "idle", "pid": 43}]
    item = InboxService.bark(ctx, "review approved")
    assert InboxService.inbox_item(ctx.store, item.id).notified_at is None
    assert "Çoban not reachable" not in ReportService.status(ctx).warnings
    monkeypatch.setattr(time, "time", lambda: NOW + 120)
    assert InboxService.flush(ctx) == InboxService.flush(ctx) == 0
    assert ReportService.status(ctx).warnings.count("Çoban not reachable") == 1
    assert len([event for event in ctx.store.events() if event.kind == "coban.unreachable"]) == 1
    assert len(terminal["pastes"]) == (1 if reason == "unconfirmed-paste" else 0)
    assert len(terminal["resumed"]) == (1 if reason == "unconfirmed-resume" else 0)
    result = HookService.coban_busy(ctx)
    assert "review approved" in result.stdout["hookSpecificOutput"]["additionalContext"]
    assert "Çoban not reachable" not in ReportService.status(ctx).warnings


def test_sidebar_shows_unreachable_warning(
    ctx: Ctx, terminal: dict[str, Any], monkeypatch: pytest.MonkeyPatch,
) -> None:
    from coban.sidebar import load_snapshot

    terminal["window"] = False
    InboxService.bark(ctx, "review approved")
    monkeypatch.setattr(time, "time", lambda: NOW + 120)
    InboxService.flush(ctx)
    assert load_snapshot(ctx).coban_unreachable is True


def test_idle_flush_does_not_wait_for_busy_interval(ctx: Ctx, terminal: dict[str, Any]) -> None:
    InboxService.bark(ctx, "first")
    ctx.store.put("coban.state", "idle")
    InboxService.bark(ctx, "second")
    assert len(terminal["pastes"]) == 2


def test_flush_batches_during_stale_busy_state(
    ctx: Ctx, terminal: dict[str, Any], monkeypatch: pytest.MonkeyPatch,
) -> None:
    InboxService.bark(ctx, "first")
    InboxService.bark(ctx, "second")
    assert len(terminal["pastes"]) == 1
    monkeypatch.setattr(time, "time", lambda: NOW + 20)
    assert InboxService.flush(ctx) == 1
    assert "second" in terminal["contexts"][-1]


@pytest.mark.parametrize("state", ["idle", "busy"])
def test_flush_retries_after_recent_typing(
    ctx: Ctx, terminal: dict[str, Any], state: str,
) -> None:
    ctx.store.put("coban.state", state)
    item = InboxService.add_inbox(ctx.store, "bark", "review approved")
    terminal["activity"] = f"{NOW - 60}\n{NOW - 2}"
    assert InboxService.flush(ctx) == 0
    assert InboxService.inbox_item(ctx.store, item.id).notified_at is None
    terminal["activity"] = str(NOW - 10)
    assert InboxService.flush(ctx) == 1
    assert terminal["contexts"] == [
        '<coban-inbox from="coban">\n'
        "🐕 Bubi: review approved\n"
        "(Handle these, then `coban inbox ack` the barks you dealt with.)\n"
        "</coban-inbox>"
    ]
    assert InboxService.inbox_item(ctx.store, item.id).notified_at == NOW
    assert InboxService.flush(ctx) == 0


def test_flush_retries_after_prompt_cleared(ctx: Ctx, terminal: dict[str, Any]) -> None:
    InboxService.add_inbox(ctx.store, "bark", "waiting")
    terminal["screen"] = _screen("draft")
    assert InboxService.flush(ctx) == 0
    terminal["screen"] = _screen()
    assert InboxService.flush(ctx) == 1


def test_flush_uses_configured_quiet_period(ctx: Ctx, terminal: dict[str, Any]) -> None:
    ctx.ws.edit_config(lambda cfg: cfg.setdefault("bubi", {}).update(typing_quiet="30s"))
    InboxService.add_inbox(ctx.store, "bark", "waiting")
    terminal["activity"] = str(NOW - 20)
    assert InboxService.flush(ctx) == 0
    terminal["activity"] = str(NOW - 30)
    assert InboxService.flush(ctx) == 1


@pytest.mark.parametrize("footer", ["", "  Press up to edit queued messages\n"])
def test_flush_recognises_attach_composer_and_waits_for_queue(
    ctx: Ctx, terminal: dict[str, Any], footer: str,
) -> None:
    ctx.store.put("coban.session_id", SESSION)
    terminal["background"] = [
        {"sessionId": SESSION, "kind": "background", "status": "idle", "pid": 43},
    ]
    terminal["version"] = "2.1.284 (Claude Code)"
    InboxService.add_inbox(ctx.store, "bark", "waiting")
    terminal["screen"] = (
        "● Finished.\n───────────────────────── Çoban ─\n❯\u00a0\n"
        "─────────────────────────────────\n  ⏵⏵ auto mode on\n" + footer
    )
    assert InboxService.flush(ctx) == (0 if footer else 1)
    assert len(terminal["pastes"]) == (0 if footer else 1)
    assert not terminal["resumed"]


def test_submit_delivers_only_pending_context(ctx: Ctx) -> None:
    item = InboxService.add_inbox(ctx.store, "bark", "review approved")
    notified = InboxService.add_inbox(ctx.store, "bark", "already sent")
    InboxService.update_inbox(ctx.store, notified.id, notified_at=1)
    closed = InboxService.add_inbox(ctx.store, "bark", "handled")
    InboxService.update_inbox(ctx.store, closed.id, status="done")
    question = InboxService.add_inbox(ctx.store, "ask", "which approach?")
    result = HookService.coban_busy(ctx)
    assert result.exit_code == 0
    output = result.stdout["hookSpecificOutput"]
    assert output["hookEventName"] == "UserPromptSubmit"
    context = output["additionalContext"]
    assert InboxService.render(ctx, item) in context
    assert InboxService.render(ctx, question) in context
    assert "already sent" not in context and "handled" not in context
    assert InboxService.inbox_item(ctx.store, item.id).notified_at is not None
    assert InboxService.inbox_item(ctx.store, question.id).notified_at is not None
    assert ctx.store.get("coban.state") == "busy"
    assert HookService.coban_busy(ctx).stdout is None


@pytest.mark.parametrize(
    ("screen", "expected"),
    [(_screen(), False), (_screen(marker=">"), False),
     (_screen("draft"), True), (_screen("\n  continued"), True),
     (_screen("\n❯ quoted"), True)],
)
def test_prompt_input_parser(screen: str, expected: bool) -> None:
    assert tmux.prompt_has_text(screen) is expected


def test_typing_quiet_config() -> None:
    assert BubiPolicy().typing_quiet == 10
    assert BubiPolicy(typing_quiet="20s").typing_quiet == 20
    assert BubiPolicy().busy_bark_interval == 20
    assert BubiPolicy(busy_bark_interval="45s").busy_bark_interval == 45
