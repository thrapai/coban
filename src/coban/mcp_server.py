"""MCP server for Çoban (the user's Claude Code session). Same operations as the CLI."""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import asdict
from difflib import get_close_matches
from functools import wraps
from inspect import signature
from typing import Any, Protocol

try:  # mcp 2.x
    from mcp.server.mcpserver import MCPServer
    from mcp.server.mcpserver.exceptions import ToolError
except ImportError:  # mcp 1.x
    from mcp.server.fastmcp import FastMCP as MCPServer
    from mcp.server.fastmcp.exceptions import ToolError  # ty: ignore[import-not-found]

from coban import STARTED_INSTALL
from coban.core.agents.service import AgentService
from coban.core.asks.service import AskService
from coban.core.context import Ctx
from coban.core.dispatch.service import DispatchService
from coban.core.doctor.service import DoctorService
from coban.core.feedback.service import FeedbackService, ReportKind
from coban.core.handoff.service import HANDOFF_REL_PATH, HandoffService
from coban.core.inbox.service import InboxService
from coban.core.mcp.service import McpService, McpSession
from coban.core.merge.service import MergeService
from coban.core.profiles.service import ProfileService
from coban.core.projects.service import ProjectService
from coban.core.report.service import ReportService
from coban.core.scratch.service import ScratchService
from coban.core.sheep.service import SheepService
from coban.core.shot.models import ShotOptions
from coban.core.shot.service import ShotService
from coban.core.tasks.service import TaskService
from coban.core.usage.service import UsageService
from coban.core.workflows.service import WorkflowService
from coban.store import parse_qid, parse_tid, tid

handlers: dict[str, Callable[..., str]] = {}
session = McpSession(surface={})


class _CobanMcpServer(MCPServer):
    async def call_tool(self, name: str, arguments: dict[str, Any], *args: Any, **kwargs: Any) -> Any:
        """Reject unknown keys before the SDK discards them during validation."""
        handler = handlers.get(name)
        if handler is not None:
            parameters = signature(handler).parameters
            unknown = next((key for key in arguments if key not in parameters), None)
            if unknown is not None:
                matches = get_close_matches(unknown, parameters, n=1)
                if not matches and "_" in unknown:
                    # A documented argument can match a phrase such as "depends on".
                    phrase = unknown.replace("_", " ")
                    doc_lines = (handler.__doc__ or "").splitlines()
                    descriptions = dict(line.strip().split(" = ", 1) for line in doc_lines if " = " in line)
                    matches = [param for param in parameters if phrase in descriptions.get(f"`{param}`", "")]
                suggestion = f" (did you mean {matches[0]!r}?)" if matches else ""
                valid = ", ".join(parameters) or "none"
                raise ToolError(f"{name}: unknown argument {unknown!r}{suggestion}. Valid arguments: {valid}")
        return await super().call_tool(name, arguments, *args, **kwargs)


server = _CobanMcpServer("coban", instructions=(
    "Tools to run Çoban's flock: tasks, sheep (worker agents), owner asks, inbox, reviews and merges. "
    "Prefer these over shelling out to `coban`."
))


class _Tool(Protocol):
    __name__: str

    def __call__(self, *args: Any, **kwargs: Any) -> str: ...


def _tool(function: _Tool) -> Callable[..., str]:
    handlers[function.__name__] = function
    tool_signature = signature(function)
    session.surface[function.__name__] = str(tool_signature)

    @wraps(function)
    def call(*args: Any, **kwargs: Any) -> str:
        bound = tool_signature.bind(*args, **kwargs)
        try:
            return McpService.call(session, function.__name__, bound.arguments, function)
        except Exception as exc:
            raise ToolError(McpService.error_message(exc)) from exc

    server.tool()(call)
    return call


def _c() -> Ctx:
    return Ctx.open()


@_tool
def doctor() -> str:
    """Check machine and workspace readiness and return grouped diagnostics and repair commands."""
    return json.dumps(asdict(DoctorService.check()), indent=2)


