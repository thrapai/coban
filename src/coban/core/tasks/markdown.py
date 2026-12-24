"""Mirror SQLite tasks to editable tasks/<project>/T-<id>-<slug>.md files."""

from __future__ import annotations

import hashlib
from typing import TYPE_CHECKING

import yaml

from coban.config import ConfigError, split_frontmatter
from coban.core.prompts.service import PromptService
from coban.core.tasks import crud
from coban.core.tasks.models import CobanDecision, MirrorImportRequest
from coban.core.usage.service import UsageService
from coban.gitops import slugify
from coban.prompt import decisions_section
from coban.store import Rec, StateError, parse_tid, tid

if TYPE_CHECKING:
    from coban.core.context import Ctx

USER_STATUSES = {"draft", "todo", "cancelled"}
DECISIONS_MARKER = "\n<!-- coban: generated decisions -->\n"


def _hash(text: str) -> str:
    return hashlib.sha1(text.encode(), usedforsecurity=False).hexdigest()


def render(task: Rec, decisions: list[CobanDecision] | None = None) -> str:
    """Render task frontmatter, body and optional decision history."""
    meta = {
        "id": tid(task.id),
        "project": task.project,
        "title": task.title,
        "status": task.status,
        "agent": task.agent,
        "effort": task.effort,
        "review_effort": task.review_effort,
        "owns": task.owns,
        "depends_on": [tid(d) for d in task.depends_on],
    }
    for field in ("profile", "review_profile", "runtime", "review_runtime"):
        if task.get(field) is not None:
            meta[field] = task[field]
    if task.branch:
        meta["branch"] = task.branch
    if task.summary:
        meta["summary"] = task.summary
    if task.pr_url:
        meta["pr"] = task.pr_url
    if task.get("then_note"):
        meta["then"] = task.then_note
    if task.get("usage") is not None:
        meta["usage"] = task.usage
    if task.get("auto_approvals", {}).get("count"):
        meta["auto_approvals"] = task.auto_approvals
    front = yaml.safe_dump(meta, sort_keys=False, allow_unicode=True, width=1000)
    return f"---\n{front}---\n\n{task.body.strip()}\n" + decisions_section(decisions or [])


def export(ctx: Ctx, task_id: int) -> None:
    """Write the canonical task file and record its content hash."""
    task = crud.task(ctx.store, task_id)
    task["auto_approvals"] = PromptService.approvals(ctx, task_id)
    if task.summary or task.status in ("merged", "cancelled", "failed", "submitted"):
        task["usage"] = dict(UsageService.task_total(ctx, task_id))
    d = ctx.ws.tasks_dir / task.project
    d.mkdir(parents=True, exist_ok=True)
    path = d / f"{tid(task.id)}-{slugify(task.title)}.md"
    for old in d.glob(f"{tid(task.id)}-*.md"):
        if old != path:
            old.unlink()
    text = render(task)
    decisions = crud.decisions(ctx.store, task_id)
    if decisions:
        text += DECISIONS_MARKER + decisions_section(decisions)
    if not path.exists() or path.read_text() != text:
        path.write_text(text)
    if task.md_hash != _hash(text):
        crud.set_markdown_hash(ctx.store, task.id, _hash(text))


def import_changes(ctx: Ctx) -> list[str]:
    """Apply human edits and return messages about changes.

    Editable fields include title, agent, profile, review_profile, runtime, effort, review_runtime,
    review_effort, owns, depends_on, body and status (draft/todo/cancelled). Files without an id
    create draft tasks.
    """
    from coban.core.tasks.service import TaskService

    root = ctx.ws.tasks_dir
    if not root.exists():
        return []
    notes = []
    for path in sorted(root.glob("*/*.md")):
        text = path.read_text()
        try:
            meta, body = split_frontmatter(text)
            request = MirrorImportRequest(metadata=meta, body=body)
            meta = request.metadata
            body = ("\n" + request.body).partition(DECISIONS_MARKER)[0].strip()
        except Exception as e:  # noqa: BLE001 - report, don't crash every command
            notes.append(f"{path}: cannot parse ({e})")
            continue
        if not meta.get("id"):
            if not meta.get("title"):
                continue
            try:
                task = TaskService.create(
                    ctx,
                    project=meta.get("project") or path.parent.name,
                    title=meta["title"],
                    body=body,
                    agent=meta.get("agent"),
                    profile=meta.get("profile"),
                    review_profile=meta.get("review_profile"),
                    runtime=meta.get("runtime"),
                    owns=list(meta.get("owns") or []),
                    depends_on=[parse_tid(d) for d in meta.get("depends_on") or []],
                    effort=meta.get("effort"),
                    review_effort=meta.get("review_effort"),
                    review_runtime=meta.get("review_runtime"),
                )
            except (ConfigError, StateError, ValueError) as e:
                notes.append(f"{path}: {e}")
                continue
            path.unlink()
            export(ctx, task.id)
            notes.append(f"created {tid(task.id)} from {path.name}")
            continue
        try:
            task = crud.task(ctx.store, parse_tid(meta["id"]))
        except (StateError, ValueError):
            continue
        if task.md_hash == _hash(text):
            continue
        fields = {
            "title": meta.get("title") or task.title,
            "agent": meta.get("agent"),
            "owns": list(meta.get("owns") or []),
            "depends_on": [parse_tid(d) for d in meta.get("depends_on") or []],
            "body": body,
        }
        launch_fields = {k: v for k, v in fields.items() if k in ("agent", "owns") and v != task[k]}
        for field in ("effort", "review_effort"):
            if field in meta and meta[field] != task[field]:
                launch_fields[field] = "default" if meta[field] is None else meta[field]
        for field in ("profile", "review_profile"):
            value = meta.get(field)
            if value != task[field]:
                launch_fields[field] = value
        for field in ("runtime", "review_runtime"):
            if field in meta and meta[field] != task[field]:
                launch_fields[field] = meta[field]
        try:
            TaskService.edit_fields(ctx, task.id, launch_fields)
        except (ConfigError, StateError):
            for field, value in launch_fields.items():
                try:
                    TaskService.edit_fields(ctx, task.id, {field: value})
                except (ConfigError, StateError) as e:
                    notes.append(f"{path}: {e}")
        for field in ("agent", "owns"):
            fields.pop(field)
        crud.update_task(ctx.store, task.id, **fields)
        status = meta.get("status")
        if status != task.status and status in USER_STATUSES:
            try:
                TaskService.set_status(ctx.store, task.id, status)
                if status == "cancelled":
                    TaskService.prune_terminal_locks(ctx)
            except StateError as e:
                notes.append(str(e))
        ctx.store.event("task.edited_md", task.id)
        export(ctx, task.id)
        notes.append(f"updated {tid(task.id)} from Markdown")
    return notes
