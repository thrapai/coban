"""The `coban` command."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from dataclasses import asdict
from pathlib import Path
from typing import TYPE_CHECKING, Annotated

import typer
from rich.console import Console
from rich.markup import escape
from rich.table import Table
from typer.core import TyperGroup

from coban import gitops, tmux
from coban.config import ConfigError, resolve_agent_runtime
from coban.core.agents.service import AgentService
from coban.core.asks.service import AskService
from coban.core.bubi import BubiService
from coban.core.context import Ctx
from coban.core.dispatch.service import DispatchService
from coban.core.doctor.service import DoctorService
from coban.core.errors import UserInputError
from coban.core.feedback.service import FeedbackService, ReportKind
from coban.core.handoff.service import HANDOFF_REL_PATH, HandoffService
from coban.core.hooks.models import HookResult
from coban.core.hooks.service import HookService
from coban.core.inbox.service import InboxService
from coban.core.memory.service import MemoryService
from coban.core.merge.service import MergeService
from coban.core.outbox.service import OUTBOX_ENV, OutboxService
from coban.core.outbox.types import OutboxAction
from coban.core.profiles.service import ProfileService
from coban.core.projects.service import ProjectService
from coban.core.report.service import ReportService
from coban.core.review.service import ReviewService
from coban.core.scratch.service import ScratchService
from coban.core.sheep.service import SheepService
from coban.core.shot.models import ShotOptions
from coban.core.shot.service import ShotService
from coban.core.tasks.service import TaskService
from coban.core.up.service import BUBI_WINDOW, UpService
from coban.core.usage.service import UsageService
from coban.core.workflows.service import WorkflowService
from coban.core.workspace.service import WorkspaceService
from coban.store import StateError, parse_qid, parse_tid, tid
from coban.workspace import Workspace

if TYPE_CHECKING:
    from typer._click import Context as ClickContext

console = Console(highlight=False)
err = Console(stderr=True, highlight=False)


class _SheepCommandGroup(TyperGroup):
    def parse_args(self, ctx: ClickContext, args: list[str]) -> list[str]:
        if OUTBOX_ENV in os.environ:
            commands = [action.value.split() for action in OutboxAction]
            if not any(args[:len(command)] == command for command in commands):
                ctx.fail("a worktree-only sheep is limited to ask, task done, review verdicts, memory add and shot")
        return super().parse_args(ctx, args)


app = typer.Typer(
    help="Çoban: a shepherd for your AI coding agents. You talk to Çoban; sheep do the work; "
    "Bubi keeps them moving.",
    no_args_is_help=True,
    rich_markup_mode=None,
    pretty_exceptions_enable=False,
    cls=_SheepCommandGroup,
)
project_app = typer.Typer(help="Register and sync the git projects sheep work on.",
                          no_args_is_help=True)
profile_app = typer.Typer(help="Inspect named runtime profiles.", no_args_is_help=True)
agent_app = typer.Typer(help="Inspect and create agent (sheep) definitions.", no_args_is_help=True)
task_app = typer.Typer(help="Create and manage tasks.", no_args_is_help=True)
review_app = typer.Typer(help="Review verdicts (used by reviewer sheep).", no_args_is_help=True)
inbox_app = typer.Typer(help="Sheep questions, approval requests, Bubi barks and owner answers.",
                        invoke_without_command=True)
ask_owner_app = typer.Typer(help="Record and answer requests for the owner.", no_args_is_help=True)
handoff_app = typer.Typer(help="Write and verify Çoban's session handoff.", no_args_is_help=True)
workflow_app = typer.Typer(help="Run multi-step workflows.", no_args_is_help=True)
memory_app = typer.Typer(help="Learnings that agents keep.", no_args_is_help=True)
bubi_app = typer.Typer(help="Bubi, the watchdog.", no_args_is_help=True)
remote_app = typer.Typer(help="Remote control helpers.", no_args_is_help=True)
setup_app = typer.Typer(help="One-time setup for agent runtimes.", no_args_is_help=True)
scratch_app = typer.Typer(help="Inspect and clean one-off inputs.", invoke_without_command=True)
app.add_typer(scratch_app, name="scratch")
for sub, name in [(project_app, "project"), (profile_app, "profile"), (agent_app, "agent"), (task_app, "task"),
                  (review_app, "review"), (inbox_app, "inbox"), (workflow_app, "workflow"),
                  (memory_app, "memory"), (bubi_app, "bubi"), (remote_app, "remote"),
                  (setup_app, "setup"), (ask_owner_app, "ask-owner"), (handoff_app, "handoff")]:
    app.add_typer(sub, name=name)


def ctx() -> Ctx:
    c = Ctx.open()
    return c


def say(msg: str) -> None:
    console.print(escape(msg))


def _queue(action: OutboxAction, **payload: object) -> bool:
    path = os.environ.get(OUTBOX_ENV)
    if path is None:
        return False
    request_id = OutboxService.enqueue(Path(path), action, **payload)
    say(f"Queued {action.value} ({request_id}).")
    return True


def sheep_run(c: Ctx):
    run = c.current_run()
    if not run:
        raise UserInputError("this command is for sheep: run it inside a sheep's session")
    return run


@app.command()
def shot(
    url: str,
    width: Annotated[list[int] | None, typer.Option(help="Viewport width in pixels. Repeat for more widths.")] = None,
    selector: Annotated[str | None, typer.Option(help="Capture this CSS selector.")] = None,
    wait_for: Annotated[str | None, typer.Option(help="Wait for a CSS selector or milliseconds.")] = None,
    name: Annotated[str, typer.Option(help="Label for the PNG filenames.")] = "shot",
    step: Annotated[list[str] | None, typer.Option(help="Repeat with click, fill, press or wait steps.")] = None,
) -> None:
    """Capture a task's local preview as PNGs."""
    options = ShotOptions.from_args(url, width, selector, wait_for, name, step)
    if _queue(OutboxAction.SHOT, **options.model_dump()):
        return
    c = ctx()
    say("\n".join(ShotService.capture(c, ShotService.infer_task(c, Path.cwd()), options)))


# ------------------------------------------------------------------ workspace


