"""Own Bubi policy decisions and watchdog orchestration."""

from __future__ import annotations

import fcntl
import json
import logging
import os
import re
import shlex
import sys
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass, replace
from datetime import datetime, timedelta
from enum import StrEnum
from pathlib import Path
from threading import Event, Thread
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from coban import STARTED_INSTALL, install_stamp, prompt, tmux
from coban.config import BubiPolicy, ConfigError, Limits
from coban.core import bubi_crud
from coban.core.agents.service import AgentService
from coban.core.context import Ctx
from coban.core.dispatch.service import DispatchService
from coban.core.inbox.service import InboxService
from coban.core.merge.service import MergeService
from coban.core.outbox.service import OutboxService
from coban.core.prompts.models import Match
from coban.core.prompts.service import PromptService
from coban.core.review.service import ReviewService
from coban.core.sheep.service import MissingPromptError, SheepService
from coban.core.tasks.service import TaskService
from coban.core.usage.service import UsageService
from coban.locks import file_lock
from coban.runtimes.agy import AgyRuntime
from coban.runtimes.base import PendingPrompt, TmuxRuntime
from coban.runtimes.claude import ADD_DIRECTORY_HEADING
from coban.store import Rec, Store, tid

WORKING_TASK = {"running", "changes_requested"}
KEEP_OPEN = {"blocked", "approved", "in_review"}
logger = logging.getLogger(__name__)
OUTBOX_INTERVAL = 0.5


@dataclass(frozen=True)
class Policy:
    """Resolved watchdog limits for one sheep."""

    idle_after: int
    max_nudges: int
    max_runtime: int
    on_limit: str
    grace: int  # time a sheep gets to wrap up after being interrupted
    startup_grace: int = 90
    prompt_reminder_after: int = 120
    stuck_after: int = 180


@dataclass(frozen=True)
class OwnerPromptWait:
    """Track the open owner prompt and the time spent on completed waits."""

    reason: str | None = None
    since: float | None = None
    seconds: float = 0
    resumed_at: float = 0


@dataclass(frozen=True)
class Snapshot:
    """Observed sheep state used by the pure decision rules."""

    run: Rec
    task_status: str
    alive: bool
    now: float
    last_output: float  # newest of hook activity and log output
    prompt: str | None  # "waiting for a human" text found on screen
    reports_idle: bool  # runtime tells us when its turn ends
    confirms_prompt: bool = False  # runtime tells us when a prompt arrived
    command: str | None = None
    prompt_match: Match | None = None
    approve_keys: tuple[str, ...] = ()
    prompt_seen_at: float | None = None
    prompt_kind: str | None = None
    question_answered: bool = False
    awaiting_answer: bool = False
    model_mismatch: str = ""
    model_barked: str = ""
    prompt_approved: bool = False
    stuck_line: str | None = None
    stuck_since: float | None = None
    stuck_barked: bool = False
    prompt_reminded: bool = False
    owner_wait: OwnerPromptWait = OwnerPromptWait()
    usage_reset_at: float | None = None
    approval: PendingPrompt | None = None
    approval_pending: bool = False
    prompt_answered_at: float | None = None


class ActionKind(StrEnum):
    """Watchdog actions with stable event and log spellings."""

    NUDGE = "nudge"
    BARK_PROMPT = "bark_prompt"
    DELIVER_PROMPT = "deliver_prompt"
    INTERRUPT = "interrupt"
    STOP_LIMIT = "stop_limit"
    RESPAWN = "respawn"
    LAUNCH = "launch"
    REAP = "reap"
    BLOCK_TRUST = "block_trust"
    FAIL = "fail"
    BARK_MODEL = "bark_model"
    BARK_STUCK = "bark_stuck"
    KEEP_MODEL = "keep_model"
    BARK_TRUST = "bark_trust"
    APPROVE_PROMPT = "approve_prompt"
    REQUEST_APPROVAL = "request_approval"
    REMIND_PROMPT = "remind_prompt"
    BLOCK = "block"
    BLOCK_USAGE = "block_usage"
    RETRY_USAGE = "retry_usage"


@dataclass(frozen=True)
class Action:
    """A watchdog action with its explanation and approval context."""

    kind: ActionKind
    detail: str = ""
    command: str | None = None
    rule: str = ""
    reason: str = ""
    approve_keys: tuple[str, ...] = ()
    usage_reset_at: float | None = None
    approval: PendingPrompt | None = None


def policy_for(base: BubiPolicy, limits: Limits | type[_NoLimits]) -> Policy:
    """Resolve agent overrides without changing configured watchdog defaults."""
    return Policy(
        idle_after=limits.idle_after or base.idle_after,
        max_nudges=limits.max_nudges if limits.max_nudges is not None else base.max_nudges,
        max_runtime=limits.max_runtime or base.max_runtime,
        on_limit=base.on_limit,
        grace=base.grace,
        startup_grace=base.startup_grace,
        prompt_reminder_after=base.prompt_reminder_after,
        stuck_after=base.stuck_after,
    )


def _task_needs_run(run: Rec, task_status: str) -> bool:
    if run.role == "worker":
        return task_status in WORKING_TASK
    return task_status == "in_review"


def _usage_stage(run: Rec, task_status: str) -> str | None:
    if _task_needs_run(run, task_status):
        return run.role
    if task_status == "in_review" and run.role == "worker" and run.state == "waiting_review":
        return "check"
    return None


