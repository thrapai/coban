"""Exercise the interactive Textual sidebar, ask answering, usage providers and narrow layouts."""

from __future__ import annotations

import asyncio
import json
import subprocess
import time
from pathlib import Path
from typing import Any

import pytest
from textual.containers import VerticalScroll
from textual.widgets import Button, Input, RadioSet, Static
from typer.testing import CliRunner

from coban import tmux
from coban.cli import app as cli_app
from coban.core.asks.service import AskService
from coban.core.context import Ctx
from coban.core.inbox.service import InboxService
from coban.core.report.models import StatusSheep, StatusTask, StatusView
from coban.core.report.service import ReportService
from coban.core.tasks.service import TaskService
from coban.core.usage import crud as usage_crud
from coban.sidebar import (
    AskDetailScreen,
    ClaudeUsageProvider,
    CodexUsageProvider,
    ContextUsage,
    LimitWindow,
    RuntimeUsage,
    SidebarApp,
    UsageProvider,
    UsageProviderRegistry,
    load_snapshot,
)
from coban.sidebar.app import AskRow
from coban.sidebar.data import (
    BubiStatus,
    ProjectUsageRow,
    SidebarSnapshot,
    UnpushedItem,
    collect_unpushed,
    render_header,
    render_limits_section,
    render_sheep_section,
    render_waiting_tasks,
    render_week_usage_section,
    short_agent,
)
from coban.store import Rec


def _enable_ui(ctx: Ctx, **flags: Any) -> None:
    def _edit(data: Any) -> None:
        ui = dict(data.get("ui") or {})
        ui.update(flags)
        data["ui"] = ui

    ctx.ws.edit_config(_edit)


def _static_text(widget: Static) -> str:
    return str(widget.render())


@pytest.mark.parametrize("stage", [
    "saving", "checking", "restarting", "resumed", "failed — Draft file missing",
])
def test_header_shows_handoff_state_on_one_line(ctx: Ctx, stage: str) -> None:
    _enable_ui(ctx, handoff=True)
    state = ctx.ws.runtime_dir / "coban/handoff-state"
    state.parent.mkdir(parents=True, exist_ok=True)
    state.write_text(f"{stage}\n")
    snapshot = load_snapshot(ctx)
    lines = [line for line in render_header(snapshot, 46).plain.splitlines() if "Handoff" in line]
    assert len(lines) == 1
    assert f"Handoff {stage}" in lines[0]


class _AgyUsageProvider(UsageProvider):
    """Fake runtime provider used to prove third-party runtimes plug in cleanly."""

    name = "agy"
    label = "Agy"

    def read(self, workspace_root: Path) -> RuntimeUsage | None:
        del workspace_root
        return RuntimeUsage(
            label="Agy",
            windows=[LimitWindow(label="2h", used_percent=42.0)],
            context=ContextUsage(used_percent=18.0, tokens=32_000),
        )


def test_tab_switching_by_click_and_keys(ctx: Ctx) -> None:
    _enable_ui(ctx, owner_asks=True, panel_usage=False)
    AskService.add(ctx, "decide", "Pick deploy window", "Deploy tonight or tomorrow?", project="api")

    async def _run() -> None:
        app = SidebarApp(ctx.ws, refresh_interval=0, manage_tmux_pane=False)
        async with app.run_test(size=(46, 30)) as pilot:
            await pilot.pause()
            assert app.active_tab == "you"
            assert "You (1)" in str(app.query_one("#tab-you", Button).label)
            assert "Flock (0/4)" in str(app.query_one("#tab-flock", Button).label)
            assert "merged" not in _static_text(app.query_one("#unpushed-section", Static))

            # Switch by mouse click.
            await pilot.click("#tab-flock")
            assert app.active_tab == "flock"
            await pilot.click("#tab-you")
            assert app.active_tab == "you"

            # Switch by keys 2, 1 and Tab.
            await pilot.press("2")
            assert app.active_tab == "flock"
            await pilot.press("1")
            assert app.active_tab == "you"
            await pilot.press("tab")
            assert app.active_tab == "flock"
            await pilot.press("tab")
            assert app.active_tab == "you"

    asyncio.run(_run())


