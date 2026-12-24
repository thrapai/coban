"""MCP task lists stay compact while individual tasks expose their details."""

import json

import pytest
from typer.testing import CliRunner

from coban import mcp_server
from coban.cli import app
from coban.core.context import Ctx
from coban.core.tasks.service import TaskService
from coban.core.tasks.types import TASK_STATUSES, TERMINAL
from coban.core.usage.service import UsageService

SHORT_FIELDS = ["id", "project", "title", "status", "agent", "profile", "review_profile", "runtime",
                "effort", "review_effort", "depends_on", "branch"]


def test_list_tasks_defaults_to_open_short_records(ctx: Ctx) -> None:
    for status in TASK_STATUSES:
        TaskService.add_task(ctx.store, "api", status, body="Long body", status=status)
    listed = json.loads(mcp_server.list_tasks())
    assert {task["status"] for task in listed} == set(TASK_STATUSES) - TERMINAL
    assert all(list(task) == SHORT_FIELDS for task in listed)


def test_list_tasks_all_full_and_filters(ctx: Ctx) -> None:
    task = TaskService.add_task(ctx.store, "api", "Finished", body="Details", owns=["src/**"],
                                status="merged")
    TaskService.update_task(ctx.store, task.id, summary="Worker summary", branch="feature")
    TaskService.add_task(ctx.store, "api", "Cancelled", status="cancelled")
    listed = json.loads(mcp_server.list_tasks(status="all", full=True))
    assert len(listed) == 2
    assert list(listed[0]) == SHORT_FIELDS + ["owns", "summary", "body"]
    assert listed[0]["body"] == "Details"
    assert listed[0]["summary"] == "Worker summary"
    assert listed[0]["owns"] == ["src/**"]
    assert listed[0]["branch"] == "feature"
    assert len(json.loads(mcp_server.list_tasks(status="merged,cancelled", project="api"))) == 2
    assert json.loads(mcp_server.list_tasks(status="all", project="other")) == []
    assert json.loads(mcp_server.list_tasks(project="other")) == []


def test_get_task_and_cli_show_full_details(ctx: Ctx) -> None:
    dependency = TaskService.add_task(ctx.store, "api", "Dependency")
    task = TaskService.add_task(ctx.store, "api", "Task", body="Full body", owns=["src/**"],
                                depends_on=[dependency.id], effort="low", review_effort="high", runtime="shell")
    TaskService.update_task(ctx.store, task.id, summary="Full summary", branch="feature",
                            worktree="/tmp/task-worktree")
    record = json.loads(mcp_server.get_task(f"T-{task.id}"))
    assert record == {
        "id": f"T-{task.id}", "project": "api", "title": "Task", "status": "todo",
        "agent": None, "profile": None, "review_profile": None, "runtime": "shell",
        "effort": "low", "review_effort": "high", "owns": ["src/**"],
        "depends_on": [f"T-{dependency.id}"], "branch": "feature", "body": "Full body",
        "summary": "Full summary", "worktree": "/tmp/task-worktree",
        "usage": dict(UsageService.task_total(ctx, task.id)),
        "then": None, "decisions": [], "shots": [],
    }
    assert list(record) == SHORT_FIELDS + ["owns", "summary", "body", "worktree", "usage", "then", "decisions", "shots"]
    assert json.loads(mcp_server.get_task(str(task.id))) == record
    result = CliRunner().invoke(app, ["task", "show", f"T-{task.id}"])
    assert result.exit_code == 0
    for detail in ("Full body", "Full summary", "feature", "/tmp/task-worktree", "usage:", "runtime: shell"):
        assert detail in result.stdout


def test_get_task_unknown_id(ctx: Ctx) -> None:
    with pytest.raises(mcp_server.ToolError, match="^no task T-99999$"):
        mcp_server.get_task("T-99999")
