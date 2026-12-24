"""Workspace initialization ships runnable helpers and default Claude settings."""

import json
import os
import subprocess
from pathlib import Path

from coban.workspace import Workspace, init_workspace


def test_init_ships_executable_helpers_and_enables_the_panel(tmp_path: Path) -> None:
    workspace = init_workspace(tmp_path / "my workspace")
    root = workspace.root
    for name in ("claude-statusline.py", "handoff.sh", "context-check.py"):
        script = root / "scripts" / name
        assert script.is_file()
        assert os.access(script, os.X_OK)
    for removed in ("flock-panel.sh", "flock-panel.py"):
        assert not (root / "scripts" / removed).exists()
    assert ".cache/" in (root / ".gitignore").read_text().splitlines()
    assert json.loads((root / ".claude/settings.json").read_text()) == {}
    instructions = (root / "CLAUDE.md").read_text()
    assert all(helper not in instructions for helper in ("flock-panel.sh", "handoff.sh"))
    assert workspace.config.ui.owner_asks
    assert workspace.config.ui.handoff
    assert workspace.config.ui.panel
    assert not workspace.config.ui.panel_usage
    assert workspace.config.ui.panel_bell


def test_existing_workspace_can_disable_the_panel(tmp_path: Path) -> None:
    (tmp_path / "coban.yaml").write_text("ui: {panel: false}\n")
    ui = Workspace(tmp_path).config.ui
    assert not ui.panel
    assert not ui.owner_asks
    assert not ui.handoff


def test_claude_statusline_caches_limits_and_prints_summary(tmp_path: Path) -> None:
    root = init_workspace(tmp_path / "workspace").root
    statusline = {
        "rate_limits": {"seven_day": {"used_percentage": 51}},
        "context_window": {"used_percentage": 25},
    }
    result = subprocess.run(
        [str(root / "scripts/claude-statusline.py")], input=json.dumps(statusline),
        text=True, capture_output=True, check=True,
    )
    assert result.stdout.strip() == "Claude week 51% · context 25%"
    cached = json.loads((root / ".cache/claude-limits.json").read_text())
    assert cached["rate_limits"]["seven_day"]["used_percentage"] == 51
    assert cached["context_window"]["used_percentage"] == 25


def test_init_uses_codex_workers_and_a_claude_reviewer(tmp_path: Path) -> None:
    from coban.core.agents.service import AgentService
    from coban.core.context import Ctx
    from coban.core.profiles.service import ProfileService
    from coban.core.workspace.service import WorkspaceService

    ws = init_workspace(tmp_path / "ws")
    cfg = ws.config
    assert set(cfg.profiles) == {"codex", "claude"}
    assert cfg.profiles["codex"].runtime == "codex" and cfg.profiles["codex"].effort == "medium"
    assert cfg.profiles["claude"].runtime == "claude" and cfg.profiles["claude"].efforts == ["medium", "high"]
    assert cfg.defaults.worker == "codex" and cfg.defaults.reviewer == "claude"

    agents = ws.agents()
    for name in ("backend", "frontend", "qa", "reviewer"):
        assert agents[name].profile is None
        assert "runtime" not in agents[name].model_fields_set
        assert "effort" not in agents[name].model_fields_set
        assert "efforts" not in agents[name].model_fields_set
    assert agents["qa"].role == "qa"
    assert agents["reviewer"].role == "reviewer"
    assert "`awk` and `curl` always stop" in (ws.root / "agents/reviewer.md").read_text()

    for name in ("backend", "frontend", "qa"):
        resolved = ProfileService.resolve(cfg, agents[name].role, agent=agents[name])
        assert (resolved.name, resolved.profile.runtime, resolved.effort) == ("codex", "codex", "medium")
    reviewer = ProfileService.resolve(cfg, "reviewer", agent=agents["reviewer"])
    assert (reviewer.name, reviewer.profile.runtime, reviewer.effort) == ("claude", "claude", "medium")

    ctx = Ctx(ws)
    validation = AgentService.validate(ctx)
    assert validation.errors == [] and validation.warnings == []
    assert WorkspaceService.migrate_profiles(ctx).changed is False
