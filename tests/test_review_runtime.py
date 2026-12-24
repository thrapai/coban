"""Tests for reviewer runtime overrides and task CLI list options."""

from pathlib import Path

import pytest
from typer.testing import CliRunner

from coban import mcp_server, tmux
from coban.cli import app
from coban.core.context import Ctx
from coban.core.sheep.service import SheepService
from coban.core.tasks.service import TaskService
from coban.runtimes.base import LaunchSpec, TmuxRuntime
from tests.conftest import write_agent


@pytest.mark.parametrize(("role", "runtime", "review_runtime", "expected"), [
    ("reviewer", "codex", "claude", "claude"),
    ("reviewer", "codex", None, "codex"),
    ("reviewer", None, None, "shell"),
    ("worker", "codex", "claude", "codex"),
    ("worker", None, "claude", "shell"),
    ("qa", None, "claude", "shell"),
])
def test_launch_uses_review_runtime_only_for_reviewer(
    ctx: Ctx, project_repo: Path, monkeypatch: pytest.MonkeyPatch,
    role: str, runtime: str | None, review_runtime: str | None, expected: str,
) -> None:
    write_agent(ctx.ws.root, "agent", "true", role=role, extra=(
        "models: {claude: claude-model, codex: codex-model, shell: shell-model}\n"
    ))
    task = TaskService.create(ctx, "api", "Choose runtime", agent="agent",
                              runtime=runtime, review_runtime=review_runtime)
    task = TaskService.update_task(ctx.store, task.id, worktree=str(project_repo))
    launches: list[tuple[str, str | None]] = []

    def start(adapter: TmuxRuntime, spec: LaunchSpec) -> str:
        launches.append((adapter.name, spec.agent.model))
        return "s:w"

    monkeypatch.setattr(tmux, "ensure_session", lambda *args: None)
    monkeypatch.setattr(TmuxRuntime, "start", start)
    assert SheepService.start(ctx, task, "agent", role, "Start").runtime == expected
    assert launches == [(expected, f"{expected}-model")]


@pytest.mark.parametrize("command", ["add", "create"])
def test_cli_sets_shows_and_clears_review_runtime(ctx: Ctx, command: str) -> None:
    write_agent(ctx.ws.root, "dev", "true")
    runner = CliRunner()

    def invoke(*args: str) -> str:
        result = runner.invoke(app, list(args), terminal_width=240)
        assert result.exit_code == 0, (result.output, result.exception)
        return result.stdout

    invoke("task", command, "api", "Split runtimes", "--agent", "dev",
           "--runtime", "codex", "--review-runtime", "claude", "--review-effort", "high")
    assert TaskService.task(ctx.store, 1).review_runtime == "claude"
    assert "review_runtime: claude" in invoke("task", "show", "T-1")
    for args in (("status",), ("task", "list")):
        assert "dev (codex) · reviewer (claude @ high)" in invoke(*args)
    invoke("task", "edit", "T-1", "--review-runtime", "shell")
    assert TaskService.task(ctx.store, 1).review_runtime == "shell"
    invoke("task", "edit", "T-1", "--review-runtime", "")
    task = TaskService.task(ctx.store, 1)
    assert (task.runtime, task.review_runtime) == ("codex", None)


def test_mcp_validates_and_clears_review_runtime(ctx: Ctx) -> None:
    with pytest.raises(mcp_server.ToolError, match="unknown runtime 'missing'"):
        mcp_server.create_task("api", "Invalid", review_runtime="missing")
    mcp_server.create_task("api", "Task", review_runtime="claude")
    assert TaskService.task(ctx.store, 1).review_runtime == "claude"
    with pytest.raises(mcp_server.ToolError, match="unknown runtime 'missing'"):
        mcp_server.edit_task("T-1", review_runtime="missing")
    mcp_server.edit_task("T-1", review_runtime="")
    assert TaskService.task(ctx.store, 1).review_runtime is None
    TaskService.set_status(ctx.store, 1, "running", force=True)
    with pytest.raises(mcp_server.ToolError, match="review_runtime.*only change before"):
        mcp_server.edit_task("T-1", review_runtime="claude")


def test_markdown_roundtrips_review_runtime(ctx: Ctx) -> None:
    folder = ctx.ws.tasks_dir / "api"
    folder.mkdir(exist_ok=True)
    (folder / "idea.md").write_text("---\ntitle: Task\nreview_runtime: claude\n---\n")
    assert TaskService.import_changes(ctx) == ["created T-1 from idea.md"]
    assert TaskService.task(ctx.store, 1).review_runtime == "claude"
    path, = folder.glob("T-*.md")
    for old, new, expected in (("claude", "shell", "shell"), ("shell", "null", None)):
        text = path.read_text()
        assert f"review_runtime: {old}\n" in text
        path.write_text(text.replace(f"review_runtime: {old}", f"review_runtime: {new}"))
        assert TaskService.import_changes(ctx) == ["updated T-1 from Markdown"]
        assert TaskService.task(ctx.store, 1).review_runtime == expected


def test_cli_accepts_comma_separated_and_repeated_task_options(ctx: Ctx) -> None:
    for title in ("First", "Second", "Third", "Fourth"):
        TaskService.create(ctx, "api", title)
    runner = CliRunner()
    result = runner.invoke(app, ["task", "add", "api", "Task", "--owns", "a,b", "--owns", "c",
                                 "--after", "T-1,T-2", "--after", "T-3"])
    assert result.exit_code == 0, (result.output, result.exception)
    task = TaskService.task(ctx.store, 5)
    assert task.owns == ["a", "b", "c"] and task.depends_on == [1, 2, 3]

    result = runner.invoke(app, ["task", "edit", "T-5", "--owns", "d", "--owns", "e,f",
                                 "--after", "T-2", "--after", "T-3,T-4"])
    assert result.exit_code == 0, (result.output, result.exception)
    task = TaskService.task(ctx.store, 5)
    assert task.owns == ["d", "e", "f"] and task.depends_on == [2, 3, 4]
