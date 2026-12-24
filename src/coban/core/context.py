"""Ctx: one open workspace + its state store, shared by every front-end."""

from __future__ import annotations

import os
from pathlib import Path

from coban.store import Rec, Store
from coban.workspace import Workspace


class Ctx:
    def __init__(self, ws: Workspace, sync_markdown: bool = True) -> None:
        from coban.core.tasks.service import TaskService

        self.ws = ws
        ws.ensure_dirs()
        self.store = Store(ws.db_path, on_task_change=lambda t: TaskService.export(self, t))
        if sync_markdown:
            TaskService.import_changes(self)

    @classmethod
    def open(cls, start: Path | None = None, sync_markdown: bool = True) -> Ctx:
        return cls(Workspace.find(start), sync_markdown)

    @property
    def cfg(self):
        return self.ws.config

    def current_run(self) -> Rec | None:
        """The sheep calling us, identified by COBAN_RUN (set in its session)."""
        from coban.core.sheep.service import SheepService

        name = os.environ.get("COBAN_RUN")
        return SheepService.run_by_name(self.store, name) if name else None
