"""Save, verify and resume Çoban's session handoff."""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time
from contextlib import suppress
from datetime import UTC, datetime
from pathlib import Path
from tempfile import NamedTemporaryFile

from pydantic import ValidationError

from coban import gitops, tmux
from coban.config import ProjectDef
from coban.core.asks.service import AskService
from coban.core.context import Ctx
from coban.core.errors import UserInputError
from coban.core.handoff.exchange import HANDOFF_PROMPT, INJECTED_TEXT, read_exchange
from coban.core.handoff.models import HandoffCheckResult
from coban.core.inbox.approvals import ApprovalRequest
from coban.core.inbox.service import InboxService
from coban.core.report.service import ReportService
from coban.core.sheep.service import SheepService
from coban.core.tasks.service import TaskService
from coban.core.usage import claude as claude_usage
from coban.core.usage.service import UsageService
from coban.locks import file_lock
from coban.store import Rec, tid

HANDOFF_REL_PATH = Path("memory/session-handoff.md")
_READY_TTL = 3600

AUTO_SECTIONS: tuple[str, ...] = (
    "Open tasks and live sheep",
    "Open owner asks",
    "Unacknowledged inbox",
    "Projects",
)
COBAN_SECTIONS: tuple[str, ...] = (
    "What we were doing",
    "Drafts in play",
    "Next steps",
    "Reminders",
)
_SECTION_PLACEHOLDERS: dict[str, str] = {
    "What we were doing": '<!-- List decisions in flight (or write "None"). -->',
    "Drafts in play": '<!-- List one draft per bullet, e.g. "- Summary: `scratch/draft.md`" (or write "None"). -->',
    "Next steps": "<!-- List the immediate next steps when resuming. -->",
    "Reminders": '<!-- List dated reminders, e.g. "2026-12-30: ..." (or write "None"). -->',
}

_NONE_SENTINELS = frozenset({
    "none", "none.", "(none)", "n/a", "no drafts", "no drafts.", "no drafts in play", "no drafts in play.",
})
_COMMENT_RE = re.compile(r"<!--.*?-->", re.DOTALL)
_BULLET_RE = re.compile(r"^\s*(?:[-*+]|\d+[.)])\s+")
_MD_LINK_RE = re.compile(r"\[[^\]]+\]\(([^)\s]+)\)")
_BACKTICK_RE = re.compile(r"`([^`]+)`")
_FILE_EXT_RE = re.compile(r"^[^/\s]+\.[A-Za-z][A-Za-z0-9]{0,7}$")


def _single_line(text: str, limit: int = 160) -> str:
    collapsed = " ".join(text.split())
    return collapsed if len(collapsed) <= limit else collapsed[: limit - 1] + "…"


def _format_tasks_and_sheep(ctx: Ctx) -> str:
    agents = ctx.ws.agents()
    tasks = TaskService.open_tasks(ctx.store)
    runs = SheepService.live_runs(ctx.store)
    lines: list[str] = ["### Open tasks"]
    if tasks:
        for task in tasks:
            label = ReportService.agent_label(ctx, task, agents)
            parts = [f"- **{tid(task.id)}** [{task.status}] `{task.project}` — {task.title} ({label})"]
            if task.branch:
                parts.append(f"branch `{task.branch}`")
            if task.depends_on:
                deps = ", ".join(tid(dep) for dep in task.depends_on)
                parts.append(f"after {deps}")
            lines.append(" · ".join(parts))
    else:
        lines.append("- None")

    lines.extend(["", "### Live sheep"])
    if runs:
        for run in runs:
            engine = ReportService.profile_label(run.get("profile"), run.runtime)
            lines.append(
                f"- **{run.name}** ({run.role}, {run.agent} / {engine}) on **{tid(run.task_id)}**: {run.state}"
            )
    else:
        lines.append("- None")
    return "\n".join(lines)


def _format_owner_asks(ctx: Ctx) -> str:
    asks = AskService.list_asks(ctx, all_=False)
    if not asks:
        return "- None"
    lines: list[str] = []
    for ask in asks:
        project = f" `{ask.project}`" if ask.project else ""
        lines.append(f"- **{ask.id}** [{ask.kind}]{project}: {ask.headline}")
    return "\n".join(lines)


