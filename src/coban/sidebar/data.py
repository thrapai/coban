"""Collect flock, ask, git and usage snapshots and render sidebar sections."""

from __future__ import annotations

import re
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path

from rich.cells import cell_len
from rich.text import Text

from coban.core.asks.models import OwnerAsk
from coban.core.asks.service import AskService
from coban.core.context import Ctx
from coban.core.handoff.service import HandoffService
from coban.core.inbox.service import InboxService
from coban.core.profiles.service import ProfileService
from coban.core.report.models import StatusTask, StatusView
from coban.core.report.service import ReportService
from coban.core.usage.service import UsageService
from coban.sidebar.usage import RuntimeUsage, UsageProviderRegistry, default_usage_registry
from coban.store import tid

# Colour styles aligned with the existing panel palette.
STYLE_DIM = "bright_black"
STYLE_CYAN = "cyan"
STYLE_YELLOW = "yellow"
STYLE_GREEN = "green"
STYLE_RED = "red"
STYLE_MAGENTA = "magenta"
STYLE_BLUE = "blue"

# task status -> (symbol, style, words)
TASK_STATUS: dict[str, tuple[str, str, str]] = {
    "running": ("●", STYLE_GREEN, "working"),
    "changes": ("↺", STYLE_MAGENTA, "fixing review"),
    "approved": ("✓", STYLE_CYAN, "ready to merge"),
    "blocked": ("■", STYLE_RED, "blocked"),
    "failed": ("✗", STYLE_RED, "failed"),
    "todo": ("○", STYLE_BLUE, "queued"),
}

# sheep state -> (symbol, words, style)
SHEEP_STATE: dict[str, tuple[str, str, str]] = {
    "idle": ("●", "working", STYLE_GREEN),
    "working": ("●", "working", STYLE_GREEN),
    "waiting_review": ("◐", "waiting for reviewer", STYLE_YELLOW),
    "checks": ("◐", "running checks", STYLE_CYAN),
    "in_review": ("◐", "in review", STYLE_YELLOW),
    "asking": ("?", "asking you", STYLE_RED),
    "waiting": ("!", "stuck on a prompt", STYLE_RED),
    "done": ("✓", "done", STYLE_DIM),
}

ROLE_ICON: dict[str, str] = {"worker": "🔨", "reviewer": "🔍"}

# ask kind -> (badge, style)
ASK_STYLE: dict[str, tuple[str, str]] = {
    "test": ("test", STYLE_MAGENTA),
    "decide": ("decide", STYLE_YELLOW),
    "approve": ("ok?", STYLE_CYAN),
    "merge": ("merge", STYLE_CYAN),
}

_AGE_RE = re.compile(r"^(?:(\d+)h)?(\d+)([smhd])$")
_SIMPLE_AGE_RE = re.compile(r"^(\d+)([smhd])$")


@dataclass(frozen=True)
class BubiStatus:
    """Watchdog heartbeat and active background check summary."""

    last_pass: str
    stopped: bool
    checking: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class NeedItem:
    """Non-ask item that needs attention (sheep question, approved/blocked/failed task)."""

    badge: str
    style: str
    text: str
    age: str = ""


@dataclass(frozen=True)
class SheepItem:
    """One active sheep entry formatted for the Flock tab."""

    task: str
    project: str
    role: str
    agent: str
    runtime: str
    symbol: str
    words: str
    state_style: str
    age: str
    quiet: str
    quiet_alert: bool
    detail: str
    hide_timing: bool
    profile: str | None = None


@dataclass(frozen=True)
class WaitingTaskItem:
    """One non-active waiting task shown on the You tab."""

    task_id: str
    project: str
    symbol: str
    words: str
    style: str
    after: list[str]
    title: str


@dataclass(frozen=True)
class UnpushedItem:
    """A registered project with local commits ahead of its upstream branch."""

    project: str
    branch: str
    ahead: str


@dataclass(frozen=True)
class ProjectUsageRow:
    """Seven-day token totals for one project or Çoban's own chat."""

    name: str
    in_out: int
    cache_read: int
    cache_write: int

    @property
    def total(self) -> int:
        """Sum of all token categories."""
        return self.in_out + self.cache_read + self.cache_write


