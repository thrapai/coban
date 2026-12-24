"""Tests for mcp server."""

import asyncio
import json
from typing import Any

import pytest

from coban.core import bubi
from coban.core.context import Ctx
from coban.core.sheep.service import SheepService
from coban.core.tasks.service import TaskService
from tests.conftest import write_agent


@pytest.mark.parametrize("tool,arguments", [
    ("press_keys", {"keys": ["Enter"]}),
    ("peek_sheep", {}),
    ("message_sheep", {"message": "Please continue"}),
])
def test_mcp_explains_deferred_launch(ctx: Ctx, tool: str, arguments: dict[str, Any]) -> None:
    from coban import mcp_server

    task = TaskService.add_task(ctx.store, "api", "Deferred launch")
    run = SheepService.add_run(ctx.store, task.id, "dev", "worker", "shell", "session")

    with pytest.raises(mcp_server.ToolError) as failure:
        asyncio.run(mcp_server.server.call_tool(tool, {"name": run.name, **arguments}))

    assert str(failure.value).endswith(
        f"T-{task.id}'s sheep has not started yet (waiting for launch). Try again when it is running."
    )


def test_mcp_task_effort(ctx: Ctx) -> None:
    from coban import mcp_server

    write_agent(ctx.ws.root, "dev", "true", extra="effort: medium\nefforts: [low, medium]\n")
    mcp_server.create_task("api", "Task", agent="dev", effort="low", review_effort="high")
    task = TaskService.tasks(ctx.store)[0]
    listed = json.loads(mcp_server.list_tasks())[0]
    assert (listed["effort"], listed["review_effort"]) == ("low", "high")
    edited = json.loads(mcp_server.edit_task(f"T-{task.id}", effort="default",
                                           review_effort="default"))
    assert edited["effort"] is None and edited["review_effort"] is None
    agent = json.loads(mcp_server.list_agents())["dev"]
    assert agent["effort"] == "medium" and agent["efforts"] == ["low", "medium"]


def test_mcp_server_lists_tools(ctx: Ctx) -> None:
    from coban import mcp_server

    definitions = {tool.name: tool for tool in asyncio.run(mcp_server.server.list_tools())}
    assert {"status", "create_task", "reply", "merge_task", "usage", "list_profiles"} <= definitions.keys()
    assert {"ask_owner", "list_owner_asks", "close_owner_ask", "park_owner_ask"} <= definitions.keys()
    assert set(definitions["approve"].input_schema["properties"]) == {"id"}
    assert set(definitions["deny"].input_schema["properties"]) == {"id", "why"}
    for name in ("create_task", "edit_task"):
        assert {"after", "effort", "review_effort"} <= definitions[name].input_schema["properties"].keys()
    for name in ("create_task", "edit_task", "dispatch", "retry_task"):
        assert {"runtime", "profile", "review_profile"} <= definitions[name].input_schema["properties"].keys()
    assert "profile" in definitions["usage"].input_schema["properties"]
    assert "add_owns" in definitions["edit_task"].input_schema["properties"]