@app.command()
def doctor(
    json_output: Annotated[bool, typer.Option("--json", help="Print the check results as JSON.")] = False,
) -> None:
    """Check machine and workspace setup and show how to fix problems."""
    report = DoctorService.check()
    if json_output:
        typer.echo(json.dumps(asdict(report), indent=2))
    else:
        for status, checks in (("OK", report.ok), ("WARN", report.warn), ("FAIL", report.fail)):
            typer.echo(status)
            for check in checks:
                typer.echo(f"  {check.name}: {check.message}")
                if check.fix:
                    typer.echo(f"    {check.fix}")
    if report.fail:
        raise typer.Exit(1)


@app.command()
def report(
    kind: Annotated[ReportKind | None, typer.Argument(help="Kind of feedback about Coban.")] = None,
    title: Annotated[str | None, typer.Option(help="Issue title.")] = None,
    description: Annotated[str | None, typer.Option(help="Issue description. Use - to read stdin.")] = None,
    happened: Annotated[str | None, typer.Option(help="What happened in a bug report.")] = None,
    expected: Annotated[str | None, typer.Option(help="What you expected in a bug report.")] = None,
    steps: Annotated[str | None, typer.Option(help="Steps to reproduce a bug.")] = None,
    dry_run: Annotated[bool, typer.Option("--dry-run", help="Print only. Omit kind for just the environment.")] = False,
) -> None:
    """Preview and optionally file feedback in Coban's GitHub repository."""
    if kind is None:
        if dry_run and all(value is None for value in (title, description, happened, expected, steps)):
            typer.echo(FeedbackService.environment())
            return
        raise UserInputError("Choose a report kind: bug, feature or question.")
    from_stdin = description == "-"
    if from_stdin:
        description = sys.stdin.read()

    def field(value: str | None, label: str) -> str:
        return value if value is not None else typer.prompt(label, hide_input=True)

    draft = FeedbackService.draft(
        kind,
        field(title, "Title"),
        field(description, "Description"),
        field(happened, "What happened") if kind == ReportKind.BUG else "",
        field(expected, "What was expected") if kind == ReportKind.BUG else "",
        field(steps, "Steps to reproduce") if kind == ReportKind.BUG else "",
    )
    typer.echo(f"{draft.title}\n\n{draft.body}")
    if dry_run:
        return
    prompt = f"Continue to GitHub for {draft.repository}?"
    if from_stdin:
        typer.echo(f"{prompt} [y/N] ", nl=False)
        try:
            with Path("/dev/tty").open() as terminal:
                confirmed = terminal.readline().strip().lower() in {"y", "yes"}
        except OSError:
            raise UserInputError("Confirmation needs a terminal when the description comes from stdin.") from None
        if not confirmed:
            raise typer.Abort()
    else:
        typer.confirm(prompt, abort=True)
    submission = FeedbackService.submit(draft)
    typer.echo(submission.url)
    FeedbackService.open_form(submission)


@app.command()
def init(
    directory: Annotated[Path, typer.Argument(help="Where to create the workspace.")] = Path("."),
    name: Annotated[str | None, typer.Option(help="Workspace name (default: folder name).")] = None,
) -> None:
    """Create a new workspace (your private repo of agents, skills and memory)."""
    ws = WorkspaceService.init(directory, name)
    say(f"🐑 Workspace ready at {ws.root}")
    say("Next: cd there, then `coban up` and talk to Çoban.")


@app.command("up")
def up_cmd(
    detach: Annotated[bool, typer.Option("--detach", "-d", help="Don't attach.")] = False,
    no_bubi: Annotated[bool, typer.Option("--no-bubi", help="Start without Bubi.")] = False,
    restart: Annotated[bool, typer.Option("--restart", help="Restart only Bubi.")] = False,
) -> None:
    """Start Çoban (Claude Code) and Bubi in tmux, then attach."""
    c = ctx()
    for line in UpService.up(c, bubi=not no_bubi, restart=restart):
        say(line)
    if not detach and UpService.coban_is_alive(c):
        tmux.attach(InboxService.coban_target(c))
        if message := UpService.goodbye(c):
            say(message)


@app.command()
def down(
    all_: Annotated[bool, typer.Option("--all", help="Also stop every sheep.")] = False,
) -> None:
    """Stop Çoban and Bubi (sheep keep working unless --all)."""
    for line in UpService.down(ctx(), everything=all_):
        say(line)


@app.command()
def sync() -> None:
    """Clone missing projects and fetch the rest (use on a new machine)."""
    for line in ProjectService.sync(ctx()):
        say(line)


@app.command()
def migrate(
    dry_run: Annotated[bool, typer.Option("--dry-run", help="Show planned changes without writing.")] = False,
) -> None:
    """Migrate legacy runtime fields in config, agents and open tasks to named profiles."""
    result = WorkspaceService.migrate_profiles(ctx(), dry_run=dry_run)
    if not result.changed:
        say("Workspace is already migrated to runtime profiles.")
        return
    for change in result.changes:
        say(change)
    if dry_run:
        say("Dry run: no files or tasks modified.")
    else:
        say(result.summary or "Migrated workspace to profiles.")


@app.command()
def sidebar() -> None:
    """Open the interactive flock sidebar (You and Flock tabs)."""
    from coban.sidebar import run_sidebar

    run_sidebar(Workspace.find())


@app.command()
def status(as_json: Annotated[bool, typer.Option("--json")] = False) -> None:
    """What the flock is doing."""
    s = asdict(ReportService.status(ctx()))
    if as_json:
        print(json.dumps(s, indent=2))
        return
    for warning in s["warnings"]:
        say(warning)
    for note in s.get("notes", []):
        say(note)
    if s["sheep"]:
        t = Table("sheep", "task", "role", "agent", "profile", "state", "age", "quiet", "nudges", box=None)
        for r in s["sheep"]:
            state = r["state"] if r["alive"] else f"{r['state']} (dead)"
            profile_text = ReportService.profile_label(r.get("profile"), r["runtime"])
            t.add_row(r["sheep"], f"{r['task']} {r['title'][:40]}", r["role"],
                      r["agent_label"], profile_text, state, r["age"], r["quiet"], str(r["nudges"]))
        console.print(t)
    else:
        say("No sheep out.")
    if s["tasks"]:
        console.print()
        t = Table("task", "project", "status", "agent", "tokens", "title", box=None)
        for x in s["tasks"]:
            t.add_row(x["id"], x["project"], x["status"], x["agent_label"],
                      UsageService.label(x["usage"]), x["title"][:60])
        console.print(t)
        for task in s["tasks"]:
            checks = task["checks"]
            if checks and not checks["finished"]:
                console.print(
                    f"{task['id']}: checks running (step {checks['step']}/{checks['total']}: "
                    f"{checks['command'] or 'starting'})", markup=False,
                )
    if s["inbox"]:
        console.print()
        for line in s["inbox"]:
            say(line)
    counts = ", ".join(f"{n} {k}" for k, n in sorted(s["counts"].items()))
    say(f"\nTasks: {counts or 'none'}. Bubi's last pass: {s['bubi_last_pass']}")
    approvals = s.get("auto_approvals", {})
    if approvals.get("count"):
        label = "Auto-approved" if approvals["automatic_count"] == approvals["count"] else "Approvals"
        say(f"{label}: {approvals['count']}")
        for item in approvals.get("recent", []):
            decision = f"{item['actor']}, rule {item['rule']}" if item["rule"] else item["actor"]
            console.print(f"  {item['sheep']} ({item['task']}): {item['command']} "
                          f"({decision})", markup=False)