def _format_inbox_item(item: Rec) -> str:
    qid = InboxService.qid(item.id)
    where = f" ({tid(item.task_id)})" if item.task_id else ""
    if item.kind == "approval":
        try:
            request = ApprovalRequest.model_validate_json(item.body)
            target = request.command or request.path or "(menu)"
            summary = f"{request.sheep}: {target}"
        except ValidationError:
            summary = _single_line(item.body)
    else:
        summary = _single_line(item.body)
    return f"- **{qid}** [{item.kind}]{where}: {summary}"


def _format_inbox(ctx: Ctx) -> str:
    items = InboxService.inbox(ctx.store, status="open")
    if not items:
        return "- None"
    return "\n".join(_format_inbox_item(item) for item in items)


def _project_sync_status(repo: Path, checkout: str) -> str:
    remote_ref = gitops.git(repo, "rev-parse", "--abbrev-ref", "@{u}", check=False)
    if not remote_ref and checkout != "HEAD":
        candidate = f"origin/{checkout}"
        if gitops.ok(repo, "show-ref", "--verify", "--quiet", f"refs/remotes/{candidate}"):
            remote_ref = candidate
    if remote_ref:
        counts = gitops.git(repo, "rev-list", "--left-right", "--count", f"{remote_ref}...HEAD", check=False)
        parts = counts.split()
        if len(parts) == 2 and all(part.isdigit() for part in parts):
            behind, ahead = int(parts[0]), int(parts[1])
            if ahead == 0 and behind == 0:
                return f"in sync with `{remote_ref}` (pushed)"
            return f"ahead {ahead}, behind {behind} vs `{remote_ref}`"
        return f"tracking `{remote_ref}`"
    if gitops.ok(repo, "show-ref", "--verify", "--quiet", "refs/remotes/origin/HEAD"):
        ahead = gitops.git(repo, "rev-list", "--count", "origin/HEAD..HEAD", check=False) or "?"
        return f"local only (not pushed; ahead {ahead} vs `origin/HEAD`)"
    return "local only (no origin tracking branch)"


def _format_project(ctx: Ctx, project: ProjectDef) -> str:
    repo = ctx.ws.project_path(project)
    if not gitops.is_repo(repo):
        return f"- **{project.name}**: target `{project.target}`, checkout missing at `{repo}`"
    try:
        checkout = gitops.current_branch(repo)
        sync = _project_sync_status(repo, checkout)
        dirty = ", dirty working tree" if not gitops.is_clean(repo) else ""
    except gitops.GitError as exc:
        return f"- **{project.name}**: target `{project.target}`, git error: {_single_line(str(exc))}"
    return f"- **{project.name}**: target `{project.target}`, checkout `{checkout}`, {sync}{dirty}"


def _format_projects(ctx: Ctx) -> str:
    if not ctx.cfg.projects:
        return "- None"
    return "\n".join(_format_project(ctx, project) for project in ctx.cfg.projects)


def _parse_sections(content: str) -> dict[str, str]:
    sections: dict[str, list[str]] = {}
    current: str | None = None
    for line in content.splitlines():
        if line.startswith("## "):
            current = line[3:].strip()
            sections.setdefault(current, [])
        elif current is not None:
            sections[current].append(line)
    return {heading: "\n".join(lines) for heading, lines in sections.items()}


def _strip_comments(text: str) -> str:
    return _COMMENT_RE.sub("", text).strip()


def _looks_like_path(token: str) -> bool:
    if not token or "://" in token:
        return False
    if token.startswith(("~/", "./", "../", "/")) or "/" in token:
        return True
    return bool(_FILE_EXT_RE.match(token))


