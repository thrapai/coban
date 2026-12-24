"""Internal delivery transports and terminal guards for inbox messages."""

from __future__ import annotations

import fcntl
import json
import re
import subprocess
import sys
import time
from pathlib import Path

from coban import tmux
from coban.core.context import Ctx
from coban.core.inbox import crud
from coban.core.sheep.service import SheepService
from coban.locks import file_lock
from coban.runtimes.agy import AgyRuntime
from coban.runtimes.claude import ClaudeRuntime
from coban.store import Rec

_WAKE_PROMPT = (
    "Bubi has pending inbox items. Handle the attached inbox context, or run coban inbox to read them."
)
_CODEX_QUEUE = re.compile(
    r"(?m)^[ \t]*• Messages to be submitted after next tool call\b[^\n]*\n"
    r"((?:[ \t]+[^\n]*\n?)*)"
)


def screen_menu(ctx: Ctx, run: Rec, screen: str) -> str | None:
    """Recognise runtime menus and popups before sending any text or Enter."""
    menu = SheepService.runtime_of(ctx, run).pending_prompt(screen)
    if menu:
        return menu.text
    lines = screen.strip().splitlines()[-60:]
    inputs = [
        index
        for index, line in enumerate(lines)
        if re.fullmatch(r"\s*[›❯](?:\s*(?:Ask Codex to do anything|Try [\"“].*[\"”]))?\s*", line)
    ]
    if inputs:
        lines = lines[inputs[-1] :]
    for index, line in enumerate(lines):
        if re.search(
            r"(?i)approaching rate limits|switch to gpt-|keep current model|"
            r"would you like to run|do you want to proceed\?|"
            r"enter.*select.*esc.*back|press enter to confirm",
            line,
        ):
            return "\n".join(lines[index:])
    return None


def screen_working(screen: str) -> bool:
    """Recognise an active turn's interrupt hint."""
    return bool(
        re.search(
            r"(?i)esc(?:ape)? to (?:interrupt|stop)|"
            r"(?:working|thinking).*\([0-9]+s",
            screen,
        )
    )


def screen_idle(ctx: Ctx, run: Rec, screen: str) -> bool:
    """Require an empty interactive prompt with no active turn or popup."""
    if screen_menu(ctx, run, screen) or _working(run, screen):
        return False
    return _empty_prompt(run, screen)


def _working(run: Rec, screen: str) -> bool:
    return AgyRuntime.is_working(screen) if run.runtime == "agy" else screen_working(screen)


def _empty_prompt(run: Rec, screen: str) -> bool:
    if run.runtime == "agy":
        return AgyRuntime.has_empty_prompt(screen)
    if run.runtime not in ("codex", "claude"):
        return True
    if run.runtime == "claude" and re.search(r"(?m)^\s*[─━-]{3,}\s*$", screen):
        return not tmux.prompt_has_text(screen)
    lines = screen.splitlines()
    inputs = [index for index, line in enumerate(lines) if re.match(r"^\s*[›❯]", line)]
    if not inputs or not re.fullmatch(
        r"[›❯](?:\s*(?:Ask Codex to do anything|Try [\"“].*[\"”]))?", lines[inputs[-1]].strip()
    ):
        return False
    following = [line.strip() for line in lines[inputs[-1] + 1 :] if line.strip()]
    return not following or bool(
        re.match(r"(?i)^(?:gpt-|[─━-]{3,}|\? for shortcuts|\d+% context left)", following[0])
    )


def _reply_in_prompt(screen: str, compact: str) -> bool:
    inputs = list(re.finditer(r"(?m)^[ \t]*[›❯>]", screen))
    if not inputs:
        return False
    tail = screen[inputs[-1].end():]
    draft = re.split(r"(?m)^[ \t]*(?:[─━-]{3,}|GPT-|\? for shortcuts|\d+% context left)", tail)[0]
    return re.sub(r"\s+", "", draft) == compact


def _matches_queued_preview(text: str, compact: str) -> bool:
    preview = re.sub(r"\s+", "", text)
    prefix = preview[:-1] if preview.endswith("…") else preview[:-3] if preview.endswith("...") else preview
    # shortcut: truncated replies with the same visible prefix are indistinguishable until runtimes expose IDs.
    return preview == compact or (bool(prefix) and prefix != preview and compact.startswith(prefix))


def _queued_reply_count(screen: str, compact: str, runtime: str = "codex") -> int:
    if not compact:
        return 0
    if runtime == "agy":
        return sum(_matches_queued_preview(text, compact) for text, _ in AgyRuntime.queued_messages(screen))
    queue = _CODEX_QUEUE.search(screen)
    if not queue:
        return 0
    entries = re.finditer(
        r"(?m)^(?P<indent>[ \t]*)↳[ \t]*(?P<text>[^\n]*(?:\n(?P=indent)[ \t]{2,}[^\n]*)*)",
        queue[1],
    )
    return sum(_matches_queued_preview(entry["text"], compact) for entry in entries)


