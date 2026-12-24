"""Permission policy decisions and approval-history projections."""

from pathlib import Path
from typing import Any

from coban.config import PromptRules
from coban.core.context import Ctx
from coban.core.prompts import crud, matcher
from coban.core.prompts.models import Match


class PromptService:
    """Match permission rules without approving prompts and expose approval history."""

    @staticmethod
    def rules_for(base: PromptRules, override: PromptRules) -> PromptRules:
        """Override only the agent's explicitly supplied lists, including empty lists."""
        return base.model_copy(update=override.model_dump(exclude_unset=True))

    @staticmethod
    def match(
        command: str,
        rules: PromptRules,
        alternates: tuple[str, ...] = (),
        *,
        cwd: Path | None = None,
        read_roots: tuple[Path, ...] = (),
        write_roots: tuple[Path, ...] = (),
        terminal_wrap: bool = False,
    ) -> Match:
        """Match commands within the supplied roots."""
        return matcher.match(
            command, rules, alternates,
            cwd=cwd, read_roots=read_roots, write_roots=write_roots, terminal_wrap=terminal_wrap,
        )

    @staticmethod
    def approvals(ctx: Ctx, task_id: int | None = None) -> dict[str, Any]:
        """Count approvals and show the last five without loading the whole event history."""
        return crud.approvals(ctx.store, task_id)
