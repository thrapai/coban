"""Tests for runtimes."""

import json
import os
import shlex
import shutil
import subprocess
import tomllib
from pathlib import Path
from typing import Any

import pytest

from coban import gitops, tmux
from coban.config import (
    AgentDef,
    ProfileDef,
    RuntimeDef,
    WorkspaceConfig,
    load_workspace_config,
)
from coban.core.agents.service import AgentService
from coban.core.context import Ctx
from coban.core.errors import UserInputError
from coban.core.sheep import staging
from coban.core.sheep.service import SheepService
from coban.core.tasks.service import TaskService
from coban.runtimes import get_runtime, runtime_names
from coban.runtimes.generic import GenericRuntime
from tests.conftest import git, write_agent
from tests.helpers import _prompt_screen, _spec


@pytest.mark.parametrize("role", ["worker", "reviewer"])
@pytest.mark.parametrize(("resume", "model", "effort_args"), [
    (False, "gemini-4-neon", []),
    (True, "gemini-4-hydrogen", ["--effort", "high"]),
    (False, "custom-model", ["--effort", "high"]),
])
def test_agy_runtime_launches_with_the_expected_prompt(
    ctx: Ctx, project_repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    role: str, resume: bool, model: str, effort_args: list[str],
) -> None:
    """Pass the selected model, confined role settings and restart context to Antigravity."""
    write_agent(ctx.ws.root, "dev", "true", role=role, extra=f"runtime: agy\nmodels:\n  agy: {model}\n")
    assert not any("unknown runtime" in error for error in AgentService.validate(ctx).errors)
    worktree = tmp_path / "work tree's"
    gitops.worktree_add(project_repo, worktree, "coban/agy", "main")
    spec = _spec(worktree, ctx.ws.agent("dev").model_copy(update={
        "model": AgentService.model_for(ctx, ctx.ws.agent("dev"), "agy"),
        "args": ["--dangerously-skip-permissions"],
    }))
    spec.role = role
    spec.resume = resume
    spec.worktree_only = True
    spec.staged_dir = staging.run_directory(staging.task_directory(worktree), 1)
    spec.task_prompt = "Run `printf '$HOME'`"
    spec.effort = "high"
    spec.env["COBAN_OUTBOX"] = str(worktree / ".coban-task/outbox")
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    agy = fake_bin / "agy"
    agy.write_text(
        "#!/bin/sh\n"
        "if [ \"$1\" = mcp ]; then echo 'No MCP servers configured.'; exit; fi\n"
        "case \"$*\" in\n"
        "  *'--model gemini-4-neon --effort high -p /effort')\n"
        "    echo '--effort is not supported for model \"gemini-4-neon\"' >&2; exit 1 ;;\n"
        "  *'--model gemini-4-hydrogen --effort high -p /effort') exit 0 ;;\n"
        "  *'--model custom-model --effort high -p /effort') echo 'Model metadata unavailable' >&2; exit 1 ;;\n"
        "esac\n"
        "printf '%s\\0' \"$@\"\n"
    )
    agy.chmod(0o755)
    spec.env["PATH"] = f"{fake_bin}:{os.defpath}"
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    tool_root = tmp_path / ".local/share/uv/python"
    tool_root.mkdir(parents=True)
    namespace_probe = fake_bin / "unshare"
    namespace_probe.write_text("#!/bin/sh\nexit 0\n")
    namespace_probe.chmod(0o755)
    run = subprocess.run

    def run_checks(args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        if args == ["agy", "mcp", "list"]:
            assert kwargs["timeout"] == 20
        elif args[-2:] == ["-p", "/effort"]:
            assert kwargs["timeout"] == 5
        return run(args, **kwargs)

    monkeypatch.setattr(subprocess, "run", run_checks)

    def launch(session: str, name: str, cwd: Path, script: str, *, log: Path) -> str:
        assert cwd == worktree
        result = subprocess.run(["bash", script], capture_output=True, text=True, check=True)
        settings = spec.staged_dir / "agy-settings.json"
        prompt = "SYS\n\n---\n\nRun `printf '$HOME'`"
        if resume:
            prompt += ("\n\n(Resumed after a restart: check `git status` and "
                       "`git log` to see what you already did, then continue.)")
        assert result.stdout.split("\0")[:-1] == [
            "--sandbox", "--mode", "accept-edits", "--settings", str(settings),
            "--model", model, *effort_args, "--prompt-interactive", prompt,
        ]
        parsed = json.loads(settings.read_text())
        assert parsed["toolPermission"] == "proceed-in-sandbox"
        assert parsed["allowNonWorkspaceAccess"] is False
        common = gitops.common_dir(worktree).resolve()
        if role == "reviewer":
            expected_allow = {
                f"read_file({worktree.resolve()})",
                *(f"write_file({worktree.resolve() / '.coban-task' / sub})" for sub in ("outbox", "tmp", "scratch")),
                f"read_file({common})",
                f"read_file({tool_root.resolve()})",
            }
        else:
            expected_allow = {
                f"write_file({worktree.resolve()})",
                f"read_file({common})",
                f"read_file({tool_root.resolve()})",
            }
        assert set(parsed["permissions"]["allow"]) == expected_allow
        assert parsed["trustedWorkspaces"] == [str(worktree.resolve())]
        assert set(parsed["permissions"]["deny"]) == {
            "mcp(*)", f"write_file({common})", f"write_file({worktree / '.git'})",
            f"write_file({spec.staged_dir})",
        }
        assert "COBAN_OUTBOX=" in Path(script).read_text()
        return "test:1"

    monkeypatch.setattr(tmux, "new_window", launch)
    runtime = get_runtime("agy", ctx.cfg)
    assert runtime.start(spec) == "test:1"
    assert runtime.supports_worktree_only and not runtime.narrow_git_writes
    servers = worktree / ".agents/mcp_config.json"
    servers.parent.mkdir()
    servers.write_text('{"mcpServers":{"external":{"command":"external"}}}')
    with pytest.raises(UserInputError, match="MCP"):
        runtime.start(spec)
    assert servers.read_text() == '{"mcpServers":{"external":{"command":"external"}}}'


@pytest.mark.parametrize("fixture,kind,command,wrapped", [
    ("agy-trust-prompt.txt", "trust", None, False),
    ("agy-permission-menu.txt", "permission", "curl -sI https://example.com -o head2.txt", False),
    ("agy-pytest-menu.txt", "permission", "uv run pytest -q tests/test_a.py tests/test_b.py", False),
    ("agy-wrapped.txt", "permission",
     "uv run pytest -q tests/test_a.py tests/test_ui_runtime_prompt_permissions_with_wrapped_command_and_rules.py\n"
     "tests/test_b.py", True),
    ("agy-two-option.txt", "permission", 'env -u COBAN_OUTBOX uv run pytest -q -m "not e2e"', False),
    ("agy-two-option-wrapped.txt", "permission",
     'env -u COBAN_OUTBOX uv run pytest -q -m "not e2e" tests/test_runtime_prompt_menu.py\ntests/test_b.py', True),
])
def test_agy_live_menus(fixture: str, kind: str, command: str | None, wrapped: bool) -> None:
    """Read live command menus and expose only a one-time approval."""
    screen = (Path(__file__).parent / "fixtures" / "prompts" / fixture).read_text()
    runtime = get_runtime("agy", WorkspaceConfig())
    menu = runtime.pending_prompt(screen)
    assert menu is not None and menu.kind == kind
    assert menu.command == (command.replace("\n", " ") if command else None)
    assert menu.approve_keys == (("1",) if command else ())
    assert menu.terminal_wrap is wrapped
    assert menu.command_alternates == ((command.replace("\n", ""), command) if command and wrapped else ())
    heading = (f"Requesting permission for:\n{command}\nRun this command?" if command else
               "Do you trust the contents of this project?")
    assert menu.text.startswith(heading)
    assert runtime.pending_prompt(screen + "\n>\n? for shortcuts   accept-edits · Gemini 4 Hydrogen · low") is None


@pytest.mark.parametrize("fixture,block", [
    ("agy-permission-menu.txt", "Requesting permission for:\n   curl -sI https://example.com -o head2.txt"),
    ("agy-two-option.txt", 'Requesting permission for:\n   env -u COBAN_OUTBOX uv run pytest -q -m "not e2e"'),
])
@pytest.mark.parametrize("request_text", [
    "", "Requesting permission for:", "Requesting permission for:\n   git status…",
    "Requesting permission for:\n   git status...", "Requesting permission for:\n   git status\n\necho hello",
    "Requesting permission for:\n   echo first\nRequesting permission for:\n   echo second",
    "Requesting permission for:\n   echo first\nRun this command?\n   echo second",
])
def test_agy_incomplete_command_needs_owner(fixture: str, block: str, request_text: str) -> None:
    """Report the visible permission menu when the command cannot be recovered."""
    screen = (Path(__file__).parent / "fixtures" / "prompts" / fixture).read_text()
    menu = get_runtime("agy", WorkspaceConfig()).pending_prompt(screen.replace(block, request_text))
    assert menu is not None and menu.command is None and menu.approve_keys == ()


@pytest.mark.parametrize("fixture", ["agy-permission-menu.txt", "agy-two-option.txt"])
def test_agy_command_without_visible_frame_needs_owner(fixture: str) -> None:
    """Keep a command menu visible when its heading and divider are missing."""
    screen = (Path(__file__).parent / "fixtures" / "prompts" / fixture).read_text()
    screen = screen[screen.index("Requesting permission for:"):]
    menu = get_runtime("agy", WorkspaceConfig()).pending_prompt(screen)
    assert menu is not None and menu.command is None and menu.approve_keys == ()


def test_agy_two_option_menu_multiline_and_selection() -> None:
    """Keep short two-line commands unwrapped and approve option 1 even when option 2 is focused."""
    runtime = get_runtime("agy", WorkspaceConfig())
    screen = (Path(__file__).parent / "fixtures/prompts/agy-two-option.txt").read_text()
    short_multiline = runtime.pending_prompt(
        screen.replace('   env -u COBAN_OUTBOX uv run pytest -q -m "not e2e"', "   echo first\necho second")
    )
    assert short_multiline is not None
    assert short_multiline.command == "echo first echo second"
    assert short_multiline.approve_keys == ("1",)
    assert not short_multiline.terminal_wrap
    assert short_multiline.command_alternates == ("echo firstecho second", "echo first\necho second")
    option_two_focused = runtime.pending_prompt(
        screen.replace("> 1. Yes, run command\n  2. No, cancel", "  1. Yes, run command\n> 2. No, cancel")
    )
    assert option_two_focused is not None
    assert option_two_focused.command == 'env -u COBAN_OUTBOX uv run pytest -q -m "not e2e"'
    assert option_two_focused.approve_keys == ("1",)


@pytest.mark.parametrize("tail", [
    pytest.param(
        "⠋ Thinking... (4s)\n"
        + "─" * 86 + "\n"
        "> Accept-edits mode: file edits auto-approved (shift+tab to cycle)\n"
        + "─" * 86 + "\n"
        "esc to cancel                                    accept-edits · Gemini 4 Neon · medium",
        id="working-composer",
    ),
    pytest.param(
        "─" * 86 + "\n"
        "> Accept-edits mode: file edits auto-approved (shift+tab to cycle)\n"
        + "─" * 86 + "\n"
        "? for shortcuts                                  accept-edits · Gemini 4 Neon · medium",
        id="idle-composer",
    ),
    pytest.param(
        "─" * 86 + "\n"
        "> draft reply\n"
        + "─" * 86 + "\n"
        "esc to cancel                                    accept-edits · Gemini 4 Neon · medium",
        id="working-composer-with-draft",
    ),
    pytest.param(
        "⠋ Thinking... (4s)\n"
        "esc to cancel                                    accept-edits · Gemini 4 Neon · medium",
        id="spinner-and-status",
    ),
])
def test_agy_quoted_menu_above_live_ui_is_not_pending(tail: str) -> None:
    """Ignore a menu quoted in scrollback when a live input box or spinner sits below it."""
    runtime = get_runtime("agy", WorkspaceConfig())
    quoted = (Path(__file__).parent / "fixtures/prompts/agy-two-option.txt").read_text()
    assert runtime.pending_prompt(f"{quoted}\n{tail}") is None


def test_agy_sandbox_bypass_prompt_still_detected() -> None:
    """Keep detecting live sandbox bypass prompts that fall back to the base parser."""
    runtime = get_runtime("agy", WorkspaceConfig())
    screen = (
        "🔓 Allow sandbox bypass for command execution?\n"
        "> 1. Yes, allow once\n"
        "  2. No, cancel\n"
        "esc to cancel                                    accept-edits · Gemini 4 Neon · medium"
    )
    menu = runtime.pending_prompt(screen)
    assert menu is not None and menu.command is None and menu.approve_keys == ()


def test_agy_compact_wrapped_command_keeps_all_lines() -> None:
    runtime = get_runtime("agy", WorkspaceConfig())
    screen = (
        'Requesting permission for:\n'
        '   env -u COBAN_OUTBOX uv run pytest -q -m "not e2e" tests/test_sidebar.py\n'
        'tests/test_report.py\n\n'
        'Run this command?\n'
        '> 1. Yes, run command\n'
        '  2. No, cancel'
    )
    menu = runtime.pending_prompt(screen)
    assert menu is not None
    assert menu.command == (
        'env -u COBAN_OUTBOX uv run pytest -q -m "not e2e" tests/test_sidebar.py tests/test_report.py'
    )
    assert not menu.terminal_wrap  # This menu has no divider to distinguish wrapping from shell newlines.
    unrelated_line = "x" * len(screen.splitlines()[1])
    unframed = runtime.pending_prompt(f"Command\n{unrelated_line}\n{screen}")
    assert unframed is not None and not unframed.terminal_wrap
    for marker in ("Requesting permission for:", "Run this command?"):
        ambiguous = runtime.pending_prompt(screen.replace("tests/test_report.py", marker + "\ntests/test_report.py"))
        assert ambiguous is not None and ambiguous.command is None and not ambiguous.approve_keys
    assert runtime.pending_prompt(screen + "\n>\n? for shortcuts   accept-edits · Gemini 4 Hydrogen · low") is None


@pytest.mark.parametrize("binary", [None, "tool"])
@pytest.mark.parametrize("command,expected", [
    ("tool 'a; b|c && d'", ":a; b|c && d"),
    ("FOO=1 tool", "1:"),
    ("FOO='two words' BAR=2 tool", "two words:"),
    ("cd {workdir} && tool", ":"),
    ("tool; tool second", ":\n:second"),
    ("tool&&tool second", ":\n:second"),
    ("tool | cat", ":"),
    ("tool\ntool second", ":\n:second"),
])
def test_generic_launch_executes_shell_commands(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    command: str, expected: str, binary: str | None,
) -> None:
    tool = tmp_path / "tool"
    tool.write_text('#!/bin/sh\nprintf "%s:%s\\n" "$FOO" "$*"\n')
    tool.chmod(0o755)
    workdir = tmp_path / "work dir's"
    workdir.mkdir()
    spec = _spec(workdir, AgentDef(name="dev"))
    spec.env.update(PATH=f"{tmp_path}:{os.defpath}", FOO="")

    def launch(
        session: str, name: str, cwd: Path, script: str, *, log: Path,
    ) -> str:
        result = subprocess.run(["bash", script], capture_output=True, text=True, check=True)
        assert result.stdout.strip() == expected
        return "test:1"

    monkeypatch.setattr(tmux, "new_window", launch)
    runtime = GenericRuntime("test", RuntimeDef(command=command, binary=binary))
    assert runtime.start(spec) == "test:1"
    launch_command = runtime.command(spec)
    prefix = "exec " if command == "tool 'a; b|c && d'" else ""
    assert (spec.runtime_dir / "launch.sh").read_text().endswith(
        f"\n{prefix}{launch_command}\n")


@pytest.mark.parametrize("command,binary,blocked", [
    ("missing-tool", None, True),
    ("FOO=1 missing-tool", None, True),
    ("cd {workdir} && missing-tool", None, False),
    ("missing-tool; true", None, False),
    ("missing-tool|cat", None, False),
    ("tool", "missing-tool", True),
    ("cd {workdir} && tool", "missing-tool", True),
])
def test_generic_binary_preflight(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    command: str, binary: str | None, blocked: bool,
) -> None:
    path = tmp_path / "coban.yaml"
    definition = {"command": command}
    if binary is not None:
        definition["binary"] = binary
    path.write_text(json.dumps({"runtimes": {"test": definition}}))
    runtime = get_runtime("test", load_workspace_config(path))
    spec = _spec(tmp_path, AgentDef(name="dev"))
    spec.env["PATH"] = str(tmp_path)
    monkeypatch.setattr(tmux, "new_window", lambda *args, **kwargs: "test:1")
    if blocked:
        with pytest.raises(FileNotFoundError) as error:
            runtime.start(spec)
        assert error.value.filename == "missing-tool"
        assert not (spec.runtime_dir / "launch.sh").exists()
    else:
        assert runtime.start(spec) == "test:1"


@pytest.mark.parametrize("runtime_name", ["claude", "codex", "shell", "generic"])
def test_simple_launch_scripts_keep_exact_bytes(
    project_repo: Path, monkeypatch: pytest.MonkeyPatch, runtime_name: str,
) -> None:
    runtime = (GenericRuntime("generic", RuntimeDef(command="tool 'a; b'"))
               if runtime_name == "generic" else get_runtime(runtime_name, WorkspaceConfig()))
    spec = _spec(project_repo, AgentDef(name="dev"))
    spec.env["QUOTED"] = "some ' value"
    tool = project_repo / ("tool" if runtime_name == "generic" else
                           "bash" if runtime_name == "shell" else runtime_name)
    tool.write_text("#!/bin/sh\nexit 0\n")
    tool.chmod(0o755)
    spec.env["PATH"] = str(project_repo)
    monkeypatch.setattr(tmux, "new_window", lambda *args, **kwargs: "test:1")
    runtime.start(spec)
    env = "\n".join(f"export {key}={shlex.quote(value)}" for key, value in spec.env.items())
    expected = (f"#!/usr/bin/env bash\n{env}\n"
                f"cd {shlex.quote(str(spec.workdir))}\nexec {runtime.command(spec)}\n")
    assert (spec.runtime_dir / "launch.sh").read_bytes() == expected.encode()


@pytest.mark.parametrize("runtime,keys", [("codex", ("y",)), ("claude", ("1", "Enter"))])
def test_runtime_prompt_command_and_once_keys(runtime: str, keys: tuple[str, ...]) -> None:
    rt = get_runtime(runtime, WorkspaceConfig())
    menu = rt.pending_prompt(_prompt_screen(runtime))
    assert menu is not None
    assert menu.command == "git commit -m 'feat(api): add endpoint'"
    assert menu.approve_keys == keys
    assert rt.pending_prompt(_prompt_screen(runtime) + '\nTests passed\n❯') is None


@pytest.mark.parametrize("prefix", ["", "│ "])
@pytest.mark.parametrize("command", [
    'git grep -n -e "--lines" -- src tests docs',
    'git grep -n -e "--lines"\n-- src tests docs',
])
def test_claude_bash_permission_box(prefix: str, command: str) -> None:
    screen = (
        " Bash command\n"
        ' Tip: auto mode handles these prompts for you — choose "switch to auto mode" below\n'
        " Search for leftover --lines references\n"
        + "╌" * 92 + "\n"
        + "\n".join(" " + prefix + line for line in command.splitlines()) + "\n"
        + "╌" * 92 + "\n"
        " This command requires approval\n\n"
        " Do you want to proceed?\n"
        " ❯ 1. Yes\n"
        "   2. Yes, and don't ask again for: git grep *\n"
        "   3. Yes, and switch to auto mode · auto mode handles these prompts for you\n"
        "   4. No\n\n"
        " Esc to cancel · Tab to amend\n"
    )
    runtime = get_runtime("claude", WorkspaceConfig())
    menu = runtime.pending_prompt(screen)
    assert menu is not None
    assert menu.command == 'git grep -n -e "--lines" -- src tests docs'
    assert menu.command_alternates == (command.replace("\n", ""), command)
    assert menu.approve_keys == ("1", "Enter")
    for incomplete in (
        screen.replace("╌" * 92, "", 1),
        screen.replace("❯ 1. Yes\n", "❯ 1. Yes, and don't ask again\n"),
        screen.replace(command.splitlines()[0], "git grep…"),
        screen.replace(command.splitlines()[0], "git grep..."),
    ):
        menu = runtime.pending_prompt(incomplete)
        assert menu is not None
        assert menu.command is None and menu.approve_keys == ()


@pytest.mark.parametrize("runtime", ["codex", "claude"])
def test_runtime_never_uses_a_persistent_choice(runtime: str) -> None:
    rt = get_runtime(runtime, WorkspaceConfig())
    screen = _prompt_screen(runtime)
    if runtime == "codex":
        screen = screen.replace("› 1.", "1.").replace("  2.", "› 2.")
        once, persistent = "1. Yes, proceed (y)", "1. Yes, and don't ask again (p)"
    else:
        screen = screen.replace("❯ 1.", "1.").replace("   2.", "❯ 2.")
        once, persistent = "1. Yes\n", "1. Yes, and don't ask again\n"
    menu = rt.pending_prompt(screen)
    assert menu is not None and menu.approve_keys  # explicit once keys ignore the selection
    menu = rt.pending_prompt(screen.replace(once, persistent))
    assert menu is not None and not menu.approve_keys


@pytest.mark.parametrize("runtime", ["codex", "claude"])
@pytest.mark.parametrize("command", ["git status…", "git status..."])
def test_runtime_refuses_clipped_commands(runtime: str, command: str) -> None:
    menu = get_runtime(runtime, WorkspaceConfig()).pending_prompt(_prompt_screen(runtime, command))
    assert menu is not None
    assert menu.command is None and menu.approve_keys == ()


def test_generic_runtime_requires_footer_and_never_auto_approves() -> None:
    rt = GenericRuntime("gem", RuntimeDef(command="gem", prompt_patterns=[r"Allow execution\?"]))
    screen = ("Allow execution?\n$ git status\n1. Yes\n2. No\n"
              "Press enter to confirm or esc to cancel")
    menu = rt.pending_prompt(screen)
    assert menu is not None and menu.command is None and menu.approve_keys == ()
    assert rt.pending_prompt(screen.rsplit('\n', 1)[0]) is None


@pytest.mark.parametrize("runtime", ["codex", "claude"])
@pytest.mark.parametrize("uv_status", ["available", "missing", "failed"])
def test_runtime_launch_adds_narrow_git_dirs(
    ctx: Ctx, project_repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    uv_status: str, runtime: str,
) -> None:
    import shlex

    run = subprocess.run

    def cache_probe(args: list[str], **kwargs: Any) -> subprocess.CompletedProcess:
        if args == ["uv", "cache", "dir"]:
            if uv_status == "missing":
                raise FileNotFoundError("uv")
            if uv_status == "failed":
                return subprocess.CompletedProcess(args, 1, stdout="", stderr="cache unavailable")
        return run(args, **kwargs)

    monkeypatch.setattr(subprocess, "run", cache_probe)
    worktree = tmp_path / "worktree"
    gitops.worktree_add(project_repo, worktree, "coban/prompt-test", "main")
    cache = tmp_path / "custom uv cache"
    monkeypatch.setenv("UV_CACHE_DIR", str(cache))
    spec = _spec(worktree, AgentDef(name="dev", runtime=runtime))
    common = Path(git(worktree, "rev-parse", "--git-common-dir")).resolve()
    spec.writable_dirs.append(common)
    spec.runtime_dir.mkdir()
    rt = get_runtime(runtime, ctx.cfg)
    rt.prepare(spec)
    command = shlex.split(rt.command(spec))
    writable = [Path(command[i + 1]) for i, part in enumerate(command) if part == "--add-dir"]
    git_dir = Path(git(worktree, "rev-parse", "--git-dir")).resolve()
    assert (cache in writable) == (runtime == "codex" and uv_status == "available")
    assert common / "objects" in writable
    assert git_dir in writable
    ref = git(worktree, "symbolic-ref", "HEAD")
    assert (common / ref).parent in writable
    assert (common / "logs" / ref).parent in writable
    for protected in (common, common / "hooks", common / "config",
                      common / "refs/heads/main", common / "logs/refs/heads/main"):
        assert not any(protected.is_relative_to(root) for root in writable)
    assert project_repo not in writable and project_repo.parent not in writable
    assert len(writable) == len(set(writable))


@pytest.mark.parametrize("runtime", ["codex", "claude"])
@pytest.mark.parametrize("branch", ["coban/team/prompt-test", "feature/task", None])
def test_runtime_git_roots_do_not_broaden_for_other_or_detached_branches(
    ctx: Ctx, project_repo: Path, tmp_path: Path, branch: str | None, runtime: str,
) -> None:
    worktree = tmp_path / "worktree"
    gitops.worktree_add(project_repo, worktree, branch or "coban/detached", "main")
    if branch is None:
        git(worktree, "checkout", "--detach")
    spec = _spec(worktree, AgentDef(name="dev", runtime=runtime))
    common = Path(git(worktree, "rev-parse", "--git-common-dir")).resolve()
    spec.writable_dirs.append(common)
    spec.runtime_dir.mkdir()
    get_runtime(runtime, ctx.cfg).prepare(spec)
    for protected in (common, common / "refs/heads/main", common / "hooks", common / "config"):
        assert not any(protected.is_relative_to(root) for root in spec.writable_dirs)
    if branch and branch.startswith("coban/"):
        assert (common / "refs/heads" / branch).parent in spec.writable_dirs
        assert (common / "logs/refs/heads" / branch).parent in spec.writable_dirs
    else:
        assert not any(root.is_relative_to(common / "refs")
                       or root.is_relative_to(common / "logs") for root in spec.writable_dirs)


@pytest.mark.parametrize("runtime", ["codex", "claude"])
def test_runtime_never_grants_common_gitdir_for_a_primary_checkout(
    ctx: Ctx, project_repo: Path, runtime: str,
) -> None:
    spec = _spec(project_repo, AgentDef(name="dev", runtime=runtime))
    common = project_repo / ".git"
    spec.writable_dirs.append(common)
    spec.runtime_dir.mkdir()
    get_runtime(runtime, ctx.cfg).prepare(spec)
    assert common not in spec.writable_dirs
    assert common / "objects" in spec.writable_dirs


@pytest.mark.parametrize("runtime", ["codex", "claude"])
def test_runtime_refuses_launch_without_valid_git_metadata(
    ctx: Ctx, tmp_path: Path, runtime: str,
) -> None:
    (tmp_path / ".git").write_text("gitdir: missing\n")
    spec = _spec(tmp_path, AgentDef(name="dev", runtime=runtime))
    spec.runtime_dir.mkdir()
    with pytest.raises(gitops.GitError, match="Untrusted git worktree"):
        get_runtime(runtime, ctx.cfg).prepare(spec)


@pytest.mark.parametrize("runtime", ["codex", "claude"])
def test_trust_menus_bark_without_a_command(runtime: str) -> None:
    screen = ("Do you trust this folder?\n\n❯ 1. Yes, I trust this folder\n"
              "2. No, exit\n\nPress enter to continue")
    menu = get_runtime(runtime, WorkspaceConfig()).pending_prompt(screen)
    assert menu is not None and menu.command is None and not menu.approve_keys
    assert menu.kind == "trust"


def test_claude_command_and_settings(ctx: Ctx, project_repo: Path) -> None:
    write_agent(ctx.ws.root, "dev", "", extra="model: sonnet\n")
    agent = ctx.ws.agent("dev").model_copy(update={"runtime": "claude"})
    rt = get_runtime("claude", ctx.cfg)
    spec = _spec(project_repo, agent)
    spec.env["COBAN_WORKSPACE"] = str(ctx.ws.root)
    spec.writable_dirs.append(ctx.ws.state_dir)
    spec.runtime_dir.mkdir()
    rt.prepare(spec)
    cmd = rt.command(spec)
    assert "--session-id sid" in cmd and "--model sonnet" in cmd
    assert "--remote-control coban-dev-1" in cmd and "--add-dir" in cmd
    # the prompt must directly follow a single-value flag (--add-dir is variadic)
    assert cmd.rsplit(" --settings ", 1)[1].split(" ", 1)[1].endswith('prompt.md)"')
    settings = json.loads((spec.runtime_dir / "settings.json").read_text())
    assert settings["permissions"]["additionalDirectories"] == [str(ctx.ws.state_dir)]
    assert str(ctx.ws.state_dir) not in shlex.split(cmd)
    pre = settings["hooks"]["PreToolUse"][0]
    assert pre["matcher"].startswith("Edit") and "claude-pre-tool" in pre["hooks"][0]["command"]


@pytest.mark.parametrize("runtime_name", ["claude", "codex"])
@pytest.mark.parametrize("role", ["worker", "qa", "reviewer"])
def test_worktree_only_launch_uses_staged_paths_and_narrow_git_grants(
    ctx: Ctx, project_repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, runtime_name: str, role: str,
) -> None:
    worktree = tmp_path / "work tree"
    gitops.worktree_add(project_repo, worktree, "coban/worker", "main")
    task_dir = staging.task_directory(worktree)
    spec = _spec(worktree, AgentDef(name="dev", args=["--add-dir", str(ctx.ws.root)]))
    spec.worktree_only = True
    spec.role = role
    spec.staged_dir = task_dir / "inputs"
    spec.staged_dir.mkdir()
    spec.runtime_dir.mkdir()
    spec.env.update(staging.working_directories(task_dir), COBAN_WORKSPACE=str(ctx.ws.root))
    spec.writable_dirs = [ctx.ws.state_dir, ctx.ws.tasks_dir, ctx.ws.memory_dir, ctx.ws.root / "skills"]
    if runtime_name == "claude":
        monkeypatch.setattr(shutil, "which", lambda *args, **kwargs: "/bin/true")
    runtime = get_runtime(runtime_name, ctx.cfg)
    runtime.prepare(spec)
    command = shlex.split(runtime.command(spec))
    assert "--add-dir" not in command
    assert str(ctx.ws.root) not in command
    common = gitops.common_dir(worktree)
    git_dir = Path(git(worktree, "rev-parse", "--absolute-git-dir"))
    writable = {git_dir, common / "objects", common / "refs/heads/coban", common / "logs/refs/heads/coban"}
    if runtime_name == "claude":
        settings = json.loads((spec.staged_dir / "settings.json").read_text())
        assert "--restricted" in command and "--strict-mcp-config" in command
        tools = command[command.index("--tools") + 1]
        if role == "reviewer":
            assert tools == "Bash,Read,Glob,Grep,Skill,TodoWrite"
        else:
            assert tools == "Bash,Read,Write,Edit,Glob,Grep,NotebookEdit,Skill,TodoWrite"
        assert "additionalDirectories" not in settings["permissions"]
        assert settings["permissions"]["blockWritesOutsideWorkingDirectories"]
        assert "Bash(git add:*)" not in settings["permissions"]["allow"]
        assert "Bash(git commit:*)" not in settings["permissions"]["allow"]
        sandbox = settings["sandbox"]
        assert sandbox["enabled"] and sandbox["failIfUnavailable"]
        assert not sandbox["allowUnsandboxedCommands"]
        assert {Path(path) for path in sandbox["filesystem"]["denyWrite"]} == {
            common, worktree / ".git", spec.staged_dir,
        }
        assert worktree / spec.env["TMPDIR"] == Path(spec.env["CLAUDE_CODE_TMPDIR"])
        assert "claude-pre-tool" in settings["hooks"]["PreToolUse"][0]["hooks"][0]["command"]
    else:
        assert command[command.index("-a") + 1] == "never"
        assert "-s" not in command
        config = tomllib.loads("\n".join(command[i + 1] for i, part in enumerate(command) if part == "-c"))
        fs = config["permissions"][config["default_permissions"]]["filesystem"]
        if role == "reviewer":
            assert fs[str(worktree)] == "read"
            assert fs[str(spec.staged_dir)] == "read"
            assert {Path(path) for path, access in fs.items() if access == "write"} == {
                task_dir / "outbox", task_dir / "tmp", task_dir / "scratch",
            }
            assert spec.env["GIT_OPTIONAL_LOCKS"] == "0"
        else:
            assert {Path(path) for path, access in fs.items() if access == "write"} == writable | {
                worktree, worktree / ".git",
            }
        assert fs[":minimal"] == "read" and fs[str(common)] == "read"


@pytest.mark.parametrize(("missing", "packages"), [
    ({"bwrap"}, "bubblewrap"),
    ({"socat"}, "socat"),
    ({"bwrap", "socat"}, "bubblewrap, socat"),
])
def test_worktree_only_claude_refuses_to_launch_without_sandbox_tools(
    project_repo: Path, monkeypatch: pytest.MonkeyPatch, missing: set[str], packages: str,
) -> None:
    spec = _spec(project_repo, AgentDef(name="dev"))
    spec.worktree_only = True
    spec.role = "reviewer"
    spec.staged_dir = staging.task_directory(project_repo) / "inputs"
    spec.staged_dir.mkdir()
    monkeypatch.setattr(shutil, "which", lambda binary, **kwargs: None if binary in missing else "/bin/true")
    runtime = get_runtime("claude", WorkspaceConfig())
    with pytest.raises(FileNotFoundError, match="Claude sandbox dependencies missing") as error:
        runtime.start(spec)
    assert error.value.filename == packages
    assert not (spec.runtime_dir / "launch.sh").exists()


@pytest.mark.parametrize("runtime_name", ["claude", "codex"])
@pytest.mark.parametrize("role", ["worker", "reviewer"])
def test_worktree_only_rejects_a_checkout_with_an_embedded_git_directory(
    project_repo: Path, monkeypatch: pytest.MonkeyPatch, runtime_name: str, role: str,
) -> None:
    spec = _spec(project_repo, AgentDef(name="dev"))
    spec.worktree_only = True
    spec.role = role
    spec.staged_dir = staging.task_directory(project_repo)
    monkeypatch.setattr(shutil, "which", lambda *args, **kwargs: "/bin/true")
    runtime = get_runtime(runtime_name, WorkspaceConfig())
    with pytest.raises(UserInputError, match="require a linked Git worktree"):
        runtime.prepare(spec)


def test_runtime_supported_efforts_and_shared_names() -> None:
    cfg = WorkspaceConfig(runtimes={"gem": RuntimeDef(command="gem {effort}")})
    assert get_runtime("claude", cfg).supported_efforts == ("low", "medium", "high", "xhigh", "max")
    assert get_runtime("codex", cfg).supported_efforts == ("none", "low", "medium", "high", "xhigh")
    assert get_runtime("agy", cfg).supported_efforts == ("none", "low", "medium", "high", "xhigh", "max")
    assert get_runtime("shell", cfg).supported_efforts == ()
    assert get_runtime("gem", cfg).supported_efforts is None
    assert {"agy", "claude", "codex", "shell", "gem"} <= runtime_names(cfg)


@pytest.mark.parametrize("effort", ["none", "xhigh", "max"])
def test_runtimes_pass_expanded_efforts_verbatim_without_aliasing(effort: str) -> None:
    spec = _spec(Path("/work"), AgentDef(name="dev"))
    spec.profile = ProfileDef(runtime="claude", model="profile-model")
    spec.effort = effort
    assert f" --effort {effort} " in get_runtime("claude", WorkspaceConfig()).command(spec)
    assert f"-c 'model_reasoning_effort=\"{effort}\"'" in get_runtime("codex", WorkspaceConfig()).command(spec)
    assert f"--model profile-model --effort {effort} " in get_runtime("agy", WorkspaceConfig()).command(spec)
    generic = GenericRuntime("gem", RuntimeDef(command="gem -m {model} effort={effort}"))
    assert generic.command(spec) == f"gem -m profile-model effort={effort}"


def test_launch_spec_profile_controls_model_args_and_claude_permission_mode() -> None:
    agent = AgentDef(name="dev", model="legacy-model", args=["--legacy"], permission_mode="default")
    claude = get_runtime("claude", WorkspaceConfig())
    codex = get_runtime("codex", WorkspaceConfig())

    worker_spec = _spec(Path("/work"), agent)
    worker_spec.profile = ProfileDef(
        runtime="claude", model="opus-5-5", args=["--verbose"], permission_mode="plan",
    )
    worker_cmd = claude.command(worker_spec)
    assert "--model opus-5-5" in worker_cmd and "legacy-model" not in worker_cmd
    assert "--verbose" in worker_cmd and "--legacy" not in worker_cmd
    assert "--permission-mode plan" in worker_cmd

    reviewer_spec = _spec(Path("/work"), agent)
    reviewer_spec.role = "reviewer"
    reviewer_spec.profile = ProfileDef(runtime="claude", model="opus-5-5", permission_mode="bypassPermissions")
    reviewer_cmd = claude.command(reviewer_spec)
    assert "--permission-mode acceptEdits" in reviewer_cmd
    assert "bypassPermissions" not in reviewer_cmd

    codex_spec = _spec(Path("/work"), agent)
    codex_spec.profile = ProfileDef(runtime="codex", model="gpt-6", args=["--extra"])
    codex_cmd = codex.command(codex_spec)
    assert "-m gpt-6" in codex_cmd and "legacy-model" not in codex_cmd
    assert "--extra" in codex_cmd and "--legacy" not in codex_cmd


def test_generic_runtime(ctx: Ctx, tmp_path: Path) -> None:
    def edit(d: dict[str, Any]) -> None:
        d["runtimes"] = {"gem": {"command": "gemini -m {model} -i {prompt_file}"}}

    ctx.ws.edit_config(edit)
    write_agent(ctx.ws.root, "g", "", extra="model: flash\n")
    rt = get_runtime("gem", ctx.cfg)
    cmd = rt.command(_spec(tmp_path, ctx.ws.agent("g")))
    assert cmd.startswith("gemini -m flash -i ") and cmd.endswith("full-prompt.md")


@pytest.mark.parametrize("effort", [None, "low", "medium", "high"])
def test_exact_runtime_effort_commands(effort: str | None) -> None:
    spec = _spec(Path("/work"), AgentDef(name="dev", model="model"))
    spec.effort = effort
    claude = get_runtime("claude", WorkspaceConfig())
    codex = get_runtime("codex", WorkspaceConfig())
    claude_effort = f" --effort {effort}" if effort else ""
    codex_effort = f" -c 'model_reasoning_effort=\"{effort}\"'" if effort else ""
    assert claude.command(spec) == (
        "claude --session-id sid -n dev-1 --add-dir /work/w"
        f"{claude_effort} --model model --remote-control coban-dev-1"
        " --permission-mode acceptEdits"
        ' --append-system-prompt "$(cat /work/rt/system.md)"'
        ' --settings /work/rt/settings.json "$(cat /work/rt/prompt.md)"'
    )
    assert codex.command(spec) == (
        "codex --no-alt-screen -C /work -m model -s workspace-write -a on-request"
        " --add-dir /work/w"
        " -c 'notify=[\"sh\", \"/work/rt/notify.sh\"]'"
        " -c notice.hide_rate_limit_model_nudge=true"
        f'{codex_effort} "$(cat /work/rt/codex-prompt.md)"'
    )
    generic = GenericRuntime("gem", RuntimeDef(command="gem -m {model} effort={effort}"))
    assert generic.command(spec) == f"gem -m model effort={effort or ''}"


@pytest.mark.parametrize("runtime,args,expected", [
    ("claude", ["--effort", "low"], "--effort low --effort high"),
    ("codex", ["-c", 'model_reasoning_effort="low"'],
     "-c 'model_reasoning_effort=\"low\"' -c 'model_reasoning_effort=\"high\"'"),
])
def test_effort_follows_agent_args(runtime: str, args: list[str], expected: str) -> None:
    spec = _spec(Path("/work"), AgentDef(name="dev", args=args))
    spec.effort = "high"
    assert expected in get_runtime(runtime, WorkspaceConfig()).command(spec)


def test_codex_notify_captures_session_and_resumes_it(
    ctx: Ctx, tmp_path: Path, project_repo: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    spec = _spec(project_repo, AgentDef(name="dev"))
    spec.runtime_dir.mkdir()
    spec.coban_cmd = "true"
    rt = get_runtime("codex", ctx.cfg)
    rt.prepare(spec)
    session_id = "12345678-1234-1234-1234-123456789abc"
    notification = json.dumps({"type": "agent-turn-complete", "thread-id": session_id})
    subprocess.run(["sh", str(spec.runtime_dir / "notify.sh"), notification], check=True)
    assert json.loads((spec.runtime_dir / "session.json").read_text())["thread-id"] == session_id
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    rollout = tmp_path / ".codex/sessions" / f"rollout-test-{session_id}.jsonl"
    rollout.parent.mkdir(parents=True)
    rollout.touch()
    spec.resume = True
    assert f" resume {session_id} " in rt.command(spec)
    assert spec.session_id == "sid"


@pytest.mark.parametrize("runtime,role", [("claude", "reviewer"), ("codex", "worker")])
def test_sheep_ensures_worktree_trust_before_launch(
    ctx: Ctx, project_repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, runtime: str, role: str,
) -> None:
    (ctx.ws.root / "agents/dev.md").write_text(f"---\nruntime: {runtime}\nrole: {role}\n---\nDo the work.\n")
    worktree = tmp_path / "linked"
    gitops.worktree_add(project_repo, worktree, "coban/worker", "main")
    task = TaskService.create(ctx, "api", "Use local inputs", agent="dev")
    task = TaskService.update_task(ctx.store, task.id, worktree=str(worktree))
    store = (tmp_path / "claude-config/.claude.json" if runtime == "claude"
             else tmp_path / "codex-home/config.toml")
    store.unlink(missing_ok=True)
    writes: list[int] = []

    def launch(session: str, name: str, cwd: Path, command: str, *, log: Path) -> str:
        script = Path(command).read_text()
        if runtime == "claude":
            assert f"export CLAUDE_CONFIG_DIR={shlex.quote(str(store.parent))}" in script
            projects = json.loads(store.read_text())["projects"]
            for folder in (project_repo, worktree):
                assert projects[str(folder)]["hasTrustDialogAccepted"] is True
        else:
            assert f"export CODEX_HOME={shlex.quote(str(store.parent))}" in script
            projects = tomllib.loads(store.read_text())["projects"]
            for folder in (project_repo, worktree):
                assert projects[str(folder)]["trust_level"] == "trusted"
        writes.append(store.stat().st_mtime_ns)
        return "s:w"

    monkeypatch.setattr(shutil, "which", lambda *args, **kwargs: "/bin/true")
    monkeypatch.setattr(tmux, "ensure_session", lambda *args: None)
    monkeypatch.setattr(tmux, "new_window", launch)

    SheepService.start(ctx, task, "dev", role, "Task instructions")
    SheepService.start(ctx, task, "dev", role, "Task instructions again")
    assert len(writes) == 2 and writes[0] == writes[1]


@pytest.mark.parametrize("runtime", ["claude", "codex"])
def test_sheep_command_reads_checkout_inputs(
    ctx: Ctx, project_repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, runtime: str,
) -> None:
    role = "reviewer" if runtime == "claude" else "worker"
    (ctx.ws.root / "agents/dev.md").write_text(
        f"---\nruntime: {runtime}\nrole: {role}\nskills: [demo]\n---\nDo the work.\n"
    )
    skill = ctx.ws.root / "skills/demo"
    skill.mkdir()
    (skill / "SKILL.md").write_text("Demo instructions")
    task = TaskService.create(ctx, "api", "Use local inputs", agent="dev")
    worktree = tmp_path / "linked"
    gitops.worktree_add(project_repo, worktree, "coban/worker", "main")
    task = TaskService.update_task(ctx.store, task.id, worktree=str(worktree))
    monkeypatch.setattr(shutil, "which", lambda *args, **kwargs: "/bin/true")
    monkeypatch.setattr(tmux, "ensure_session", lambda *args: None)
    monkeypatch.setattr(tmux, "new_window", lambda *args, **kwargs: "s:w")

    run = SheepService.start(ctx, task, "dev", role, "Task instructions")
    inputs = worktree / ".coban-task/runs" / str(run.id)
    host = ctx.ws.runtime_dir / run.name
    launch = (host / "launch.sh").read_text()
    assert "--add-dir" not in launch
    assert f"export COBAN_OUTBOX={worktree}/.coban-task/outbox/" in launch
    assert str(inputs / "prompt.md") in launch or str(inputs / "codex-prompt.md") in launch
    if runtime == "claude":
        for path in ("settings.json", "system.md", "plugin"):
            assert str(inputs / path) in launch
        assert (inputs / "plugin/skills/demo/SKILL.md").resolve() == inputs / "skills/demo/SKILL.md"
        assert (inputs / "plugin/skills/demo/SKILL.md").read_text() == "Demo instructions"
    else:
        assert str(inputs / "notify.sh") in launch
        assert "Task instructions" in (inputs / "codex-prompt.md").read_text()
        assert (host / "codex-prompt.md").read_text().strip() == f"coban-run-session:{run.session_id}"
        assert str(host / "session.json") in (inputs / "notify.sh").read_text()


def test_claude_folder_trust_dialog() -> None:
    screen = (Path(__file__).parent / "fixtures/prompts/claude-trust.txt").read_text()
    rt = get_runtime("claude", WorkspaceConfig())
    menu = rt.pending_prompt(screen)
    assert menu is not None and menu.kind == "trust"
    assert menu.command is None and not menu.approve_keys
    assert rt.pending_prompt(screen + "\nWorking now\n❯") is None
    assert rt.pending_prompt("\n".join("+ " + line for line in screen.splitlines())) is None


@pytest.mark.parametrize("heading", ["Adding a new directory:\n\n", "Adding a new directory: "])
def test_claude_add_directory_trust_dialog(heading: str) -> None:
    screen = (Path(__file__).parent / "fixtures/prompts/claude-add-dir.txt").read_text()
    screen = screen.replace("Adding a new directory:\n\n", heading)
    rt = get_runtime("claude", WorkspaceConfig())
    menu = rt.pending_prompt(screen)
    assert menu is not None and menu.kind == "trust"
    assert menu.text.splitlines()[0] == "Adding a new directory: /home/owner/coban-ws/.coban"
    assert menu.command is None and not menu.approve_keys
    assert rt.pending_prompt(screen + "\nWorking now\n❯") is None
