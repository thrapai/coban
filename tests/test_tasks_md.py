"""Tests for tasks md."""


import pytest

from coban.core.context import Ctx
from coban.core.inbox.service import InboxService
from coban.core.sheep.service import SheepService
from coban.core.tasks.service import TaskService
from tests.conftest import write_agent


def test_markdown_task_effort_roundtrip(ctx: Ctx) -> None:
    write_agent(ctx.ws.root, "dev", "true")
    task = TaskService.create(ctx, "api", "Task", agent="dev", effort="low", review_effort="high")
    path = next((ctx.ws.tasks_dir / "api").glob("*.md"))
    text = path.read_text()
    assert "effort: low\n" in text and "review_effort: high\n" in text
    path.write_text(text.replace("effort: low", "effort: medium")
                   .replace("review_effort: high", "review_effort: default"))
    assert TaskService.import_changes(ctx)
    task = TaskService.task(ctx.store, task.id)
    assert task.effort == "medium" and task.review_effort is None
    TaskService.set_status(ctx.store, task.id, "todo")
    TaskService.set_status(ctx.store, task.id, "running")
    text = path.read_text()
    path.write_text(text.replace("effort: medium", "effort: null"))
    assert any("only change before" in note for note in TaskService.import_changes(ctx))
    assert TaskService.task(ctx.store, task.id).effort == "medium"


def test_markdown_task_runtime_roundtrip(ctx: Ctx) -> None:
    folder = ctx.ws.tasks_dir / "api"
    folder.mkdir(exist_ok=True)
    (folder / "idea.md").write_text("---\ntitle: Task\nruntime: shell\n---\n")
    assert TaskService.import_changes(ctx) == ["created T-1 from idea.md"]
    task, = TaskService.tasks(ctx.store)
    assert task.runtime == "shell"
    path, = folder.glob("T-*.md")
    text = path.read_text()
    assert "runtime: shell\n" in text
    path.write_text(text.replace("runtime: shell", "runtime: null"))
    assert TaskService.import_changes(ctx)
    assert TaskService.task(ctx.store, task.id).runtime is None


@pytest.mark.parametrize("edit", ["effort: max", "agent: missing", "agent: null"])
def test_markdown_refusal_preserves_allowed_edits(ctx: Ctx, edit: str) -> None:
    write_agent(ctx.ws.root, "dev", "true")
    task = TaskService.create(ctx, "api", "Task", body="Old body", agent="dev", effort="low")
    TaskService.set_status(ctx.store, task.id, "running", force=True)
    path = next((ctx.ws.tasks_dir / "api").glob("*.md"))
    field = edit.split(":")[0]
    original = "effort: low" if field == "effort" else "agent: dev"
    path.write_text(path.read_text().replace(original, edit)
                    .replace("title: Task", "title: Changed").replace("Old body", "New body"))
    notes = TaskService.import_changes(ctx)
    saved = TaskService.task(ctx.store, task.id)
    assert (saved.title, saved.body, saved.agent, saved.effort) == (
        "Changed", "New body", "dev", "low")
    assert sum("only change before" in note for note in notes) == 1
    assert TaskService.import_changes(ctx) == []
    assert original in next((ctx.ws.tasks_dir / "api").glob("*.md")).read_text()


def test_markdown_invalid_effort_keeps_valid_launch_edit(ctx: Ctx) -> None:
    write_agent(ctx.ws.root, "dev", "true")
    task = TaskService.create(ctx, "api", "Task", agent="dev", effort="low")
    path = next((ctx.ws.tasks_dir / "api").glob("*.md"))
    path.write_text(path.read_text().replace("effort: low", "effort: max")
                    .replace("review_effort: null", "review_effort: high"))
    assert any("allowed levels" in note for note in TaskService.import_changes(ctx))
    saved = TaskService.task(ctx.store, task.id)
    assert (saved.effort, saved.review_effort) == ("low", "high")
    assert TaskService.import_changes(ctx) == []


def test_markdown_can_clear_stopped_agent(ctx: Ctx) -> None:
    write_agent(ctx.ws.root, "dev", "true")
    task = TaskService.create(ctx, "api", "Task", agent="dev")
    path = next((ctx.ws.tasks_dir / "api").glob("*.md"))
    path.write_text(path.read_text().replace("agent: dev", "agent: null"))
    assert TaskService.import_changes(ctx)
    assert TaskService.task(ctx.store, task.id).agent is None
    assert TaskService.import_changes(ctx) == []


@pytest.mark.parametrize("effort", ["high", "max"])
def test_markdown_new_task_effort(ctx: Ctx, effort: str) -> None:
    write_agent(ctx.ws.root, "dev", "true")
    folder = ctx.ws.tasks_dir / "api"
    folder.mkdir(exist_ok=True)
    path = folder / "idea.md"
    path.write_text(f"---\ntitle: Task\nagent: dev\neffort: {effort}\nreview_effort: high\n---\n")
    notes = TaskService.import_changes(ctx)
    if effort == "max":
        assert TaskService.tasks(ctx.store) == []
        assert any("allowed levels" in note for note in notes)
        assert path.exists()
    else:
        task = TaskService.tasks(ctx.store)[0]
        assert task.effort == "high" and task.review_effort == "high"


def test_markdown_roundtrip(ctx):
    t = TaskService.add_task(ctx.store, "api", "Add limits", body="Body here")
    path = next((ctx.ws.tasks_dir / "api").glob("T-1-*.md"))
    assert "title: Add limits" in path.read_text()
    path.write_text(path.read_text().replace("Body here", "New body").replace(
        "status: todo", "status: cancelled"))
    TaskService.import_changes(ctx)
    t = TaskService.task(ctx.store, t.id)
    assert (t.body, t.status) == ("New body", "cancelled")