def test_mcp_list_profiles_list_agents_and_task_profile_overrides(ctx: Ctx) -> None:
    from coban import mcp_server

    ctx.ws.edit_config(lambda config: config.update(
        profiles={
            "codex": {"runtime": "codex", "model": "gpt-6.2-sol", "effort": "medium",
                      "efforts": ["low", "medium", "high", "xhigh"]},
            "neon": {"runtime": "agy", "model": "gemini-4-neon", "efforts": []},
            "opus": {"runtime": "claude", "model": "claude-opus-5-5", "effort": "high",
                     "efforts": ["medium", "high", "max"]},
        },
        defaults={"worker": "codex", "qa": "neon", "reviewer": "opus"},
    ))
    (ctx.ws.root / "agents/backend.md").write_text("---\nrole: worker\n---\nBuild.\n")
    (ctx.ws.root / "agents/docs.md").write_text("---\nrole: worker\nprofile: opus\n---\nDocs.\n")
    (ctx.ws.root / "agents/reviewer.md").write_text("---\nrole: reviewer\n---\nReview.\n")

    profiles = json.loads(mcp_server.list_profiles())
    assert profiles["codex"] == {
        "runtime": "codex", "model": "gpt-6.2-sol", "effort": "medium",
        "efforts": ["low", "medium", "high", "xhigh"], "default": ["worker"],
    }
    assert profiles["neon"]["default"] == ["qa"] and profiles["neon"]["efforts"] == []
    assert profiles["opus"]["default"] == ["reviewer"]

    agents = json.loads(mcp_server.list_agents())
    assert agents["backend"]["profile"] == "codex" and agents["backend"]["model"] == "gpt-6.2-sol"
    assert agents["docs"]["profile"] == "opus" and agents["docs"]["runtime"] == "claude"
    assert agents["reviewer"]["profile"] == "opus" and agents["reviewer"]["effort"] == "high"

    with pytest.raises(mcp_server.ToolError, match="unknown profile 'missing'"):
        mcp_server.create_task("api", "Bad", profile="missing")

    mcp_server.create_task("api", "Task", profile="neon", review_profile="opus")
    task, = json.loads(mcp_server.list_tasks())
    task_id = task["id"]
    assert (task["profile"], task["review_profile"]) == ("neon", "opus")

    edited = json.loads(mcp_server.edit_task(task_id, profile="default", review_profile=""))
    assert (edited["profile"], edited["review_profile"]) == (None, None)

    with pytest.raises(mcp_server.ToolError, match="profile override requires selected task IDs"):
        mcp_server.dispatch(profile="neon")
    mcp_server.dispatch(task_id, profile="neon", review_profile="opus")
    dispatched = json.loads(mcp_server.get_task(task_id))
    assert (dispatched["profile"], dispatched["review_profile"]) == ("neon", "opus")

    TaskService.set_status(ctx.store, int(task_id[2:]), "failed", force=True)
    mcp_server.retry_task(task_id, profile="codex", review_profile="neon")
    retried = json.loads(mcp_server.get_task(task_id))
    assert (retried["profile"], retried["review_profile"]) == ("codex", "neon")


def test_mcp_owner_ask_tools(ctx: Ctx) -> None:
    from coban import mcp_server

    ask = json.loads(mcp_server.ask_owner(
        "decide", "Choose release settings", "Choose settings for the sample release.", project="sample",
        questions=[
            {"text": "Which channel?", "options": [
                {"label": "Stable"},
                {"label": "Preview", "description": "Publish to testers first.", "recommended": True},
            ]},
            {"text": "Is the change log ready?"},
        ],
    ))
    assert ask["id"] == "A-1"
    assert ask["questions"][0]["options"][0] == {
        "label": "Preview", "description": "Publish to testers first.", "recommended": True,
        "display_label": "Preview (Recommended)",
    }
    assert json.loads(mcp_server.list_owner_asks()) == [ask]
    assert mcp_server.park_owner_ask("A-1") == "Parked 1 owner ask(s)."
    assert json.loads(mcp_server.list_owner_asks()) == []
    assert json.loads(mcp_server.list_owner_asks(all=True))[0]["status"] == "parked"
    assert mcp_server.park_owner_ask("A-1", parked=False) == "Unparked 1 owner ask(s)."
    assert json.loads(mcp_server.list_owner_asks())[0]["status"] == "open"
    assert mcp_server.close_owner_ask("A-1") == "Closed 1 owner ask(s)."
    assert json.loads(mcp_server.list_owner_asks(all=True))[0]["status"] == "closed"


