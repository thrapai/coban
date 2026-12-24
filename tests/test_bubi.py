"""Tests for bubi."""

import json
import os
import sqlite3
import time
from dataclasses import asdict, replace
from pathlib import Path
from threading import Event, Thread
from typing import IO, Any

import pytest
from typer.testing import CliRunner

from coban.cli import app
from coban.core import bubi
from coban.core.bubi import Action, ActionKind, BubiService, OwnerPromptWait, Policy, Snapshot, decide
from coban.core.context import Ctx
from coban.core.dispatch.service import DispatchService
from coban.core.inbox.service import InboxService
from coban.core.outbox import files
from coban.core.outbox.models import OutboxRegistration, OutboxResult
from coban.core.outbox.service import OutboxService
from coban.core.outbox.types import OutboxAction
from coban.core.prompts.models import Match
from coban.core.prompts.service import PromptService
from coban.core.report.service import ReportService
from coban.core.review.service import ReviewService
from coban.core.sheep.service import SheepService
from coban.core.tasks.service import TaskService
from coban.runtimes import get_runtime
from coban.runtimes.base import LaunchSpec, PendingPrompt, TmuxRuntime
from coban.store import Rec
from tests.conftest import git, write_agent
from tests.helpers import _approved_merge_task, _prompt_screen


def _outbox_worker(ctx: Ctx, project_repo: Path, runtime: str = "codex") -> tuple[Rec, OutboxRegistration]:
    task = _approved_merge_task(ctx, project_repo)
    git(Path(task.worktree), "config", "core.excludesFile", str(ctx.ws.root / "git-excludes"))
    (ctx.ws.root / "git-excludes").write_text("/.coban-task/\n")
    TaskService.set_status(ctx.store, task.id, "running", force=True, agent="dev")
    run = SheepService.add_run(ctx.store, task.id, "dev", "worker", runtime, "session")
    SheepService.update_run(ctx.store, run.id, state="working", target="s:w")
    return SheepService.run(ctx.store, run.id), OutboxService.register(ctx.store, run.id)


