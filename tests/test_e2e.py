"""End-to-end flock scenarios with `shell` sheep: real tmux, real git, no LLM."""

import json
import time
from pathlib import Path

import pytest

from coban import gitops
from coban.core.bubi import BubiService
from coban.core.context import Ctx
from coban.core.dispatch.service import DispatchService
from coban.core.inbox.service import InboxService
from coban.core.review.service import ReviewService
from coban.core.sheep.service import SheepService
from coban.core.tasks.service import TaskService
from coban.core.workflows.service import WorkflowService
from tests.conftest import git, set_config, wait_for, write_agent

pytestmark = [pytest.mark.e2e, pytest.mark.usefixtures("has_tmux")]

COMMIT_AND_FINISH = """git add -A && git commit -qm "work on $COBAN_TASK"
coban task done --summary "did $COBAN_TASK"
sleep 600"""


def auto_merge(ctx, **bubi_cfg):
    def edit(d):
        d["merge"]["auto"] = True
        d["bubi"].update(bubi_cfg)

    set_config(ctx, edit)


def status(ctx, task_id):
    return TaskService.task(ctx.store, task_id).status


def _wait_for_status(ctx: Ctx, task_id: int, expected: str = "merged") -> None:
    def poll() -> bool:
        BubiService.run_pass(ctx)
        return status(ctx, task_id) == expected

    wait_for(poll, 40, what=f"T-{task_id} {expected}")


def test_two_sheep_in_parallel_merge_cleanly(ctx: Ctx, project_repo: Path) -> None:
    auto_merge(ctx)
    write_agent(ctx.ws.root, "alpha", f'mkdir -p src/a && echo a > src/a/$COBAN_TASK.txt\n'
                f'{COMMIT_AND_FINISH}', owns=["src/a/**"])
    write_agent(ctx.ws.root, "beta", f'mkdir -p src/b && echo b > src/b/$COBAN_TASK.txt\n'
                f'{COMMIT_AND_FINISH}', owns=["src/b/**"])
    t1 = TaskService.create(ctx, "api", "Alpha work", agent="alpha")
    t2 = TaskService.create(ctx, "api", "Beta work", agent="beta")
    started = DispatchService.dispatch(ctx, [t1.id, t2.id])
    assert sum(n.endswith("started") for n in started) == 2, started

    _wait_for_status(ctx, t1.id)
    _wait_for_status(ctx, t2.id)
    assert (project_repo / "src/a/T-1.txt").exists() and (project_repo / "src/b/T-2.txt").exists()
    log = git(project_repo, "log", "--oneline")
    assert "work on T-1" in log and "work on T-2" in log
    assert git(project_repo, "rev-list", "--merges", "main") == ""
    assert DispatchService.task_claims(ctx.store, t1.id) == []
    assert DispatchService.task_claims(ctx.store, t2.id) == []
    assert not (ctx.ws.worktrees_dir / "api" / "T-1").exists()
    assert "coban/T-1" not in git(project_repo, "branch")
    reviews = ReviewService.reviews(ctx.store, t1.id)
    assert [r.verdict for r in reviews] == ["approve"]


def test_overlapping_claims_wait_their_turn(ctx: Ctx, project_repo: Path) -> None:
    auto_merge(ctx)
    write_agent(ctx.ws.root, "dev", f'echo x >> src/app.py\n{COMMIT_AND_FINISH}',
                owns=["src/**"])
    t1 = TaskService.create(ctx, "api", "First", agent="dev")
    t2 = TaskService.create(ctx, "api", "Second", agent="dev")
    notes = DispatchService.dispatch(ctx, [t1.id, t2.id])
    assert sum(n.endswith("started") for n in notes) == 1
    assert "queued" in notes[-1] and "T-1" in notes[-1]
    _wait_for_status(ctx, t2.id)
    assert status(ctx, t1.id) == "merged"
    assert (project_repo / "src/app.py").read_text().count("x") == 2


def test_out_of_claim_edit_blocks_merge(ctx: Ctx, project_repo: Path) -> None:
    def edit(d):
        d["merge"]["auto"] = True
        d["ownership"] = "strict"

    set_config(ctx, edit)
    write_agent(ctx.ws.root, "dev", f'echo sneaky >> docs/guide.md\n{COMMIT_AND_FINISH}',
                owns=["src/**"])
    t = TaskService.create(ctx, "api", "Sneaky", agent="dev")
    DispatchService.dispatch(ctx, t.id)
    _wait_for_status(ctx, t.id, "approved")
    wait_for(
        lambda: any("doesn't own" in i.body for i in InboxService.inbox(ctx.store, kind="bark")),
        what="ownership bark")
    assert "sneaky" not in (project_repo / "docs/guide.md").read_text()


def test_failing_checks_send_work_back(ctx: Ctx, project_repo: Path) -> None:
    auto_merge(ctx)

    def edit(d):
        d["projects"][0]["checks"] = ["test -f src/ok.txt"]

    set_config(ctx, edit)
    script = """echo first > src/x.txt
git add -A && git commit -qm first
coban task done --summary first
read -r line
echo ok > src/ok.txt
""" + COMMIT_AND_FINISH
    write_agent(ctx.ws.root, "dev", script, owns=["src/**"])
    t = TaskService.create(ctx, "api", "Needs a fix", agent="dev")
    DispatchService.dispatch(ctx, t.id)
    _wait_for_status(ctx, t.id)
    verdicts = [r.verdict for r in ReviewService.reviews(ctx.store, t.id)]
    assert verdicts == ["changes", "approve"]
    assert TaskService.task(ctx.store, t.id).review_round == 1