def test_asks_list_click_and_enter_answer_creates_inbox_item(ctx: Ctx) -> None:
    _enable_ui(ctx, owner_asks=True, panel_usage=False)
    first = AskService.add(
        ctx, "approve", "Ship beta build?", "## Beta build\n\nReady to publish **v0.2**?", project="api",
    )
    second = AskService.add(
        ctx, "test", "Smoke-test login", "Please verify login on staging.", project="web",
    )

    async def _run() -> None:
        app = SidebarApp(ctx.ws, refresh_interval=0, manage_tmux_pane=False)
        async with app.run_test(size=(46, 30)) as pilot:
            await pilot.pause()
            rows = list(app.query("#asks-list AskRow"))
            assert [row.ask.id for row in rows] == [second.id, first.id]
            assert "You (2)" in str(app.query_one("#tab-you", Button).label)

            # Click the test ask -> detail screen shows ✓ Done, 💬 Chat, ← Back.
            await pilot.click(f"#ask-row-{second.id}")
            await pilot.pause()
            assert isinstance(app.screen, AskDetailScreen)
            assert str(app.screen.query_one("#ask-opt-0", Button).label) == "✓ Done"
            assert str(app.screen.query_one("#ask-chat", Button).label) == "💬 Chat"
            assert str(app.screen.query_one("#ask-back", Button).label) == "← Back"

            # Escape returns without answering.
            await pilot.press("escape")
            await pilot.pause()
            assert not isinstance(app.screen, AskDetailScreen)
            assert len(InboxService.inbox(ctx.store)) == 0

            # Focus and press Enter on the approve ask, enter a note, click ✓ Yes.
            row = app.query_one(f"#ask-row-{first.id}", AskRow)
            row.focus()
            await pilot.press("enter")
            await pilot.pause()
            assert isinstance(app.screen, AskDetailScreen)
            assert str(app.screen.query_one("#ask-opt-0", Button).label) == "✓ Yes"
            assert str(app.screen.query_one("#ask-opt-1", Button).label) == "✗ No"

            # Keyboard scroll works while modal has focus.
            await pilot.press("down")
            app.screen.query_one("#ask-note", Input).value = "Ship after lunch"
            await pilot.click("#ask-opt-0")
            await pilot.pause()

            # Modal dismissed, inbox item created, ask marked waiting on Çoban until closed.
            assert not isinstance(app.screen, AskDetailScreen)
            assert "You (1)" in str(app.query_one("#tab-you", Button).label)
            answered_row = app.query_one(f"#ask-row-{first.id}", AskRow)
            assert answered_row.ask.status == "answered"
            assert "waiting on Çoban" in answered_row.render().plain

            # Opening the answered ask shows the recorded answer and only Back.
            await pilot.click(f"#ask-row-{first.id}")
            await pilot.pause()
            assert isinstance(app.screen, AskDetailScreen)
            banner = _static_text(app.screen.query_one("#ask-answered-banner", Static))
            assert "waiting on Çoban" in banner
            assert "Yes" in banner
            assert "Ship after lunch" in banner
            await pilot.click("#ask-back")
            await pilot.pause()

            # Closing the ask removes it from the list on refresh.
            AskService.done(ctx, [first.id])
            app.refresh_now()
            await pilot.pause()
            assert [r.ask.id for r in app.query("#asks-list AskRow")] == [second.id]

    asyncio.run(_run())

    items = InboxService.inbox(ctx.store)
    assert len(items) == 1
    assert items[0].kind == InboxService.OWNER_ANSWER
    assert "Owner answered A-1 (Ship beta build?): Yes — Ship after lunch" in items[0].body