@app.command()
def usage(
    since: Annotated[str | None, typer.Option(help="Look back, e.g. 7d (UTC days).")] = None,
    project: Annotated[str | None, typer.Option("--project", "-p")] = None,
    task: Annotated[str | None, typer.Option(help="Task id, e.g. T-1.")] = None,
    by: Annotated[
        str, typer.Option(help="Comma-separated fields, including profile, day, week and month.")
    ] = "runtime,model",
    as_json: Annotated[bool, typer.Option("--json")] = False,
    runtime: Annotated[str | None, typer.Option()] = None,
    profile: Annotated[str | None, typer.Option(help="Filter by profile name.")] = None,
    model: Annotated[str | None, typer.Option()] = None,
    role: Annotated[str | None, typer.Option(help="worker, reviewer or coban.")] = None,
    week: Annotated[bool, typer.Option(help="Summarize the UTC ISO week containing the lookback start.")] = False,
) -> None:
    """Recorded tokens with totals, time groups and a weekly summary."""
    try:
        report = UsageService.report(
            ctx(), by, since, project, parse_tid(task) if task else None,
            runtime, model, role, week, profile=profile,
        )
    except ValueError as exc:
        raise UserInputError(str(exc)) from exc
    if as_json:
        print(json.dumps(report, indent=2))
        return
    if week:
        console.print(f"{report.week} (UTC): {UsageService.label(report.totals)} tokens", markup=False)
        console.print("Runtime/role: " + ("; ".join(
            f"{row.runtime}/{row.role}: {UsageService.label(row)}" for row in report.rows
        ) or "none"), markup=False)
        console.print("Top tasks: " + ("; ".join(
            f"{row.task}: {UsageService.label(row)}" for row in report.top_tasks
        ) or "none"), markup=False)
        return
    fields = list(dict.fromkeys(part.strip() for part in by.split(",")))
    timed = bool(set(fields) & {"day", "week", "month"})
    table = Table(*fields, "input", "output", "cache read", "cache write", "total",
                  *(["cumulative total"] if timed else []), box=None)
    for row in report.rows:
        table.add_row(*(escape(str(row[field])) if row[field] is not None else "-"
                        for field in fields),
                      *(f"{row[field]:,}" if row[field] is not None else "unknown"
                        for field in UsageService.TOKEN_FIELDS), UsageService.label(row),
                      *([f"{row.cumulative_total:,}" if row.cumulative_total is not None else "unknown"]
                        if timed else []))
    table.add_row("Total", *([""] * (len(fields) - 1)),
                  *(f"{report.totals[field]:,}" if report.totals[field] is not None else "unknown"
                    for field in UsageService.TOKEN_FIELDS), UsageService.label(report.totals),
                  *([""] if timed else []))
    console.print(table)


def _warn_deprecated_flag(old_flag: str, new_flag: str) -> None:
    err.print(f"Warning: {old_flag} is deprecated; use {new_flag} instead.")


@app.command()
def dispatch(
    task: Annotated[list[str] | None, typer.Argument(help="Task IDs to release and dispatch.")]
    = None,
    profile: Annotated[str | None, typer.Option(help="Save a worker profile override on the selected tasks.")] = None,
    review_profile: Annotated[
        str | None, typer.Option(help="Save a reviewer profile override on the selected tasks.")
    ] = None,
    runtime: Annotated[
        str | None, typer.Option(help="Deprecated alias for --profile: save a runtime override on the selected tasks.")
    ] = None,
) -> None:
    """Release selected tasks; without IDs dispatch ready todo tasks only."""
    if runtime is not None:
        _warn_deprecated_flag("--runtime", "--profile")
    notes = DispatchService.dispatch(
        ctx(),
        only=[parse_tid(t) for t in task] if task else None,
        runtime=runtime,
        profile=profile,
        review_profile=review_profile,
    )
    for n in notes or ["Nothing ready to dispatch."]:
        say(n)


@app.command()
def attach(name: Annotated[str, typer.Argument(help="Sheep name, or `coban` / `bubi`.")]) -> None:
    """Jump into a sheep's (or Çoban's / Bubi's) tmux window."""
    c = ctx()
    if name in (InboxService.COBAN_WINDOW, BUBI_WINDOW):
        tmux.attach(tmux.target(c.ws.tmux_session, name))
    else:
        tmux.attach(SheepService.run_for_terminal(c.store, name).target)


@app.command()
def peek(name: str, lines: Annotated[int, typer.Option("-n")] = 40) -> None:
    """Print what's on a sheep's screen right now."""
    c = ctx()
    print(SheepService.screen(c, SheepService.run_for_terminal(c.store, name), lines))


@app.command()
def logs(name: str, lines: Annotated[int, typer.Option("-n")] = 80) -> None:
    """Tail a sheep's log (raw terminal output, colors stripped)."""
    print(SheepService.terminal_log(ctx(), name, lines))


@app.command()
def send(name: str, message: str) -> None:
    """Send or queue a message to a sheep and report its delivery status."""
    c = ctx()
    run = SheepService.run_for_terminal(c.store, name, allow_exited=True)
    say(InboxService.send_safely(c, run, message))


@app.command()
def keys(name: str, keys_: Annotated[list[str], typer.Argument(metavar="KEYS")]) -> None:
    """Press keys in a sheep's session, e.g. `coban keys dev-1 Down Enter` or `... y`."""
    c = ctx()
    SheepService.press(c, SheepService.run_for_terminal(c.store, name), keys_)
    say(f"pressed {' '.join(keys_)} in {name}")


