"""Approval requests through the watchdog, CLI and MCP tools."""

import json
import time
from pathlib import Path

import pytest
from typer.testing import CliRunner

from coban import mcp_server, tmux
from coban.cli import app
from coban.core.bubi import BubiService
from coban.core.context import Ctx
from coban.core.inbox.service import InboxService
from coban.core.prompts.service import PromptService
from coban.core.sheep.service import SheepService
from coban.core.tasks.service import TaskService
from coban.store import Rec


@pytest.fixture
def prompt_run(
    ctx: Ctx, monkeypatch: pytest.MonkeyPatch,
) -> tuple[list[str], list[tuple[str, ...]], list[str]]:
    screens: list[str] = []
    keys: list[tuple[str, ...]] = []
    sent: list[str] = []

    def send(context: Ctx, run: Rec, message: str) -> None:
        sent.append(message)
        screens[0] += "\n" + message + "\n›"

    monkeypatch.setattr(SheepService, "is_alive", lambda *args: True)
    monkeypatch.setattr(SheepService, "screen", lambda *args: screens[0])
    monkeypatch.setattr(SheepService, "send", send)
    monkeypatch.setattr(tmux, "is_alive", lambda *args: False)
    monkeypatch.setattr(tmux, "send_keys", lambda target, *pressed: keys.append(pressed))
    return screens, keys, sent


def _run_prompt(ctx: Ctx, runtime: str) -> None:
    task = TaskService.add_task(ctx.store, "api", "Check the change", owns=["src/**"])
    TaskService.set_status(ctx.store, task.id, "running", force=True, worktree=str(ctx.ws.root))
    run = SheepService.add_run(ctx.store, task.id, "dev", "worker", runtime, "session")
    SheepService.update_run(ctx.store, run.id, state="working", target="s:w")
    BubiService.run_pass(ctx)


def _request(ctx: Ctx, runtime: str) -> Rec:
    _run_prompt(ctx, runtime)
    item, = InboxService.inbox(ctx.store, kind="approval")
    return item


@pytest.mark.parametrize(("command", "approve"), [
    ("python3 -B hello.py", True),
    ("python3 -B -c 'print(1)'", False),
])
def test_default_python_script_rule_reaches_watchdog(
    ctx: Ctx, prompt_run: tuple[list[str], list[tuple[str, ...]], list[str]], command: str, approve: bool,
) -> None:
    screens, keys, _ = prompt_run
    (ctx.ws.root / "hello.py").touch()
    screen = (Path(__file__).parent / "fixtures/prompts/codex.txt").read_text()
    screens.append(screen.replace("git commit -m 'feat(api): add endpoint'", command))
    _run_prompt(ctx, "codex")

    assert keys == ([("y",)] if approve else [])
    assert len(InboxService.inbox(ctx.store, kind="approval")) == (0 if approve else 1)


