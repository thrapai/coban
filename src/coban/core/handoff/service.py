"""Generate Çoban's session handoff from workspace state and verify it before /clear."""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime
from pathlib import Path
from tempfile import NamedTemporaryFile

from pydantic import ValidationError

from coban import gitops
from coban.config import ProjectDef
from coban.core.asks.service import AskService
from coban.core.context import Ctx
from coban.core.handoff.models import HandoffCheckResult
from coban.core.inbox.approvals import ApprovalRequest
from coban.core.inbox.service import InboxService
from coban.core.report.service import ReportService
from coban.core.sheep.service import SheepService
from coban.core.tasks.service import TaskService
from coban.core.usage import claude as claude_usage
from coban.core.usage.service import UsageService
from coban.store import Rec, tid

HANDOFF_REL_PATH = Path("memory/session-handoff.md")

AUTO_SECTIONS: tuple[str, ...] = (
    "Open tasks and live sheep",
    "Open owner asks",
    "Unacknowledged inbox",
    "Projects",
)
COBAN_SECTIONS: tuple[str, ...] = (
    "What we were doing",
    "Drafts in play",
    "Open questions to the owner",
    "Next steps",
    "Reminders",
)
REQUIRED_SECTIONS: tuple[str, ...] = (*AUTO_SECTIONS, *COBAN_SECTIONS)

_SECTION_PLACEHOLDERS: dict[str, str] = {
    "What we were doing": "<!-- Summarize the active goal, recent decisions, and current context. -->",
    "Drafts in play": '<!-- List one draft per bullet, e.g. "- Summary: `scratch/draft.md`" (or write "None"). -->',
    "Open questions to the owner": '<!-- List any open questions waiting on the owner (or write "None"). -->',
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
_INJECTED_TEXT = (
    "<system-reminder>", "<local-command-", "<command-", "<hook-", "<task-notification>",
    "<bash-input>", "<bash-stdout>", "<bash-stderr>",
)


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
        return bool(text) and not text.startswith(_INJECTED_TEXT)
    if isinstance(content, list):
        for block in content:
            if isinstance(block, dict) and block.get("type") == "text":
                raw = block.get("text")
                if isinstance(raw, str):
                    text = raw.strip()
                    if text and not text.startswith(_INJECTED_TEXT):
                        return True
    return False


def _has_tool_result(content: object) -> bool:
    return isinstance(content, list) and any(
        isinstance(block, dict) and block.get("type") == "tool_result" for block in content
    )


def _latest_coban_message_at(transcript: Path) -> float | None:
    previous_turn_ts: float | None = None
    current_turn_ts: float | None = None
    unresolved_tools: set[str] = set()
    ended_on_tool_result = False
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
            elif entry_type == "assistant" and message.get("model") != "<synthetic>":
                ts = _parse_timestamp(entry.get("timestamp"))
                if ts is not None:
                    current_turn_ts = ts if current_turn_ts is None else max(current_turn_ts, ts)
                unresolved_tools.update(_tool_use_ids(content))
                ended_on_tool_result = False

    # While a turn is still in progress (e.g. during a handoff/check tool call),
    # compare against Çoban's latest message before the prompt that opened it.
    if current_turn_ts is None or unresolved_tools or ended_on_tool_result:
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
        coban_values = {
            "What we were doing": what_we_were_doing,
            "Drafts in play": drafts,
            "Open questions to the owner": open_questions,
            "Next steps": next_steps,
            "Reminders": reminders,
        }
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
            supplied = coban_values[heading]
            body = supplied.strip() if supplied and supplied.strip() else _SECTION_PLACEHOLDERS[heading]
            blocks.append(f"## {heading}\n\n{body}")
        content = "\n\n".join(blocks) + "\n"

        path = HandoffService.handoff_path(ctx)
        path.parent.mkdir(parents=True, exist_ok=True)
        with NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as stream:
            temporary = Path(stream.name)
            try:
                stream.write(content)
                stream.close()
                temporary.replace(path)
            finally:
                temporary.unlink(missing_ok=True)
        return path

    @staticmethod
    def check(ctx: Ctx, *, transcript: Path | None = None) -> HandoffCheckResult:
        """Verify that the handoff file exists, has all sections filled, valid drafts, and is fresh."""
        path = HandoffService.handoff_path(ctx)
        if not path.is_file():
            return HandoffCheckResult(
                ok=False,
                path=path,
                problems=[f"Handoff file not found: {HANDOFF_REL_PATH}. Run `coban handoff write` first."],
            )
        sections = _parse_sections(path.read_text(encoding="utf-8"))
        problems: list[str] = []
        for heading in REQUIRED_SECTIONS:
            if heading not in sections:
                problems.append(f"Missing required section: {heading}")
            elif not _strip_comments(sections[heading]):
                problems.append(f"Required section is empty: {heading}")
        drafts_body = sections.get("Drafts in play")
        if drafts_body and _strip_comments(drafts_body):
            problems.extend(_check_drafts(ctx.ws.root, drafts_body))

        transcript_path = _resolve_transcript(ctx, transcript)
        if transcript_path is not None and transcript_path.is_file():
            latest_ts = _latest_coban_message_at(transcript_path)
            if latest_ts is not None and path.stat().st_mtime < latest_ts:
                problems.append(f"Handoff file {HANDOFF_REL_PATH} is older than the latest Çoban message.")
        return HandoffCheckResult(ok=not problems, path=path, problems=problems)
