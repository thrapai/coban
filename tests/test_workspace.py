"""Tests for workspace."""

import json
import os
from pathlib import Path

import pytest
from ruamel.yaml.comments import CommentedMap
from typer.testing import CliRunner

from coban import gitops
from coban.cli import app
from coban.core.context import Ctx
from coban.core.workspace.service import WorkspaceService
from coban.workspace import Workspace
from tests.conftest import git, write_agent


def test_find_prefers_the_workspace_containing_cwd(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    original = tmp_path / "original"
    local = tmp_path / "local"
    for root in (original, local):
        root.mkdir()
        (root / "coban.yaml").write_text(f"name: {root.name}\n")
    nested = local / "tasks"
    nested.mkdir()
    monkeypatch.chdir(nested)
    monkeypatch.setenv("COBAN_WORKSPACE", str(original))

    assert Workspace.find().root == local
    warning = capsys.readouterr().err.splitlines()
    assert len(warning) == 1
    assert str(original) in warning[0] and str(local) in warning[0]


def test_find_uses_environment_from_a_sheep_worktree(
    ctx: Ctx, project_repo: Path, tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    worktree = tmp_path / "worktrees" / "T-1"
    git(project_repo, "worktree", "add", "--detach", str(worktree))
    monkeypatch.chdir(worktree)

    assert Workspace.find().root == ctx.ws.root
    assert capsys.readouterr().err == ""


def test_find_uses_environment_for_a_template_panel_subprocess(
    ctx: Ctx, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    template = tmp_path / "checkout/src/coban/templates/workspace"
    template.mkdir(parents=True)
    (template / "coban.yaml").write_text("name: {{name}}\n")
    monkeypatch.chdir(template)

    assert Workspace.find().root == ctx.ws.root
    assert capsys.readouterr().err == ""


@pytest.mark.parametrize("reviewed_by", ["none", "missing"])
def test_validate_agent_reviewer(ctx: Ctx, reviewed_by: str) -> None:
    for agent in ("backend", "qa"):
        write_agent(ctx.ws.root, agent, "true")
    write_agent(ctx.ws.root, "dev", "true", extra=f"reviewed_by: {reviewed_by}\n")
    expected = [] if reviewed_by == "none" else ["agent dev: reviewer 'missing' not found"]
    assert ctx.ws.validate().errors == expected


def test_init_keeps_only_user_prompts(tmp_path: Path) -> None:
    root = tmp_path / "my workspace"
    result = CliRunner().invoke(app, ["init", str(root)])
    assert result.exit_code == 0, result.output
    assert not (root / ".claude/skills/coban/SKILL.md").exists()
    assert (root / "CLAUDE.md").read_text().startswith("## My preferences")
    assert not (root / ".claude/skills/coban/approvals.md").exists()
    policy = (root / "approvals.md").read_text()
    assert all(section in policy for section in ("## Deny", "## Ask the user", "## Approve"))
    assert Workspace(root).validate().errors == []
    assert Workspace(root).validate().warnings == []
    config = Workspace(root).config
    assert config.projects_dir == "~/.coban/projects"
    assert config.worktrees_dir == "~/.coban/worktrees"
    assert config.bubi.interval == 15
    assert (root / ".git").is_dir()


def test_init_preserves_existing_approval_policy(tmp_path: Path) -> None:
    policy = tmp_path / "approvals.md"
    policy.write_text("# My permission policy\n")

    ws = WorkspaceService.init(tmp_path)

    assert ws.approval_policy_path.read_text() == "# My permission policy\n"
    assert not (tmp_path / ".claude/skills/coban/approvals.md").exists()


def test_init_preserves_existing_repository(project_repo: Path) -> None:
    git(project_repo, "config", "user.name", "Workspace Owner")
    git(project_repo, "config", "user.email", "owner@example.com")
    head = git(project_repo, "rev-parse", "HEAD")
    ws = WorkspaceService.init(project_repo, "existing")
    assert ws.config.name == "existing"
    assert git(project_repo, "rev-parse", "HEAD") == head
    assert (project_repo / "src/app.py").read_text() == "print('hi')\n"


@pytest.mark.parametrize("configured", [True, False])
def test_init_commits_when_git_identity_is_configured(tmp_path: Path, configured: bool) -> None:
    if configured:
        git(tmp_path, "config", "--global", "user.name", "Workspace Owner")
        git(tmp_path, "config", "--global", "user.email", "owner@example.com")
    root = tmp_path / "workspace"
    root.mkdir()
    (root / "dot-personal.txt").write_text("A preexisting file\n")
    identity_env = {key: None for key in os.environ if key.startswith(("GIT_AUTHOR_", "GIT_COMMITTER_"))}
    result = CliRunner().invoke(app, ["init", str(root)], env=identity_env)
    assert result.exit_code == 0, result.output
    assert result.stdout.splitlines() == [
        f"🐑 Workspace ready at {root}",
        "Next: cd there, then `coban up` and talk to Çoban.",
    ]
    assert result.stderr == ""
    if configured:
        assert git(root, "log", "--format=%s") == "chore: new coban workspace"
        tracked = git(root, "ls-files").splitlines()
        assert {"coban.yaml", ".gitignore", ".claude/settings.json"} <= set(tracked)
        assert git(root, "status", "--porcelain") == "?? dot-personal.txt"
    else:
        assert not gitops.ok(root, "rev-parse", "--verify", "HEAD")
        assert git(root, "ls-files") == ""


@pytest.mark.parametrize("existing", [None, "", "# Keep this without a newline", (
    '# Existing rules\nprefix_rule(pattern=["git", "add"], decision="allow")\n'
)])
def test_codex_setup_previews_and_appends_only_missing_rules(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, existing: str | None,
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    path = tmp_path / ".codex/rules/default.rules"
    if existing is not None:
        path.parent.mkdir(parents=True)
        path.write_text(existing)
    setup = WorkspaceService.codex_setup()
    assert setup.path == path
    assert (path.read_text() if path.exists() else None) == existing
    expected_rules = [
        'prefix_rule(pattern=["coban"], decision="allow")',
        'prefix_rule(pattern=["git", "add"], decision="allow")',
        'prefix_rule(pattern=["git", "commit"], decision="allow")',
    ]
    separator = "\n" if existing and not existing.endswith("\n") else ""
    expected = (existing or "") + separator + "".join(
        f"{rule}\n" for rule in expected_rules if rule not in (existing or "").splitlines()
    )
    WorkspaceService.apply_codex_setup(setup)
    assert path.read_text() == expected
    assert not WorkspaceService.codex_setup().missing
    WorkspaceService.apply_codex_setup(WorkspaceService.codex_setup())
    assert path.read_text() == expected


@pytest.mark.parametrize("indent", ["", "  "])
@pytest.mark.parametrize("value", [
    '  approve: ["git status"] # inline\n',
    '  approve:\n    - "git status" # inline\n',
    '  note: |\n    # literal content\n',
])
def test_config_rewrites_keep_comments_with_the_next_top_level_key(
    tmp_path: Path, indent: str, value: str,
) -> None:
    comment = f"{indent}# Keep this policy\n{indent}# With the key below\n"
    path = tmp_path / "coban.yaml"
    path.write_text(
        'name: "test"\nprompts:\n' + value + comment
        + "review:\n  enabled: false\n# End of file\n"
    )
    ws = Workspace(tmp_path)

    def edit(config: CommentedMap) -> None:
        config["prompts"] = {"approve": ["git diff"]}

    for _ in range(2):
        ws.edit_config(edit)
        rewritten = path.read_text()
        assert comment + "review:\n" in rewritten
        assert rewritten.count(comment) == 1
        assert 'name: "test"' in rewritten
        assert rewritten.endswith("# End of file\n")


def test_config_rewrite_preserves_merged_defaults(tmp_path: Path) -> None:
    path = tmp_path / "coban.yaml"
    path.write_text(
        '<<: &defaults\n  name: "test"\nprojects: []\n# Policy\nprompts: {}\n'
    )
    ws = Workspace(tmp_path)
    ws.edit_config(lambda config: config.update(projects=[]))
    assert ws.config.name == "test"
    assert 'name: "test"' in path.read_text()
    assert "# Policy\nprompts: {}" in path.read_text()


@pytest.mark.parametrize("outcome", ["approve", "deny", "ask", "read"])
@pytest.mark.parametrize("rule", ["git status $HOME", "git status && true", "git status > result", ""])
def test_validate_reports_unusable_prompt_rules(tmp_path: Path, outcome: str, rule: str) -> None:
    (tmp_path / "coban.yaml").write_text(json.dumps({
        "review": {"enabled": False}, "prompts": {outcome: [rule]},
    }))
    agents = tmp_path / "agents"
    agents.mkdir()
    (agents / "dev.md").write_text("---\n" + json.dumps({
        "name": "dev", "prompts": {outcome: [rule]},
    }) + "\n---\n")
    errors = Workspace(tmp_path).validate().errors
    assert len(errors) == 2
    assert all(f"prompts.{outcome}" in error and repr(rule) in error for error in errors)
    assert any("workspace" in error for error in errors)
    assert any("agent dev" in error for error in errors)


def test_validate_accepts_literal_prompt_rules(tmp_path: Path) -> None:
    (tmp_path / "coban.yaml").write_text(json.dumps({
        "review": {"enabled": False},
        "prompts": {"approve": ["checks", "npm install repo#"], "read": [r'git grep "WidgetKind\."']},
    }))
    assert Workspace(tmp_path).validate().errors == []