def _mark_delivered(ctx: Ctx, item: Rec, run: Rec) -> str:
    crud.update_inbox(ctx.store, item.id, status="delivered", delivered_at=time.time())
    SheepService.update_run(ctx.store, run.id, nudges=0)
    return f"delivered to {run.name}"


def _accept_queued_reply(ctx: Ctx, item: Rec, run: Rec, screen: str, compact: str, count: int) -> str:
    if run.runtime != "agy" or AgyRuntime.is_working(screen):
        return _mark_delivered(ctx, item, run)
    head, can_submit = AgyRuntime.queued_messages(screen)[0]
    waiting = f"queued; {run.name} has not submitted its queued message"
    if not (can_submit and _matches_queued_preview(head, compact) and screen_idle(ctx, run, screen)):
        return waiting
    try:
        SheepService.press(ctx, run, ["M-m"])
    except tmux.TmuxError:
        return waiting
    for _ in range(6):
        time.sleep(0.5)
        after = SheepService.screen(ctx, run)
        if screen_menu(ctx, run, after):
            break
        if AgyRuntime.has_empty_prompt(after) and _queued_reply_count(after, compact, "agy") < count:
            return _mark_delivered(ctx, item, run)
    return waiting


def deliver_reply(ctx: Ctx, item: Rec) -> str:
    """Deliver at safe prompts and check for a visible receipt or resumed work."""
    with file_lock(ctx.ws.state_dir / f"review-{item.task_id}.lock"):
        return _deliver_reply(ctx, crud.inbox_item(ctx.store, item.id))


def _deliver_reply(ctx: Ctx, item: Rec) -> str:
    from coban.core.inbox.service import InboxService

    run = SheepService.run(ctx.store, item.run_id)
    if item.status == "delivered":
        return f"already delivered to {run.name}"
    if run.state == "exited" or not SheepService.is_alive(ctx, run):
        return f"saved; {run.name} is not running, Bubi will deliver it if it comes back"
    if crud.delivery_failed(ctx.store, item.id):
        return f"queued; delivery to {run.name} needs Çoban"
    text = (
        item.reply
        if item.kind == "note"
        else f"Çoban answers {InboxService.qid(item.id)}: {item.reply}"
    )
    compact = re.sub(r"\s+", "", text)
    is_codex = run.runtime == "codex"
    supports_queue = run.runtime in ("codex", "agy")
    for _ in range(2):
        before = SheepService.screen(ctx, run)
        queued_before = _queued_reply_count(before, compact, run.runtime) if supports_queue else 0
        if queued_before:
            return _accept_queued_reply(ctx, item, run, before, compact, queued_before)
        was_working = _working(run, before)
        if screen_menu(ctx, run, before) or not _empty_prompt(run, before) or (
            was_working and not supports_queue
        ):
            return f"queued; {run.name} is busy or showing a menu"
        # shortcut: screen checks can race a new popup; an input API would close this gap.
        try:
            SheepService.send(ctx, run, text)
        except tmux.TmuxError:
            break
        draft_seen = False
        retried_enter = False
        for _ in range(6):
            time.sleep(0.5)
            after = SheepService.screen(ctx, run)
            queued_after = _queued_reply_count(after, compact, run.runtime) if supports_queue else 0
            if queued_after:
                return _accept_queued_reply(ctx, item, run, after, compact, queued_after)
            if screen_menu(ctx, run, after):
                return f"queued; {run.name} is busy or showing a menu"
            draft = _reply_in_prompt(after, compact)
            working = _working(run, after)
            if draft:
                draft_seen = True
                if run.runtime == "claude" and not working and not retried_enter:
                    try:
                        SheepService.press(ctx, run, ["Enter"])
                    except tmux.TmuxError:
                        break
                    retried_enter = True
                continue
            landed = re.sub(r"\s+", "", after).count(compact) > re.sub(r"\s+", "", before).count(
                compact
            )
            if landed or (working and not was_working):
                return _mark_delivered(ctx, item, run)
            # shortcut: screen activity with a cleared composer is inferred receipt until Codex exposes message IDs.
            if is_codex and working and _empty_prompt(run, after) and (
                draft_seen or _CODEX_QUEUE.sub("", after).strip() != _CODEX_QUEUE.sub("", before).strip()
            ):
                return _mark_delivered(ctx, item, run)
        if draft or not after.strip():
            break
    crud.set_delivery_failed(ctx.store, item.id, "1")
    InboxService.bark(
        ctx,
        f"Could not confirm delivery of {InboxService.qid(item.id)} to {run.name}. "
        f"Inspect `coban peek {run.name}` and resend the answer.",
        run.task_id,
        run.id,
    )
    return f"queued; could not confirm delivery to {run.name}, barked to Çoban"


