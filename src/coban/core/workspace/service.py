"""Initialize workspaces and maintain the global Codex permission rules."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from coban import gitops
from coban.core.workspace.migrate import ProfileMigration, migrate_profiles
from coban.workspace import Workspace, init_workspace_with_paths

if TYPE_CHECKING:
    from coban.core.context import Ctx

_CODEX_RULES = [
    'prefix_rule(pattern=["coban"], decision="allow")',
    'prefix_rule(pattern=["git", "add"], decision="allow")',
    'prefix_rule(pattern=["git", "commit"], decision="allow")',
]


@dataclass(frozen=True)
class CodexSetup:
    """The global rules file and the lines still needed for Coban."""

    path: Path
    missing: tuple[str, ...]


class WorkspaceService:
    """Coordinate workspace creation and runtime setup."""

    @staticmethod
    def init(directory: Path, name: str | None = None) -> Workspace:
        """Create workspace files and commit the templates in a new repo with a Git identity."""
        ws, generated_paths = init_workspace_with_paths(directory, name)
        if not gitops.is_repo(ws.root):
            gitops.git(ws.root, "init", "-q")
            if all(gitops.git(ws.root, "config", "--get", key, check=False) for key in ("user.name", "user.email")):
                WorkspaceService._commit_templates(ws.root, generated_paths)
        return ws

    @staticmethod
    def _commit_templates(root: Path, generated_paths: list[str]) -> None:
        trackable = gitops.git(root, "ls-files", "--others", "--exclude-standard", "-z", "--", *generated_paths)
        if trackable:
            gitops.git(root, "add", "--", *trackable.rstrip("\0").split("\0"))
            gitops.git(root, "commit", "-qm", "chore: new coban workspace")

    @staticmethod
    def codex_setup() -> CodexSetup:
        """Inspect which Coban permission rules are missing from Codex."""
        rules = Path("~/.codex/rules/default.rules").expanduser()
        have = rules.read_text().splitlines() if rules.exists() else []
        return CodexSetup(rules, tuple(rule for rule in _CODEX_RULES if rule not in have))

    @staticmethod
    def apply_codex_setup(setup: CodexSetup) -> None:
        """Append the inspected missing rules, preserving existing file content."""
        if not setup.missing:
            return
        setup.path.parent.mkdir(parents=True, exist_ok=True)
        with setup.path.open("a+", newline="") as rules:
            rules.seek(0)
            existing = rules.read()
            separator = "\n" if existing and not existing.endswith("\n") else ""
            rules.write(separator + "".join(f"{rule}\n" for rule in setup.missing))

    @staticmethod
    def migrate_profiles(ctx: Ctx, *, dry_run: bool = False, auto: bool = False) -> ProfileMigration:
        """Migrate legacy runtime fields in config, agents and open tasks to named profiles."""
        return migrate_profiles(ctx, dry_run=dry_run, auto=auto)
