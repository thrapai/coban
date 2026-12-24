"""Exercise the doctor service and its CLI and MCP entry points."""

from __future__ import annotations

import json
import shutil
import subprocess
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest
import yaml
from typer.testing import CliRunner

from coban import mcp_server
from coban.cli import app
from coban.core.doctor.service import DoctorService
from coban.workspace import Workspace
from tests.conftest import git, write_agent

Commands = dict[tuple[str, ...], tuple[int, str]]


@pytest.fixture
def machine(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Commands]:
    """Provide deterministic host commands and user settings."""
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr("platform.system", lambda: "Linux")
    monkeypatch.setattr("platform.release", lambda: "6.8.0")
    for name in (
        "WSL_INTEROP", "WSL_DISTRO_NAME", "CODEX_HOME", "QWEN_HOME", "ANTHROPIC_API_KEY",
        "CLAUDE_CODE_OAUTH_TOKEN", "OPENAI_API_KEY", "CODEX_API_KEY", "GEMINI_API_KEY",
    ):
        monkeypatch.delenv(name, raising=False)

    commands = {
        ("tmux", "-V"): (0, "tmux 3.4"),
        ("git", "--version"): (0, "git version 2.45.0"),
        ("uv", "--version"): (0, "uv 0.9.0"),
        ("claude", "--version"): (0, "2.1.337 (Claude Code)"),
        ("claude", "auth", "status"): (0, '{"loggedIn": true, "email": "private@example.test"}'),
        ("apt-get",): (0, ""),
    }
    real_run = subprocess.run
    real_which = shutil.which

    def which(binary: str) -> str | None:
        if binary == "git" and any(command[0] == binary for command in commands):
            return real_which(binary)
        return binary if any(command[0] == binary for command in commands) else None

    def run(command: list[str] | tuple[str, ...], **kwargs: object) -> subprocess.CompletedProcess[str]:
        key = (Path(command[0]).name, *command[1:])
        if key in commands:
            code, output = commands[key]
            return subprocess.CompletedProcess(command, code, output, "")
        if key[:2] == ("git", "-C") or key[:2] == ("tmux", "-L"):
            return real_run(command, **kwargs)
        raise AssertionError(f"Unexpected probe: {command}")

    with monkeypatch.context() as environment:
        environment.setattr("shutil.which", which)
        environment.setattr("subprocess.run", run)
        yield commands


@pytest.fixture
def workspace(tmp_path: Path) -> Callable[..., Path]:
    """Build workspace definitions without initializing any Coban state."""
    root = tmp_path / "workspace"
    root.mkdir()
    (root / "agents").mkdir()
    write_agent(root, "reviewer", "Review changes.", role="reviewer")

    def configure(**fields: object) -> Path:
        (root / "coban.yaml").write_text(yaml.safe_dump({"name": "example", **fields}))
        return root

    return configure


def test_machine_checks_and_entry_points(machine: Commands, tmp_path: Path) -> None:
    result = CliRunner().invoke(app, ["doctor", "--json"])
    assert result.exit_code == 1, result.output
    report = json.loads(result.output)
    assert set(report) == {"ok", "warn", "fail"}
    assert report == json.loads(mcp_server.handlers["doctor"]())
    assert {check["name"] for check in report["ok"]} >= {"tmux", "git", "uv", "claude", "claude.auth", "platform"}
    assert any("tmux 3.4" in check["message"] for check in report["ok"])
    assert {check["name"] for check in report["fail"]} == {"git.user.name", "git.user.email"}
    assert "private@example.test" not in result.output
    git(tmp_path, "config", "--global", "user.name", "Example")
    git(tmp_path, "config", "--global", "user.email", "example@example.test")
    result = CliRunner().invoke(app, ["doctor"])
    assert result.exit_code == 0, result.output
    assert "OK" in result.output and "WARN" in result.output and "FAIL" in result.output


@pytest.mark.parametrize("command", ["tmux", "git", "uv", "claude"])
def test_missing_command_has_one_fix(machine: Commands, command: str) -> None:
    for key in list(machine):
        if key[0] == command:
            del machine[key]
    check = next(check for check in DoctorService.check().fail if check.name == command)
    assert check.fix and "\n" not in check.fix


