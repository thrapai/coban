"""Interactive Textual sidebar with You and Flock tabs."""

from __future__ import annotations

import logging
import os
import time
from collections.abc import Callable
from typing import Literal

from rich.text import Text
from textual import events, work
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.message import Message
from textual.timer import Timer
from textual.widget import Widget
from textual.widgets import Button, ContentSwitcher, Static

from coban import tmux
from coban.core.asks.models import OwnerAsk
from coban.core.asks.service import AskService
from coban.core.context import Ctx
from coban.sidebar.data import (
    STYLE_GREEN,
    STYLE_RED,
    SidebarSnapshot,
    load_snapshot,
    render_ask_line,
    render_header,
    render_limits_section,
    render_need_line,
    render_section_header,
    render_sheep_section,
    render_unpushed,
    render_waiting_tasks,
    render_week_usage_section,
)
from coban.sidebar.detail import AskDetailScreen
from coban.sidebar.usage import UsageProviderRegistry, default_usage_registry
from coban.workspace import CONFIG_FILE, Workspace

logger = logging.getLogger(__name__)

TabName = Literal["you", "flock"]
REFRESH_INTERVAL_SECONDS = 2.0
MAX_RETRY_BACKOFF_SECONDS = 30.0


def _format_snapshot_age(elapsed_seconds: float) -> str:
    total_seconds = max(0, int(elapsed_seconds))
    if total_seconds < 60:
        return f"{total_seconds} sec ago"
    if total_seconds < 3600:
        return f"{total_seconds // 60} min ago"
    hours, rem_seconds = divmod(total_seconds, 3600)
    minutes = rem_seconds // 60
    return f"{hours}h {minutes}m ago" if minutes else f"{hours}h ago"


class AskRow(Widget, can_focus=True):
    """One clickable and keyboard-focusable owner ask row."""

    DEFAULT_CSS = """
    AskRow {
        height: 1;
        width: 100%;
        padding: 0;
    }

    AskRow:hover {
        background: $boost;
    }

    AskRow:focus {
        background: $accent 30%;
        text-style: bold;
    }
    """

    class Selected(Message):
        """Posted when the owner clicks or presses Enter on an ask row."""

        def __init__(self, ask: OwnerAsk) -> None:
            super().__init__()
            self.ask = ask

    def __init__(self, ask: OwnerAsk, width: int, *, is_new: bool = False) -> None:
        """Bind the row to one owner ask and its current display width."""
        super().__init__(id=f"ask-row-{ask.id}")
        self.ask = ask
        self._width = width
        self._is_new = is_new

    def update_ask(self, ask: OwnerAsk, width: int, *, is_new: bool) -> None:
        """Update row data in place without recreating the widget."""
        self.ask = ask
        self._width = width
        self._is_new = is_new
        self.refresh()

    def render(self) -> Text:
        """Render the single-line ask summary."""
        return render_ask_line(self.ask, max(self._width, 16), is_new=self._is_new)

    def on_click(self) -> None:
        """Open the ask detail view when clicked."""
        self.focus()
        self.post_message(self.Selected(self.ask))

    def on_key(self, event: events.Key) -> None:
        """Open the ask on Enter."""
        if event.key == "enter":
            event.stop()
            self.post_message(self.Selected(self.ask))


