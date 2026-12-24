"""The review gate: checks, ownership, reviewer sheep, verdicts."""

from __future__ import annotations

import fcntl
import json
import os
import re
import signal
import subprocess
import sys
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Any

from coban import gitops, install_stamp, ownership, prompt
from coban.core.context import Ctx
from coban.core.dispatch.service import DispatchService
from coban.core.errors import UserInputError
from coban.core.inbox.service import InboxService
from coban.core.review import crud
from coban.core.review.models import CheckResult, ReviewVerdict
from coban.core.review.types import ReviewDecision
from coban.core.sheep.service import SheepService
from coban.core.tasks.service import TaskService
from coban.locks import file_lock
from coban.store import Rec, StateError, Store, tid


@dataclass(frozen=True)
class OutboxVerdict:
    """The recorded verdict and any worker launch needed after its commit."""

    message: str
    worker_prompt: str | None = None


@dataclass(frozen=True)
class WorktreeChanges:
    """Git status entries relevant to the task and paths left behind."""

    entries: list[tuple[str, str]]
    left_out: list[str]

    @property
    def notice(self) -> str:
        """Report unowned files left out of the operation."""
        unowned = [path for path in self.left_out if not _is_generated(path)]
        return f"\nleft out (untracked, not owned): {', '.join(unowned)}" if unowned else ""


def _is_generated(path: str) -> bool:
    parts = Path(path).parts
    directories = parts if path.endswith("/") else parts[:-1]
    return (
        path.endswith(".pyc")
        or bool({"__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache"}.intersection(directories))
        or ("node_modules", ".cache") in zip(directories, directories[1:], strict=False)
    )


