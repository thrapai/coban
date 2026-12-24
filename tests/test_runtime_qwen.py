"""Tests for the built-in Qwen Code runtime."""

from __future__ import annotations

import os
import shlex
import subprocess
from pathlib import Path

import pytest

from coban import gitops, tmux
from coban.config import AgentDef, DefaultsDef, ProfileDef, PromptRules, RuntimeDef, WorkspaceConfig
from coban.core.agents.service import AgentService
from coban.core.context import Ctx
from coban.core.errors import UserInputError
from coban.core.profiles.service import ProfileService
from coban.core.prompts.service import PromptService
from coban.runtimes import LaunchSpec, get_runtime, is_confined_builtin, runtime_names
from coban.runtimes.generic import GenericRuntime
from coban.runtimes.qwen import QwenRuntime
from coban.workspace import init_workspace
from tests.helpers import _spec

FIXTURES = Path(__file__).parent / "fixtures" / "qwen"


def _fixture(name: str) -> str:
    return (FIXTURES / name).read_text()


def test_qwen_runtime_registration_and_defaults() -> None:
    """Register Qwen as a confined built-in runtime with host-side commits."""
    cfg = WorkspaceConfig(
        profiles={"qwen-local": ProfileDef(runtime="qwen", model="example-model", args=["--approval-mode", "default"])},
        defaults=DefaultsDef(worker="qwen-local", reviewer="qwen-local"),
    )
    assert "qwen" in runtime_names(cfg)
    runtime = get_runtime("qwen", cfg)
    assert isinstance(runtime, QwenRuntime)
    assert runtime.supports_worktree_only is True
    assert runtime.narrow_git_writes is False
    assert runtime.interrupt_keys == ["Escape"]
    assert runtime.supported_efforts == ()
    assert is_confined_builtin("qwen", cfg) is True

    validation = ProfileService.validate(cfg)
    assert validation.errors == []
    assert validation.warnings == []

    override = WorkspaceConfig(runtimes={"qwen": RuntimeDef(command="qwen -i {task_file}")})
    assert isinstance(get_runtime("qwen", override), GenericRuntime)


def test_qwen_legacy_agent_args_only_warn_about_migration(tmp_path: Path) -> None:
    """Keep the legacy field warning for Qwen agents whose args still work."""
    ctx = Ctx(init_workspace(tmp_path / "workspace", name="test"))
    (ctx.ws.root / "agents" / "qwen-worker.md").write_text(
        "---\nruntime: qwen\nargs: ['--approval-mode', 'default']\n---\nWork.\n"
    )

    validation = AgentService.validate(ctx)

    assert validation.errors == []
    assert [warning for warning in validation.warnings if "agent qwen-worker " in warning] == [
        "Warning: agent qwen-worker uses legacy frontmatter field(s): args, runtime; "
        "run `coban migrate` to move to runtime profiles."
    ]


def test_qwen_pending_prompt_parses_live_approval_fixture() -> None:
    """Extract the full shell command and one-time approval key from a live menu."""
    runtime = QwenRuntime()
    screen = _fixture("approval-screen.txt")

    menu = runtime.pending_prompt(screen)

    assert menu is not None
    assert menu.kind == "permission"
    assert menu.command == 'python3 -c "print(1+1)"'
    assert menu.approve_keys == ("1",)
    assert menu.command_alternates == ()
    assert menu.text.startswith('? Shell python3 -c "print(1+1)"')
    assert "1. Yes, allow once" in menu.text


def test_qwen_pending_prompt_always_approves_once_when_cursor_moves() -> None:
    """Select option 1 even when another menu option currently has focus."""
    runtime = QwenRuntime()
    screen = _fixture("approval-screen.txt").replace(
        "   › 1. Yes, allow once\n     2. Always allow",
        "     1. Yes, allow once\n   › 2. Always allow",
    )

    menu = runtime.pending_prompt(screen)

    assert menu is not None
    assert menu.command == 'python3 -c "print(1+1)"'
    assert menu.approve_keys == ("1",)