@pytest.mark.parametrize("runtime,fixture,subject,reason,yes", [
    ("claude", "claude.txt", "git commit", "This command requires approval", ("1", "Enter")),
    ("codex", "codex.txt", "git commit", "The worktree index is outside the sandbox.", ("y",)),
    ("agy", "agy-permission-menu.txt", "curl -sI", "Requesting permission for:", ("1",)),
    ("agy", "agy-file-access.txt", "/shared/settings.json", "File access outside workspace", ("1",)),
    ("qwen", "../qwen/approval-screen.txt", 'python3 -c "print(1+1)"',
     '? Shell python3 -c "print(1+1)" (Run a quick Python arithmetic check) ←', ("1",)),
])
def test_approve_once_through_mcp(
    ctx: Ctx, prompt_run: tuple[list[str], list[tuple[str, ...]], list[str]],
    runtime: str, fixture: str, subject: str, reason: str, yes: tuple[str, ...],
) -> None:
    screens, keys, _ = prompt_run
    screen = (Path(__file__).parent / "fixtures/prompts" / fixture).read_text()
    screens.append(screen)
    item = _request(ctx, runtime)
    BubiService.run_pass(ctx)
    assert not keys and len(InboxService.inbox(ctx.store, status=None, kind="approval")) == 1
    body = json.loads(item.body)
    assert subject in (body["command"] or body["path"])
    assert body["reason"] == reason
    assert body["owns"] == ["src/**"] and body["runtime"] == runtime
    assert len(body["options"]) >= 2
    request_id = InboxService.qid(item.id)
    rendered = mcp_server.read_inbox()
    assert request_id in rendered and "approvals.md" in rendered
    details = json.loads(rendered.splitlines()[0].split(" · ", 1)[1])
    assert details["reason"] == reason and subject in (details["command"] or details["path"])

    # Moving the selection to a persistent option leaves the request valid.
    screens[0] = screen.replace("> 1.", "  1.").replace("❯ 1.", "  1.").replace("› 1.", "  1.")
    marker = {"codex": "›", "claude": "❯", "agy": ">", "qwen": "›"}[runtime]
    screens[0] = screens[0].replace("  2.", f"{marker} 2.", 1)
    BubiService.run_pass(ctx)
    assert "Approved once" in mcp_server.approve(id=request_id)
    assert keys == [yes]
    with pytest.raises(mcp_server.ToolError, match="already handled"):
        mcp_server.approve(id=request_id)
    assert keys == [yes]
    recent, = PromptService.approvals(ctx, item.task_id)["recent"]
    assert recent["actor"] == "coban"
    path, = (ctx.ws.tasks_dir / "api").glob(f"T-{item.task_id}-*.md")
    assert "actor: coban" in path.read_text()


@pytest.mark.parametrize("change", ["gone", "different command", "different reason", "different window", "exit"])
def test_stale_approval_does_not_press_keys(
    ctx: Ctx, prompt_run: tuple[list[str], list[tuple[str, ...]], list[str]], change: str,
) -> None:
    screens, keys, _ = prompt_run
    screen = (Path(__file__).parent / "fixtures/prompts/codex.txt").read_text()
    screens.append(screen)
    item = _request(ctx, "codex")
    if change == "different window":
        SheepService.update_run(ctx.store, item.run_id, target="s:new")
    elif change == "exit":
        SheepService.update_run(ctx.store, item.run_id, state="exited")
        BubiService.run_pass(ctx)
        assert not InboxService.inbox(ctx.store, kind="approval")
    else:
        screens[0] = {
            "gone": "›",
            "different command": screen.replace("git commit", "git status"),
            "different reason": screen.replace("index is outside", "object store is outside"),
        }[change]
    with pytest.raises(mcp_server.ToolError, match="prompt is gone or changed"):
        mcp_server.approve(id=InboxService.qid(item.id))
    assert not keys
    assert PromptService.approvals(ctx)["count"] == 0


@pytest.mark.parametrize("runtime,fixture,no", [
    ("codex", "codex.txt", ("Escape",)),
    ("claude", "claude.txt", ("Escape",)),
    ("agy", "agy-permission-menu.txt", ("Escape",)),
    ("agy", "agy-two-option.txt", ("2",)),
    ("qwen", "../qwen/approval-screen.txt", ("Escape",)),
])
def test_deny_queues_explanation(
    ctx: Ctx, prompt_run: tuple[list[str], list[tuple[str, ...]], list[str]],
    runtime: str, fixture: str, no: tuple[str, ...],
) -> None:
    screens, keys, sent = prompt_run
    screen = (Path(__file__).parent / "fixtures/prompts" / fixture).read_text()
    if fixture == "agy-two-option.txt":
        ctx.ws.edit_config(lambda config: config["prompts"].update(ask=["uv run pytest"]))
        screen = screen.split("↑/↓ Navigate")[0]
    screens.append(screen)
    item = _request(ctx, runtime)
    why = "Use the normal submission path."
    request_id = InboxService.qid(item.id)
    if runtime == "codex":
        result = CliRunner().invoke(app, ["deny", request_id, why])
        assert result.exit_code == 0 and "queued" in result.output
    else:
        assert "queued" in mcp_server.deny(id=request_id, why=why)
    assert keys == [no] and not sent
    screens[0] = {
        "agy": "────────────────\n>\n────────────────\n? for shortcuts",
        "claude": "❯",
    }.get(runtime, "›")
    BubiService.run_pass(ctx)
    assert len(sent) == 1 and why in sent[0]
    assert not InboxService.inbox(ctx.store, kind="approval")
    assert PromptService.approvals(ctx)["count"] == 0