def test_ask_chat_and_grouped_answers(ctx: Ctx) -> None:
    _enable_ui(ctx, owner_asks=True, panel_usage=False)
    chat_ask = AskService.add(ctx, "decide", "Change API shape?", "Should we split the endpoint?")
    grouped = AskService.add(
        ctx,
        "decide",
        "Release settings",
        "Pick channel and title.",
        questions=[
            {"text": "Channel?", "options": [{"label": "Stable"}, {"label": "Preview", "recommended": True}]},
            {"text": "Release name?", "options": []},
        ],
    )

    async def _run() -> None:
        app = SidebarApp(ctx.ws, refresh_interval=0, manage_tmux_pane=False)
        async with app.run_test(size=(46, 30)) as pilot:
            await pilot.pause()

            # Answer first ask via Chat.
            await pilot.click(f"#ask-row-{chat_ask.id}")
            await pilot.pause()
            await pilot.click("#ask-chat")
            await pilot.pause()
            assert not isinstance(app.screen, AskDetailScreen)

            # Answer grouped ask (recommended option pre-selected + free-text input).
            await pilot.click(f"#ask-row-{grouped.id}")
            await pilot.pause()
            assert isinstance(app.screen, AskDetailScreen)
            assert app.screen.query_one("#ask-q-0", RadioSet).pressed_index == 0
            app.screen.query_one("#ask-answer-1", Input).value = "Winter"
            await pilot.click("#ask-submit")
            await pilot.pause()
            assert not isinstance(app.screen, AskDetailScreen)

    asyncio.run(_run())

    by_id = {ask.id: ask for ask in AskService.list_asks(ctx, all_=True)}
    assert by_id[chat_ask.id].answer == "Chat"
    assert by_id[grouped.id].answer == ["Preview", "Winter"]
    inbox_bodies = [item.body for item in InboxService.inbox(ctx.store)]
    assert any("Owner wants to talk about" in body for body in inbox_bodies)
    assert any("1. Preview / 2. Winter" in body for body in inbox_bodies)


@pytest.mark.parametrize("bell_enabled", [True, False])
def test_new_ask_flashes_you_tab_and_respects_panel_bell(ctx: Ctx, bell_enabled: bool) -> None:
    _enable_ui(ctx, owner_asks=True, panel_bell=bell_enabled)
    AskService.add(ctx, "decide", "Existing ask", "Already open at startup.")

    async def _run() -> None:
        app = SidebarApp(ctx.ws, refresh_interval=0, manage_tmux_pane=False)
        async with app.run_test(size=(46, 30)) as pilot:
            await pilot.pause()
            # Existing ask at mount does not trigger bell or flash.
            assert app.bell_count == 0
            assert not app.query_one("#tab-you", Button).has_class("-flash")

            # New ask arrives via the background worker refresh.
            fresh = AskService.add(ctx, "approve", "Fresh arrival", "Can we merge now?")
            app._poll_refresh()
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert app.query_one(f"#ask-row-{fresh.id}", AskRow).ask.headline == "Fresh arrival"
            assert app.query_one("#tab-you", Button).has_class("-flash")
            assert app.bell_count == (1 if bell_enabled else 0)

    asyncio.run(_run())


def test_refresh_failure_shows_warning_and_clears_on_recovery(ctx: Ctx, monkeypatch: pytest.MonkeyPatch) -> None:
    original_status = ReportService.status

    async def _run() -> None:
        app = SidebarApp(ctx.ws, refresh_interval=0, manage_tmux_pane=False)
        async with app.run_test(size=(46, 30)) as pilot:
            await pilot.pause()
            warning = app.query_one("#unreachable-warning", Static)
            assert warning.styles.display == "none"

            def _boom(_ctx: Ctx) -> StatusView:
                raise RuntimeError("db unavailable")

            monkeypatch.setattr(ReportService, "status", staticmethod(_boom))
            app._poll_refresh()
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert warning.styles.display == "block"
            assert "coban status unavailable" in _static_text(warning)

            monkeypatch.setattr(ReportService, "status", original_status)
            app._poll_refresh()
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert warning.styles.display == "none"

    asyncio.run(_run())


class _FakeTimer:
    """Minimal Timer stand-in for testing scheduled refreshes without real sleeps."""

    def __init__(self) -> None:
        self.stopped = False

    def stop(self) -> None:
        self.stopped = True


def _install_fake_refresh_timer(
    app: SidebarApp, monkeypatch: pytest.MonkeyPatch,
) -> list[tuple[float, Any]]:
    scheduled: list[tuple[float, Any]] = []
    real_set_timer = app.set_timer

    def _fake_set_timer(delay: float, callback: Any = None, *args: Any, **kwargs: Any) -> Any:
        if callback == app._poll_refresh:
            scheduled.append((delay, callback))
            return _FakeTimer()
        return real_set_timer(delay, callback, *args, **kwargs)

    monkeypatch.setattr(app, "set_timer", _fake_set_timer)
    return scheduled