def test_qwen_pending_prompt_matches_prompt_rules(tmp_path: Path) -> None:
    """Feed the extracted command into PromptService approve, deny and ask rules."""
    runtime = QwenRuntime()
    menu = runtime.pending_prompt(_fixture("approval-screen.txt"))
    assert menu is not None and menu.command is not None

    approved = PromptService.match(
        menu.command,
        PromptRules(approve=["python3"]),
        cwd=tmp_path,
        read_roots=(tmp_path,),
        write_roots=(tmp_path,),
    )
    assert approved.outcome == "approve"

    denied = PromptService.match(
        menu.command,
        PromptRules(approve=["python3"], deny=["python3 -c"]),
        cwd=tmp_path,
        read_roots=(tmp_path,),
        write_roots=(tmp_path,),
    )
    assert denied.outcome == "deny"

    asked = PromptService.match(
        menu.command,
        PromptRules(approve=["python3"], ask=["python3 -c"]),
        cwd=tmp_path,
        read_roots=(tmp_path,),
        write_roots=(tmp_path,),
    )
    assert asked.outcome == "ask"


def test_qwen_pending_prompt_multiline_and_multi_binary_command() -> None:
    """Expose alternate joins for multiline commands and accept multi-binary questions."""
    runtime = QwenRuntime()
    screen = _fixture("approval-screen.txt").replace(
        '     python3 -c "print(1+1)"\n\n   Allow execution of: \'python3\'?',
        "     python3 -c \"print(1+1)\"\n     | grep 2\n\n   Allow execution of: 'python3', 'grep'?",
    )

    menu = runtime.pending_prompt(screen)

    assert menu is not None
    assert menu.command == 'python3 -c "print(1+1)" | grep 2'
    assert menu.approve_keys == ("1",)
    assert menu.command_alternates == (
        'python3 -c "print(1+1)"| grep 2',
        'python3 -c "print(1+1)"\n| grep 2',
    )


def test_qwen_pending_prompt_non_shell_and_trust_menus() -> None:
    """Surface file-edit and trust confirmation menus for human review without auto-approving."""
    runtime = QwenRuntime()
    edit_screen = (
        "  ? Edit src/app.py ←\n\n"
        "   Apply this change?\n\n"
        "   › 1. Yes, allow once\n"
        "     2. Yes, allow always\n"
        "     3. No, suggest changes (esc)\n\n"
        "  ⠏ Waiting for user confirmation...\n"
    )
    edit_menu = runtime.pending_prompt(edit_screen)
    assert edit_menu is not None
    assert edit_menu.kind == "permission"
    assert edit_menu.command is None
    assert edit_menu.approve_keys == ()

    trust_screen = (
        "  Do you trust this folder?\n\n"
        "   › 1. Yes, trust folder\n"
        "     2. No, exit\n\n"
        "  ⠏ Waiting for user confirmation...\n"
    )
    trust_menu = runtime.pending_prompt(trust_screen)
    assert trust_menu is not None
    assert trust_menu.kind == "trust"
    assert trust_menu.command is None
    assert trust_menu.approve_keys == ()


def test_qwen_pending_prompt_ignores_idle_and_tool_output_copies() -> None:
    """Return None on idle screens and when approval text appears only inside tool output."""
    runtime = QwenRuntime()
    idle = _fixture("after-approve-idle.txt")
    approval = _fixture("approval-screen.txt")

    assert runtime.pending_prompt(idle) is None

    # Approval text printed inside tool output, followed by the live idle composer.
    composer_tail = "\n".join(idle.splitlines()[-4:])
    assert runtime.pending_prompt(f"{approval}\n\n{composer_tail}\n") is None

    # Approval text printed inside tool output, followed by ordinary assistant output.
    assert runtime.pending_prompt(f"{approval}\n\n  ◆︎ Done printing the fixture.\n") is None