def test_mcp_task_runtime_override(ctx: Ctx) -> None:
    from coban import mcp_server

    with pytest.raises(mcp_server.ToolError, match="unknown runtime 'missing'"):
        mcp_server.create_task("api", "Invalid", runtime="missing")
    mcp_server.create_task("api", "Task", runtime="shell")
    task, = json.loads(mcp_server.list_tasks())
    task_id = task["id"]
    assert task["runtime"] == "shell"
    assert json.loads(mcp_server.edit_task(task_id, runtime=""))["runtime"] is None
    with pytest.raises(mcp_server.ToolError, match="requires selected task IDs"):
        mcp_server.dispatch(runtime="claude")
    mcp_server.dispatch(task_id, runtime="claude")
    assert json.loads(mcp_server.get_task(task_id))["runtime"] == "claude"
    TaskService.set_status(ctx.store, int(task_id[2:]), "failed", force=True)
    mcp_server.retry_task(task_id, runtime="codex")
    assert json.loads(mcp_server.get_task(task_id))["runtime"] == "codex"


@pytest.mark.parametrize(("tool", "arguments", "unknown", "hint", "valid"), [
    ("create_task", {"project": "api", "title": "Task"}, "depends_on", "after", "project, title"),
    ("status", {}, "surprise", None, "none"),
    ("peek_sheep", {"name": "worker"}, "line", "lines", "name, lines"),
])
def test_mcp_rejects_unknown_argument(
    ctx: Ctx, tool: str, arguments: dict[str, str], unknown: str, hint: str | None, valid: str,
) -> None:
    from coban import mcp_server

    with pytest.raises(mcp_server.ToolError) as failure:
        asyncio.run(mcp_server.server.call_tool(tool, {**arguments, unknown: "test argument value"}))

    message = str(failure.value)
    assert f"{tool}: unknown argument {unknown!r}" in message
    assert f"Valid arguments: {valid}" in message
    if hint is not None:
        assert f"did you mean {hint!r}?" in message
    assert "test argument value" not in message
    assert TaskService.tasks(ctx.store) == []


def test_mcp_edit_task_dependencies(ctx: Ctx) -> None:
    from coban import mcp_server

    mcp_server.create_task("api", "Prerequisite")
    mcp_server.create_task("api", "Dependent task")
    first, second = sorted(TaskService.tasks(ctx.store), key=lambda task: task.id)
    prerequisite, dependent = f"T-{first.id}", f"T-{second.id}"

    assert json.loads(mcp_server.edit_task(dependent, after=[prerequisite]))["depends_on"] == [prerequisite]
    assert json.loads(mcp_server.edit_task(dependent, title="Updated"))["depends_on"] == [prerequisite]
    assert json.loads(mcp_server.edit_task(dependent, after=None))["depends_on"] == [prerequisite]
    assert json.loads(mcp_server.edit_task(dependent, after=[]))["depends_on"] == []
    assert TaskService.task(ctx.store, second.id).depends_on == []


def test_mcp_edit_task_add_owns(ctx: Ctx) -> None:
    from coban import mcp_server
    from coban.core.dispatch.service import DispatchService

    task = TaskService.create(ctx, "api", "Widen", status="running")
    mcp_server.edit_task(f"T-{task.id}", add_owns=["docs/**"])

    assert TaskService.task(ctx.store, task.id).owns == ["docs/**"]
    assert DispatchService.task_claims(ctx.store, task.id) == ["docs/**"]


def test_mcp_released_workflow_starts_as_todo(
    ctx: Ctx, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from coban import mcp_server

    write_agent(ctx.ws.root, "backend", "true")
    write_agent(ctx.ws.root, "qa", "true")
    def deny_tmux(*args: Any) -> None:
        raise PermissionError("tmux unavailable")

    monkeypatch.setattr(bubi.tmux, "ensure_session", deny_tmux)
    mcp_server.run_workflow("feature", "api", "Released", dispatch_now=True)
    assert len(TaskService.tasks(ctx.store)) == 2
    transitions = ctx.store.q("SELECT data FROM events WHERE kind='task.status'")
    assert transitions
    assert all(json.loads(event.data)["old"] != "draft" for event in transitions)