@dataclass(frozen=True)
class SidebarSnapshot:
    """Complete immutable snapshot rendered by one tick of the sidebar."""

    bubi: BubiStatus
    coban_unreachable: bool
    open_asks: list[OwnerAsk]
    answered_asks: list[OwnerAsk]
    other_needs: list[NeedItem]
    waiting_tasks: list[WaitingTaskItem]
    unpushed: list[UnpushedItem]
    sheep: list[SheepItem]
    workers_running: int
    reviewers_running: int
    max_parallel: int
    runtime_usage: list[RuntimeUsage]
    week_usage: list[ProjectUsageRow]
    owner_asks_enabled: bool
    panel_usage_enabled: bool
    panel_bell: bool
    clock: str
    handoff: str = ""

    @property
    def you_count(self) -> int:
        """Count of open items requiring owner attention."""
        return len(self.open_asks) + len(self.other_needs)


def short_agent(agent: str) -> str:
    """Shorten language and runtime names for narrow panes."""
    names = {"typescript": "ts", "python": "py", "javascript": "js", "codex": "cx"}
    return "-".join(names.get(part, part) for part in agent.split("-") if part != "dev")


def parse_age_seconds(text: str) -> int:
    """Parse compact age strings like '15s', '3m', '1h05m', '2d' into seconds."""
    cleaned = (text or "").strip().removesuffix(" ago")
    if m := _SIMPLE_AGE_RE.match(cleaned):
        return int(m.group(1)) * {"s": 1, "m": 60, "h": 3600, "d": 86400}[m.group(2)]
    if m := _AGE_RE.match(cleaned):
        hours = int(m.group(1) or 0) * 3600
        return hours + int(m.group(2)) * {"s": 1, "m": 60, "h": 3600, "d": 86400}[m.group(3)]
    return 0