def decide(s: Snapshot, p: Policy) -> list[Action]:
    """Choose watchdog actions from observed state without performing I/O."""
    run = s.run
    if run.state == "exited":
        return []
    if s.usage_reset_at is not None:
        if s.task_status == "blocked":
            return [Action(ActionKind.RETRY_USAGE)] if s.now >= s.usage_reset_at else []
        if _usage_stage(run, s.task_status):
            return [Action(ActionKind.BLOCK_USAGE, usage_reset_at=s.usage_reset_at)]
    if not run.target:
        if _task_needs_run(run, s.task_status):
            return [Action(ActionKind.LAUNCH, "launch was deferred")]
        return [Action(ActionKind.REAP, f"never launched, task is {s.task_status}")]
    if not s.alive:
        if not _task_needs_run(run, s.task_status):
            return [Action(ActionKind.REAP, "window gone, nothing left to do")]
        if s.prompt_kind == "trust":
            return [Action(ActionKind.BLOCK_TRUST, s.prompt or "")]
        if run.respawns < 1:
            return [Action(ActionKind.RESPAWN, "window died mid-task")]
        return [Action(ActionKind.FAIL, "died again after a respawn")]
    if not _task_needs_run(run, s.task_status):
        if s.task_status in KEEP_OPEN or run.state == "waiting_review":
            return []  # left open so a human can look; merge/cancel closes it
        return [Action(ActionKind.REAP, f"task is {s.task_status}")]
    if s.prompt_kind != "trust" and s.model_mismatch and s.model_mismatch != s.model_barked:
        return [Action(ActionKind.BARK_MODEL, s.model_mismatch)]
    prompt_changed = s.prompt != run.barked_prompt
    answered_at = None if prompt_changed else s.prompt_answered_at
    if s.prompt and answered_at is not None and s.now - answered_at < p.prompt_reminder_after:
        return []
    policy_allows = bool(s.prompt_match and s.prompt_match.outcome == "approve" and s.approve_keys)
    needs_request = bool(s.approval and not s.approval_pending)
    if s.prompt and (
        prompt_changed or answered_at is not None or (not s.prompt_approved and (policy_allows or needs_request))
    ):
        if s.prompt_kind == "model_switch":
            return [Action(ActionKind.KEEP_MODEL, s.prompt)]
        if s.prompt_kind == "trust":
            return [Action(ActionKind.BARK_TRUST, s.prompt)]
        match = s.prompt_match or Match("ask")
        if answered_at is None and policy_allows:
            kind = ActionKind.APPROVE_PROMPT
        elif s.approval:
            kind = ActionKind.REQUEST_APPROVAL
        else:
            kind = ActionKind.BARK_PROMPT
        return [Action(kind, s.prompt, s.command, match.rule, match.reason, s.approve_keys, approval=s.approval)]
    if (
        s.prompt
        and s.prompt_kind != "trust"
        and s.prompt == run.barked_prompt
        and not s.prompt_reminded
        and s.prompt_seen_at is not None
        and s.now - s.prompt_seen_at >= p.prompt_reminder_after
    ):
        return [
            Action(
                ActionKind.REMIND_PROMPT,
                f"still waiting on the same prompt after {int(s.now - s.prompt_seen_at)}s",
                s.command,
                approval=s.approval if not s.prompt_approved else None,
            )
        ]
    if s.prompt:
        return []
    if s.stuck_line and not s.stuck_barked:
        elapsed = s.now - s.stuck_since if s.stuck_since is not None else 0
        if elapsed >= p.stuck_after:
            minutes = round(elapsed / 60, 1)
            return [Action(
                ActionKind.BARK_STUCK,
                f'has been stuck on "{s.stuck_line}" for {minutes:g} min. '
                "Stop and retry it, or switch the agent's model.",
            )]
    if (
        s.confirms_prompt
        and not run.prompted_at
        and not s.stuck_line
        and run.state in ("starting", "working")
        and s.now - run.started_at > p.startup_grace
    ):
        return [Action(ActionKind.DELIVER_PROMPT, "first prompt never arrived")]
    if run.interrupted_at:
        if p.on_limit == "stop" and s.now - max(run.interrupted_at, s.owner_wait.resumed_at) >= p.grace:
            return [
                Action(ActionKind.STOP_LIMIT, f"still going {p.grace}s after being interrupted")
            ]
        return []
    if s.now - run.started_at - s.owner_wait.seconds > p.max_runtime and run.state not in (
        "waiting_on_coban",
        "waiting_review",
    ):
        return [Action(ActionKind.INTERRUPT, f"running longer than {p.max_runtime // 60}m")]
    if (
        s.stuck_line
        or s.awaiting_answer
        or run.state == "waiting_review"
        or (run.state == "waiting_on_coban" and not s.question_answered)
    ):
        return []
    quiet = s.now - max(s.last_output, s.owner_wait.resumed_at)
    idle = quiet >= p.idle_after and (
        not s.reports_idle
        or run.state == "idle"
        or (run.state == "waiting_on_coban" and s.question_answered)
        or quiet >= p.idle_after * 3
    )
    if idle:
        if run.nudges < p.max_nudges:
            return [Action(ActionKind.NUDGE, f"quiet for {int(quiet)}s")]
        return [Action(ActionKind.BLOCK, f"no progress after {run.nudges} nudges")]
    return []


class _NoLimits:
    idle_after = max_nudges = max_runtime = None


def _codex_stuck_line(screen: str) -> str | None:
    # A newer turn's status or response supersedes errors in the pane's scrollback.
    for raw_line in reversed(screen.splitlines()):
        line = raw_line.strip()
        message = line.lstrip("•└■ ")
        if re.match(r"(?i)reconnecting(?:\.{3}|…)\s+\d+/\d+\b", message) or re.match(
            r"(?i)(?:[└■].*?|(?:•\s*)?(?:error:\s*)?(?:please )?)\b"
            r"(?:selected model is at capacity|try a different model)\b",
            line,
        ):
            return message
        if line.startswith("• ") or InboxService.screen_working(line):
            break
    return None


