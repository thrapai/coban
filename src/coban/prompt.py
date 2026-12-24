"""Prompts for Çoban, sheep and reviewers."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

from coban import memory
from coban.config import AgentDef, SkillRef
from coban.core.review.models import ReviewVerdict
from coban.core.tasks.models import CobanDecision
from coban.store import Rec, tid


def _stdin_example(command: str, message: str) -> str:
    return f"```sh\n{command} <<'EOF'\n{message}\nEOF\n```"


_ASK_EXAMPLE = _stdin_example("coban ask -", "Your question")

OWNER_ASKS_GUIDANCE = """\
Use structured questions by default for decisions, approvals, yes/no questions and short lists of choices.
Make each question self-contained because the dialog hides the chat. Name the repo, PR or task and
include the facts the owner needs. Put the recommendation first and mark it.
Use the runtime's native question dialog when available (Claude Code's AskUserQuestion) and record
the same question with the `ask_owner` MCP tool. Record tests and merge requests there too.
Use free text for open-ended questions. Confirm an ambiguous free-text answer before taking
an irreversible action. Close the ask after acting with `close_owner_ask` or `coban ask-owner done <id>`.
"""

FLOCK_RULES = """\
# You are a sheep in Çoban's flock

You work on exactly one task, in this git worktree, on branch `{branch}`.
You talk only to Çoban, using the `coban` command:

Blocked or unsure? Ask and stop. The answer will be typed here.

{ask_example}

Learned something future work should know? `coban memory add --scope project "..."`

{submission}

