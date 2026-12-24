"""Starting, talking to and stopping sheep (runs)."""

from __future__ import annotations

import os
import re
import time
import uuid
from pathlib import Path

from coban import prompt, tmux
from coban.config import AgentDef, ProfileDef
from coban.core.context import Ctx
from coban.core.errors import StateError, UserInputError
from coban.core.profiles.service import ProfileService
from coban.core.sheep import crud, staging
from coban.core.tasks.service import TaskService
from coban.locks import file_lock
from coban.runtimes import LaunchSpec, Runtime, get_runtime
from coban.store import Rec, SQLScalar, Store, tid
from coban.workspace import coban_cmd

_ANSI = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]|\x1b\][^\x07]*\x07|\x1b[()][A-Z0-9]|\r")


class MissingPromptError(FileNotFoundError):
    """A deferred launch has no saved task prompt."""


class SheepService:
    """Own sheep lifecycle, runtime sessions and run persistence."""

    @staticmethod
    def runtime_of(ctx: Ctx, run: Rec) -> Runtime:
        """Select the configured runtime adapter for a saved run."""
        return get_runtime(run.runtime, ctx.cfg)

    @staticmethod
    def host_commits(ctx: Ctx, run: Rec) -> bool:
        """Check whether this confined worker submits edits for a host-side commit."""
        from coban.core.outbox.service import OutboxService

        if run.role != "worker" or not any(
            registration.run_id == run.id for registration in OutboxService.registrations(ctx.store)
        ):
            return False
        runtime = SheepService.runtime_of(ctx, run)
        return runtime.supports_worktree_only and not runtime.narrow_git_writes

    @staticmethod
    def _resolve_run_profile(ctx: Ctx, run: Rec, task: Rec, agent: AgentDef) -> tuple[ProfileDef, str | None]:
        task_effort = task.get("review_effort" if run.role == "reviewer" else "effort")
        if run.get("profile"):
            found = ProfileService.list(ctx.cfg).get(run.profile)
            profile = found if found is not None and found.runtime == run.runtime else ProfileDef(runtime=run.runtime)
        else:
            profile = TaskService.legacy_profile(ctx, run.runtime, agent)
        return profile, task_effort or profile.effort

    @staticmethod
    def _spec(
        ctx: Ctx, run: Rec, task: Rec, task_text: str, resume: bool, worktree_only: bool, host_commit: bool,
    ) -> LaunchSpec:
        from coban.core.dispatch.service import DispatchService

        ws = ctx.ws
        agent = ws.agent(run.agent)
        profile, effort = SheepService._resolve_run_profile(ctx, run, task, agent)
        worktree = Path(task.worktree).resolve(strict=True)
        task_dir = staging.task_directory(worktree)
        inputs = staging.run_directory(task_dir, run.id)
        skills, skill_paths = staging.stage_skills(ws.root / "skills", inputs, agent)
        note_paths = staging.stage_memory(ws.memory_dir, inputs, task.project, agent.name)
        references, reference_paths = staging.stage_references(ws.root, tid(task.id), inputs)
        worker_logs = (
            staging.stage_worker_logs(ws.logs_dir, crud.task_runs(ctx.store, task.id, role="worker"), inputs)
            if run.role == "reviewer"
            else []
        )
        paths = skill_paths | note_paths | reference_paths
        agent = agent.model_copy(update={
            "runtime": run.runtime,
            "model": profile.model,
            "instructions": staging.localize_paths(agent.instructions, paths),
        })
        claims = task.owns if host_commit else DispatchService.task_claims(ctx.store, task.id)
        system = prompt.system_prompt(
            agent, task, claims, skills, inputs / "memory", run.role, worker=task.agent, host_commit=host_commit,
        )
        system = staging.localize_paths(system, paths)
        task_text += prompt.decisions_section(TaskService.decisions(ctx.store, task.id))
        task_text = prompt.attached_references(staging.localize_paths(task_text, paths), references)
        if run.role == "reviewer" and any(path.parent == inputs / "references" / "shots" for path in references):
            task_text += (
                "\nFor UI changes, open the screenshots and check them against the task's acceptance criteria.\n"
            )
        if worker_logs:
            task_text = prompt.attached_worker_logs(task_text, worker_logs)
        staging.write_text(inputs / "system.md", system)
        staging.write_text(inputs / "prompt.md", task_text)
        runtime_dir = ws.runtime_dir / run.name
        # Bubi can re-deliver the staged text after a Claude trust prompt.
        staging.write_text(runtime_dir / "prompt.md", task_text)
        staging.write_text(runtime_dir / "system.md", system)
        env = {
            "COBAN_WORKSPACE": str(ws.root),
            "COBAN_RUN": run.name,
            "COBAN_TASK": tid(task.id),
            "PATH": f"{ws.bin_dir}:{os.environ.get('PATH', '')}",
            **staging.working_directories(task_dir),
        }
        if os.environ.get("COBAN_TMUX_SOCKET"):
            env["COBAN_TMUX_SOCKET"] = os.environ["COBAN_TMUX_SOCKET"]
        remote = profile.remote_control
        if remote is None:
            remote = ctx.cfg.remote_control.sheep
        return LaunchSpec(
            run_name=run.name,
            session_id=run.session_id,
            tmux_session=ws.tmux_session,
            workdir=worktree,
            runtime_dir=runtime_dir,
            staged_dir=inputs,
            log_path=ws.logs_dir / f"{run.name}.log",
            agent=agent,
            system_prompt=system,
            task_prompt=task_text,
            env=env,
            coban_cmd=coban_cmd(),
            writable_dirs=[] if worktree_only else [ws.state_dir, ws.tasks_dir, ws.memory_dir, ws.root / "skills"],
            skills=skills,
            remote_control=remote,
            resume=resume,
            effort=effort,
            worktree_only=worktree_only,
            role=run.role,
            profile=profile,
        )

    @staticmethod
    def start(ctx: Ctx, task: Rec, agent_name: str, role: str, task_text: str) -> Rec:
        """Launch a new sheep, with the caller holding the review lock for reviewer handoffs."""
        from coban.core.outbox.service import OutboxService

        agent = ctx.ws.agent(agent_name)
        resolved = TaskService.resolve_for_task(ctx, task, role, agent=agent)
        runtime_name = resolved.profile.runtime
        runtime = get_runtime(runtime_name, ctx.cfg)
        if role == "reviewer" and runtime.supports_worktree_only:
            if any(reg.task_id == task.id and reg.role == "worker"
                   for reg in OutboxService.registrations(ctx.store)):
                SheepService.stop_all_locked(ctx, task.id, "handed off to review", role="worker")
        with file_lock(ctx.ws.state_dir / f"launch-{task.id}.lock"):
            return SheepService._start(
                ctx, task, agent.name, role, task_text, runtime_name, profile_name=resolved.profile_name,
            )

    @staticmethod
    def _start(
        ctx: Ctx,
        task: Rec,
        agent_name: str,
        role: str,
        task_text: str,
        runtime_name: str,
        *,
        profile_name: str | None = None,
    ) -> Rec:
        from coban.core.usage.service import UsageService

        run = SheepService.add_run(
            ctx.store, task.id, agent_name, role, runtime_name, str(uuid.uuid4()), profile=profile_name,
        )
        UsageService.collect(ctx, run)
        runtime_dir = ctx.ws.runtime_dir / run.name
        runtime_dir.mkdir(parents=True, exist_ok=True)
        staging.write_text(runtime_dir / "source-prompt.md", task_text)
        try:
            return SheepService._launch(ctx, run)
        except (OSError, tmux.TmuxError) as exc:
            ctx.store.event("run.launch_deferred", task.id, run.id, error=str(exc)[:300])
            return run  # still "starting" with no target: Bubi launches it on its next pass

    @staticmethod
    def launch(ctx: Ctx, run: Rec, resume: bool = False) -> Rec:
        """(Re)start a run's session from the prompts saved in its runtime dir."""
        with file_lock(ctx.ws.state_dir / f"launch-{run.task_id}.lock"):
            run = SheepService.run(ctx.store, run.id)
            if run.state == "exited" or (run.target and not resume):
                return run
            return SheepService._launch(ctx, run, resume)

    @staticmethod
    def _launch(ctx: Ctx, run: Rec, resume: bool = False) -> Rec:
        from coban.core.hooks.service import HookService
        from coban.core.outbox.service import OUTBOX_ENV, OutboxService
        from coban.core.usage.service import UsageService

        if resume and run.runtime == "codex":
            UsageService.collect(ctx, run)
            run = SheepService.run(ctx.store, run.id)
        task = TaskService.task(ctx.store, run.task_id)
        runtime_dir = ctx.ws.runtime_dir / run.name
        source = runtime_dir / "source-prompt.md"
        if not source.exists():
            source = runtime_dir / "prompt.md"  # Runs saved before staging used this as the source.
        try:
            task_text = source.read_bytes().decode("utf-8")
        except FileNotFoundError as exc:
            raise MissingPromptError(str(source)) from exc
        staging.write_text(runtime_dir / "source-prompt.md", task_text)
        runtime = SheepService.runtime_of(ctx, run)
        tmux.ensure_session(ctx.ws.tmux_session, ctx.ws.root)
        # A previously launched run without an outbox resumes with its legacy transport.
        worktree_only = runtime.supports_worktree_only and (
            not run.target or any(reg.run_id == run.id for reg in OutboxService.registrations(ctx.store))
        )
        try:
            host_commit = worktree_only and not runtime.narrow_git_writes and run.role == "worker"
            spec = SheepService._spec(ctx, run, task, task_text, resume, worktree_only, host_commit)
            if worktree_only:
                registration = OutboxService.register(ctx.store, run.id)
                if run.runtime == "claude":
                    HookService.stage_claims(ctx, registration)
                spec.env[OUTBOX_ENV] = str(registration.path)
            checkout = ctx.ws.project_path(ctx.cfg.project(task.project))
            runtime.ensure_folder_trust((checkout, spec.workdir), launch_env=spec.env)
            handle = runtime.start(spec)
        except UserInputError as exc:
            from coban.core.inbox.service import InboxService

            SheepService.stop_locked(ctx, run, str(exc), drain=False)
            TaskService.set_status(ctx.store, task.id, "blocked", force=True)
            InboxService.bark(
                ctx,
                f"{run.name} ({tid(task.id)}) could not be started. {exc} "
                f"After resolving it, run `coban task retry {tid(task.id)}`.",
                task.id,
                run.id,
            )
            return SheepService.run(ctx.store, run.id)
        return SheepService.update_run(
            ctx.store,
            run.id,
            target=handle,
            state="working",
            last_activity_at=time.time(),
            interrupted_at=None,
        )

    @staticmethod
    def respawn(ctx: Ctx, run: Rec) -> Rec:
        """Restart a dead sheep in place, resuming its session when the runtime can."""
        run = SheepService.launch(ctx, run, resume=True)
        if run.state == "exited":
            return run
        ctx.store.event("run.respawned", run.task_id, run.id)
        return SheepService.update_run(ctx.store, run.id, respawns=run.respawns + 1)

    @staticmethod
    def send(ctx: Ctx, run: Rec, text: str, *, sender: str = "system") -> None:
        """Deliver a message and keep human instructions for subsequent reviews."""
        SheepService.runtime_of(ctx, run).send(run.target, text)
        SheepService.touch_run(ctx.store, run.id, "working")
        ctx.store.event(
            "run.message",
            run.task_id,
            run.id,
            sender=sender,
            text=text if sender == "coban" else text[:500],
        )

    @staticmethod
    def press(ctx: Ctx, run: Rec, keys: list[str]) -> None:
        """Press keys in a sheep's session (answer a menu: e.g. Down Enter, or y)."""
        tmux.send_keys(run.target, *keys)
        SheepService.update_run(ctx.store, run.id, barked_prompt=None)
        ctx.store.event("run.keys", run.task_id, run.id, keys=" ".join(keys))

    @staticmethod
    def is_alive(ctx: Ctx, run: Rec) -> bool:
        """Check whether a run has a live runtime session."""
        return bool(run.target) and SheepService.runtime_of(ctx, run).is_alive(run.target)

    @staticmethod
    def screen(ctx: Ctx, run: Rec, lines: int = 60) -> str:
        """Read recent session output, or an empty screen before launch."""
        return SheepService.runtime_of(ctx, run).screen(run.target, lines) if run.target else ""

    @staticmethod
    def stop(ctx: Ctx, run: Rec, reason: str = "") -> None:
        """Stop a sheep. Safe to call from inside the sheep's own session."""
        from coban.core.outbox.service import OutboxService

        if OutboxService.has_registration(ctx.store, run.task_id):
            with file_lock(ctx.ws.state_dir / f"review-{run.task_id}.lock"):
                SheepService.stop_locked(ctx, run, reason)
        else:
            SheepService.stop_locked(ctx, run, reason, drain=False)

    @staticmethod
    def stop_locked(ctx: Ctx, run: Rec, reason: str = "", *, drain: bool = True) -> None:
        """Stop the writer, then drain before retiring it under the task's review lock."""
        from coban.core.outbox.service import OutboxService

        run = SheepService.run(ctx.store, run.id)
        if drain:
            OutboxService.drain_locked(ctx, run.task_id)
            run = SheepService.run(ctx.store, run.id)
        SheepService._stop_process(ctx, run)
        if drain:
            OutboxService.drain_locked(ctx, run.task_id)
        SheepService._record_stop(ctx, run, reason)

    @staticmethod
    def _stop_process(ctx: Ctx, run: Rec) -> None:
        if run.target:
            if os.environ.get("COBAN_RUN") != run.name:
                SheepService.runtime_of(ctx, run).stop(run.target)
            elif run.state != "exited":
                tmux.kill_window_later(run.target)

    @staticmethod
    def _record_stop(ctx: Ctx, run: Rec, reason: str) -> None:
        from coban.core.usage.service import UsageService

        if SheepService.run(ctx.store, run.id).state == "exited":
            return
        SheepService.update_run(ctx.store, run.id, state="exited", ended_at=time.time())
        UsageService.collect(ctx, run)
        ctx.store.event("run.stopped", run.task_id, run.id, reason=reason)

    @staticmethod
    def stop_all_for(ctx: Ctx, task_id: int, reason: str = "", role: str | None = None) -> None:
        """Stop task processes, including windows left behind by exited runs."""
        with file_lock(ctx.ws.state_dir / f"review-{task_id}.lock"):
            SheepService.stop_all_locked(ctx, task_id, reason, role)

    @staticmethod
    def stop_all_locked(ctx: Ctx, task_id: int, reason: str = "", role: str | None = None) -> None:
        """Stop the task's processes and drain their final reports under the review lock."""
        from coban.core.outbox.service import OutboxService

        runs = crud.task_runs(ctx.store, task_id, role)
        for run in runs:
            SheepService._stop_process(ctx, run)
        OutboxService.drain_locked(ctx, task_id, restart_worker=role == "reviewer")
        for run in runs:
            if run.state != "exited":
                SheepService._record_stop(ctx, run, reason)

    @staticmethod
    def stop_by_name(ctx: Ctx, name: str) -> str:
        """Stop a sheep; block its active task only when no live run remains."""
        run = SheepService.run_by_name(ctx.store, name)
        SheepService.stop(ctx, run, "stopped by Çoban")
        task = TaskService.task(ctx.store, run.task_id)
        if task.status in (
            "running",
            "changes_requested",
            "in_review",
        ) and not SheepService.live_runs(ctx.store, task.id):
            task = TaskService.set_status(ctx.store, task.id, "blocked", force=True)
        return f"stopped {name}; {tid(task.id)} is {task.status}"

    @staticmethod
    def last_output_at(ctx: Ctx, run: Rec) -> float:
        """Read the log modification time, falling back to run creation."""
        log = ctx.ws.logs_dir / f"{run.name}.log"
        return log.stat().st_mtime if log.exists() else run.started_at

    @staticmethod
    def add_run(
        store: Store,
        task_id: int,
        agent: str,
        role: str,
        runtime: str,
        session_id: str,
        profile: str | None = None,
    ) -> Rec:
        """Start a run with a unique agent-based name and record its creation."""
        return crud.add_run(store, task_id, agent, role, runtime, session_id, profile=profile)

    @staticmethod
    def run(store: Store, run_id: int) -> Rec:
        """Read a run by ID, rejecting IDs absent from the workspace."""
        return crud.run(store, run_id)

    @staticmethod
    def run_by_name(store: Store, name: str) -> Rec:
        """Read a sheep run by its unique name."""
        return crud.run_by_name(store, name)

    @staticmethod
    def run_for_terminal(store: Store, name: str, *, allow_exited: bool = False) -> Rec:
        """Resolve a terminal target, allowing messages to be saved for exited runs."""
        run = SheepService.run_by_name(store, name)
        if not run.target and not (allow_exited and run.state == "exited"):
            raise UserInputError(
                f"{tid(run.task_id)}'s sheep has not started yet (waiting for launch). Try again when it is running."
            )
        return run

    @staticmethod
    def terminal_log(ctx: Ctx, name: str, lines: int) -> str:
        """Read recent terminal output, including logs for Çoban and Bubi."""
        try:
            SheepService.run_for_terminal(ctx.store, name)
        except StateError:
            # Çoban, Bubi and archived logs may have no corresponding run.
            pass
        log = ctx.ws.logs_dir / f"{name}.log"
        if not log.exists():
            raise UserInputError(f"no log for {name}")
        text = _ANSI.sub("", log.read_bytes()[-200_000:].decode(errors="replace"))
        return "\n".join([line for line in text.splitlines() if line.strip()][-lines:])

    @staticmethod
    def live_runs(store: Store, task_id: int | None = None, role: str | None = None) -> list[Rec]:
        """Read runs that have not exited, optionally filtered by task and role."""
        return crud.live_runs(store, task_id, role)

    @staticmethod
    def runs(store: Store, limit: int = 50) -> list[Rec]:
        """Read the most recently created runs first."""
        return crud.runs(store, limit)

    @staticmethod
    def update_run(store: Store, run_id: int, **fields: SQLScalar) -> Rec:
        """Update run fields and return the stored run."""
        return crud.update_run(store, run_id, **fields)

    @staticmethod
    def touch_run(store: Store, run_id: int, state: str | None = None) -> None:
        """Refresh run activity, changing state only while the run has not exited."""
        crud.touch_run(store, run_id, state)
