"""Exercise screenshot requests, worktree isolation and artifact handoff without Chromium."""

import json
import shutil
import subprocess
import sys
from collections.abc import Callable, Generator
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager
from pathlib import Path
from threading import Event
from types import ModuleType, SimpleNamespace
from typing import BinaryIO

import pytest
from typer.testing import CliRunner

from coban import mcp_server
from coban.cli import app
from coban.config import PreviewDef
from coban.core.context import Ctx
from coban.core.errors import UserInputError
from coban.core.outbox.models import OutboxResult
from coban.core.outbox.service import OutboxService
from coban.core.outbox.types import OutboxAction
from coban.core.review.service import ReviewService
from coban.core.sheep.service import SheepService
from coban.core.shot import browser, preview, service
from coban.core.shot.models import ShotOptions, parse_step
from coban.core.tasks.service import TaskService
from coban.store import Rec
from tests.conftest import write_agent
from tests.helpers import _approved_merge_task


@pytest.mark.parametrize("url", [
    "http://example.test/", "http://127.1/", "http://127.0.0.1@outside.test/",
    "http://owner@localhost/", "http://localhost:65536/", "http://localhost:0/", "file://remote/etc/passwd",
    "file:relative.html", "javascript:alert(1)", "http://localhost\\@outside.test/", "http://local\nhost/",
])
def test_shot_rejects_nonlocal_targets(url: str) -> None:
    with pytest.raises(UserInputError, match="shot URL"):
        ShotOptions.from_args(url, None, None, None, "shot", None)


@pytest.mark.parametrize(("step", "parsed"), [
    ('click "div > button"', ("click", "div > button")),
    ("fill '#text' '  hi there  '", ("fill", "#text", "  hi there  ")),
    ("fill '#text' ''", ("fill", "#text", "")),
    ("press Control+Enter", ("press", "Control+Enter")),
    ("wait 350", ("wait", "350")),
    ("wait '.preview .ready'", ("wait", ".preview .ready")),
])
def test_capture_steps_preserve_arguments(step: str, parsed: tuple[str, ...]) -> None:
    assert parse_step(step) == parsed


@pytest.mark.parametrize("step", ["eval alert(1)", "click", "press Enter again", 'wait "bad', "wait 5001"])
def test_shot_rejects_unsupported_steps(step: str) -> None:
    with pytest.raises(UserInputError, match="shot"):
        ShotOptions.from_args("http://localhost/", None, None, None, "shot", [step])


