"""MCP connections retain their surface while compatible calls pick up reinstalls."""

import ast
import asyncio
import json
import shutil
import subprocess
import time
from dataclasses import asdict
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from coban import mcp_server
from coban.cli import app
from coban.core.context import Ctx


@pytest.fixture
def connection(ctx: Ctx, monkeypatch: pytest.MonkeyPatch) -> None:
    from coban.core.mcp.service import McpSession

    monkeypatch.setattr(mcp_server, "session", McpSession(dict(mcp_server.session.surface)))
    monkeypatch.setattr(mcp_server.server, "run", lambda: None)
    mcp_server.serve()
    ctx.store.put("bubi.last_pass", str(time.time()))


def test_no_reinstall_calls_locally_without_subprocess(
    connection: None, monkeypatch: pytest.MonkeyPatch,
) -> None:
    def unexpected(*args: Any, **kwargs: Any) -> None:
        pytest.fail("unchanged install must not spawn a subprocess")

    with monkeypatch.context() as patch:
        patch.setattr(subprocess, "run", unexpected)
        assert json.loads(mcp_server.list_tasks()) == []
        assert json.loads(mcp_server.list_tasks()) == []


@pytest.mark.parametrize("change", ["same", "added", "removed", "parameters"])
def test_reinstall_uses_new_code_and_reports_surface_changes(
    ctx: Ctx, connection: None, monkeypatch: pytest.MonkeyPatch, change: str,
) -> None:
    from coban.core.mcp.service import McpService

    surface = dict(mcp_server.session.surface)
    if change == "added":
        surface["future_tool"] = "() -> str"
    elif change == "removed":
        del surface["list_tasks"]
    elif change == "parameters":
        surface["list_tasks"] = "(required: str) -> str"
    calls = []

    def installed(command: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        request = json.loads(kwargs["input"])
        calls.append(request)
        response = ({"stamp": "new", "surface": surface} if request["tool"] is None
                    else "new implementation")
        return subprocess.CompletedProcess(command, 0, json.dumps(response), "")

    real_run = subprocess.run

    def transport(command: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        if "mcp-call" in command:
            return installed(command, **kwargs)
        return real_run(command, **kwargs)

    monkeypatch.setattr(subprocess, "run", transport)
    monkeypatch.setattr("coban.core.mcp.service.install_stamp", lambda: "new")
    before = asyncio.run(mcp_server.server.list_tools())
    result = mcp_server.list_tasks()
    assert result == ("new implementation" if change in {"same", "added"} else "[]")
    mcp_server.list_tasks()
    assert sum(call["tool"] is None for call in calls) == 1
    assert asyncio.run(mcp_server.server.list_tools()) == before
    from coban.core.report.service import ReportService

    status = asdict(ReportService.status(ctx))
    assert not status["warnings"]
    assert status["notes"] == ([] if change == "same" else [McpService.RECONNECT_NOTE])


def test_hidden_transport_preserves_result_and_reports_schema(ctx: Ctx) -> None:
    request = {"tool": "list_tasks", "arguments": {"status": None, "project": None}}
    result = CliRunner().invoke(app, ["mcp-call"], input=json.dumps(request))
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout) == "[]"
    result = CliRunner().invoke(app, ["mcp-call"], input=json.dumps({"tool": None}))
    assert result.exit_code == 0, result.output
    assert "list_tasks" in json.loads(result.stdout)["surface"]


def test_reinstall_executes_fresh_python_code(
    ctx: Ctx, connection: None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import coban

    package = tmp_path / "installed" / "coban"
    shutil.copytree(Path(coban.__file__).parent, package,
                    ignore=shutil.ignore_patterns("__pycache__"))
    module = package / "mcp_server.py"
    source = module.read_text()
    tool = next(node for node in ast.parse(source).body
                if isinstance(node, ast.FunctionDef) and node.name == "list_tasks")
    lines = source.splitlines(keepends=True)
    lines.insert(tool.body[0].lineno - 1, '    return "fresh installed code"\n')
    module.write_text("".join(lines))
    stat = (package / "__init__.py").stat()
    stamp = f"{coban.__version__}:{stat.st_ino}:{stat.st_mtime_ns}:{stat.st_size}"
    monkeypatch.setenv("PYTHONPATH", str(package.parent))
    monkeypatch.setattr("coban.core.mcp.service.install_stamp", lambda: stamp)
    assert mcp_server.list_tasks() == "fresh installed code"
    assert mcp_server.list_tasks() == "fresh installed code"
    body = '  keep whitespace\n"quotes" and $shell syntax\n'
    mcp_server.create_task("api", "Remote creation", body=body)
    from coban.core.tasks.service import TaskService

    tasks = TaskService.tasks(ctx.store)
    assert len(tasks) == 1 and tasks[0].body == body
    status = json.loads(mcp_server.status())
    assert status["warnings"] == status["notes"] == []


def test_failed_refresh_can_be_retried(
    connection: None, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("coban.core.mcp.service.install_stamp", lambda: "new")
    before = mcp_server.session.stamp
    real_run = subprocess.run

    def unavailable(command: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        if "mcp-call" in command:
            return subprocess.CompletedProcess(command, 1, "", "install not ready")
        return real_run(command, **kwargs)

    monkeypatch.setattr(subprocess, "run", unavailable)
    with pytest.raises(mcp_server.ToolError, match="install not ready"):
        mcp_server.list_tasks()
    assert mcp_server.session.stamp == before


@pytest.mark.parametrize("forwarded", [False, True], ids=["local", "installed"])
def test_tool_failure_preserves_user_message(
    ctx: Ctx, connection: None, monkeypatch: pytest.MonkeyPatch, forwarded: bool,
) -> None:
    from tests.conftest import write_agent

    write_agent(ctx.ws.root, "reviewer", "true", role="reviewer", extra="efforts: [medium, high]\n")
    if forwarded:
        monkeypatch.setattr(mcp_server.session, "installed_surface", dict(mcp_server.session.surface))
    with pytest.raises(mcp_server.ToolError) as failure:
        mcp_server.create_task("api", "Invalid effort", review_effort="low")
    assert str(failure.value) == (
        "review_effort 'low' for agent 'reviewer' is not allowed; allowed levels: medium, high"
    )
    assert "Traceback" not in str(failure.value)


def test_transport_unexpected_failure_has_no_traceback() -> None:
    from coban.core.mcp.service import McpService

    def broken() -> str:
        raise RuntimeError("tool failed")

    assert McpService.execute({"tool": "broken"}, {"broken": broken}, {"broken": "()"}) == {
        "error": "RuntimeError: tool failed",
    }
