"""`coban up`: Çoban (your Claude Code) and Bubi side by side in tmux."""

from __future__ import annotations

import json
import logging
import os
import shlex
import shutil
import subprocess
import time
import uuid
from importlib import resources
from importlib.resources.abc import Traversable
from pathlib import Path
from tempfile import TemporaryDirectory

from coban import tmux
from coban.config import ConfigError
from coban.core.context import Ctx
from coban.core.errors import UserInputError
from coban.core.inbox.service import InboxService
from coban.core.usage.service import UsageService
from coban.core.workspace.service import WorkspaceService
from coban.prompt import OWNER_ASKS_GUIDANCE
from coban.store import tid
from coban.workspace import coban_cmd

logger = logging.getLogger(__name__)

BUBI_WINDOW = "bubi"
_STARTUP_GRACE_SECONDS = 1
_HANDOFF_STOP_HOOK = '"$CLAUDE_PROJECT_DIR/scripts/handoff.sh" on-stop'


def _project_hook_commands(root: Path) -> set[tuple[str, str]]:
    # Older templates install these commands directly in project settings.
    try:
        settings = json.loads((root / ".claude/settings.json").read_text())
    except (OSError, ValueError):
        return set()
    commands = set()
    if isinstance(settings, dict) and isinstance(hooks := settings.get("hooks"), dict):
        for event, groups in hooks.items():
            if not isinstance(groups, list):
                continue
            for group in groups:
                if (
                    isinstance(group, dict) and not group.get("matcher")
                    and isinstance(entries := group.get("hooks"), list)
                ):
                    for entry in entries:
                        if isinstance(entry, dict) and isinstance(command := entry.get("command"), str) and entry == {
                            "type": "command", "command": command,
                        }:
                            commands.add((event, command))
    return commands