def test_outbox_capture_uses_registered_task_and_hands_off_artifacts(
    ctx: Ctx, project_repo: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    task = _approved_merge_task(ctx, project_repo)
    worktree = Path(task.worktree)
    TaskService.set_status(ctx.store, task.id, "running", force=True)
    TaskService.update_task(ctx.store, task.id, agent="dev")
    worker = SheepService.add_run(ctx.store, task.id, "dev", "worker", "codex", "worker-session")
    registration = OutboxService.register(ctx.store, worker.id)
    ctx.ws.edit_config(lambda config: config["projects"][0].update(
        preview={"command": "npm run gallery -- --port $PORT", "ready": "/health"},
    ))

    @contextmanager
    def start(state_dir: Path, task_id: int, wt: Path, preview: PreviewDef) -> Generator[int]:
        assert state_dir == ctx.ws.state_dir and task_id == task.id
        assert wt == worktree
        assert (preview.command, preview.ready) == ("npm run gallery -- --port $PORT", "/health")
        yield 49300

    def capture(
        options: ShotOptions, url: str, *, root: Path | None, storage: dict | None,
        save: Callable[[int, bytes], None],
    ) -> None:
        assert not ctx.store.db.in_transaction
        assert url == "http://127.0.0.1:49300/gallery?state=open"
        assert options.steps == ["click button"] and root is None and storage is None
        for width in options.widths:
            save(width, b"captured PNG")

    monkeypatch.setattr(browser, "require_browser", lambda: None)
    monkeypatch.setattr(browser, "capture", capture)
    monkeypatch.setattr(service, "running_preview", start)
    monkeypatch.setenv("COBAN_OUTBOX", str(registration.path))
    monkeypatch.chdir(worktree / "src")
    assert service.ShotService.infer_task(ctx, Path.cwd()) == task.id
    with pytest.raises(UserInputError, match="registered task worktree"):
        service.ShotService.infer_task(ctx, project_repo)
    with pytest.raises(UserInputError, match="invalid payload"):
        OutboxService.enqueue(registration.path, OutboxAction.SHOT, url="http://localhost/", command="echo override")
    result = CliRunner().invoke(app, [
        "shot", "http://127.0.0.1:1234/gallery?state=open",
        "--width", "390", "--width", "1280", "--step", "click button",
    ])
    assert result.exit_code == 0, result.output
    pending, = OutboxService.pending(ctx.store, registration)
    request_id = pending.request.id
    OutboxService.drain(ctx)
    receipt = OutboxResult.model_validate_json((registration.path / ".results" / f"{request_id}.json").read_bytes())
    assert receipt.accepted, receipt.message
    shots = json.loads(mcp_server.get_task(f"T-{task.id}"))["shots"]
    assert {Path(path).name for path in shots} == {f"shot-{width}-{request_id}.png" for width in (390, 1280)}
    for path in map(Path, shots):
        local = worktree / ".coban-task/scratch/shots" / path.name
        assert str(local) in receipt.message
        assert local.read_bytes() == path.read_bytes() == b"captured PNG"

    OutboxService.enqueue(registration.path, OutboxAction.TASK_DONE, summary="Implemented the preview state.")
    OutboxService.drain(ctx)
    assert all(path in TaskService.task(ctx.store, task.id).summary for path in shots)

    write_agent(ctx.ws.root, "dev", "true")
    captured: list[str] = []

    def launch(c: Ctx, task: Rec, agent: str, role: str, text: str) -> Rec:
        run = SheepService.add_run(c.store, task.id, agent, role, "shell", "reviewer-session")
        (c.ws.runtime_dir / run.name).mkdir()
        SheepService._spec(c, run, task, text, False, False, False)
        captured.append((worktree / f".coban-task/runs/{run.id}/prompt.md").read_text())
        return run

    monkeypatch.setattr(SheepService, "start", launch)
    ReviewService.start_review(ctx, TaskService.task(ctx.store, task.id))
    prompt, = captured
    assert "For UI changes, open the screenshots" in prompt
    assert all(f"/references/shots/{Path(path).name}" in prompt for path in shots)


def test_mcp_file_capture_rejects_escapes_and_reports_paths(
    ctx: Ctx, project_repo: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    task = _approved_merge_task(ctx, project_repo)
    worktree = Path(task.worktree)
    html = worktree / "gallery state.html"
    html.write_text("<button>Open</button>")
    escape = worktree / "escape.html"
    escape.symlink_to(project_repo / "README.md")
    monkeypatch.setattr(browser, "require_browser", lambda: None)

    def capture(
        options: ShotOptions, url: str, *, root: Path | None, storage: dict | None,
        save: Callable[[int, bytes], None],
    ) -> None:
        assert root == worktree and url == "http://127.0.0.1/gallery%20state.html"
        save(options.widths[0], b"captured PNG")

    monkeypatch.setattr(browser, "capture", capture)
    for path in (escape, project_repo / "README.md"):
        with pytest.raises(mcp_server.ToolError, match="regular file in this task"):
            mcp_server.shot(f"T-{task.id}", path.as_uri())
    shot, = json.loads(mcp_server.shot(f"T-{task.id}", html.as_uri(), name="gallery"))
    assert Path(shot).parent == ctx.ws.root / f"scratch/sheep/T-{task.id}/shots"
    assert json.loads(mcp_server.get_task(f"T-{task.id}"))["shots"] == [shot]


def test_preview_is_reused_and_stopped_after_the_last_capture(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    config = PreviewDef(command="local-preview")
    owner_ready, borrower_ready, release_borrower, stopped = (Event() for _ in range(4))

    def launch(processes: ExitStack, worktree: Path, configured: PreviewDef, log: Path) -> int:
        assert worktree == tmp_path and configured == config
        assert not owner_ready.is_set()
        processes.callback(stopped.set)
        return 49000

    def owner() -> None:
        with preview.running_preview(tmp_path, 1, tmp_path, config) as port:
            assert port == 49000
            owner_ready.set()
            assert borrower_ready.wait(timeout=3)

    def borrower() -> None:
        assert owner_ready.wait(timeout=3)
        with preview.running_preview(tmp_path, 1, tmp_path, config) as port:
            assert port == 49000
            borrower_ready.set()
            assert release_borrower.wait(timeout=3)
            assert not stopped.is_set()

    monkeypatch.setattr(preview, "_launch_preview", launch)
    with ThreadPoolExecutor(max_workers=2) as executor:
        first, second = executor.submit(owner), executor.submit(borrower)
        try:
            assert borrower_ready.wait(timeout=3)
            assert not stopped.wait(timeout=0.15)
        finally:
            release_borrower.set()
        first.result(timeout=3)
        second.result(timeout=3)
    assert stopped.is_set()


@pytest.mark.parametrize("timed_out", [False, True])
def test_preview_failure_includes_stdout_and_stderr(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, timed_out: bool,
) -> None:
    @contextmanager
    def relay(endpoint: Path) -> Generator[int]:
        yield 49000

    def start(args: list[str], *, stdout: BinaryIO | int, stderr: int, **kwargs: object) -> SimpleNamespace:
        if not isinstance(stdout, int):
            stdout.write(b"Earlier build output\n" + b"x" * 8192 + b"\n")
            stdout.write(b"Building gallery\n")
            if stderr == subprocess.STDOUT:
                stdout.write(b"Build failed\x07\n")
        return SimpleNamespace(poll=lambda: 1)

    monkeypatch.setattr(preview, "_relay", relay)
    monkeypatch.setattr(preview, "_TEMP_ROOT", str(tmp_path))
    monkeypatch.setattr(shutil, "which", lambda name: f"/usr/bin/{name}")
    log = tmp_path / "preview-1.log"
    with monkeypatch.context() as launch_patch:
        launch_patch.setattr(subprocess, "Popen", start)
        if timed_out:
            ticks = iter([0, 91])
            launch_patch.setattr(preview.time, "monotonic", lambda: next(ticks))
        with pytest.raises(UserInputError, match="Project preview (exited|did not become ready)") as error:
            with preview.running_preview(tmp_path, 1, tmp_path, PreviewDef(command="npm run build")):
                pytest.fail("The failed preview must not be used")
    message = str(error.value)
    assert str(log) in message
    assert "Building gallery\nBuild failed" in message
    assert "\x07" not in message
    assert "Earlier build output" not in message and len(message) < 4500
    assert log.read_text().startswith("Earlier build output\n")


def test_capture_failure_reports_first_browser_error_line(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    class BrowserError(Exception):
        pass

    def launch(**kwargs: object) -> None:
        raise BrowserError("BrowserType.launch: Missing host libraries.\nCall log:\n  extra details")

    executable = tmp_path / "chromium"
    executable.touch()

    @contextmanager
    def sync_playwright() -> Generator[SimpleNamespace]:
        yield SimpleNamespace(chromium=SimpleNamespace(executable_path=str(executable), launch=launch))

    api = ModuleType("playwright.sync_api")
    api.Error = BrowserError
    api.sync_playwright = sync_playwright
    monkeypatch.setitem(sys.modules, "playwright", ModuleType("playwright"))
    monkeypatch.setitem(sys.modules, "playwright.sync_api", api)
    monkeypatch.setattr(shutil, "which", lambda name: f"/usr/bin/{name}")
    url = "http://localhost/"
    with pytest.raises(UserInputError) as error:
        browser.capture(ShotOptions(url=url), url, root=None, storage=None, save=lambda width, image: None)
    assert str(error.value) == "Chromium capture failed. BrowserType.launch: Missing host libraries."


@pytest.mark.e2e
def test_host_preview_and_chromium_smoke(ctx: Ctx, project_repo: Path, requires_loopback: None) -> None:
    api = pytest.importorskip("playwright.sync_api")
    if not shutil.which("socat") or not shutil.which("bwrap") or not Path("/usr/bin/python3").is_file():
        pytest.skip("Host preview smoke test requires bubblewrap, socat and system Python")
    probe = subprocess.run(["bwrap", "--unshare-all", "--ro-bind", "/", "/", "--", "/bin/true"], capture_output=True)
    if probe.returncode:
        pytest.skip("Host does not support bubblewrap private namespaces")
    with api.sync_playwright() as playwright:
        if not Path(playwright.chromium.executable_path).is_file():
            pytest.skip("Run playwright install chromium on the host to enable this test")

    task = _approved_merge_task(ctx, project_repo)
    Path(task.worktree, "index.html").write_text("<button onclick='this.textContent=\"Opened\"'>Open</button>")
    ctx.ws.edit_config(lambda config: config["projects"][0].update(preview={
        "command": (
            "/usr/bin/python3 -c 'import os, pwd; from http.server import HTTPServer, SimpleHTTPRequestHandler; "
            'pwd.getpwuid(os.getuid()); HTTPServer(("localhost", int(os.environ["PORT"])), '
            "SimpleHTTPRequestHandler).serve_forever()'"
        ),
    }))
    options = ShotOptions.from_args("http://127.0.0.1/", [390], "button", None, "gallery", ["click button"])
    path, = service.ShotService.capture(ctx, task.id, options)
    assert Path(path).read_bytes().startswith(b"\x89PNG\r\n\x1a\n")