@pytest.mark.parametrize(
    ("old", "new"),
    [
        # Missing ? Shell header.
        ('  ? Shell python3 -c "print(1+1)" (Run a quick Python arithmetic check) ←\n', ""),
        # Injected duplicate ? Shell header earlier in the window.
        (
            "  ∴︎ Thought briefly (click or ctrl+o to expand)",
            "  ? Shell echo safe ←\n  ∴︎ Thought briefly (click or ctrl+o to expand)",
        ),
        # Injected duplicate Allow execution question earlier in the window.
        (
            "  ∴︎ Thought briefly (click or ctrl+o to expand)",
            "   Allow execution of: 'echo'?\n  ∴︎ Thought briefly (click or ctrl+o to expand)",
        ),
        # Injected duplicate waiting footer earlier in the window.
        (
            "  ∴︎ Thought briefly (click or ctrl+o to expand)",
            "  ⠏ Waiting for user confirmation...\n  ∴︎ Thought briefly (click or ctrl+o to expand)",
        ),
        # Empty command box.
        ('     python3 -c "print(1+1)"', ""),
        # Truncated command with Unicode ellipsis.
        ('     python3 -c "print(1+1)"', '     python3 -c "print(1+1)…'),
        # Truncated command with ASCII ellipsis.
        ('     python3 -c "print(1+1)"', '     python3 -c "print(1+1)...'),
        # Blank line inside the command box.
        ('     python3 -c "print(1+1)"', '     python3 -c "print(1)"\n\n     echo ok'),
        # Option 1 is not "Yes, allow once".
        ("   › 1. Yes, allow once", "   › 1. Always allow run 'python3 *' commands in this project"),
    ],
)
def test_qwen_incomplete_or_spoofed_menu_needs_owner(old: str, new: str) -> None:
    """Keep ambiguous or spoofed menus visible without exposing command or approve_keys."""
    runtime = QwenRuntime()
    screen = _fixture("approval-screen.txt").replace(old, new)

    menu = runtime.pending_prompt(screen)

    assert menu is not None
    assert menu.command is None
    assert menu.approve_keys == ()


@pytest.mark.parametrize("resume", [False, True])
def test_qwen_launch_expands_run_placeholder_and_passes_prompts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, resume: bool
) -> None:
    """Launch qwen with expanded {run} args, model, auto-edit mode and staged prompt files."""
    spec = _spec(tmp_path, AgentDef(name="dev", runtime="qwen"))
    spec.run_name = "dev-507"
    spec.resume = resume
    spec.system_prompt = "SYSTEM $HOME"
    spec.task_prompt = "TASK `date`"
    spec.profile = ProfileDef(
        runtime="qwen",
        model="example-model",
        args=[
            "--auth-type",
            "openai",
            "--openai-base-url",
            "PROXY_BASE_URL",
            "--openai-api-key",
            "{run}",
            "--mcp-config",
            '{"mcpServers":{}}',
        ],
    )
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    qwen_bin = fake_bin / "qwen"
    qwen_bin.write_text("#!/bin/sh\nprintf '%s\\0' \"$@\"\n")
    qwen_bin.chmod(0o755)
    spec.env["PATH"] = f"{fake_bin}:{os.defpath}"

    def launch(session: str, name: str, cwd: Path, script: str, *, log: Path) -> str:
        assert cwd == tmp_path
        result = subprocess.run(["bash", script], capture_output=True, text=True, check=True)
        expected_task = "TASK `date`"
        if resume:
            expected_task += (
                "\n\n(Resumed after a restart: check `git status` and "
                "`git log` to see what you already did, then continue.)"
            )
        assert result.stdout.split("\0")[:-1] == [
            "--auth-type",
            "openai",
            "--openai-base-url",
            "PROXY_BASE_URL",
            "--openai-api-key",
            "dev-507",
            "--mcp-config",
            '{"mcpServers":{}}',
            "-m",
            "example-model",
            "--approval-mode",
            "auto-edit",
            "--append-system-prompt",
            "SYSTEM $HOME",
            "-i",
            expected_task,
        ]
        return "test:1"

    monkeypatch.setattr(tmux, "new_window", launch)
    runtime = QwenRuntime()
    assert runtime.start(spec) == "test:1"


@pytest.fixture
def confined_qwen_spec(tmp_path: Path, project_repo: Path, monkeypatch: pytest.MonkeyPatch) -> LaunchSpec:
    """Stage a linked worktree and fake host executables for argv checks."""
    worktree = tmp_path / "linked checkout"
    gitops.worktree_add(project_repo, worktree, "sheep", "main")
    spec = _spec(worktree, AgentDef(name="dev", runtime="qwen"))
    spec.worktree_only = True
    spec.staged_dir = worktree / ".coban-task" / "runs" / "1"
    spec.staged_dir.mkdir(parents=True)
    spec.runtime_dir = tmp_path / "runtime"
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    for binary in ("bwrap", "qwen"):
        path = fake_bin / binary
        path.write_text("#!/bin/sh\nprintf '%s\\0' \"$@\"\n")
        path.chmod(0o755)
    spec.env["PATH"] = str(fake_bin)
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    return spec