_USAGE_LIMIT_MESSAGES = {
    "agy": re.compile(r"(?:RESOURCE_EXHAUSTED(?: \(code 429\))?: )?Individual quota reached\b", re.IGNORECASE),
    "codex": re.compile(r"you['’]ve hit your usage limit\b", re.IGNORECASE),
    "claude": re.compile(r"you['’]ve hit your (?:[\w-]+ )?limit\b", re.IGNORECASE),
}
_USAGE_RESET_TIME = re.compile(
    r"(?:try again at|resets(?: at)?)\s+"
    r"(?:(?P<month>[a-z]{3})\s+(?P<day>\d{1,2})(?:st|nd|rd|th)?"
    r"(?:,?\s+(?P<year>\d{4}))?(?:,|\s+at)?\s+)?"
    r"(?P<clock>\d{1,2}(?::\d{2})?\s*[ap]m|\d{1,2}:\d{2})\b"
    r"(?:\s*\((?P<zone>[^()]+)\))?",
    re.IGNORECASE,
)


def _usage_reset_at(runtime: str, screen: str, now: float) -> float | None:
    limit = _USAGE_LIMIT_MESSAGES.get(runtime)
    if limit is None:
        return None
    lines = screen.splitlines()
    for index in range(len(lines) - 1, -1, -1):
        line = lines[index].strip()
        message = re.sub(r"(?i)^error:\s*", "", line.lstrip("■●•⎿└ "))
        if limit.match(message):
            notice = " ".join(" ".join(lines[index:]).split())
            match = _USAGE_RESET_TIME.search(notice)
            if match:
                try:
                    return _parse_usage_reset(runtime, match, now)
                except (ValueError, ZoneInfoNotFoundError):
                    return now + 3600
            return now + 3600
        # A newer turn supersedes a limit message still in scrollback.
        if line.startswith(("• ", "● ")) or InboxService.screen_working(line):
            break
    return None


def _parse_usage_reset(runtime: str, match: re.Match[str], now: float) -> float:
    zone = ZoneInfo(match["zone"]) if match["zone"] else None
    current = datetime.fromtimestamp(now, tz=zone)
    clock = re.sub(r"\s+", "", match["clock"]).upper()
    if clock.endswith(("AM", "PM")):
        clock_format = "%I:%M%p" if ":" in clock else "%I%p"
    else:
        clock_format = "%H:%M"
    if month := match["month"]:
        year = match["year"] or str(current.year + (current.month == 12 and month.lower() == "jan"))
        date_and_time = f"{month} {match['day']} {year} {clock}"
        reset = datetime.strptime(date_and_time, f"%b %d %Y {clock_format}").replace(tzinfo=zone)
    else:
        parsed = datetime.strptime(clock, clock_format).replace(tzinfo=zone)
        reset = current.replace(hour=parsed.hour, minute=parsed.minute, second=0, microsecond=0)
        # Codex only omits the date for same-day resets. Claude can cross midnight.
        if runtime == "claude" and reset.timestamp() + 60 <= now:
            reset += timedelta(days=1)
    return reset.timestamp()


def _saved_usage_reset(store: Store, run_id: int) -> float | None:
    reset = store.get(f"bubi.usage_reset_at.{run_id}")
    return float(reset) if reset else None


def _usage_limit_reason(reset_at: float) -> str:
    return f"usage limit until {time.strftime('%H:%M', time.localtime(reset_at))}"


def _owner_wait(store: Store, run_id: int) -> OwnerPromptWait:
    return OwnerPromptWait(**json.loads(store.get(f"bubi.owner_wait.{run_id}", "{}")))


def _set_owner_wait(store: Store, run_id: int, now: float, reason: str | None = None) -> OwnerPromptWait:
    with store.tx():
        wait = _owner_wait(store, run_id)
        if reason == wait.reason:
            return wait
        if reason is not None:
            wait = replace(wait, reason=reason, since=now if wait.since is None else wait.since)
        elif wait.since is not None:
            wait = OwnerPromptWait(seconds=wait.seconds + max(0, now - wait.since), resumed_at=now)
        store.put(f"bubi.owner_wait.{run_id}", json.dumps(asdict(wait)))
        return wait