@app.command()
def stop(name: str) -> None:
    """Stop a sheep; block its active task only when no live run remains."""
    say(SheepService.stop_by_name(ctx(), name))


@app.command()
def events(n: Annotated[int, typer.Option("-n")] = 30, task: str | None = None):
    """Recent events (what happened, newest first)."""
    import time as _t

    for e in ctx().store.events(n, parse_tid(task) if task else None):
        data = json.loads(e.data)
        where = f" {tid(e.task_id)}" if e.task_id else ""
        detail = " ".join(f"{k}={v}" for k, v in data.items())
        say(f"{_t.strftime('%m-%d %H:%M:%S', _t.localtime(e.ts))} {e.kind}{where} {detail}")


# ------------------------------------------------------------------ sheep side


@app.command()
def ask(question: Annotated[str, typer.Argument(help="Question text. Pass - or omit it to read stdin.")] = "-") -> None:
    """(sheep) Ask Çoban something and wait for the answer."""
    if question == "-":
        question = sys.stdin.read()
    if _queue(OutboxAction.ASK, question=question):
        say("Stop and wait. The answer will be typed here.")
        return
    c = ctx()
    item = InboxService.ask(c, sheep_run(c), question)
    say(f"Asked Çoban ({InboxService.qid(item.id)}). Stop and wait: the answer will be typed here.")


@app.command()
def reply(question_id: str, answer: str):
    """Answer a sheep's question (Q-n)."""
    say(InboxService.reply(ctx(), parse_qid(question_id), answer))


@app.command()
def approve(id: str) -> None:
    """Approve a sheep's permission request once (Q-n)."""
    say(InboxService.answer_approval(ctx(), parse_qid(id)))


@app.command()
def deny(id: str, why: str) -> None:
    """Deny a sheep's permission request (Q-n) and send it a reason."""
    say(InboxService.answer_approval(ctx(), parse_qid(id), why=why))


# ------------------------------------------------------------------ projects


@project_app.command("add")
def project_add(
    source: Annotated[str, typer.Argument(help="Git URL to clone, or a local path.")],
    name: Annotated[str | None, typer.Option(help="Project name.")] = None,
    target: Annotated[str | None, typer.Option(help="Branch to merge into.")] = None,
    check: Annotated[list[str] | None, typer.Option(help="Check command (repeatable).")] = None,
) -> None:
    """Register a project (clones it if given a URL)."""
    c = ctx()
    trust_messages: list[str] = []
    p = ProjectService.add(c, source=source, name=name, target=target, checks=check, trust_messages=trust_messages)
    say(f"Registered {p.name} → {c.ws.project_path(p)} (target {p.target})")
    for message in trust_messages:
        say(message)


@project_app.command("list")
def project_list():
    """Registered projects."""
    c = ctx()
    t = Table("name", "target", "path", "url", box=None)
    for p in c.cfg.projects:
        t.add_row(p.name, p.target, str(c.ws.project_path(p)), p.url or "-")
    console.print(t)


@project_app.command("remove")
def project_remove(name: str) -> None:
    """Unregister a project (its clone stays on disk)."""
    ProjectService.remove(ctx(), name)
    say(f"Removed {name}")


@project_app.command("finish")
def project_finish(
    name: str,
    force: Annotated[bool, typer.Option(help="Skip checking that the feature landed.")] = False,
) -> None:
    """Finish a landed feature branch and reset the project's target."""
    say(ProjectService.finish(ctx(), name, force=force))


# ------------------------------------------------------------------ profiles


def _default_roles_for(c: Ctx, name: str) -> list[str]:
    return [role for role in ("worker", "qa", "reviewer") if ProfileService.default_name(c.cfg, role) == name]


@profile_app.command("list")
def profile_list() -> None:
    """Named runtime profiles configured in coban.yaml."""
    c = ctx()
    t = Table("name", "runtime", "model", "effort", "efforts", "default", box=None)
    for name, prof in ProfileService.list(c.cfg).items():
        efforts = ProfileService.effective_efforts(c.cfg, prof)
        defaults = _default_roles_for(c, name)
        t.add_row(
            name,
            prof.runtime,
            prof.model or "-",
            prof.effort or "-",
            ", ".join(efforts) or "-",
            ", ".join(defaults) or "-",
        )
    console.print(t)


@profile_app.command("show")
def profile_show(name: str) -> None:
    """Show one named runtime profile."""
    c = ctx()
    prof = ProfileService.get(c.cfg, name)
    efforts = ProfileService.effective_efforts(c.cfg, prof)
    defaults = _default_roles_for(c, name)
    say(f"name: {name}")
    say(f"runtime: {prof.runtime}")
    say(f"model: {prof.model or '-'}")
    say(f"effort: {prof.effort or '-'}")
    say(f"efforts: {', '.join(efforts) or 'none'}")
    say(f"default: {', '.join(defaults) or '-'}")
    if prof.args:
        say(f"args: {' '.join(prof.args)}")
    if prof.permission_mode is not None:
        say(f"permission_mode: {prof.permission_mode}")
    if prof.remote_control is not None:
        say(f"remote_control: {prof.remote_control}")


# ------------------------------------------------------------------ agents


@agent_app.command("list")
def agent_list() -> None:
    """Agents defined in agents/*.md."""
    t = Table("name", "profile", "runtime", "model", "role", "owns", "description", box=None)
    c = ctx()
    for a in AgentService.list(c).values():
        profile_name, runtime_name, model_name, _, _ = AgentService.resolve_display(c, a)
        t.add_row(
            a.name,
            profile_name or "-",
            runtime_name,
            model_name or "-",
            a.role,
            ", ".join(a.owns) or "-",
            a.description[:50],
        )
    console.print(t)


@agent_app.command("show")
def agent_show(name: str) -> None:
    """Show one agent definition."""
    print(AgentService.show(ctx(), name))


@agent_app.command("validate")
def agent_validate() -> None:
    """Check coban.yaml, agents, skills and workflows for mistakes."""
    c = ctx()
    problems = AgentService.validate(c)
    if not problems.errors:
        problems.warnings.extend(ProjectService.trust_warnings(c))
    for warning in problems.warnings:
        err.print(escape(warning))
    for error in problems.errors:
        err.print(f"✗ {escape(error)}")
    if problems.errors:
        raise typer.Exit(1)
    if not problems.errors and not problems.warnings:
        say("✓ all good")