@pytest.mark.parametrize("body", ["", "Original body\n\n## Çoban decisions\n\nUser-written heading."])
def test_markdown_import_keeps_decisions_out_of_the_body(ctx: Ctx, body: str) -> None:
    task = TaskService.create(ctx, "api", "Mirror decisions", body=body)
    worker = SheepService.add_run(ctx.store, task.id, "dev", "worker", "shell", "session")
    InboxService.send_safely(ctx, worker, "Canonical instruction")
    path = next((ctx.ws.tasks_dir / "api").glob("*.md"))
    text = path.read_text()
    assert text.count("## Çoban decisions") == body.count("## Çoban decisions") + 1
    path.write_text(text.replace("Original body", "Edited body")
                    .replace("Canonical instruction", "Edited instruction"))

    assert TaskService.import_changes(ctx)
    assert TaskService.task(ctx.store, task.id).body == body.replace("Original body", "Edited body")
    assert "Canonical instruction" in path.read_text() and "Edited instruction" not in path.read_text()


def test_markdown_new_file_creates_task(ctx):
    d = ctx.ws.tasks_dir / "api"
    d.mkdir(parents=True, exist_ok=True)
    (d / "idea.md").write_text("---\ntitle: From a file\n---\nDetails\n")
    TaskService.import_changes(ctx)
    t = TaskService.tasks(ctx.store)[-1]
    assert t.title == "From a file" and t.body == "Details"
    assert not (d / "idea.md").exists()


@pytest.mark.parametrize("title,stored_title", [
    ("2026", "2026"),
    ("yes", "1"),
    ("1.5", "1.5"),
    ("1.0", "1.0"),
    ("'  Title  '", "  Title  "),
])
def test_markdown_new_file_accepts_yaml_scalar_title(
    ctx: Ctx, title: str, stored_title: str,
) -> None:
    folder = ctx.ws.tasks_dir / "api"
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / "new.md"
    path.write_text(f"---\ntitle: {title}\n---\n\nBody")

    assert TaskService.import_changes(ctx) == ["created T-1 from new.md"]
    task, = TaskService.tasks(ctx.store)
    assert (task.title, task.body, task.status) == (stored_title, "Body", "draft")
    assert not path.exists()
    assert TaskService.import_changes(ctx) == []


def test_markdown_draft_release_and_hold(ctx: Ctx) -> None:
    task = TaskService.create(ctx, "api", "Plan")
    path = next((ctx.ws.tasks_dir / "api").glob("*.md"))
    for old, new in (("draft", "todo"), ("todo", "draft")):
        path.write_text(path.read_text().replace(f"status: {old}", f"status: {new}"))
        TaskService.import_changes(ctx)
        assert TaskService.task(ctx.store, task.id).status == new
        assert f"status: {new}" in path.read_text()
    assert TaskService.cancel(ctx, task.id).status == "cancelled"


def test_markdown_task_profile_roundtrip(ctx: Ctx) -> None:
    ctx.ws.edit_config(lambda config: config.update(
        profiles={
            "opus": {"runtime": "claude", "model": "claude-opus-5-5", "effort": "high",
                     "efforts": ["medium", "high", "max"]},
            "fast": {"runtime": "claude", "model": "claude-sonnet-5", "effort": "low",
                     "efforts": ["low", "medium"]},
        },
        defaults={"worker": "opus", "reviewer": "opus"},
    ))
    (ctx.ws.root / "agents/dev.md").write_text("---\nrole: worker\n---\nWork\n")
    (ctx.ws.root / "agents/reviewer.md").write_text("---\nrole: reviewer\n---\nReview\n")
    folder = ctx.ws.tasks_dir / "api"
    folder.mkdir(exist_ok=True)
    (folder / "idea.md").write_text(
        "---\ntitle: Profiled\nagent: dev\nprofile: opus\nreview_profile: fast\n"
        "effort: max\nreview_effort: low\n---\nBody\n"
    )
    assert TaskService.import_changes(ctx) == ["created T-1 from idea.md"]
    task, = TaskService.tasks(ctx.store)
    assert (task.profile, task.review_profile, task.effort, task.review_effort) == ("opus", "fast", "max", "low")
    path, = folder.glob("T-1-*.md")
    text = path.read_text()
    assert "profile: opus\n" in text and "review_profile: fast\n" in text

    path.write_text(text.replace("profile: opus", "profile: fast").replace("title: Profiled", "title: Renamed"))
    notes = TaskService.import_changes(ctx)
    assert any("allowed levels: low, medium" in note for note in notes)
    saved = TaskService.task(ctx.store, task.id)
    assert (saved.title, saved.profile, saved.effort) == ("Renamed", "opus", "max")

    text = next(folder.glob("T-1-*.md")).read_text()
    next(folder.glob("T-1-*.md")).write_text(
        text.replace("profile: opus", "profile: fast").replace("effort: max", "effort: low")
        .replace("review_profile: fast", "review_profile: null")
        .replace("review_effort: low", "review_effort: default")
    )
    assert TaskService.import_changes(ctx) == ["updated T-1 from Markdown"]
    saved = TaskService.task(ctx.store, task.id)
    assert (saved.profile, saved.effort, saved.review_profile, saved.review_effort) == ("fast", "low", None, None)
    rendered = next(folder.glob("T-1-*.md")).read_text()
    assert "profile: fast\n" in rendered and "review_profile:" not in rendered

    TaskService.set_status(ctx.store, task.id, "running", force=True)
    path = next(folder.glob("T-1-*.md"))
    path.write_text(path.read_text().replace("profile: fast", "profile: opus"))
    assert any("only change before" in note for note in TaskService.import_changes(ctx))
    assert TaskService.task(ctx.store, task.id).profile == "fast"