class ReviewService:
    """Own task completion, checks, review rounds and persisted verdicts."""

    @staticmethod
    def validate_worktree(ctx: Ctx, task: Rec) -> None:
        """Block a task before Git can follow a sheep's rewritten metadata."""
        try:
            ReviewService._validate_worktree(ctx, task)
        except gitops.GitError as exc:
            TaskService.set_status(ctx.store, task.id, "blocked", force=True)
            InboxService.bark(ctx, str(exc), task.id)
            raise UserInputError(str(exc)) from exc

    @staticmethod
    def _validate_worktree(ctx: Ctx, task: Rec) -> None:
        repo = ctx.ws.project_path(ctx.cfg.project(task.project))
        gitops.validate_worktree(DispatchService.worktree_path(task), repo)

    @staticmethod
    def task_done(ctx: Ctx, run: Rec, summary: str) -> str:
        """Queue checks and review for Bubi, outside the worker's sandbox."""
        return ReviewService._task_done(ctx, run, summary)

    @staticmethod
    def submit_outbox(ctx: Ctx, run: Rec, summary: str, head: str, request_id: str) -> str:
        """Queue the active worker's exact submission in the receipt transaction."""
        workers = SheepService.live_runs(ctx.store, run.task_id, role="worker")
        if not workers or workers[0].id != run.id:
            raise UserInputError("only the active worker can submit this task")
        return ReviewService._task_done(ctx, run, summary, head, request_id)

    @staticmethod
    def _task_done(
        ctx: Ctx, run: Rec, summary: str, head: str | None = None, request_id: str | None = None,
    ) -> str:
        task = TaskService.task(ctx.store, run.task_id)
        if run.role != "worker":
            raise UserInputError(
                "only the worker sheep can finish a task (reviewers use `coban review`)"
            )
        if task.status not in ("running", "changes_requested"):
            raise UserInputError(f"{tid(task.id)} is {task.status}, not running")
        if head is None:
            ReviewService.validate_worktree(ctx, task)
        else:
            ReviewService._validate_worktree(ctx, task)
        wt = DispatchService.worktree_path(task)
        host_commit = head is not None and request_id is not None and SheepService.host_commits(ctx, run)
        if host_commit:
            head = ReviewService._commit_on_host(ctx, task, wt, head, summary, f"{run.id}:{request_id}")
        changes = ReviewService.worktree_changes(
            wt,
            DispatchService.task_claims(ctx.store, task.id),
            DispatchService.other_claims(ctx, task.project, task.id),
            ctx.cfg.ownership,
        )
        if changes.entries:
            if host_commit:
                raise UserInputError("Worktree changed during submission. Run `coban task done` again.")
            raise UserInputError("commit your work first. Uncommitted: " + ", ".join(
                path for _, path in changes.entries[:10]
            ))
        if head is not None and gitops.rev(wt, "HEAD") != head:
            raise UserInputError("HEAD changed since submission. Run `coban task done` again.")
        from coban.core.shot.service import ShotService

        shots = ShotService.list_artifacts(ctx.ws.root, task.id)
        if shots:
            summary += ("\n\n" if summary else "") + "## Screenshots\n\n" + "\n".join(f"- {path}" for path in shots)
        with ctx.store.tx():
            ctx.store.put(f"review.checks.{task.id}", "null")
            ctx.store.put(f"review.submission.{task.id}", head or "")
            ctx.store.put(f"review.checked.{task.id}", "")
            ctx.store.put(f"review.approved.{task.id}", "")
            TaskService.update_task(ctx.store, task.id, summary=summary)
            SheepService.update_run(ctx.store, run.id, state="waiting_review")
            TaskService.set_status(ctx.store, task.id, "in_review")
        return (
            f"{tid(task.id)}: queued for checks and review; Bubi will start them on its next pass{changes.notice}"
        )

    @staticmethod
    def worktree_changes(
        wt: Path,
        owns: list[str],
        others: dict[int, list[str]] | None = None,
        mode: str = "strict",
    ) -> WorktreeChanges:
        """Read task changes without generated files or unowned untracked files."""
        status = gitops.git(wt, "status", "--porcelain=v2", "-z", "--untracked-files=all", "--no-renames")
        entries: list[tuple[str, str]] = []
        left_out: list[str] = []
        other_claims = others or {}
        for entry in status.split("\0")[:-1]:
            if entry.startswith("? "):
                code, path = "?", entry[2:]
            elif entry.startswith("1 "):
                fields = entry.split(" ", 8)
                code, path = fields[1], fields[-1]
            elif entry.startswith("u "):
                code, path = "u", entry.split(" ", 10)[-1]
            else:
                raise gitops.GitError("Unexpected Git status entry during worktree validation.")
            if _is_generated(path):
                left_out.append(path)
                continue
            if code == "?":
                decision = ownership.check_path(path, owns, other_claims, mode)
                if decision.action == "deny" and decision.owner is None:
                    left_out.append(path)
                    continue
            entries.append((code, path))
        return WorktreeChanges(entries, left_out)

    @staticmethod
    def _paths_to_stage(ctx: Ctx, task: Rec, wt: Path) -> tuple[list[str], list[str], list[str]]:
        claims = DispatchService.task_claims(ctx.store, task.id)
        others = DispatchService.other_claims(ctx, task.project, task.id)
        mode = ctx.cfg.ownership
        paths: list[str] = []
        deletions: list[str] = []
        to_claim: list[str] = []
        for status, path in ReviewService.worktree_changes(wt, claims, others, mode).entries:
            if status == "u":
                raise UserInputError("Resolve the unmerged Git changes before submitting.")
            if any(part in (".git", ".coban") or part.startswith(".coban-") for part in Path(path).parts):
                raise UserInputError(f"{path} is a Coban internal path and cannot be submitted.")
            if path.endswith("/"):
                raise UserInputError(f"{path} is a nested Git repository and cannot be submitted.")
            decision = ownership.check_path(path, claims, others, mode)
            if decision.action == "deny":
                raise UserInputError(decision.reason)
            if decision.action == "claim":
                to_claim.append(path)
            if status != "?" and status[1] == "D":
                deletions.append(path)
            paths.append(path)
        return paths, deletions, to_claim

    @staticmethod
    def _commit_on_host(ctx: Ctx, task: Rec, wt: Path, head: str, summary: str, submission: str) -> str:
        ref = f"refs/heads/{task.branch}"
        if gitops.git(wt, "symbolic-ref", "--quiet", "HEAD", check=False) != ref:
            raise UserInputError(f"The checkout is no longer on {task.branch}. Ask Çoban to restore the task branch.")
        note = f"coban task done {submission}"
        current = gitops.rev(wt, "HEAD")
        if current != head:
            # A Git ref update can outlive the outbox receipt transaction.
            if (gitops.git(wt, "log", "-g", "-1", "--format=%gs", ref) == note
                    and gitops.git(wt, "rev-parse", "--verify", "HEAD^", check=False) == head):
                return current
            raise UserInputError("HEAD changed since submission. Run `coban task done` again.")
        paths, deletions, to_claim = ReviewService._paths_to_stage(ctx, task, wt)
        if not paths:
            return head
        subject = summary.partition("\n")[0]
        if "\0" in summary or not re.fullmatch(r"[a-z][a-z0-9-]*(?:\([^\s()]+\))?!?: \S.*", subject):
            raise UserInputError("Use a Conventional Commit message in `coban task done --summary`.")
        with NamedTemporaryFile(dir=ctx.ws.state_dir) as message:
            message.write(summary.encode())
            message.flush()
            if (gitops.git(wt, "interpret-trailers", "--parse", "--", message.name)
                    or re.search(r"(?im)^(?:co-authored-by|generated (?:by|with))\b", summary)):
                raise UserInputError("Use a commit message without trailers or AI attribution.")
            if to_claim:
                DispatchService.add_claims(ctx.store, task.id, task.project, to_claim)
            if deletions:
                gitops.git(wt, "update-index", "--force-remove", "--", *deletions)
            changed = sorted(set(paths) - set(deletions))
            if changed:
                gitops.git(wt, "update-index", "--add", "--remove", "--", *changed)
            staged = gitops.git(wt, "diff", "--cached", "--name-status", "-z", "--no-renames", head)
            if not staged:
                return head
            staged_paths = set(staged.split("\0")[1::2])
            generated = sorted(path for path in staged_paths if _is_generated(path))
            if staged_paths - set(paths) - set(generated):
                raise UserInputError("The Git index changed during submission. Run `coban task done` again.")
            if generated:
                gitops.git(wt, "reset", "--quiet", head, "--", *(f":(literal){path}" for path in generated))
                if staged_paths == set(generated):
                    return head
            tree = gitops.git(wt, "write-tree")
            commit = gitops.git(wt, "commit-tree", tree, "-p", head, "-F", message.name)
        gitops.git(wt, "update-ref", "--no-deref", "--create-reflog", "-m", note, ref, commit, head)
        return commit

    @staticmethod
    def violations(ctx: Ctx, task: Rec, claim_unowned: bool = True) -> list[str]:
        """Check task changes since the target merge base and claim unowned paths in auto mode."""
        cfg = ctx.cfg
        target = cfg.project(task.project).target
        ReviewService.validate_worktree(ctx, task)
        wt = DispatchService.worktree_path(task)
        out = []
        committed = gitops.git(wt, "diff", "--name-only", "-z", f"{target}...HEAD").split("\0")[:-1]
        changes = ReviewService.worktree_changes(wt, DispatchService.task_claims(ctx.store, task.id))
        paths = {path for path in committed if not _is_generated(path)}
        paths.update(path for _, path in changes.entries)
        for f in sorted(paths):
            d = ownership.check_path(
                f,
                DispatchService.task_claims(ctx.store, task.id),
                DispatchService.other_claims(ctx, task.project, task.id),
                cfg.ownership,
            )
            if d.action == "claim" and claim_unowned:
                DispatchService.add_claims(ctx.store, task.id, task.project, [f])
            elif d.action == "deny":
                out.append(d.reason)
        return out

    @staticmethod
    def run_checks(
        cmds: list[str], cwd: Path, timeout: int,
        progress: Callable[[int, str], None] | None = None, pass_fds: tuple[int, ...] = (),
    ) -> CheckResult:
        """Run checks non-interactively until failure, retrying each signal crash once."""
        if not cmds:
            return CheckResult(True, "")
        lines, ok = [], True
        env = {**os.environ, "CI": "1", "npm_config_yes": "false"}
        for step, cmd in enumerate(cmds, 1):
            if not ok:
                lines.append(f"- `{cmd}`: skipped (earlier check failed)")
                continue
            if progress:
                progress(step, cmd)
            retry_note = ""
            try:
                p = subprocess.run(  # nosec B602 # Shell commands come only from workspace checks/setup config.
                    cmd, shell=True, cwd=cwd, capture_output=True, text=True, timeout=timeout,
                    stdin=subprocess.DEVNULL, env=env, pass_fds=pass_fds,
                )
                if p.returncode < 0 or p.returncode - 128 in signal.valid_signals():
                    retry_note = f" (retried after exit {p.returncode})"
                    p = subprocess.run(  # nosec B602 # Shell commands come only from workspace checks/setup config.
                        cmd, shell=True, cwd=cwd, capture_output=True, text=True, timeout=timeout,
                        stdin=subprocess.DEVNULL, env=env, pass_fds=pass_fds,
                    )
                passed, out = p.returncode == 0, (p.stdout + p.stderr).strip()
            except subprocess.TimeoutExpired:
                passed, out = False, f"timed out after {timeout}s"
            ok &= passed
            tail = "\n".join(out.splitlines()[-40:])
            lines.append(
                f"- `{cmd}`: {'passed' if passed else 'FAILED'}"
                + retry_note
                + ("" if passed else f"\n```\n{tail}\n```")
            )
        return CheckResult(ok, "\n".join(lines))

    @staticmethod
    def checks_status(ctx: Ctx, task: Rec) -> dict[str, Any] | None:
        """Read durable check progress for the task's current review round."""
        state = json.loads(ctx.store.get(f"review.checks.{task.id}", "null"))
        return state if state and state["round"] == task.review_round else None

    @staticmethod
    def _checks_locked(path: Path) -> bool:
        with path.open("a") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return True
        return False

    @staticmethod
    def _checks_stderr_tail(path: Path) -> str:
        try:
            with path.open("rb") as log:
                size = log.seek(0, os.SEEK_END)
                log.seek(max(0, size - 8192))
                tail = log.read().decode(errors="replace").strip()
        except OSError:
            return ""
        return "\n".join(tail.splitlines()[-40:])

    @staticmethod
    def _background_checks(ctx: Ctx, task: Rec, head: str) -> CheckResult | None:
        """Collect results or launch a checks worker with a retry budget per install."""
        # The launch lock makes capacity checks and lock handoff atomic across Bubi restarts.
        with file_lock(ctx.ws.state_dir / "checks-launch.lock"):
            state = ReviewService.checks_status(ctx, task)
            if state and state.get("finished"):
                return CheckResult(state["passed"], state["output"])
            lock_path = ctx.ws.state_dir / f"checks-{task.id}.lock"
            if ReviewService._checks_locked(lock_path):
                return None
            stamp = install_stamp()
            if stamp.endswith(":missing"):
                return None
            attempt = state["attempt"] + 1 if state and state.get("install_stamp") == stamp else 0
            stderr_path = ctx.ws.state_dir / f"checks-{task.id}.stderr.log"
            if state and attempt >= 2:
                output = "Project checks worker exited twice without a result."
                tail = ReviewService._checks_stderr_tail(stderr_path)
                if tail:
                    output += f"\n\nWorker stderr:\n{tail}"
                state.update(finished=True, passed=False, output=output)
                ctx.store.put(f"review.checks.{task.id}", json.dumps(state))
                ctx.store.event("review.checks", task.id, passed=False)
                return None
            active = sum(
                ReviewService._checks_locked(path)
                for path in ctx.ws.state_dir.glob("checks-*.lock") if path.name != "checks-launch.lock"
            )
            if active >= ctx.cfg.bubi.max_parallel_checks:
                return None
            project = ctx.cfg.project(task.project)
            state = {
                "task": tid(task.id), "round": task.review_round, "head": head,
                "attempt": attempt, "install_stamp": stamp,
                "step": 0, "total": len(project.checks), "command": None, "finished": False,
            }
            with lock_path.open("a") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX)
                ctx.store.put(f"review.checks.{task.id}", json.dumps(state))
                try:
                    with stderr_path.open("ab" if attempt else "wb") as stderr:
                        child = subprocess.Popen(
                            [sys.executable, "-c",
                             "from coban.core.review.service import ReviewService; "
                             "import sys; ReviewService.checks_worker(sys.argv[1], int(sys.argv[2]), int(sys.argv[3]))",
                             str(ctx.ws.root), str(task.id), str(lock.fileno())],
                            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=stderr,
                            start_new_session=True, pass_fds=(lock.fileno(),),
                        )
                except OSError:
                    if install_stamp() != stamp:
                        return None
                    state.update(finished=True, passed=False, output="Could not launch project checks worker.")
                    ctx.store.put(f"review.checks.{task.id}", json.dumps(state))
                    ctx.store.event("review.checks", task.id, passed=False)
                    return None
                # The child owns subsequent writes, including its PID, to avoid clobbering progress.
                ctx.store.event("review.checks_started", task.id, pid=child.pid)
            return None

    @staticmethod
    def checks_worker(root: str, task_id: int, lock_fd: int) -> None:
        """Run detached checks with a fresh store connection and an inherited task lock."""
        with os.fdopen(lock_fd) as lock:
            ctx = Ctx.open(Path(root), sync_markdown=False)
            key = f"review.checks.{task_id}"
            state = json.loads(ctx.store.get(key, "null"))
            if state is None:
                ctx.store.db.close()
                return
            try:
                task = TaskService.task(ctx.store, task_id)
                project = ctx.cfg.project(task.project)
                state["pid"] = os.getpid()

                def progress(step: int, command: str) -> None:
                    state.update(step=step, command=command)
                    with ctx.store.tx():
                        # A new task completion invalidates writes from the previous run.
                        if ctx.store.get(key) != "null":
                            ctx.store.put(key, json.dumps(state))

                progress(0, "")
                worktree = DispatchService.worktree_path(task)
                expected = state.get("head")
                if expected and gitops.rev(worktree, "HEAD") != expected:
                    result = CheckResult(False, "HEAD changed before project checks started.")
                else:
                    result = ReviewService.run_checks(
                        project.checks, worktree, ctx.cfg.review.check_timeout, progress, (lock.fileno(),),
                    )
                    if expected and gitops.rev(worktree, "HEAD") != expected:
                        result = CheckResult(False, "HEAD changed while project checks were running.")
            except Exception:  # Worker failures must become results rather than wedging review.
                result = CheckResult(
                    False, "Project checks worker failed; inspect the worktree and check configuration.",
                )
            try:
                state.update(finished=True, passed=result.passed, output=result.output)
                with ctx.store.tx():
                    if ctx.store.get(key) != "null":
                        ctx.store.put(key, json.dumps(state))
                        ctx.store.event("review.checks", task_id, passed=result.passed)
            finally:
                ctx.store.db.close()

    @staticmethod
    def retry_commit(ctx: Ctx, task: Rec) -> str | None:
        """Find the unchanged commit checked by the failed reviewer."""
        if not task.worktree:
            return None
        wt = DispatchService.worktree_path(task)
        repo = ctx.ws.project_path(ctx.cfg.project(task.project))
        try:
            if not DispatchService.can_reuse_worktree(task, wt, repo):
                return None
            head = gitops.rev(wt, "HEAD")
            if head == task.base_commit or ctx.store.get(f"review.checked.{task.id}") != f"{task.review_round}:{head}":
                return None
            if ReviewService.worktree_changes(wt, DispatchService.task_claims(ctx.store, task.id)).entries:
                return None
        except (gitops.GitError, StateError):
            return None
        return head

    @staticmethod
    def start_review(ctx: Ctx, task: Rec) -> str:
        """Start or collect checks without waiting, serialized with verdict handling."""
        from coban.core.outbox.service import OutboxService

        with file_lock(ctx.ws.state_dir / f"review-{task.id}.lock"):
            OutboxService.drain_locked(ctx, task.id)
            task = TaskService.task(ctx.store, task.id)
            if task.status != "in_review" or SheepService.live_runs(
                ctx.store, task.id, role="reviewer"
            ):
                return f"{tid(task.id)}: {task.status}"
            try:
                return ReviewService._start_review(ctx, task)
            except gitops.GitError as exc:
                TaskService.set_status(ctx.store, task.id, "blocked")
                InboxService.bark(ctx, str(exc), task.id)
                return f"{tid(task.id)}: blocked ({exc})"
            except UserInputError:
                if TaskService.task(ctx.store, task.id).status == "blocked":
                    return f"{tid(task.id)}: blocked (untrusted git worktree)"
                raise
            finally:
                stage_key = f"bubi.usage_stage.{task.id}"
                if ctx.store.get(stage_key) and (
                    TaskService.task(ctx.store, task.id).status != "in_review"
                    or SheepService.live_runs(ctx.store, task.id, role="reviewer")
                ):
                    ctx.store.put(stage_key, "")

    @staticmethod
    def _start_review(ctx: Ctx, task: Rec) -> str:
        project = ctx.cfg.project(task.project)
        wt = DispatchService.worktree_path(task)
        ReviewService.validate_worktree(ctx, task)
        head = gitops.rev(wt, "HEAD")
        submitted = ctx.store.get(f"review.submission.{task.id}")
        retry_stage = ctx.store.get(f"bubi.usage_stage.{task.id}")
        checked = ctx.store.get(f"review.checked.{task.id}") if retry_stage == "reviewer" else None
        checking = ReviewService.checks_status(ctx, task)
        checks_head = checking.get("head") if checking else None
        changes = ReviewService.worktree_changes(wt, DispatchService.task_claims(ctx.store, task.id))
        if (
            (submitted and head != submitted)
            or (checks_head and checks_head != head)
            or ((submitted or retry_stage) and gitops.current_branch(wt) != task.branch)
            or (checked and checked != f"{task.review_round}:{head}")
            or changes.entries
        ):
            TaskService.set_status(ctx.store, task.id, "blocked")
            message = f"{tid(task.id)}: the worktree changed after submission. Retry and submit the clean commit again."
            InboxService.bark(ctx, message, task.id)
            return message
        checks = ReviewService._background_checks(ctx, task, head) if project.checks else CheckResult(True, "")
        if checks is None:
            state = ReviewService.checks_status(ctx, task)
            return f"{tid(task.id)}: checks {'running' if state else 'queued'}{changes.notice}"
        if not project.checks:
            ctx.store.event("review.checks", task.id, passed=True)
        found = ReviewService.violations(ctx, task)
        if not checks.passed:
            return ReviewService.request_changes(
                ctx, task, f"Project checks failed:\n\n{checks.output}", by="checks"
            ) + changes.notice
        if not ctx.cfg.review.enabled:
            if submitted:
                ctx.store.put(f"review.approved.{task.id}", f"{task.review_round}:{head}")
            return ReviewService._approve(
                ctx, task, "review disabled", "config", None, defer=False, notice=changes.notice,
            )
        worker = ctx.ws.agent(task.agent)
        reviewer = TaskService.resolve_reviewer(worker, ctx.cfg.review)
        if reviewer is None:
            if submitted:
                ctx.store.put(f"review.approved.{task.id}", f"{task.review_round}:{head}")
            return ReviewService._approve(
                ctx, task, f"no reviewer for agent {worker.name}", "config", None, defer=False, notice=changes.notice,
            )
        earlier_rounds = [
            r for r in crud.reviews(ctx.store, task.id) if r.round < task.review_round
        ]
        text = prompt.review_prompt(
            task,
            gitops.diff_stat(wt, task.base_commit),
            checks.output,
            found,
            earlier_rounds,
        )
        ctx.store.put(f"review.checked.{task.id}", f"{task.review_round}:{head}")
        run = SheepService.start(ctx, task, reviewer, "reviewer", text)
        return f"{tid(task.id)}: in review by {run.name}{changes.notice}"

    @staticmethod
    def verdict(ctx: Ctx, run: Rec, decision: str, notes: str) -> str:
        """Record the verdict before retiring the reviewer, without racing Bubi."""
        from coban.core.outbox.service import OutboxService

        with file_lock(ctx.ws.state_dir / f"review-{run.task_id}.lock"):
            OutboxService.drain_locked(ctx, run.task_id)
            return ReviewService._verdict(ctx, run, decision, notes)

    @staticmethod
    def _verdict(ctx: Ctx, run: Rec, decision: str, notes: str) -> str:
        task = TaskService.task(ctx.store, run.task_id)
        if run.role != "reviewer":
            raise UserInputError("only the reviewer sheep can give a verdict")
        if task.status != "in_review":
            raise UserInputError(f"{tid(task.id)} is {task.status}, not in review")
        notice = ""
        if task.worktree:
            ReviewService._validate_worktree(ctx, task)
            changes = ReviewService.worktree_changes(
                DispatchService.worktree_path(task), DispatchService.task_claims(ctx.store, task.id),
            )
            if changes.entries:
                raise UserInputError("the worktree no longer matches the checked review commit")
            notice = changes.notice
        try:
            if decision == ReviewDecision.APPROVE:
                return ReviewService._approve(ctx, task, notes, run.name, run.id, defer=False, notice=notice)
            return ReviewService.request_changes(ctx, task, notes, by=run.name, run_id=run.id) + notice
        finally:
            if SheepService.run(ctx.store, run.id).state != "exited":
                SheepService.stop_locked(ctx, run, f"verdict: {decision}")

    @staticmethod
    def record_outbox_verdict(ctx: Ctx, run: Rec, decision: str, notes: str) -> OutboxVerdict:
        """Record a verdict for the checked commit and queue the worker handoff."""
        task = TaskService.task(ctx.store, run.task_id)
        if run.role != "reviewer" or task.status != "in_review":
            raise UserInputError("only the active reviewer can give a verdict on a task in review")
        reviewers = SheepService.live_runs(ctx.store, task.id, role="reviewer")
        if not reviewers or reviewers[-1].id != run.id:
            raise UserInputError("the reviewer's run is no longer active")
        ReviewService._validate_worktree(ctx, task)
        worktree = DispatchService.worktree_path(task)
        checked = ctx.store.get(f"review.checked.{task.id}")
        head = gitops.rev(worktree, "HEAD")
        changes = ReviewService.worktree_changes(worktree, DispatchService.task_claims(ctx.store, task.id))
        if checked != f"{task.review_round}:{head}" or changes.entries:
            raise UserInputError("the worktree no longer matches the checked review commit")
        ctx.store.event(
            "review.outbox_verdict", task.id, run.id, commit=head, round=task.review_round, verdict=decision,
        )
        if decision == ReviewDecision.APPROVE:
            ctx.store.put(f"review.approved.{task.id}", checked)
            return OutboxVerdict(
                ReviewService._approve(ctx, task, notes, run.name, run.id, defer=True, notice=changes.notice)
            )
        task, message = ReviewService._record_changes(ctx, task, notes, run.name, run.id, defer=True)
        if message is None:
            return OutboxVerdict(f"{tid(task.id)}: blocked after {task.review_round} rounds{changes.notice}")
        workers = SheepService.live_runs(ctx.store, task.id, role="worker")
        if workers:
            worker = workers[0]
            SheepService.update_run(ctx.store, worker.id, nudges=0)
            InboxService.queue_message(ctx, worker, message)
            return OutboxVerdict(
                f"{tid(task.id)}: changes requested; Bubi will pass them to {worker.name}{changes.notice}"
            )
        return OutboxVerdict(f"{tid(task.id)}: changes requested{changes.notice}", prompt.task_prompt(task, notes))

    @staticmethod
    def approved_commit(ctx: Ctx, task: Rec) -> str | None:
        """Return the commit approved through an outbox for the task's current round."""
        approved = ctx.store.get(f"review.approved.{task.id}", "")
        round_number, _, commit = approved.partition(":")
        return commit if round_number == str(task.review_round) else None

    @staticmethod
    def approve(ctx: Ctx, task: Rec, notes: str, by: str, run_id: int | None = None) -> str:
        """Record approval before checking ownership and attempting automatic merge."""
        with file_lock(ctx.ws.state_dir / f"review-{task.id}.lock"):
            return ReviewService._approve(ctx, task, notes, by, run_id, defer=False)

    @staticmethod
    def _approve(
        ctx: Ctx, task: Rec, notes: str, by: str, run_id: int | None, *, defer: bool, notice: str = "",
    ) -> str:
        from coban.core.merge.service import MergeService

        bark = InboxService.record_bark if defer else InboxService.bark
        crud.add_review(
            ctx.store, task.id, task.review_round, ReviewDecision.APPROVE, notes, run_id
        )
        task = TaskService.set_status(ctx.store, task.id, "approved")
        bad = ReviewService.violations(ctx, task)
        if bad:
            bark(
                ctx,
                f"{tid(task.id)} approved by {by} but touches files it doesn't own: "
                f"{'; '.join(bad)}. Merge anyway with `coban merge {tid(task.id)} --force`.",
                task.id,
            )
            return f"{tid(task.id)}: approved (ownership violations, not merged){notice}"
        if ctx.cfg.merge.auto:
            if defer:
                return f"{tid(task.id)}: approved; Bubi will merge it shortly{notice}"
            try:
                return MergeService.merge_locked(ctx, task.id)
            except (gitops.GitError, OSError, subprocess.SubprocessError, UserInputError) as exc:
                ctx.store.event("merge.deferred", task.id, error=str(exc)[:300])
                return f"{tid(task.id)}: approved; Bubi will merge it shortly{notice}"
        bark(
            ctx,
            f'{tid(task.id)} "{task.title}" approved by {by}. Merge with '
            f"`coban merge {tid(task.id)}`.",
            task.id,
        )
        return f"{tid(task.id)}: approved{notice}"

    @staticmethod
    def request_changes(ctx: Ctx, task: Rec, notes: str, by: str, run_id: int | None = None) -> str:
        """Return feedback to the stored worker; Bubi handles dead or unreachable sessions."""
        task, message = ReviewService._record_changes(ctx, task, notes, by, run_id, defer=False)
        if message is None:
            return f"{tid(task.id)}: blocked after {task.review_round} rounds"
        workers = SheepService.live_runs(ctx.store, task.id, role="worker")
        if workers:
            w = workers[0]
            SheepService.update_run(ctx.store, w.id, nudges=0)
            try:
                SheepService.send(ctx, w, message)
            except Exception:  # noqa: BLE001 - e.g. called from a sandbox; Bubi delivers it
                InboxService.queue_message(ctx, w, message)
                return f"{tid(task.id)}: changes requested; Bubi will pass them to {w.name}"
            return f"{tid(task.id)}: changes requested, sent to {w.name}"
        run = SheepService.start(ctx, task, task.agent, "worker", prompt.task_prompt(task, notes))
        return f"{tid(task.id)}: changes requested, {run.name} started"

    @staticmethod
    def _record_changes(
        ctx: Ctx, task: Rec, notes: str, by: str, run_id: int | None, *, defer: bool,
    ) -> tuple[Rec, str | None]:
        rnd = task.review_round + 1
        crud.add_review(
            ctx.store, task.id, task.review_round, ReviewDecision.CHANGES, notes, run_id
        )
        if rnd > ctx.cfg.review.max_rounds:
            task = TaskService.set_status(ctx.store, task.id, "blocked")
            bark = InboxService.record_bark if defer else InboxService.bark
            bark(
                ctx,
                f"{tid(task.id)} still not approved after {rnd - 1} review rounds. "
                f"Last notes from {by}: {notes[:400]}",
                task.id,
            )
            return task, None
        task = TaskService.set_status(ctx.store, task.id, "changes_requested", review_round=rnd)
        message = (
            prompt.task_prompt(task, notes)
            if by == "checks"
            else (
                f"Review round {rnd}: {by} requested changes.\n\n{notes}\n\n"
                'Fix them, follow your submission instructions, then run `coban task done --summary "..."` again.'
            )
        )
        task = TaskService.set_status(ctx.store, task.id, "running")
        return task, message

    @staticmethod
    def current_reviewer(ctx: Ctx, task_id: int) -> Rec:
        """Find the live reviewer, rejecting tasks without one."""
        runs = SheepService.live_runs(ctx.store, task_id, role="reviewer")
        if not runs:
            raise StateError(f"{tid(task_id)} has no reviewer running")
        return runs[0]

    @staticmethod
    def add_review(
        store: Store,
        task_id: int,
        rnd: int,
        verdict: str,
        notes: str,
        run_id: int | None = None,
    ) -> None:
        """Append a review verdict and notes for a task's review round."""
        crud.add_review(store, task_id, rnd, verdict, notes, run_id)

    @staticmethod
    def reviews(store: Store, task_id: int) -> list[ReviewVerdict]:
        """Read a task's review history in creation order."""
        return crud.reviews(store, task_id)