@agent_app.command("new")
@agent_app.command("add")
def agent_new(
    name: str,
    profile: Annotated[str | None, typer.Option(help="Preferred runtime profile (optional).")] = None,
    runtime: Annotated[str | None, typer.Option(help="Deprecated: use --profile instead.")] = None,
    model: Annotated[str | None, typer.Option(help="Deprecated: configure models on profiles in coban.yaml.")] = None,
    role: str = "worker",
    owns: Annotated[list[str] | None, typer.Option(help="Owned pattern (repeatable).")] = None,
    description: str = "",
) -> None:
    """Create agents/<name>.md from a starter template."""
    c = ctx()
    if runtime is not None or model is not None:
        if runtime is not None:
            _warn_deprecated_flag("--runtime", "--profile")
        if model is not None:
            _warn_deprecated_flag("--model", "--profile")
        resolved_runtime = resolve_agent_runtime(role, runtime)
        path = AgentService.create(c, name, runtime, model, role, owns, description, profile=profile)
        say(f"Created {path} (runtime: {resolved_runtime})")
        return
    path = AgentService.create(c, name, role=role, owns=owns, description=description, profile=profile)
    resolved_profile = profile or ProfileService.default_name(c.cfg, role)
    say(f"Created {path} (profile: {resolved_profile})")


@agent_app.command("retro")
def agent_retro(name: str) -> None:
    """Reviews, nudges, questions and memory for an agent, to help improve it."""
    print(ReportService.retro(ctx(), name))


# ------------------------------------------------------------------ tasks


def _comma_separated(values: list[str] | None) -> list[str]:
    return [part for value in values or [] for part in value.split(",")]


@task_app.command("add")
@task_app.command("create")
def task_add(
    project: str,
    title: str,
    body: Annotated[str, typer.Option("--body", "-b", help="Details (Markdown).")] = "",
    agent: Annotated[str | None, typer.Option("--agent", "-a")] = None,
    owns: Annotated[list[str] | None, typer.Option("--owns", "-o", help="Owned patterns (comma-separated).")] = None,
    after: Annotated[list[str] | None, typer.Option(help="Dependency task IDs (comma-separated).")] = None,
    effort: Annotated[str | None, typer.Option(help="Worker effort: none, low, medium, high, xhigh, max.")] = None,
    review_effort: Annotated[
        str | None, typer.Option(help="Reviewer effort: none, low, medium, high, xhigh, max.")
    ] = None,
    now: Annotated[bool, typer.Option("--dispatch", help="Dispatch right away.")] = False,
    then: Annotated[str | None, typer.Option(help="Follow-up for Çoban after merge.")] = None,
    profile: Annotated[str | None, typer.Option(help="Worker runtime profile override.")] = None,
    review_profile: Annotated[str | None, typer.Option(help="Reviewer runtime profile override.")] = None,
    runtime: Annotated[
        str | None, typer.Option(help="Deprecated alias for --profile: runtime override for this task.")
    ] = None,
    review_runtime: Annotated[
        str | None, typer.Option(help="Deprecated alias for --review-profile: runtime override for the reviewer.")
    ] = None,
) -> None:
    """Create a draft task; --dispatch releases it and starts it if ready."""
    if runtime is not None:
        _warn_deprecated_flag("--runtime", "--profile")
    if review_runtime is not None:
        _warn_deprecated_flag("--review-runtime", "--review-profile")
    c = ctx()
    t = TaskService.create(
        c, project, title, body, agent,
        owns=_comma_separated(owns) if owns is not None else None,
        depends_on=[parse_tid(a) for a in _comma_separated(after)],
        effort=effort, review_effort=review_effort, then_note=then,
        runtime=runtime, review_runtime=review_runtime,
        profile=profile, review_profile=review_profile,
    )
    say(f"Created {tid(t.id)}: {t.title}")
    if now:
        for n in DispatchService.dispatch(c, only=t.id):
            say(n)


@task_app.command("list")
def task_list(
    status_: Annotated[str | None, typer.Option("--status", help="e.g. todo,running")] = None,
    project: str | None = None,
    all_: Annotated[bool, typer.Option("--all", help="Include merged and cancelled.")] = False,
) -> None:
    """List tasks."""
    t = Table("task", "project", "status", "agent", "after", "title", box=None)
    c = ctx()
    for row in ReportService.task_list(c, status_, project, all_):
        x = row.task
        t.add_row(x.id, x.project, x.status, row.agent_label,
                  ",".join(x.depends_on) or "-", x.title[:60])
    console.print(t)


@task_app.command("show")
def task_show(task: str) -> None:
    """Show a task with its reviews and sheep."""
    c = ctx()
    details = ReportService.task_details(c, parse_tid(task))
    print(TaskService.render(details.task, details.decisions))
    print(f"Worktree: {details.task.worktree}")
    if details.claims:
        print("Claims:", ", ".join(details.claims))
    for r in details.reviews:
        print(f"Review round {r.round}: {r.verdict}: {r.notes}")
    for r in details.runs:
        engine = ReportService.profile_label(r.get("profile"), r.runtime, compact=True)
        print(f"Sheep {r.name} ({r.role}, {engine}): {r.state}")


@task_app.command("edit")
def task_edit(
    task: str,
    title: str | None = None,
    body: Annotated[str | None, typer.Option("--body", "-b")] = None,
    agent: Annotated[str | None, typer.Option("--agent", "-a")] = None,
    owns: Annotated[list[str] | None, typer.Option("--owns", "-o", help="Owned patterns (comma-separated).")] = None,
    after: Annotated[list[str] | None, typer.Option(help="Dependency task IDs (comma-separated).")] = None,
    effort: Annotated[
        str | None, typer.Option(help="none, low, medium, high, xhigh, max; default clears.")
    ] = None,
    review_effort: Annotated[
        str | None, typer.Option(help="none, low, medium, high, xhigh, max; default clears.")
    ] = None,
    then: Annotated[str | None, typer.Option(help="Follow-up after merge. Pass empty text to clear.")] = None,
    profile: Annotated[
        str | None, typer.Option(help="Worker profile override. Pass empty text or default to clear.")
    ] = None,
    review_profile: Annotated[
        str | None, typer.Option(help="Reviewer profile override. Pass empty text or default to clear.")
    ] = None,
    runtime: Annotated[
        str | None, typer.Option(help="Deprecated alias for --profile. Pass empty text to clear.")
    ] = None,
    review_runtime: Annotated[
        str | None, typer.Option(help="Deprecated alias for --review-profile. Pass empty text to clear.")
    ] = None,
    add_owns: Annotated[
        list[str] | None,
        typer.Option(help="Add owned patterns (comma-separated) on any open task. Use separately from --owns."),
    ] = None,
) -> None:
    """Change a task (launch settings only while draft/todo/blocked/failed)."""
    if runtime is not None:
        _warn_deprecated_flag("--runtime", "--profile")
    if review_runtime is not None:
        _warn_deprecated_flag("--review-runtime", "--review-profile")
    t = TaskService.edit(
        ctx(), parse_tid(task), title=title, body=body, agent=agent,
        owns=_comma_separated(owns) if owns is not None else None,
        add_owns=_comma_separated(add_owns) if add_owns is not None else None,
        depends_on=[parse_tid(a) for a in _comma_separated(after)] if after else None,
        effort=effort, review_effort=review_effort, then_note=then,
        runtime=runtime, review_runtime=review_runtime,
        profile=profile, review_profile=review_profile,
    )
    say(f"Updated {tid(t.id)}")