@pytest.mark.parametrize("why,expected_keys", [(None, ("y",)), ("Use another command.", ("Escape",))])
@pytest.mark.parametrize("rearm", ["timeout", "keys"])
def test_answered_prompt_reaches_coban_again(
    ctx: Ctx, prompt_run: tuple[list[str], list[tuple[str, ...]], list[str]],
    monkeypatch: pytest.MonkeyPatch, why: str | None, expected_keys: tuple[str, ...], rearm: str,
) -> None:
    screens, keys, sent = prompt_run
    ctx.ws.edit_config(lambda cfg: cfg["bubi"].update(prompt_reminder_after="30s"))
    screens.append((Path(__file__).parent / "fixtures/prompts/codex.txt").read_text())
    now = time.time()
    monkeypatch.setattr(time, "time", lambda: now)
    first = _request(ctx, "codex")
    now += 60
    BubiService.run_pass(ctx)  # The unanswered request has already been reminded.
    InboxService.answer_approval(ctx, first.id, why=why)

    for delay in (1, 13, 15):
        now += delay
        BubiService.run_pass(ctx)
        assert not InboxService.inbox(ctx.store, kind="approval")
    assert keys == [expected_keys] and not sent
    if rearm == "keys":
        SheepService.press(ctx, SheepService.run(ctx.store, first.run_id), ["Down"])
    else:
        now += 1
    BubiService.run_pass(ctx)
    second, = InboxService.inbox(ctx.store, kind="approval")
    assert second.id != first.id and second.body == first.body
    BubiService.run_pass(ctx)
    assert [item.id for item in InboxService.inbox(ctx.store, kind="approval")] == [second.id]
    assert not sent

    InboxService.answer_approval(ctx, second.id)
    manual_keys = [("Down",)] if rearm == "keys" else []
    assert keys == [expected_keys, *manual_keys, ("y",)]
    screens[0] = "›"
    BubiService.run_pass(ctx)
    assert len(sent) == (1 if why else 0)
    if why:
        assert why in sent[0]


def test_identical_prompt_after_disappearance_gets_new_id(
    ctx: Ctx, prompt_run: tuple[list[str], list[tuple[str, ...]], list[str]],
) -> None:
    screens, keys, _ = prompt_run
    screen = (Path(__file__).parent / "fixtures/prompts/codex.txt").read_text()
    screens.append(screen)
    old = _request(ctx, "codex")
    screens[0] = "›"
    BubiService.run_pass(ctx)
    assert not InboxService.inbox(ctx.store, kind="approval")
    screens[0] = screen
    BubiService.run_pass(ctx)
    current, = InboxService.inbox(ctx.store, kind="approval")
    assert current.id != old.id
    with pytest.raises(mcp_server.ToolError, match="prompt is gone or changed"):
        mcp_server.approve(id=InboxService.qid(old.id))
    with pytest.raises(mcp_server.ToolError, match="Use approve or deny"):
        mcp_server.ack_inbox([InboxService.qid(current.id)])
    assert not keys
    result = CliRunner().invoke(app, ["approve", InboxService.qid(current.id)])
    assert result.exit_code == 0 and "Approved once" in result.output
    assert keys == [("y",)]
    result = CliRunner().invoke(app, ["status"])
    assert result.exit_code == 0 and "Approvals: 1" in result.output and "(coban)" in result.output