@_tool
def report(
    kind: ReportKind, title: str, description: str, happened: str = "", expected: str = "", steps: str = "",
    dry_run: bool = False, confirmation: str | None = None,
) -> str:
    """Draft feedback about Coban itself. For bugs, supply happened, expected and steps.

    Show the owner the full title and body and ask for an explicit yes before calling again
    with the same fields and the returned confirmation code. If a changed preview is returned,
    show it and ask again. Dry runs only return the draft. Share the returned URL with the owner.
    """
    draft = FeedbackService.draft(kind, title, description, happened, expected, steps)
    if dry_run:
        return json.dumps({"status": "preview", **asdict(draft)})
    if confirmation != draft.confirmation:
        return json.dumps({"status": "confirmation_required", **asdict(draft), "confirmation": draft.confirmation})
    submission = FeedbackService.submit(draft)
    return json.dumps(asdict(submission))


@_tool
def status() -> str:
    """The flock right now: live sheep, open tasks, inbox, Bubi's last pass."""
    return json.dumps(asdict(ReportService.status(_c())), indent=2)


@_tool
def usage(since: str | None = None, project: str | None = None, task: str | None = None,
          by: str = "runtime,model", runtime: str | None = None, model: str | None = None,
          role: str | None = None, week: bool = False, profile: str | None = None) -> str:
    """Recorded tokens. Group by runtime, profile, model, agent, role, task, project, day, week or month (comma list).

    since accepts durations such as 7d, using UTC days. NULL totals mean unavailable usage;
    unknown_runs marks groups that include runs without usage. Cached input is counted once.
    Returns rows and totals; time groups include cumulative_total. Filters use exact equality.
    week summarizes the UTC ISO week containing the since start, or the current week,
    with runtime/role rows, top_tasks (up to five), and totals.
    """
    return json.dumps(UsageService.report(
        _c(), by, since, project, parse_tid(task) if task else None,
        runtime, model, role, week, profile=profile,
    ), indent=2)


@_tool
def list_tasks(status: str | None = None, project: str | None = None,
               full: bool = False) -> str:
    """List open tasks in short form; full adds owns, body and summary.

    status accepts a comma list (e.g. 'todo,running') or 'all' to include finished tasks.
    """
    c = _c()
    return json.dumps([asdict(task) for task in
                       ReportService.list_tasks(c, status, project, full)], indent=2)


@_tool
def get_task(task: str) -> str:
    """Read one task with its worktree, usage, decisions, post-merge note and screenshots."""
    c = _c()
    return json.dumps(asdict(ReportService.get_task(c, parse_tid(task))), indent=2)


@_tool
def shot(
    task: str, url: str, widths: list[int] | None = None, selector: str | None = None,
    wait_for: str | None = None, name: str = "shot", steps: list[str] | None = None,
) -> str:
    """Capture PNGs of a task's local preview, optionally after click, fill, press or wait steps."""
    options = ShotOptions.from_args(url, widths, selector, wait_for, name, steps)
    return json.dumps(ShotService.capture(_c(), parse_tid(task), options), indent=2)


@_tool
def create_task(project: str, title: str, body: str = "", agent: str | None = None,
                owns: list[str] | None = None, after: list[str] | None = None,
                dispatch_now: bool = False, effort: str | None = None,
                review_effort: str | None = None, then: str | None = None, runtime: str | None = None,
                review_runtime: str | None = None, profile: str | None = None,
                review_profile: str | None = None) -> str:
    """Create a draft; dispatch_now releases it and starts it if ready.
    `owns` = file patterns this task may edit (defaults to the agent's).
    `after` = task ids it depends on. `profile` and `review_profile` override the worker
    and reviewer runtime profiles independently. `effort` and `review_effort` override the worker
    and reviewer defaults (none, low, medium, high, xhigh, max), validated against the resolved profile.
    `runtime` and `review_runtime` remain as deprecated aliases.
    `then` = follow-up for Çoban after merge."""
    c = _c()
    t = TaskService.create(
        c, project, title, body, agent, owns,
        [parse_tid(a) for a in after or []],
        effort=effort, review_effort=review_effort, then_note=then,
        runtime=runtime, review_runtime=review_runtime,
        profile=profile, review_profile=review_profile,
    )
    out = f"Created {tid(t.id)}"
    if dispatch_now:
        out += "\n" + "\n".join(DispatchService.dispatch(c, only=t.id))
    return out