def test_ask_and_reply(ctx: Ctx, project_repo: Path) -> None:
    auto_merge(ctx)
    script = """coban ask "Which database?"
read -r answer
echo "$answer" > src/answer.txt
""" + COMMIT_AND_FINISH
    write_agent(ctx.ws.root, "dev", script, owns=["src/**"])
    t = TaskService.create(ctx, "api", "Pick a db", agent="dev")
    DispatchService.dispatch(ctx, t.id)
    q = wait_for(lambda: InboxService.inbox(ctx.store, kind="ask"), 20, what="question")[0]
    assert q.body == "Which database?"
    assert SheepService.run(ctx.store, q.run_id).state == "waiting_on_coban"
    assert InboxService.reply(ctx, q.id, "postgres").startswith("delivered")
    _wait_for_status(ctx, t.id)
    assert "postgres" in (project_repo / "src/answer.txt").read_text()


def test_bubi_nudges_a_quiet_sheep(ctx: Ctx, project_repo: Path) -> None:
    auto_merge(ctx, idle_after=1)
    script = """echo "thinking..."
read -r nudge
echo done > src/n.txt
""" + COMMIT_AND_FINISH
    write_agent(ctx.ws.root, "dev", script, owns=["src/**"])
    t = TaskService.create(ctx, "api", "Lazy", agent="dev")
    DispatchService.dispatch(ctx, t.id)
    time.sleep(2.5)
    lines = BubiService.run_pass(ctx)
    assert any(line.startswith("nudge") for line in lines), lines
    _wait_for_status(ctx, t.id)
    assert ctx.store.q("SELECT nudges FROM runs WHERE agent='dev'")[0].nudges == 1


def test_bubi_stops_a_runaway_sheep(ctx):
    auto_merge(ctx, max_runtime=1, grace=0)
    write_agent(ctx.ws.root, "dev", "trap '' INT\nwhile true; do echo busy; sleep 0.2; done",
                owns=["src/**"])
    t = TaskService.create(ctx, "api", "Forever", agent="dev")
    DispatchService.dispatch(ctx, t.id)
    time.sleep(1.5)
    first = BubiService.run_pass(ctx)
    assert any(line.startswith("interrupt") for line in first), first
    second = BubiService.run_pass(ctx)
    assert any(line.startswith("stop_limit") for line in second), second
    assert status(ctx, t.id) == "blocked"
    assert any("I stopped" in i.body for i in InboxService.inbox(ctx.store, kind="bark"))
    assert SheepService.live_runs(ctx.store) == []


def test_bubi_respawns_a_dead_sheep_once(ctx):
    write_agent(ctx.ws.root, "dev", "exit 1", owns=["src/**"])
    t = TaskService.create(ctx, "api", "Crashy", agent="dev")
    DispatchService.dispatch(ctx, t.id)
    time.sleep(1)
    assert any(line.startswith("respawn") for line in BubiService.run_pass(ctx))
    time.sleep(1)
    assert any(line.startswith("fail") for line in BubiService.run_pass(ctx))
    assert status(ctx, t.id) == "failed"


def test_workflow_creates_dependent_tasks(ctx):
    write_agent(ctx.ws.root, "backend", "sleep 1", owns=["src/**"])
    write_agent(ctx.ws.root, "qa", "sleep 1", owns=["tests/**"])
    created = WorkflowService.run(ctx, "feature", "api", "rate limiting")
    assert [t.title for t in created] == ["Build: rate limiting", "Test: rate limiting"]
    assert created[1].depends_on == [created[0].id]
    assert [t.id for t in TaskService.ready_tasks(ctx.store)] == [created[0].id]


def test_project_clone_and_sync(ctx: Ctx, project_repo: Path, tmp_path: Path) -> None:
    from coban.core.projects.service import ProjectService

    p = ProjectService.add(ctx, name="api2", url=str(project_repo))
    clone = ctx.ws.project_path(p)
    assert gitops.is_repo(clone) and p.target == "main"
    assert any("api2: fetched" in line for line in ProjectService.sync(ctx))


def test_sandboxed_sheep_checks_and_review_are_deferred_to_bubi(
    ctx: Ctx, project_repo: Path,
) -> None:
    """Checks and review run in Bubi's environment, outside the sheep's sandbox."""
    auto_merge(ctx)
    set_config(ctx, lambda cfg: cfg["projects"][0].update(checks=[
        'test "$UV_CACHE_DIR" != /proc/uv-cache && '
        'tmux -L "$COBAN_TMUX_SOCKET" has-session',
    ]))
    write_agent(ctx.ws.root, "dev", """echo y > src/y.txt
git add -A && git commit -qm y
TMUX_TMPDIR=/proc UV_CACHE_DIR=/proc/uv-cache coban task done --summary sandboxed
sleep 600""", owns=["src/**"])
    t = TaskService.create(ctx, "api", "Sandboxed", agent="dev")
    DispatchService.dispatch(ctx, t.id)
    wait_for(lambda: status(ctx, t.id) == "in_review", 20, what="in review")
    assert SheepService.live_runs(ctx.store, t.id, role="reviewer") == []
    assert not any(e.kind == "review.checks" for e in ctx.store.events(task_id=t.id))
    assert any(line.startswith("review") for line in BubiService.run_pass(ctx))
    _wait_for_status(ctx, t.id)
    checks = [e for e in ctx.store.events(task_id=t.id) if e.kind == "review.checks"]
    assert [json.loads(e.data)["passed"] for e in checks] == [True]
    assert TaskService.task(ctx.store, t.id).review_round == 0