def format_age(created: float | None, now: float | None = None) -> str:
    """Format elapsed age from an epoch timestamp as compact minutes/hours/days."""
    if not created:
        return ""
    current = time.time() if now is None else now
    minutes = max(0, int((current - created) // 60))
    if minutes < 60:
        return f"{minutes}m"
    if minutes < 1440:
        return f"{minutes // 60}h"
    return f"{minutes // 1440}d"


def format_kilo(tokens: int) -> str:
    """Format a token total compactly in k or M units."""
    if tokens >= 1_000_000:
        return f"{tokens / 1_000_000:.1f}M"
    return f"{tokens // 1000}k"


def format_reset(when: float | None, now: float | None = None) -> str:
    """Format a rate-limit reset timestamp as HH:MM (today) or weekday."""
    if not when:
        return ""
    current = time.time() if now is None else now
    left = when - current
    if left <= 0:
        return "now"
    stamp = time.localtime(when)
    return time.strftime("%H:%M" if left < 86400 else "%a", stamp)


def cut_cells(text: str, room: int) -> str:
    """Truncate text to at most `room` terminal cells, adding an ellipsis when shortened."""
    if room <= 0:
        return ""
    if cell_len(text) <= room:
        return text
    if room == 1:
        return "…"
    out: list[str] = []
    used = 0
    for ch in text:
        ch_width = cell_len(ch)
        if used + ch_width > room - 1:
            break
        out.append(ch)
        used += ch_width
    return "".join(out) + "…"


def pad_cells(text: str, room: int) -> str:
    """Right-pad text with spaces to reach `room` terminal cells."""
    return text + " " * max(room - cell_len(text), 0)


def _git_output(path: Path, *args: str) -> str:
    try:
        result = subprocess.run(
            ["git", "-C", str(path), *args],
            capture_output=True, text=True, timeout=3,
        )
        return result.stdout.strip()
    except (OSError, subprocess.TimeoutExpired):
        return ""


def collect_unpushed(projects: list[tuple[str, Path]]) -> list[UnpushedItem]:
    """Find registered projects whose current branch has commits not on its remote."""
    rows: list[UnpushedItem] = []
    for name, path in projects:
        if not path.exists():
            continue
        branch = _git_output(path, "branch", "--show-current")
        if not branch:
            continue
        remote = _git_output(path, "rev-parse", "--abbrev-ref", "@{u}") or (
            f"origin/{branch}" if _git_output(path, "rev-parse", "--verify", "--quiet", f"origin/{branch}") else ""
        )
        if remote:
            ahead = _git_output(path, "rev-list", "--count", f"{remote}..HEAD")
            if ahead and ahead != "0":
                rows.append(UnpushedItem(project=name, branch=branch, ahead=f"↑{ahead}"))
        elif branch not in ("master", "main"):
            ahead = _git_output(path, "rev-list", "--count", "origin/HEAD..HEAD") or "?"
            if ahead != "0":
                rows.append(UnpushedItem(project=name, branch=branch, ahead=f"↑{ahead} new"))
    return rows


def _ask_sort_key(ask: OwnerAsk) -> tuple[float, int]:
    try:
        num = int(ask.id.removeprefix("A-"))
    except ValueError:
        num = 0
    return (-ask.created_at, -num)


def _derive_review_states(status: StatusView) -> tuple[dict[str, str], dict[str, str], set[str]]:
    reviewed_tasks = {s.task for s in status.sheep if s.role == "reviewer" and s.alive}
    review_states: dict[str, str] = {}
    checking: dict[str, str] = {}
    for task in status.tasks:
        if task.status != "in_review":
            continue
        if task.id in reviewed_tasks:
            review_states[task.id] = "in_review"
            continue
        review_states[task.id] = "checks" if task.reviewer is False else "waiting_review"
        checks = task.checks
        if checks and not checks.get("finished"):
            review_states[task.id] = "checks"
            progress = f" {checks['step']}/{checks['total']}" if checks.get("step") else ""
            checking[task.id] = task.id + progress
    return review_states, checking, reviewed_tasks


def _build_sheep_items(
    status: StatusView,
    by_id: dict[str, StatusTask],
    review_states: dict[str, str],
    reviewed_tasks: set[str],
) -> tuple[list[SheepItem], set[str]]:
    items: list[SheepItem] = []
    busy: set[str] = set()
    for sheep in status.sheep:
        task = by_id.get(sheep.task)
        busy.add(sheep.task)
        state = sheep.state
        if state == "waiting_review":
            state = review_states.get(sheep.task, "done")
        elif state in ("working", "idle") and sheep.role == "reviewer" and sheep.alive:
            state = "in_review"
        blocked = state.startswith("blocked: ")
        if blocked:
            symbol, words, state_style = "!", state, STYLE_RED
        else:
            symbol, words, state_style = SHEEP_STATE.get(state, ("·", state.replace("_", " "), STYLE_DIM))

        checks = task.checks if task else None
        checks_running = sheep.state == "waiting_review" and bool(checks and not checks.get("finished"))
        show_progress = (
            checks_running
            and sheep.task not in reviewed_tasks
            and (task is None or not task.reviewer)
        )
        if show_progress and checks is not None:
            symbol, state_style = "◐", STYLE_CYAN
            if checks.get("step"):
                words = f"checks {checks['step']}/{checks['total']}"
            else:
                words = "starting checks"

        detail = (
            str(checks["command"])
            if checks_running and checks is not None and checks.get("command")
            else sheep.title
        )
        items.append(
            SheepItem(
                task=sheep.task,
                project=task.project if task else "",
                role=sheep.role,
                agent=sheep.agent,
                runtime=sheep.runtime,
                profile=sheep.profile,
                symbol=symbol,
                words=words,
                state_style=state_style,
                age=sheep.age,
                quiet=sheep.quiet,
                quiet_alert=parse_age_seconds(sheep.quiet) >= 180,
                detail=detail,
                hide_timing=blocked or show_progress or state == "checks",
            )
        )
    return items, busy


def _build_waiting_tasks(
    status: StatusView,
    by_id: dict[str, StatusTask],
    busy: set[str],
    review_states: dict[str, str],
) -> list[WaitingTaskItem]:
    items: list[WaitingTaskItem] = []
    for task in status.tasks:
        if task.status not in ("todo", "changes", "in_review") or task.id in busy:
            continue
        if task.id in review_states:
            symbol, words, style = SHEEP_STATE[review_states[task.id]]
        else:
            symbol, style, words = TASK_STATUS.get(task.status, ("·", STYLE_DIM, task.status))
        after = [
            dep
            for dep in task.depends_on
            if (dep_task := by_id.get(dep)) is not None and dep_task.status != "merged"
        ]
        items.append(
            WaitingTaskItem(
                task_id=task.id,
                project=task.project,
                symbol=symbol,
                words=words,
                style=style,
                after=after,
                title=task.title,
            )
        )
    return items


def _collect_week_usage(ctx: Ctx) -> list[ProjectUsageRow]:
    rows = UsageService.totals(ctx, by="project", since="7d")
    usage = [
        ProjectUsageRow(
            name=row.project or "Çoban",
            in_out=int(row.input_tokens or 0) + int(row.output_tokens or 0),
            cache_read=int(row.cache_read_tokens or 0),
            cache_write=int(row.cache_write_tokens or 0),
        )
        for row in rows
    ]
    return sorted(usage, key=lambda row: row.total, reverse=True)


def _active_runtimes(ctx: Ctx, status: StatusView) -> set[str]:
    runtimes = {profile.runtime for profile in ProfileService.list(ctx.cfg).values()}
    if not (ctx.cfg.profiles or "profiles" in ctx.cfg.model_fields_set):
        runtimes.update(agent.runtime for agent in ctx.ws.agents().values())
    runtimes.update(sheep.runtime for sheep in status.sheep)
    runtimes.add("claude")  # Çoban always runs on Claude Code.
    return runtimes


def load_snapshot(
    ctx: Ctx,
    registry: UsageProviderRegistry | None = None,
    *,
    now: float | None = None,
) -> SidebarSnapshot:
    """Read live flock status, asks, git state and usage directly through coban services."""
    ui = ctx.cfg.ui
    status = ReportService.status(ctx)
    by_id = {t.id: t for t in status.tasks}
    review_states, checking, reviewed_tasks = _derive_review_states(status)

    bubi_last = status.bubi_last_pass or "never"
    bubi_stopped = bubi_last in ("?", "never") or parse_age_seconds(bubi_last) >= 120
    bubi = BubiStatus(
        last_pass=bubi_last,
        stopped=bubi_stopped,
        checking=[] if bubi_stopped else list(checking.values()),
    )

    open_asks: list[OwnerAsk] = []
    answered_asks: list[OwnerAsk] = []
    if ui.owner_asks:
        all_asks = AskService.list_asks(ctx, all_=True)
        open_asks = sorted((a for a in all_asks if a.status == "open"), key=_ask_sort_key)
        answered_asks = sorted(
            (a for a in all_asks if a.status == "answered"),
            key=lambda a: (-(a.answered_at or a.updated_at), a.id),
        )

    other_needs: list[NeedItem] = []
    for item in InboxService.inbox(ctx.store, status="open", kind="ask"):
        first_line = " ".join((item.body or "").splitlines()).strip() or f"Q-{item.id}"
        prefix = f"{tid(item.task_id)} · " if item.task_id is not None else ""
        other_needs.append(NeedItem("sheep", STYLE_RED, prefix + first_line, format_age(item.created_at, now)))
    for task in status.tasks:
        if task.status == "approved":
            other_needs.append(NeedItem("merge", STYLE_CYAN, f"{task.id} · {task.project} approved"))
    for task in status.tasks:
        if task.status in ("blocked", "failed"):
            other_needs.append(NeedItem(task.status, STYLE_RED, f"{task.id} · {task.project}"))

    sheep_items, busy = _build_sheep_items(status, by_id, review_states, reviewed_tasks)
    waiting_tasks = _build_waiting_tasks(status, by_id, busy, review_states)
    project_paths = [(p.name, ctx.ws.project_path(p)) for p in ctx.cfg.projects]
    unpushed = collect_unpushed(project_paths)

    runtime_usage: list[RuntimeUsage] = []
    week_usage: list[ProjectUsageRow] = []
    if ui.panel_usage:
        provider_registry = registry if registry is not None else default_usage_registry()
        runtime_usage = provider_registry.read_all(ctx.ws.root, runtimes=_active_runtimes(ctx, status))
        week_usage = _collect_week_usage(ctx)

    workers_running = sum(s.role == "worker" for s in status.sheep)
    reviewers_running = sum(s.role == "reviewer" for s in status.sheep)
    stamp = time.localtime(now) if now is not None else time.localtime()

    return SidebarSnapshot(
        bubi=bubi,
        coban_unreachable="Çoban not reachable" in status.warnings,
        open_asks=open_asks,
        answered_asks=answered_asks,
        other_needs=other_needs,
        waiting_tasks=waiting_tasks,
        unpushed=unpushed,
        sheep=sheep_items,
        workers_running=workers_running,
        reviewers_running=reviewers_running,
        max_parallel=ctx.cfg.max_parallel,
        runtime_usage=runtime_usage,
        week_usage=week_usage,
        owner_asks_enabled=ui.owner_asks,
        panel_usage_enabled=ui.panel_usage,
        panel_bell=ui.panel_bell,
        clock=time.strftime("%H:%M", stamp),
        handoff=HandoffService.status(ctx) if ui.handoff else "",
    )


# ------------------------------------------------------------------ rendering helpers


def _spread_text(left: Text, right: Text, width: int) -> Text:
    gap = max(width - cell_len(left.plain) - cell_len(right.plain), 1)
    out = left.copy()
    out.append(" " * gap)
    out.append_text(right)
    return out


def render_section_header(icon: str, title: str, right: Text | None, width: int) -> Text:
    """Render an emoji section heading with an optional right-aligned count and dim rule."""
    head = Text(f"{icon} ")
    head.append(title, style="bold")
    line = _spread_text(head, right, width) if right and right.plain else head
    rule = Text("─" * max(width, 4), style=STYLE_DIM)
    out = Text()
    out.append_text(line)
    out.append("\n")
    out.append_text(rule)
    return out


def render_header(snapshot: SidebarSnapshot, width: int) -> Text:
    """Render the sheep-mark header and Bubi status inside a cyan rounded box."""
    inner = max(width - 2, 18)
    title_left = Text("─ ", style=STYLE_CYAN)
    title_left.append("Çoban", style="bold")
    title_left.append(" ", style=STYLE_CYAN)
    title_right = Text(f" {snapshot.clock} ─", style=STYLE_CYAN)
    fill_len = max(inner - cell_len(title_left.plain) - cell_len(title_right.plain), 1)

    top = Text("╭", style=STYLE_CYAN)
    top.append_text(title_left)
    top.append("─" * fill_len, style=STYLE_CYAN)
    top.append_text(title_right)
    top.append("╮", style=STYLE_CYAN)

    row1 = Text("  ,--.", style=STYLE_CYAN)

    row2 = Text(" ( ●● )~", style=STYLE_CYAN)
    tagline = cut_cells("the flock at a glance", max(inner - 10, 0))
    if tagline:
        row2.append(f"  {tagline}", style=STYLE_DIM)

    if snapshot.bubi.stopped:
        row3 = Text(" ", style=STYLE_RED)
        row3.append(cut_cells("🐕 Bubi stopped", inner - 1), style=STYLE_RED)
    elif snapshot.bubi.checking:
        activity = f"🐕 Bubi checking {', '.join(snapshot.bubi.checking)}"
        row3 = Text(" ", style=STYLE_CYAN)
        row3.append(cut_cells(activity, inner - 1), style=STYLE_CYAN)
    else:
        checked = f"🐕 Bubi checked {snapshot.bubi.last_pass}".replace("ago ago", "ago")
        if inner >= 30:
            row3 = Text("  `--´", style=STYLE_CYAN)
            row3.append("    ")
            row3.append(cut_cells(checked, max(inner - 10, 1)), style=STYLE_GREEN)
        else:
            row3 = Text(" ", style=STYLE_GREEN)
            row3.append(cut_cells(checked, inner - 1), style=STYLE_GREEN)

    def _frame(content: Text) -> Text:
        line = Text("│", style=STYLE_CYAN)
        truncated = content.copy()
        if cell_len(truncated.plain) > inner:
            truncated.truncate(inner, overflow="ellipsis")
        line.append_text(truncated)
        pad = max(inner - cell_len(truncated.plain), 0)
        if pad:
            line.append(" " * pad)
        line.append("│", style=STYLE_CYAN)
        return line

    bottom = Text(f"╰{'─' * inner}╯", style=STYLE_CYAN)
    out = Text()
    lines = [top, _frame(row1), _frame(row2), _frame(row3)]
    if snapshot.handoff:
        style = STYLE_RED if snapshot.handoff.startswith("failed") else STYLE_CYAN
        lines.append(_frame(Text(f" Handoff {snapshot.handoff}", style=style)))
    lines.append(bottom)
    for index, line in enumerate(lines):
        if index:
            out.append("\n")
        out.append_text(line)
    return out


def render_ask_line(
    ask: OwnerAsk,
    width: int,
    *,
    is_new: bool = False,
    now: float | None = None,
) -> Text:
    """Render one single-line owner ask row (kind badge, project, headline, age)."""
    if ask.status == "answered":
        left = Text("✓ ", style=STYLE_GREEN)
        badge = pad_cells("sent", 7)
        left.append(badge, style=f"bold {STYLE_GREEN}")
        summary = " · ".join(filter(None, (ask.project, ask.headline)))
        right = Text("waiting on Çoban", style=STYLE_DIM)
        room = max(width - cell_len(left.plain) - cell_len(right.plain) - 1, 4)
        left.append(cut_cells(summary, room), style=STYLE_DIM)
        return _spread_text(left, right, width)

    icon, colour = ASK_STYLE.get(ask.kind, ("ask", STYLE_YELLOW))
    left = Text()
    if is_new:
        left.append("● ", style=f"bold {STYLE_RED}")
    else:
        left.append("  ")
    badge_style = f"bold {STYLE_RED}" if is_new else f"bold {colour}"
    left.append(pad_cells(icon, 7), style=badge_style)
    since = format_age(ask.created_at, now)
    right = Text(since, style=STYLE_DIM) if since else Text()
    room = max(width - cell_len(left.plain) - (cell_len(right.plain) + 1 if right.plain else 0), 4)
    if ask.project:
        project_prefix = f"{ask.project} · "
        if cell_len(project_prefix) < room - 3:
            left.append(ask.project, style=STYLE_CYAN)
            left.append(" · ", style=STYLE_DIM)
            left.append(cut_cells(ask.headline, room - cell_len(project_prefix)))
        else:
            left.append(cut_cells(f"{ask.project} · {ask.headline}", room))
    else:
        left.append(cut_cells(ask.headline, room))
    return _spread_text(left, right, width) if right.plain else left


def render_need_line(item: NeedItem, width: int) -> Text:
    """Render one non-ask item inside 'I need your input'."""
    left = Text("  ")
    left.append(pad_cells(item.badge, 7), style=f"bold {item.style}")
    right = Text(item.age, style=STYLE_DIM) if item.age else Text()
    room = max(width - cell_len(left.plain) - (cell_len(right.plain) + 1 if right.plain else 0), 4)
    left.append(cut_cells(item.text, room))
    return _spread_text(left, right, width) if right.plain else left


def render_waiting_tasks(snapshot: SidebarSnapshot, width: int) -> Text:
    """Render the Waiting tasks section for the You tab."""
    count = Text(str(len(snapshot.waiting_tasks)), style="bold") if snapshot.waiting_tasks else None
    out = render_section_header("📋", "Waiting tasks", count, width)
    if not snapshot.waiting_tasks:
        out.append("\n  ")
        out.append("none", style=STYLE_DIM)
        return out
    for task in snapshot.waiting_tasks:
        out.append("\n  ")
        line = Text(f"{task.symbol} ", style=task.style)
        line.append(task.task_id, style="bold")
        line.append(" · ", style=STYLE_DIM)
        line.append(task.project, style=STYLE_CYAN)
        note = f" · after {', '.join(task.after)}" if task.after else ""
        line.append(f" {task.words}{note}", style=task.style)
        if cell_len(line.plain) > width - 2:
            line.truncate(max(width - 2, 4), overflow="ellipsis")
        out.append_text(line)
        if task.title:
            out.append("\n    ")
            out.append(cut_cells(task.title, max(width - 4, 4)), style=STYLE_DIM)
    return out


def render_unpushed(snapshot: SidebarSnapshot, width: int) -> Text:
    """Render the 'Local, not pushed' section for the You tab."""
    count = Text(str(len(snapshot.unpushed)), style=STYLE_YELLOW) if snapshot.unpushed else None
    out = render_section_header("📦", "Local, not pushed", count, width)
    if not snapshot.unpushed:
        out.append("\n  ")
        out.append("everything is pushed ✨", style=STYLE_GREEN)
        return out
    for row in snapshot.unpushed:
        left = Text("  ")
        left.append(pad_cells(row.ahead, 6), style=STYLE_YELLOW)
        left.append(row.project)
        branch = Text(row.branch, style=STYLE_DIM)
        out.append("\n")
        if cell_len(left.plain) + cell_len(branch.plain) + 2 <= width:
            out.append_text(_spread_text(left, branch, width))
        else:
            out.append_text(left)
            out.append("\n    ")
            out.append(cut_cells(row.branch, max(width - 4, 4)), style=STYLE_DIM)
    return out


def render_sheep_section(snapshot: SidebarSnapshot, width: int) -> Text:
    """Render the 'Sheep out' section for the Flock tab."""
    count_str = f"{snapshot.workers_running} / {snapshot.max_parallel or '?'}"
    if snapshot.reviewers_running:
        count_str += f" · {ROLE_ICON['reviewer']} {snapshot.reviewers_running}"
    count_text = Text(count_str, style="bold")
    head_len = cell_len(f"🐑 Sheep out {count_str}")
    if head_len <= width:
        out = render_section_header("🐑", "Sheep out", count_text, width)
    else:
        out = render_section_header("🐑", "Sheep out", None, width)
        out.append("\n  ")
        out.append_text(count_text)
    if not snapshot.sheep:
        out.append("\n  ")
        out.append("all home", style=STYLE_DIM)
        return out
    for index, sheep in enumerate(snapshot.sheep):
        if index:
            out.append("\n  ")
            out.append("┄" * max(width - 4, 4), style=STYLE_DIM)
        who = Text(f"  {ROLE_ICON.get(sheep.role, '🐑')} ")
        who.append(sheep.task, style="bold")
        if sheep.project:
            who.append(" · ", style=STYLE_DIM)
            who.append(sheep.project, style=STYLE_CYAN)

        engine = sheep.profile or sheep.runtime
        agent = sheep.agent
        if cell_len(who.plain) + cell_len(agent) + cell_len(engine) + 3 > width:
            agent = short_agent(agent)
        room = width - cell_len(who.plain) - cell_len(engine) - 3
        right = Text()
        if agent and room >= 6:
            right.append(cut_cells(agent, room), style=STYLE_MAGENTA)
            if engine:
                right.append(" ")
        if engine:
            right.append(engine, style=STYLE_DIM)
        out.append("\n")
        out.append_text(_spread_text(who, right, width) if right.plain else who)

        state_left = Text("     ")
        if sheep.hide_timing:
            state_left.append(cut_cells(f"{sheep.symbol} {sheep.words}", max(width - 5, 4)), style=sheep.state_style)
            out.append("\n")
            out.append_text(state_left)
        else:
            timing = Text(f"{sheep.age} · quiet {sheep.quiet}", style=STYLE_RED if sheep.quiet_alert else STYLE_DIM)
            words_room = max(width - 5 - cell_len(timing.plain) - 1, 4)
            state_left.append(cut_cells(f"{sheep.symbol} {sheep.words}", words_room), style=sheep.state_style)
            out.append("\n")
            out.append_text(_spread_text(state_left, timing, width))

        if sheep.detail:
            out.append("\n     ")
            out.append(cut_cells(sheep.detail, max(width - 5, 4)), style=STYLE_DIM)
    return out


def render_bar(percent: float, cells: int) -> Text:
    """Render a coloured limit bar using the panel's ━/─ style."""
    filled = max(0, min(cells, round(percent / 100 * cells)))
    colour = STYLE_RED if percent >= 85 else STYLE_YELLOW if percent >= 60 else STYLE_GREEN
    bar = Text("━" * filled, style=colour)
    bar.append("─" * (cells - filled), style=STYLE_DIM)
    return bar


def render_limits_section(snapshot: SidebarSnapshot, width: int, *, now: float | None = None) -> Text | None:
    """Render the 'Limits & context' section from registered runtime usage providers."""
    if not snapshot.panel_usage_enabled or not snapshot.runtime_usage:
        return None
    out = render_section_header("⚡", "Limits & context", None, width)
    cells = max(6, min(20, width - 25))
    for reading in snapshot.runtime_usage:
        for index, window in enumerate(reading.windows):
            name = reading.label if index == 0 else ""
            line = Text("  ")
            line.append(pad_cells(cut_cells(name, 7), 7), style="bold")
            line.append(pad_cells(cut_cells(window.label, 5), 5))
            line.append_text(render_bar(window.used_percent, cells))
            line.append(f" {window.used_percent:>3.0f}%")
            when = format_reset(window.resets_at, now)
            out.append("\n")
            if when and cell_len(line.plain) + cell_len(when) + 1 <= width:
                out.append_text(_spread_text(line, Text(when, style=STYLE_DIM), width))
            else:
                out.append_text(line)
        if reading.context is not None:
            used = reading.context.used_percent
            count = f" · {format_kilo(reading.context.tokens)} tokens" if reading.context.tokens is not None else ""
            out.append("\n  ")
            out.append(cut_cells(f"{reading.label} context {used:.0f}%{count}", max(width - 2, 4)))
    return out


def render_week_usage_section(snapshot: SidebarSnapshot, width: int) -> Text | None:
    """Render the 'Tokens · last 7 days' section, adapting cleanly to narrow widths."""
    if not snapshot.panel_usage_enabled:
        return None
    out = render_section_header("📊", "Tokens · last 7 days", None, width)
    week = snapshot.week_usage
    if not week:
        out.append("\n  ")
        out.append("no data yet", style=STYLE_DIM)
        return out

    shepherd = [row for row in week if row.name == "Çoban"]
    projects = [row for row in week if row.name != "Çoban"]
    top = max((row.total for row in projects), default=0)

    def _numbers(in_out: int, reads: int, writes: int, *, col_w: int, bold: bool = False) -> Text:
        style = "bold" if bold else ""
        dim = f"bold {STYLE_DIM}" if bold else STYLE_DIM
        nums = Text()
        nums.append(f"{format_kilo(in_out):>{col_w}}", style=style)
        nums.append(f"{format_kilo(reads):>{col_w}}", style=dim)
        nums.append(f"{format_kilo(writes):>{col_w}}", style=dim)
        nums.append(f"{format_kilo(in_out + reads + writes):>{col_w}}", style=style)
        return nums

    if width >= 44:
        col_w = 7 if width >= 48 else 6
        numbers_w = 4 * col_w
        cells_use = max(3, min(10, width - 2 - numbers_w - 11))
        name_w = max(6, width - 2 - numbers_w - cells_use - 1)
        out.append("\n  ")
        out.append(" " * (name_w + 1 + cells_use))
        out.append(f"{'in/out':>{col_w}}{'read':>{col_w}}{'write':>{col_w}}{'total':>{col_w}}", style=STYLE_DIM)
        for row in shepherd:
            out.append("\n  ")
            label = Text("★ Çoban", style=f"bold {STYLE_MAGENTA}")
            label.append(" chat", style=STYLE_DIM)
            pad = max(name_w + 1 + cells_use - cell_len(label.plain), 1)
            label.append(" " * pad)
            out.append_text(label)
            out.append_text(_numbers(row.in_out, row.cache_read, row.cache_write, col_w=col_w))
        for row in projects[:6]:
            filled = round(row.total / top * cells_use) if top else 0
            out.append("\n  ")
            out.append(pad_cells(cut_cells(row.name, name_w), name_w + 1))
            out.append("━" * filled, style=STYLE_CYAN)
            out.append("─" * (cells_use - filled), style=STYLE_DIM)
            out.append_text(_numbers(row.in_out, row.cache_read, row.cache_write, col_w=col_w))
        sums = (
            sum(row.in_out for row in week),
            sum(row.cache_read for row in week),
            sum(row.cache_write for row in week),
        )
        out.append("\n  ")
        out.append(pad_cells("total", name_w + 1 + cells_use), style="bold")
        out.append_text(_numbers(*sums, col_w=col_w, bold=True))
        return out

    # Compact two-column layout for narrow panes (e.g. 36 columns).
    col_w = 6
    bar_cells = max(4, min(8, width - 22))
    name_w = max(6, width - 2 - bar_cells - col_w - 2)
    out.append("\n")
    out.append_text(_spread_text(Text("  project", style=STYLE_DIM), Text("total", style=STYLE_DIM), width))
    for row in shepherd:
        label = Text("  ")
        label.append("★ Çoban", style=f"bold {STYLE_MAGENTA}")
        label.append(" chat", style=STYLE_DIM)
        out.append("\n")
        out.append_text(_spread_text(label, Text(format_kilo(row.total)), width))
    for row in projects[:6]:
        filled = round(row.total / top * bar_cells) if top else 0
        left = Text("  ")
        left.append(pad_cells(cut_cells(row.name, name_w), name_w + 1))
        left.append("━" * filled, style=STYLE_CYAN)
        left.append("─" * (bar_cells - filled), style=STYLE_DIM)
        out.append("\n")
        out.append_text(_spread_text(left, Text(format_kilo(row.total)), width))
    total_all = sum(row.total for row in week)
    out.append("\n")
    out.append_text(_spread_text(Text("  total", style="bold"), Text(format_kilo(total_all), style="bold"), width))
    return out