def coban_target(ctx: Ctx) -> str:
    """Locate Çoban's tmux window."""
    from coban.core.inbox.service import InboxService

    return tmux.target(ctx.ws.tmux_session, InboxService.COBAN_WINDOW)


def _claude_output(ctx: Ctx, *args: str) -> str:
    try:
        return subprocess.run(
            ["claude", *args], cwd=ctx.ws.root, capture_output=True, text=True, check=True, timeout=2,
        ).stdout
    except (OSError, subprocess.SubprocessError):
        return ""


def _background_status(ctx: Ctx, session_id: str) -> str | None:
    if not session_id:
        return None
    try:
        sessions = json.loads(_claude_output(ctx, "agents", "--json"))
    except ValueError:
        return None
    if isinstance(sessions, list):
        for session in sessions:
            if (isinstance(session, dict) and session.get("kind") == "background"
                    and session.get("sessionId") == session_id):
                return str(session.get("status", "unavailable"))
    return None


def _supports_background_resume(ctx: Ctx) -> bool:
    version = re.match(r"(\d+)\.(\d+)\.(\d+)\b", _claude_output(ctx, "--version"))
    return bool(version and tuple(map(int, version.groups())) >= (2, 1, 285))


def waiter_lock(ctx: Ctx) -> Path:
    """Locate the lock that tracks live background inbox waiters."""
    return ctx.ws.state_dir / "inbox-wait.lock"


def _waiter_active(ctx: Ctx) -> bool:
    with waiter_lock(ctx).open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        return False


def _defer(ctx: Ctx, reason: str) -> int:
    item = crud.overdue(ctx.store)
    if item is not None and not crud.coban_unreachable(ctx.store):
        crud.set_coban_unreachable(ctx.store, True)
        ctx.store.event("coban.unreachable", item.task_id, item.run_id, inbox_id=item.id, reason=reason)
    return 0


def flush(ctx: Ctx) -> int:
    """Submit a wake prompt as a fallback when no background waiter is active."""
    from coban.core.inbox.service import InboxService

    with ctx.store.tx():
        pending = crud.pending(ctx.store)
        if not pending:
            crud.set_coban_unreachable(ctx.store, False)
            return 0
        if _waiter_active(ctx):
            return 0
        first = pending[0]
        session_id = ctx.store.get("coban.session_id") or ""
        attempt = f"{session_id}:{first.id}"
        if ctx.store.get("coban.wake_attempt") == attempt:
            return _defer(ctx, "submission unconfirmed")

        background = _background_status(ctx, session_id)
        if background is not None and background != "idle":
            return _defer(ctx, f"background session {background}")
        resume_background = background == "idle" and _supports_background_resume(ctx)
        # The flock panel can be active; Çoban stays in the original top-left pane.
        target = f"{coban_target(ctx)}.{{top-left}}"
        try:
            screen = tmux.capture(target, 60) if tmux.is_alive(target) else ""
        except (tmux.TmuxError, OSError):
            screen = ""
        now = time.time()
        composer = tmux.prompt_text(screen)
        if composer is not None and (composer or tmux.owner_is_typing(target, ctx.cfg.bubi.typing_quiet)):
            return _defer(ctx, "owner input in progress")
        if not resume_background:
            if not screen:
                return _defer(ctx, "Çoban pane unavailable")
            footer = "\n".join(screen.splitlines()[-10:])
            if (composer is None or screen_working(footer) or ClaudeRuntime().pending_prompt(screen)
                    or "Press up to edit queued messages" in footer):
                return _defer(ctx, "Çoban composer not idle")
            last_paste = crud.last_bark_at(ctx.store)
            if (not InboxService.coban_is_idle(ctx) and last_paste is not None
                    and now - float(last_paste) < ctx.cfg.bubi.busy_bark_interval):
                return _defer(ctx, "waiting for the next bark batch")

        # A queued or partially pasted prompt can still submit later.
        ctx.store.put("coban.wake_attempt", attempt)
        try:
            if resume_background:
                # Claude requires a terminal and attaches after sending the positional prompt.
                tmux.tmux(
                    "new-window", "-d", "-n", "coban-wake", "-t", f"={ctx.ws.tmux_session}:",
                    "-c", str(ctx.ws.root),
                    "timeout", "--kill-after=2s", "10s", "claude", "--resume", session_id, "--", _WAKE_PROMPT,
                )
            else:
                tmux.paste(target, _WAKE_PROMPT)
        except (tmux.TmuxError, OSError):
            return _defer(ctx, "wake transport failed")
        crud.set_last_bark_at(ctx.store, str(now))
        return len(pending)


def flush_later(delay: float = 1.5) -> None:
    """Flush from a detached process (used from Çoban's Stop hook)."""
    subprocess.Popen(
        [
            sys.executable,
            "-c",
            f"import time; time.sleep({delay}); from coban.cli import main; "
            "import sys; sys.argv=['coban','inbox','flush']; main()",
        ],
        start_new_session=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