def _split_draft_entries(body: str) -> list[str]:
    entries: list[str] = []
    base_indent: int | None = None
    for raw_line in _strip_comments(body).splitlines():
        if not raw_line.strip():
            continue
        indent = len(raw_line) - len(raw_line.lstrip())
        bullet_match = _BULLET_RE.match(raw_line)
        if bullet_match:
            if base_indent is None or indent <= base_indent:
                base_indent = indent
                entries.append(raw_line[bullet_match.end():].strip())
            elif entries:
                entries[-1] = f"{entries[-1]}\n{raw_line.strip()}"
            else:
                entries.append(raw_line[bullet_match.end():].strip())
        elif entries and indent > (base_indent or 0):
            entries[-1] = f"{entries[-1]}\n{raw_line.strip()}"
        else:
            entries.append(raw_line.strip())
    return entries


def _has_file_extension(token: str) -> bool:
    if not token or "://" in token:
        return False
    name = token.rsplit("/", 1)[-1]
    return bool(_FILE_EXT_RE.match(name))


def _extract_draft_paths(entry: str) -> tuple[list[str], list[str]]:
    explicit_paths: list[str] = []
    fallback_paths: list[str] = []

    def _collect_marked(match: re.Match[str]) -> str:
        target = match.group(1).strip()
        if _has_file_extension(target):
            explicit_paths.append(target)
        elif _looks_like_path(target):
            fallback_paths.append(target)
        return " "

    remainder = _MD_LINK_RE.sub(_collect_marked, entry)
    remainder = _BACKTICK_RE.sub(_collect_marked, remainder)

    for raw in remainder.split():
        cleaned = raw.lstrip("()[]{}<>'\"").rstrip("()[]{}<>'\".,;:!?")
        if _looks_like_path(cleaned):
            fallback_paths.append(cleaned)

    return list(dict.fromkeys(explicit_paths)), list(dict.fromkeys(fallback_paths))


def _draft_exists(ws_root: Path, raw_path: str) -> bool:
    candidate = Path(raw_path).expanduser()
    resolved = candidate if candidate.is_absolute() else ws_root / candidate
    return resolved.is_file()


def _check_drafts(ws_root: Path, body: str) -> list[str]:
    problems: list[str] = []
    for entry in _split_draft_entries(body):
        first_line = entry.splitlines()[0].strip()
        if not first_line or entry.strip().casefold() in _NONE_SENTINELS:
            continue
        explicit_paths, fallback_paths = _extract_draft_paths(entry)
        if explicit_paths:
            for raw_path in explicit_paths:
                if not _draft_exists(ws_root, raw_path):
                    problems.append(f"Draft file not found on disk: {raw_path}")
            continue
        if not fallback_paths:
            problems.append(f"Draft entry has no file path: {first_line}")
            continue
        if not any(_draft_exists(ws_root, raw_path) for raw_path in fallback_paths):
            problems.append(f"Draft file not found on disk: {fallback_paths[0]}")
    return problems


def _parse_timestamp(value: object) -> float | None:
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str) and value.strip():
        try:
            dt = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
        except ValueError:
            return None
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=UTC)
        return dt.timestamp()
    return None


def _tool_use_ids(content: object) -> list[str]:
    if not isinstance(content, list):
        return []
    ids: list[str] = []
    for index, block in enumerate(content):
        if isinstance(block, dict) and block.get("type") == "tool_use":
            tool_id = block.get("id")
            ids.append(tool_id if isinstance(tool_id, str) and tool_id else f"__anon_{index}")
    return ids


def _tool_result_ids(content: object) -> list[str]:
    if not isinstance(content, list):
        return []
    return [
        tool_id for block in content
        if isinstance(block, dict)
        and block.get("type") == "tool_result"
        and isinstance(tool_id := block.get("tool_use_id"), str)
        and tool_id
    ]


def _opens_turn(content: object) -> bool:
    if isinstance(content, str):
        text = content.strip()
        return bool(text) and not text.startswith(INJECTED_TEXT)
    if isinstance(content, list):
        for block in content:
            if isinstance(block, dict) and block.get("type") == "text":
                raw = block.get("text")
                if isinstance(raw, str):
                    text = raw.strip()
                    if text and not text.startswith(INJECTED_TEXT):
                        return True
    return False


def _has_tool_result(content: object) -> bool:
    return isinstance(content, list) and any(
        isinstance(block, dict) and block.get("type") == "tool_result" for block in content
    )