def test_outbox_ask_and_answer_survive_bubi_restart(
    ctx: Ctx, project_repo: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    run, registration = _outbox_worker(ctx, project_repo)
    request_id = OutboxService.enqueue(registration.path, OutboxAction.ASK, question="Use the new endpoint?")
    with monkeypatch.context() as interrupted:
        def crash(*args: Any) -> None:
            raise KeyboardInterrupt

        interrupted.setattr(files, "publish", crash)
        with pytest.raises(KeyboardInterrupt):
            BubiService.run_pass(ctx)
    assert SheepService.run(ctx.store, run.id).state == "waiting_on_coban"
    assert not (registration.path / ".results" / f"{request_id}.json").exists()
    ctx.store.db.close()
    restarted = Ctx(ctx.ws)
    screen = ["› draft"]
    sent: list[str] = []

    def send(target_ctx: Ctx, target: Rec, text: str) -> None:
        assert target.id == run.id
        screen[0] = text
        sent.append(text)

    monkeypatch.setattr(SheepService, "is_alive", lambda *args: True)
    monkeypatch.setattr(SheepService, "screen", lambda *args: screen[0])
    monkeypatch.setattr(SheepService, "send", send)
    question, = InboxService.questions_for_run(restarted.store, run.id)
    assert "queued" in InboxService.reply(restarted, question.id, "Yes, use it.")
    assert not sent
    screen[0] = "›"
    BubiService.run_pass(restarted)
    assert len(sent) == 1 and "Yes, use it." in sent[0]
    question, = InboxService.questions_for_run(restarted.store, run.id)
    assert question.status == "delivered"
    result = OutboxResult.model_validate_json((registration.path / ".results" / f"{request_id}.json").read_bytes())
    assert result.accepted and f"Q-{question.id}" in result.message
    restarted.store.db.close()


@pytest.mark.parametrize("head_changed", [False, True])
def test_outbox_drains_submission_before_bubi_handles_a_dead_run(
    ctx: Ctx, project_repo: Path, monkeypatch: pytest.MonkeyPatch, head_changed: bool,
) -> None:
    run, registration = _outbox_worker(ctx, project_repo)
    run = SheepService.update_run(ctx.store, run.id, respawns=1)
    monkeypatch.setattr(SheepService, "is_alive", lambda *args: False)
    request_id = OutboxService.enqueue(registration.path, OutboxAction.TASK_DONE, summary="Endpoint done")
    if head_changed:
        git(registration.worktree, "commit", "--allow-empty", "-qm", "move head")
    BubiService.act(ctx, run, Action(ActionKind.FAIL), P)
    result = OutboxResult.model_validate_json(OutboxService.receipt(ctx.store, run.id, request_id) or "")
    assert result.accepted == (not head_changed)
    task = TaskService.task(ctx.store, run.task_id)
    if head_changed:
        assert task.status == "failed"
        assert any("HEAD changed since submission" in item.body for item in InboxService.inbox(ctx.store, kind="bark"))
    else:
        assert task.status == "in_review" and task.summary == "Endpoint done"


def test_worktree_review_retires_worker_after_draining_final_report(
    ctx: Ctx, project_repo: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    worker, registration = _outbox_worker(ctx, project_repo)
    write_agent(ctx.ws.root, "dev", "true", owns=["src/**"])
    (ctx.ws.root / "agents/reviewer.md").write_text("---\nruntime: claude\nrole: reviewer\n---\n")
    OutboxService.enqueue(registration.path, OutboxAction.TASK_DONE, summary="Endpoint done")
    final_report: list[str] = []

    def stop_runtime(self: TmuxRuntime, target: str) -> None:
        assert target == worker.target
        final_report.append(OutboxService.enqueue(
            registration.path, OutboxAction.MEMORY_ADD, text="Remember the handoff.", scope="shared",
        ))

    def start_runtime(self: TmuxRuntime, spec: LaunchSpec) -> str:
        assert spec.role == "reviewer" and spec.worktree_only
        assert SheepService.run(ctx.store, worker.id).state == "exited"
        request_id, = final_report
        assert OutboxResult.model_validate_json(
            OutboxService.receipt(ctx.store, worker.id, request_id) or "",
        ).accepted
        assert Path(spec.env["COBAN_OUTBOX"]) != registration.path
        return "s:reviewer"

    monkeypatch.setattr(TmuxRuntime, "stop", stop_runtime)
    monkeypatch.setattr(TmuxRuntime, "start", start_runtime)
    monkeypatch.setattr(SheepService, "is_alive", lambda *args: True)
    monkeypatch.setattr(SheepService, "screen", lambda *args: "")
    monkeypatch.setattr(bubi.tmux, "ensure_session", lambda *args: None)
    lines = BubiService.run_pass(ctx)

    reviewer, = SheepService.live_runs(ctx.store, worker.task_id)
    assert reviewer.target == "s:reviewer", lines
    active, = OutboxService.registrations(ctx.store)
    assert active.run_id == reviewer.id
    assert json.loads((active.path / ".claims.json").read_text())["role"] == "reviewer"


def test_outbox_submission_retries_unfinished_task_mirror(
    ctx: Ctx, project_repo: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    run, registration = _outbox_worker(ctx, project_repo)
    request_id = OutboxService.enqueue(registration.path, OutboxAction.TASK_DONE, summary="Endpoint done")
    mirror, = (ctx.ws.tasks_dir / "api").glob(f"T-{run.task_id}-*.md")
    with monkeypatch.context() as interrupted:
        def crash(*args: Any) -> None:
            raise KeyboardInterrupt

        interrupted.setattr(TaskService, "export", crash)
        with pytest.raises(KeyboardInterrupt):
            OutboxService.drain(ctx)
    assert TaskService.task(ctx.store, run.task_id).summary == "Endpoint done"
    assert "Endpoint done" not in mirror.read_text()
    ctx.store.db.close()
    restarted = Ctx(ctx.ws)
    try:
        OutboxService.drain(restarted)
        assert "Endpoint done" in mirror.read_text()
        result = OutboxResult.model_validate_json(OutboxService.receipt(restarted.store, run.id, request_id) or "")
        assert result.accepted
    finally:
        restarted.store.db.close()


@pytest.mark.parametrize("drain_fails_once", [False, True])
def test_outbox_poll_applies_within_two_seconds_during_watchdog_pass(
    ctx: Ctx, project_repo: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
    drain_fails_once: bool,
) -> None:
    run, registration = _outbox_worker(ctx, project_repo)
    entered_pass, stop_pass = Event(), Event()
    failed_drain = Event()
    drain = OutboxService.drain

    def drain_outboxes(poll_ctx: Ctx) -> None:
        if drain_fails_once and not failed_drain.is_set():
            failed_drain.set()
            raise sqlite3.OperationalError("database is locked")
        drain(poll_ctx)

    def long_pass(poll_ctx: Ctx) -> list[str]:
        entered_pass.set()
        stop_pass.wait(5)
        raise KeyboardInterrupt

    def run_watchdog() -> None:
        local = Ctx(ctx.ws, sync_markdown=False)
        try:
            BubiService.run_forever(local, echo=lambda _: None)
        except KeyboardInterrupt:
            pass
        finally:
            local.store.db.close()

    monkeypatch.setattr(BubiService, "run_pass", long_pass)
    monkeypatch.setattr(OutboxService, "drain", drain_outboxes)
    watchdog = Thread(target=run_watchdog)
    watchdog.start()
    try:
        assert entered_pass.wait(5)
        if drain_fails_once:
            assert failed_drain.wait(2)
        started = time.monotonic()
        request_id = OutboxService.enqueue(registration.path, OutboxAction.ASK, question="Can the watchdog hear me?")
        while time.monotonic() - started < 2:
            if OutboxService.receipt(ctx.store, run.id, request_id):
                break
            time.sleep(0.02)
        assert time.monotonic() - started < 2
        question, = InboxService.questions_for_run(ctx.store, run.id)
        assert question.body == "Can the watchdog hear me?"
        if drain_fails_once:
            assert "Outbox poll failed (OperationalError)" in caplog.messages
    finally:
        stop_pass.set()
        watchdog.join(timeout=5)
    assert not watchdog.is_alive()


def test_bubi_skips_cancelled_leftover_once_and_keeps_watching(
    ctx: Ctx, monkeypatch: pytest.MonkeyPatch,
) -> None:
    leftover = ctx.ws.worktrees_dir / "api" / "T-leftover"
    (leftover / "node_modules").mkdir(parents=True)
    task = TaskService.create(ctx, "api", "Cancelled")
    TaskService.set_status(ctx.store, task.id, "cancelled", force=True, worktree=str(leftover))
    healthy = TaskService.create(ctx, "api", "Still watching")
    run = SheepService.add_run(ctx.store, healthy.id, "dev", "worker", "shell", "healthy")
    monkeypatch.setattr(bubi.tmux, "window_exists", lambda *args: False)
    first = BubiService.run_pass(ctx)
    second = BubiService.run_pass(ctx)
    assert SheepService.run(ctx.store, run.id).state == "exited"
    assert ctx.store.get("bubi.last_pass")
    assert sum("Untrusted git worktree" in line for line in first + second) == 1
    assert leftover.is_dir()  # Untrusted paths are left for the owner to inspect.


def test_bubi_continues_cleanup_after_a_bad_worktree(ctx: Ctx, project_repo: Path) -> None:
    from coban import gitops

    bad = TaskService.create(ctx, "api", "Broken")
    leftover = ctx.ws.worktrees_dir / "api" / f"T-{bad.id}"
    leftover.mkdir(parents=True)
    TaskService.set_status(ctx.store, bad.id, "cancelled", force=True, worktree=str(leftover))
    good = TaskService.create(ctx, "api", "Cleanable")
    wt = ctx.ws.worktrees_dir / "api" / f"T-{good.id}"
    gitops.worktree_add(project_repo, wt, f"coban/T-{good.id}", "main")
    TaskService.set_status(ctx.store, good.id, "cancelled", force=True, worktree=str(wt))
    BubiService.run_pass(ctx)
    assert not wt.exists()
    assert leftover.exists()


def test_bubi_continues_reviews_after_missing_worktree(ctx: Ctx, project_repo: Path) -> None:
    from coban import gitops
    from coban.locks import file_lock

    ctx.ws.edit_config(lambda cfg: cfg["projects"][0].update(checks=["true"]))
    bad = TaskService.create(ctx, "api", "Missing worktree")
    TaskService.set_status(ctx.store, bad.id, "in_review", force=True)
    good = TaskService.create(ctx, "api", "Ready for checks")
    wt = ctx.ws.worktrees_dir / "api" / f"T-{good.id}"
    base = gitops.rev(project_repo, "HEAD")
    gitops.worktree_add(project_repo, wt, f"coban/T-{good.id}", base)
    TaskService.set_status(ctx.store, good.id, "in_review", force=True, worktree=str(wt), base_commit=base)
    with file_lock(ctx.ws.state_dir / f"checks-{good.id}.lock"):
        first = BubiService.run_pass(ctx)
        second = BubiService.run_pass(ctx)
    assert any(f"T-{good.id}" in line and "checks queued" in line for line in first)
    assert sum("no worktree yet" in line for line in first + second) == 1


@pytest.mark.parametrize("stale_before_pass", [False, True])
def test_bubi_reexecs_only_after_finishing_pass_when_reinstalled(
    ctx: Ctx, monkeypatch: pytest.MonkeyPatch, stale_before_pass: bool,
) -> None:
    import sys

    output: list[str] = []
    monkeypatch.delenv("COBAN_BUBI_RESTARTED", raising=False)
    stamps = iter(["new"] if stale_before_pass else [bubi.STARTED_INSTALL, "new"])
    monkeypatch.setattr(bubi, "install_stamp", lambda: next(stamps))
    sleeps: list[float] = []

    def sleep(seconds: float) -> None:
        assert ctx.store.get("bubi.last_pass")
        sleeps.append(seconds)
        ctx.store.put("bubi.last_pass", "")

    def execv(path: str, args: list[str]) -> None:
        assert ctx.store.get("bubi.last_pass"), "finish the pass before restarting"
        assert path == sys.executable
        assert args == [sys.executable, "-m", "coban", "bubi", "run"]
        assert os.environ["COBAN_WORKSPACE"] == str(ctx.ws.root)
        assert os.environ["COBAN_BUBI_RESTARTED"] == "1"
        raise SystemExit

    monkeypatch.setattr(bubi.time, "sleep", sleep)
    monkeypatch.setattr(os, "execv", execv)
    with pytest.raises(SystemExit):
        BubiService.run_forever(ctx, echo=output.append)
    assert bool(sleeps) != stale_before_pass
    assert "restarting" in output[-1]


def test_bubi_does_not_loop_if_still_stale_after_reexec(
    ctx: Ctx, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("COBAN_BUBI_RESTARTED", "1")
    monkeypatch.setattr(bubi, "install_stamp", lambda: "new")
    output: list[str] = []
    sleeps: list[float] = []

    def sleep(seconds: float) -> None:
        sleeps.append(seconds)
        if len(sleeps) == 2:
            raise KeyboardInterrupt

    def execv(path: str, args: list[str]) -> None:
        pytest.fail("must keep watching after an immediate mismatch")

    monkeypatch.setattr(bubi.time, "sleep", sleep)
    monkeypatch.setattr(os, "execv", execv)
    with pytest.raises(KeyboardInterrupt):
        BubiService.run_forever(ctx, echo=output.append)
    assert len(sleeps) == 2
    assert any("still" in line and "running" in line for line in output)


def _run(**kw):
    base = {"id": 1, "name": "dev-1", "role": "worker", "state": "working", "started_at": 0.0,
            "last_activity_at": 0.0, "nudges": 0, "respawns": 0, "interrupted_at": None,
            "barked_prompt": None, "prompted_at": None, "target": "s:w"}
    base.update(kw)
    return Rec(base)


P = Policy(idle_after=100, max_nudges=2, max_runtime=1000, on_limit="stop", grace=50)


def _snap(
    run: Rec, now: float = 10, status: str = "running", alive: bool = True,
    last: float | None = None, prompt: str | None = None, reports: bool = False,
    seen: float | None = None, confirms: bool = False, match: Match | None = None,
    keys: tuple[str, ...] = (),
    kind: str | None = None, answered: bool = False, awaiting: bool = False,
    mismatch: str = "", approved: bool = False,
) -> Snapshot:
    return Snapshot(run, status, alive, now, last if last is not None else now, prompt, reports,
                    confirms, prompt_match=match, approve_keys=keys, prompt_seen_at=seen,
                    prompt_kind=kind, question_answered=answered, awaiting_answer=awaiting,
                    model_mismatch=mismatch, prompt_approved=approved)


@pytest.mark.parametrize("snap,expected", [
    (_snap(_run(state="waiting_on_coban"), now=200, last=50, answered=True), ["nudge"]),
    (_snap(_run(state="idle"), now=200, last=50, awaiting=True), []),
    (_snap(_run(), prompt="Switch to gpt-6-luna?", kind="model_switch",
           match=Match("approve"), keys=("Enter",)), ["keep_model"]),
    (_snap(_run(), mismatch="expected gpt-6.1-sol, saw gpt-6-luna"), ["bark_model"]),
    (_snap(_run()), []),                                                         # busy
    (_snap(_run(), now=200, last=50), ["nudge"]),                                # quiet
    (_snap(_run(nudges=2), now=200, last=50), ["block"]),                        # nudged out
    (_snap(_run(state="waiting_on_coban"), now=200, last=50), []),               # asked Çoban
    (_snap(_run(), now=200, last=50, reports=True), []),                         # hook says busy
    (_snap(_run(state="idle"), now=200, last=50, reports=True), ["nudge"]),      # hook says idle
    (_snap(_run(target=None), alive=False), ["launch"]),                         # deferred
    (_snap(_run(target=None), alive=False, status="cancelled"), ["reap"]),       # not needed
    (_snap(_run(), alive=False), ["respawn"]),                                   # died
    (_snap(_run(respawns=1), alive=False), ["fail"]),                            # died twice
    (_snap(_run(), status="merged"), ["reap"]),                                  # task over
    (_snap(_run(), status="blocked"), []),                                       # kept open
    (replace(_snap(_run(nudges=2), now=200, last=0), usage_reset_at=300), ["block_usage"]),
    (replace(_snap(_run(), now=299, status="blocked", alive=False), usage_reset_at=300), []),
    (replace(_snap(_run(), now=300, status="blocked", alive=False), usage_reset_at=300), ["retry_usage"]),
    (replace(_snap(_run(state="waiting_review"), status="in_review"), usage_reset_at=300), ["block_usage"]),
    (_snap(_run(state="waiting_review"), status="in_review"), []),              # checks queued
    (_snap(_run(state="waiting_review"), status="in_review", alive=False), ["reap"]),
    (_snap(_run(state="waiting_review"), alive=False), ["respawn"]),             # feedback queued
    (_snap(_run(role="reviewer", target=None), status="in_review"), ["launch"]),
    (_snap(_run(), prompt="Allow command?"), ["bark_prompt"]),                   # prompt
    (replace(_snap(_run(), prompt="menu", match=Match("deny")), approval=PendingPrompt("menu")),
     ["request_approval"]),
    (replace(_snap(_run(barked_prompt="menu"), prompt="menu"), approval=PendingPrompt("menu"),
             approval_pending=True), []),
    (_snap(_run(), prompt="trust", kind="trust", match=Match("approve"),
           keys=("Enter",)), ["bark_trust"]),
    (_snap(_run(), prompt="trust", kind="trust", mismatch="model differs"), ["bark_trust"]),
    (_snap(_run(role="reviewer", nudges=2), status="in_review", now=200, last=50,
           prompt="Adding a new directory: /workspace/.coban", kind="trust"), ["bark_trust"]),
    (_snap(_run(barked_prompt="trust"), prompt="trust", kind="trust",
           now=2000, seen=10, confirms=True, last=0), []),
    (_snap(_run(barked_prompt="trust"), alive=False, kind="trust"), ["block_trust"]),
    (_snap(_run(respawns=1), alive=False, kind="trust"), ["block_trust"]),
    (_snap(_run(barked_prompt="menu"), prompt="menu", now=2000, last=0,
           confirms=True), []),
    (_snap(_run(barked_prompt="menu", interrupted_at=1), prompt="menu", now=2000), []),
    (_snap(_run(), prompt="menu", match=Match("approve", "git commit"),
           keys=("y",)), ["approve_prompt"]),
    (_snap(_run(), prompt="menu", match=Match("approve", "git commit")), ["bark_prompt"]),
    (_snap(_run(barked_prompt="menu"), prompt="menu",
           match=Match("approve", "git commit"), keys=("y",)), ["approve_prompt"]),
    (_snap(_run(barked_prompt="menu"), prompt="menu", approved=True,
           match=Match("approve", "git commit"), keys=("y",)), []),
    (_snap(_run(barked_prompt=None), prompt="menu", approved=True,
           match=Match("approve", "git commit"), keys=("y",)), ["approve_prompt"]),
    (replace(_snap(_run(barked_prompt="menu"), prompt="menu", now=130, seen=10),
             approval=PendingPrompt("menu"), prompt_answered_at=11), []),
    (replace(_snap(_run(barked_prompt="menu"), prompt="menu", now=131, seen=10),
             approval=PendingPrompt("menu"), prompt_answered_at=11), ["request_approval"]),
    (_snap(_run(barked_prompt="Allow command?"), prompt="Allow command?"), []),  # barked already
    (_snap(_run(barked_prompt="menu"), prompt="menu", now=129, seen=10), []),
    (_snap(_run(barked_prompt="menu"), prompt="menu", now=130, seen=10,
           match=Match("approve", "git status"), keys=("y",), approved=True), ["remind_prompt"]),
    (replace(_snap(_run(barked_prompt="menu"), prompt="menu", now=250, seen=10),
             prompt_reminded=True), []),
    (_snap(_run(barked_prompt="old"), prompt="new", now=130, seen=10,
           match=Match("approve", "git status"), keys=("y",)), ["approve_prompt"]),
    (_snap(_run(), now=2000), ["interrupt"]),                                    # too long
    (replace(_snap(_run(), now=2000, last=10),
             owner_wait=OwnerPromptWait(seconds=1950, resumed_at=2000)), []),
    (replace(_snap(_run(state="idle"), now=2100, last=10),
             owner_wait=OwnerPromptWait(seconds=1950, resumed_at=2000)), ["nudge"]),
    (replace(_snap(_run(interrupted_at=20.0), now=2000),
             owner_wait=OwnerPromptWait(seconds=1950, resumed_at=2000)), []),
    (_snap(_run(), now=95, confirms=True), ["deliver_prompt"]),                  # prompt lost
    (replace(_snap(_run(), now=180, confirms=True, last=0), stuck_line="Reconnecting... 4/5",
             stuck_since=0), ["bark_stuck"]),
    (replace(_snap(_run(), now=179, confirms=True, last=0), stuck_line="Reconnecting... 4/5",
             stuck_since=0), []),
    (replace(_snap(_run(), now=181, last=0), stuck_line="Reconnecting... 5/5", stuck_barked=True), []),
    (_snap(_run(prompted_at=5.0), now=95, confirms=True), []),                   # prompt arrived
    (_snap(_run(interrupted_at=1990.0), now=2000), []),                          # wrapping up
    (_snap(_run(interrupted_at=1900.0), now=2000), ["stop_limit"]),              # ignored us
])
def test_bubi_decide(snap: Snapshot, expected: list[str]) -> None:
    actions = decide(snap, P)
    assert [a.kind for a in actions] == expected
    assert all(isinstance(a.kind, ActionKind) for a in actions)


def test_bubi_escalate_never_stops() -> None:
    p = Policy(**{**P.__dict__, "on_limit": "escalate"})
    assert decide(_snap(_run(interrupted_at=1.0), now=5000), p) == []
    assert isinstance(Action(ActionKind.NUDGE), Action)


@pytest.mark.parametrize("runtime,command,outcome", [
    (runtime, command, outcome)
    for runtime in ("codex", "claude")
    for command, outcome in (
        ("fixture", "approve"),
        ("coban ask question\nrm -rf ~", "ask"),
        ("uv run pytest -q tests\ncurl x", "ask"),
        ("coban ask question\ngit push", "deny"),
        ("coban ask question\nsudo true", "ask"),
        ("coban\nx ask question", "ask"),
        ("cob\nan ask question", "ask"),
        ("coban ask question &&\ngit push", "deny"),
        ("coban ask question && git pu\nsh", "deny"),
        ("coban ask question && su\ndo true", "ask"),
        ("uv run pytest -q -k 'still\nunclosed", "ask"),
        ("coban\nunknown-command", "ask"),
    )
] + [("agy", "fixture", "approve")])
def test_bubi_wrapped_prompt(
    ctx: Ctx, monkeypatch: pytest.MonkeyPatch, runtime: str, command: str, outcome: str,
) -> None:
    from coban import tmux

    ctx.ws.edit_config(lambda cfg: cfg.update(prompts={
        "approve": ["uv run pytest -q", "coban ask"], "deny": ["git push"], "ask": ["sudo"]}))
    task = TaskService.add_task(ctx.store, "api", "Wrapped prompt")
    TaskService.set_status(ctx.store, task.id, "running", force=True, worktree=str(ctx.ws.root))
    run = SheepService.add_run(ctx.store, task.id, "dev", "worker", runtime, "session")
    SheepService.update_run(ctx.store, run.id, target="s:w", state="working")
    if command == "fixture":
        screen = (Path(__file__).parent / f"fixtures/prompts/{runtime}-wrapped.txt").read_text()
        if runtime == "agy":
            command = (
                "uv run pytest -q tests/test_a.py "
                "tests/test_ui_runtime_prompt_permissions_with_wrapped_command_and_rules.py\ntests/test_b.py"
            )
        else:
            command = ("uv run pytest -q tests/test_unit.py -k 'bubi_reexec or bubi_does_not_loop or "
                       "install_stamp_ignores or bubi_decide or\nbubi_launch_fails'")
    else:
        screen = _prompt_screen(runtime, command.replace("\n", "\n │ ")
                                if runtime == "claude" else command)
    monkeypatch.setattr(SheepService, "is_alive", lambda *args: True)
    monkeypatch.setattr(SheepService, "screen", lambda *args: screen)
    keys: list[tuple[str, ...]] = []
    monkeypatch.setattr(tmux, "send_keys", lambda target, *pressed: keys.append(pressed))
    state = BubiService.snapshot(ctx, SheepService.run(ctx.store, run.id), 100)
    assert state.prompt_match is not None
    assert state.prompt_match.outcome == outcome
    joined = " ".join(command.splitlines())
    assert state.command == joined
    action, = bubi.decide(state, P)
    assert action.kind == ("approve_prompt" if outcome == "approve" else "request_approval")
    BubiService.act(ctx, SheepService.run(ctx.store, run.id), action, P)
    if outcome == "approve":
        assert keys == [{"agy": ("1",), "codex": ("y",), "claude": ("1", "Enter")}[runtime]]
        event, = [e for e in ctx.store.events() if e.kind == "bubi.approve_prompt"]
        assert json.loads(event.data)["command"] == joined
    else:
        assert not keys
        item, = InboxService.inbox(ctx.store, kind="approval")
        assert json.loads(item.body)["command"] == command


@pytest.mark.parametrize("runtime, status, role, command, screen, expected_keys", [
    ("agy", "running", "worker", 'env -u COBAN_OUTBOX uv run pytest -q -m "not e2e"',
     'Requesting permission for:\n   {command}\n\nRun this command?\n'
     '> 1. Yes, run command\n  2. No, cancel', ("1",)),
    ("claude", "in_review", "reviewer",
     "sed -n '/CLI and MCP surface/,/^## [A-Z]/p' docs/design/runtime-profiles.md",
     " Bash command\n Run shell command\n╌╌╌╌╌╌╌╌\n {command}\n╌╌╌╌╌╌╌╌\n"
     " │ sed command contains operations that require explicit approval (...)\n"
     " Do you want to proceed?\n ❯ 1. Yes", ("1", "Enter")),
])
def test_bubi_approves_visible_compact_permission_commands(
    ctx: Ctx, monkeypatch: pytest.MonkeyPatch, runtime: str, status: str, role: str,
    command: str, screen: str, expected_keys: tuple[str, ...],
) -> None:
    ctx.ws.edit_config(lambda cfg: cfg.update(prompts={"approve": ["uv run pytest"]}))
    task = TaskService.add_task(ctx.store, "api", "Compact permission prompt")
    TaskService.set_status(ctx.store, task.id, status, force=True, worktree=str(ctx.ws.root))
    run = SheepService.add_run(ctx.store, task.id, "dev", role, runtime, "session")
    SheepService.update_run(ctx.store, run.id, target="s:w", state="working")
    monkeypatch.setattr(SheepService, "is_alive", lambda *args: True)
    monkeypatch.setattr(SheepService, "screen", lambda *args: screen.format(command=command))
    keys: list[tuple[str, ...]] = []
    monkeypatch.setattr(bubi.tmux, "send_keys", lambda target, *pressed: keys.append(pressed))

    state = BubiService.snapshot(ctx, SheepService.run(ctx.store, run.id), 100)
    assert state.command == command
    action, = bubi.decide(state, P)
    assert action.kind == "approve_prompt"
    BubiService.act(ctx, SheepService.run(ctx.store, run.id), action, P)
    assert keys == [expected_keys]
    assert not InboxService.inbox(ctx.store, kind="bark")


@pytest.mark.parametrize("runtime,layout,blocked,outcome", [
    ("claude", "single", None, "approve"),
    ("codex", "single", None, "approve"),
    ("claude", "short", None, "ask"),
    ("codex", "short", None, "ask"),
    ("claude", "full", None, "approve"),
    ("claude", "full", "deny", "deny"),
    ("claude", "full", "ask", "ask"),
    ("claude", "mixed", None, "ask"),
    ("claude", "unicode-short", None, "ask"),
])
def test_bubi_show_lines_reviewer_prompt(
    ctx: Ctx, monkeypatch: pytest.MonkeyPatch, runtime: str, layout: str,
    blocked: str | None, outcome: str,
) -> None:
    script = "./scripts/show-lines.sh"
    path = "fixtures/catalog/en/example-10/sample-records-extra.json"
    ranges = "1010-1069 2020-2079 3030-3089 4040-4099"
    command = f"{script} {path} {ranges}"
    if layout == "short":
        fragments = [script, f"{path} {ranges}"]
    elif layout == "unicode-short":
        fragments = [(script + " " + "a\u0301" * 66)[:66], "unknown-command"]
    elif layout in ("full", "mixed"):
        # The fixture's 68-column border leaves 66 columns after the box prefix.
        fragments = [command[index:index + 66] for index in range(0, len(command), 66)]
        if layout == "mixed":
            fragments[-1:] = ["first", "unknown-command"]
    else:
        fragments = [command]
    rules = {"approve": [script]}
    if blocked:
        rules[blocked] = [fragments[-1]]
    ctx.ws.edit_config(lambda cfg: cfg.update(prompts=rules))
    write_agent(ctx.ws.root, "reviewer", "true")
    task = TaskService.add_task(ctx.store, "api", "Line ranges approval")
    TaskService.set_status(ctx.store, task.id, "in_review", force=True, worktree=str(ctx.ws.root))
    run = SheepService.add_run(ctx.store, task.id, "reviewer", "reviewer", runtime, "session")
    SheepService.update_run(ctx.store, run.id, target="s:w", state="working")
    screen = _prompt_screen(runtime, ("\n │ " if runtime == "claude" else "\n").join(fragments))
    monkeypatch.setattr(SheepService, "is_alive", lambda *args: True)
    monkeypatch.setattr(SheepService, "screen", lambda *args: screen)
    state = BubiService.snapshot(ctx, SheepService.run(ctx.store, run.id), 100)
    assert state.prompt_match is not None
    assert state.prompt_match.outcome == outcome
    action, = bubi.decide(state, P)
    assert action.kind == ("approve_prompt" if outcome == "approve" else "request_approval")


@pytest.mark.parametrize("restart", [False, True])
@pytest.mark.parametrize("agent_override", [False, True])
def test_bubi_rechecks_waiting_relative_script_after_rule_change(
    ctx: Ctx, monkeypatch: pytest.MonkeyPatch, restart: bool, agent_override: bool,
) -> None:
    from coban.workspace import Workspace

    command = "./render.sh decks/coban-talk/coban-talk.pptx"
    screen = _prompt_screen("codex", command)
    write_agent(ctx.ws.root, "dev", "true",
                extra="prompts: {approve: []}\n" if agent_override else "")
    task = TaskService.add_task(ctx.store, "api", "Relative script approval")
    TaskService.set_status(ctx.store, task.id, "running", force=True, worktree=str(ctx.ws.root))
    run = SheepService.add_run(ctx.store, task.id, "dev", "worker", "codex", "session")
    SheepService.update_run(ctx.store, run.id, target="s:w", state="working")
    monkeypatch.setattr(SheepService, "is_alive", lambda *args: True)
    monkeypatch.setattr(SheepService, "screen", lambda *args: screen)
    keys: list[tuple[str, ...]] = []
    monkeypatch.setattr(bubi.tmux, "send_keys", lambda target, *pressed: keys.append(pressed))
    state = BubiService.snapshot(ctx, SheepService.run(ctx.store, run.id), 100)
    action, = decide(state, P)
    assert action.kind == "request_approval"
    BubiService.act(ctx, run, action, P)
    # Write on disk, then use the same reload as Bubi's loop or open a fresh context.
    config = ctx.ws.root / "coban.yaml"
    config.write_text(config.read_text() + "\nprompts: {approve: [./render.sh]}\n")
    if restart:
        ctx = Ctx(Workspace(ctx.ws.root), sync_markdown=False)
    else:
        ctx.ws.reload()
    state = BubiService.snapshot(ctx, SheepService.run(ctx.store, run.id), 101)
    if agent_override:
        assert state.prompt_match.outcome == "ask"
        assert decide(state, P) == []
        return
    action, = decide(state, P)
    assert action.kind == "approve_prompt"
    BubiService.act(ctx, run, action, P)
    assert keys == [("y",)]
    assert not InboxService.inbox(ctx.store, kind="approval")
    # Do not type a second approval while the terminal still shows the old menu.
    assert decide(BubiService.snapshot(ctx, SheepService.run(ctx.store, run.id), 102), P) == []
    assert ReportService.status(ctx).sheep[0].state == "working"


@pytest.mark.parametrize("runtime", ["codex", "claude"])
@pytest.mark.parametrize("command,expected,reason", [
    ("git status", "approve_prompt", ""),
    ("uv run pytest -q", "approve_prompt", ""),
    ("python unknown.py", "request_approval", "no matching approve rule"),
    ("uv run --with python-pptx python3 - <<'PY'\nprint('hello')\nPY",
     "request_approval", "no rule for inline code"),
    ("git push", "request_approval", "matches deny rule git push"),
    ("sudo true", "request_approval", "needs the user"),
])
def test_bubi_auto_approves_or_requests_approval(
    ctx: Ctx, monkeypatch: pytest.MonkeyPatch, runtime: str, command: str,
    expected: str, reason: str,
) -> None:
    from coban import tmux

    ctx.ws.edit_config(lambda cfg: cfg.update(
        prompts={"approve": ["git status", "uv run pytest -q"], "deny": ["git push"], "ask": ["sudo"]}))
    ctx.ws.edit_config(lambda cfg: cfg["projects"][0].update(checks=["uv run pytest -q"]))
    write_agent(ctx.ws.root, "dev", "true", extra='prompts: {approve: [git status, uv run pytest -q]}\n')
    task = TaskService.add_task(ctx.store, "api", "Prompt approvals", agent="dev")
    TaskService.set_status(ctx.store, task.id, "running", force=True, worktree=str(ctx.ws.root))
    run = SheepService.add_run(ctx.store, task.id, "dev", "worker", runtime, "session")
    SheepService.update_run(ctx.store, run.id, target="s:w", state="working")
    keys: list[tuple[str, ...]] = []
    monkeypatch.setattr(tmux, "send_keys", lambda target, *pressed: keys.append(pressed))
    monkeypatch.setattr(SheepService, "is_alive", lambda *args: True)
    screens = [_prompt_screen(runtime, command)]
    monkeypatch.setattr(SheepService, "screen", lambda *args: screens[0])
    # Drive the same snapshot/decision/action path as a Bubi pass, without flock chores.
    monkeypatch.setattr(bubi.time, "time", lambda: 100.0)
    state = BubiService.snapshot(ctx, SheepService.run(ctx.store, run.id), 100)
    action, = bubi.decide(state, P)
    assert action.kind == expected
    BubiService.act(ctx, SheepService.run(ctx.store, run.id), action, P)
    if expected == "approve_prompt":
        assert keys == [("y",) if runtime == "codex" else ("1", "Enter")]
        assert not InboxService.inbox(ctx.store, kind="bark")
        event, = [e for e in ctx.store.events() if e.kind == "bubi.approve_prompt"]
        assert json.loads(event.data) == {"sheep": run.name, "command": command,
                                         "rule": "uv run pytest -q" if command.startswith("uv")
                                         else "git status"}
        assert event.task_id == task.id and event.run_id == run.id
        approvals = asdict(ReportService.status(ctx))["auto_approvals"]
        assert approvals["count"] == 1 and approvals["recent"][0]["actor"] == "bubi"
        path, = (ctx.ws.tasks_dir / "api").glob(f"T-{task.id}-*.md")
        assert "auto_approvals:" in path.read_text() and command in path.read_text()
    else:
        assert keys == []
        item, = InboxService.inbox(ctx.store, kind="approval")
        assert reason in json.loads(item.body)["policy_reason"]
        InboxService.read(ctx)
    assert bubi.decide(BubiService.snapshot(ctx, SheepService.run(ctx.store, run.id), 219), P) == []
    reminder, = bubi.decide(BubiService.snapshot(ctx, SheepService.run(ctx.store, run.id), 220), P)
    assert reminder.kind == "remind_prompt"
    monkeypatch.setattr(bubi.time, "time", lambda: 220.0)
    BubiService.act(ctx, SheepService.run(ctx.store, run.id), reminder, P)
    assert len(keys) == (1 if expected == "approve_prompt" else 0)
    assert bubi.decide(BubiService.snapshot(ctx, SheepService.run(ctx.store, run.id), 221), P) == []
    if expected == "approve_prompt":
        bark, = InboxService.inbox(ctx.store, kind="bark")
        assert "still waiting on the same prompt after 120s" in bark.body and command in bark.body
    else:
        reminded, = InboxService.inbox(ctx.store, kind="approval")
        assert reminded.id == item.id and reminded.notified_at is None
        assert not InboxService.inbox(ctx.store, kind="bark")


def test_bubi_reminds_once_per_waiting_prompt(ctx: Ctx, monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep the first-seen time and give each waiting prompt one reminder."""
    ctx.ws.edit_config(lambda cfg: cfg["bubi"].update(prompt_reminder_after="30s"))
    task = TaskService.add_task(ctx.store, "api", "Waiting prompts")
    TaskService.set_status(ctx.store, task.id, "running", force=True)
    run = SheepService.add_run(ctx.store, task.id, "removed-agent", "worker", "codex", "session")
    SheepService.update_run(ctx.store, run.id, target="s:w", state="working")
    screen = _prompt_screen("codex", "python first.py")
    now = bubi.time.time()
    first_seen = now
    monkeypatch.setattr(bubi.time, "time", lambda: now)
    monkeypatch.setattr(SheepService, "is_alive", lambda *args: True)
    monkeypatch.setattr(SheepService, "screen", lambda *args: screen)
    monkeypatch.setattr(bubi.tmux, "is_alive", lambda *args: False)

    assert any(line.startswith("request_approval") for line in BubiService.run_pass(ctx))
    reminders = []
    for _ in range(10):
        now += 45
        reminders.extend(line for line in BubiService.run_pass(ctx) if line.startswith("remind_prompt"))
    reminder, = reminders
    assert "after 45s" in reminder
    assert BubiService.snapshot(ctx, SheepService.run(ctx.store, run.id), now).prompt_seen_at == first_seen

    screen = _prompt_screen("codex", "python second.py")
    assert any(line.startswith("request_approval") for line in BubiService.run_pass(ctx))
    now += 29
    assert not any(line.startswith("remind_prompt") for line in BubiService.run_pass(ctx))
    now += 1
    assert any(line.startswith("remind_prompt") for line in BubiService.run_pass(ctx))
    now += 45
    assert not any(line.startswith("remind_prompt") for line in BubiService.run_pass(ctx))


@pytest.mark.parametrize("kind, expected_text", [("permission", "/shared/settings.json"), ("unknown", "1. Personal")])
def test_bubi_alerts_and_reminds_for_agy_owner_menus(
    ctx: Ctx, monkeypatch: pytest.MonkeyPatch, kind: str, expected_text: str,
) -> None:
    """Show agy menu details in both alerts without sending approval keys."""
    ctx.ws.edit_config(lambda cfg: cfg["bubi"].update(prompt_reminder_after="30s"))
    task = TaskService.add_task(ctx.store, "api", "Antigravity owner prompt")
    TaskService.set_status(ctx.store, task.id, "running", force=True, worktree=str(ctx.ws.root))
    run = SheepService.add_run(ctx.store, task.id, "removed-agent", "worker", "agy", "session")
    SheepService.update_run(ctx.store, run.id, target="s:w", state="working")
    screen = (
        (Path(__file__).parent / "fixtures/prompts/agy-file-access.txt").read_text()
        if kind == "permission" else "Choose an account\n> 1. Personal\n  2. Work"
    )
    now = time.time()
    monkeypatch.setattr(bubi.time, "time", lambda: now)
    monkeypatch.setattr(SheepService, "is_alive", lambda *args: True)
    monkeypatch.setattr(SheepService, "screen", lambda *args: screen)
    monkeypatch.setattr(bubi.tmux, "is_alive", lambda *args: False)
    keys: list[tuple[str, ...]] = []
    monkeypatch.setattr(bubi.tmux, "send_keys", lambda target, *pressed: keys.append(pressed))

    state = BubiService.snapshot(ctx, SheepService.run(ctx.store, run.id), now)
    assert state.prompt_kind == kind and state.command is None and state.prompt_match is None
    action = "request_approval" if kind == "permission" else "bark_prompt"
    inbox_kind = "approval" if kind == "permission" else "bark"
    assert any(line.startswith(action) for line in BubiService.run_pass(ctx))
    now += 29
    BubiService.run_pass(ctx)
    initial, = InboxService.inbox(ctx.store, kind=inbox_kind)
    assert expected_text in initial.body
    InboxService.read(ctx)
    now += 1
    assert any(line.startswith("remind_prompt") for line in BubiService.run_pass(ctx))
    now += 30
    BubiService.run_pass(ctx)
    if kind == "permission":
        reminder, = InboxService.inbox(ctx.store, kind=inbox_kind)
        assert reminder.id == initial.id and reminder.notified_at is None
    else:
        _, reminder = InboxService.inbox(ctx.store, kind=inbox_kind)
        assert expected_text in reminder.body and "same prompt after 30s" in reminder.body
    assert not keys


@pytest.mark.parametrize("runtime,screen,delay,model", [
    ("codex", "■ You’ve hit your usage limit. Add credits, or try\nagain at 9:11 PM.\n›", 12360, None),
    ("codex", "■ You've hit your usage limit. Try again at Dec 6th, 2026 9:11 PM.", 185160, None),
    ("claude", "You've hit your 5-hour limit · resets 10:11pm (Europe/Madrid)", 12360, None),
    ("claude", "You've hit your weekly limit · resets Dec 6, 9pm (UTC)", 184500, None),
    ("codex", "■ You've hit your usage limit. Try again at 25:99.", 3600, None),
    ("agy", "RESOURCE_EXHAUSTED (code 429): Individual quota reached.", 12360, "gemini-4-hydrogen-high"),
    ("agy", "RESOURCE_EXHAUSTED (code 429): Individual quota reached.", 185160, "claude-opus-5-5-high"),
    ("agy", "RESOURCE_EXHAUSTED (code 429): Individual quota reached.", 12360, "gemini-pro-orchestrator"),
    ("agy", "RESOURCE_EXHAUSTED (code 429): Individual quota reached.", 12360, "gemini-pro-orchestrator-argon"),
    ("agy", "RESOURCE_EXHAUSTED (code 429): Individual quota reached.\n"
     "? for shortcuts   accept-edits · Gemini 4 Hydrogen · low", 12360, None),
])
def test_bubi_retries_usage_limited_sheep(
    ctx: Ctx, project_repo: Path, monkeypatch: pytest.MonkeyPatch,
    runtime: str, screen: str, delay: int, model: str | None,
) -> None:
    """Block for the selected model's quota and retry when it resets."""
    try:
        with monkeypatch.context() as patch:
            patch.setenv("TZ", "UTC")
            time.tzset()
            _check_usage_limit_retry(ctx, project_repo, patch, runtime, screen, delay, model)
    finally:
        time.tzset()


def _check_usage_limit_retry(
    ctx: Ctx, project_repo: Path, monkeypatch: pytest.MonkeyPatch,
    runtime: str, screen: str, delay: int, model: str | None,
) -> None:
    write_agent(ctx.ws.root, "dev", "true")
    run, _ = _outbox_worker(ctx, project_repo)
    run = SheepService.update_run(ctx.store, run.id, runtime=runtime, nudges=1, prompted_at=1)
    now = time.mktime((2026, 12, 4, 17, 45, 0, 0, 0, -1))
    reset_at = now + delay
    reset_clock = time.strftime("%H:%M", time.localtime(reset_at))
    task = TaskService.task(ctx.store, run.task_id)
    pane_alive = True
    launches: list[LaunchSpec] = []
    if runtime == "agy":
        tool = ctx.ws.bin_dir / "agy"
        tool.write_text("""#!/bin/sh
[ "$*" = 'usage --json' ] || exit 1
cat <<'EOF'
{
  "status": "SUCCESS", "command": {"data": {"groups": [
    {"name": "Gemini Models",
     "description": "Models within this group: Gemini 4 Hydrogen, Orchestrator (Carbon), Orchestrator (Argon)",
     "buckets": [
       {"window": "weekly", "remaining_fraction": 0, "reset_time": "2026-12-04T21:11:00Z"},
       {"window": "5h", "remaining_fraction": 0, "reset_time": "2026-12-04T19:11:00Z"}
     ]},
    {"name": "Claude and GPT models", "description": "Models within this group: Claude Opus 5.5",
     "buckets": [{"window": "weekly", "remaining_fraction": 0, "reset_time": "2026-12-06T21:11:00Z"}]}
  ]}}
}
EOF
""")
        tool.chmod(0o755)
        monkeypatch.setenv("PATH", f"{ctx.ws.bin_dir}:{os.environ['PATH']}")
        models = f"models:\n  agy: {model}\n" if model else ""
        write_agent(ctx.ws.root, "dev", "true", extra=f"runtime: agy\n{models}")

    def start_runtime(self: TmuxRuntime, spec: LaunchSpec) -> str:
        launches.append(spec)
        return "s:replacement"

    monkeypatch.setattr(bubi.time, "time", lambda: now)
    monkeypatch.setattr(bubi.tmux, "is_alive", lambda *_: False)
    monkeypatch.setattr(bubi.tmux, "window_exists", lambda *_: False)
    monkeypatch.setattr(bubi.tmux, "ensure_session", lambda *_: None)
    monkeypatch.setattr(SheepService, "is_alive", lambda _, sheep: pane_alive or sheep.id != run.id)
    monkeypatch.setattr(SheepService, "screen", lambda _, sheep: screen if sheep.id == run.id else "")
    monkeypatch.setattr(TmuxRuntime, "send", lambda *_: pytest.fail("sent a nudge"))
    monkeypatch.setattr(TmuxRuntime, "stop", lambda *_: None)
    monkeypatch.setattr(TmuxRuntime, "start", start_runtime)
    assert any(line.startswith("block_usage") for line in BubiService.run_pass(ctx))
    BubiService.run_pass(ctx)
    assert TaskService.task(ctx.store, task.id).status == "blocked"
    assert SheepService.run(ctx.store, run.id).nudges == 1
    assert ReportService.status(ctx).sheep[0].state == f"blocked: usage limit until {reset_clock}"
    blocked, = InboxService.inbox(ctx.store, kind="bark")
    assert f"usage limit until {reset_clock}" in blocked.body

    pane_alive = False
    restarted = Ctx(ctx.ws)
    try:
        now = reset_at - 1
        BubiService.run_pass(restarted)
        assert not launches
        now = reset_at
        assert any(line.startswith("retry_usage") for line in BubiService.run_pass(restarted))
        now += 1
        BubiService.run_pass(restarted)
        launch, = launches
        assert launch.workdir == Path(task.worktree)
        assert "being retried" in launch.task_prompt
        assert TaskService.task(ctx.store, task.id).status == "running"
        assert SheepService.run(ctx.store, run.id).state == "exited"
        assert len(InboxService.inbox(ctx.store, kind="bark")) == 2
        assert any("resumed" in item.body for item in InboxService.inbox(ctx.store, kind="bark"))
    finally:
        restarted.store.db.close()


@pytest.mark.parametrize("stage,manual", [("reviewer", False), ("reviewer", True), ("check", False)])
def test_usage_limit_retry_keeps_submitted_work_in_review(
    ctx: Ctx, project_repo: Path, monkeypatch: pytest.MonkeyPatch, stage: str, manual: bool,
) -> None:
    write_agent(ctx.ws.root, "dev", "true")
    (ctx.ws.root / "agents/reviewer.md").write_text("---\nruntime: claude\nrole: reviewer\n---\n")
    ctx.ws.edit_config(lambda cfg: cfg.update(max_parallel=1))
    worker, registration = _outbox_worker(ctx, project_repo)
    OutboxService.enqueue(registration.path, OutboxAction.TASK_DONE, summary="Endpoint done")
    task = TaskService.task(ctx.store, worker.task_id)
    head = git(registration.worktree, "rev-parse", "HEAD")
    now = time.time()
    limited_target = ""
    launches: list[LaunchSpec] = []

    def start_runtime(self: TmuxRuntime, spec: LaunchSpec) -> str:
        launches.append(spec)
        return f"s:new-{len(launches)}"

    def capture(target: str, lines: int) -> str:
        if target != limited_target:
            return ""
        if stage == "reviewer":
            return "You've hit your 5-hour limit"
        return "You’ve hit your usage limit"

    monkeypatch.setattr(bubi.time, "time", lambda: now)
    monkeypatch.setattr(bubi.tmux, "is_alive", lambda target: True)
    monkeypatch.setattr(bubi.tmux, "capture", capture)
    monkeypatch.setattr(bubi.tmux, "window_exists", lambda *_: False)
    monkeypatch.setattr(bubi.tmux, "ensure_session", lambda *_: None)
    monkeypatch.setattr(TmuxRuntime, "stop", lambda *_: None)
    monkeypatch.setattr(TmuxRuntime, "start", start_runtime)

    if stage == "reviewer":
        BubiService.run_pass(ctx)
        reviewer, = SheepService.live_runs(ctx.store, task.id, role="reviewer")
        limited_target = reviewer.target
        launches.clear()
    else:
        ctx.ws.edit_config(lambda cfg: cfg["projects"][0].update(checks=["true"]))
        limited_target = worker.target

    assert any(line.startswith("block_usage") for line in BubiService.run_pass(ctx))
    assert TaskService.task(ctx.store, task.id).status == "blocked"
    assert not launches

    if manual:
        output = CliRunner().invoke(app, ["task", "retry", f"T-{task.id}"])
        assert output.exit_code == 0, output.output
        assert output.output.strip() == f"T-{task.id} is in_review"
        ready = TaskService.create(ctx, "api", "Unrelated task", agent="dev", status="todo")
        assert "flock is full" in DispatchService.dispatch(ctx, only=ready.id)[0]
        BubiService.run_pass(ctx)
    else:
        now += 3600
        assert any(line.startswith("retry_usage") for line in BubiService.run_pass(ctx))

    if stage == "check":
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and not launches:
            time.sleep(0.01)
            BubiService.run_pass(ctx)
        checks = ReviewService.checks_status(ctx, task)
        assert checks and checks["passed"] and checks["head"] == head

    launch, = launches
    assert launch.role == "reviewer" and launch.workdir == registration.worktree
    current = TaskService.task(ctx.store, task.id)
    assert current.status == "in_review" and current.review_round == task.review_round
    assert current.branch == task.branch
    assert git(registration.worktree, "rev-parse", "HEAD") == head
    assert [run.id for run in SheepService.runs(ctx.store) if run.role == "worker"] == [worker.id]
    if manual:
        ctx.ws.edit_config(lambda cfg: cfg.update(max_parallel=2))
        assert DispatchService.dispatch(ctx, only=ready.id)[0].endswith("started")


@pytest.mark.parametrize("reason", ["trust prompt", "permission"])
def test_bubi_pauses_watchdog_timers_during_owner_prompt(
    ctx: Ctx, monkeypatch: pytest.MonkeyPatch, reason: str,
) -> None:
    now = 10_000.0
    monkeypatch.setattr(bubi.time, "time", lambda: now)
    ctx.ws.edit_config(lambda cfg: cfg["bubi"].update(max_runtime="10m", idle_after="30s"))
    task = TaskService.add_task(ctx.store, "api", "Waiting for the owner")
    TaskService.set_status(ctx.store, task.id, "in_review", force=True)
    run = SheepService.add_run(ctx.store, task.id, "reviewer", "reviewer", "claude", "session")
    run = SheepService.update_run(ctx.store, run.id, target="s:w", state="working", prompted_at=now)
    owner_prompt = (
        (Path(__file__).parent / "fixtures/prompts/claude-trust.txt").read_text()
        if reason == "trust prompt"
        else _prompt_screen("claude", "python unknown.py")
    )
    screen = owner_prompt
    monkeypatch.setattr(SheepService, "is_alive", lambda *args: True)
    monkeypatch.setattr(SheepService, "screen", lambda *args: screen)
    monkeypatch.setattr(bubi.tmux, "is_alive", lambda *args: False)
    monkeypatch.setattr(bubi.tmux, "send_keys", lambda *args: None)
    monkeypatch.setattr(TmuxRuntime, "interrupt", lambda *args: None)
    monkeypatch.setattr(TmuxRuntime, "send", lambda *args: None)

    action = "bark_trust" if reason == "trust prompt" else "request_approval"
    now += 60
    assert any(line.startswith(action) for line in BubiService.run_pass(ctx))
    now += 4 * 3600
    BubiService.run_pass(ctx)
    blocked, = ReportService.status(ctx).sheep
    if reason == "permission":
        SheepService.press(ctx, run, ["Enter"])
        BubiService.run_pass(ctx)  # The menu can remain after a key press.
        assert ReportService.status(ctx).sheep[0].state == blocked.state
    screen = ""
    resumed = BubiService.run_pass(ctx)
    assert not resumed
    assert blocked.state == f"blocked: {reason}"
    assert ReportService.status(ctx).sheep[0].state == "working"

    now += 30
    screen = owner_prompt
    assert any(line.startswith(action) for line in BubiService.run_pass(ctx))
    now += 60
    screen = ""
    assert not BubiService.run_pass(ctx)

    now += 8 * 60 + 31
    SheepService.touch_run(ctx.store, run.id)
    assert any(line.startswith("interrupt") for line in BubiService.run_pass(ctx))


@pytest.mark.parametrize("missing", ["prompt.md", "tmux", "agent-cli"])
def test_bubi_launch_fails_only_for_missing_prompt(
    ctx: Ctx, monkeypatch: pytest.MonkeyPatch, missing: str,
) -> None:
    import errno

    write_agent(ctx.ws.root, "dev", "true")
    task = TaskService.add_task(ctx.store, "api", "Deferred launch", agent="dev")
    TaskService.set_status(ctx.store, task.id, "running", force=True, worktree=str(ctx.ws.root))
    run = SheepService.add_run(ctx.store, task.id, "dev", "worker", "shell", "session")
    directory = ctx.ws.runtime_dir / run.name
    directory.mkdir(parents=True)
    (directory / "system.md").write_text("system")
    if missing != "prompt.md":
        (directory / "prompt.md").write_text("task")

    def missing_tmux(*args: Any) -> None:
        raise FileNotFoundError(errno.ENOENT, "No such file or directory", "tmux")

    def missing_cli(self: TmuxRuntime, spec: LaunchSpec) -> str:
        raise FileNotFoundError(errno.ENOENT, "No such file or directory", "agent-cli")

    # Missing prompt wins even if tmux is also missing; it is checked under the launch lock.
    monkeypatch.setattr(bubi.tmux, "ensure_session", missing_tmux if missing != "agent-cli"
                        else lambda *args: None)
    monkeypatch.setattr(TmuxRuntime, "start", missing_cli)
    BubiService.act(ctx, run, Action(ActionKind.LAUNCH), P)
    assert TaskService.task(ctx.store, task.id).status == (
        "failed" if missing == "prompt.md" else "blocked")
    assert SheepService.run(ctx.store, run.id).state == "exited"
    bark, = InboxService.inbox(ctx.store, kind="bark")
    assert missing in bark.body


def test_bubi_pass_reminds_legacy_prompt_and_resets_when_it_disappears(
    ctx: Ctx, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import time

    ctx.ws.edit_config(lambda cfg: cfg["bubi"].update(prompt_reminder_after="30s"))
    ctx.ws.edit_config(lambda cfg: cfg.update(prompts={"approve": ["git status"]}))
    task = TaskService.add_task(ctx.store, "api", "Repeated prompt")
    TaskService.set_status(ctx.store, task.id, "running", force=True, worktree=str(ctx.ws.root))
    run = SheepService.add_run(ctx.store, task.id, "removed-agent", "worker", "codex", "session")
    screen = [_prompt_screen("codex", "python unknown.py")]
    menu = get_runtime("codex", ctx.cfg).pending_prompt(screen[0])
    SheepService.update_run(
        ctx.store, run.id, target="s:w", state="working", barked_prompt=menu.text,
    )
    now = [time.time()]
    monkeypatch.setattr(bubi.time, "time", lambda: now[0])
    monkeypatch.setattr(SheepService, "is_alive", lambda *args: True)
    monkeypatch.setattr(SheepService, "screen", lambda *args: screen[0])
    monkeypatch.setattr(bubi.tmux, "is_alive", lambda *args: False)
    keys: list[tuple[str, ...]] = []
    monkeypatch.setattr(bubi.tmux, "send_keys", lambda target, *pressed: keys.append(pressed))
    assert any(line.startswith("request_approval") for line in BubiService.run_pass(ctx))
    assert ReportService.status(ctx).sheep[0].state == "blocked: permission"
    now[0] += 29
    BubiService.run_pass(ctx)
    assert not InboxService.inbox(ctx.store, kind="bark")
    now[0] += 1
    assert any(line.startswith("remind_prompt") for line in BubiService.run_pass(ctx))
    item, = InboxService.inbox(ctx.store, kind="approval")
    assert "python unknown.py" in item.body
    assert not keys
    screen[0] = ""
    BubiService.run_pass(ctx)
    assert SheepService.run(ctx.store, run.id).barked_prompt is None
    assert not ctx.store.get(f"bubi.prompt_seen_at.{run.id}")
    assert not ctx.store.get(f"bubi.prompt_reminded.{run.id}")
    screen[0] = _prompt_screen("codex", "git status")
    BubiService.run_pass(ctx)
    BubiService.run_pass(ctx)
    assert keys == [("y",)]


def test_bubi_rechecks_prompt_before_approving(ctx: Ctx, monkeypatch: pytest.MonkeyPatch) -> None:
    from coban import tmux

    ctx.ws.edit_config(lambda cfg: cfg.update(prompts={"approve": ["git status"]}))
    task = TaskService.add_task(ctx.store, "api", "Prompt changes")
    TaskService.set_status(ctx.store, task.id, "running", force=True, worktree=str(ctx.ws.root))
    run = SheepService.add_run(ctx.store, task.id, "removed-agent", "worker", "codex", "session")
    SheepService.update_run(ctx.store, run.id, target="s:w", state="working")
    monkeypatch.setattr(SheepService, "is_alive", lambda *args: True)
    screens = [_prompt_screen("codex", "git status")]
    monkeypatch.setattr(SheepService, "screen", lambda *args: screens[0])
    keys: list[tuple[str, ...]] = []
    monkeypatch.setattr(tmux, "send_keys", lambda target, *pressed: keys.append(pressed))
    action, = bubi.decide(BubiService.snapshot(ctx, SheepService.run(ctx.store, run.id), 1), P)
    screens[0] = _prompt_screen("codex", "git push")
    assert "changed" in BubiService.act(ctx, SheepService.run(ctx.store, run.id), action, P)
    assert not keys and PromptService.approvals(ctx)["count"] == 0


def test_bubi_pass_rearms_identical_prompt_after_menu_disappears(
    ctx: Ctx, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    from coban import tmux

    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    ctx.ws.edit_config(lambda cfg: cfg.update(prompts={"approve": ["git status"]}))
    task = TaskService.add_task(ctx.store, "api", "Repeated prompts")
    TaskService.set_status(ctx.store, task.id, "running", force=True, worktree=str(ctx.ws.root))
    run = SheepService.add_run(ctx.store, task.id, "removed-agent", "worker", "codex", "session")
    SheepService.update_run(ctx.store, run.id, target="s:w", state="working")
    monkeypatch.setattr(SheepService, "is_alive", lambda *args: True)
    screens = [_prompt_screen("codex", "git status")]
    monkeypatch.setattr(SheepService, "screen", lambda *args: screens[0])
    keys: list[tuple[str, ...]] = []
    monkeypatch.setattr(tmux, "send_keys", lambda target, *pressed: keys.append(pressed))
    BubiService.run_pass(ctx)
    BubiService.run_pass(ctx)
    assert keys == [("y",)]
    screens[0] = "Working"
    BubiService.run_pass(ctx)
    screens[0] = _prompt_screen("codex", "git status")
    BubiService.run_pass(ctx)
    assert keys == [("y",), ("y",)]
    assert PromptService.approvals(ctx)["count"] == 2
    screens[0] = _prompt_screen("codex", "python unknown.py")
    BubiService.run_pass(ctx)
    assert len(keys) == 2
    assert "no matching approve rule" in InboxService.inbox(ctx.store, kind="approval")[0].body


@pytest.mark.parametrize("runtime,binary", [("claude", "claude"), ("codex", "codex"),
                                            ("custom", "missing-agent")])
def test_missing_runtime_binary_blocks_task(
    ctx: Ctx, monkeypatch: pytest.MonkeyPatch, runtime: str, binary: str,
) -> None:
    import shutil

    (ctx.ws.root / "agents/dev.md").write_text(f"---\nruntime: {runtime}\n---\nWork\n")
    ctx.ws.edit_config(lambda cfg: cfg.setdefault("runtimes", {}).update(
        custom={"command": "missing-agent {prompt_file}"}))
    task = TaskService.add_task(ctx.store, "api", "Missing CLI", agent="dev")
    TaskService.set_status(ctx.store, task.id, "running", force=True, worktree=str(ctx.ws.root))
    run = SheepService.add_run(ctx.store, task.id, "dev", "worker", runtime, "session")
    directory = ctx.ws.runtime_dir / run.name
    directory.mkdir(parents=True)
    for name in ("system.md", "prompt.md"):
        (directory / name).write_text("work")
    monkeypatch.setattr(bubi.tmux, "ensure_session", lambda *args: None)
    monkeypatch.setattr(shutil, "which", lambda *args, **kwargs: None)
    BubiService.act(ctx, run, Action(ActionKind.LAUNCH), P)
    assert TaskService.task(ctx.store, task.id).status == "blocked"
    assert binary in InboxService.inbox(ctx.store, kind="bark")[0].body


def test_bubi_prunes_exited_prompt_reminder_state(
    ctx: Ctx, monkeypatch: pytest.MonkeyPatch,
) -> None:
    task = TaskService.add_task(ctx.store, "api", "Prompt timestamps")
    live = SheepService.add_run(ctx.store, task.id, "reviewer", "worker", "shell", "live")
    exited = SheepService.add_run(ctx.store, task.id, "reviewer", "worker", "shell", "exited")
    SheepService.update_run(ctx.store, exited.id, state="exited", ended_at=1)
    for run in (live, exited):
        ctx.store.put(f"bubi.prompt_seen_at.{run.id}", "123")
        ctx.store.put(f"bubi.prompt_answered_at.{run.id}", "124")
        ctx.store.put(f"bubi.prompt_reminded.{run.id}", "1")
    TaskService.set_status(ctx.store, task.id, "running", force=True)
    directory = ctx.ws.runtime_dir / live.name
    directory.mkdir(parents=True)
    for name in ("system.md", "prompt.md"):
        (directory / name).write_text("work")

    def deny_tmux(*args: Any) -> None:
        raise PermissionError("tmux unavailable")

    monkeypatch.setattr(bubi.tmux, "ensure_session", deny_tmux)
    BubiService.run_pass(ctx)
    assert ctx.store.get(f"bubi.prompt_seen_at.{exited.id}") is None
    assert ctx.store.get(f"bubi.prompt_answered_at.{exited.id}") is None
    assert ctx.store.get(f"bubi.prompt_reminded.{exited.id}") is None
    assert ctx.store.get(f"bubi.prompt_seen_at.{live.id}") == "123"
    assert ctx.store.get(f"bubi.prompt_answered_at.{live.id}") == "124"
    assert ctx.store.get(f"bubi.prompt_reminded.{live.id}") == "1"


@pytest.mark.parametrize("role", ["worker", "reviewer"])
def test_bubi_trust_barks_once_then_blocks_on_exit(
    ctx: Ctx, monkeypatch: pytest.MonkeyPatch, role: str,
) -> None:
    task = TaskService.add_task(ctx.store, "api", "Needs trust")
    TaskService.set_status(ctx.store, task.id,
                           "in_review" if role == "reviewer" else "running", force=True)
    run = SheepService.add_run(ctx.store, task.id, "removed-agent", role, "claude", "session")
    SheepService.update_run(ctx.store, run.id, target="s:w", state="starting", started_at=1)
    screen = [(Path(__file__).parent / "fixtures/prompts/claude-trust.txt").read_text()]
    alive = [True]
    monkeypatch.setattr(SheepService, "is_alive", lambda *args: alive[0])
    monkeypatch.setattr(SheepService, "screen", lambda *args: screen[0])
    monkeypatch.setattr(bubi.tmux, "window_exists", lambda *args: False)
    monkeypatch.setattr(bubi.tmux, "is_alive", lambda *args: False)
    sent: list[str] = []
    monkeypatch.setattr(SheepService, "send", lambda ctx, run, text: sent.append(text))
    monkeypatch.setattr(bubi.tmux, "send_keys", lambda *args: sent.append("keys"))
    InboxService.queue_message(ctx, run, "queued answer")
    BubiService.run_pass(ctx)
    screen[0] = screen[0].replace("❯ No, exit", "No, exit").replace(
        "  Yes, I trust this folder", "❯ Yes, I trust this folder")
    BubiService.run_pass(ctx)
    bark, = InboxService.inbox(ctx.store, kind="bark")
    repo = ctx.ws.project_path(ctx.cfg.project("api"))
    assert str(repo) in bark.body and "owner" in bark.body
    assert f"run `claude` in {repo} and choose Yes, I trust this folder" in bark.body
    assert not sent
    alive[0] = False
    BubiService.run_pass(ctx)
    assert TaskService.task(ctx.store, task.id).status == "blocked"
    assert SheepService.run(ctx.store, run.id).state == "exited"
    assert SheepService.run(ctx.store, run.id).respawns == 0
    assert "exited at trust prompt" in InboxService.inbox(ctx.store, kind="bark")[-1].body


@pytest.mark.parametrize("runtime,alive,exit_message", [
    ("claude", True, ""),
    ("codex", True, ""),
    ("claude", False, ""),
    ("codex", False, ""),
    ("claude", False, "Claude Code didn’t start because this folder isn’t trusted."),
])
def test_bubi_handles_folder_trust_on_first_observation(
    ctx: Ctx, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, runtime: str, alive: bool, exit_message: str,
) -> None:
    task = TaskService.add_task(ctx.store, "api", "Needs folder trust")
    worktree = tmp_path / "linked"
    TaskService.update_task(ctx.store, task.id, worktree=str(worktree))
    TaskService.set_status(ctx.store, task.id, "in_review", force=True)
    run = SheepService.add_run(ctx.store, task.id, "reviewer", "reviewer", runtime, "session")
    SheepService.update_run(ctx.store, run.id, target="s:w", state="starting", started_at=time.time())
    screen = (
        (Path(__file__).parent / "fixtures/prompts/claude-trust.txt").read_text()
        if runtime == "claude" else (
            "Folder access\n\nTrust this folder? Codex can read, edit, and run files here, subject to\n"
            "your permission settings.\n\n› 1. Trust and continue\n  2. Quit\n\n"
            "enter continue · esc quit"
        )
    )
    if not alive:
        screen = (exit_message or screen) + "\nPane is dead (status 0)"
    monkeypatch.setattr(SheepService, "is_alive", lambda *args: alive)
    monkeypatch.setattr(SheepService, "screen", lambda *args: screen)
    monkeypatch.setattr(bubi.tmux, "window_exists", lambda *args: False)
    sent: list[str] = []
    monkeypatch.setattr(bubi.tmux, "send_keys", lambda *args: sent.append("keys"))
    monkeypatch.setattr(SheepService, "send", lambda *args: sent.append("message"))

    BubiService.run_pass(ctx)

    bark, = InboxService.inbox(ctx.store, kind="bark")
    assert ("folder trust needs the owner" if alive else "exited at trust prompt") in bark.body
    folder = ctx.ws.project_path(ctx.cfg.project("api")) if runtime == "claude" else worktree
    assert f"run `{runtime}` in {folder} and choose" in bark.body
    assert TaskService.task(ctx.store, task.id).status == ("in_review" if alive else "blocked")
    assert not sent
    assert SheepService.run(ctx.store, run.id).respawns == 0


@pytest.mark.parametrize("workspace_state", [True, False])
def test_bubi_reports_directory_trust_for_stalled_reviewer(
    ctx: Ctx, monkeypatch: pytest.MonkeyPatch, workspace_state: bool,
) -> None:
    task = TaskService.add_task(ctx.store, "api", "Needs directory trust")
    TaskService.set_status(ctx.store, task.id, "in_review", force=True)
    run = SheepService.add_run(ctx.store, task.id, "removed-agent", "reviewer", "claude", "session")
    SheepService.update_run(ctx.store, run.id, target="s:w", state="idle", started_at=1, nudges=3)
    path = ctx.ws.state_dir if workspace_state else ctx.ws.root.parent / "other"
    screen = (Path(__file__).parent / "fixtures/prompts/claude-add-dir.txt").read_text()
    screen = screen.replace("/home/owner/coban-ws/.coban", str(path))
    alive = [True]
    monkeypatch.setattr(SheepService, "is_alive", lambda *args: alive[0])
    monkeypatch.setattr(SheepService, "screen", lambda *args: screen)
    monkeypatch.setattr(bubi.tmux, "window_exists", lambda *args: False)
    sent: list[str] = []
    monkeypatch.setattr(SheepService, "send", lambda *args: sent.append("message"))
    monkeypatch.setattr(bubi.tmux, "send_keys", lambda *args: sent.append("keys"))

    BubiService.run_pass(ctx)
    BubiService.run_pass(ctx)
    bark, = InboxService.inbox(ctx.store, kind="bark")
    assert str(path) in bark.body and "directory trust" in bark.body
    assert TaskService.task(ctx.store, task.id).status == "in_review"
    assert not sent

    alive[0] = False
    BubiService.run_pass(ctx)
    assert TaskService.task(ctx.store, task.id).status == "blocked"
    assert str(path) in InboxService.inbox(ctx.store, kind="bark")[-1].body


def test_bubi_barks_once_for_codex_hooks_trust(ctx: Ctx, monkeypatch: pytest.MonkeyPatch) -> None:
    task = TaskService.add_task(ctx.store, "api", "Needs hook review")
    TaskService.set_status(ctx.store, task.id, "running", force=True)
    run = SheepService.add_run(ctx.store, task.id, "dev", "worker", "codex", "session")
    SheepService.update_run(ctx.store, run.id, target="s:w", state="starting", started_at=1)
    screen = [
        "  Hooks need review\n"
        "  2 hooks are new or changed.\n"
        "  Hooks can run outside the sandbox\n"
        "  after you trust them.\n\n\n"
        "› 1. Review hooks\n"
        "  2. Trust all and continue\n"
        "  3. Continue without trusting (hooks\n"
        "     won't run)\n\n"
        "  enter confirm · esc skip"
    ]
    alive = [True]
    monkeypatch.setattr(SheepService, "is_alive", lambda *args: alive[0])
    monkeypatch.setattr(SheepService, "screen", lambda *args: screen[0])
    monkeypatch.setattr(bubi.tmux, "window_exists", lambda *args: False)
    keys: list[tuple[str, ...]] = []
    monkeypatch.setattr(bubi.tmux, "send_keys", lambda target, *pressed: keys.append(pressed))

    state = BubiService.snapshot(ctx, SheepService.run(ctx.store, run.id), 100)
    assert state.prompt_kind == "trust" and not state.approve_keys
    BubiService.run_pass(ctx)
    screen[0] = (screen[0].replace("› 1.", "  1.").replace("  2. Trust", "› 2. Trust")
                 .replace("sandbox\n  after", "sandbox after").replace("(hooks\n     won't", "(hooks won't"))
    BubiService.run_pass(ctx)
    bark, = InboxService.inbox(ctx.store, kind="bark")
    assert "Codex hook trust needs the owner" in bark.body and not keys
    assert not get_runtime("codex", ctx.cfg).pending_prompt(screen[0] + "\n› Ask Codex to do anything")
    alive[0] = False
    BubiService.run_pass(ctx)
    assert TaskService.task(ctx.store, task.id).status == "blocked"
    assert "Codex exited at hook trust" in InboxService.inbox(ctx.store, kind="bark")[-1].body


@pytest.mark.parametrize("trust", [True, False])
def test_bubi_holds_queued_answers_until_prompt_disappears(
    ctx: Ctx, monkeypatch: pytest.MonkeyPatch, trust: bool,
) -> None:
    task = TaskService.add_task(ctx.store, "api", "Queued answer")
    TaskService.set_status(ctx.store, task.id, "running", force=True)
    run = SheepService.add_run(ctx.store, task.id, "removed-agent", "worker", "claude", "session")
    SheepService.update_run(ctx.store, run.id, target="s:w", state="working", prompted_at=1)
    screen = [(Path(__file__).parent / "fixtures/prompts/claude-trust.txt").read_text()
              if trust else _prompt_screen("claude", "unknown")]
    monkeypatch.setattr(SheepService, "is_alive", lambda *args: True)
    monkeypatch.setattr(SheepService, "screen", lambda *args: screen[0])
    monkeypatch.setattr(bubi.tmux, "window_exists", lambda *args: False)
    sent: list[str] = []
    monkeypatch.setattr(SheepService, "send", lambda ctx, run, text: sent.append(text))
    item = InboxService.queue_message(ctx, run, "answer")
    BubiService.run_pass(ctx)
    assert not sent
    assert InboxService.inbox_item(ctx.store, item.id).status == "answered"
    screen[0] = "Working"
    BubiService.run_pass(ctx)
    assert not sent
    screen[0] = "❯"
    monkeypatch.setattr(bubi.time, "sleep", lambda seconds: None)

    def send(ctx: Ctx, run: Rec, text: str) -> None:
        sent.append(text)
        screen[0] = text + "\nWorking (esc to interrupt)"

    monkeypatch.setattr(SheepService, "send", send)
    BubiService.run_pass(ctx)
    assert sent == ["answer"]
    assert InboxService.inbox_item(ctx.store, item.id).status == "delivered"


def test_bubi_keeps_current_model(ctx: Ctx, monkeypatch: pytest.MonkeyPatch) -> None:
    from tests.test_inbox import MODEL_MENU, _worker

    run = _worker(ctx)
    monkeypatch.setattr(SheepService, "is_alive", lambda *args: True)
    monkeypatch.setattr(SheepService, "screen", lambda *args: MODEL_MENU)
    keys: list[tuple[str, ...]] = []
    monkeypatch.setattr(bubi.tmux, "send_keys", lambda target, *pressed: keys.append(pressed))
    action, = decide(BubiService.snapshot(ctx, run, run.started_at + 1), P)
    assert action.kind == "keep_model"
    BubiService.act(ctx, run, action, P)
    assert keys == [("2",)]
    assert not InboxService.inbox(ctx.store, kind="bark")
    # If the popup changes before action, no key is sent.
    monkeypatch.setattr(SheepService, "screen", lambda *args: "›")
    BubiService.act(ctx, run, action, P)
    assert keys == [("2",)]
    assert "Switch" in InboxService.screen_menu(ctx, run, MODEL_MENU)


@pytest.mark.parametrize("source", ["screen", "settings", "turn"])
def test_bubi_barks_on_model_drift_once(
    ctx: Ctx, monkeypatch: pytest.MonkeyPatch, source: str,
) -> None:
    from tests.test_inbox import _worker

    run = _worker(ctx)
    directory = ctx.ws.runtime_dir / run.name
    directory.mkdir(parents=True)
    (directory / "launch.sh").write_text("exec codex -m gpt-6.1-sol -s workspace-write")
    screen = "›\nGPT-6-Luna medium · /worktree" if source == "screen" else "›"
    if source != "screen":
        path = directory / "rollout.jsonl"
        record = ({"type": "event_msg", "payload": {"type": "thread_settings_applied",
                  "thread_settings": {"model": "gpt-6-luna"}}} if source == "settings" else
                  {"type": "turn_context", "payload": {"model": "gpt-6-luna"}})
        path.write_text(json.dumps(record) + "\n")
        run = SheepService.update_run(ctx.store, run.id, usage_path=str(path))
    monkeypatch.setattr(SheepService, "is_alive", lambda *args: True)
    monkeypatch.setattr(SheepService, "screen", lambda *args: screen)
    action, = decide(BubiService.snapshot(ctx, run, run.started_at + 1), P)
    assert action.kind == "bark_model"
    BubiService.act(ctx, run, action, P)
    assert "gpt-6.1-sol" in InboxService.inbox(ctx.store, kind="bark")[0].body
    assert decide(BubiService.snapshot(ctx, run, run.started_at + 2), P) == []


CAPACITY_ERROR = "Selected model is at capacity. Please try a different model."
RECONNECTING = "• Reconnecting... 4/5 (24m 18s • esc to interrupt)"


@pytest.mark.parametrize("stuck_screen,error,configured_after", [
    (f"{RECONNECTING}\n  └ {CAPACITY_ERROR}", CAPACITY_ERROR, None),
    (f"■ {CAPACITY_ERROR}\n\n› Ask Codex to do anything", CAPACITY_ERROR, None),
    (RECONNECTING, RECONNECTING.removeprefix("• "), "30s"),
    ("■ Model unavailable. Please try a different model.\n\n›",
     "Model unavailable. Please try a different model.", None),
], ids=["retry-with-error", "idle-error", "retry-with-custom-delay", "idle-error-alternate"])
def test_bubi_barks_once_per_codex_stall(
    ctx: Ctx, monkeypatch: pytest.MonkeyPatch, stuck_screen: str, error: str, configured_after: str | None,
) -> None:
    from tests.test_inbox import _worker

    if configured_after:
        ctx.ws.edit_config(lambda cfg: cfg["bubi"].update(stuck_after=configured_after))
    run = _worker(ctx)
    screen = stuck_screen.replace("4/5", "3/5")
    now = run.started_at
    monkeypatch.setattr(bubi.time, "time", lambda: now)
    monkeypatch.setattr(bubi.tmux, "is_alive", lambda target: False)
    monkeypatch.setattr(SheepService, "is_alive", lambda *args: True)
    monkeypatch.setattr(SheepService, "screen", lambda *args: screen)
    monkeypatch.setattr(SheepService, "last_output_at", lambda *args: now)
    sent: list[str] = []
    monkeypatch.setattr(SheepService, "send", lambda ctx, run, message: sent.append(message))

    threshold = 30 if configured_after else 180
    minutes = "0.5" if configured_after else "3"
    BubiService.run_pass(ctx)
    screen = stuck_screen
    now += threshold - 1
    BubiService.run_pass(ctx)
    assert not InboxService.inbox(ctx.store, kind="bark")
    now += 1
    BubiService.run_pass(ctx)
    bark, = InboxService.inbox(ctx.store, kind="bark")
    assert bark.body == (
        f'{run.name} (T-{run.task_id}) has been stuck on "{error}" for {minutes} min. '
        "Stop and retry it, or switch the agent's model."
    )

    screen = f"■ {CAPACITY_ERROR}\n\n› Ask Codex to do anything"
    now += threshold
    BubiService.run_pass(ctx)
    assert len(InboxService.inbox(ctx.store, kind="bark")) == 1
    assert not sent

    for healthy in ("• Working (12s • esc to interrupt)", "• Finished the change.\n\n›"):
        screen = f"■ {CAPACITY_ERROR}\n\n{healthy}"
        BubiService.run_pass(ctx)
        now += threshold
        BubiService.run_pass(ctx)
        assert len(InboxService.inbox(ctx.store, kind="bark")) == 1

    screen = stuck_screen
    BubiService.run_pass(ctx)
    assert len(InboxService.inbox(ctx.store, kind="bark")) == 1
    now += threshold
    BubiService.run_pass(ctx)
    assert len(InboxService.inbox(ctx.store, kind="bark")) == 2


@pytest.mark.parametrize("answered", [False, True])
def test_bubi_answered_then_idle_nudges_despite_terminal_repaints(
    ctx: Ctx, monkeypatch: pytest.MonkeyPatch, answered: bool,
) -> None:
    from tests.test_inbox import _worker

    run = _worker(ctx)
    item = InboxService.ask(ctx, run, "Continue?")
    if answered:
        InboxService.update_inbox(
            ctx.store, item.id, status="delivered", reply="yes", delivered_at=100)
    SheepService.update_run(ctx.store, run.id, last_activity_at=100, started_at=1)
    run = SheepService.run(ctx.store, run.id)
    monkeypatch.setattr(SheepService, "is_alive", lambda *args: True)
    monkeypatch.setattr(SheepService, "screen", lambda *args: "› Ask Codex to do anything")
    monkeypatch.setattr(SheepService, "last_output_at", lambda *args: 250)
    assert [a.kind for a in decide(BubiService.snapshot(ctx, run, 250), P)] == (
        ["nudge"] if answered else [])


@pytest.mark.parametrize("busy", [False, True], ids=["synthetic-idle", "captured-busy"])
def test_bubi_agy_ignores_terminal_repaints_when_idle(
    ctx: Ctx, monkeypatch: pytest.MonkeyPatch, busy: bool,
) -> None:
    """Bubi treats agy's live composer as quiet only when the turn is idle."""
    from tests.test_inbox import _AGY_SPINNER_SCREEN, _agy_screen, _worker

    run = _worker(ctx, "agy")
    run = SheepService.update_run(ctx.store, run.id, state="working", last_activity_at=100, started_at=1)
    screen = _AGY_SPINNER_SCREEN if busy else _agy_screen(
        "▸ Continue (alt+m to send immediately)", header="● Done.\n",
    )
    monkeypatch.setattr(SheepService, "is_alive", lambda *args: True)
    monkeypatch.setattr(SheepService, "screen", lambda *args: screen)
    monkeypatch.setattr(SheepService, "last_output_at", lambda *args: 250)
    assert [action.kind for action in decide(BubiService.snapshot(ctx, run, 250), P)] == (
        [] if busy else ["nudge"]
    )


@pytest.mark.parametrize("runtime", ["agy", "claude", "codex"])
def test_bubi_nudges_workers_with_their_submission_instructions(
    ctx: Ctx, project_repo: Path, monkeypatch: pytest.MonkeyPatch, runtime: str,
) -> None:
    run, _ = _outbox_worker(ctx, project_repo, runtime)
    idle_since = time.time() - P.idle_after - 1
    run = SheepService.update_run(
        ctx.store, run.id, state="idle", started_at=idle_since, last_activity_at=idle_since,
    )
    sent: list[str] = []
    monkeypatch.setattr(TmuxRuntime, "is_alive", lambda self, handle: True)
    monkeypatch.setattr(TmuxRuntime, "screen", lambda self, handle, lines=60: "❯")
    monkeypatch.setattr(TmuxRuntime, "send", lambda self, handle, text: sent.append(text))

    BubiService.act(ctx, run, Action(ActionKind.NUDGE), P)

    message, = sent
    assert "coban task done --summary" in message
    expected = "commit and run" if runtime == "codex" else "Do not stage or commit"
    assert expected in message


@pytest.mark.parametrize("registered", [False, True])
def test_bubi_barks_when_keep_model_option_is_ambiguous(
    ctx: Ctx, project_repo: Path, monkeypatch: pytest.MonkeyPatch, registered: bool,
) -> None:
    from tests.test_inbox import _worker

    run = _outbox_worker(ctx, project_repo)[0] if registered else _worker(ctx)
    flock = bubi.fcntl.flock

    def nonblocking_flock(file: IO[str], operation: int) -> None:
        # Fail immediately if the fallback tries to acquire its own lock again.
        flock(file, operation | bubi.fcntl.LOCK_NB)

    monkeypatch.setattr(bubi.fcntl, "flock", nonblocking_flock)
    screen = "Approaching rate limits\nSwitch to gpt-6-luna?\nPress enter to confirm"
    monkeypatch.setattr(SheepService, "is_alive", lambda *args: True)
    monkeypatch.setattr(SheepService, "screen", lambda *args: screen)
    monkeypatch.setattr(bubi.tmux, "send_keys", lambda *args: pytest.fail("accepted switch"))
    action, = decide(BubiService.snapshot(ctx, run, run.started_at + 1), P)
    assert action.kind == ActionKind.KEEP_MODEL
    BubiService.act(ctx, run, action, P)
    assert "waiting on a prompt" in InboxService.inbox(ctx.store, kind="bark")[0].body


@pytest.mark.parametrize("screen", [
    "Approaching rate limits\n› 1. Switch to gpt-6-luna\n2. Keep current model\n"
    "enter select · esc back",
    _prompt_screen("codex", "unknown command"), "Working (esc to interrupt)\n›",
])
def test_bubi_delivers_queued_codex_answer_while_working_but_waits_for_menus(
    ctx: Ctx, monkeypatch: pytest.MonkeyPatch, screen: str, tmp_path: Path,
) -> None:
    from tests.test_inbox import _worker

    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    run = _worker(ctx)
    screens = [screen]
    sent: list[str] = []
    monkeypatch.setattr(SheepService, "is_alive", lambda *args: True)
    monkeypatch.setattr(SheepService, "screen", lambda *args: screens[0])
    monkeypatch.setattr(bubi.tmux, "window_exists", lambda *args: False)
    monkeypatch.setattr(bubi.tmux, "send_keys", lambda *args: None)
    monkeypatch.setattr(bubi.time, "sleep", lambda seconds: None)

    def send(ctx: Ctx, run: Rec, text: str) -> None:
        sent.append(text)
        screens[0] = text + "\nWorking (esc to interrupt)"

    monkeypatch.setattr(SheepService, "send", send)
    item = InboxService.queue_message(ctx, run, "continue")
    BubiService.run_pass(ctx)
    working = "esc to interrupt" in screen
    assert sent == (["continue"] if working else [])
    assert InboxService.inbox_item(ctx.store, item.id).status == ("delivered" if working else "answered")
    screens[0] = "› Ask Codex to do anything"
    BubiService.run_pass(ctx)
    assert sent == ["continue"]
    assert InboxService.inbox_item(ctx.store, item.id).status == "delivered"


def test_bubi_agy_quota_lookup_uses_run_profile_not_agent(
    ctx: Ctx, project_repo: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    ctx.ws.edit_config(lambda config: config.update(
        profiles={
            "agy-opus": {"runtime": "agy", "model": "claude-opus-5-5"},
            "neon": {"runtime": "agy", "model": "gemini-4-hydrogen"},
        },
        defaults={"worker": "neon", "reviewer": "agy-opus"},
    ))
    (ctx.ws.root / "agents/dev.md").write_text("---\nrole: worker\nprofile: neon\n---\nWork\n")
    run, _ = _outbox_worker(ctx, project_repo)
    run = SheepService.update_run(ctx.store, run.id, runtime="agy", profile="agy-opus", prompted_at=1)

    tool = ctx.ws.bin_dir / "agy"
    tool.write_text("""#!/bin/sh
[ "$*" = 'usage --json' ] || exit 1
cat <<'EOF'
{
  "status": "SUCCESS", "command": {"data": {"groups": [
    {"name": "Gemini Models",
     "description": "Models within this group: Gemini 4 Hydrogen",
     "buckets": [{"window": "5h", "remaining_fraction": 0, "reset_time": "2026-12-04T21:11:00Z"}]},
    {"name": "Claude and GPT models",
     "description": "Models within this group: Claude Opus 5.5",
     "buckets": [{"window": "weekly", "remaining_fraction": 0, "reset_time": "2026-12-06T21:11:00Z"}]}
  ]}}
}
EOF
""")
    tool.chmod(0o755)
    monkeypatch.setenv("PATH", f"{ctx.ws.bin_dir}:{os.environ['PATH']}")
    monkeypatch.setattr(SheepService, "is_alive", lambda *args: True)

    try:
        with monkeypatch.context() as patch:
            patch.setenv("TZ", "UTC")
            time.tzset()
            now = time.mktime((2026, 12, 4, 17, 45, 0, 0, 0, -1))
            # Agent points to neon (Gemini), while run.profile is agy-opus (Claude group).
            patch.setattr(
                SheepService,
                "screen",
                lambda *args: "RESOURCE_EXHAUSTED (code 429): Individual quota reached.",
            )
            snap = BubiService.snapshot(ctx, run, now)
            assert snap.usage_reset_at == now + 185160

            # Still resolves by run.profile even if the agent file is deleted.
            (ctx.ws.root / "agents/dev.md").unlink()
            snap_missing_agent = BubiService.snapshot(ctx, run, now)
            assert snap_missing_agent.usage_reset_at == now + 185160

            # If run.profile is removed from coban.yaml, fall back to the pane footer.
            ctx.ws.edit_config(lambda config: config["profiles"].pop("agy-opus"))
            patch.setattr(
                SheepService,
                "screen",
                lambda *args: (
                    "RESOURCE_EXHAUSTED (code 429): Individual quota reached.\n"
                    "? for shortcuts   accept-edits · Gemini 4 Hydrogen · low"
                ),
            )
            snap_footer = BubiService.snapshot(ctx, run, now)
            assert snap_footer.usage_reset_at == now + 12360
    finally:
        time.tzset()