class UpService:
    """Manage shepherd and watchdog sessions and their launch files."""

    @staticmethod
    def _copy_plugin(source: Traversable, destination: Path) -> None:
        destination.mkdir(parents=True, exist_ok=True)
        for child in source.iterdir():
            target = destination / child.name
            if child.is_dir():
                UpService._copy_plugin(child, target)
            else:
                target.write_bytes(child.read_bytes())

    @staticmethod
    def _refresh_plugin(source: Traversable, destination: Path) -> None:
        with TemporaryDirectory(prefix=".plugin-", dir=destination.parent) as directory:
            staged = Path(directory) / "plugin"
            UpService._copy_plugin(source, staged)
            # Keep the backup outside temporary cleanup in case recovery itself fails.
            previous = Path(directory + ".previous")
            had_previous = destination.exists()
            if had_previous:
                destination.rename(previous)
            try:
                staged.rename(destination)
            except OSError:
                if had_previous:
                    previous.rename(destination)
                raise
            if had_previous:
                shutil.rmtree(previous)

    @staticmethod
    def _sync_handoff_scripts(root: Path) -> None:
        source = resources.files("coban").joinpath("templates", "workspace", "scripts")
        scripts = root / "scripts"
        scripts.mkdir(exist_ok=True)
        for name in ("handoff.sh", "handoff_exchange.py", "context-check.py"):
            target = scripts / name
            contents = (source / name).read_bytes()
            if target.is_file() and target.read_bytes() == contents:
                continue
            with TemporaryDirectory(prefix=".handoff-", dir=scripts) as directory:
                staged = Path(directory) / name
                staged.write_bytes(contents)
                if name != "handoff_exchange.py":
                    staged.chmod(0o755)
                staged.replace(target)

    @staticmethod
    def _background_job(ctx: Ctx, session_id: str) -> str | None:
        try:
            result = subprocess.run(
                ["claude", "agents", "--json"], cwd=ctx.ws.root, capture_output=True,
                text=True, check=True, timeout=2,
            )
            sessions = json.loads(result.stdout)
        except (OSError, subprocess.SubprocessError, ValueError):
            return None
        if isinstance(sessions, list):
            for session in sessions:
                if (isinstance(session, dict) and session.get("kind") == "background"
                        and session.get("sessionId") == session_id):
                    job_id = session.get("id")
                    if isinstance(job_id, str) and job_id:
                        return job_id
        return None

    @staticmethod
    def _coban_launch(ctx: Ctx, *, session_id: str | None = None, prompt: str | None = None) -> str:
        workspace, config = ctx.ws, ctx.cfg
        ui = config.ui
        launch_dir = workspace.runtime_dir / "coban"
        launch_dir.mkdir(parents=True, exist_ok=True)
        env = f"env COBAN_WORKSPACE={shlex.quote(str(workspace.root))}"

        hooks: dict[str, list[dict[str, list[dict[str, str]]]]] = {"Stop": [], "UserPromptSubmit": []}
        settings = {
            "hooks": hooks,
            "permissions": {"allow": ["Bash(coban:*)", "mcp__coban__*"]},
        }
        project_commands = _project_hook_commands(workspace.root) if ui.owner_asks or ui.handoff else set()

        def _hook(event: str, command: str) -> None:
            hooks[event].append({"hooks": [{"type": "command", "command": command}]})

        def _optional_hook(event: str, command: str) -> None:
            if (event, command) not in project_commands:
                _hook(event, command)

        _hook("Stop", f"{env} {coban_cmd()} hook coban-stop")
        _hook("UserPromptSubmit", f"{env} {coban_cmd()} hook coban-busy")
        scripts = '"$CLAUDE_PROJECT_DIR/scripts/'
        instructions = []
        if ui.owner_asks:
            _optional_hook("UserPromptSubmit", f"{env} {coban_cmd()} ask-owner remind")
        if ui.handoff:
            _optional_hook("Stop", _HANDOFF_STOP_HOOK)
            _optional_hook("UserPromptSubmit", f'python3 {scripts}context-check.py"')
            instructions.append(
                "The owner starts handoffs with Ctrl-b H. The context threshold also requests a handoff."
            )
        if ui.panel:
            instructions.append("`coban up` opens the interactive flock sidebar beside this session.")
            if ui.panel_usage:
                settings["statusLine"] = {"type": "command", "command": f'python3 {scripts}claude-statusline.py"'}

        (launch_dir / "settings.json").write_text(json.dumps(settings, indent=2))
        plugin = launch_dir / "plugin"
        UpService._refresh_plugin(resources.files("coban") / "coban_plugin", plugin)
        role = (plugin / "role.md").read_text()
        role += "\n\n## Asking the owner\n\n" + OWNER_ASKS_GUIDANCE.rstrip()
        if instructions:
            role += "\n\n## Workspace helpers\n\n" + "\n\n".join(instructions)
        parts = [
            "claude", "--plugin-dir", shlex.quote(str(plugin)),
            "--append-system-prompt", shlex.quote(role),
            "--settings", shlex.quote(str(launch_dir / "settings.json")),
        ]
        fresh = session_id is not None
        session_id = session_id or ctx.store.get("coban.session_id")
        if not session_id:
            session_id = str(uuid.uuid4())
            ctx.store.put("coban.session_id", session_id)
            ctx.store.put("coban.started_at", str(time.time()))
        resume = False
        if not fresh:
            shepherd = UsageService.coban_run(ctx)
            resume = (
                Path(shepherd.usage_path).is_file() if shepherd and shepherd.usage_path
                else any((Path.home() / ".claude/projects").glob(f"**/{session_id}.jsonl"))
            )
        parts += ["--resume" if resume else "--session-id", shlex.quote(session_id)]
        if config.coban.model:
            parts += ["--model", shlex.quote(config.coban.model)]
        if config.remote_control.coban:
            parts += ["--remote-control", shlex.quote(f"coban-{config.name}")]
        parts += [shlex.quote(a) for a in config.coban.args]
        if prompt is not None:
            parts += ["--", shlex.quote(prompt)]
        exit_file = launch_dir / "exit-code"
        exit_file.unlink(missing_ok=True)
        exit_output = launch_dir / "exit-output"
        exit_output.unlink(missing_ok=True)
        tmux_command = ["tmux"]
        socket_export = ""
        if socket := os.environ.get("COBAN_TMUX_SOCKET"):
            tmux_command += ["-L", socket]
            socket_export = f"export COBAN_TMUX_SOCKET={shlex.quote(socket)}\n"
        clients = shlex.join([*tmux_command, "list-clients", "-t", f"={workspace.tmux_session}",
                              "-F", "#{client_name}"])
        tmux_shell = shlex.join(tmux_command)
        close = shlex.join([*tmux_command, "kill-window", "-t",
                            tmux.target(workspace.tmux_session, InboxService.COBAN_WINDOW)])
        script = launch_dir / "launch.sh"
        ui_exports = (
            f'export COBAN_HANDOFF_TOKENS="${{COBAN_HANDOFF_TOKENS:-{ui.handoff_tokens}}}"\n' if ui.handoff else ""
        )
        contents = (
            "#!/usr/bin/env bash\n"
            f"export COBAN_WORKSPACE={shlex.quote(str(workspace.root))}\n"
            f"{socket_export}"
            f"export PATH={shlex.quote(str(workspace.bin_dir))}:\"$PATH\"\n"
            f"{ui_exports}"
            f"cd {shlex.quote(str(workspace.root))}\n"
            f"{' '.join(parts)}\n"
            'exit_code=$?\n'
            # Save the pane before closing it, even when Claude exits before pipe-pane starts.
            f'if [[ -n "${{TMUX_PANE:-}}" ]] && (( SECONDS <= {_STARTUP_GRACE_SECONDS} )); then\n'
            f'  {tmux_shell} capture-pane -p -J -S -10 -t "$TMUX_PANE"'
            f' > {shlex.quote(str(exit_output))} 2>/dev/null\n'
            'fi\n'
            f'printf "%s\\n" "$exit_code" > {shlex.quote(str(exit_file))}\n'
            'while IFS= read -r client; do\n'
            f'  {tmux_shell} switch-client -c "$client" -l 2>/dev/null || '
            f'{tmux_shell} detach-client -t "$client" 2>/dev/null || true\n'
            f"done < <({clients} 2>/dev/null)\n"
            f"{close} 2>/dev/null || true\n"
        )
        # A running pane's shell can still be reading its copy of launch.sh.
        with TemporaryDirectory(prefix=".launch-", dir=launch_dir) as directory:
            staged = Path(directory) / script.name
            staged.write_text(contents)
            staged.chmod(0o755)
            staged.replace(script)
        return str(script)

    @staticmethod
    def restart_coban(ctx: Ctx, pane: str, prompt: str) -> None:
        """Respawn Çoban with a fresh Claude session and an initial prompt."""
        session_id = str(uuid.uuid4())
        script = UpService._coban_launch(ctx, session_id=session_id, prompt=prompt)
        with ctx.store.tx():
            UsageService.record_coban_session(ctx, session_id)
            ctx.store.put("coban.started_at", str(time.time()))
            InboxService.set_coban_state(ctx.store, "busy")
            tmux.tmux("respawn-pane", "-k", "-t", pane, "-c", str(ctx.ws.root), shlex.quote(script))
        log = shlex.quote(str(ctx.ws.logs_dir / "coban.log"))
        tmux.tmux("pipe-pane", "-o", "-t", pane, f"cat >> {log}", check=False)
        time.sleep(_STARTUP_GRACE_SECONDS)
        if not UpService.coban_is_alive(ctx):
            raise UserInputError("Çoban exited during startup. See .coban/logs/coban.log.")

    @staticmethod
    def coban_is_alive(ctx: Ctx) -> bool:
        """Check that the shepherd pane is live and Claude has not begun exiting."""
        return (
            tmux.is_alive(InboxService.coban_target(ctx))
            and not (ctx.ws.runtime_dir / "coban/exit-code").exists()
        )

    @staticmethod
    def _start_coban(ctx: Ctx, target: str) -> tuple[bool, str]:
        workspace = ctx.ws
        session_id = ctx.store.get("coban.session_id")
        if session_id and (job_id := UpService._background_job(ctx, session_id)):
            job = shlex.quote(job_id)
            return False, (f"Çoban's conversation is held by Claude background job {job_id}.\n"
                           f"Run `claude stop {job} && coban up` (recommended).\n"
                           f"To attach directly, run `claude attach {job}`.")

        tmux.new_window(
            workspace.tmux_session, InboxService.COBAN_WINDOW, workspace.root,
            UpService._coban_launch(ctx), log=workspace.logs_dir / "coban.log",
        )
        time.sleep(_STARTUP_GRACE_SECONDS)
        launch_dir = workspace.runtime_dir / "coban"
        if not UpService.coban_is_alive(ctx):
            try:
                output = (launch_dir / "exit-output").read_text(errors="replace")
            except FileNotFoundError:
                output = tmux.capture(target, 10)
            lines = output.strip().splitlines()[-10:]
            message = "Çoban exited during startup. See .coban/logs/coban.log."
            return False, "\n".join([message, *lines])

        InboxService.set_coban_state(ctx.store, "idle")
        return True, "Çoban is up" + (" (Remote Control on)" if ctx.cfg.remote_control.coban else "")

    @staticmethod
    def up(ctx: Ctx, coban: bool = True, bubi: bool = True, restart: bool = False) -> list[str]:
        """Start the shepherd and watchdog; restart replaces only Bubi."""
        workspace = ctx.ws
        migration_warning: str | None = None
        try:
            migration = WorkspaceService.migrate_profiles(ctx, auto=True)
        except ConfigError as exc:
            migration = None
            logger.warning("Profile migration skipped: %s", exc)
            migration_warning = f"Warning: could not migrate workspace to profiles: {exc}"
        else:
            for change in migration.changes:
                logger.info("Profile migration: %s", change)
        ui = ctx.cfg.ui
        session = workspace.tmux_session
        tmux.ensure_session(session, workspace.root)
        messages = workspace.coban_warnings()
        if migration_warning:
            messages.append(migration_warning)
        elif migration and migration.summary:
            messages.append(migration.summary)
        if coban:
            if ui.handoff or ("Stop", _HANDOFF_STOP_HOOK) in _project_hook_commands(workspace.root):
                UpService._sync_handoff_scripts(workspace.root)
            target = tmux.target(session, InboxService.COBAN_WINDOW)
            alive = UpService.coban_is_alive(ctx)
            message = "Çoban is already up"
            if not alive:
                alive, message = UpService._start_coban(ctx, target)
            messages.append(message)
            if alive and not restart and ui.panel and not tmux.has_live_pane(target, "flock"):
                env_parts = [f"COBAN_WORKSPACE={shlex.quote(str(workspace.root))}"]
                if socket := os.environ.get("COBAN_TMUX_SOCKET"):
                    env_parts.append(f"COBAN_TMUX_SOCKET={shlex.quote(socket)}")
                command = f"env {' '.join(env_parts)} {coban_cmd()} sidebar"
                try:
                    tmux.open_sidebar_pane(target, workspace.root, command)
                    if ui.handoff:
                        handoff = workspace.root / "scripts/handoff.sh"
                        if handoff.is_file():
                            handoff_env = {
                                **os.environ,
                                "TMUX": tmux.tmux(
                                    "display-message", "-p", "-t", target, "#{socket_path},#{pid},#{session_id}"
                                ),
                            }
                            subprocess.run([str(handoff), "bind"], cwd=workspace.root, env=handoff_env, check=True)
                except (OSError, subprocess.CalledProcessError, tmux.TmuxError) as exc:
                    messages.append(f"flock panel could not open: {exc}")
                else:
                    messages.append("flock panel open")
        if bubi:
            target = tmux.target(session, BUBI_WINDOW)
            alive = tmux.is_alive(target)
            if alive and not restart:
                messages.append("Bubi is already watching")
            else:
                tmux.new_window(session, BUBI_WINDOW, workspace.root, f"{coban_cmd()} bubi run",
                                log=workspace.logs_dir / "bubi.log")
                messages.append("Bubi restarted and is watching" if restart and alive
                                else "Bubi is watching")
        tmux.kill_window(tmux.target(session, "pasture"))
        return messages

    @staticmethod
    def goodbye(ctx: Ctx) -> str | None:
        """Describe what keeps running after Çoban exits; stay silent on detach."""
        from coban.core.sheep.service import SheepService

        exit_file = ctx.ws.runtime_dir / "coban/exit-code"
        try:
            exit_code = int(exit_file.read_text()) if exit_file.exists() else None
        except ValueError:
            exit_code = None
        if exit_code is None and tmux.is_alive(InboxService.coban_target(ctx)):
            return None
        message = f"Çoban exited with code {exit_code}." if exit_code else "Çoban stopped."
        if exit_code:
            message += " See .coban/logs/coban.log."
        runs = [run for run in SheepService.live_runs(ctx.store) if SheepService.is_alive(ctx, run)]
        bubi = tmux.is_alive(tmux.target(ctx.ws.tmux_session, BUBI_WINDOW))
        tasks = ", ".join(dict.fromkeys(tid(run.task_id) for run in runs if run.task_id is not None))
        sheep = f"{len(runs)} sheep" + (f" ({tasks})" if tasks else "")
        if bubi:
            message += f" Bubi is still watching {sheep}." if runs else " Bubi is still watching; no sheep are running."
        elif runs:
            message += f" {sheep} still running; Bubi is stopped."
        else:
            message += " Nothing else is running."
        return message + " Run coban up to come back (same conversation), or coban down --all to stop everything."

    @staticmethod
    def down(ctx: Ctx, everything: bool = False) -> list[str]:
        """Stop the shepherd and watchdog, optionally stopping all sheep too."""
        from coban.core.sheep.service import SheepService

        session = ctx.ws.tmux_session
        messages = []
        for shepherd in UsageService.coban_runs(ctx):
            UsageService.collect(ctx, shepherd)
        if everything:
            for run in SheepService.live_runs(ctx.store):
                SheepService.stop(ctx, run, "coban down --all")
            tmux.tmux("kill-session", "-t", f"={session}", check=False)
            return ["stopped Çoban, Bubi and all sheep"]
        for window in (InboxService.COBAN_WINDOW, BUBI_WINDOW):
            tmux.kill_window(tmux.target(session, window))
            messages.append(f"stopped {window}")
        return messages
