"""Shared builders for module tests."""

from pathlib import Path

from coban import gitops
from coban.core.context import Ctx
from coban.core.dispatch.service import DispatchService
from coban.core.tasks.service import TaskService
from coban.runtimes.base import LaunchSpec
from coban.store import Rec
from tests.conftest import git


def _approved_merge_task(ctx: Ctx, repo: Path) -> Rec:
    task = TaskService.create(ctx, "api", "feat(api): add endpoint", owns=["src/**"])
    wt = ctx.ws.worktrees_dir / "api" / f"T-{task.id}"
    branch = f"coban/T-{task.id}"
    base = git(repo, "rev-parse", "HEAD")
    gitops.worktree_add(repo, wt, branch, "main")
    (wt / "src/app.py").write_text("print('endpoint')\n")
    git(wt, "add", "src/app.py")
    git(wt, "commit", "-qm", "feat(api): add endpoint")
    DispatchService.add_claims(ctx.store, task.id, "api", ["src/**"])
    return TaskService.set_status(ctx.store, task.id, "approved", force=True, worktree=str(wt),
                                branch=branch, base_commit=base)


def _prompt_screen(runtime: str, command: str = "git commit -m 'feat(api): add endpoint'") -> str:
    screen = (Path(__file__).parent / f"fixtures/prompts/{runtime}.txt").read_text()
    return screen.replace("git commit -m 'feat(api): add endpoint'", command)


def _spec(tmp_path, agent):
    return LaunchSpec(
        run_name="dev-1", session_id="sid", tmux_session="s", workdir=tmp_path,
        runtime_dir=tmp_path / "rt", log_path=tmp_path / "log", agent=agent,
        system_prompt="SYS", task_prompt="TASK", env={"COBAN_RUN": "dev-1"},
        coban_cmd="/py -m coban", writable_dirs=[tmp_path / "w"], remote_control=True,
    )