@_tool
def edit_task(task: str, title: str | None = None, body: str | None = None,
              agent: str | None = None, owns: list[str] | None = None,
              effort: str | None = None, review_effort: str | None = None,
              after: list[str] | None = None, then: str | None = None, runtime: str | None = None,
              review_runtime: str | None = None, add_owns: list[str] | None = None,
              profile: str | None = None, review_profile: str | None = None) -> str:
    """Edit a task. Launch settings change only while draft/todo/blocked/failed.
    `add_owns` = patterns to append, even during work or review. Use separately from `owns`.
    Exclusion patterns and overlaps with another task's active claims are refused.
    `profile` / `review_profile` = worker/reviewer profile overrides; pass empty text or default to clear.
    effort/review_effort: none, low, medium, high, xhigh, max, or default to clear the override.
    `after` = task ids it depends on; pass an empty list to clear them.
    `then` = follow-up for Çoban after merge; pass empty text to clear it.
    `runtime` / `review_runtime` = deprecated runtime overrides; pass empty text to clear.
    Omitted parameters leave existing values unchanged.
    """
    t = TaskService.edit(
        _c(), parse_tid(task), title=title, body=body, agent=agent, owns=owns, add_owns=add_owns,
        depends_on=[parse_tid(dependency) for dependency in after] if after is not None else None,
        effort=effort, review_effort=review_effort, then_note=then,
        runtime=runtime, review_runtime=review_runtime,
        profile=profile, review_profile=review_profile,
    )
    return json.dumps(asdict(ReportService.task_row(t)), indent=2)


@_tool
def cancel_task(task: str) -> str:
    """Cancel a task and stop its sheep."""
    cancelled = TaskService.cancel(_c(), parse_tid(task))
    return f"Cancelled {tid(cancelled.id)}" + (
        f"; {cancelled.cleanup_message}" if cancelled.cleanup_message else "")


@_tool
def retry_task(
    task: str,
    runtime: str | None = None,
    profile: str | None = None,
    review_profile: str | None = None,
) -> str:
    """Retry a blocked or failed task, optionally setting worker/reviewer profile overrides."""
    t = TaskService.retry(_c(), parse_tid(task), runtime=runtime, profile=profile, review_profile=review_profile)
    return f"{tid(t.id)} is {t.status}"


@_tool
def dispatch(
    task: str | list[str] | None = None,
    runtime: str | None = None,
    profile: str | None = None,
    review_profile: str | None = None,
) -> str:
    """Release one task ID or a list and start ready tasks; omitted skips drafts.

    Set `profile` / `review_profile` (or deprecated `runtime`) to save overrides on the selected tasks.
    """
    selected = [task] if isinstance(task, str) else task
    return "\n".join(DispatchService.dispatch(
        _c(),
        only=[parse_tid(t) for t in selected] if selected is not None else None,
        runtime=runtime,
        profile=profile,
        review_profile=review_profile,
    )) or "Nothing ready."


@_tool
def run_workflow(name: str, project: str, goal: str, dispatch_now: bool = False) -> str:
    """Create workflow drafts; dispatch_now=True releases and dispatches them."""
    c = _c()
    created = WorkflowService.run(c, name, project, goal, dispatch_now=dispatch_now)
    out = [f"Created {tid(t.id)} [{t.agent}] {t.title}" for t in created]
    if dispatch_now:
        out += DispatchService.dispatch(c)
    return "\n".join(out)


