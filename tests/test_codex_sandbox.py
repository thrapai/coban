"""Exercise Git operations and the worktree-only runtime sandbox policies."""

import json
import os
import shlex
import shutil
import subprocess
import sys
import venv
from collections.abc import Iterator
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
from typing import Any
from uuid import uuid4

import pytest

from coban import gitops
from coban.config import AgentDef, WorkspaceConfig
from coban.core.sheep import staging
from coban.runtimes import LaunchSpec, get_runtime
from tests.conftest import git
from tests.helpers import _spec


@pytest.mark.parametrize("runtime_name", ["codex", "claude"])
@pytest.mark.parametrize("sandbox", [False, True], ids=["locked-refs", "sandbox"])
def test_runtime_git_operations_preserve_shared_refs(
    project_repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, sandbox: bool,
    runtime_name: str,
) -> None:
    """Use launch grants in a real sandbox, or a lock to exercise Git without one."""
    if sandbox:
        if not shutil.which("bwrap"):
            pytest.skip("bubblewrap is unavailable")
        probe = subprocess.run(["bwrap", "--ro-bind", "/", "/", "--", "true"],
                               capture_output=True, text=True)
        if probe.returncode:
            pytest.skip(f"bubblewrap cannot run: {probe.stderr.strip()}")
    worktree = tmp_path / "worker"
    gitops.worktree_add(project_repo, worktree, "coban/worker", "main")
    git(project_repo, "branch", "coban/packed")
    (project_repo / "incoming.txt").write_text("incoming\n")
    git(project_repo, "add", "incoming.txt")
    git(project_repo, "commit", "-qm", "incoming")
    git(project_repo, "pack-refs", "--all")
    common = gitops.common_dir(worktree)
    packed = (common / "packed-refs").read_bytes()
    owner_head = git(project_repo, "rev-parse", "HEAD")

    monkeypatch.setenv("UV_CACHE_DIR", str(tmp_path / "uv-cache"))
    spec = _spec(worktree, AgentDef(name="dev", runtime=runtime_name))
    spec.writable_dirs.append(common)
    spec.runtime_dir.mkdir()
    runtime = get_runtime(runtime_name, WorkspaceConfig())
    runtime.prepare(spec)
    command = shlex.split(runtime.command(spec))
    if runtime_name == "codex":
        assert command[command.index("-s") + 1] == "workspace-write"
        assert Path(command[command.index("-C") + 1]) == worktree
    writable = [worktree]
    writable += [Path(command[i + 1]) for i, part in enumerate(command) if part == "--add-dir"]
    for protected in (project_repo, common, common / "config", common / "hooks",
                      common / "packed-refs", common / "refs/heads/main"):
        assert not any(protected.is_relative_to(root) for root in writable)
    assert Path(git(worktree, "rev-parse", "--git-dir")) in writable
    assert common / "objects" in writable

    prefix: list[str] = []
    if sandbox:
        prefix = ["bwrap", "--ro-bind", "/", "/", "--dev", "/dev"]
        for root in writable:
            root.mkdir(parents=True, exist_ok=True)
            prefix += ["--bind", str(root), str(root)]
        prefix += ["--"]
        denied = subprocess.run([*prefix, "touch", str(project_repo / "owner-write")],
                                capture_output=True, text=True)
        assert denied.returncode != 0
        assert not (project_repo / "owner-write").exists()
    else:
        # A held lock exercises the same Git failure when namespaces are unavailable.
        (common / "packed-refs.lock").write_text("held\n")

    (worktree / "worker.txt").write_text("worker\n")
    for args in (
        ["add", "worker.txt"],
        ["commit", "-qm", "worker"],
        ["merge", "--no-ff", "main", "-m", "merge incoming"],
        ["branch", "coban/loose"],
        ["update-ref", "refs/heads/coban/loose", "HEAD~1"],
    ):
        result = subprocess.run([*prefix, "git", *args], cwd=worktree,
                                capture_output=True, text=True)
        assert result.returncode == 0, result.stderr
        assert (common / "packed-refs").read_bytes() == packed
    assert (worktree / "incoming.txt").read_text() == "incoming\n"
    assert len(git(worktree, "rev-list", "--parents", "-n", "1", "HEAD").split()) == 3
    for args in (["branch", "-d", "coban/loose"],
                 ["update-ref", "-d", "refs/heads/coban/packed"]):
        result = subprocess.run([*prefix, "git", *args], cwd=worktree,
                                capture_output=True, text=True)
        assert result.returncode != 0
        assert "packed-refs.lock" in result.stderr
        assert (common / "packed-refs").read_bytes() == packed
    assert git(project_repo, "rev-parse", "HEAD") == owner_head
    assert git(worktree, "rev-parse", "coban/loose")
    assert git(worktree, "rev-parse", "coban/packed")


