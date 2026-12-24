"""Tests for cli."""

import json
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import pytest

from coban.core.context import Ctx
from coban.core.sheep.service import SheepService
from coban.core.tasks.service import TaskService
from tests.conftest import write_agent


@pytest.mark.parametrize("command,options,expected_output,expected_profile,expected_runtime", [
    ("add", [], "(profile: codex)", None, "codex"),
    ("add", ["--role", "reviewer"], "(profile: claude)", None, "claude"),
    ("add", ["--role", "qa"], "(profile: codex)", None, "codex"),
    ("add", ["--profile", "claude"], "(profile: claude)", "claude", "codex"),
    ("add", ["--role", "reviewer", "--runtime", "shell"], "(runtime: shell)", None, "shell"),
    ("new", ["--runtime", "claude"], "(runtime: claude)", None, "claude"),
])
def test_cli_agent_creation_reports_profile_or_deprecated_runtime(
    ctx: Ctx, command: str, options: list[str], expected_output: str,
    expected_profile: str | None, expected_runtime: str,
) -> None:
    from typer.testing import CliRunner

    from coban.cli import app

    result = CliRunner().invoke(app, ["agent", command, "dev", *options], terminal_width=240)

    assert result.exit_code == 0, result.output
    assert expected_output in result.output
    agent = ctx.ws.agent("dev")
    assert agent.profile == expected_profile
    if "--runtime" in options:
        assert "deprecated" in result.output
        assert agent.runtime == expected_runtime


def test_cli_profiles_list_show_agent_list_and_migrate(ctx: Ctx) -> None:
    from typer.testing import CliRunner

    from coban.cli import app

    ctx.ws.edit_config(lambda config: config.update(
        profiles={
            "codex": {"runtime": "codex", "model": "gpt-6.2-sol", "effort": "medium",
                      "efforts": ["low", "medium", "high", "xhigh"]},
            "neon": {"runtime": "agy", "model": "gemini-4-neon", "efforts": []},
            "opus": {"runtime": "claude", "model": "claude-opus-5-5", "effort": "high",
                     "efforts": ["medium", "high", "max"], "permission_mode": "acceptEdits",
                     "remote_control": True},
        },
        defaults={"worker": "codex", "qa": "neon", "reviewer": "opus"},
    ))
    (ctx.ws.root / "agents/backend.md").write_text("---\nrole: worker\n---\nBuild.\n")
    (ctx.ws.root / "agents/docs.md").write_text("---\nrole: worker\nprofile: opus\n---\nDocs.\n")
    (ctx.ws.root / "agents/reviewer.md").write_text("---\nrole: reviewer\n---\nReview.\n")
    runner = CliRunner()

    listed = runner.invoke(app, ["profile", "list"], terminal_width=240)
    assert listed.exit_code == 0, listed.output
    for token in ("codex", "gpt-6.2-sol", "worker", "neon", "agy", "qa", "opus", "claude", "reviewer"):
        assert token in listed.output

    shown = runner.invoke(app, ["profile", "show", "opus"], terminal_width=240)
    assert shown.exit_code == 0, shown.output
    for line in (
        "name: opus",
        "runtime: claude",
        "model: claude-opus-5-5",
        "effort: high",
        "efforts: medium, high, max",
        "default: reviewer",
        "permission_mode: acceptEdits",
        "remote_control: True",
    ):
        assert line in shown.output

    missing = runner.invoke(app, ["profile", "show", "missing"], terminal_width=240)
    assert missing.exit_code == 1
    assert "unknown profile 'missing'" in str(missing.exception)

    agent_listed = runner.invoke(app, ["agent", "list"], terminal_width=240)
    assert agent_listed.exit_code == 0, agent_listed.output
    assert "profile" in agent_listed.output
    assert "backend" in agent_listed.output and "codex" in agent_listed.output
    assert "docs" in agent_listed.output and "opus" in agent_listed.output

    already = runner.invoke(app, ["migrate"], terminal_width=240)
    assert already.exit_code == 0 and "already migrated" in already.output

    # Switch to a legacy workspace and exercise migrate --dry-run and migrate.
    ctx.ws.edit_config(lambda config: (
        config.pop("profiles", None),
        config.pop("defaults", None),
        config.update(models={"codex": "gpt-5.4"}),
    ))
    (ctx.ws.root / "agents/backend.md").write_text("---\nruntime: codex\neffort: medium\n---\nBuild.\n")
    (ctx.ws.root / "agents/docs.md").unlink()
    dry = runner.invoke(app, ["migrate", "--dry-run"], terminal_width=240)
    assert dry.exit_code == 0 and "Dry run: no files or tasks modified." in dry.output
    assert "models:" in (ctx.ws.root / "coban.yaml").read_text()

    applied = runner.invoke(app, ["migrate"], terminal_width=240)
    assert applied.exit_code == 0 and "Migrated workspace to profiles:" in applied.output
    assert "models:" not in (ctx.ws.root / "coban.yaml").read_text()
    rerun = runner.invoke(app, ["migrate"], terminal_width=240)
    assert rerun.stdout.strip().endswith("already migrated to runtime profiles.")


