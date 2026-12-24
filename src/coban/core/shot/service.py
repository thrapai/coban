"""Resolve task identity and publish capture-only screenshots in task scratch."""

import os
import stat
from pathlib import Path
from urllib.parse import quote, unquote, urlunsplit
from uuid import uuid4

from coban.core.context import Ctx
from coban.core.errors import UserInputError
from coban.core.outbox.files import open_directory, publish
from coban.core.scratch import ATTACHMENTS_DIR
from coban.core.shot import browser
from coban.core.shot.models import ShotOptions, local_url
from coban.core.shot.preview import running_preview
from coban.core.tasks.service import TaskService
from coban.store import tid


def _shots(workspace: Path, task_id: int) -> Path:
    return workspace / ATTACHMENTS_DIR / tid(task_id) / "shots"


def _file_target(url: str, roots: tuple[Path, ...]) -> tuple[Path, str]:
    path = Path(unquote(local_url(url).path))
    try:
        resolved = path.resolve(strict=True)
        for root in roots:
            if resolved.is_relative_to(root) and path == resolved and resolved.is_file():
                return root, "/" + quote(resolved.relative_to(root).as_posix())
    except (OSError, ValueError, RuntimeError):
        pass
    raise UserInputError("file:// must point to a regular file in this task's worktree or shots directory")


class ShotService:
    """Capture task previews and list their artifacts without opening a browser."""

    @staticmethod
    def infer_task(ctx: Ctx, cwd: Path) -> int:
        """Find the task containing the caller's current directory."""
        cwd = cwd.resolve()
        matches = [(len(path.parts), task.id) for task in TaskService.tasks(ctx.store)
                   if task.worktree and cwd.is_relative_to(path := Path(task.worktree))]
        if not matches:
            raise UserInputError("Run coban shot inside a registered task worktree.")
        return max(matches)[1]

    @staticmethod
    def list_artifacts(workspace: Path, task_id: int) -> list[str]:
        """List regular PNG artifacts under the task's workspace scratch directory."""
        shots = _shots(workspace, task_id)
        try:
            with open_directory(shots) as directory:
                return sorted(str(shots / name) for name in os.listdir(directory)
                              if name.endswith(".png")
                              and stat.S_ISREG(os.stat(name, dir_fd=directory, follow_symlinks=False).st_mode))
        except OSError:
            return []

    @staticmethod
    def capture(
        ctx: Ctx, task_id: int, options: ShotOptions, *, request_id: str | None = None,
    ) -> list[str]:
        """Capture on the host and publish only completed PNGs to the managed destinations."""
        task = TaskService.task(ctx.store, task_id)
        if not task.worktree or not Path(task.worktree).is_dir():
            raise UserInputError(f"{tid(task_id)} has no available worktree.")
        worktree = Path(task.worktree)
        shots = _shots(ctx.ws.root, task_id)
        local = worktree / ".coban-task" / "scratch" / "shots"
        capture_id = request_id or uuid4().hex
        parsed = local_url(options.url)
        paths: list[str] = []

        def save(width: int, image: bytes) -> None:
            if len(image) > 32 * 1024 * 1024:
                raise UserInputError("Screenshot exceeds 32 MiB. Capture a smaller element or viewport.")
            name = f"{options.name}-{width}-{capture_id}.png"
            try:
                with open_directory(shots, create=True) as host, open_directory(local, create=True) as copy:
                    publish(host, name, image)
                    publish(copy, name, image)
            except OSError as exc:
                raise UserInputError("Cannot write the task's screenshot directories.") from exc
            paths.append(str(local / name) if request_id else str(shots / name))

        if parsed.scheme == "file":
            root, target = _file_target(options.url, (worktree, shots))
            browser.capture(options, urlunsplit(("http", "127.0.0.1", target, "", parsed.fragment)),
                            root=root, storage=None, save=save)
        else:
            project = ctx.cfg.project(task.project)
            preview = project.preview
            if preview is None:
                raise UserInputError("Set the project's preview.command in coban.yaml to capture an HTTP URL.")
            browser.require_browser()
            with running_preview(ctx.ws.state_dir, task_id, worktree, preview) as port:
                host = f"{parsed.hostname}:{port}"
                origin = f"{parsed.scheme}://{host}"
                state = None
                if preview.storage_state:
                    path = Path(preview.storage_state).expanduser().resolve()
                    if (not Path(preview.storage_state).expanduser().is_absolute()
                            or any(path.is_relative_to(root) for root in
                                   (ctx.ws.root, worktree, ctx.ws.project_path(project).resolve()))):
                        raise UserInputError(
                            "preview.storage_state must be an absolute path outside the repo and workspace."
                        )
                    state = browser.storage_state(path, origin)
                browser.capture(options, urlunsplit((parsed.scheme, host, parsed.path, parsed.query, parsed.fragment)),
                                root=None, storage=state, save=save)
        return paths