def test_platform_checks_are_scoped(
    machine: Commands, workspace: Callable[..., Path], monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = workspace(profiles={"claude": {"runtime": "claude"}, "codex": {"runtime": "shell"}})
    monkeypatch.setattr("platform.release", lambda: "6.6.1-microsoft-standard-WSL2")
    report = DoctorService.check(root)
    assert "WSL2" in next(check.message for check in report.ok if check.name == "platform")
    assert {"sandbox.bwrap", "sandbox.socat"} <= {check.name for check in report.fail}

    monkeypatch.setattr("platform.system", lambda: "Darwin")
    report = DoctorService.check(root)
    assert not any(check.name.startswith("sandbox.") for check in report.fail)
    assert "macOS" in next(check.message for check in report.warn if check.name == "platform")


@pytest.mark.parametrize(("workspace_path", "checkout", "status"), [
    ("/home/dev/workspace", "/home/dev/project", "ok"),
    ("/home/dev/workspace", "/mnt/shared/project", "ok"),
    ("/mnt/c/workspace", "/home/dev/project", "warn"),
    ("/home/dev/workspace", "/mnt/c/project", "warn"),
])
def test_wsl2_checks_workspace_and_checkout_mounts(
    machine: Commands, workspace: Callable[..., Path], monkeypatch: pytest.MonkeyPatch,
    workspace_path: str, checkout: str, status: str,
) -> None:
    root = workspace(projects=[{"name": "project", "path": checkout}])
    ws = Workspace(root)
    _ = ws.config
    ws.root = Path(workspace_path)
    monkeypatch.setattr(Workspace, "find", lambda start: ws)
    monkeypatch.setattr("platform.release", lambda: "6.6.1-microsoft-standard-WSL2")

    report = DoctorService.check(root)
    result = next(check for check in getattr(report, status) if check.name == "platform")
    assert "WSL2" in result.message
    if status == "warn":
        assert (workspace_path if workspace_path.startswith("/mnt") else checkout) in result.message


def test_workspace_config_and_agent_errors(machine: Commands, workspace: Callable[..., Path]) -> None:
    root = workspace()
    (root / "agents/reviewer.md").unlink()
    (root / "agents/worker.md").write_text("---\nrole: worker\nskills: [missing]\n---\n")
    report = DoctorService.check(root)
    fixes = {check.name: check.fix for check in report.fail}
    assert "workspace.agents" in fixes
    assert (fixes["workspace.reviewer"] or "").endswith("coban agent add reviewer --role reviewer")
    assert any("missing" in check.message for check in report.fail if check.name == "workspace.agents")
    assert not (root / ".coban").exists()

    (root / "coban.yaml").write_text("profiles: [\n")
    report = DoctorService.check(root)
    assert any(check.name == "workspace.config" and "coban.yaml" in (check.fix or "") for check in report.fail)
    assert not (root / ".coban").exists()


def test_bad_workspace_override(machine: Commands, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("COBAN_WORKSPACE", str(tmp_path / "missing"))
    assert any(check.name == "workspace.config" for check in DoctorService.check().fail)


def test_git_checkout_and_trust(
    machine: Commands, workspace: Callable[..., Path], project_repo: Path, tmp_path: Path,
) -> None:
    bare = tmp_path / "bare"
    bare.mkdir()
    git(bare, "init", "--bare", "-q")
    nested = project_repo / "docs"
    root = workspace(
        profiles={"claude": {"runtime": "claude"}, "codex": {"runtime": "codex"}},
        projects=[{"name": name, "path": str(path)} for name, path in (
            ("working", project_repo), ("nested", nested), ("bare", bare), ("missing", tmp_path / "missing")
        )],
    )
    machine["codex", "--version"] = (0, "codex-cli 0.174.0")
    machine["codex", "login", "status"] = (0, "Logged in")
    git(project_repo, "config", "user.name", "Local name")
    git(project_repo, "config", "user.email", "local@example.test")
    report = DoctorService.check(root)
    assert {"project.nested", "project.bare", "project.missing"} <= {check.name for check in report.fail}
    assert {"project.working", "git.user.name", "git.user.email"} <= {check.name for check in report.ok}
    assert {"project.working.trust.claude", "project.working.trust.codex"} <= {check.name for check in report.warn}

    (tmp_path / "home/.claude.json").write_text(
        json.dumps({"projects": {str(project_repo): {"hasTrustDialogAccepted": True}}}),
    )
    codex = tmp_path / "home/.codex"
    codex.mkdir()
    (codex / "config.toml").write_text(f'[projects."{project_repo}"]\ntrust_level = "trusted"\n')
    report = DoctorService.check(root)
    assert {"project.working.trust.claude", "project.working.trust.codex"} <= {check.name for check in report.ok}
    rules = codex / "rules/default.rules"
    assert not rules.exists()
    assert any(check.name == "codex.setup" for check in report.warn)

    git(project_repo, "config", "core.bare", "true")
    broken = next(check for check in DoctorService.check(root).fail if check.name == "project.working")
    assert "core.bare true" in broken.message
    assert "core.bare false" in (broken.fix or "")
    assert git(project_repo, "config", "--get", "core.bare") == "true"
    assert not (root / ".coban").exists()


def test_configured_runtimes_check_login_and_setup(
    machine: Commands, workspace: Callable[..., Path], monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    root = workspace(profiles={
        "claude": {"runtime": "shell"}, "codex": {"runtime": "agy"}, "extra": {"runtime": "qwen"},
    })
    machine.update({
        ("agy", "--version"): (0, "1.5.27"),
        ("agy", "login", "--status"): (1, "No cached credentials"),
        ("unshare", "--user", "--map-root-user", "--mount", "--pid", "--fork", "--net", "true"): (0, ""),
        ("qwen", "--version"): (0, "0.30.3"),
        ("bwrap", "--ro-bind", "/", "/", "--unshare-pid", "--", "/bin/true"): (0, ""),
    })
    config = tmp_path / "home/.gemini/config/mcp_config.json"
    config.parent.mkdir(parents=True)
    config.write_text('{"mcpServers": {"example": {}}}')
    report = DoctorService.check(root)
    assert {"agy", "qwen", "sandbox.bwrap", "sandbox.unshare"} <= {check.name for check in report.ok}
    assert {"agy.auth", "agy.setup"} <= {check.name for check in report.fail}
    assert "qwen.auth" in {check.name for check in report.warn}
    assert not any(check.name == "codex" for check in report.ok + report.fail)

    monkeypatch.setenv("GEMINI_API_KEY", "test-secret")
    monkeypatch.setenv("OPENAI_API_KEY", "test-secret")
    config.write_text('{"mcpServers": {}}')
    assert {"agy.auth", "agy.setup", "qwen.auth"} <= {check.name for check in DoctorService.check(root).ok}

    plugins = config.parent / "plugins"
    plugins.mkdir()
    (plugins / "example").mkdir()
    fix = next(check.fix for check in DoctorService.check(root).fail if check.name == "agy.setup")
    assert fix and str(plugins) in fix and plugins.exists()


def test_optional_runtime_versions_and_login_repair(machine: Commands, workspace: Callable[..., Path]) -> None:
    root = workspace(profiles={"claude": {"runtime": "shell"}, "codex": {"runtime": "agy"},
                               "optional": {"runtime": "qwen"}})
    machine["claude", "auth", "status"] = (1, '{"loggedIn": false}')
    machine["agy", "--version"] = (0, "1.5.26")
    machine["qwen", "--version"] = (0, "0.29.1")
    failed = {check.name: check for check in DoctorService.check(root).fail}
    assert "1.5.27" in failed["agy"].message
    assert "0.30.3" in failed["qwen"].message
    assert failed["claude.auth"].fix == "claude auth login"


def test_unsupported_login_probe_warns_and_known_signout_fails(
    machine: Commands, workspace: Callable[..., Path],
) -> None:
    root = workspace(profiles={"claude": {"runtime": "agy"}, "codex": {"runtime": "codex"}})
    machine.update({
        ("agy", "--version"): (0, "1.5.27"),
        ("agy", "login", "--status"): (1, "error: unexpected argument '--status'"),
        ("codex", "--version"): (0, "codex-cli 0.174.0"),
        ("codex", "login", "status"): (1, "Not logged in"),
    })
    report = DoctorService.check(root)
    assert any(check.name == "agy.auth" for check in report.warn)
    assert next(check.fix for check in report.fail if check.name == "codex.auth") == "codex login"


@pytest.mark.parametrize("key", ["OPENAI_API_KEY", "CODEX_API_KEY"])
def test_codex_api_key_does_not_replace_login_status(
    machine: Commands, workspace: Callable[..., Path], monkeypatch: pytest.MonkeyPatch, key: str,
) -> None:
    root = workspace(profiles={"codex": {"runtime": "codex"}})
    monkeypatch.setenv(key, "test-secret")
    machine["codex", "--version"] = (0, "codex-cli 0.174.0")
    machine["codex", "login", "status"] = (1, "Not logged in")
    warning = next(check for check in DoctorService.check(root).warn if check.name == "codex.auth")
    assert "API key" in warning.message
    assert warning.fix == "codex login"

    machine["codex", "login", "status"] = (0, "Logged in")
    assert any(check.name == "codex.auth" for check in DoctorService.check(root).ok)


def test_qwen_and_agy_folder_trust(
    machine: Commands, workspace: Callable[..., Path], project_repo: Path, tmp_path: Path,
) -> None:
    root = workspace(
        profiles={"claude": {"runtime": "qwen"}, "codex": {"runtime": "agy"}},
        projects=[{"name": "example", "path": str(project_repo)}],
    )
    qwen = tmp_path / "home/.qwen"
    qwen.mkdir()
    (qwen / "settings.json").write_text('{"security": {"folderTrust": {"enabled": true}}}')
    agy = tmp_path / "home/.gemini/antigravity-cli"
    agy.mkdir(parents=True)
    (agy / "settings.json").write_text(json.dumps({"trustedWorkspaces": [str(project_repo)]}))
    report = DoctorService.check(root)
    assert any(check.name == "project.example.trust.qwen" for check in report.warn)
    assert any(check.name == "project.example.trust.agy" for check in report.ok)

    (qwen / "trustedFolders.json").write_text(json.dumps({str(project_repo.parent): "TRUST_PARENT"}))
    assert any(check.name == "project.example.trust.qwen" for check in DoctorService.check(root).ok)