@_tool
def ask_owner(
    kind: str, headline: str, text: str, project: str | None = None,
    options: list[dict[str, Any]] | None = None, recommended: str | None = None,
    questions: list[dict[str, Any]] | None = None,
) -> str:
    """Record an owner ask of kind decide, test, approve or merge. The headline is at most 60 characters.

    An option is an object with label, optional one-line description and optional recommended (true).
    You can also name one recommended label with recommended. Omitted options give Yes and No
    (Done for tests). Pass an empty options list for an open-ended question. Chat is always available.
    To group up to four related questions, pass questions as objects with text and options.
    In a group, top-level text provides context and options belong to their questions.
    """
    ask = AskService.add(Ctx.open(sync_markdown=False), kind, headline, text, project=project,
                         options=options, recommended=recommended, questions=questions)
    return ask.model_dump_json()


@_tool
def list_owner_asks(all: bool = False) -> str:
    """List open owner asks with their choices. Set all to include parked, answered and closed asks."""
    asks = AskService.list_asks(Ctx.open(sync_markdown=False), all_=all)
    return json.dumps([ask.model_dump() for ask in asks], ensure_ascii=False)


@_tool
def close_owner_ask(id: str) -> str:
    """Close an owner ask (A-n) after acting on the answer."""
    return f"Closed {AskService.done(Ctx.open(sync_markdown=False), [id])} owner ask(s)."


@_tool
def park_owner_ask(id: str, parked: bool = True) -> str:
    """Set aside an owner ask (A-n), or pass parked=false to bring it back."""
    count = AskService.park(Ctx.open(sync_markdown=False), [id], parked)
    return f"{'Parked' if parked else 'Unparked'} {count} owner ask(s)."


@_tool
def read_inbox(include_handled: bool = False) -> str:
    """Questions, permission approval requests, barks and answers from the owner."""
    items = InboxService.read(_c(), include_handled=include_handled)
    return "\n".join(line for _, line in items) or "Inbox is empty."


@_tool
def reply(question_id: str, answer: str) -> str:
    """Answer a sheep's question (Q-n). The answer is typed into its session."""
    return InboxService.reply(_c(), parse_qid(question_id), answer)


@_tool
def approve(id: str) -> str:
    """Approve the currently visible permission request (Q-n) once."""
    return InboxService.answer_approval(_c(), parse_qid(id))


@_tool
def deny(id: str, why: str) -> str:
    """Deny the currently visible permission request (Q-n) and send the sheep a reason."""
    return InboxService.answer_approval(_c(), parse_qid(id), why=why)


@_tool
def ack_inbox(ids: list[str] | None = None) -> str:
    """Mark barks as handled (delivered barks only if no ids)."""
    return InboxService.ack_summary(_c(), [parse_qid(i) for i in ids] if ids else None)


@_tool
def peek_sheep(name: str, lines: int = 40) -> str:
    """What is on a sheep's screen right now."""
    c = _c()
    return SheepService.screen(c, SheepService.run_for_terminal(c.store, name), lines)


@_tool
def message_sheep(name: str, message: str) -> str:
    """Send or queue a message to a sheep and report its delivery status."""
    c = _c()
    run = SheepService.run_for_terminal(c.store, name, allow_exited=True)
    return InboxService.send_safely(c, run, message)


@_tool
def press_keys(name: str, keys: list[str]) -> str:
    """Press keys in a sheep's session to answer a menu it shows (see peek_sheep first),
    e.g. ["Down", "Enter"] or ["y"]. Only press what the user approved."""
    c = _c()
    SheepService.press(c, SheepService.run_for_terminal(c.store, name), keys)
    return f"pressed {' '.join(keys)} in {name}"


@_tool
def stop_sheep(name: str) -> str:
    """Stop a sheep; block its active task only when no live run remains."""
    return SheepService.stop_by_name(_c(), name)


@_tool
def merge_task(task: str, force: bool = False) -> str:
    """Merge an approved task (or open a PR, depending on merge strategy)."""
    return MergeService.merge(_c(), parse_tid(task), force=force)


@_tool
def add_project(source: str, name: str | None = None, target: str | None = None,
                checks: list[str] | None = None) -> str:
    """Register a project from a git URL (cloned) or an existing local path."""
    c = _c()
    trust_messages: list[str] = []
    p = ProjectService.add(c, source=source, name=name, target=target, checks=checks, trust_messages=trust_messages)
    return "\n".join([f"Registered {p.name} at {c.ws.project_path(p)} (target {p.target})", *trust_messages])