class BubiService:
    """Observe and manage the flock while isolating individual sheep failures."""

    @staticmethod
    def blocked_prompt(store: Store, run_id: int) -> str | None:
        """Return the reason a sheep is waiting on its owner or a usage reset."""
        reset_at = _saved_usage_reset(store, run_id)
        if reset_at is not None:
            return _usage_limit_reason(reset_at)
        return _owner_wait(store, run_id).reason

    @staticmethod
    def _error(ctx: Ctx, item: str, exc: Exception) -> list[str]:
        key = f"bubi.error.{item}"
        message = f"error        {item}: {exc}"
        if ctx.store.get(key) == message:
            return []
        ctx.store.put(key, message)
        logger.warning("Bubi skipped %s: %s", item, exc)
        return [message]

    @staticmethod
    def _model_mismatch(ctx: Ctx, run: Rec, screen: str) -> str:
        if run.runtime != "codex":
            return ""
        launch = ctx.ws.runtime_dir / run.name / "launch.sh"
        expected = None
        if launch.is_file():
            for line in launch.read_text().splitlines():
                if line.startswith("exec codex "):
                    args = shlex.split(line)
                    for index, arg in enumerate(args[:-1]):
                        if arg in ("-m", "--model"):
                            expected = args[index + 1]
        if not expected:
            return ""
        observed = json.loads(run.usage_cursor or "{}").get("model")
        # Read the tail each pass: settings changes need not start a new turn or update usage.
        if run.usage_path and Path(run.usage_path).is_file():
            with Path(run.usage_path).open("rb") as source:
                end = source.seek(0, 2)
                source.seek(max(0, end - 256 * 1024))
                for line in source.read().splitlines():
                    try:
                        record = json.loads(line)
                    except (ValueError, UnicodeDecodeError):
                        continue
                    payload = record.get("payload", {})
                    if record.get("type") == "turn_context":
                        observed = payload.get("model") or observed
                    elif payload.get("type") == "thread_settings_applied":
                        observed = payload.get("thread_settings", {}).get("model") or observed
        status = re.findall(
            r"(?im)^\s*(gpt-[\w.-]+)\s+(?:minimal|low|medium|high|xhigh|"
            r"max|ultra)\b",
            screen,
        )
        if status:
            observed = status[-1]
        if observed and observed.lower() != expected.lower():
            return f"expected {expected}, saw {observed.lower()}"
        return ""

    @staticmethod
    def snapshot(ctx: Ctx, run: Rec, now: float) -> Snapshot:
        """Observe one sheep without applying watchdog actions."""
        task = TaskService.task(ctx.store, run.task_id)
        rt = SheepService.runtime_of(ctx, run)
        alive = SheepService.is_alive(ctx, run)
        # Only tmux runtimes promise a readable pane after the process is gone.
        captured = SheepService.screen(ctx, run) if alive or (run.target and isinstance(rt, TmuxRuntime)) else ""
        screen = captured if alive else ""
        menu = (rt.pending_prompt(screen) if alive else
                rt.exited_trust_prompt(captured) or rt.exited_trust_prompt(run.barked_prompt or ""))
        agent = ctx.ws.agents().get(run.agent)
        rules = (
            PromptService.rules_for(ctx.cfg.prompts, agent.prompts) if agent else ctx.cfg.prompts
        )
        workdir = Path(task.worktree) if task.worktree else None
        popup = InboxService.screen_menu(ctx, run, screen) if alive else None
        command = menu.command if menu else None
        if (
            command
            and popup
            and command.strip()
            in (
                popup.strip(),
                popup.splitlines()[0].strip(),
            )
        ):
            command = None
        match = (
            PromptService.match(
                command,
                rules,
                alternates=menu.command_alternates,
                terminal_wrap=menu.terminal_wrap,
                cwd=workdir,
                read_roots=(workdir,),
                write_roots=(workdir,),
            )
            if menu and menu.kind != "trust" and command and workdir is not None
            else None
        )
        seen = ctx.store.get(f"bubi.prompt_seen_at.{run.id}")
        answered_at = ctx.store.get(f"bubi.prompt_answered_at.{run.id}")
        model_switch = (
            run.runtime == "codex"
            and (menu is None or menu.kind != "trust")
            and popup is not None
            and bool(re.search(r"(?i)approaching rate limits|switch to gpt-", popup))
        )
        approval = menu if alive and menu and menu.can_answer and not model_switch else None
        questions = InboxService.questions_for_run(ctx.store, run.id)
        awaiting = any(item.status == "open" for item in questions)
        answered = (
            bool(questions)
            and not awaiting
            and all(item.status in ("delivered", "done") for item in questions)
        )
        visible_idle = (
            alive
            and run.runtime in ("codex", "claude", "agy")
            and InboxService.screen_idle(ctx, run, screen)
        )
        stuck_line = _codex_stuck_line(screen) if run.runtime == "codex" else None
        stuck_episode = ctx.store.get(f"bubi.stuck_episode.{run.id}") if run.runtime == "codex" else None
        stuck_barked = stuck_episode == "barked"
        usage_reset_at = (
            _saved_usage_reset(ctx.store, run.id) if task.status == "blocked"
            else _usage_reset_at(run.runtime, screen, now)
        )
        if (
            usage_reset_at is not None
            and _usage_stage(run, task.status) == "check"
            and SheepService.live_runs(ctx.store, task.id, role="reviewer")
        ):
            usage_reset_at = None
        if usage_reset_at is not None and isinstance(rt, AgyRuntime) and _usage_stage(run, task.status):
            if run.get("profile"):
                profile = ctx.cfg.profiles.get(run.profile)
                model = profile.model if profile is not None else None
            else:
                model = AgentService.model_for(ctx, agent, run.runtime) if agent else ctx.cfg.models.get(run.runtime)
            usage_reset_at = rt.quota_reset_at(model, screen, now) or usage_reset_at
        return Snapshot(
            run=run,
            task_status=task.status,
            alive=alive,
            now=now,
            last_output=(
                max(
                    run.last_activity_at,
                    max((item.delivered_at or 0 for item in questions), default=0),
                )
                if visible_idle
                else max(run.last_activity_at, SheepService.last_output_at(ctx, run))
            ),
            prompt=menu.text if menu and menu.kind == "trust" else popup or (menu.text if menu else None),
            reports_idle=rt.reports_idle and not visible_idle,
            confirms_prompt=rt.confirms_prompt,
            command=command,
            prompt_match=match,
            approve_keys=menu.approve_keys if menu else (),
            prompt_seen_at=float(seen) if seen else None,
            prompt_kind="model_switch" if model_switch else menu.kind if menu else None,
            question_answered=answered,
            awaiting_answer=awaiting,
            model_mismatch=BubiService._model_mismatch(ctx, run, screen),
            model_barked=ctx.store.get(f"bubi.model_barked.{run.id}", ""),
            prompt_approved=bool(menu and ctx.store.get(f"bubi.approved_prompt.{run.id}") == menu.text),
            stuck_line=stuck_line,
            stuck_since=float(stuck_episode) if stuck_episode and not stuck_barked else None,
            stuck_barked=stuck_barked,
            prompt_reminded=bool(ctx.store.get(f"bubi.prompt_reminded.{run.id}")),
            owner_wait=_owner_wait(ctx.store, run.id),
            usage_reset_at=usage_reset_at,
            approval=approval,
            approval_pending=bool(approval and InboxService.approval_pending(ctx.store, run, approval)),
            prompt_answered_at=float(answered_at) if answered_at else None,
        )

    @staticmethod
    def _track_prompt(ctx: Ctx, run: Rec, text: str) -> None:
        ctx.store.put(f"bubi.prompt_answered_at.{run.id}", "")
        ctx.store.put(f"bubi.approved_prompt.{run.id}", "")
        ctx.store.put(f"bubi.prompt_reminded.{run.id}", "")
        ctx.store.put(f"bubi.prompt_seen_at.{run.id}", str(time.time()))
        SheepService.update_run(ctx.store, run.id, barked_prompt=text)

    @staticmethod
    def _prompt_context(run: Rec, command: str | None, menu: str | None) -> str:
        if command:
            return f"“{command}”."
        if run.runtime == "agy" and menu:
            return f"“{' · '.join(menu.splitlines())}”."
        return f"the command scrolled off screen; check it with `coban peek {run.name} -n 80`."

    @staticmethod
    def act(ctx: Ctx, run: Rec, a: Action, p: Policy) -> str:
        """Apply a watchdog action, rechecking prompts before sending keys."""
        if a.kind == ActionKind.RETRY_USAGE:
            return BubiService._retry_usage(ctx, run)
        if a.kind in (ActionKind.BLOCK_USAGE, ActionKind.APPROVE_PROMPT, ActionKind.REQUEST_APPROVAL) or (
            OutboxService.has_registration(ctx.store, run.task_id)
        ):
            with file_lock(ctx.ws.state_dir / f"review-{run.task_id}.lock"):
                OutboxService.drain_locked(ctx, run.task_id)
                run = SheepService.run(ctx.store, run.id)
                if a.kind in (ActionKind.APPROVE_PROMPT, ActionKind.REQUEST_APPROVAL):
                    return BubiService._act(ctx, run, a, p)
                current = BubiService.snapshot(ctx, run, time.time())
                matching = next((action for action in decide(current, p) if action.kind == a.kind), None)
                if matching is None:
                    return f"changed      {run.name}: run changed before {a.kind}"
                if a.kind == ActionKind.BLOCK_USAGE:
                    a = matching
                return BubiService._act(ctx, run, a, p)
        return BubiService._act(ctx, run, a, p)

    @staticmethod
    def _act(ctx: Ctx, run: Rec, a: Action, p: Policy) -> str:
        task = TaskService.task(ctx.store, run.task_id)
        who = f"{run.name} ({tid(task.id)})"
        if a.kind == ActionKind.NUDGE:
            n = run.nudges + 1
            if run.role == "reviewer":
                text = (
                    f"🐕 Bubi ({n}/{p.max_nudges}): please finish the review of {tid(task.id)} "
                    "with `coban review approve` or `coban review request-changes`."
                )
            else:
                text = prompt.nudge_text(task, n, p.max_nudges, host_commit=SheepService.host_commits(ctx, run))
            SheepService.send(ctx, run, text)
            SheepService.update_run(ctx.store, run.id, nudges=n)
        elif a.kind == ActionKind.DELIVER_PROMPT:
            SheepService.send(ctx, run, (ctx.ws.runtime_dir / run.name / "prompt.md").read_text())
            SheepService.update_run(ctx.store, run.id, prompted_at=time.time())
        elif a.kind in (ActionKind.BARK_TRUST, ActionKind.BLOCK_TRUST):
            menu_text = a.detail
            exited = a.kind == ActionKind.BLOCK_TRUST
            if run.runtime == "agy":
                reason = (
                    f"Antigravity exited at folder trust. Resolve trust and run `coban task retry {tid(task.id)}`."
                    if exited else f"Antigravity folder trust needs the owner. Inspect `coban peek {run.name}`."
                )
            elif run.runtime == "codex" and menu_text.startswith("Hooks need review"):
                reason = (
                    f"Codex exited at hook trust. Review the hooks and run `coban task retry {tid(task.id)}`."
                    if exited else f"Codex hook trust needs the owner. Inspect `coban peek {run.name}`."
                )
            elif menu_text.startswith(ADD_DIRECTORY_HEADING):
                directory = menu_text.partition("\n")[0].removeprefix(ADD_DIRECTORY_HEADING).strip()
                reason = f"Claude directory trust needs the owner for {directory}" if directory else (
                    "Claude directory trust needs the owner"
                )
                if exited:
                    reason += f". Claude exited at trust prompt. Retry with `coban task retry {tid(task.id)}`."
                else:
                    reason += f". Inspect `coban peek {run.name}`."
            else:
                folder = task.worktree if run.runtime == "codex" else None
                folder = folder or ctx.ws.project_path(ctx.cfg.project(task.project))
                binary = "codex" if run.runtime == "codex" else "claude"
                label, choice = ("Codex", "Trust and continue") if binary == "codex" else (
                    "Claude", "Yes, I trust this folder"
                )
                status = "exited at trust prompt" if exited else "folder trust needs the owner"
                reason = f"{label} {status}: run `{binary}` in {folder} and choose {choice}."
                if exited:
                    reason += f" Then run `coban task retry {tid(task.id)}`."
            if a.kind == ActionKind.BARK_TRUST:
                _set_owner_wait(ctx.store, run.id, time.time(), "trust prompt")
                SheepService.update_run(ctx.store, run.id, barked_prompt=a.detail)
            else:
                SheepService.update_run(ctx.store, run.id, state="exited", ended_at=time.time())
                UsageService.collect(ctx, run)
                TaskService.set_status(ctx.store, task.id, "blocked", force=True)
                a = replace(a, detail=reason)
            InboxService.bark(ctx, f"{who}: {reason}", task.id, run.id)
        elif a.kind == ActionKind.BARK_MODEL:
            ctx.store.put(f"bubi.model_barked.{run.id}", a.detail)
            InboxService.bark(
                ctx,
                f"{who} changed model: {a.detail}. Inspect `coban peek {run.name}`.",
                task.id,
                run.id,
            )
        elif a.kind == ActionKind.BARK_STUCK:
            ctx.store.put(f"bubi.stuck_episode.{run.id}", "barked")
            InboxService.bark(ctx, f"{who} {a.detail}", task.id, run.id)
        elif a.kind == ActionKind.KEEP_MODEL:
            current = BubiService.snapshot(ctx, SheepService.run(ctx.store, run.id), time.time())
            if a not in decide(current, p):
                return f"changed      {who}: model popup changed"
            option = re.search(
                r"(?im)^\s*[›❯>]?\s*(\d+)[.)]\s+Keep current model\s*$", current.prompt or ""
            )
            if option:
                # Use the labelled shortcut so Enter cannot accept the selected switch.
                tmux.send_keys(run.target, option.group(1))
                _set_owner_wait(ctx.store, run.id, time.time())
                BubiService._track_prompt(ctx, current.run, a.detail)
            else:
                return BubiService._act(ctx, run, Action(ActionKind.BARK_PROMPT, a.detail), p)
        elif a.kind == ActionKind.BARK_PROMPT:
            _set_owner_wait(ctx.store, run.id, time.time(), "permission")
            BubiService._track_prompt(ctx, run, a.detail)
            reason = f" {a.reason}." if a.reason else ""
            context = BubiService._prompt_context(run, a.command, a.detail)
            InboxService.bark(
                ctx,
                f"{who} is waiting on a prompt: {context}{reason} "
                f"Look with `coban peek {run.name}`; answer with `coban keys {run.name} ...` "
                f"or `coban attach {run.name}`.",
                task.id,
                run.id,
            )
        elif a.kind == ActionKind.REQUEST_APPROVAL:
            current = BubiService.snapshot(ctx, SheepService.run(ctx.store, run.id), time.time())
            if a not in decide(current, p) or a.approval is None:
                return f"changed      {who}: prompt changed before requesting approval"
            with ctx.store.tx():
                item = InboxService.record_approval(ctx, current.run, a.approval, a.reason)
                _set_owner_wait(ctx.store, run.id, time.time(), "permission")
                BubiService._track_prompt(ctx, current.run, a.detail)
                ctx.store.event("bubi.request_approval", task.id, run.id, inbox_id=item.id)
            return f"{a.kind:<12} {who}: {InboxService.qid(item.id)}"
        elif a.kind == ActionKind.REMIND_PROMPT:
            ctx.store.put(f"bubi.prompt_reminded.{run.id}", "1")
            if a.approval:
                InboxService.remind_approval(ctx.store, run.id)
                return f"{a.kind:<12} {who}: {a.detail}"
            context = BubiService._prompt_context(run, a.command, run.barked_prompt)
            InboxService.bark(
                ctx,
                f"{who} is {a.detail}: {context} "
                f"Look with `coban peek {run.name}`; answer with `coban keys {run.name} ...`.",
                task.id,
                run.id,
            )
        elif a.kind == ActionKind.APPROVE_PROMPT:
            current = BubiService.snapshot(ctx, SheepService.run(ctx.store, run.id), time.time())
            if a not in decide(current, p):
                return f"changed      {who}: prompt changed before approval"
            tmux.send_keys(current.run.target, *a.approve_keys)
            _set_owner_wait(ctx.store, run.id, time.time())
            BubiService._track_prompt(ctx, current.run, a.detail)
            ctx.store.put(f"bubi.approved_prompt.{run.id}", a.detail)
            ctx.store.event(
                "bubi.approve_prompt",
                task.id,
                run.id,
                sheep=run.name,
                command=a.command,
                rule=a.rule,
            )
            InboxService.expire_approval(ctx.store, run, None)
            TaskService.export(ctx, task.id)
            return f"approve_prompt {who}: {a.command} (rule {a.rule})"
        elif a.kind == ActionKind.INTERRUPT:
            rt = SheepService.runtime_of(ctx, run)
            rt.interrupt(run.target)
            time.sleep(0.5)
            instruction = (
                f"{prompt.HOST_SUBMISSION} Or run `coban ask` with where you are stuck."
                if SheepService.host_commits(ctx, run) else
                "Commit what is useful, then `coban task done` or `coban ask` with where you are stuck."
            )
            SheepService.send(
                ctx,
                run,
                f"🐕 Bubi: you have been running for over {p.max_runtime // 60} "
                f"minutes. Wrap up now. {instruction}",
            )
            SheepService.update_run(ctx.store, run.id, interrupted_at=time.time())
            if p.on_limit == "escalate":
                InboxService.bark(
                    ctx, f"{who} passed its time limit; I interrupted it.", task.id, run.id
                )
        elif a.kind == ActionKind.STOP_LIMIT:
            SheepService.stop_locked(ctx, run, a.detail)
            TaskService.set_status(ctx.store, task.id, "blocked", force=True)
            InboxService.bark(
                ctx,
                f"I stopped {who}: {a.detail}. Its work is on {task.branch}. "
                f"`coban task retry {tid(task.id)}` to try again.",
                task.id,
                run.id,
            )
        elif a.kind == ActionKind.LAUNCH:
            try:
                SheepService.launch(ctx, run)
            except MissingPromptError:
                SheepService.stop_locked(ctx, run, "no saved prompt")
                # The review pass recovers a missing reviewer under its own lifecycle lock.
                if run.role != "reviewer":
                    TaskService.set_status(ctx.store, task.id, "failed", force=True)
                    InboxService.bark(
                        ctx,
                        f"{who} has no saved prompt.md. `coban task retry {tid(task.id)}`.",
                        task.id,
                        run.id,
                    )
            except FileNotFoundError as exc:
                reason = f"missing binary or launch file: {exc.filename or exc}"
                SheepService.stop_locked(ctx, run, reason)
                TaskService.set_status(ctx.store, task.id, "blocked", force=True)
                InboxService.bark(
                    ctx,
                    f"{who} could not be started: {reason}. "
                    f"Fix the machine, then `coban task retry {tid(task.id)}`.",
                    task.id,
                    run.id,
                )
        elif a.kind == ActionKind.RESPAWN:
            SheepService.respawn(ctx, run)
        elif a.kind == ActionKind.FAIL:
            SheepService.update_run(ctx.store, run.id, state="exited", ended_at=time.time())
            UsageService.collect(ctx, run)
            TaskService.set_status(ctx.store, task.id, "failed", force=True)
            InboxService.bark(
                ctx,
                f"{who} {a.detail}. Task marked failed. Last screen: `coban logs {run.name}`.",
                task.id,
                run.id,
            )
        elif a.kind == ActionKind.BLOCK:
            TaskService.set_status(ctx.store, task.id, "blocked", force=True)
            InboxService.bark(
                ctx,
                f"{who} went quiet: {a.detail}. Its session is still open: "
                f"`coban attach {run.name}`.",
                task.id,
                run.id,
            )
        elif a.kind == ActionKind.BLOCK_USAGE:
            assert a.usage_reset_at is not None
            a = replace(a, detail=_usage_limit_reason(a.usage_reset_at))
            with ctx.store.tx():
                current_run = SheepService.run(ctx.store, run.id)
                stage = _usage_stage(current_run, TaskService.task(ctx.store, task.id).status)
                if stage is None or current_run.state == "exited":
                    return f"changed      {who}: run changed before {a.kind}"
                ctx.store.put(f"bubi.usage_reset_at.{run.id}", str(a.usage_reset_at))
                ctx.store.put(f"bubi.usage_stage.{task.id}", stage)
                TaskService.set_status(ctx.store, task.id, "blocked", force=True)
                InboxService.record_bark(ctx, f"{who} is blocked by its {a.detail}.", task.id, run.id)
        elif a.kind == ActionKind.REAP:
            SheepService.stop_locked(ctx, run, a.detail)
        ctx.store.event(f"bubi.{a.kind}", task.id, run.id, detail=a.detail)
        return f"{a.kind:<12} {who}: {a.detail}"

    @staticmethod
    def _retry_usage(ctx: Ctx, run: Rec) -> str:
        who = f"{run.name} ({tid(run.task_id)})"
        with file_lock(ctx.ws.state_dir / f"review-{run.task_id}.lock"):
            reset_at = _saved_usage_reset(ctx.store, run.id)
            if (
                reset_at is None or time.time() < reset_at
                or TaskService.task(ctx.store, run.task_id).status != "blocked"
                or SheepService.run(ctx.store, run.id).state == "exited"
            ):
                return f"changed      {who}: run changed before retry_usage"
            task = TaskService.retry_locked(ctx, run.task_id)
            ctx.store.put(f"bubi.usage_reset_at.{run.id}", "")
        detail = "resumed after the usage limit reset" if task.status == "running" else (
            "queued to resume after the usage limit reset"
        )
        InboxService.bark(ctx, f"{tid(task.id)} {detail}.", task.id, run.id)
        ctx.store.event("bubi.retry_usage", task.id, run.id, detail=detail)
        return f"retry_usage  {who}: {detail}"

    @staticmethod
    def run_pass(ctx: Ctx) -> list[str]:
        """Watch each sheep and finish flock maintenance in pass order."""
        now = time.time()
        log: list[str] = []
        OutboxService.drain(ctx)
        UsageService.collect_due(ctx)
        cfg = ctx.cfg
        agents = ctx.ws.agents()
        for run in SheepService.live_runs(ctx.store):
            agent = agents.get(run.agent)
            p = policy_for(cfg.bubi, agent.limits if agent else _NoLimits)
            try:
                state = BubiService.snapshot(ctx, run, now)
                InboxService.expire_approval(ctx.store, run, state.approval)
                if state.owner_wait.reason and (not state.alive or not state.prompt):
                    state = replace(state, owner_wait=_set_owner_wait(ctx.store, run.id, now))
                elif (
                    not state.owner_wait.reason
                    and state.alive
                    and state.prompt
                    and state.prompt == run.barked_prompt
                    and not state.prompt_approved
                    and state.prompt_kind != "model_switch"
                ):
                    # Adopt matching prompts already barked about before owner waits were tracked.
                    reason = "trust prompt" if state.prompt_kind == "trust" else "permission"
                    _set_owner_wait(ctx.store, run.id, state.prompt_seen_at or now, reason)
                stuck_tracked = state.stuck_since is not None or state.stuck_barked
                if state.stuck_line and not stuck_tracked:
                    ctx.store.put(f"bubi.stuck_episode.{run.id}", str(now))
                elif not state.stuck_line and stuck_tracked:
                    ctx.store.put(f"bubi.stuck_episode.{run.id}", "")
                if not state.model_mismatch and state.model_barked:
                    ctx.store.put(f"bubi.model_barked.{run.id}", "")
                if state.alive and not state.prompt and run.barked_prompt:
                    SheepService.update_run(ctx.store, run.id, barked_prompt=None)
                    ctx.store.put(f"bubi.prompt_seen_at.{run.id}", "")
                    ctx.store.put(f"bubi.prompt_reminded.{run.id}", "")
                    ctx.store.put(f"bubi.approved_prompt.{run.id}", "")
                    ctx.store.put(f"bubi.prompt_answered_at.{run.id}", "")
                if (
                    state.prompt == run.barked_prompt
                    and state.prompt
                    and state.prompt_seen_at is None
                ):
                    ctx.store.put(f"bubi.prompt_seen_at.{run.id}", str(now))
                for a in decide(state, p):
                    log.append(BubiService.act(ctx, SheepService.run(ctx.store, run.id), a, p))
            except Exception as e:  # noqa: BLE001 - one bad sheep must not stop the pass
                log += BubiService._error(ctx, run.name, e)
        log += InboxService.deliver_answers(ctx)
        log += InboxService.remind_asks(ctx, now)
        log += BubiService._queued_reviews(ctx)
        log += BubiService._auto_merge(ctx)
        for task in TaskService.ready_tasks(ctx.store):
            try:
                log += [f"dispatch     {n}" for n in DispatchService.dispatch(ctx, only=task.id)]
            except Exception as exc:  # Keep dispatching after one broken worktree or runtime.
                log += BubiService._error(ctx, f"dispatch {tid(task.id)}", exc)
        log += BubiService._cleanup(ctx)
        if InboxService.flush(ctx):
            log.append("barked       pushed inbox to Çoban")
        ctx.store.put("bubi.last_pass", str(now))
        return log

    @staticmethod
    def _queued_reviews(ctx: Ctx) -> list[str]:
        """Start or collect background checks, and recover missing reviewers."""
        out = []
        for task in TaskService.tasks(ctx.store, status="in_review"):
            try:
                if not SheepService.live_runs(ctx.store, task.id, role="reviewer"):
                    out.append(f"review       {ReviewService.start_review(ctx, task)}")
            except Exception as exc:  # One broken task must not starve other reviews.
                out += BubiService._error(ctx, f"review {tid(task.id)}", exc)
        return out

    @staticmethod
    def _auto_merge(ctx: Ctx) -> list[str]:
        if not ctx.cfg.merge.auto:
            return []
        out = []
        for task in TaskService.tasks(ctx.store, status="approved"):
            try:
                with file_lock(ctx.ws.state_dir / f"review-{task.id}.lock"):
                    if TaskService.task(ctx.store, task.id).status == "approved":
                        out.append(f"merge        {MergeService.merge_locked(ctx, task.id)}")
            except Exception as e:  # noqa: BLE001
                out += BubiService._error(ctx, f"merge {tid(task.id)}", e)
        return out

    @staticmethod
    def _cleanup(ctx: Ctx) -> list[str]:
        bubi_crud.prune_prompt_timestamps(ctx.store)
        InboxService.expire_exited_approvals(ctx.store)
        out = []
        since = time.time() - 86400
        for run in bubi_crud.exited_runs(ctx.store, since):
            try:
                if tmux.window_exists(run.target):
                    if OutboxService.has_registration(ctx.store, run.task_id):
                        with file_lock(ctx.ws.state_dir / f"review-{run.task_id}.lock"):
                            OutboxService.drain_locked(ctx, run.task_id)
                    tmux.kill_window(run.target)
                    out.append(f"cleanup      closed {run.name}'s window")
            except Exception as exc:  # Leave the window available for a later retry.
                out += BubiService._error(ctx, f"cleanup {run.name}", exc)
        for task in TaskService.tasks(ctx.store, status="merged,cancelled"):
            try:
                if task.worktree and Path(task.worktree).exists():
                    message = MergeService.cleanup(ctx, task, delete_branch=task.status == "merged")
                    out.append(
                        f"cleanup      {tid(task.id)} worktree removed"
                        + (f"; {message}" if message else "")
                    )
                elif DispatchService.task_claims(ctx.store, task.id):
                    DispatchService.release_claims(ctx.store, task.id)
                    out.append(f"cleanup      {tid(task.id)} claims released")
            except Exception as exc:  # Untrusted leftovers must never take down the watchdog.
                out += BubiService._error(ctx, f"cleanup {tid(task.id)}", exc)
        return out

    @staticmethod
    def _poll_outboxes(ctx: Ctx, stop: Event) -> None:
        # SQLite connections belong to their thread, while both passes use the same workspace config.
        poll_ctx = Ctx(ctx.ws, sync_markdown=False)
        try:
            while not stop.is_set():
                try:
                    OutboxService.drain(poll_ctx)
                except Exception as exc:
                    logger.warning("Outbox poll failed (%s)", type(exc).__name__)
                stop.wait(OUTBOX_INTERVAL)
        finally:
            poll_ctx.store.db.close()

    @staticmethod
    def run_forever(ctx: Ctx, echo: Callable[[str], None] = print) -> None:
        """Watch until stopped, re-executing after a complete pass when reinstalled."""
        lock = (ctx.ws.state_dir / "bubi.lock").open("w")
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ConfigError("Bubi is already running for this workspace") from None
        baseline = STARTED_INSTALL
        just_restarted = bool(os.environ.pop("COBAN_BUBI_RESTARTED", None))
        ctx.store.put("bubi.install_stamp", STARTED_INSTALL)
        echo(f"🐕 Bubi is watching the flock (every {ctx.cfg.bubi.interval}s). Ctrl-C to stop.")
        stop = Event()
        poller = Thread(target=BubiService._poll_outboxes, args=(ctx, stop), daemon=True, name="coban-outbox")
        poller.start()
        try:
            while True:
                ctx.ws.reload()
                for line in BubiService.run_pass(ctx):
                    echo(f"{time.strftime('%H:%M:%S')} {line}")
                current = install_stamp()
                if current != baseline:
                    if just_restarted:
                        echo("coban install still differs after restart; Bubi is keeping running.")
                        baseline = current
                    else:
                        echo("coban was reinstalled; Bubi is restarting after this pass.")
                        os.environ["COBAN_BUBI_RESTARTED"] = "1"
                        os.environ["COBAN_WORKSPACE"] = str(ctx.ws.root)
                        stop.set()
                        poller.join()
                        lock.close()
                        os.execv(sys.executable, [sys.executable, "-m", "coban", "bubi", "run"])
                just_restarted = False
                time.sleep(ctx.cfg.bubi.interval)
        finally:
            stop.set()
            poller.join()
            lock.close()
