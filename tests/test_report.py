"""Tests for report."""

import json
import time
from dataclasses import asdict

import pytest

from coban.core.bubi import BubiService
from coban.core.context import Ctx
from coban.core.inbox.service import InboxService
from coban.core.prompts.service import PromptService
from coban.core.report.service import ReportService
from coban.core.sheep.service import SheepService
from coban.core.tasks.service import TaskService
from tests.conftest import write_agent
from tests.helpers import _prompt_screen


@pytest.mark.parametrize("answer", ["approve", "deny", "keys"])
def test_status_refreshes_prompt_after_answer(ctx: Ctx, monkeypatch: pytest.MonkeyPatch, answer: str) -> None:
    """An answered menu disappears from status before the next watchdog pass."""
    write_agent(ctx.ws.root, "dev", "true")
    task = TaskService.create(ctx, "api", "Task", agent="dev")
    TaskService.set_status(ctx.store, task.id, "running", force=True)
    run = SheepService.add_run(ctx.store, task.id, "dev", "worker", "codex", "test")
    SheepService.update_run(ctx.store, run.id, state="working", target="s:w")
    screen = _prompt_screen("codex")

    def clear_prompt(target: str, *keys: str) -> None:
        nonlocal screen
        screen = "› Ask Codex to do anything"

    monkeypatch.setattr("coban.tmux.is_alive", lambda target: True)
    monkeypatch.setattr("coban.tmux.capture", lambda target, lines: screen)
    monkeypatch.setattr("coban.tmux.send_keys", clear_prompt)
    BubiService.run_pass(ctx)
    status = ReportService.status(ctx)
    assert status.sheep[0].state == "blocked: permission"
    assert any(line.startswith("Approval ") for line in status.inbox)

    if answer == "keys":
        SheepService.press(ctx, SheepService.run(ctx.store, run.id), ["Enter"])
    else:
        item, = (item for item in InboxService.inbox(ctx.store) if item.kind == "approval")
        InboxService.answer_approval(ctx, item.id, why="Skip this command" if answer == "deny" else None)

    status = ReportService.status(ctx)
    assert status.sheep[0].state == "working"
    assert not any(line.startswith("Approval ") for line in status.inbox)