@pytest.mark.parametrize("role", ["worker", "reviewer"])
def test_qwen_worktree_launch(
    confined_qwen_spec: LaunchSpec, project_repo: Path, monkeypatch: pytest.MonkeyPatch, role: str
) -> None:
    """Mount only the declared paths, keep networking shared and default to YOLO."""
    spec = confined_qwen_spec
    spec.role = role
    spec.env["PATH"] += f":{os.defpath}"
    home = Path.home()
    (home / ".gitconfig").touch()
    spec.env["COBAN_WORKSPACE"] = str(home / "workspace")
    shim = home / "workspace" / ".coban" / "bin" / "coban"
    shim.parent.mkdir(parents=True)
    shim.touch()
    task_dir = spec.workdir / ".coban-task"
    for name in ("outbox", "scratch", "tmp"):
        (task_dir / name).mkdir(parents=True)

    def launch(session: str, name: str, cwd: Path, script: str, *, log: Path) -> str:
        result = subprocess.run(["bash", script], capture_output=True, text=True, check=True)
        argv = result.stdout.split("\0")[:-1]
        command = argv.index("--")
        assert argv[command + 1:] == [
            "qwen", "--approval-mode", "yolo", "--append-system-prompt", "SYS", "-i", "TASK",
        ]
        options = argv[:command]
        assert {"--die-with-parent", "--unshare-pid"} <= set(options)
        assert {"--unshare-net", "--unshare-all"}.isdisjoint(options)
        for flag, path in (("--proc", "/proc"), ("--dev", "/dev"), ("--tmpfs", "/tmp")):
            index = options.index(flag)
            assert options[index + 1] == path
        mounts = {
            options[index + 2]: (flag, options[index + 1])
            for index, flag in enumerate(options)
            if flag in {"--bind", "--ro-bind", "--ro-bind-try"}
        }
        readonly = {
            "/usr", "/bin", "/sbin", "/lib", "/lib64", "/etc", str(home / ".gitconfig"),
            str(shim), str(project_repo / ".git"), str(spec.workdir / ".git"), str(spec.input_dir),
        }
        writable = {str(home / ".qwen")}
        if role == "worker":
            writable.add(str(spec.workdir))
        else:
            readonly.add(str(spec.workdir))
            writable.update(str(task_dir / name) for name in ("outbox", "scratch", "tmp"))
        for path in readonly:
            assert mounts[path] in {("--ro-bind", path), ("--ro-bind-try", path)}
        targets = list(mounts)
        assert targets.index(str(spec.workdir)) < targets.index(str(spec.workdir / ".git"))
        assert targets.index(str(spec.workdir)) < targets.index(str(spec.input_dir))
        assert {path for path, (flag, _) in mounts.items() if flag == "--bind"} == writable
        assert {path for path in mounts if Path(path).is_relative_to(home)} == {
            str(home / ".gitconfig"), str(home / ".qwen"), str(shim),
        }
        assert all(path == source for path, (_, source) in mounts.items())
        assert (home / ".qwen").is_dir()
        return "test:1"

    monkeypatch.setattr(tmux, "new_window", launch)
    assert QwenRuntime().start(spec) == "test:1"


def test_qwen_worktree_missing_bwrap_fails_launch(confined_qwen_spec: LaunchSpec) -> None:
    """Fail before opening a pane if the requested sandbox is unavailable."""
    spec = confined_qwen_spec
    (Path(spec.env["PATH"]) / "bwrap").unlink()
    with pytest.raises(UserInputError, match="Qwen sandbox dependencies missing.*bubblewrap"):
        QwenRuntime().start(spec)


def test_qwen_worktree_rejects_symlinked_state(confined_qwen_spec: LaunchSpec) -> None:
    """Keep the writable state mount from granting access to another home directory."""
    home = Path.home()
    (home / ".qwen").symlink_to(home, target_is_directory=True)
    with pytest.raises(UserInputError, match="requires a real directory at ~/.qwen"):
        QwenRuntime().start(confined_qwen_spec)


@pytest.mark.parametrize("args", [["--approval-mode", "default"], ["--approval-mode=plan"], ["-y"], ["--yolo"]])
def test_qwen_command_preserves_explicit_approval_mode(confined_qwen_spec: LaunchSpec, args: list[str]) -> None:
    """Keep the supplied approval flag inside the sandbox command."""
    spec = confined_qwen_spec
    spec.profile = ProfileDef(
        runtime="qwen",
        model="example-model",
        args=args,
    )
    argv = shlex.split(QwenRuntime().command(spec))
    start = argv.index("--") + 1
    assert argv[start:argv.index("--append-system-prompt")] == ["qwen", *args, "-m", "example-model"]