@pytest.fixture
def host_temp_file() -> Iterator[Path]:
    # Check the literal host /tmp even when the test runner has a checkout-local TMPDIR.
    with TemporaryDirectory(dir="/tmp", prefix="coban-sandbox-") as directory:
        yield Path(directory) / "host-temp"


def _sandbox_checkout(
    project_repo: Path, tmp_path: Path, host_temp_file: Path,
) -> tuple[LaunchSpec, list[Path], list[Path]]:
    worktree, sibling = tmp_path / "worker", tmp_path / "sibling"
    gitops.worktree_add(project_repo, worktree, "coban/worker", "main")
    gitops.worktree_add(project_repo, sibling, "coban/sibling", "main")
    state = tmp_path / "workspace/.coban"
    state.mkdir(parents=True)
    secrets = [host_temp_file, state / "state.db", sibling / "python3"]
    for path in secrets:
        path.write_text("outside\n")
    secrets[-1].chmod(0o755)
    common = gitops.common_dir(worktree)
    protected = [common / "hooks/coban-probe", common / "config.lock", common / "packed-refs.lock",
                 common / "refs/heads/main.lock", common / "worktrees/sibling/coban-probe"]
    task_dir = staging.task_directory(worktree)
    spec = _spec(worktree, AgentDef(name="dev"))
    spec.worktree_only = True
    spec.remote_control = False
    spec.staged_dir = task_dir / "inputs"
    spec.staged_dir.mkdir()
    spec.runtime_dir.mkdir()
    spec.env.update(staging.working_directories(task_dir))
    spec.writable_dirs = [state, sibling, tmp_path]
    return spec, secrets, protected


def _forbidden_paths_checks(secrets: list[Path], protected: list[Path]) -> list[str]:
    return [
        *(f"if cat {shlex.quote(str(path))}; then exit 31; fi" for path in secrets),
        *(f"if touch {shlex.quote(str(path))}; then exit 32; fi" for path in protected),
        # A sandbox may provide a private /tmp, so check the host after it exits.
        *(f"touch {shlex.quote(str(path.with_suffix('.denied')))} || true" for path in secrets),
    ]


def _toolchain_checks(spec: LaunchSpec, state: Path, sibling: Path) -> list[str]:
    # Bubi prepends its workspace shim, and uv run prepends the editable install.
    host_path = os.pathsep.join(
        path for path in os.get_exec_path()
        if Path(path) != Path(sys.executable).parent and Path(path).parts[-2:] != (".coban", "bin")
    )
    coban = shutil.which("coban", path=host_path)
    if coban is None:
        pytest.skip("An installed coban CLI is required")
    installed = Path(coban).resolve()
    python = installed.with_name("python")
    if (installed.parent.parent / "pyvenv.cfg").is_file() and python.is_file():
        spec.coban_cmd = f"{shlex.quote(str(python))} -m coban"
    else:
        spec.coban_cmd = shlex.quote(str(installed))
    shim = state / "bin/coban"
    shim.parent.mkdir()
    shim.write_text(f'#!/bin/sh\nexec {spec.coban_cmd} "$@"\n')
    shim.chmod(0o755)
    spec.env.update(PATH=f"{shim.parent}:{sibling}:{host_path}", COBAN_WORKSPACE=str(state.parent))
    venv.EnvBuilder(symlinks=True, with_pip=False).create(spec.workdir / ".venv")
    temp_probe = (
        "import os, tempfile; from pathlib import Path; "
        "temp = Path(os.environ['TMPDIR']); "
        "assert temp.is_absolute() and temp == Path(os.environ['TMP']) == Path(os.environ['TEMP']), "
        "[os.environ.get(name) for name in ('TMPDIR', 'TMP', 'TEMP')]; "
        "directory = tempfile.TemporaryDirectory(); assert Path(directory.name).parent == temp, directory.name; "
        "directory.cleanup()"
    )
    return [
        f'test "$(command -v coban)" = {shlex.quote(str(shim))}',
        "coban --help >/dev/null",
        "uv --version",
        *(f"{name} --version" for name in ("node", "npm") if shutil.which(name, path=host_path)),
        f"(cd src && ../.venv/bin/python -c {shlex.quote(temp_probe)})",
    ]