def test_refresh_failure_shows_age_and_recovers_with_new_data(
    ctx: Ctx, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _enable_ui(ctx, owner_asks=True, panel_usage=False)
    original_status = ReportService.status
    now = [1000.0]

    async def _run() -> None:
        app = SidebarApp(ctx.ws, refresh_interval=2.0, manage_tmux_pane=False, clock=lambda: now[0])
        scheduled = _install_fake_refresh_timer(app, monkeypatch)

        async with app.run_test(size=(46, 30)) as pilot:
            await pilot.pause()
            warning = app.query_one("#unreachable-warning", Static)
            assert warning.styles.display == "none"
            assert len(scheduled) == 1
            delay, callback = scheduled.pop(0)
            assert delay == 2.0

            def _boom(_ctx: Ctx) -> StatusView:
                raise RuntimeError("db unavailable")

            monkeypatch.setattr(ReportService, "status", staticmethod(_boom))
            now[0] += delay
            callback()
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert warning.styles.display == "block"
            assert _static_text(warning) == "⚠ coban status unavailable · showing data from 2 sec ago"
            assert len(scheduled) == 1
            delay, callback = scheduled.pop(0)
            assert delay == 2.0

            # Age updates on every attempt while stale, and resizing preserves the warning.
            now[0] = 1000.0 + 14 * 60
            callback()
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert warning.styles.display == "block"
            assert _static_text(warning) == "⚠ coban status unavailable · showing data from 14 min ago"
            await pilot.resize_terminal(42, 30)
            await pilot.pause()
            assert warning.styles.display == "block"
            assert _static_text(warning) == "⚠ coban status unavailable · showing data from 14 min ago"
            assert len(scheduled) == 1
            delay, callback = scheduled.pop(0)
            assert delay == 4.0

            # Recovery hides the warning, renders fresh data, and resets the interval.
            monkeypatch.setattr(ReportService, "status", original_status)
            fresh = AskService.add(ctx, "approve", "Recovered ask", "Fresh data after outage.")
            now[0] += delay
            callback()
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert warning.styles.display == "none"
            assert "You (1)" in str(app.query_one("#tab-you", Button).label)
            assert app.query_one(f"#ask-row-{fresh.id}", AskRow).ask.headline == "Recovered ask"
            assert len(scheduled) == 1
            assert scheduled[0][0] == 2.0

    asyncio.run(_run())


def test_refresh_keeps_retrying_with_capped_backoff_and_survives_callback_errors(
    ctx: Ctx, monkeypatch: pytest.MonkeyPatch,
) -> None:
    original_status = ReportService.status
    now = [500.0]

    async def _run() -> None:
        app = SidebarApp(ctx.ws, refresh_interval=2.0, manage_tmux_pane=False, clock=lambda: now[0])
        scheduled = _install_fake_refresh_timer(app, monkeypatch)

        async with app.run_test(size=(46, 30)) as pilot:
            await pilot.pause()
            warning = app.query_one("#unreachable-warning", Static)
            assert len(scheduled) == 1

            def _boom(_ctx: Ctx) -> StatusView:
                raise RuntimeError("still broken")

            monkeypatch.setattr(ReportService, "status", staticmethod(_boom))

            observed_delays: list[float] = []
            for _ in range(6):
                delay, callback = scheduled.pop(0)
                now[0] += delay
                callback()
                await app.workers.wait_for_complete()
                await pilot.pause()
                assert len(scheduled) == 1
                observed_delays.append(scheduled[0][0])

            assert observed_delays == [2.0, 4.0, 8.0, 16.0, 30.0, 30.0]
            assert warning.styles.display == "block"
            assert "showing data from 1 min ago" in _static_text(warning)

            # Even if the timer callback raises before starting the worker, retries keep going.
            original_fetch = app._fetch_in_background

            def _fetch_boom() -> None:
                raise RuntimeError("worker start failed")

            monkeypatch.setattr(app, "_fetch_in_background", _fetch_boom)
            delay, callback = scheduled.pop(0)
            now[0] += delay
            callback()
            await pilot.pause()
            assert len(scheduled) == 1
            assert scheduled[0][0] == 30.0
            monkeypatch.setattr(app, "_fetch_in_background", original_fetch)

            # Even if rendering a snapshot raises on the main thread, retries keep going.
            monkeypatch.setattr(ReportService, "status", original_status)
            original_render = app._render_snapshot

            def _render_boom(_snapshot: SidebarSnapshot) -> None:
                raise RuntimeError("render failed")

            monkeypatch.setattr(app, "_render_snapshot", _render_boom)
            delay, callback = scheduled.pop(0)
            now[0] += 3600.0
            callback()
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert len(scheduled) == 1
            assert scheduled[0][0] == 30.0
            assert "1h" in _static_text(warning)

            # Restore render and verify normal recovery.
            monkeypatch.setattr(app, "_render_snapshot", original_render)
            _, callback = scheduled.pop(0)
            callback()
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert warning.styles.display == "none"
            assert len(scheduled) == 1
            assert scheduled[0][0] == 2.0

    asyncio.run(_run())


def test_initial_refresh_failure_without_snapshot_schedules_retry_and_recovers(
    ctx: Ctx, monkeypatch: pytest.MonkeyPatch,
) -> None:
    original_status = ReportService.status
    now = [100.0]

    def _boom(_ctx: Ctx) -> StatusView:
        raise RuntimeError("initial outage")

    monkeypatch.setattr(ReportService, "status", staticmethod(_boom))

    async def _run() -> None:
        app = SidebarApp(ctx.ws, refresh_interval=2.0, manage_tmux_pane=False, clock=lambda: now[0])
        scheduled = _install_fake_refresh_timer(app, monkeypatch)

        async with app.run_test(size=(46, 30)) as pilot:
            await pilot.pause()
            warning = app.query_one("#unreachable-warning", Static)
            assert warning.styles.display == "block"
            assert _static_text(warning) == "⚠ coban status unavailable"
            assert len(scheduled) == 1
            delay, callback = scheduled.pop(0)
            assert delay == 2.0

            monkeypatch.setattr(ReportService, "status", original_status)
            now[0] += delay
            callback()
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert warning.styles.display == "none"
            assert len(scheduled) == 1
            assert scheduled[0][0] == 2.0

    asyncio.run(_run())


def test_usage_provider_registration_and_gates(ctx: Ctx, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    cache = ctx.ws.root / ".cache"
    cache.mkdir(exist_ok=True)
    (cache / "claude-limits.json").write_text(json.dumps({
        "rate_limits": {"seven_day": {"used_percentage": 51}},
        "context_window": {"used_percentage": 25, "current_usage": {"input_tokens": 50_000}},
    }))
    sessions = tmp_path / ".codex/sessions/2026/12/09"
    sessions.mkdir(parents=True)
    (sessions / "session.jsonl").write_text(json.dumps({
        "rate_limits": {"primary": {"window_minutes": 300, "used_percent": 37}},
    }))

    # Record 7-day usage directly in the store.
    run = Rec(runtime="claude", agent="coban", role="coban", task_id=None)
    today = time.strftime("%Y-%m-%d", time.gmtime())
    usage_crud.add_usage(ctx.store, run, "coban:s1", "sonnet", today, None, [10_000, 5_000, 20_000, 2_000])
    usage_crud.add_usage(ctx.store, run, "run:1", "sonnet", today, "api", [40_000, 10_000, 50_000, 5_000])

    # Register a custom runtime provider without touching sidebar UI code.
    registry = UsageProviderRegistry([CodexUsageProvider(), ClaudeUsageProvider()])
    registry.register(_AgyUsageProvider())

    # Gates off by default: asks and usage hidden, waiting tasks & unpushed visible.
    AskService.add(ctx, "decide", "Hidden when gate off", "Should not show.")
    TaskService.create(ctx, "api", "Queued task", "body", "reviewer")
    snap_off = load_snapshot(ctx, registry)
    assert snap_off.open_asks == []
    assert snap_off.runtime_usage == []
    assert snap_off.week_usage == []

    # Enable gates and configure an agy profile so the custom provider is active.
    _enable_ui(ctx, owner_asks=True, panel_usage=True)
    ctx.ws.edit_config(lambda config: config["profiles"].update(
        {"neon": {"runtime": "agy", "model": "gemini-4-neon", "efforts": []}}
    ))

    async def _run() -> None:
        app = SidebarApp(ctx.ws, registry=registry, refresh_interval=0, manage_tmux_pane=False)
        async with app.run_test(size=(46, 35)) as pilot:
            await pilot.pause()
            await pilot.press("2")
            await pilot.pause()
            limits_text = _static_text(app.query_one("#limits-section", Static))
            usage_text = _static_text(app.query_one("#usage-section", Static))
            for expected in ("Codex", "5h", "37%", "Claude", "week", "51%", "Claude context 25%", "50k tokens"):
                assert expected in limits_text
            for expected in ("Agy", "2h", "42%", "Agy context 18%", "32k tokens"):
                assert expected in limits_text
            assert "Tokens · last 7 days" in usage_text
            assert "Çoban" in usage_text and "api" in usage_text and "total" in usage_text

    asyncio.run(_run())


def test_narrow_width_36_columns_and_refresh_keeps_selection(
    ctx: Ctx, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    _enable_ui(ctx, owner_asks=True, panel_usage=True)
    ask1 = AskService.add(
        ctx, "decide", "A very long headline that should truncate cleanly",
        "Detailed explanation with **markdown** formatting.\n\n- Option one\n- Option two",
        project="payments-service",
    )
    ask2 = AskService.add(ctx, "merge", "Merge feature branch?", "Ready to merge.", project="api")
    for idx in range(6):
        task = TaskService.create(ctx, "api", f"Implement narrow-width sidebar item {idx}", "body", "reviewer")
        TaskService.set_status(ctx.store, task.id, "todo")
    cache = ctx.ws.root / ".cache"
    cache.mkdir(exist_ok=True)
    (cache / "claude-limits.json").write_text(json.dumps({
        "rate_limits": {"five_hour": {"used_percentage": 72}},
        "context_window": {"used_percentage": 40},
    }))
    run = Rec(runtime="claude", agent="coban", role="coban", task_id=None)
    today = time.strftime("%Y-%m-%d", time.gmtime())
    usage_crud.add_usage(ctx.store, run, "run:9", "sonnet", today, "payments-service", [20_000, 10_000, 5_000, 1_000])

    async def _run() -> None:
        app = SidebarApp(ctx.ws, refresh_interval=0, manage_tmux_pane=False)
        async with app.run_test(size=(36, 20)) as pilot:
            await pilot.pause()
            # Focus second row, scroll down, refresh, verify focus and scroll are preserved.
            target_row = app.query_one(f"#ask-row-{ask1.id}", AskRow)
            target_row.focus()
            pane_you = app.query_one("#pane-you", VerticalScroll)
            assert pane_you.max_scroll_y >= 2
            pane_you.scroll_y = 2
            await pilot.pause()
            app.refresh_now()
            await pilot.pause()
            assert isinstance(app.focused, AskRow) and app.focused.ask.id == ask1.id
            assert pane_you.scroll_y == 2
            pane_you.scroll_y = 0
            await pilot.pause()

            # Every rendered line stays within 36 columns on both tabs.
            header_lines = _static_text(app.query_one("#sidebar-header", Static)).splitlines()
            assert header_lines and all(len(line) <= 36 for line in header_lines)

            await pilot.press("2")
            await pilot.pause()
            limits_text = _static_text(app.query_one("#limits-section", Static))
            usage_text = _static_text(app.query_one("#usage-section", Static))
            assert "Claude" in limits_text and "72%" in limits_text
            assert "payments" in usage_text and "total" in usage_text

            # Open detail view at 36 columns and answer ask2.
            await pilot.press("1")
            await pilot.click(f"#ask-row-{ask2.id}")
            await pilot.pause()
            assert isinstance(app.screen, AskDetailScreen)
            await pilot.click("#ask-opt-0")
            await pilot.pause()
            assert not isinstance(app.screen, AskDetailScreen)

    asyncio.run(_run())


@pytest.mark.parametrize("last", ["never", "2m ago", "1h ago"])
def test_bubi_stopped_overrides_pending_checks(ctx: Ctx, monkeypatch: pytest.MonkeyPatch, last: str) -> None:
    fake_status = StatusView(
        warnings=[],
        notes=[],
        auto_approvals={"count": 0, "recent": []},
        sheep=[],
        tasks=[
            StatusTask(
                id="T-1", project="api", title="Check", status="in_review",
                agent="backend", profile=None, review_profile=None, runtime="codex",
                effort=None, review_effort=None,
                agent_label="backend (codex)", usage={"total_tokens": None, "unknown_runs": 0},
                depends_on=[], reviewer=True,
                checks={"step": 0, "total": 1, "command": None, "finished": False},
            )
        ],
        counts={"in_review": 1},
        inbox=[],
        bubi_last_pass=last,
    )
    monkeypatch.setattr(ReportService, "status", staticmethod(lambda _ctx: fake_status))
    snapshot = load_snapshot(ctx)
    rendered = render_header(snapshot, 44).plain
    assert snapshot.bubi.stopped is True
    assert "Bubi stopped" in rendered
    assert "Bubi checking" not in rendered


def test_sheep_checks_blocked_and_worker_counts(ctx: Ctx, monkeypatch: pytest.MonkeyPatch) -> None:
    fake_status = StatusView(
        warnings=[],
        notes=[],
        auto_approvals={"count": 0, "recent": []},
        sheep=[
            StatusSheep(
                sheep="w1", task="T-43", title="Run checks", role="worker", profile="neon", runtime="agy",
                state="waiting_review", alive=True, age="5m", quiet="10s", nudges=0,
                agent="python-backend-dev", effort=None, agent_label="python-backend-dev",
            ),
            StatusSheep(
                sheep="r1", task="T-2", title="Review auth", role="reviewer", profile=None, runtime="claude",
                state="blocked: trust prompt", alive=True, age="3m", quiet="200s", nudges=1,
                agent="reviewer-codex", effort=None, agent_label="reviewer-codex",
            ),
        ],
        tasks=[
            StatusTask(
                id="T-43", project="api", title="Run checks", status="in_review",
                agent="python-backend-dev", profile="neon", review_profile=None, runtime="agy",
                effort=None, review_effort=None,
                agent_label="python-backend-dev (neon)", usage={"total_tokens": None, "unknown_runs": 0},
                depends_on=[], reviewer=False,
                checks={"step": 3, "total": 6, "command": "uv run pytest", "finished": False},
            ),
            StatusTask(
                id="T-3", project="api", title="Waiting", status="in_review",
                agent="backend", profile=None, review_profile=None, runtime="codex",
                effort=None, review_effort=None,
                agent_label="backend (codex)", usage={"total_tokens": None, "unknown_runs": 0},
                depends_on=["T-43"], reviewer=True, checks=None,
            ),
        ],
        counts={"in_review": 2},
        inbox=[],
        bubi_last_pass="5s ago",
    )
    monkeypatch.setattr(ReportService, "status", staticmethod(lambda _ctx: fake_status))
    snapshot = load_snapshot(ctx)
    assert snapshot.bubi.checking == ["T-43 3/6"]
    assert "Bubi checking T-43 3/6" in render_header(snapshot, 44).plain

    sheep_plain = render_sheep_section(snapshot, 44).plain
    assert "1 / 4 · 🔍 1" in sheep_plain
    assert "neon" in sheep_plain
    assert "claude" in sheep_plain
    assert "◐ checks 3/6" in sheep_plain
    assert "uv run pytest" in sheep_plain
    assert "! blocked: trust prompt" in sheep_plain

    waiting_plain = render_waiting_tasks(snapshot, 50).plain
    assert "T-3 · api waiting for reviewer · after T-43" in waiting_plain


@pytest.mark.parametrize(("agent", "short"), [
    ("typescript-frontend-dev", "ts-frontend"),
    ("python-backend-dev", "py-backend"),
    ("javascript-tools-dev", "js-tools"),
    ("reviewer-codex", "reviewer-cx"),
])
def test_short_agent_abbreviations(agent: str, short: str) -> None:
    assert short_agent(agent) == short


def test_collect_unpushed_detects_local_ahead_commits(tmp_path: Path) -> None:
    remote = tmp_path / "remote.git"
    subprocess.run(["git", "init", "--bare", "-q", str(remote)], check=True)
    repo = tmp_path / "app"
    subprocess.run(["git", "clone", "-q", str(remote), str(repo)], check=True)
    (repo / "README.md").write_text("hi\n")
    subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-qm", "init"], check=True)
    subprocess.run(["git", "-C", str(repo), "push", "-q", "-u", "origin", "HEAD"], check=True)
    assert collect_unpushed([("app", repo)]) == []

    (repo / "README.md").write_text("changed\n")
    subprocess.run(["git", "-C", str(repo), "commit", "-qam", "local commit"], check=True)
    assert collect_unpushed([("app", repo)]) == [
        UnpushedItem(project="app", branch="main", ahead="↑1"),
    ]


@pytest.mark.parametrize(("columns", "expected"), [(60, 30), (100, 36), (160, 40), (240, 50)])
def test_panel_width_bounds(columns: int, expected: int) -> None:
    assert tmux.panel_width(columns) == expected


def test_open_and_fit_sidebar_pane_commands(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[str, ...]] = []

    def fake_tmux(*args: str, check: bool = True, input: str | None = None) -> str:
        del check, input
        calls.append(args)
        if args[0] == "display-message" and "#{window_width} #{pane_width}" in args:
            return "160 55"
        if args[0] == "display-message":
            return "160"
        if args[0] == "split-window":
            return "%9"
        return ""

    monkeypatch.setattr(tmux, "tmux", fake_tmux)
    pane = tmux.open_sidebar_pane("=coban-test:=coban", tmp_path, "coban sidebar")
    assert pane == "%9"
    assert ("split-window", "-h", "-d", "-P", "-F", "#{pane_id}",
            "-l", "40", "-c", str(tmp_path), "-t", "=coban-test:=coban", "coban sidebar") in calls
    assert ("select-pane", "-t", "%9", "-T", "flock") in calls
    assert ("set-option", "-t", "%9", "status", "off") in calls

    tmux.fit_sidebar_pane("%9")
    assert ("resize-pane", "-t", "%9", "-x", "40") in calls


def test_cli_sidebar_invokes_run_sidebar(ctx: Ctx, monkeypatch: pytest.MonkeyPatch) -> None:
    called: list[Path] = []
    monkeypatch.setattr("coban.sidebar.run_sidebar", lambda ws: called.append(ws.root))
    result = CliRunner().invoke(cli_app, ["sidebar"])
    assert result.exit_code == 0, result.output
    assert called == [ctx.ws.root]


def test_render_limits_and_week_usage_helpers() -> None:
    snapshot = SidebarSnapshot(
        bubi=BubiStatus(last_pass="1s ago", stopped=False),
        coban_unreachable=False,
        open_asks=[],
        answered_asks=[],
        other_needs=[],
        waiting_tasks=[],
        unpushed=[],
        sheep=[],
        workers_running=0,
        reviewers_running=0,
        max_parallel=4,
        runtime_usage=[
            RuntimeUsage(
                label="Claude",
                windows=[LimitWindow(label="5h", used_percent=88.0, resets_at=time.time() + 3600)],
                context=ContextUsage(used_percent=62.0, tokens=1_500_000),
            )
        ],
        week_usage=[
            ProjectUsageRow(name="Çoban", in_out=100_000, cache_read=200_000, cache_write=50_000),
            ProjectUsageRow(name="api", in_out=500_000, cache_read=1_000_000, cache_write=100_000),
        ],
        owner_asks_enabled=False,
        panel_usage_enabled=True,
        panel_bell=True,
        clock="12:00",
    )
    limits = render_limits_section(snapshot, 46)
    assert limits is not None and "Claude" in limits.plain and "1.5M tokens" in limits.plain
    wide_usage = render_week_usage_section(snapshot, 48)
    assert wide_usage is not None and "in/out" in wide_usage.plain and "1.6M" in wide_usage.plain
    narrow_usage = render_week_usage_section(snapshot, 36)
    assert narrow_usage is not None and "project" in narrow_usage.plain and "total" in narrow_usage.plain