class SidebarApp(App[None]):
    """Interactive two-tab Textual sidebar for Çoban's tmux side pane."""

    CSS = """
    Screen {
        layout: vertical;
        padding: 0;
    }

    #sidebar-header {
        height: auto;
        padding: 0 1;
    }

    #unreachable-warning {
        height: auto;
        padding: 0 1;
        color: $error;
        text-style: bold;
        display: none;
    }

    #tab-bar {
        height: 1;
        width: 100%;
        padding: 0;
        margin-top: 0;
        background: $panel;
    }

    .tab-btn {
        width: 1fr;
        min-width: 0;
        height: 1;
        border: none;
        padding: 0;
        background: $panel;
        color: $text-muted;
        text-style: none;
    }

    .tab-btn:hover {
        background: $boost;
        color: $text;
    }

    .tab-btn.-active {
        background: $primary 30%;
        color: $text;
        text-style: bold;
    }

    #tab-you.-has-needs {
        color: $error;
    }

    #tab-you.-active.-has-needs {
        color: $text;
    }

    #tab-you.-flash {
        background: $error;
        color: $text;
        text-style: bold;
    }

    #tab-content {
        height: 1fr;
        width: 100%;
    }

    .tab-pane {
        height: 1fr;
        width: 100%;
        padding: 0 1;
        scrollbar-size: 1 1;
    }

    .section {
        height: auto;
        margin-top: 1;
    }

    #needs-header {
        margin-top: 1;
        height: auto;
    }

    #asks-list {
        height: auto;
    }

    #other-needs {
        height: auto;
    }

    #limits-section {
        display: none;
    }

    #usage-section {
        display: none;
    }
    """

    BINDINGS = [
        Binding("1", "select_tab('you')", "You", show=False),
        Binding("2", "select_tab('flock')", "Flock", show=False),
        Binding("tab", "toggle_tab", "Switch tab", show=False, priority=True),
        Binding("up", "nav_up", "Up", show=False),
        Binding("down", "nav_down", "Down", show=False),
        Binding("k", "nav_up", "Up", show=False),
        Binding("j", "nav_down", "Down", show=False),
        Binding("pageup", "page_up", "Page up", show=False),
        Binding("pagedown", "page_down", "Page down", show=False),
        Binding("q", "quit", "Quit", show=False),
    ]

    def __init__(
        self,
        workspace: Workspace | None = None,
        *,
        registry: UsageProviderRegistry | None = None,
        refresh_interval: float = REFRESH_INTERVAL_SECONDS,
        manage_tmux_pane: bool = True,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        """Configure workspace data sources, usage providers and refresh cadence."""
        super().__init__()
        self._workspace = workspace
        self._ctx: Ctx | None = None
        self._config_mtime: float | None = None
        self._usage_registry = registry if registry is not None else default_usage_registry()
        self._refresh_interval = refresh_interval
        self._manage_tmux_pane = manage_tmux_pane
        self._clock = clock

        self._active_tab: TabName = "you"
        self._snapshot: SidebarSnapshot | None = None
        self._last_snapshot_at: float | None = None
        self._consecutive_failures = 0
        self._refresh_failed = False
        self._refresh_timer: Timer | None = None
        self._seen_ask_ids: set[str] | None = None
        self._unseen_ask_ids: set[str] = set()
        self._flash_ticks = 0
        self._flash_timer: Timer | None = None
        self._rendered_ask_ids: list[str] = []
        self._last_render_width = 46
        self.bell_count = 0

    def _get_ctx(self) -> Ctx:
        if self._ctx is None:
            ws = self._workspace if self._workspace is not None else Workspace.find()
            self._workspace = ws
            self._ctx = Ctx(ws, sync_markdown=False)
            self._config_mtime = self._read_config_mtime(ws)
        else:
            mtime = self._read_config_mtime(self._ctx.ws)
            if mtime != self._config_mtime:
                self._ctx.ws.reload()
                self._config_mtime = mtime
        return self._ctx

    @staticmethod
    def _read_config_mtime(ws: Workspace) -> float | None:
        try:
            return (ws.root / CONFIG_FILE).stat().st_mtime
        except OSError:
            return None

    def _open_worker_ctx(self) -> Ctx:
        ws = Workspace(self._workspace.root) if self._workspace is not None else Workspace.find()
        return Ctx(ws, sync_markdown=False)

    def _load_data(self) -> SidebarSnapshot:
        return load_snapshot(self._get_ctx(), self._usage_registry)

    def _answer_ask(self, ask_id: str, answers: list[str], note: str | None) -> OwnerAsk:
        return AskService.answer(self._get_ctx(), ask_id, answers, note)

    @property
    def active_tab(self) -> TabName:
        """Return the currently visible tab name."""
        return self._active_tab

    def _content_width(self) -> int:
        # Account for 1-cell horizontal padding on each side and optional 1-cell scrollbar.
        raw = self.size.width if self.size.width > 0 else 46
        return max(raw - 3, 20)

    def _header_width(self) -> int:
        raw = self.size.width if self.size.width > 0 else 46
        return max(raw - 2, 20)

    def compose(self) -> ComposeResult:
        """Assemble the fixed header, tab bar and independently scrollable tab panes."""
        yield Static("", id="sidebar-header")
        yield Static("⚠ Çoban not reachable", id="unreachable-warning")
        with Horizontal(id="tab-bar"):
            yield Button(
                "🙋 You (0)",
                id="tab-you",
                compact=True,
                flat=True,
                classes="tab-btn -active",
            )
            yield Button(
                "🐑 Flock (0/0)",
                id="tab-flock",
                compact=True,
                flat=True,
                classes="tab-btn",
            )
        with ContentSwitcher(id="tab-content", initial="pane-you"):
            with VerticalScroll(id="pane-you", classes="tab-pane"):
                yield Static("", id="needs-header")
                yield Vertical(id="asks-list")
                yield Static("", id="other-needs")
                yield Static("", id="waiting-section", classes="section")
                yield Static("", id="unpushed-section", classes="section")
            with VerticalScroll(id="pane-flock", classes="tab-pane"):
                yield Static("", id="sheep-section", classes="section")
                yield Static("", id="limits-section", classes="section")
                yield Static("", id="usage-section", classes="section")

    def _fit_tmux_pane(self) -> None:
        if not (self._manage_tmux_pane and not self.is_headless):
            return
        try:
            tmux.fit_sidebar_pane()
        except Exception as exc:
            logger.debug("Fitting sidebar tmux pane failed: %s", exc)

    def on_mount(self) -> None:
        """Load the initial snapshot and start periodic background refreshes."""
        self._fit_tmux_pane()
        self.refresh_now()

    def on_unmount(self) -> None:
        """Stop timers and close the main-thread SQLite connection on exit."""
        if self._refresh_timer is not None:
            self._refresh_timer.stop()
            self._refresh_timer = None
        if self._flash_timer is not None:
            self._flash_timer.stop()
            self._flash_timer = None
        if self._ctx is not None:
            self._ctx.store.db.close()
            self._ctx = None

    def on_resize(self, _event: events.Resize) -> None:
        """Refit the tmux pane if resized externally and reflow rendered text."""
        self._fit_tmux_pane()
        if self._snapshot is not None:
            try:
                self._render_snapshot(self._snapshot)
            except Exception as exc:
                logger.debug("Sidebar resize render failed: %s", exc)

    def _next_refresh_delay(self) -> float:
        if self._consecutive_failures <= 0:
            return self._refresh_interval
        backoff = self._refresh_interval * (2 ** (self._consecutive_failures - 1))
        cap = max(self._refresh_interval, MAX_RETRY_BACKOFF_SECONDS)
        return min(backoff, cap)

    def _schedule_next_refresh(self) -> None:
        if self._refresh_interval <= 0 or not self.is_running:
            return
        if self._refresh_timer is not None:
            self._refresh_timer.stop()
            self._refresh_timer = None
        delay = self._next_refresh_delay()
        self._refresh_timer = self.set_timer(delay, self._poll_refresh)

    def _refresh_error_message(self) -> str:
        if self._last_snapshot_at is None:
            return "⚠ coban status unavailable"
        age = _format_snapshot_age(self._clock() - self._last_snapshot_at)
        return f"⚠ coban status unavailable · showing data from {age}"

    def _show_refresh_error(self) -> None:
        warning = self.query_one("#unreachable-warning", Static)
        warning.update(self._refresh_error_message())
        warning.styles.display = "block"

    def _record_refresh_failure(self) -> None:
        self._consecutive_failures += 1
        self._refresh_failed = True
        self._show_refresh_error()

    def refresh_now(self) -> None:
        """Synchronously load and apply a fresh snapshot."""
        try:
            snapshot = self._load_data()
            self._apply_snapshot(snapshot)
        except Exception as exc:
            logger.debug("Sidebar refresh failed: %s", exc)
            try:
                self._record_refresh_failure()
            except Exception as ui_exc:
                logger.debug("Showing sidebar refresh error failed: %s", ui_exc)
        finally:
            self._schedule_next_refresh()

    def _poll_refresh(self) -> None:
        self._refresh_timer = None
        try:
            self._fit_tmux_pane()
            self._fetch_in_background()
        except Exception as exc:
            logger.debug("Scheduling background sidebar refresh failed: %s", exc)
            try:
                self._record_refresh_failure()
            except Exception as ui_exc:
                logger.debug("Showing sidebar refresh error failed: %s", ui_exc)
            self._schedule_next_refresh()

    @work(thread=True, exclusive=True)
    def _fetch_in_background(self) -> None:
        worker_ctx: Ctx | None = None
        snapshot: SidebarSnapshot | None = None
        failed = False
        try:
            worker_ctx = self._open_worker_ctx()
            snapshot = load_snapshot(worker_ctx, self._usage_registry)
        except Exception as exc:
            failed = True
            logger.debug("Background sidebar refresh failed: %s", exc)
        finally:
            if worker_ctx is not None:
                try:
                    worker_ctx.store.db.close()
                except Exception as exc:
                    logger.debug("Closing sidebar worker DB failed: %s", exc)
        if not self.is_running:
            return
        try:
            if failed or snapshot is None:
                self.call_from_thread(self._on_background_refresh_failed)
            else:
                self.call_from_thread(self._on_background_refresh_succeeded, snapshot)
        except Exception as exc:
            logger.debug("Delivering sidebar refresh result failed: %s", exc)

    def _on_background_refresh_succeeded(self, snapshot: SidebarSnapshot) -> None:
        try:
            self._apply_snapshot(snapshot)
        except Exception as exc:
            logger.debug("Applying sidebar snapshot failed: %s", exc)
            try:
                self._record_refresh_failure()
            except Exception as ui_exc:
                logger.debug("Showing sidebar refresh error failed: %s", ui_exc)
        finally:
            self._schedule_next_refresh()

    def _on_background_refresh_failed(self) -> None:
        try:
            self._record_refresh_failure()
        except Exception as exc:
            logger.debug("Recording sidebar refresh failure failed: %s", exc)
        finally:
            self._schedule_next_refresh()

    def _ring_bell(self) -> None:
        self.bell_count += 1
        self.bell()

    def _start_flash(self) -> None:
        if self._flash_timer is not None:
            self._flash_timer.stop()
        self._flash_ticks = 6
        tab = self.query_one("#tab-you", Button)
        tab.add_class("-flash")
        self._flash_timer = self.set_interval(0.35, self._step_flash)

    def _step_flash(self) -> None:
        tab = self.query_one("#tab-you", Button)
        self._flash_ticks -= 1
        if self._flash_ticks <= 0:
            tab.remove_class("-flash")
            if self._flash_timer is not None:
                self._flash_timer.stop()
                self._flash_timer = None
            return
        tab.toggle_class("-flash")

    def _handle_ask_alerts(self, snapshot: SidebarSnapshot) -> None:
        open_ids = {ask.id for ask in snapshot.open_asks}
        if self._seen_ask_ids is None:
            self._seen_ask_ids = set(open_ids)
            return
        new_ids = open_ids - self._seen_ask_ids
        self._seen_ask_ids |= open_ids
        self._unseen_ask_ids &= open_ids
        if new_ids:
            self._unseen_ask_ids |= new_ids
            self._start_flash()
            if snapshot.panel_bell:
                self._ring_bell()

    def _apply_snapshot(self, snapshot: SidebarSnapshot) -> None:
        previous_failed = self._refresh_failed
        self._refresh_failed = False
        try:
            self._render_snapshot(snapshot)
        except Exception:
            self._refresh_failed = previous_failed
            raise
        self._consecutive_failures = 0
        self._last_snapshot_at = self._clock()

    def _render_snapshot(self, snapshot: SidebarSnapshot) -> None:
        self._handle_ask_alerts(snapshot)
        self._snapshot = snapshot
        header_w = self._header_width()
        width = self._content_width()
        self._last_render_width = width

        pane_you = self.query_one("#pane-you", VerticalScroll)
        pane_flock = self.query_one("#pane-flock", VerticalScroll)
        saved_you_scroll = pane_you.scroll_y
        saved_flock_scroll = pane_flock.scroll_y
        selected_ask_id = self.focused.ask.id if isinstance(self.focused, AskRow) else None

        self.query_one("#sidebar-header", Static).update(render_header(snapshot, header_w))
        warning = self.query_one("#unreachable-warning", Static)
        if self._refresh_failed:
            warning.update(self._refresh_error_message())
            warning.styles.display = "block"
        elif snapshot.coban_unreachable:
            warning.update("⚠ Çoban not reachable")
            warning.styles.display = "block"
        else:
            warning.update("")
            warning.styles.display = "none"

        tab_you = self.query_one("#tab-you", Button)
        tab_flock = self.query_one("#tab-flock", Button)
        tab_you.label = f"🙋 You ({snapshot.you_count})"
        tab_you.set_class(snapshot.you_count > 0, "-has-needs")
        limit = snapshot.max_parallel or "?"
        tab_flock.label = f"🐑 Flock ({snapshot.workers_running}/{limit})"

        needs_count = Text(str(snapshot.you_count), style=f"bold {STYLE_RED}") if snapshot.you_count else None
        self.query_one("#needs-header", Static).update(
            render_section_header("🙋", "I need your input", needs_count, width)
        )

        visible_asks = [*snapshot.open_asks, *snapshot.answered_asks]
        self._sync_ask_rows(visible_asks, width, selected_ask_id)

        other_needs = self.query_one("#other-needs", Static)
        if snapshot.other_needs:
            lines = Text()
            for index, item in enumerate(snapshot.other_needs):
                if index:
                    lines.append("\n")
                lines.append_text(render_need_line(item, width))
            other_needs.update(lines)
            other_needs.styles.display = "block"
        elif not visible_asks:
            other_needs.update(Text("  nothing right now ✨", style=STYLE_GREEN))
            other_needs.styles.display = "block"
        else:
            other_needs.update("")
            other_needs.styles.display = "none"

        self.query_one("#waiting-section", Static).update(render_waiting_tasks(snapshot, width))
        self.query_one("#unpushed-section", Static).update(render_unpushed(snapshot, width))
        self.query_one("#sheep-section", Static).update(render_sheep_section(snapshot, width))

        limits_widget = self.query_one("#limits-section", Static)
        limits = render_limits_section(snapshot, width)
        if limits is not None:
            limits_widget.update(limits)
            limits_widget.styles.display = "block"
        else:
            limits_widget.styles.display = "none"

        usage_widget = self.query_one("#usage-section", Static)
        week_usage = render_week_usage_section(snapshot, width)
        if week_usage is not None:
            usage_widget.update(week_usage)
            usage_widget.styles.display = "block"
        else:
            usage_widget.styles.display = "none"

        pane_you.scroll_y = saved_you_scroll
        pane_flock.scroll_y = saved_flock_scroll

    def _sync_ask_rows(self, asks: list[OwnerAsk], width: int, selected_ask_id: str | None) -> None:
        container = self.query_one("#asks-list", Vertical)
        existing = {row.ask.id: row for row in container.query(AskRow)}
        wanted_ids = {ask.id for ask in asks}

        for ask_id, row in existing.items():
            if ask_id not in wanted_ids:
                row.remove()

        ordered_rows: list[AskRow] = []
        for index, ask in enumerate(asks):
            is_new = ask.id in self._unseen_ask_ids
            if ask.id in existing:
                row = existing[ask.id]
                row.update_ask(ask, width, is_new=is_new)
                if index < len(container.children) and container.children[index] is not row:
                    container.move_child(row, before=index)
            else:
                row = AskRow(ask, width, is_new=is_new)
                if index < len(container.children):
                    container.mount(row, before=index)
                else:
                    container.mount(row)
            ordered_rows.append(row)

        self._rendered_ask_ids = [ask.id for ask in asks]
        if selected_ask_id is not None:
            for row in ordered_rows:
                if row.ask.id == selected_ask_id:
                    row.focus()
                    break

    def action_select_tab(self, tab: TabName) -> None:
        """Switch to the requested tab ('you' or 'flock')."""
        self._active_tab = tab
        self.query_one("#tab-content", ContentSwitcher).current = f"pane-{tab}"
        self.query_one("#tab-you", Button).set_class(tab == "you", "-active")
        self.query_one("#tab-flock", Button).set_class(tab == "flock", "-active")
        if tab == "you":
            self.query_one("#tab-you", Button).remove_class("-flash")

    def action_toggle_tab(self) -> None:
        """Toggle between the You and Flock tabs."""
        self.action_select_tab("flock" if self._active_tab == "you" else "you")

    def _active_scroll(self) -> VerticalScroll:
        return self.query_one(f"#pane-{self._active_tab}", VerticalScroll)

    def _move_ask_focus(self, delta: int) -> bool:
        if self._active_tab != "you":
            return False
        rows = list(self.query("#asks-list AskRow"))
        if not rows:
            return False
        if isinstance(self.focused, AskRow) and self.focused in rows:
            index = rows.index(self.focused)
            target = index + delta
            if 0 <= target < len(rows):
                rows[target].focus()
                return True
            return False
        if delta > 0 and self._active_scroll().scroll_y == 0:
            rows[0].focus()
            return True
        return False

    def action_nav_down(self) -> None:
        """Move down through ask rows or scroll the active tab down."""
        if not self._move_ask_focus(1):
            self._active_scroll().scroll_down(animate=False)

    def action_nav_up(self) -> None:
        """Move up through ask rows or scroll the active tab up."""
        if not self._move_ask_focus(-1):
            self._active_scroll().scroll_up(animate=False)

    def action_page_up(self) -> None:
        """Scroll the active tab up by one page."""
        self._active_scroll().scroll_page_up(animate=False)

    def action_page_down(self) -> None:
        """Scroll the active tab down by one page."""
        self._active_scroll().scroll_page_down(animate=False)

    def check_action(self, action: str, parameters: tuple[object, ...]) -> bool | None:
        """Disable main-pane bindings while the ask detail modal is open."""
        del parameters
        if len(self.screen_stack) > 1 and action in {
            "select_tab", "toggle_tab", "nav_up", "nav_down", "page_up", "page_down", "quit",
        }:
            return False
        return True

    def on_button_pressed(self, event: Button.Pressed) -> None:
        """Switch tabs when the user clicks either tab button."""
        if event.button.id == "tab-you":
            self.action_select_tab("you")
        elif event.button.id == "tab-flock":
            self.action_select_tab("flock")

    def on_ask_row_selected(self, event: AskRow.Selected) -> None:
        """Open the scrollable detail view for the chosen owner ask."""
        ask = event.ask
        self._unseen_ask_ids.discard(ask.id)

        def _after_detail(result: OwnerAsk | None) -> None:
            if result is not None:
                self.notify(f"Answered {result.id} — waiting on Çoban", timeout=3)
            self.refresh_now()

        self.push_screen(AskDetailScreen(ask, self._answer_ask), _after_detail)


def run_sidebar(
    workspace: Workspace | None = None,
    *,
    registry: UsageProviderRegistry | None = None,
) -> None:
    """Launch the interactive Textual sidebar in the current terminal."""
    app = SidebarApp(
        workspace=workspace,
        registry=registry,
        manage_tmux_pane=bool(os.environ.get("TMUX_PANE")),
    )
    app.run()