def _latest_coban_message_at(transcript: Path, ready_at: float | None) -> float | None:
    previous_turn_ts: float | None = None
    current_turn_ts: float | None = None
    unresolved_tools: set[str] = set()
    ended_on_tool_result = False
    ready_in_turn = False
    try:
        stream = transcript.open(encoding="utf-8")
    except OSError:
        return None
    with stream:
        for line in stream:
            try:
                entry = json.loads(line)
            except ValueError:
                continue
            if (
                not isinstance(entry, dict)
                or entry.get("isMeta")
                or entry.get("isCompactSummary")
                or entry.get("isSidechain")
                or not isinstance(message := entry.get("message"), dict)
            ):
                continue
            entry_type = entry.get("type")
            content = message.get("content")
            if entry_type == "user":
                if _has_tool_result(content):
                    unresolved_tools.difference_update(_tool_result_ids(content))
                    ended_on_tool_result = True
                if _opens_turn(content):
                    if current_turn_ts is not None:
                        previous_turn_ts = (
                            current_turn_ts if previous_turn_ts is None else max(previous_turn_ts, current_turn_ts)
                        )
                    current_turn_ts = None
                    unresolved_tools.clear()
                    ended_on_tool_result = False
                    ready_in_turn = False
            elif entry_type == "assistant" and message.get("model") != "<synthetic>":
                ts = _parse_timestamp(entry.get("timestamp"))
                if ts is not None:
                    current_turn_ts = ts if current_turn_ts is None else max(current_turn_ts, ts)
                tools = _tool_use_ids(content)
                unresolved_tools.update(tools)
                if tools and ready_at is not None and isinstance(content, list):
                    commands = [
                        block.get("input", {}).get("command", "")
                        for block in content
                        if isinstance(block, dict) and block.get("type") == "tool_use"
                        and block.get("name") == "Bash" and isinstance(block.get("input"), dict)
                    ]
                    ready_in_turn = (
                        len(tools) == 1 and len(commands) == 1 and isinstance(commands[0], str)
                        and bool(re.search(r"(?:^|[\s/])handoff\.sh\s+ready(?:\s|$)", commands[0]))
                        and ts is not None and ts <= ready_at
                    )
                ended_on_tool_result = False

    # The final reply after a successful ready call belongs to the handoff turn.
    if current_turn_ts is None or unresolved_tools or ended_on_tool_result or ready_in_turn:
        return previous_turn_ts
    return current_turn_ts if previous_turn_ts is None else max(previous_turn_ts, current_turn_ts)


def _resolve_transcript(ctx: Ctx, transcript: Path | None) -> Path | None:
    if transcript is not None:
        return transcript
    run = UsageService.coban_run(ctx)
    if run is not None:
        if run.usage_path:
            return Path(run.usage_path)
        found = claude_usage.find_transcript(run)
        if found is not None:
            return found
    cached = ctx.ws.root / ".cache/handoff-transcript"
    if cached.is_file():
        value = cached.read_text(encoding="utf-8").strip()
        if value:
            return Path(value)
    return None


def _atomic_write(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as stream:
        temporary = Path(stream.name)
        try:
            stream.write(content)
            stream.close()
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)


def _log(cache: Path, message: str) -> None:
    log = cache / "handoff.log"
    with file_lock(cache / "handoff.log.lock"):
        log.touch(mode=0o600, exist_ok=True)
        with log.open("ab") as stream:
            stamp = datetime.now().astimezone().isoformat(timespec="seconds")
            stream.write(f"[{stamp}] {message}\n".encode())
            size = stream.tell()
        if size > 200_000:
            with log.open("rb") as stream:
                stream.seek(-200_000, os.SEEK_END)
                stream.readline()
                tail = stream.read().decode("utf-8", errors="replace")
            _atomic_write(log, tail)


def _state_path(ctx: Ctx) -> Path:
    return ctx.ws.runtime_dir / "coban/handoff-state"


def _set_state(ctx: Ctx, state: str, reason: str = "") -> None:
    line = f"{state} — {' '.join(reason.split())}" if reason else state
    _atomic_write(_state_path(ctx), f"{line}\n")
    _log(ctx.ws.root / ".cache", line)