@task_app.command("cancel")
def task_cancel(task: str) -> None:
    """Cancel a task, removing its worktree and keeping branches with commits."""
    t = TaskService.cancel(ctx(), parse_tid(task))
    say(f"Cancelled {tid(t.id)}" + (f"; {t.cleanup_message}" if t.cleanup_message else ""))


@task_app.command("retry")
@app.command("retry")
def task_retry(
    task: str,
    profile: Annotated[str | None, typer.Option(help="Save a worker profile override before retrying.")] = None,
    review_profile: Annotated[
        str | None, typer.Option(help="Save a reviewer profile override before retrying.")
    ] = None,
    runtime: Annotated[
        str | None, typer.Option(help="Deprecated alias for --profile: save a runtime override before retrying.")
    ] = None,
) -> None:
    """Try a blocked or failed task again."""
    if runtime is not None:
        _warn_deprecated_flag("--runtime", "--profile")
    t = TaskService.retry(ctx(), parse_tid(task), runtime=runtime, profile=profile, review_profile=review_profile)
    say(f"{tid(t.id)} is {t.status}")


@task_app.command("done")
def task_done(
    summary: Annotated[str, typer.Option("--summary", "-s", help="Summary text, or - for stdin.")] = "",
) -> None:
    """(sheep) Finish your task: queue checks and review for Bubi's next pass."""
    if summary == "-":
        summary = sys.stdin.read()
    if _queue(OutboxAction.TASK_DONE, summary=summary):
        return
    c = ctx()
    say(ReviewService.task_done(c, sheep_run(c), summary))
    say("Thanks. You'll hear back here if changes are needed; otherwise you're done.")


@task_app.command("merged")
def task_merged(task: str):
    """Mark a task's PR as merged (strategy: pr)."""
    say(MergeService.mark_merged(ctx(), parse_tid(task)))


@app.command("merge")
def merge_cmd(task: str, force: Annotated[bool, typer.Option("--force")] = False):
    """Merge an approved task into its project's target branch (or open a PR)."""
    say(MergeService.merge(ctx(), parse_tid(task), force=force))


# ------------------------------------------------------------------ review


@review_app.command("approve")
def review_approve(
    notes: Annotated[str, typer.Option("--notes", "-n", help="Review notes, or - for stdin.")] = "",
) -> None:
    """(reviewer) Approve the task you are reviewing."""
    if notes == "-":
        notes = sys.stdin.read()
    if _queue(OutboxAction.REVIEW_APPROVE, notes=notes):
        return
    c = ctx()
    say(ReviewService.verdict(c, sheep_run(c), "approve", notes))


@review_app.command("request-changes")
def review_changes(notes: Annotated[str, typer.Option("--notes", "-n", help="Review notes, or - for stdin.")]) -> None:
    """(reviewer) Send the task back with what must change."""
    if notes == "-":
        notes = sys.stdin.read()
    if _queue(OutboxAction.REVIEW_CHANGES, notes=notes):
        return
    c = ctx()
    say(ReviewService.verdict(c, sheep_run(c), "changes", notes))


# ------------------------------------------------------------------ owner asks


@ask_owner_app.command("add")
def ask_owner_add(
    text: Annotated[str, typer.Argument(help="Markdown question or group context. Use - to read stdin.")],
    kind: Annotated[str, typer.Option(help="decide, test, approve or merge.")],
    headline: Annotated[str, typer.Option(help="One line for the panel, up to 60 characters.")],
    project: Annotated[str | None, typer.Option()] = None,
    option: Annotated[list[str] | None, typer.Option(help="Repeat with label or label|description.")] = None,
    recommended: Annotated[str | None, typer.Option(help="Label of the recommended option.")] = None,
    questions: Annotated[str | None, typer.Option(help="JSON array of up to four questions with text and options.")]
    = None,
) -> None:
    """Create an owner ask."""
    grouped = None
    if questions is not None:
        try:
            grouped = json.loads(questions)
        except ValueError as exc:
            raise UserInputError("pass --questions as a JSON array") from exc
        if not isinstance(grouped, list):
            raise UserInputError("pass --questions as a JSON array")
    options = [
        {"label": label, "description": description or None}
        for label, _, description in (entry.partition("|") for entry in option or [])
    ]
    ask = AskService.add(
        Ctx.open(sync_markdown=False), kind, headline, sys.stdin.read() if text == "-" else text,
        project=project, options=options or None, recommended=recommended, questions=grouped,
    )
    print(ask.id)


@ask_owner_app.command("list")
def ask_owner_list(
    json_: Annotated[bool, typer.Option("--json", help="Output JSON.")] = False,
    all_: Annotated[bool, typer.Option("--all", help="Include parked, answered and closed asks.")] = False,
) -> None:
    """Show open owner asks and their choices."""
    asks = AskService.list_asks(Ctx.open(sync_markdown=False), all_=all_)
    if json_:
        print(json.dumps([ask.model_dump() for ask in asks], ensure_ascii=False))
        return
    for ask in asks:
        project = f" · {ask.project}" if ask.project else ""
        say(f"{ask.id} [{ask.kind}, {ask.status}]{project} · {ask.headline}")
        say(ask.text)
        for index, question in enumerate(ask.questions, 1):
            if len(ask.questions) > 1 or question.text != ask.text:
                say(f"  {index}. {question.text}")
            for option in question.options or []:
                description = f" — {option.description}" if option.description else ""
                say(f"    {option.display_label}{description}")
        say(f"    {ask.chat_option}")
        if ask.answer is not None:
            answer = " / ".join(ask.answer) if isinstance(ask.answer, list) else ask.answer
            say(f"  Answer · {answer}" + (f" — {ask.note}" if ask.note else ""))