def test_status_preserves_open_model_picker(ctx: Ctx, monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep reporting a popup that the watchdog still sees on screen."""
    write_agent(ctx.ws.root, "dev", "true")
    task = TaskService.create(ctx, "api", "Task", agent="dev")
    TaskService.set_status(ctx.store, task.id, "running", force=True)
    run = SheepService.add_run(ctx.store, task.id, "dev", "worker", "codex", "test")
    SheepService.update_run(ctx.store, run.id, state="working", target="s:w")
    screen = "Choose a model\n› 1. gpt-6-luna\nenter select · esc back"
    monkeypatch.setattr("coban.tmux.is_alive", lambda target: True)
    monkeypatch.setattr("coban.tmux.capture", lambda target, lines: screen)

    BubiService.run_pass(ctx)

    assert BubiService.blocked_prompt(ctx.store, run.id) == "permission"
    assert ReportService.status(ctx).sheep[0].state == "blocked: permission"


@pytest.mark.parametrize("age", [None, 119, 121])
def test_status_exposes_stopped_bubi_in_cli_and_json(ctx: Ctx, age: int | None) -> None:
    from typer.testing import CliRunner

    from coban.cli import app

    if age is not None:
        ctx.store.put("bubi.last_pass", str(time.time() - age))
    runner = CliRunner()
    for args in (["status"], ["status", "--json"]):
        result = runner.invoke(app, args)
        assert result.exit_code == 0, result.output
        assert ("Bubi stopped" in result.output) == (age is None or age > 120)


def test_status_is_quiet_after_reinstall_with_unchanged_mcp_tools(ctx: Ctx) -> None:
    """A stamp left by an older MCP server does not prompt a reconnect."""
    from typer.testing import CliRunner

    from coban.cli import app

    ctx.store.put("bubi.last_pass", str(time.time()))
    ctx.store.put("mcp.install_stamp", "previous-install")
    ctx.store.put("mcp.tools_changed", "False")

    result = CliRunner().invoke(app, ["status", "--json"])

    assert result.exit_code == 0, result.output
    status = json.loads(result.output)
    assert status["warnings"] == status["notes"] == []


def test_report_task_effort(ctx: Ctx) -> None:
    write_agent(ctx.ws.root, "dev", "true", extra="effort: medium\nreviewed_by: custom\n")
    write_agent(ctx.ws.root, "custom", "true", role="reviewer", extra="effort: medium\n")
    task = TaskService.create(ctx, "api", "Task", agent="dev", review_effort="high")
    row = asdict(ReportService.status(ctx))["tasks"][0]
    assert row["agent_label"] == "dev (shell @ medium) · custom (shell @ high)"
    assert row["effort"] is None and row["review_effort"] == "high"
    TaskService.edit(ctx, task.id, effort="low")
    row = asdict(ReportService.status(ctx))["tasks"][0]
    assert row["agent_label"] == "dev (shell @ low) · custom (shell @ high)"


def test_report_omits_disabled_agent_reviewer(ctx: Ctx) -> None:
    write_agent(ctx.ws.root, "dev", "true", extra="effort: medium\nreviewed_by: none\n")
    task = TaskService.create(ctx, "api", "Task", agent="dev")
    assert ReportService.agent_label(ctx, task, ctx.ws.agents()) == "dev (shell @ medium)"


def test_report_profile_labels_status_json_and_task_show(ctx: Ctx) -> None:
    from typer.testing import CliRunner

    from coban import mcp_server
    from coban.cli import app

    ctx.ws.edit_config(lambda config: config.update(
        profiles={
            "codex": {"runtime": "codex", "effort": "medium"},
            "neon": {"runtime": "agy", "model": "gemini-4-neon", "efforts": []},
            "opus": {"runtime": "claude", "model": "claude-opus-5-5", "effort": "high",
                     "efforts": ["medium", "high", "max"]},
        },
        defaults={"worker": "neon", "reviewer": "opus"},
    ))
    (ctx.ws.root / "agents/backend.md").write_text("---\nrole: worker\n---\nBuild.\n")
    (ctx.ws.root / "agents/reviewer.md").write_text("---\nrole: reviewer\n---\nReview.\n")
    task = TaskService.create(ctx, "api", "Profile task", agent="backend")
    assert ReportService.agent_label(ctx, task, ctx.ws.agents()) == "backend (neon) · reviewer (opus @ high)"

    SheepService.add_run(ctx.store, task.id, "backend", "worker", "agy", "s1", profile="neon")
    SheepService.add_run(ctx.store, task.id, "reviewer", "reviewer", "codex", "s2", profile="codex")

    runner = CliRunner()
    status_out = runner.invoke(app, ["status"], terminal_width=240)
    assert status_out.exit_code == 0, status_out.output
    assert "backend (neon) · reviewer (opus @ high)" in status_out.output
    assert "neon (agy)" in status_out.output
    assert "codex" in status_out.output

    status_json = json.loads(runner.invoke(app, ["status", "--json"]).output)
    assert [(s["profile"], s["runtime"]) for s in status_json["sheep"]] == [("neon", "agy"), ("codex", "codex")]
    assert status_json["tasks"][0]["agent_label"] == "backend (neon) · reviewer (opus @ high)"
    assert json.loads(mcp_server.status())["sheep"][0]["profile"] == "neon"

    TaskService.edit(ctx, task.id, profile="neon", review_profile="opus")
    show = runner.invoke(app, ["task", "show", f"T-{task.id}"], terminal_width=240)
    assert show.exit_code == 0, show.output
    assert "profile: neon" in show.output
    assert "review_profile: opus" in show.output
    assert "Sheep backend-1 (worker, neon/agy): starting" in show.output
    assert "Sheep reviewer-1 (reviewer, codex): starting" in show.output

    # Deleting both agent files and profiles still renders cleanly without raising.
    (ctx.ws.root / "agents/backend.md").unlink()
    (ctx.ws.root / "agents/reviewer.md").unlink()
    ctx.ws.edit_config(lambda config: config.update(profiles={"codex": {"runtime": "codex"}}))
    assert ReportService.agent_label(ctx, TaskService.task(ctx.store, task.id), ctx.ws.agents()) == (
        "backend (neon) · reviewer (opus)"
    )
    assert runner.invoke(app, ["status"], terminal_width=240).exit_code == 0


def test_status_json_shows_whether_a_reviewer_is_expected(ctx: Ctx) -> None:
    from typer.testing import CliRunner

    from coban.cli import app

    write_agent(ctx.ws.root, "dev", "true")
    write_agent(ctx.ws.root, "slides", "true", extra="reviewed_by: none\n")
    TaskService.create(ctx, "api", "Implementation", agent="dev")
    TaskService.create(ctx, "api", "Slides", agent="slides")

    result = CliRunner().invoke(app, ["status", "--json"])

    assert result.exit_code == 0, result.output
    assert {row["agent"]: row["reviewer"] for row in json.loads(result.output)["tasks"]} == {
        "dev": True, "slides": False,
    }


@pytest.mark.parametrize("role,agent,expected", [
    ("worker", "dev", "medium"), ("reviewer", "reviewer", "high"),
])
def test_report_live_effort(ctx: Ctx, role: str, agent: str, expected: str) -> None:
    write_agent(ctx.ws.root, "dev", "true", extra="effort: medium\n")
    task = TaskService.create(ctx, "api", "Task", agent="dev", review_effort="high")
    SheepService.add_run(ctx.store, task.id, agent, role, "shell", "test")
    row = asdict(ReportService.status(ctx))["sheep"][0]
    assert row["effort"] == expected
    assert row["agent_label"] == f"{agent} @ {expected}"


@pytest.mark.parametrize("effort", [None, "high"])
def test_report_removed_agents(ctx: Ctx, effort: str | None) -> None:
    from typer.testing import CliRunner

    from coban import mcp_server
    from coban.cli import app

    write_agent(ctx.ws.root, "dev", "true", extra="effort: medium\n")
    task = TaskService.create(ctx, "api", "Task", agent="dev", effort=effort, review_effort=effort)
    for agent, role in (("dev", "worker"), ("reviewer", "reviewer")):
        SheepService.add_run(ctx.store, task.id, agent, role, "shell", "test")
        (ctx.ws.root / "agents" / f"{agent}.md").unlink()
    suffix = f" @ {effort}" if effort else " @ medium"
    label = f"dev (codex{suffix}) · reviewer (claude{suffix})"
    sheep_suffix = f" @ {effort}" if effort else ""
    assert ReportService.agent_label(ctx, task, ctx.ws.agents()) == label
    result = asdict(ReportService.status(ctx))
    assert result["tasks"][0]["agent_label"] == label
    assert [r["agent_label"] for r in result["sheep"]] == [f"dev{sheep_suffix}", f"reviewer{sheep_suffix}"]
    assert json.loads(mcp_server.status())["tasks"][0]["agent_label"] == label
    runner = CliRunner()
    for args in (["status"], ["task", "list"]):
        output = runner.invoke(app, args)
        assert output.exit_code == 0, output.output
        assert f"dev (codex{suffix})" in output.output and f"reviewer (claude{suffix})" in output.output
    TaskService.set_status(ctx.store, task.id, "merged", force=True)
    output = runner.invoke(app, ["task", "list", "--all"])
    assert output.exit_code == 0, output.output
    assert f"dev (codex{suffix})" in output.output


def test_status_displays_recent_approvals_and_tolerates_absent_field(
    ctx: Ctx, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from typer.testing import CliRunner

    from coban.cli import app

    assert "Auto-approved" not in CliRunner().invoke(app, ["status"]).output
    task = TaskService.add_task(ctx.store, "api", "Approval history")
    for i in range(7):
        ctx.store.event("bubi.approve_prompt", task.id, sheep="dev-1",
                        command=f"git status {i}", rule="git status")
    history = asdict(ReportService.status(ctx))["auto_approvals"]
    assert history["count"] == 7 and len(history["recent"]) == 5
    assert history["recent"][0]["command"] == "git status 6"
    assert PromptService.approvals(ctx, task.id)["count"] == 7
    result = CliRunner().invoke(app, ["status"])
    assert result.exit_code == 0, result.output
    assert "Auto-approved: 7" in result.output and "git status 6" in result.output
    status = asdict(ReportService.status(ctx))
    status.pop("auto_approvals")
    from coban import cli

    monkeypatch.setattr(cli, "asdict", lambda view: status)
    assert CliRunner().invoke(app, ["status"]).exit_code == 0
