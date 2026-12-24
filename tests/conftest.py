"""Shared fixtures for isolated Coban workspaces and integration tests."""

import os
import socket
import subprocess
import time
import uuid
from collections.abc import Iterator
from pathlib import Path

import pytest

from coban import cli, gitops
from coban.core.context import Ctx
from coban.workspace import init_workspace


@pytest.fixture(scope="session")
def requires_loopback() -> None:
    """Skip HTTP integration tests when the environment forbids listening locally."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
            listener.bind(("127.0.0.1", 0))
            listener.listen()
    except PermissionError as exc:
        pytest.skip(f"Loopback TCP sockets are blocked: {exc.strerror}")


@pytest.fixture(autouse=True)
def isolated_env(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
    tmp_path_factory: pytest.TempPathFactory,
) -> Iterator[None]:
    """Keep tests independent of the live flock, user configuration and terminal."""
    uses_host_tools = "host_temp_file" in request.fixturenames
    if uses_host_tools and not Path("/tmp").is_dir():
        pytest.skip("Nested runtime sandbox tests need the host /tmp directory")
    home = tmp_path_factory.mktemp("home")
    # Keep commit identity available while allowing tests to configure user.name and user.email explicitly.
    for k, v in {
        "GIT_AUTHOR_NAME": "Test", "GIT_AUTHOR_EMAIL": "t@example.com",
        "GIT_COMMITTER_NAME": "Test", "GIT_COMMITTER_EMAIL": "t@example.com",
        "GIT_CONFIG_NOSYSTEM": "1",
        "XDG_CONFIG_HOME": str(home / ".config"),
        "CLAUDE_CONFIG_DIR": str(tmp_path / "claude-config"),
        "CODEX_HOME": str(tmp_path / "codex-home"),
        "COLUMNS": "240",
        "TERM": "xterm",
    }.items():
        monkeypatch.setenv(k, v)
    git_config = home / ".gitconfig"
    git_config.write_text("[init]\n\tdefaultBranch = main\n")
    if uses_host_tools:
        # Runtime sandbox probes discover installed tools relative to the host home.
        monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(git_config))
    else:
        monkeypatch.setenv("HOME", str(home))
        monkeypatch.delenv("GIT_CONFIG_GLOBAL", raising=False)
    # Let the CLI consoles read the fixture's COLUMNS even if Rich cached a width during import.
    monkeypatch.setattr(cli.console, "_width", None)
    monkeypatch.setattr(cli.err, "_width", None)
    if any((parent / ".git").exists() for parent in tmp_path.parents):
        # A sheep's TMPDIR lives under its checkout. Stop discovery at pytest's temp root.
        ceiling = str(tmp_path.parent)
        git_env = gitops._git_env

        def isolated_git_env() -> dict[str, str]:
            return {**git_env(), "GIT_CEILING_DIRECTORIES": ceiling}

        monkeypatch.setattr(gitops, "_git_env", isolated_git_env)
        monkeypatch.setenv("GIT_CEILING_DIRECTORIES", ceiling)
    for name in ("COBAN_OUTBOX", "COBAN_RUN", "COBAN_TASK", "COBAN_WORKSPACE"):
        monkeypatch.delenv(name, raising=False)
    sock = f"coban-test-{uuid.uuid4().hex[:8]}"
    monkeypatch.setenv("COBAN_TMUX_SOCKET", sock)
    yield
    subprocess.run(["tmux", "-L", sock, "kill-server"], capture_output=True)


def git(cwd, *args):
    return subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True,
                          text=True).stdout.strip()


@pytest.fixture
def project_repo(tmp_path) -> Path:
    repo = tmp_path / "api"
    repo.mkdir()
    git(repo, "init", "-q", "-b", "main")
    (repo / "README.md").write_text("# api\n")
    (repo / "src").mkdir()
    (repo / "src" / "app.py").write_text("print('hi')\n")
    (repo / "docs").mkdir()
    (repo / "docs" / "guide.md").write_text("guide\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "init")
    return repo


def write_agent(ws_root: Path, name: str, script: str, role: str = "worker", owns=None,
                extra: str = ""):
    owns_line = f"owns: {owns!r}\n" if owns is not None else ""
    (ws_root / "agents" / f"{name}.md").write_text(
        f"---\nruntime: shell\nrole: {role}\n{owns_line}{extra}---\n{script}\n")


@pytest.fixture
def ctx(tmp_path: Path, project_repo: Path, monkeypatch: pytest.MonkeyPatch) -> Ctx:
    ws = init_workspace(tmp_path / "ws", name="test")
    monkeypatch.setenv("COBAN_WORKSPACE", str(ws.root))
    cfg = (ws.root / "coban.yaml").read_text()
    cfg = cfg.replace("projects_dir: ~/.coban/projects", f"projects_dir: {tmp_path / 'projects'}")
    cfg = cfg.replace("worktrees_dir: ~/.coban/worktrees", f"worktrees_dir: {tmp_path / 'wt'}")
    (ws.root / "coban.yaml").write_text(cfg)
    for f in (ws.root / "agents").glob("*.md"):
        f.unlink()
    write_agent(ws.root, "reviewer", 'coban review approve --notes "lgtm"\nsleep 600',
                role="reviewer")
    c = Ctx(ws)
    from coban.core.projects.service import ProjectService

    ProjectService.add(c, path=str(project_repo))
    return c


def set_config(ctx: Ctx, fn):
    ctx.ws.edit_config(fn)


def wait_for(fn, timeout=20.0, interval=0.2, what="condition"):
    end = time.time() + timeout
    last = None
    while time.time() < end:
        last = fn()
        if last:
            return last
        time.sleep(interval)
    raise AssertionError(f"timed out waiting for {what} (last: {last!r})")


@pytest.fixture(scope="session")
def has_tmux(tmp_path_factory: pytest.TempPathFactory) -> None:
    """Require tmux and permission to use its Unix domain sockets."""
    if subprocess.run(["which", "tmux"], capture_output=True).returncode != 0:
        pytest.skip("tmux not installed")
    probe_dir = tmp_path_factory.mktemp("tmux-probe")
    # Use a relative filename so a long worktree path fits in sockaddr_un.
    with pytest.MonkeyPatch.context() as monkeypatch:
        monkeypatch.chdir(probe_dir)
        try:
            with socket.socket(socket.AF_UNIX) as listener, socket.socket(socket.AF_UNIX) as client:
                listener.bind("probe.sock")
                listener.listen()
                client.connect("probe.sock")
        except PermissionError as exc:
            pytest.skip(f"tmux needs Unix domain sockets: {exc.strerror}")
        finally:
            (probe_dir / "probe.sock").unlink(missing_ok=True)
    os.environ.setdefault("TERM", "xterm")