@ask_owner_app.command("answer")
def ask_owner_answer(
    ask_id: str,
    option: Annotated[list[str], typer.Argument(help="One answer per question in order, or Chat.")],
    note: Annotated[str | None, typer.Option(help="Optional note. Use - to read stdin.")] = None,
) -> None:
    """Send an owner answer to Çoban through the inbox."""
    ask = AskService.answer(Ctx.open(sync_markdown=False), ask_id, option, sys.stdin.read() if note == "-" else note)
    say(f"Answered {ask.id}.")


@ask_owner_app.command("done")
def ask_owner_done(ids: Annotated[list[str], typer.Argument()]) -> None:
    """Close owner asks after acting on them."""
    say(f"closed {AskService.done(Ctx.open(sync_markdown=False), ids)}")


@ask_owner_app.command("park")
def ask_owner_park(ids: Annotated[list[str], typer.Argument()]) -> None:
    """Set open owner asks aside."""
    say(f"parked {AskService.park(Ctx.open(sync_markdown=False), ids)}")


@ask_owner_app.command("unpark")
def ask_owner_unpark(ids: Annotated[list[str], typer.Argument()]) -> None:
    """Bring parked owner asks back to the open list."""
    say(f"unparked {AskService.park(Ctx.open(sync_markdown=False), ids, parked=False)}")


@ask_owner_app.command("remind", hidden=True)
def ask_owner_remind() -> None:
    """List open owner asks on the next prompt."""
    asks = AskService.list_asks(Ctx.open(sync_markdown=False))
    listed = ", ".join(f"{ask.id} {ask.headline}" for ask in asks) or "none"
    print(f"Open owner asks: {listed}. Use `list_owner_asks` for details and `close_owner_ask` after acting.")


# ------------------------------------------------------------------ inbox


@inbox_app.callback()
def inbox_show(
    typer_ctx: typer.Context,
    all_: Annotated[bool, typer.Option("--all", help="Include handled items.")] = False,
) -> None:
    """Show open questions, approval requests, barks and owner answers."""
    if typer_ctx.invoked_subcommand:
        return
    items = InboxService.read(ctx(), include_handled=all_)
    for i, line in items:
        if all_ and i.status != "open":
            line += f"  [{i.status}{': ' + i.reply if i.reply else ''}]"
        say(line)
    if not items:
        say("Inbox is empty.")


@inbox_app.command("ack")
def inbox_ack(
    ids: Annotated[list[str] | None, typer.Argument(help="Q-ids (default: delivered barks)")]
    = None,
) -> None:
    """Acknowledge inbox items. With no IDs, acknowledge delivered barks."""
    summary = InboxService.ack_summary(ctx(), [parse_qid(i) for i in ids] if ids else None)
    say(f"{summary}.")


@inbox_app.command("flush")
def inbox_flush():
    """Push pending items into Çoban's session now (if it's idle)."""
    n = InboxService.flush(ctx())
    say(f"Pushed {n} item(s)." if n else "Nothing pushed.")


@inbox_app.command("wait")
def inbox_wait(
    timeout: Annotated[float | None, typer.Option(help="Maximum wait in seconds.")] = None,
) -> None:
    """Wait for new items, then print the inbox context."""
    context = InboxService.wait(Ctx.open(sync_markdown=False), timeout)
    if context is None:
        return
    if not context:
        raise typer.Exit(1)
    print(context)


# ------------------------------------------------------------------ workflows


@workflow_app.command("list")
def workflow_list():
    """Workflows in workflows/*.yaml."""
    for wf in ctx().ws.workflows().values():
        say(f"{wf.name}: {wf.description}  ({' → '.join(s.id for s in wf.steps)})")


@workflow_app.command("run")
def workflow_run(
    name: str,
    project: Annotated[str, typer.Option("--project", "-p")],
    goal: Annotated[str, typer.Option("--goal", "-g")],
    now: Annotated[bool, typer.Option("--dispatch", help="Dispatch right away.")] = False,
) -> None:
    """Turn a workflow into tasks."""
    c = ctx()
    for t in WorkflowService.run(c, name, project, goal, dispatch_now=now):
        after = f" (after {', '.join(tid(d) for d in t.depends_on)})" if t.depends_on else ""
        say(f"Created {tid(t.id)} [{t.agent}] {t.title}{after}")
    if now:
        for n in DispatchService.dispatch(c):
            say(n)


# ------------------------------------------------------------------ memory


@memory_app.command("add")
def memory_add(
    text: str,
    scope: Annotated[str, typer.Option(help="shared | project | agent")] = "project",
    project: str | None = None,
    agent: str | None = None,
) -> None:
    """Save a learning. Inside a sheep, project and agent default to its own."""
    if _queue(OutboxAction.MEMORY_ADD, text=text, scope=scope, project=project, agent=agent):
        return
    c = ctx()
    path = MemoryService.add(c, text, scope, project, agent)
    say(f"Saved {path.relative_to(c.ws.root)}")


@memory_app.command("list")
def memory_list(project: str | None = None, agent: str | None = None) -> None:
    """List memory notes."""
    c = ctx()
    for title, path in MemoryService.list(c, project, agent):
        say(f"{path.relative_to(c.ws.root)}: {title}")


# ------------------------------------------------------------------ bubi


@bubi_app.command("run")
def bubi_run():
    """Watch the flock forever (what `coban up` starts)."""
    BubiService.run_forever(ctx(), echo=say)


@bubi_app.command("once")
def bubi_once():
    """One pass: nudge, stop, dispatch, clean up."""
    lines = BubiService.run_pass(ctx())
    for line in lines or ["All quiet."]:
        say(line)


# ------------------------------------------------------------------ remote


@remote_app.command("codex", context_settings={"allow_extra_args": True,
                                                "ignore_unknown_options": True})
def remote_codex(typer_ctx: typer.Context):
    """Pass-through to `codex remote-control ...` (experimental)."""
    raise typer.Exit(subprocess.call(["codex", "remote-control", *typer_ctx.args]))