Rules:
- Only edit files you own: {owns}. Ask first if you need to edit anything else.
- Merge into your own task branch only when your task or a loaded skill instructs you to.
- Do not push, rebase or switch branches.
- Bubi (Çoban's dog) checks on you. If you get a nudge, continue or ask for help.
"""

REVIEWER_RULES = """\
# You are a reviewer in Çoban's flock

You review one task's branch `{branch}` in this worktree. Do not edit files.
Finish with exactly one of:

{approve_example}

{changes_example}

Save lessons the team should keep with `coban memory add --scope agent --agent {worker} "..."`.
"""

HOST_SUBMISSION = (
    "Do not stage or commit. Coban checks your file claims and commits on the host. "
    "Submit a Conventional Commit message without trailers or AI attribution.\n\n"
    + _stdin_example("coban task done --summary -", "type(scope): describe the change")
    + "\n"
)
WORKER_SUBMISSION = "When finished, commit and run the command below.\n\n" + _stdin_example(
    "coban task done --summary -", "What you did",
)


def _skills_section(skills: list[SkillRef]) -> str:
    if not skills:
        return ""
    lines = ["\n# Skills", "Read a skill's file when it is relevant:"]
    lines += [f"- **{s.name}**: {s.description} ({s.path})" for s in skills]
    return "\n".join(lines) + "\n"


def _memory_section(mem_root: Path, project: str, agent: str) -> str:
    notes = memory.index(mem_root, project, agent)
    if not notes:
        return ""
    lines = ["\n# Memory", "Notes from earlier work. Open the ones that matter:"]
    lines += [f"- {title} ({path})" for title, path in notes]
    return "\n".join(lines) + "\n"


def system_prompt(
    agent: AgentDef, task: Rec, claims: list[str], skills: list[SkillRef], mem_root: Path,
    role: str = "worker", worker: str = "", *, host_commit: bool = False,
) -> str:
    """Assemble flock rules, role instructions, skills and memory for a sheep."""
    owns = ", ".join(f"`{c}`" for c in claims)
    if not owns:
        owns = "none assigned" if host_commit else "any file no other task owns"
    rules = REVIEWER_RULES if role == "reviewer" else FLOCK_RULES
    submission = HOST_SUBMISSION if host_commit else WORKER_SUBMISSION
    head = rules.format(
        branch=task.branch, owns=owns, worker=worker or task.agent, submission=submission, ask_example=_ASK_EXAMPLE,
        approve_example=_stdin_example("coban review approve --notes -", "Short summary"),
        changes_example=_stdin_example("coban review request-changes --notes -", "Checklist of changes needed"),
    )
    body = f"\n# Your role: {agent.name}\n\n{agent.instructions}\n" if agent.instructions else ""
    files = "\nUse `.coban-task/scratch/` for scratch files and `$TMPDIR` for temporary files.\n"
    return head + files + body + _skills_section(skills) + _memory_section(mem_root, task.project, agent.name)


def task_prompt(task: Rec, notes: str | None = None) -> str:
    """Present the task and requested changes with the installed-coban finish command."""
    out = f"# {tid(task.id)}: {task.title}\n\nProject: {task.project}\n"
    if task.body:
        out += f"\n{task.body.strip()}\n"
    if notes:
        out += f"\n# Review round {task.review_round}: requested changes\n\n{notes.strip()}\n"
    out += "\nWhen finished, follow the submission instructions in your system prompt.\n"
    return out


def attached_references(text: str, references: list[Path]) -> str:
    """List each file Çoban attached using its path inside the checkout."""
    if not references:
        return text
    return text + "\n\n## Attached references\n\n" + "".join(f"- `{path}`\n" for path in references)


def attached_worker_logs(text: str, logs: list[Path]) -> str:
    """List staged read-only worker logs and transcripts for a reviewer."""
    if not logs:
        return text
    return text + "\n\n## Worker logs\n\n" + "".join(f"- `{path}`\n" for path in logs)


def decisions_section(decisions: list[CobanDecision]) -> str:
    """Render the same decision history for sheep, reviewers and task displays."""
    if not decisions:
        return ""
    out = ["\n## Çoban decisions\n"]
    for decision in decisions:
        timestamp = datetime.fromtimestamp(decision.timestamp, UTC).isoformat(timespec="seconds")
        question = f" · {decision.question_id} {decision.question}" if decision.question_id else ""
        out.append(f"{timestamp}{question}\n\n{decision.text}\n")
    return "\n".join(out)


def review_prompt(
    task: Rec, diff_stat: str, checks: str, violations: list[str],
    earlier_rounds: list[ReviewVerdict],
) -> str:
    """Give the reviewer the task, its history and the current checks."""
    out = f"# Review {tid(task.id)}: {task.title}\n\nProject: {task.project}\n"
    if task.body:
        out += f"\n## Task\n\n{task.body.strip()}\n"
    if task.review_round > 0 and earlier_rounds:
        out += "\n## Earlier rounds\n"
        for review in earlier_rounds:
            out += f"\nRound {review.round} ({review.verdict}):\n{review.notes}\n"
    out += f"\n## Worker's summary\n\n{task.summary or '(none)'}\n"
    out += f"\n## Changes (vs {task.base_commit[:10] if task.base_commit else 'base'})\n\n"
    out += f"```\n{diff_stat or '(no changes)'}\n```\n"
    out += f"Inspect with `git diff {task.base_commit}...HEAD`.\n"
    if checks:
        out += f"\n## Checks\n\n{checks}\n"
    if violations:
        out += "\n## Ownership violations\n\n" + "\n".join(f"- {v}" for v in violations) + "\n"
    out += "\nSubmit one of the review verdicts shown in your system prompt.\n"
    return out


def nudge_text(task: Rec, n: int, max_n: int, *, host_commit: bool = False) -> str:
    """Remind a sheep to continue, report a blocker or finish its task."""
    finish = HOST_SUBMISSION if host_commit else WORKER_SUBMISSION
    return (
        f"🐕 Bubi ({n}/{max_n}): you still have work on {tid(task.id)}: {task.title}. "
        f"Continue. If you're blocked, ask for help.\n\n{_ASK_EXAMPLE}\n\n{finish}"
    )