@_tool
def finish_project(project: str, force: bool = False) -> str:
    """Finish a landed feature branch; force skips only the landing check."""
    return ProjectService.finish(_c(), project, force=force)


@_tool
def list_profiles() -> str:
    """Named runtime profiles configured in coban.yaml, including role defaults and allowed efforts."""
    c = _c()
    return json.dumps(
        {
            name: {
                "runtime": prof.runtime,
                "model": prof.model,
                "effort": prof.effort,
                "efforts": ProfileService.effective_efforts(c.cfg, prof),
                "default": [
                    role for role in ("worker", "qa", "reviewer")
                    if ProfileService.default_name(c.cfg, role) == name
                ],
            }
            for name, prof in ProfileService.list(c.cfg).items()
        },
        indent=2,
    )


@_tool
def list_agents() -> str:
    """Agent definitions, including resolved profile, default effort and allowed efforts (agents/*.md)."""
    c = _c()
    agents = AgentService.list(c)
    out: dict[str, dict[str, Any]] = {}
    for name, agent in agents.items():
        profile_name, runtime_name, model_name, effort, efforts = AgentService.resolve_display(c, agent)
        out[name] = {
            "profile": profile_name,
            "runtime": runtime_name,
            "model": model_name,
            "models": agent.models,
            "role": agent.role,
            "effort": effort,
            "efforts": efforts,
            "owns": agent.owns,
            "skills": agent.skills,
            "description": agent.description,
            "path": agent.path,
        }
    return json.dumps(out, indent=2)


@_tool
def validate_workspace() -> str:
    """Check coban.yaml, agents, skills and workflows."""
    result = AgentService.validate(_c())
    return "\n".join([*result.warnings, *result.errors]) or "All good."


@_tool
def agent_retro(agent: str) -> str:
    """Reviews, Bubi nudges, questions and memory for an agent, to improve its definition."""
    return ReportService.retro(_c(), agent)


@_tool
def list_scratch() -> str:
    """List scratch inputs with size, age in seconds and name-based secret warnings."""
    root = _c().ws.root
    return json.dumps({"files": [asdict(file) for file in ScratchService.list_files(root)],
                       "warnings": ScratchService.warnings(root)})


@_tool
def clean_scratch(older: str = "7d", all_files: bool = False, yes: bool = False) -> str:
    """Preview cleanup; ask the user for confirmation before retrying with yes=true."""
    root = _c().ws.root
    if not yes:
        return json.dumps({"confirmation_required": True,
                           "files": [asdict(file) for file in ScratchService.candidates(root, older, all_files)]})
    return json.dumps({"removed": ScratchService.clean(root, older, all_files, yes)})


@_tool
def write_handoff(
    what_we_were_doing: str | None = None,
    drafts: str | None = None,
    open_questions: str | None = None,
    next_steps: str | None = None,
    reminders: str | None = None,
) -> str:
    """Write live state and Çoban's decisions, draft paths, next steps and owner reminders.

    The what_we_were_doing argument holds decisions in flight. Open questions go in reminders.
    """
    path = HandoffService.write(
        _c(),
        what_we_were_doing=what_we_were_doing,
        drafts=drafts,
        open_questions=open_questions,
        next_steps=next_steps,
        reminders=reminders,
    )
    return (
        f"Wrote {path} ({HANDOFF_REL_PATH}). "
        "Fill any remaining sections, then run scripts/handoff.sh ready."
    )


@_tool
def check_handoff() -> str:
    """Verify memory/session-handoff.md is complete, valid, and fresher than the latest Çoban message."""
    result = HandoffService.check(_c())
    return json.dumps({"ok": result.ok, "path": str(result.path), "problems": result.problems}, indent=2)


def serve() -> None:
    """Start a server with a fresh MCP session."""
    session.stamp = STARTED_INSTALL
    session.installed_surface = None
    _c().store.put("mcp.tools_changed", "False")
    server.run()