# ------------------------------------------------------------------ setup

@setup_app.command("codex")
def setup_codex(
    apply: Annotated[bool, typer.Option("--apply", help="Write the rules.")] = False,
) -> None:
    """Show missing global Codex allow rules for `coban`, `git add` and `git commit`.

    Use `--apply` if you want to add them to `~/.codex/rules/default.rules`.
    Worktree-only Codex sheep already have the permissions they need to commit and
    run `coban task done`.
    """
    setup = WorkspaceService.codex_setup()
    rules, missing = setup.path, setup.missing
    if not missing:
        say(f"✓ {rules} already has Çoban's rules")
        return
    say(f"These lines are missing from {rules} (your global Codex rules):")
    for r in missing:
        say(f"  {r}")
    if not apply:
        say("Run `coban setup codex --apply` to add them.")
        return
    WorkspaceService.apply_codex_setup(setup)
    say("✓ added")


@handoff_app.command("write")
def handoff_write(
    what: Annotated[str | None, typer.Option("--what", help="Decisions in flight.")] = None,
    drafts: Annotated[str | None, typer.Option("--drafts", help="Drafts in play with file paths.")] = None,
    questions: Annotated[str | None, typer.Option("--questions", help="Questions to include in reminders.")] = None,
    next_steps: Annotated[str | None, typer.Option("--next", help="Immediate next steps.")] = None,
    reminders: Annotated[str | None, typer.Option("--reminders", help="Dated reminders.")] = None,
) -> None:
    """Write memory/session-handoff.md from coban's live state (omitted Çoban sections reset to placeholders)."""
    path = HandoffService.write(
        ctx(),
        what_we_were_doing=what,
        drafts=drafts,
        open_questions=questions,
        next_steps=next_steps,
        reminders=reminders,
    )
    say(f"Wrote {path}")


@handoff_app.command("check")
def handoff_check(
    transcript: Annotated[Path | None, typer.Option("--transcript", help="Claude transcript JSONL path.")] = None,
) -> None:
    """Verify memory/session-handoff.md is complete, valid, and fresh."""
    result = HandoffService.check(ctx(), transcript=transcript)
    if result.ok:
        say(f"✓ handoff ready ({HANDOFF_REL_PATH})")
        return
    for problem in result.problems:
        err.print(f"[red]✗[/red] {escape(problem)}")
    raise typer.Exit(1)


@handoff_app.command("_run", hidden=True)
def handoff_transition(
    action: str,
    expected: Annotated[str, typer.Option()] = "",
    transcript: Annotated[Path | None, typer.Option()] = None,
) -> None:
    """Run handoff steps from workspace helpers."""
    c = ctx()
    owner_prompt = None
    if action in ("automatic", "on-stop"):
        try:
            payload = json.load(sys.stdin)
        except ValueError:
            payload = None
        if isinstance(payload, dict):
            path = payload.get("transcript_path")
            if isinstance(path, str) and path:
                transcript = Path(path)
            value = payload.get("prompt")
            if isinstance(value, str) and value.strip():
                owner_prompt = value
    if action in ("prepare", "automatic"):
        if prompt := HandoffService.prepare(
            c, automatic=action == "automatic", transcript=transcript, owner_prompt=owner_prompt,
        ):
            typer.echo(prompt)
    elif action == "ready":
        say(HandoffService.ready(c))
    elif action == "stage" and transcript is not None:
        HandoffService.stage_exchange(c, transcript)
    elif action == "on-stop":
        HandoffService.on_stop(c, transcript)
    elif action == "restart":
        HandoffService.restart(c, expected=expected, transcript=transcript)
    else:
        raise UserInputError(f"Unknown handoff action: {action}")


# ------------------------------------------------------------------ plumbing


@app.command(hidden=True)
def hook(name: str, payload: Annotated[str | None, typer.Argument()] = None) -> None:
    """Hook entry points for Claude Code and Codex."""
    if name not in (
        "claude-pre-tool", "claude-stop", "claude-busy", "codex-notify", "coban-stop", "coban-busy",
    ):
        raise UserInputError(f"unknown hook {name}")

    def invoke() -> HookResult:
        result = HookService.handle(
            name, sys.stdin.read() if name in ("claude-pre-tool", "coban-busy", "coban-stop") else payload or "",
        )
        if result.stdout is not None:
            print(json.dumps(result.stdout))
        return result

    result = HookService.safe(invoke)
    if result.stderr is not None:
        print(result.stderr, file=sys.stderr)
    raise typer.Exit(result.exit_code)


@app.command(hidden=True)
def mcp_call() -> None:
    """Serve one internal MCP request from JSON stdin, returning JSON stdout."""
    from coban.core.mcp.service import McpService
    from coban.mcp_server import handlers, session

    result = McpService.execute(json.load(sys.stdin), handlers, session.surface)
    print(json.dumps(result))


@app.command()
def mcp():
    """Run the MCP server Çoban (Claude Code) uses. Started via .mcp.json."""
    from coban.mcp_server import serve

    serve()


@scratch_app.callback()
def scratch_list(command: typer.Context) -> None:
    """List scratch files with size and age."""
    root = ctx().ws.root
    for warning in ScratchService.warnings(root):
        err.print(escape(warning))
    if command.invoked_subcommand is None:
        for file in ScratchService.list_files(root):
            say(f"{file.path}  {file.size} bytes  {file.age / 86400:.1f}d old")


@scratch_app.command("clean")
def scratch_clean(
    older: str = "7d",
    all_files: Annotated[bool, typer.Option("--all")] = False,
    yes: Annotated[bool, typer.Option("--yes", "-y")] = False,
) -> None:
    """Clean old loose files and attachments for merged or cancelled tasks. Keep the inbox and README."""
    root = ctx().ws.root
    candidates = ScratchService.candidates(root, older, all_files)
    for file in candidates:
        say(file.path)
    if candidates and not yes:
        typer.confirm("Remove these scratch files?", abort=True)
    for path in ScratchService.clean(root, older, all_files, yes=True):
        say(f"Removed {path}")


def main() -> None:
    """Run commands and render expected errors with a failing exit code."""
    try:
        app()
    except (
        ConfigError, StateError, UserInputError, gitops.GitError, tmux.TmuxError,
    ) as e:
        err.print(f"[red]✗[/red] {escape(str(e))}")
        sys.exit(1)


if __name__ == "__main__":
    main()
