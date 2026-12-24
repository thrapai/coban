"""Tests for up."""

import json
import os
import subprocess
from importlib import resources
from pathlib import Path
from typing import Any

import pytest

from coban import tmux
from coban.core.asks.service import AskService
from coban.core.context import Ctx
from coban.core.hooks.service import HookService
from coban.core.sheep.service import SheepService
from coban.core.tasks.service import TaskService
from coban.core.up.service import UpService
from coban.core.usage.service import UsageService
from coban.core.workspace.service import WorkspaceService
from tests.conftest import wait_for, write_agent


@pytest.mark.parametrize("lookup", ["held", "absent", "failed", "invalid"])
def test_up_checks_for_background_job_before_resuming(
    ctx: Ctx, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, lookup: str,
) -> None:
    from typer.testing import CliRunner

    from coban.cli import app

    session_id = "768a86d6-923b-43f9-abbe-09d264b11037"
    ctx.store.put("coban.session_id", session_id)
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    transcript = tmp_path / ".claude/projects/workspace" / f"{session_id}.jsonl"
    transcript.parent.mkdir(parents=True)
    transcript.touch()
    commands: list[list[str]] = []
    launched = False

    def fake_run(args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        nonlocal launched
        commands.append(args)
        if args[0] == "claude":
            assert args == ["claude", "agents", "--json"]
            if lookup == "failed":
                raise subprocess.CalledProcessError(1, args)
            jobs = [
                {"kind": "interactive", "sessionId": session_id, "id": "interactive"},
                {"kind": "background", "sessionId": "other", "id": "another"},
            ]
            if lookup == "held":
                jobs.append({"kind": "background", "sessionId": session_id, "id": "aaf293bb"})
            return subprocess.CompletedProcess(args, 0, stdout="?" if lookup == "invalid" else json.dumps(jobs))
        if "new-window" in args:
            launched = True
        live = launched and "#{pane_dead}" in args
        return subprocess.CompletedProcess(args, 0, stdout="0" if live else "", stderr="")

    monkeypatch.setattr(subprocess, "run", fake_run)
    monkeypatch.setattr(tmux.time, "sleep", lambda seconds: None)
    result = CliRunner().invoke(app, ["up", "--no-bubi"] + ([] if lookup == "held" else ["--detach"]))
    assert result.exit_code == 0, result.output
    assert ["claude", "agents", "--json"] in commands
    assert launched == (lookup != "held")
    assert not any("attach-session" in command or "switch-client" in command for command in commands)
    if lookup == "held":
        assert "background job aaf293bb" in result.output
        assert "claude stop aaf293bb && coban up" in result.output
        assert "claude attach aaf293bb" in result.output
        assert "Çoban is up" not in result.output
    else:
        assert "Çoban is up" in result.output
        assert f"--resume {session_id}" in (ctx.ws.runtime_dir / "coban/launch.sh").read_text()


@pytest.mark.e2e
@pytest.mark.usefixtures("has_tmux")
def test_up_reports_output_when_claude_exits_during_startup(
    ctx: Ctx, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from typer.testing import CliRunner

    from coban.cli import app

    claude = tmp_path / "claude"
    claude.write_text("#!/bin/sh\necho 'Could not resume session' >&2\nexit 7\n")
    claude.chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path}:{os.environ['PATH']}")

    result = CliRunner().invoke(app, ["up", "--no-bubi"])

    assert result.exit_code == 0, result.output
    assert "Çoban is up" not in result.output
    assert "Çoban exited during startup" in result.output
    assert "Could not resume session" in result.output
    assert not tmux.window_exists(tmux.target(ctx.ws.tmux_session, "coban"))


@pytest.mark.e2e
@pytest.mark.usefixtures("has_tmux")
def test_restart_coban_keeps_logging_pane_output(ctx: Ctx, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep the pane log working when restarting a pane with an existing pipe."""
    claude = tmp_path / "claude"
    claude.write_text(
        '#!/bin/sh\n'
        'case "$*" in\n'
        '  *resume-probe) phase=after ;;\n'
        '  *) phase=before ;;\n'
        'esac\n'
        'until [ -f "emit-$phase" ]; do sleep 0.05; done\n'
        'echo "output $phase restart"\n'
        'exec sleep 60\n'
    )
    claude.chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path}:{os.environ['PATH']}")
    ctx.cfg.ui.panel = False
    assert "Çoban is up" in UpService.up(ctx, bubi=False)
    pane = tmux.tmux("list-panes", "-t", tmux.target(ctx.ws.tmux_session, "coban"), "-F", "#{pane_id}")
    log = ctx.ws.logs_dir / "coban.log"
    (ctx.ws.root / "emit-before").touch()
    wait_for(lambda: log.exists() and "output before restart" in log.read_text())

    UpService.restart_coban(ctx, pane, "resume-probe")
    (ctx.ws.root / "emit-after").touch()
    wait_for(lambda: "output after restart" in log.read_text())
    assert "output before restart" in log.read_text()


@pytest.mark.parametrize("exit_code", [0, 7])
def test_up_launch_records_exit_and_closes_only_coban(
    ctx: Ctx, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, exit_code: int,
) -> None:
    run = subprocess.run
    with monkeypatch.context() as patch:
        patch.setattr(subprocess, "run", lambda args, **kwargs:
                      subprocess.CompletedProcess(args, int("list-panes" in args), stdout="", stderr=""))
        UpService.up(ctx, bubi=False)
    launch_dir = ctx.ws.runtime_dir / "coban"
    script = launch_dir / "launch.sh"
    assert "exec claude" not in script.read_text()
    commands = tmp_path / "commands"
    binaries = tmp_path / "bin"
    binaries.mkdir()
    for name, body in {
        "claude": f"exit {exit_code}\n",
        "tmux": (
            f'printf "%s\\n" "$*" >> "{commands}"\n'
            'case "$3" in\n'
            '  list-clients) printf "%s\\n" "switched client" "attached client" ;;\n'
            '  switch-client) [ "$5" = "switched client" ] ;;\n'
            'esac\n'
        ),
    }.items():
        binary = binaries / name
        binary.write_text("#!/bin/sh\n" + body)
        binary.chmod(0o755)
    monkeypatch.setenv("PATH", f"{binaries}:{os.environ['PATH']}")
    monkeypatch.setenv("TMUX_PANE", "%42")
    run(["bash", str(script)], check=True)
    assert (launch_dir / "exit-code").read_text().strip() == str(exit_code)
    assert commands.read_text().splitlines() == [
        f"-L {os.environ['COBAN_TMUX_SOCKET']} capture-pane -p -J -S -10 -t %42",
        f"-L {os.environ['COBAN_TMUX_SOCKET']} list-clients -t ={ctx.ws.tmux_session} -F #{{client_name}}",
        f"-L {os.environ['COBAN_TMUX_SOCKET']} switch-client -c switched client -l",
        f"-L {os.environ['COBAN_TMUX_SOCKET']} switch-client -c attached client -l",
        f"-L {os.environ['COBAN_TMUX_SOCKET']} detach-client -t attached client",
        f"-L {os.environ['COBAN_TMUX_SOCKET']} kill-window -t {tmux.target(ctx.ws.tmux_session, 'coban')}",
    ]
    with monkeypatch.context() as patch:
        patch.setattr(subprocess, "run", lambda args, **kwargs:
                      subprocess.CompletedProcess(args, int("list-panes" in args), stdout="", stderr=""))
        UpService.up(ctx, bubi=False)
    assert not (launch_dir / "exit-code").exists()


@pytest.mark.e2e
@pytest.mark.usefixtures("has_tmux")
def test_coban_exit_removes_panel_and_preserves_background_windows(
    ctx: Ctx, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    binary_dir = tmp_path / "bin"
    binary_dir.mkdir()
    release = tmp_path / "exit"
    claude = binary_dir / "claude"
    claude.write_text(f'#!/bin/sh\nwhile [ ! -f "{release}" ]; do sleep 0.1; done\nexit 7\n')
    claude.chmod(0o755)
    monkeypatch.setenv("PATH", f"{binary_dir}:{os.environ['PATH']}")
    session = ctx.ws.tmux_session
    tmux.ensure_session(session, ctx.ws.root)
    background = [tmux.new_window(session, name, ctx.ws.root, "sleep 600") for name in ("bubi", "sheep")]
    UpService.up(ctx, bubi=False)
    target = tmux.target(session, "coban")
    panel = tmux.tmux("split-window", "-d", "-P", "-F", "#{pane_id}", "-t", target, "sleep 600")
    release.touch()
    wait_for(lambda: not tmux.window_exists(target), what="Çoban window closes")
    assert not tmux.window_exists(panel)
    assert all(tmux.is_alive(window) for window in background)
    assert (ctx.ws.runtime_dir / "coban/exit-code").read_text().strip() == "7"


@pytest.mark.parametrize("exit_code,bubi,sheep", [
    (0, True, True), (0, False, False), (7, True, True), (0, True, False), (0, False, True),
])
def test_goodbye_reports_exit_and_live_background_work(
    ctx: Ctx, monkeypatch: pytest.MonkeyPatch, exit_code: int, bubi: bool, sheep: bool,
) -> None:
    task = TaskService.add_task(ctx.store, "api", "Working")
    for index in range(2):
        worker = SheepService.add_run(ctx.store, task.id, "dev", "worker", "shell", str(index))
        SheepService.update_run(ctx.store, worker.id, target=f"worker-{index}")
    monkeypatch.setattr(subprocess, "run", lambda args, **kwargs:
                        subprocess.CompletedProcess(args, 0, stdout="0" if "-t" in args and (
                            args[args.index("-t") + 1].endswith("=bubi") and bubi
                            or args[args.index("-t") + 1] == "worker-0" and sheep
                        ) else "1", stderr=""))
    launch_dir = ctx.ws.runtime_dir / "coban"
    launch_dir.mkdir(parents=True)
    (launch_dir / "exit-code").write_text(str(exit_code))
    message = UpService.goodbye(ctx)
    assert message is not None
    assert message.startswith("Çoban stopped." if exit_code == 0 else "Çoban exited with code 7.")
    if sheep:
        assert f"1 sheep (T-{task.id})" in message
        assert ("Bubi is still watching" in message) == bubi
    elif bubi:
        assert "Bubi is still watching; no sheep are running" in message
    else:
        assert "Nothing else is running" in message
    assert "coban up" in message and "same conversation" in message and "coban down --all" in message
    assert (".coban/logs/coban.log" in message) == bool(exit_code)


def test_goodbye_is_silent_on_plain_detach(ctx: Ctx, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(subprocess, "run", lambda args, **kwargs:
                        subprocess.CompletedProcess(args, 0, stdout="0", stderr=""))
    assert UpService.goodbye(ctx) is None


@pytest.mark.parametrize("status", ["", "garbled"])
def test_goodbye_tolerates_invalid_exit_status(
    ctx: Ctx, monkeypatch: pytest.MonkeyPatch, status: str,
) -> None:
    launch_dir = ctx.ws.runtime_dir / "coban"
    launch_dir.mkdir(parents=True)
    (launch_dir / "exit-code").write_text(status)
    monkeypatch.setattr(subprocess, "run", lambda args, **kwargs:
                        subprocess.CompletedProcess(args, 0, stdout="1", stderr=""))
    message = UpService.goodbye(ctx)
    assert message is not None and message.startswith("Çoban stopped.")


def test_barks_wait_while_coban_window_is_missing(ctx: Ctx, monkeypatch: pytest.MonkeyPatch) -> None:
    from coban.core.inbox.service import InboxService

    exists = False
    commands: list[list[str]] = []

    def fake_tmux(args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        commands.append(args)
        if "send-keys" in args:
            InboxService.prompt_context(ctx)
        return subprocess.CompletedProcess(args, int(not exists and "list-panes" in args),
                                           stdout="0" if "list-panes" in args else
                                           "────────\n❯ \n────────\n" if "capture-pane" in args else "", stderr="")

    monkeypatch.setattr(subprocess, "run", fake_tmux)
    monkeypatch.setattr(tmux.time, "sleep", lambda seconds: None)
    item = InboxService.add_inbox(ctx.store, "bark", "Waiting for Çoban")
    for _ in range(2):
        assert InboxService.flush(ctx) == 0
        assert InboxService.inbox_item(ctx.store, item.id).notified_at is None
    assert not any("paste-buffer" in command for command in commands)
    exists = True
    InboxService.set_coban_state(ctx.store, "idle")
    assert InboxService.flush(ctx) == 1
    assert InboxService.inbox_item(ctx.store, item.id).notified_at is not None


@pytest.mark.parametrize("enabled,handoff,pane,shepherd_alive", [
    (True, False, "", False), (True, True, "", True), (True, False, "flock\t0\n", True),
    (True, False, "flock\t1\n", True), (False, False, "", True),
])
def test_up_opens_flock_panel_once(
    ctx: Ctx, monkeypatch: pytest.MonkeyPatch, enabled: bool, handoff: bool, pane: str, shepherd_alive: bool,
) -> None:
    WorkspaceService.migrate_profiles(ctx)
    ctx.cfg.ui.panel = enabled
    ctx.cfg.ui.handoff = handoff
    handoff_script = ctx.ws.root / "scripts/handoff.sh"
    commands: list[list[str]] = []

    def fake_tmux(args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        nonlocal pane, shepherd_alive
        commands.append(args)
        if "#{pane_pid}\t#{pane_dead}" in args:
            return subprocess.CompletedProcess(args, 0, stdout="", stderr="")
        output = ""
        if "list-panes" in args:
            output = pane if "#{pane_title}\t#{pane_dead}" in args else "0"
        elif "split-window" in args:
            assert "-t" in args and args[args.index("-t") + 1] == tmux.target(ctx.ws.tmux_session, "coban")
            assert args[-1].endswith(" sidebar")
            pane = "flock\t0\n"
            output = "%7"
        elif args[0] == str(handoff_script):
            assert args == [str(handoff_script), "bind"]
            assert kwargs["env"]["TMUX"] == "/tmp/coban-test-socket,123,$0"
        elif "display-message" in args:
            output = "160" if "#{window_width}" in args else "/tmp/coban-test-socket,123,$0"
        elif "new-window" in args:
            shepherd_alive = True
        missing = "list-panes" in args and not shepherd_alive
        return subprocess.CompletedProcess(args, int(missing), stdout=output, stderr="")

    monkeypatch.setattr(subprocess, "run", fake_tmux)
    already_open = pane == "flock\t0\n"
    messages = UpService.up(ctx, bubi=False)
    UpService.up(ctx, bubi=False)
    opens = [cmd for cmd in commands if "split-window" in cmd]
    binds = [cmd for cmd in commands if cmd[0] == str(handoff_script)]
    assert len(opens) == int(enabled and not already_open)
    assert len(binds) == int(enabled and handoff and not already_open)
    assert ("flock panel open" in messages) == (enabled and not already_open)


@pytest.mark.parametrize("failure", ["tmux", "handoff"])
def test_up_reports_panel_failure_without_aborting(
    ctx: Ctx, monkeypatch: pytest.MonkeyPatch, failure: str,
) -> None:
    WorkspaceService.migrate_profiles(ctx)
    ctx.cfg.ui.panel = True
    ctx.cfg.ui.handoff = failure == "handoff"
    handoff_script = ctx.ws.root / "scripts/handoff.sh"

    def fake_run(args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        if "#{pane_pid}\t#{pane_dead}" in args:
            return subprocess.CompletedProcess(args, 0, stdout="", stderr="")
        if failure == "tmux" and "split-window" in args:
            return subprocess.CompletedProcess(args, 1, stdout="", stderr="split failed")
        if failure == "handoff" and args[0] == str(handoff_script):
            raise PermissionError("script is not executable")
        if "display-message" in args:
            output = "160" if "#{window_width}" in args else "/tmp/sock,1,$0"
        elif "split-window" in args:
            output = "%7"
        else:
            output = "0" if "list-panes" in args else ""
        return subprocess.CompletedProcess(args, 0, stdout=output, stderr="")

    monkeypatch.setattr(subprocess, "run", fake_run)
    messages = UpService.up(ctx)
    assert "Çoban is already up" in messages
    assert any(message.startswith("flock panel could not open:") for message in messages)
    assert "Bubi is already watching" in messages


@pytest.mark.parametrize("options, expected, legacy", [
    ({}, set(), ""),
    ({}, set(), "handoff"),
    ({"owner_asks": True}, set(), ""),
    ({"handoff": True, "handoff_tokens": 1250}, {"handoff.sh", "context-check.py"}, ""),
    ({"panel": True, "panel_usage": True}, {"claude-statusline.py"}, ""),
    ({"panel_usage": True}, set(), ""),
    ({"panel": True}, set(), ""),
    ({"owner_asks": True, "panel": True}, set(), "owner_asks"),
])
def test_up_loads_only_opted_in_ui_hooks(
    ctx: Ctx, monkeypatch: pytest.MonkeyPatch, options: dict[str, bool | int], expected: set[str], legacy: str,
) -> None:
    ctx.ws.edit_config(lambda config: config.update(ui=options))
    project_settings = ctx.ws.root / ".claude/settings.json"
    if legacy:
        event, legacy_command = {
            "owner_asks": ("UserPromptSubmit", 'python3 "$CLAUDE_PROJECT_DIR/scripts/owner-asks.py" remind'),
            "handoff": ("Stop", '"$CLAUDE_PROJECT_DIR/scripts/handoff.sh" on-stop'),
        }[legacy]
        project_settings.write_text(json.dumps({"hooks": {event: [{"hooks": [{
            "type": "command", "command": legacy_command,
        }]}]}}))
    project_contents = project_settings.read_text()
    scripts = ctx.ws.root / "scripts"
    if options.get("handoff") or legacy == "handoff":
        (scripts / "context-check.py").write_text("raise SystemExit('old context checker')\n")
    run = subprocess.run
    started = False

    def fake_run(args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        nonlocal started
        if args[0] == "tmux":
            started |= "new-window" in args
            missing = "has-session" in args or ("list-panes" in args and not started)
            if "display-message" in args and "#{window_width}" in args:
                output = "160"
            elif "split-window" in args:
                output = "%7"
            elif "#{pane_dead}" in args and started:
                output = "0"
            else:
                output = ""
            return subprocess.CompletedProcess(args, int(missing), stdout=output, stderr="")
        return run(args, **kwargs)

    monkeypatch.setattr(subprocess, "run", fake_run)
    monkeypatch.setattr("coban.core.up.service._STARTUP_GRACE_SECONDS", 0)
    messages = UpService.up(ctx, bubi=False)
    assert ("flock panel open" in messages) == bool(options.get("panel"))
    launch_dir = ctx.ws.runtime_dir / "coban"
    settings = json.loads((launch_dir / "settings.json").read_text())
    for helper in ("handoff.sh", "context-check.py", "claude-statusline.py"):
        assert (helper in json.dumps(settings)) == (helper in expected)
    assert project_settings.read_text() == project_contents
    script = (launch_dir / "launch.sh").read_text()
    assert "AskUserQuestion" in script and "`ask_owner`" in script
    assert ("The owner starts handoffs with Ctrl-b H." in script) == bool(options.get("handoff"))
    reminders = [group["hooks"][0]["command"] for group in settings["hooks"]["UserPromptSubmit"]
                 if group["hooks"][0]["command"].endswith("ask-owner remind")]
    assert len(reminders) == int(bool(options.get("owner_asks")))
    if reminders:
        ask = AskService.add(ctx, "test", "Run a smoke test", "Can you smoke-test the sample release?")
        result = run(["sh", "-c", reminders[0]], input="{}", text=True, capture_output=True, check=True,
                     env={**os.environ, "CLAUDE_PROJECT_DIR": str(ctx.ws.root)})
        assert f"Open owner asks: {ask.id} Run a smoke test" in result.stdout

    if legacy == "handoff":
        assert (scripts / "context-check.py").read_bytes() == (
            resources.files("coban") / "templates/workspace/scripts/context-check.py"
        ).read_bytes()
    if "context-check.py" in expected:
        transcript = ctx.ws.root / "test-transcript.jsonl"
        transcript.write_text('{"type":"assistant","message":{"usage":{"input_tokens":1250}}}\n')
        command = settings["hooks"]["UserPromptSubmit"][-1]["hooks"][0]["command"]
        exports = "\n".join(line for line in script.splitlines() if line.startswith("export COBAN_"))
        environment = {**os.environ, "CLAUDE_PROJECT_DIR": str(ctx.ws.root)}
        environment.pop("COBAN_HANDOFF_TOKENS", None)
        payload = json.dumps({"transcript_path": str(transcript)})
        result = run(["sh", "-c", f"{exports}\n{command}"], input=payload, text=True,
                     capture_output=True, check=True, env=environment)
        assert result.stdout.startswith("Context is at 1,250 tokens (limit 1,250). 🧹 Handoff before restarting:")
        assert "scripts/handoff.sh ready" in result.stdout
        assert (ctx.ws.root / ".cache/handoff-ready.asked").is_file()
        result = run(["sh", "-c", f"{exports}\n{command}"], input=payload, text=True,
                     capture_output=True, check=True, env={**environment, "COBAN_HANDOFF_TOKENS": "1251"})
        assert not result.stdout


@pytest.mark.parametrize("latest_id", ["latest", "latest; echo unexpected"])
def test_up_resumes_latest_hook_session_and_down_collects_all(
    ctx: Ctx, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, latest_id: str,
) -> None:
    import shlex

    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setattr(subprocess, "run", lambda args, **kwargs:
                        subprocess.CompletedProcess(args, int("list-panes" in args), stdout="", stderr=""))
    UpService.up(ctx, bubi=False)
    old_id = ctx.store.get("coban.session_id")
    old_path = tmp_path / ".claude/projects/workspace" / f"{old_id}.jsonl"
    old_path.parent.mkdir(parents=True)
    fixture = (Path(__file__).parent / "fixtures/usage/claude.jsonl").read_text()
    old_path.write_text(fixture)
    latest_path = tmp_path / "latest.jsonl"
    latest_path.write_text(fixture.replace('"msg-', '"latest-msg-'))
    HookService.handle("coban-stop", json.dumps({
        "session_id": latest_id, "transcript_path": str(latest_path),
    }))
    UpService.down(ctx)
    assert UsageService.totals(ctx, by="role")[0].total_tokens == 116
    UpService.up(ctx, bubi=False)
    launch = shlex.split((ctx.ws.runtime_dir / "coban/launch.sh").read_text().split("\nclaude ", 1)[1]
                         .split("\nexit_code=$?", 1)[0])
    assert launch[launch.index("--resume") + 1] == latest_id


@pytest.mark.parametrize("zipped", [False, True])
def test_up_loads_packaged_skill_and_role(
    ctx: Ctx, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, zipped: bool,
) -> None:
    ctx.ws.edit_config(lambda config: config["ui"].update(handoff=False))
    if zipped:
        import zipfile

        source = resources.files("coban")
        archive = tmp_path / "coban.zip"
        with zipfile.ZipFile(archive, "w") as package:
            for path in (source / "coban_plugin").rglob("*"):
                if path.is_file():
                    package.write(path, str(path.relative_to(source)))
        packaged = zipfile.Path(archive)
        monkeypatch.setattr(resources, "files", lambda name: packaged)
    manuals = {
        ctx.ws.root / "CLAUDE.md": "# My preferences\nKeep my notes\n",
        ctx.ws.root / ".claude/skills/custom/SKILL.md": "My custom skill\n",
    }
    for path, content in manuals.items():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content)
    WorkspaceService.migrate_profiles(ctx)
    ctx.cfg.coban.model = "chosen-model"
    ctx.cfg.coban.args = ["--name", "A shepherd's session"]
    ctx.cfg.remote_control.coban = True
    plugin_copy = ctx.ws.runtime_dir / "coban/plugin"
    plugin_copy.mkdir(parents=True)
    (plugin_copy / "obsolete.md").write_text("Removed from the package")
    run = subprocess.run
    launched = False

    def fake_tmux(args: list[str], **kwargs: Any) -> subprocess.CompletedProcess:
        nonlocal launched
        if args == ["claude", "agents", "--json"]:
            return subprocess.CompletedProcess(args, 0, stdout="[]", stderr="")
        if args[0] == "tmux":
            if "new-window" in args:
                launched = True
            if "kill-window" in args and args[-1].endswith("=coban"):
                launched = False
            missing = "has-session" in args or ("list-panes" in args and not launched)
            output = "0" if "#{pane_dead}" in args and launched else ""
            return subprocess.CompletedProcess(args, int(missing), stdout=output, stderr="")
        return run(args, **kwargs)

    monkeypatch.setattr(subprocess, "run", fake_tmux)
    assert UpService.up(ctx, bubi=False) == ["Çoban is up (Remote Control on)", "flock panel open"]
    binary_dir = tmp_path / "fake binaries"
    binary_dir.mkdir()
    claude = binary_dir / "claude"
    claude.write_text("#!/usr/bin/env python3\nimport json, sys\nprint(json.dumps(sys.argv[1:]))\n")
    claude.chmod(0o755)
    fake_tmux_binary = binary_dir / "tmux"
    fake_tmux_binary.write_text("#!/bin/sh\nexit 0\n")
    fake_tmux_binary.chmod(0o755)
    monkeypatch.setenv("PATH", f"{binary_dir}:{os.environ['PATH']}")
    launch = ctx.ws.runtime_dir / "coban/launch.sh"
    result = subprocess.run(["bash", str(launch)], check=True, capture_output=True, text=True)
    args = json.loads(result.stdout)
    plugin = Path(args[args.index("--plugin-dir") + 1])
    assert plugin == ctx.ws.runtime_dir / "coban/plugin"
    assert not (plugin / "obsolete.md").exists()
    assert json.loads((plugin / ".claude-plugin/plugin.json").read_text())["name"] == "coban"
    skill = (plugin / "skills/coban/SKILL.md").read_text()
    assert "name: coban" in skill
    assert ".claude/skills/coban/approvals.md" in skill
    assert "**approve**" in skill and "**ask**" in skill and "**deny**" in skill
    assert "`default` clears an override" in skill
    assert "Show the effort per task in the plan" in skill
    assert "consider raising `effort`" in skill
    role = args[args.index("--append-system-prompt") + 1]
    assert role.startswith((plugin / "role.md").read_text())
    assert "AskUserQuestion" in role and "`ask_owner`" in role
    assert "# You are Çoban" in role and "coban:coban" in role
    assert args[args.index("--remote-control") + 1] == "coban-test"
    assert args[args.index("--model") + 1] == "chosen-model"
    assert args[-2:] == ["--name", "A shepherd's session"]
    for path, content in manuals.items():
        assert path.read_text() == content
    settings = json.loads(Path(args[args.index("--settings") + 1]).read_text())
    assert set(settings["hooks"]) == {"Stop", "UserPromptSubmit"}
    session_id = args[args.index("--session-id") + 1]
    assert session_id == ctx.store.get("coban.session_id")
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    transcript = tmp_path / ".claude/projects/arbitrary-project-name" / f"{session_id}.jsonl"
    transcript.parent.mkdir(parents=True)
    transcript.write_text((Path(__file__).parent / "fixtures/usage/claude.jsonl").read_text())
    UpService.down(ctx)
    UpService.up(ctx, bubi=False)
    result = subprocess.run(["bash", str(launch)], check=True, capture_output=True, text=True)
    resumed = json.loads(result.stdout)
    assert resumed[resumed.index("--resume") + 1] == session_id
    assert UsageService.totals(ctx, by="role")[0].role == "coban"
    assert UsageService.totals(ctx, by="role")[0].total_tokens == 58


@pytest.mark.parametrize("legacy", ["skill", "role", "both"])
def test_validate_and_up_warn_about_legacy_prompts(
    ctx: Ctx, legacy: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from typer.testing import CliRunner

    from coban.cli import app
    from coban.mcp_server import validate_workspace

    for name in ("backend", "qa"):
        write_agent(ctx.ws.root, name, "true")
    files: dict[Path, str] = {}
    if legacy in {"skill", "both"}:
        files[ctx.ws.root / ".claude/skills/coban/SKILL.md"] = "Old skill\n"
    if legacy in {"role", "both"}:
        files[ctx.ws.root / "CLAUDE.md"] = "# You are Çoban\nOld role\n## My preferences\nKeep me\n"
    for path, content in files.items():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content)
    validation = ctx.ws.validate()
    assert validation.errors == []
    problems = validation.warnings
    assert len(problems) == len(files)
    assert all("Warning:" in p and "remove" in p for p in problems)
    if legacy in {"role", "both"}:
        assert any("Keep your notes and preferences" in p for p in problems)
    result = CliRunner().invoke(app, ["agent", "validate"])
    assert result.exit_code == 0, result.output
    assert "Warning:" in result.output
    assert "Warning:" in validate_workspace()
    monkeypatch.setattr(tmux.subprocess, "run", lambda args, **kw:
                        subprocess.CompletedProcess(args, 0,
                                                    stdout="" if "#{pane_pid}\t#{pane_dead}" in args else "0",
                                                    stderr=""))
    messages = UpService.up(ctx, bubi=False)
    assert all(p in messages for p in problems)
    for path, content in files.items():
        assert path.read_text() == content
    write_agent(ctx.ws.root, "dev", "true", extra="skills: [nope]\n")
    result = CliRunner().invoke(app, ["agent", "validate"])
    assert result.exit_code == 1
    assert "unknown skill 'nope'" in result.output
    assert "Warning:" in result.output


@pytest.mark.parametrize("restart,alive,bubi_enabled", [
    (False, True, True), (True, True, True), (True, False, True), (True, True, False),
])
def test_up_restart_only_restarts_bubi(
    ctx: Ctx, monkeypatch: pytest.MonkeyPatch, restart: bool, alive: bool, bubi_enabled: bool,
) -> None:
    from typer.testing import CliRunner

    from coban.cli import app

    commands: list[list[str]] = []

    def fake_tmux(args: list[str], **kwargs: Any) -> subprocess.CompletedProcess:
        commands.append(args)
        if "#{pane_pid}\t#{pane_dead}" in args:
            return subprocess.CompletedProcess(args, 0, stdout="", stderr="")
        dead = "list-panes" in args and args[args.index("-t") + 1].endswith("=bubi")
        return subprocess.CompletedProcess(args, 0, stdout="1" if dead and not alive else "0",
                                           stderr="")

    monkeypatch.setattr(subprocess, "run", fake_tmux)
    args = ["up", "--detach"] + (["--restart"] if restart else [])
    if not bubi_enabled:
        args.append("--no-bubi")
    result = CliRunner().invoke(app, args)
    assert result.exit_code == 0, result.output
    killed = [cmd[cmd.index("-t") + 1] for cmd in commands if "kill-window" in cmd]
    assert tmux.target(ctx.ws.tmux_session, "coban") not in killed
    bubi_target = tmux.target(ctx.ws.tmux_session, "bubi")
    assert (bubi_target in killed) == (bubi_enabled and (restart or not alive))
    started = [cmd[cmd.index("-n") + 1] for cmd in commands if "new-window" in cmd]
    assert started == (["bubi"] if bubi_enabled and (restart or not alive) else [])
    if restart and alive and bubi_enabled:
        assert "Bubi restarted" in result.output
    assert "Çoban is already up" in result.output
    if restart:
        assert not any("split-window" in cmd for cmd in commands)


@pytest.mark.parametrize("failure", ["copy", "backup", "install"])
def test_up_plugin_refresh_failure_preserves_previous_copy(
    ctx: Ctx, monkeypatch: pytest.MonkeyPatch, failure: str,
) -> None:
    plugin = ctx.ws.runtime_dir / "coban/plugin"
    plugin.mkdir(parents=True)
    (plugin / "role.md").write_text("Previous usable role")
    (plugin / "obsolete.md").write_text("Previous skill")
    before = {path.name: path.read_bytes() for path in plugin.iterdir()}
    monkeypatch.setattr(subprocess, "run", lambda args, **kwargs:
                        subprocess.CompletedProcess(args, int("list-panes" in args),
                                                    stdout="", stderr=""))
    write_bytes = Path.write_bytes
    rename = Path.rename

    def fail_copy(path: Path, content: bytes) -> int:
        if failure == "copy":
            raise OSError("copy failed")
        return write_bytes(path, content)

    def fail_swap(path: Path, target: Path) -> Path:
        if (failure == "backup" and path == plugin) or (
            failure == "install" and target == plugin and path.name == "plugin"
        ):
            raise OSError("swap failed")
        return rename(path, target)

    monkeypatch.setattr(Path, "write_bytes", fail_copy)
    monkeypatch.setattr(Path, "rename", fail_swap)
    with pytest.raises(OSError, match="failed"):
        UpService.up(ctx, bubi=False)
    assert {path.name: path.read_bytes() for path in plugin.iterdir()} == before
    assert set(plugin.parent.iterdir()) == {plugin.parent / "settings.json", plugin}


def test_up_auto_migrates_legacy_workspace_once_and_logs_details(
    ctx: Ctx, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    ctx.ws.edit_config(lambda config: (
        config.pop("profiles", None),
        config.pop("defaults", None),
        config.update(models={"codex": "gpt-5.4"}),
    ))
    (ctx.ws.root / "agents/backend.md").write_text("---\nruntime: codex\neffort: medium\n---\nBuild.\n")
    TaskService.create(ctx, "api", "Legacy task", agent="backend", runtime="codex", status="todo")
    monkeypatch.setattr(subprocess, "run", lambda args, **kwargs:
                        subprocess.CompletedProcess(
                            args, 0, stdout="" if "#{pane_pid}\t#{pane_dead}" in args else "0", stderr="",
                        ))

    with caplog.at_level("INFO", logger="coban.core.up.service"):
        first = UpService.up(ctx, bubi=False)

    assert "Migrated workspace to profiles: coban.yaml, 2 agents, 1 task mirror" in first
    assert any("Profile migration:" in record.message for record in caplog.records)

    second = UpService.up(ctx, bubi=False)
    assert not any(line.startswith("Migrated workspace to profiles:") for line in second)


def test_up_skips_auto_migration_when_no_legacy_fields_exist(
    ctx: Ctx, monkeypatch: pytest.MonkeyPatch,
) -> None:
    (ctx.ws.root / "agents/reviewer.md").write_text("---\nrole: reviewer\n---\nReview.\n")
    before_cfg = (ctx.ws.root / "coban.yaml").read_bytes()
    monkeypatch.setattr(subprocess, "run", lambda args, **kwargs:
                        subprocess.CompletedProcess(
                            args, 0, stdout="" if "#{pane_pid}\t#{pane_dead}" in args else "0", stderr="",
                        ))

    messages = UpService.up(ctx, bubi=False)
    assert not any(line.startswith("Migrated workspace to profiles:") for line in messages)
    assert (ctx.ws.root / "coban.yaml").read_bytes() == before_cfg


def test_up_reports_migration_error_as_warning_and_continues(
    ctx: Ctx, monkeypatch: pytest.MonkeyPatch,
) -> None:
    ctx.ws.edit_config(lambda config: (
        config.pop("profiles", None),
        config.pop("defaults", None),
        config.update(models={"codex": "gpt-5.4"}),
    ))
    TaskService.add_task(ctx.store, "api", "Stale runtime task", runtime="gone-runtime", status="todo")
    monkeypatch.setattr(subprocess, "run", lambda args, **kwargs:
                        subprocess.CompletedProcess(
                            args, 0, stdout="" if "#{pane_pid}\t#{pane_dead}" in args else "0", stderr="",
                        ))

    messages = UpService.up(ctx, bubi=False)
    assert any("could not migrate workspace to profiles" in line and "gone-runtime" in line for line in messages)
    assert any("Çoban is" in line for line in messages)