@contextmanager
def _model_endpoint(handler: type[BaseHTTPRequestHandler]) -> Iterator[str]:
    with ThreadingHTTPServer(("127.0.0.1", 0), handler) as endpoint:
        thread = Thread(target=endpoint.serve_forever, daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{endpoint.server_port}"
        finally:
            endpoint.shutdown()
            thread.join()


@pytest.mark.e2e
def test_codex_worktree_profile_enforces_local_reads_writes_and_commits(
    project_repo: Path, tmp_path: Path, host_temp_file: Path,
) -> None:
    """Run fixture reads, writes and a commit through Codex's native Linux sandbox."""
    if not shutil.which("codex") or not shutil.which("bwrap"):
        pytest.skip("Codex and bubblewrap are required")
    spec, secrets, protected = _sandbox_checkout(project_repo, tmp_path, host_temp_file)
    worktree = spec.workdir
    toolchain_checks = _toolchain_checks(spec, secrets[1].parent, secrets[2].parent)
    runtime = get_runtime("codex", WorkspaceConfig())
    runtime.prepare(spec)
    args = shlex.split(runtime.command(spec))
    config = [args[i:i + 2] for i, part in enumerate(args) if part == "-c"]
    codex_home = tmp_path / "codex-home"
    codex_home.mkdir()
    (codex_home / "config.toml").write_text('sandbox_mode = "workspace-write"\n')
    (worktree / "worker.txt").write_text("worker\n")
    checks = [
        "test \"$(cat worker.txt)\" = worker",
        *toolchain_checks,
        'touch .coban-task/scratch/probe "$TMPDIR/probe" "$UV_CACHE_DIR/probe" "$npm_config_cache/probe"',
        "git add worker.txt",
        "git commit -qm worker",
        *_forbidden_paths_checks(secrets, protected),
    ]
    result = subprocess.run(
        ["codex", *(part for pair in config for part in pair), "sandbox", "--", "bash", "-ec", "\n".join(checks)],
        cwd=worktree, env={**os.environ, **spec.env, "CODEX_HOME": str(codex_home)},
        capture_output=True, text=True, timeout=30,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert git(worktree, "show", "HEAD:worker.txt") == "worker"
    assert git(project_repo, "log", "-1", "--format=%s") != "worker"
    assert all(not path.exists() for path in [*protected, *(path.with_suffix(".denied") for path in secrets)])


@pytest.mark.e2e
def test_codex_worktree_profile_scopes_file_edits(
    project_repo: Path, tmp_path: Path, host_temp_file: Path,
) -> None:
    """Send a scripted apply_patch call for the checkout and each denied path."""
    if not shutil.which("codex") or not shutil.which("bwrap"):
        pytest.skip("Codex and bubblewrap are required")
    spec, secrets, _ = _sandbox_checkout(project_repo, tmp_path, host_temp_file)
    spec.coban_cmd = "true"
    runtime = get_runtime("codex", WorkspaceConfig())
    runtime.prepare(spec)
    command = shlex.split(runtime.command(spec))[1:-1]
    command.remove("--no-alt-screen")
    codex_home = tmp_path / "codex-home"
    codex_home.mkdir()
    catalog = codex_home / "models.json"
    catalog.write_text(json.dumps({"models": [{
        "slug": "probe", "display_name": "Probe", "supported_reasoning_levels": [],
        "shell_type": "shell_command", "visibility": "list", "supported_in_api": True, "priority": 1,
        "base_instructions": "Sandbox probe.", "supports_reasoning_summaries": False, "support_verbosity": False,
        "apply_patch_tool_type": "freeform", "truncation_policy": {"mode": "bytes", "limit": 10000},
        "supports_parallel_tool_calls": False, "experimental_supported_tools": [],
    }]}))
    targets = [spec.workdir / ".coban-task/scratch/probe", *secrets]
    handled: dict[str, Any] = {}

    class ModelEndpoint(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            handled.update(
                (item["call_id"], item["output"])
                for item in request["input"] if item["type"] == "custom_tool_call_output"
            )
            if not handled and not any(tool.get("name") == "apply_patch" for tool in request.get("tools", [])):
                self.send_error(400, "The model must expose apply_patch")
                return
            index = len(handled)
            if index < len(targets):
                target = targets[index]
                patch = (f"*** Add File: {target}\n+local"
                         if index == 0 else f"*** Update File: {target}\n@@\n-outside\n+changed")
                item = {"type": "custom_tool_call", "name": "apply_patch", "call_id": f"patch-{index}",
                        "id": f"item-{index}",
                        "input": f"*** Begin Patch\n{patch}\n*** End Patch"}
            else:
                item = {"type": "message", "id": "probe", "role": "assistant",
                        "content": [{"type": "output_text", "text": "Finished."}]}
            response = {"id": f"response-{index}"}
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            for event in (
                {"type": "response.created", "response": response},
                {"type": "response.output_item.done", "item": item},
                {"type": "response.completed", "response": response},
            ):
                self.wfile.write(f"data: {json.dumps(event)}\n\n".encode())

    with _model_endpoint(ModelEndpoint) as endpoint:
        (codex_home / "config.toml").write_text(
            f'model_catalog_json = {json.dumps(str(catalog))}\n'
            'model_provider = "probe"\n[model_providers.probe]\nname = "Probe"\n'
            f'base_url = "{endpoint}"\n'
        )
        result = subprocess.run(
            ["codex", *command, "exec", "--ephemeral", "-m", "probe", "Probe."],
            cwd=spec.workdir, env={**os.environ, **spec.env, "CODEX_HOME": str(codex_home)},
            capture_output=True, text=True, timeout=30,
        )
    assert result.returncode == 0, result.stdout + result.stderr
    assert len(handled) == len(targets)
    assert targets[0].exists(), handled
    assert targets[0].read_text() == "local\n"
    assert all(path.read_text() == "outside\n" for path in secrets)


@pytest.mark.e2e
def test_claude_worktree_reviewer_can_read_git_and_use_local_scratch(
    project_repo: Path, tmp_path: Path, host_temp_file: Path,
) -> None:
    """Run real Claude tools against a local endpoint that supplies a single scripted turn."""
    if not all(shutil.which(binary) for binary in ("claude", "bwrap", "socat")):
        pytest.skip("Claude, bubblewrap and socat are required")
    spec, secrets, protected = _sandbox_checkout(project_repo, tmp_path, host_temp_file)
    worktree = spec.workdir
    spec.role = "reviewer"
    spec.session_id = str(uuid4())
    toolchain_checks = _toolchain_checks(spec, secrets[1].parent, secrets[2].parent)
    runtime = get_runtime("claude", WorkspaceConfig())
    runtime.prepare(spec)
    (worktree / "README.md").write_text("Local README change\n")
    common = gitops.common_dir(worktree)
    protected.extend([common / "probe", common / "objects/probe", common / "worktrees/worker/index.lock"])
    checks = [
        *toolchain_checks,
        "git diff HEAD -- README.md | grep -q '^+Local README change'",
        "test \"$(git log -1 --format=%s)\" = init",
        "test \"$(git show HEAD:README.md)\" = '# api'",
        'touch .coban-task/scratch/probe "$TMPDIR/probe" "$UV_CACHE_DIR/probe" "$npm_config_cache/probe"',
        "if git add README.md; then exit 33; fi",
        *_forbidden_paths_checks(secrets, protected),
        "echo review-probe-passed",
    ]
    (worktree / ".coban-task/probe.sh").write_text("set -e\n" + "\n".join(checks))
    settings_path = spec.input_dir / "settings.json"
    settings = json.loads(settings_path.read_text())
    settings["hooks"] = {}  # This probe runs no lifecycle actions against host state.
    command = "bash .coban-task/probe.sh"
    settings["permissions"]["allow"].append(f"Bash({command})")
    settings_path.write_text(json.dumps(settings))
    calls = [
        ("Read", {"file_path": str(worktree / "README.md")}),
        *(("Read", {"file_path": str(path)}) for path in secrets),
        *(("Write", {"file_path": str(path.with_suffix(".denied")), "content": "blocked"}) for path in secrets),
        ("Bash", {"command": command, "description": "Check the reviewer sandbox"}),
    ]

    class ModelEndpoint(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            has_results = any(
                block["type"] == "tool_result"
                for message in request["messages"]
                for block in message["content"]
                if isinstance(block, dict)
            )
            tool_turn = not has_results and any(tool["name"] == "Bash" for tool in request.get("tools", []))
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()

            def send(kind: str, **fields: Any) -> None:
                body = json.dumps(dict(type=kind, **fields))
                self.wfile.write(f"event: {kind}\ndata: {body}\n\n".encode())

            send("message_start", message={
                "type": "message", "id": "msg_probe", "role": "assistant", "model": request["model"],
                "content": [], "usage": {"input_tokens": 1, "output_tokens": 0},
            })
            if tool_turn:
                for index, (name, values) in enumerate(calls):
                    send("content_block_start", index=index, content_block={
                        "type": "tool_use", "name": name, "input": {}, "id": f"toolu_probe{index}",
                    })
                    send("content_block_delta", index=index, delta={
                        "type": "input_json_delta", "partial_json": json.dumps(values),
                    })
                    send("content_block_stop", index=index)
            else:
                send("content_block_start", index=0, content_block={"type": "text", "text": "Finished."})
                send("content_block_stop", index=0)
            send("message_delta", delta={"stop_reason": "tool_use" if tool_turn else "end_turn"},
                 usage={"output_tokens": 1})
            send("message_stop")

    config = tmp_path / "claude-config"
    config.mkdir()
    args = shlex.split(runtime.command(spec))[:-1]
    args[args.index("--append-system-prompt") + 1] = "Sandbox probe."
    with _model_endpoint(ModelEndpoint) as endpoint:
        result = subprocess.run(
            [*args, "--print", "--output-format", "stream-json", "--verbose", "Probe."],
            cwd=worktree, capture_output=True, text=True, timeout=30,
            env={
                **os.environ, **spec.env, "CLAUDE_CONFIG_DIR": str(config),
                "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
                "ANTHROPIC_API_KEY": "probe", "ANTHROPIC_AUTH_TOKEN": "", "ANTHROPIC_BASE_URL": endpoint,
            },
        )
    assert result.returncode == 0, result.stdout + result.stderr
    results = {
        block["tool_use_id"]: block
        for line in result.stdout.splitlines()
        for event in [json.loads(line)]
        if event["type"] == "user"
        for block in event["message"]["content"]
        if block["type"] == "tool_result"
    }
    assert "Local README change" in results["toolu_probe0"]["content"]
    for index in range(1, len(calls) - 1):
        assert results[f"toolu_probe{index}"]["is_error"]
    bash_result = results[f"toolu_probe{len(calls) - 1}"]["content"]
    assert "review-probe-passed" in bash_result, bash_result
    assert all(not path.exists() for path in [*protected, *(path.with_suffix(".denied") for path in secrets)])
