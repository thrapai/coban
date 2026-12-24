"""Tests for workflow expansion and release."""

import pytest

from coban.core.context import Ctx
from coban.core.tasks.service import TaskService
from coban.core.workflows.service import WorkflowService
from tests.conftest import write_agent


@pytest.mark.parametrize("dispatch_now", [False, True])
def test_workflow_release(ctx: Ctx, dispatch_now: bool) -> None:
    from coban import mcp_server

    write_agent(ctx.ws.root, "backend", "true")
    write_agent(ctx.ws.root, "qa", "true")
    created = WorkflowService.run(ctx, "feature", "api", "Core", dispatch_now=dispatch_now)
    assert [t.status for t in created] == ["todo" if dispatch_now else "draft"] * 2
    assert not ctx.store.q("SELECT * FROM events WHERE kind='task.status'")
    mcp_server.run_workflow("feature", "api", "MCP")
    assert [t.status for t in TaskService.tasks(ctx.store)[-2:]] == ["draft", "draft"]