def _fresh_marker(marker: Path) -> str:
    try:
        value = marker.read_text().strip()
        return value if 0 <= time.time() - float(value) <= _READY_TTL else ""
    except (FileNotFoundError, ValueError):
        return ""


def _pane(ctx: Ctx, origin: str = "") -> str:
    panes = tmux.tmux("list-panes", "-t", InboxService.coban_target(ctx),
                      "-F", "#{pane_id}\t#{pane_dead}\t#{pane_title}", check=False)
    for line in panes.splitlines():
        pane, dead, title = line.split("\t", 2)
        if dead == "0" and title != "flock" and (not origin or origin == pane):
            return pane
    raise UserInputError("Çoban pane not found")


def _display(message: str, pane: str = "") -> None:
    target = ("-t", pane) if pane else ()
    tmux.tmux("display-message", *target, "-d", "10000", "--", message, check=False)


def _notes(reminders: str | None, questions: str | None) -> str:
    pending = questions.strip() if questions else ""
    parts = [reminders.strip()] if reminders and reminders.strip() else []
    cleaned = _strip_comments(pending).casefold()
    if cleaned and cleaned not in _NONE_SENTINELS:
        parts.append(f"### Questions for the owner\n\n{pending}")
    return "\n\n".join(parts)


class HandoffService:
    """Own writing and validating Çoban's workspace handoff file."""

    @staticmethod
    def handoff_path(ctx: Ctx) -> Path:
        """Locate the workspace's single session handoff file."""
        return ctx.ws.root / HANDOFF_REL_PATH

    @staticmethod
    def write(
        ctx: Ctx,
        *,
        what_we_were_doing: str | None = None,
        drafts: str | None = None,
        open_questions: str | None = None,
        next_steps: str | None = None,
        reminders: str | None = None,
    ) -> Path:
        """Generate the handoff file from coban state plus optional Çoban-filled sections."""
        return HandoffService._write(ctx, {
            "What we were doing": what_we_were_doing,
            "Drafts in play": drafts,
            "Next steps": next_steps,
            "Reminders": _notes(reminders, open_questions),
        })

    @staticmethod
    def _write(ctx: Ctx, coban_values: dict[str, str | None]) -> Path:
        auto_values = {
            "Open tasks and live sheep": _format_tasks_and_sheep(ctx),
            "Open owner asks": _format_owner_asks(ctx),
            "Unacknowledged inbox": _format_inbox(ctx),
            "Projects": _format_projects(ctx),
        }
        generated_at = datetime.now(UTC).isoformat(timespec="seconds")
        blocks = [f"# Session handoff\n\n_Generated: {generated_at}_"]
        for heading in AUTO_SECTIONS:
            blocks.append(f"## {heading}\n\n{auto_values[heading]}")
        for heading in COBAN_SECTIONS:
            supplied = coban_values.get(heading)
            body = supplied.strip() if supplied and supplied.strip() else _SECTION_PLACEHOLDERS[heading]
            blocks.append(f"## {heading}\n\n{body}")
        path = HandoffService.handoff_path(ctx)
        _atomic_write(path, "\n\n".join(blocks) + "\n")
        return path

    @staticmethod
    def check(ctx: Ctx, *, transcript: Path | None = None, ready_at: float | None = None) -> HandoffCheckResult:
        """Verify that the handoff notes are complete and fresh and that draft files exist."""
        path = HandoffService.handoff_path(ctx)
        if not path.is_file():
            return HandoffCheckResult(
                ok=False,
                path=path,
                problems=[f"Handoff file not found: {HANDOFF_REL_PATH}. Run `coban handoff write` first."],
            )
        sections = _parse_sections(path.read_text(encoding="utf-8"))
        problems: list[str] = []
        for heading in COBAN_SECTIONS:
            if heading not in sections:
                problems.append(f"Missing required section: {heading}")
            elif not _strip_comments(sections[heading]):
                problems.append(f"Required section is empty: {heading}")
        drafts_body = sections.get("Drafts in play")
        if drafts_body and _strip_comments(drafts_body):
            problems.extend(_check_drafts(ctx.ws.root, drafts_body))

        transcript_path = _resolve_transcript(ctx, transcript)
        if transcript_path is not None and transcript_path.is_file():
            latest_ts = _latest_coban_message_at(transcript_path, ready_at)
            if latest_ts is not None and path.stat().st_mtime < latest_ts:
                problems.append(f"Handoff file {HANDOFF_REL_PATH} is older than the latest Çoban message.")
        return HandoffCheckResult(ok=not problems, path=path, problems=problems)

    @staticmethod
    def status(ctx: Ctx) -> str:
        """Read the sidebar's current handoff status line."""
        try:
            return _single_line(_state_path(ctx).read_text())
        except OSError:
            return ""

    @staticmethod
    def prepare(
        ctx: Ctx, *, automatic: bool = False, transcript: Path | None = None, owner_prompt: str | None = None,
    ) -> str:
        """Request a handoff and return the prompt for a threshold-triggered turn."""
        cache = ctx.ws.root / ".cache"
        marker = cache / "handoff-ready"
        asked = cache / "handoff-ready.asked"
        with file_lock(cache / "handoff-ready.lock"):
            if automatic and asked.is_file() and time.time() - asked.stat().st_mtime <= _READY_TTL:
                return ""
            trigger = cache / "handoff-trigger"
            cached_transcript = cache / "handoff-transcript"
            for path in (marker, asked, cache / "handoff-exchange.pending", cached_transcript, trigger):
                path.unlink(missing_ok=True)
            if automatic and transcript is not None:
                _atomic_write(cached_transcript, f"{transcript}\n")
                if owner_prompt is not None:
                    _atomic_write(trigger, owner_prompt)
            asked.touch()
            _set_state(ctx, "saving")
            close_asks = "close owner asks you acted on with coban ask-owner done, " if ctx.cfg.ui.owner_asks else ""
            prompt = (
                f"{HANDOFF_PROMPT} run coban handoff write (or write_handoff), "
                f"fill in Çoban's sections in {HANDOFF_REL_PATH}, {close_asks}then run scripts/handoff.sh ready "
                "as your last action. End your turn after saving the handoff."
            )
            if automatic:
                return prompt
            pane = ""
            try:
                pane = _pane(ctx)
                tmux.tmux("send-keys", "-t", pane, "-l", prompt, ";", "send-keys", "-t", pane, "Enter")
                _display("Asked Çoban to save a handoff", pane)
            except (UserInputError, tmux.TmuxError, OSError) as exc:
                asked.unlink(missing_ok=True)
                reason = "Could not ask Çoban to save a handoff"
                _set_state(ctx, "failed", reason)
                _display(reason, pane)
                raise UserInputError(reason) from exc
        return ""

    @staticmethod
    def stage_exchange(ctx: Ctx, transcript: Path) -> None:
        """Preserve the previous owner exchange when a manual handoff turn starts."""
        cache = ctx.ws.root / ".cache"
        with file_lock(cache / "handoff-ready.lock"):
            if not (cache / "handoff-ready.asked").is_file():
                return
            _atomic_write(cache / "handoff-transcript", f"{transcript}\n")
            if transcript.is_file() and (content := read_exchange(transcript)):
                _atomic_write(cache / "handoff-exchange.pending", content)

    @staticmethod
    def ready(ctx: Ctx) -> str:
        """Check the notes before arming a restart at the end of the turn."""
        cache = ctx.ws.root / ".cache"
        marker = cache / "handoff-ready"
        with file_lock(cache / "handoff-ready.lock"):
            if not (cache / "handoff-ready.asked").is_file():
                raise UserInputError("Start a handoff with Ctrl-b H.")
            _set_state(ctx, "checking")
            cached = cache / "handoff-transcript"
            transcript = Path(cached.read_text().strip()) if cached.is_file() else None
            result = HandoffService.check(ctx, transcript=transcript)
            if not result.ok:
                marker.unlink(missing_ok=True)
                _set_state(ctx, "failed", " · ".join(result.problems))
                raise UserInputError(
                    "\n".join([
                        *result.problems,
                        f"Handoff is incomplete. Fix {HANDOFF_REL_PATH} and run scripts/handoff.sh ready again.",
                    ])
                )
            pending, exchange = cache / "handoff-exchange.pending", cache / "handoff-exchange.txt"
            trigger = cache / "handoff-trigger"
            if pending.is_file():
                pending.replace(exchange)
            elif not marker.is_file():
                exchange.unlink(missing_ok=True)
                if transcript is not None and transcript.is_file() and trigger.is_file() and (
                    content := read_exchange(transcript, owner_prompt=trigger.read_text(encoding="utf-8"))
                ):
                    _atomic_write(exchange, content)
            _atomic_write(marker, f"{time.time()}\n")
            _log(cache, "ready marker saved")
        return "Handoff saved. Coban will restart Çoban when this turn ends."

    @staticmethod
    def on_stop(ctx: Ctx, transcript: Path | None = None) -> None:
        """Schedule a restart outside the Claude process that is running the Stop hook."""
        cache = ctx.ws.root / ".cache"
        if not (cache / "handoff-ready.asked").is_file() or not (ready := _fresh_marker(cache / "handoff-ready")):
            return
        if not os.environ.get("TMUX_PANE"):
            _set_state(ctx, "failed", "Stop hook could not identify the Çoban pane")
            return
        args = [sys.executable, "-m", "coban", "handoff", "_run", "restart", "--expected", ready]
        if transcript is not None:
            args += ["--transcript", str(transcript)]
        try:
            _log(cache, "Stop hook queued restart")
            subprocess.Popen(
                args, cwd=ctx.ws.root, start_new_session=True, stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
        except OSError as exc:
            reason = "Could not start the handoff worker"
            _set_state(ctx, "failed", reason)
            _display(reason)
            raise UserInputError(reason) from exc

    @staticmethod
    def restart(ctx: Ctx, *, expected: str = "", transcript: Path | None = None) -> None:
        """Recheck the saved handoff and replace Çoban in the same tmux pane."""
        from coban.core.up.service import UpService

        if expected:
            # Give the Stop hook time to return before tmux terminates the old process.
            time.sleep(1)
        cache = ctx.ws.root / ".cache"
        marker, asked = cache / "handoff-ready", cache / "handoff-ready.asked"
        with file_lock(cache / "handoff-ready.lock", blocking=False) as acquired:
            if not acquired:
                return
            ready = _fresh_marker(marker)
            if expected and (ready != expected or not asked.is_file()):
                return
            if not ready:
                _display("No fresh handoff yet. Press Ctrl-b H to request one.")
                return
            pane = ""
            try:
                asked.unlink(missing_ok=True)
                _set_state(ctx, "checking")
                pane = _pane(ctx, os.environ.get("TMUX_PANE", "") if expected else "")
                result = HandoffService.check(ctx, transcript=transcript, ready_at=float(ready))
                if not result.ok:
                    raise UserInputError(" · ".join(result.problems))
                sections = _parse_sections(result.path.read_text())
                HandoffService._write(ctx, {
                    **sections,
                    "Reminders": _notes(sections.get("Reminders"), sections.get("Open questions to the owner")),
                })
                prompt = (
                    f"Resume from {HANDOFF_REL_PATH}, review owner asks with coban ask-owner list, "
                    "start background coban inbox wait, handle anything pending, then give me a short status."
                )
                if (cache / "handoff-exchange.txt").is_file():
                    prompt = f"Quote .cache/handoff-exchange.txt verbatim first. {prompt}"
                if expected and not InboxService.coban_is_idle(ctx):
                    raise UserInputError("Çoban started another turn. Press Ctrl-b K to restart.")
                _set_state(ctx, "restarting")
                _display("Restarting Çoban", pane)
                UpService.restart_coban(ctx, pane, prompt)
                marker.unlink()
                (cache / "handoff-transcript").unlink(missing_ok=True)
                (cache / "handoff-trigger").unlink(missing_ok=True)
                _set_state(ctx, "resumed")
                _display("Çoban resumed", pane)
            except (UserInputError, tmux.TmuxError, OSError) as exc:
                reason = str(exc)
                _set_state(ctx, "failed", reason)
                with suppress(OSError):
                    _display(f"Handoff failed: {_single_line(reason)}", pane)
                raise UserInputError(reason) from exc