def test_cli_saves_profile_overrides_across_add_edit_dispatch_and_retry(
    ctx: Ctx, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from typer.testing import CliRunner

    from coban.cli import app
    from coban.runtimes.base import TmuxRuntime

    ctx.ws.edit_config(lambda config: config.update(
        profiles={
            "sh": {"runtime": "shell"},
            "sh-alt": {"runtime": "shell"},
            "opus": {"runtime": "claude", "effort": "high", "efforts": ["medium", "high"]},
        },
        defaults={"worker": "sh", "reviewer": "opus"},
    ))
    (ctx.ws.root / "agents/dev.md").write_text("---\nrole: worker\n---\ntrue\n")
    (ctx.ws.root / "agents/reviewer.md").write_text("---\nrole: reviewer\n---\ntrue\n")
    monkeypatch.setattr("coban.tmux.ensure_session", lambda *args: None)
    monkeypatch.setattr(TmuxRuntime, "start", lambda self, spec: "s:w")
    monkeypatch.setattr(TmuxRuntime, "stop", lambda self, target: None)
    runner = CliRunner()

    def invoke(*args: str) -> str:
        result = runner.invoke(app, list(args), terminal_width=240)
        assert result.exit_code == 0, (result.output, result.exception)
        return result.stdout

    invoke("task", "add", "api", "Profile flags", "--agent", "dev", "--profile", "sh", "--review-profile", "opus")
    task, = TaskService.tasks(ctx.store)
    assert (task.profile, task.review_profile) == ("sh", "opus")

    invoke("task", "edit", f"T-{task.id}", "--profile", "sh-alt", "--review-profile", "sh")
    edited = TaskService.task(ctx.store, task.id)
    assert (edited.profile, edited.review_profile) == ("sh-alt", "sh")

    invoke("task", "edit", f"T-{task.id}", "--profile", "default", "--review-profile", "")
    cleared = TaskService.task(ctx.store, task.id)
    assert (cleared.profile, cleared.review_profile) == (None, None)

    invoke("dispatch", f"T-{task.id}", "--profile", "sh-alt", "--review-profile", "opus")
    dispatched = TaskService.task(ctx.store, task.id)
    worker, = SheepService.live_runs(ctx.store, task.id)
    assert (dispatched.profile, dispatched.review_profile) == ("sh-alt", "opus")
    assert worker.profile == "sh-alt"

    TaskService.set_status(ctx.store, task.id, "blocked")
    invoke("task", "retry", f"T-{task.id}", "--profile", "sh", "--review-profile", "sh-alt")
    retried = TaskService.task(ctx.store, task.id)
    retry_run, = SheepService.live_runs(ctx.store, task.id)
    assert (retried.profile, retried.review_profile) == ("sh", "sh-alt")
    assert retry_run.profile == "sh"


def test_fresh_workspace_disables_remote_control(ctx: Ctx) -> None:
    assert not ctx.cfg.remote_control.coban
    assert not ctx.cfg.remote_control.sheep


def test_cli_saves_runtime_overrides_for_dispatch_and_retry(ctx: Ctx, monkeypatch: pytest.MonkeyPatch) -> None:
    from typer.testing import CliRunner

    from coban.cli import app
    from coban.runtimes.base import TmuxRuntime

    write_agent(ctx.ws.root, "dev", "true")
    monkeypatch.setattr("coban.tmux.ensure_session", lambda *args: None)
    monkeypatch.setattr(TmuxRuntime, "start", lambda self, spec: "s:w")
    monkeypatch.setattr(TmuxRuntime, "stop", lambda self, target: None)
    runner = CliRunner()

    def invoke(*args: str) -> str:
        result = runner.invoke(app, list(args), terminal_width=240)
        assert result.exit_code == 0, (result.output, result.exception)
        return result.stdout

    invoke("task", "create", "api", "Choose runtime", "--agent", "dev", "--runtime", "shell")
    task, = TaskService.tasks(ctx.store)
    assert task.runtime == "shell"
    invoke("task", "edit", f"T-{task.id}", "--runtime", "codex")
    assert "(codex)" in invoke("status")
    assert "(codex)" in invoke("task", "list")
    assert json.loads(invoke("status", "--json"))["tasks"][0]["runtime"] == "codex"

    invoke("dispatch", f"T-{task.id}", "--runtime", "shell")
    worker, = SheepService.live_runs(ctx.store, task.id)
    assert worker.runtime == TaskService.task(ctx.store, task.id).runtime == "shell"
    refused = runner.invoke(app, ["task", "edit", f"T-{task.id}", "--runtime", "codex"])
    assert refused.exit_code == 1
    assert "only change before" in str(refused.exception)
    assert TaskService.task(ctx.store, task.id).runtime == "shell"

    TaskService.set_status(ctx.store, task.id, "blocked")
    invoke("retry", f"T-{task.id}", "--runtime", "codex")
    retry, = SheepService.live_runs(ctx.store, task.id)
    assert retry.runtime == TaskService.task(ctx.store, task.id).runtime == "codex"
    assert retry.id != worker.id


@pytest.mark.parametrize("target", [None, ""])
@pytest.mark.parametrize("command,arguments", [
    ("attach", []),
    ("keys", ["Enter"]),
    ("peek", []),
    ("send", ["Please continue"]),
    ("logs", []),
])
def test_cli_explains_deferred_launch(
    ctx: Ctx, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
    command: str, arguments: list[str], target: str | None,
) -> None:
    from coban.cli import main
    from coban.core.inbox.service import InboxService

    task = TaskService.add_task(ctx.store, "api", "Deferred launch")
    run = SheepService.add_run(ctx.store, task.id, "dev", "worker", "shell", "session")
    SheepService.update_run(ctx.store, run.id, target=target)
    monkeypatch.setattr(sys, "argv", ["coban", command, run.name, *arguments])
    monkeypatch.setenv("COLUMNS", "120")

    with pytest.raises(SystemExit) as failure:
        main()

    assert failure.value.code == 1
    output = capsys.readouterr()
    assert output.out == ""
    assert output.err == (
        f"✗ T-{task.id}'s sheep has not started yet (waiting for launch). Try again when it is running.\n"
    )
    assert InboxService.inbox(ctx.store, status=None) == []


def test_cli_logs_reads_watchdog_log_without_a_run(
    ctx: Ctx, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    from coban.cli import main

    ctx.ws.logs_dir.mkdir(exist_ok=True)
    (ctx.ws.logs_dir / "bubi.log").write_text("\x1b[32mwatching\x1b[0m\n")
    monkeypatch.setattr(sys, "argv", ["coban", "logs", "bubi"])

    with pytest.raises(SystemExit) as result:
        main()

    assert result.value.code == 0
    assert capsys.readouterr().out == "watching\n"


@pytest.mark.parametrize("detach,exited", [(False, True), (False, False), (True, False)])
def test_cli_up_prints_goodbye_only_after_exit(
    ctx: Ctx, monkeypatch: pytest.MonkeyPatch, detach: bool, exited: bool,
) -> None:
    from typer.testing import CliRunner

    from coban.cli import app

    attached = False

    def fake_tmux(args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        nonlocal attached
        if "#{pane_pid}\t#{pane_dead}" in args:
            return subprocess.CompletedProcess(args, 0, stdout="", stderr="")
        if "attach-session" in args:
            attached = True
            if exited:
                launch_dir = ctx.ws.runtime_dir / "coban"
                launch_dir.mkdir(parents=True, exist_ok=True)
                (launch_dir / "exit-code").write_text("0")
        return subprocess.CompletedProcess(args, 0, stdout="1" if attached and exited else "0", stderr="")

    monkeypatch.setattr(subprocess, "run", fake_tmux)
    monkeypatch.delenv("TMUX", raising=False)
    result = CliRunner().invoke(app, ["up"] + (["--detach"] if detach else []), terminal_width=240)
    assert result.exit_code == 0, result.output
    assert attached == (not detach)
    assert ("Çoban stopped. Nothing else is running." in result.output) == exited


def test_cli_codex_setup_messages(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from typer.testing import CliRunner

    from coban.cli import app

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("COLUMNS", "240")
    path = tmp_path / ".codex/rules/default.rules"
    runner = CliRunner()
    result = runner.invoke(app, ["setup", "codex"], terminal_width=240)
    assert result.exit_code == 0, result.output
    assert result.output == (
        f"These lines are missing from {path} (your global Codex rules):\n"
        '  prefix_rule(pattern=["coban"], decision="allow")\n'
        '  prefix_rule(pattern=["git", "add"], decision="allow")\n'
        '  prefix_rule(pattern=["git", "commit"], decision="allow")\n'
        "Run `coban setup codex --apply` to add them.\n"
    )
    assert not path.exists()
    result = runner.invoke(app, ["setup", "codex", "--apply"], terminal_width=240)
    assert result.exit_code == 0, result.output
    assert result.output.endswith("✓ added\n")
    result = runner.invoke(app, ["setup", "codex", "--apply"], terminal_width=240)
    assert result.exit_code == 0, result.output
    assert result.output == f"✓ {path} already has Çoban's rules\n"


def test_cli_task_effort(ctx: Ctx) -> None:
    from typer.testing import CliRunner

    from coban.cli import app

    write_agent(ctx.ws.root, "dev", "true")
    runner = CliRunner()
    result = runner.invoke(app, ["task", "add", "api", "Task", "--agent", "dev",
                                 "--effort", "low", "--review-effort", "high"])
    assert result.exit_code == 0, result.output
    task = TaskService.tasks(ctx.store)[0]
    assert (task.effort, task.review_effort) == ("low", "high")
    for args in (["task", "list"], ["status"]):
        result = runner.invoke(app, args)
        assert result.exit_code == 0, result.output
        assert "dev (shell @ low)" in result.output and "reviewer (shell @ high)" in result.output
    result = runner.invoke(app, ["task", "edit", f"T-{task.id}", "--effort", "default",
                                 "--review-effort", "default"])
    assert result.exit_code == 0, result.output
    task = TaskService.task(ctx.store, task.id)
    assert task.effort is None and task.review_effort is None


@pytest.mark.parametrize("frontend", ["cli", "mcp"])
@pytest.mark.parametrize("immediate", [False, True])
def test_frontends_create_and_release_drafts(ctx: Ctx, frontend: str, immediate: bool) -> None:
    from typer.testing import CliRunner

    from coban import mcp_server
    from coban.cli import app

    # Without an assigned agent, released tasks stay queued without launching tmux.
    if frontend == "cli":
        result = CliRunner().invoke(app, ["task", "add", "api", "First"] +
                                   (["--dispatch"] if immediate else []))
        assert result.exit_code == 0, result.output
    else:
        mcp_server.create_task("api", "First", dispatch_now=immediate)
    first = TaskService.tasks(ctx.store)[0]
    assert first.status == ("todo" if immediate else "draft")
    second = TaskService.create(ctx, "api", "Second", depends_on=[first.id])
    if frontend == "cli":
        for args in (["task", "list"], ["status"]):
            result = CliRunner().invoke(app, args)
            assert result.exit_code == 0, result.output
            assert "draft" in result.output
        result = CliRunner().invoke(app, ["dispatch", f"T-{first.id}", f"T-{second.id}"])
        assert result.exit_code == 0, result.output
    else:
        mcp_server.dispatch(task=[f"T-{first.id}", f"T-{second.id}"])
    assert [t.status for t in TaskService.tasks(ctx.store)] == ["todo", "todo"]


@pytest.mark.parametrize("frontend", ["cli", "mcp"])
@pytest.mark.parametrize("immediate", [False, True])
def test_frontends_start_released_task(
    ctx: Ctx, monkeypatch: pytest.MonkeyPatch, frontend: str, immediate: bool,
) -> None:
    from typer.testing import CliRunner

    from coban import mcp_server, tmux
    from coban.cli import app

    def deny_tmux(*args: Any, **kwargs: Any) -> None:
        raise PermissionError("tmux unavailable")

    monkeypatch.setattr(tmux, "ensure_session", deny_tmux)
    write_agent(ctx.ws.root, "dev", "true")
    if frontend == "cli":
        runner = CliRunner()
        result = runner.invoke(app, ["task", "add", "api", "Ready", "--agent", "dev"] +
                               (["--dispatch"] if immediate else []))
        assert result.exit_code == 0, result.output
        if not immediate:
            result = runner.invoke(app, ["dispatch", "T-1"])
            assert result.exit_code == 0, result.output
    else:
        mcp_server.create_task("api", "Ready", agent="dev", dispatch_now=immediate)
        if not immediate:
            mcp_server.dispatch(task="T-1")
    assert TaskService.task(ctx.store, 1).status == "running"
    assert len(SheepService.live_runs(ctx.store, 1)) == 1


@pytest.mark.parametrize("config", [None, "trusted", "untrusted", "malformed", "wrong-type"])
def test_agent_validate_claude_trust_warning(
    ctx: Ctx, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, config: str | None,
) -> None:
    from typer.testing import CliRunner

    from coban.cli import app

    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
    repo = ctx.ws.project_path(ctx.cfg.project("api"))
    claude_config = tmp_path / ".claude.json"
    if config is not None:
        claude_config.write_text("{" if config == "malformed" else "[]" if config == "wrong-type"
                                 else json.dumps({
            "projects": {str(repo): {"hasTrustDialogAccepted": config == "trusted"}}}))
    before = claude_config.read_bytes() if claude_config.exists() else None
    (ctx.ws.root / "agents/dev.md").write_text("---\nruntime: claude\n---\nDev\n")
    for name in ("backend", "qa"):
        write_agent(ctx.ws.root, name, "true")
    result = CliRunner().invoke(app, ["agent", "validate"], terminal_width=240)
    assert result.exit_code == 0, result.output
    if config == "trusted":
        assert "trust this folder" not in result.output
    else:
        assert str(repo) in result.output
        assert "choose Yes, I trust this folder" in " ".join(result.output.split())
    assert (claude_config.read_bytes() if claude_config.exists() else None) == before


@pytest.mark.parametrize("name", [
    "claude-pre-tool", "claude-stop", "claude-busy", "codex-notify", "coban-stop", "coban-busy",
])
def test_cli_hook_protocol(ctx: Ctx, name: str) -> None:
    from typer.testing import CliRunner

    from coban.cli import app
    from coban.core.inbox.service import InboxService

    InboxService.add_inbox(ctx.store, "bark", "waiting")
    result = CliRunner().invoke(app, ["hook", name, '{"type":"other"}'], input="{}")
    assert result.exit_code == 0, result.output
    assert result.stderr == ""
    if name == "coban-busy":
        output = json.loads(result.stdout)
        assert set(output) == {"hookSpecificOutput"}
        assert output["hookSpecificOutput"]["hookEventName"] == "UserPromptSubmit"
        assert "waiting" in output["hookSpecificOutput"]["additionalContext"]
    else:
        assert result.stdout == ""


def test_ask_owner_cli_records_choices_and_chat_answer(ctx: Ctx) -> None:
    from typer.testing import CliRunner

    from coban.cli import app
    from coban.core.inbox.service import InboxService

    runner = CliRunner()

    def invoke(*args: str, stdin: str | None = None) -> str:
        result = runner.invoke(app, ["ask-owner", *args], input=stdin, terminal_width=240)
        assert result.exit_code == 0, (result.output, result.exception)
        return result.stdout

    ctx.ws.edit_config(lambda config: config["ui"].update(owner_asks=False))
    assert not ctx.cfg.ui.owner_asks
    added = invoke(
        "add", "--kind", "decide", "--headline", "Choose a release channel", "--project", "sample",
        "--option", "Stable", "--option", "Preview|Publish to testers first.", "--recommended", "Preview", "-",
        stdin="**Sample release**\n\nWhich channel should we use?\n",
    ).strip()
    assert added == "A-1"
    assert "Preview (Recommended) — Publish to testers first." in invoke("list")
    ask, = json.loads(invoke("list", "--json"))
    assert ask["text"] == "**Sample release**\n\nWhich channel should we use?\n"
    assert ask["questions"][0]["options"][0]["label"] == "Preview"
    assert ask["chat_option"] == "💬 Chat about it"
    assert invoke("park", added).strip() == "parked 1"
    assert json.loads(invoke("list", "--json")) == []
    assert json.loads(invoke("list", "--json", "--all"))[0]["status"] == "parked"
    assert invoke("unpark", added).strip() == "unparked 1"
    assert json.loads(invoke("list", "--json"))[0]["status"] == "open"

    invoke("answer", added, "Chat", "--note", "-", stdin="Can we go over the timing?\n")
    assert "🙋 Owner wants to talk about A-1: Choose a release channel" in InboxService.prompt_context(ctx)
    invoke("done", added)
    closed, = json.loads(invoke("list", "--all", "--json"))
    assert (closed["status"], closed["answer"], closed["note"]) == ("closed", "Chat", "Can we go over the timing?\n")


def test_ask_owner_cli_grouped_questions(ctx: Ctx) -> None:
    from typer.testing import CliRunner

    from coban.cli import app

    runner = CliRunner()
    questions = [
        {"text": "Which channel?", "options": [{"label": "Preview"}, {"label": "Stable"}]},
        {"text": "Which version?", "options": [{"label": "Minor"}, {"label": "Patch"}]},
    ]
    result = runner.invoke(app, [
        "ask-owner", "add", "--kind", "decide", "--headline", "Sample release",
        "--questions", json.dumps(questions), "--recommended", "Patch", "Choose sample release settings.",
    ])
    assert result.exit_code == 0, (result.output, result.exception)
    result = runner.invoke(app, ["ask-owner", "answer", "A-1", "Preview", "Patch"])
    assert result.exit_code == 0, (result.output, result.exception)
    result = runner.invoke(app, ["ask-owner", "list", "--all", "--json"])
    assert result.exit_code == 0, (result.output, result.exception)
    ask, = json.loads(result.stdout)
    assert ask["answer"] == ["Preview", "Patch"]
    assert ask["questions"][1]["options"][0]["display_label"] == "Patch (Recommended)"


def test_inbox_wait_delivers_new_items_before_tmux_or_hook(ctx: Ctx, monkeypatch: pytest.MonkeyPatch) -> None:
    from typer.testing import CliRunner

    from coban import tmux
    from coban.cli import app
    from coban.core.inbox.service import InboxService

    def unexpected_tmux(target: str) -> bool:
        pytest.fail(f"tmux fallback ran with a waiter active: {target}")

    def enqueue(delay: float) -> None:
        assert 0 < delay <= 3
        InboxService.bark(ctx, "review approved [CI]")
        InboxService.add_inbox(ctx.store, "ask", "which approach?")

    monkeypatch.setattr(tmux, "is_alive", unexpected_tmux)
    monkeypatch.setattr(time, "sleep", enqueue)
    runner = CliRunner()
    result = runner.invoke(app, ["inbox", "wait"])
    assert result.exit_code == 0, result.output
    assert result.stderr == ""
    bark, question = InboxService.inbox(ctx.store)
    assert result.stdout == (
        '<coban-inbox from="coban">\n'
        f"{InboxService.render(ctx, bark)}\n{InboxService.render(ctx, question)}\n"
        "(Handle these, then `coban inbox ack` the barks you dealt with.)\n"
        "</coban-inbox>\n"
    )
    assert bark.notified_at is not None and question.notified_at is not None
    hook_result = runner.invoke(app, ["hook", "coban-busy"], input="{}")
    assert hook_result.exit_code == 0 and hook_result.stdout == ""
    ack_result = runner.invoke(app, ["inbox", "ack"])
    assert ack_result.exit_code == 0 and ack_result.stdout == "Acknowledged 1.\n"


def test_new_inbox_wait_replaces_sleeping_waiter(ctx: Ctx, monkeypatch: pytest.MonkeyPatch) -> None:
    from typer.testing import CliRunner

    from coban.cli import app
    from coban.core.inbox.service import InboxService

    runner = CliRunner()

    def replace_waiter(delay: float) -> None:
        InboxService.add_inbox(ctx.store, "bark", "for new waiter")
        result = runner.invoke(app, ["inbox", "wait", "--timeout", "0"])
        assert result.exit_code == 0 and "for new waiter" in result.stdout
        InboxService.add_inbox(ctx.store, "bark", "for next wait")

    monkeypatch.setattr(time, "sleep", replace_waiter)
    old = runner.invoke(app, ["inbox", "wait"])
    assert old.exit_code == 0 and old.output == ""
    next_wait = runner.invoke(app, ["inbox", "wait", "--timeout", "0"])
    assert next_wait.exit_code == 0 and "for next wait" in next_wait.stdout


def test_inbox_wait_times_out_silently_after_hook_delivers(ctx: Ctx, monkeypatch: pytest.MonkeyPatch) -> None:
    from typer.testing import CliRunner

    from coban.cli import app
    from coban.core.inbox.service import InboxService

    now = 0.0
    runner = CliRunner()

    def advance(delay: float) -> None:
        nonlocal now
        assert delay == 1
        now += delay

    InboxService.add_inbox(ctx.store, "ask", "delivered by hook")
    hook_result = runner.invoke(app, ["hook", "coban-busy"], input="{}")
    assert hook_result.exit_code == 0
    assert "delivered by hook" in hook_result.stdout
    InboxService.remind_asks(ctx, time.time() + ctx.cfg.bubi.ask_reminder_after)
    monkeypatch.setattr(time, "monotonic", lambda: now)
    monkeypatch.setattr(time, "sleep", advance)
    result = runner.invoke(app, ["inbox", "wait", "--timeout", "1"])
    assert result.exit_code == 1
    assert result.output == ""
    assert now == 1


@pytest.mark.parametrize("name", ["claude-pre-tool", "codex-notify"])
def test_cli_hook_invalid_json_fails_open(ctx: Ctx, name: str) -> None:
    from typer.testing import CliRunner

    from coban.cli import app

    result = CliRunner().invoke(app, ["hook", name, "{"], input="{")
    assert result.exit_code == 0
    assert result.stdout == ""
    assert result.stderr.startswith("coban hook error (ignored): ")


def test_cli_hook_stdin_blocks_reviewer(ctx: Ctx, monkeypatch: pytest.MonkeyPatch) -> None:
    from typer.testing import CliRunner

    from coban.cli import app

    task = TaskService.add_task(ctx.store, "api", "Review")
    run = SheepService.add_run(ctx.store, task.id, "reviewer", "reviewer", "claude", "sid")
    monkeypatch.setenv("COBAN_RUN", run.name)
    result = CliRunner().invoke(app, ["hook", "claude-pre-tool", "{}"], input=json.dumps({
        "tool_input": {"file_path": "/tmp/scratch"}, "unknown": "accepted",
    }))
    assert result.exit_code == 2
    assert result.stdout == ""
    assert result.stderr == (
        "Reviewers don't edit files. Give your verdict with `coban review ...`.\n"
    )


_SHEEP_STDIN = "  Keep `uv lock` and $PATH literal.\n"


@pytest.mark.parametrize("args,action,payload,stdin", [
    (["ask", "  Which database?\n"], "ask", {"question": "  Which database?\n"}, None),
    (["ask", "-"], "ask", {"question": _SHEEP_STDIN}, _SHEEP_STDIN),
    (["ask"], "ask", {"question": _SHEEP_STDIN}, _SHEEP_STDIN),
    (["task", "done", "-s", "Finished"], "task done", {"summary": "Finished"}, None),
    (["task", "done", "--summary", "-"], "task done", {"summary": _SHEEP_STDIN}, _SHEEP_STDIN),
    (["review", "approve"], "review approve", {"notes": ""}, None),
    (["review", "approve", "--notes", "-"], "review approve", {"notes": _SHEEP_STDIN}, _SHEEP_STDIN),
    (["review", "request-changes", "-n", "Fix this"], "review request-changes", {"notes": "Fix this"}, None),
    (["review", "request-changes", "--notes", "-"], "review request-changes", {"notes": _SHEEP_STDIN}, _SHEEP_STDIN),
    (["memory", "add", "A note", "--scope", "agent", "--agent", "dev"], "memory add",
     {"text": "A note", "scope": "agent", "project": None, "agent": "dev"}, None),
])
def test_sheep_cli_queues_without_workspace(
    project_repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    args: list[str], action: str, payload: dict[str, str | None], stdin: str | None,
) -> None:
    from typer.testing import CliRunner

    from coban.cli import app
    from coban.gitops import rev

    outbox = project_repo / ".coban-task" / "outbox" / ("a" * 32)
    outbox.mkdir(parents=True)
    monkeypatch.setenv("COBAN_OUTBOX", str(outbox))
    monkeypatch.setenv("COBAN_RUN", "sheep-1")
    monkeypatch.setenv("COBAN_TASK", "T-999")
    monkeypatch.setenv("COBAN_WORKSPACE", str(tmp_path / "absent"))
    monkeypatch.chdir(project_repo / "src")

    result = CliRunner().invoke(app, args, input=stdin)

    assert result.exit_code == 0, (result.output, result.exception)
    assert "Queued" in result.output
    assert ("Stop and wait" in result.output) == (action == "ask")
    request_path, = outbox.iterdir()
    if action == "task done":
        payload = {**payload, "head": rev(project_repo, "HEAD")}
    assert json.loads(request_path.read_bytes()) == {
        "version": 1, "id": request_path.stem, "action": action, "payload": payload,
    }
    assert not (tmp_path / "absent").exists()


@pytest.mark.parametrize("args", [
    ["status"], ["task", "list"], ["memory", "list"], ["scratch"],
    ["hook", "coban-busy"], ["mcp-call"], ["init"], ["--install-completion"],
])
def test_sheep_cli_rejects_other_commands(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, args: list[str],
) -> None:
    from typer.testing import CliRunner

    from coban.cli import app

    monkeypatch.setenv("COBAN_OUTBOX", "")
    monkeypatch.setenv("COBAN_WORKSPACE", str(tmp_path / "absent"))
    monkeypatch.chdir(tmp_path)
    before = set(tmp_path.iterdir())

    result = CliRunner().invoke(app, args)

    assert result.exit_code == 2, result.output
    assert "is limited to" in result.output
    assert set(tmp_path.iterdir()) == before
