"""Project registration preserves workspace configuration and trust policy."""

import json
import tomllib
from pathlib import Path

import pytest
from typer.testing import CliRunner
from yaml import safe_load

from coban.cli import app
from coban.core.context import Ctx


def test_trust_warning_requires_a_claude_agent(ctx: Ctx) -> None:
    from coban.core.projects.service import ProjectService

    ctx.ws.edit_config(lambda config: (config.pop("profiles", None), config.pop("defaults", None)))
    assert ProjectService.trust_warnings(ctx) == []


def test_trust_warning_checks_profiles_when_configured(
    ctx: Ctx, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from coban.core.projects.service import ProjectService

    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "empty-claude-config"))
    (ctx.ws.root / "agents/reviewer.md").write_text("---\nrole: reviewer\n---\nReview\n")

    # Non-Claude profiles suppress the warning even when a reviewer agent has no explicit runtime.
    ctx.ws.edit_config(lambda config: config.update(
        profiles={"codex": {"runtime": "codex"}, "neon": {"runtime": "agy"}},
        defaults={"worker": "codex", "reviewer": "neon"},
    ))
    assert ProjectService.trust_warnings(ctx) == []

    # Any Claude profile triggers folder trust warnings even without a legacy Claude agent.
    ctx.ws.edit_config(lambda config: config.update(
        profiles={"codex": {"runtime": "codex"}, "opus": {"runtime": "claude"}},
        defaults={"worker": "codex", "reviewer": "opus"},
    ))
    warnings = ProjectService.trust_warnings(ctx)
    assert len(warnings) == 1
    assert "Yes, I trust this folder" in warnings[0]


@pytest.mark.parametrize("frontend", ["cli", "mcp"])
def test_project_add_records_folder_trust(
    ctx: Ctx, project_repo: Path, tmp_path: Path, frontend: str,
) -> None:
    from coban import mcp_server

    claude = tmp_path / "claude-config/.claude.json"
    codex = tmp_path / "codex-home/config.toml"
    claude.parent.mkdir(exist_ok=True)
    codex.parent.mkdir(exist_ok=True)
    claude.write_text(json.dumps({"projects": {str(project_repo): {"exampleSetting": 42}}}))
    codex.write_text(
        f'# keep this comment\nmodel = "configured"\n[projects."{project_repo}"]\n'
        'trust_level = "untrusted" # keep this too\n'
    )

    def add_project(name: str) -> str:
        if frontend == "mcp":
            return mcp_server.add_project(str(project_repo), name)
        result = CliRunner().invoke(app, ["project", "add", str(project_repo), "--name", name],
                                    terminal_width=240)
        assert result.exit_code == 0, result.output
        return result.output

    message = add_project("new")
    root = ctx.ws.worktrees_dir / "new"
    assert all(str(path) in message for path in (project_repo, root, claude, codex))
    assert "Trusted" in message
    projects = json.loads(claude.read_text())["projects"]
    assert projects[str(project_repo)] == {"exampleSetting": 42, "hasTrustDialogAccepted": True}
    assert projects[str(root)]["hasTrustDialogAccepted"] is True
    content = codex.read_text()
    assert "# keep this comment" in content and "# keep this too" in content
    config = tomllib.loads(content)
    assert config["model"] == "configured"
    assert all(config["projects"][str(path)]["trust_level"] == "trusted" for path in (project_repo, root))

    CliRunner().invoke(app, ["project", "remove", "new"])
    before = [store.stat().st_mtime_ns for store in (claude, codex)]
    add_project("new")
    assert [store.stat().st_mtime_ns for store in (claude, codex)] == before


@pytest.mark.parametrize("runtime", ["claude", "codex"])
def test_project_add_explains_unwritable_trust_store(
    ctx: Ctx, project_repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, runtime: str,
) -> None:
    blocked_home = tmp_path / "not-a-directory"
    blocked_home.touch()
    monkeypatch.setenv("CLAUDE_CONFIG_DIR" if runtime == "claude" else "CODEX_HOME", str(blocked_home))
    result = CliRunner().invoke(app, ["project", "add", str(project_repo), "--name", "new"], terminal_width=240)
    assert result.exit_code == 0, result.output
    message = " ".join(result.output.split())
    assert "Could not record" in message and str(blocked_home) in message
    if runtime == "claude":
        assert "hasTrustDialogAccepted" in message and "Yes, I trust this folder" in message
    else:
        assert 'trust_level = "trusted"' in message and "Trust and continue" in message
    ctx.ws.reload()
    assert ctx.cfg.project("new").name == "new"


@pytest.mark.parametrize("operation", ["add", "remove"])
@pytest.mark.parametrize("inline", ["", " # keep this check comment"])
def test_project_edit_keeps_comments_above_prompts(
    ctx: Ctx, project_repo: Path, operation: str, inline: str,
) -> None:
    config_path = ctx.ws.root / "coban.yaml"
    comment = "# Prompt policy\n# Keep these commands\n# Ask for everything else\n"
    config_path.write_text(
        'name: "test"\n'
        "projects:\n"
        "  - name: 'api'\n"
        f"    path: '{project_repo}'\n"
        "    target: 'main'\n"
        "    checks:\n"
        f'      - "uv run pytest -q"{inline}\n\n'
        f"{comment}"
        "prompts:\n"
        '  approve: ["git status"]\n'
    )
    ctx.ws.reload()
    args = (["add", str(project_repo), "--name", "new"] if operation == "add"
            else ["remove", "api"])
    result = CliRunner().invoke(app, ["project", *args])
    assert result.exit_code == 0, result.output
    rewritten = config_path.read_text()
    assert comment + "prompts:\n" in rewritten
    assert 'name: "test"' in rewritten
    assert '["git status"]' in rewritten
    ctx.ws.reload()
    assert [project.name for project in ctx.cfg.projects] == (
        ["api", "new"] if operation == "add" else []
    )
    if operation == "add":
        assert rewritten.index("name: new") < rewritten.index(comment)
        assert "name: 'api'" in rewritten
        assert '"uv run pytest -q"' in rewritten
        if inline:
            assert inline.strip() in rewritten


def test_project_remove_preserves_comments_on_the_project_list(ctx: Ctx) -> None:
    config_path = ctx.ws.root / "coban.yaml"
    config_path.write_text(
        'name: "test"\nprojects:\n'
        "  # Registered checkouts\n"
        "  - name: 'api'\n"
        "  - name: 'keep'\n"
        "    checks: [\"pytest\"]\n"
        "# Prompt policy\nprompts: {}\n"
    )
    ctx.ws.reload()
    result = CliRunner().invoke(app, ["project", "remove", "api"])
    assert result.exit_code == 0, result.output
    rewritten = config_path.read_text()
    assert "# Registered checkouts" in rewritten
    assert "name: 'keep'" in rewritten
    assert '["pytest"]' in rewritten
    assert "# Prompt policy\nprompts: {}" in rewritten


@pytest.mark.parametrize("header", [" # Managed by Coban", "\n  # Managed by Coban"])
def test_project_remove_last_project_keeps_valid_yaml_and_comments(ctx: Ctx, header: str) -> None:
    config_path = ctx.ws.root / "coban.yaml"
    config_path.write_text(
        'name: "test"\n'
        "# Projects in this workspace\n"
        f"projects:{header}\n"
        "- name: 'api'\n"
        "# Review policy\nreview:\n  enabled: false\n"
    )
    ctx.ws.reload()

    result = CliRunner().invoke(app, ["project", "remove", "api"])

    assert result.exit_code == 0, result.exception
    ctx.ws.reload()
    assert ctx.cfg.projects == []
    assert not ctx.cfg.review.enabled
    rewritten = config_path.read_text()
    assert 'name: "test"' in rewritten
    assert safe_load(rewritten)["projects"] == []
    assert "# Projects in this workspace" in rewritten
    assert "# Managed by Coban" in rewritten
    assert "# Review policy\nreview:" in rewritten


@pytest.mark.parametrize("operation", ["add", "remove"])
@pytest.mark.parametrize("comment", [
    "# Prompt policy\n# Keep these commands\n# Ask for everything else\n",
    "# Prompts\n\n# second para\n",
])
def test_project_edit_keeps_split_comments_after_flow_checks(
    ctx: Ctx, project_repo: Path, operation: str, comment: str,
) -> None:
    config_path = ctx.ws.root / "coban.yaml"
    config_path.write_text(
        'name: "test"\nprojects:\n'
        "  - name: 'keep'\n"
        "  - name: 'api'\n"
        f"    path: '{project_repo}'\n"
        '    checks: ["uv run pytest -q"]\n'
        f"{comment}prompts: {{}}\n"
    )
    ctx.ws.reload()
    args = (["add", str(project_repo), "--name", "new"] if operation == "add"
            else ["remove", "api"])
    result = CliRunner().invoke(app, ["project", *args])
    assert result.exit_code == 0, result.output
    ctx.ws.reload()
    assert [project.name for project in ctx.cfg.projects] == (
        ["keep", "api", "new"] if operation == "add" else ["keep"]
    )
    for _ in range(2):
        rewritten = config_path.read_text()
        assert comment + "prompts: {}\n" in rewritten
        for line in comment.splitlines():
            if line:
                assert rewritten.count(line) == 1
        assert "name: 'keep'" in rewritten
        if operation == "add":
            assert rewritten.index("name: new") < rewritten.index(comment)
            assert 'checks: ["uv run pytest -q"]' in rewritten
        ctx.ws.edit_config(lambda config: None)


@pytest.fixture
def feature_project(ctx: Ctx, project_repo: Path, tmp_path: Path) -> tuple[Path, Path]:
    from tests.conftest import git

    remote = tmp_path / "remote.git"
    git(tmp_path, "clone", "--bare", str(project_repo), str(remote))
    git(project_repo, "remote", "add", "origin", str(remote))
    git(project_repo, "fetch", "origin")
    git(project_repo, "switch", "-c", "feat/example")
    (project_repo / "feature.txt").write_text("feature\n")
    git(project_repo, "add", ".")
    git(project_repo, "commit", "-qm", "feature")
    git(project_repo, "push", "origin", "feat/example")
    config = ctx.ws.root / "coban.yaml"
    config.write_text(
        'name: "test"\nprojects:\n  - name: api\n'
        f"    path: '{project_repo}'\n"
        "    target: 'feat/example' # feature target\n"
        '    checks: ["pytest"]\n# Prompt policy\nprompts: {}\n'
    )
    ctx.ws.reload()
    return project_repo, remote


@pytest.mark.parametrize("merge", ["normal", "squash", "cherry"])
@pytest.mark.parametrize("frontend", ["service", "cli", "mcp"])
def test_finish_landed_feature(
    ctx: Ctx, feature_project: tuple[Path, Path], tmp_path: Path, merge: str, frontend: str,
) -> None:
    from coban import mcp_server
    from coban.core.projects.service import ProjectService
    from tests.conftest import git

    repo, remote = feature_project
    owner = tmp_path / "owner"
    git(tmp_path, "clone", str(remote), str(owner))
    if merge == "normal":
        git(owner, "merge", "--no-ff", "origin/feat/example", "-m", "merge feature")
    elif merge == "squash":
        git(owner, "merge", "--squash", "origin/feat/example")
        git(owner, "commit", "-qm", "squash feature")
    else:
        (owner / "other.txt").write_text("other\n")
        git(owner, "add", ".")
        git(owner, "commit", "-qm", "other work")
        git(owner, "cherry-pick", "origin/feat/example")
    # Later changes must not hide a historical squash tree match.
    (owner / "later.txt").write_text("later\n")
    git(owner, "add", ".")
    git(owner, "commit", "-qm", "later work")
    git(owner, "push", "origin", "main")
    if frontend == "cli":
        result = CliRunner().invoke(app, ["project", "finish", "api"])
        assert result.exit_code == 0, result.output
        message = " ".join(result.output.split())
    elif frontend == "mcp":
        message = mcp_server.finish_project("api")
    else:
        message = ProjectService.finish(ctx, "api")
    assert {"normal": "ancestor", "squash": "tree match", "cherry": "patches upstream"}[merge] in message
    assert "remote branch still exists" in message
    assert git(repo, "branch", "--show-current") == "main"
    assert git(repo, "rev-parse", "HEAD") == git(owner, "rev-parse", "HEAD")
    assert "feat/example" not in git(repo, "branch", "--list")
    assert git(remote, "rev-parse", "refs/heads/feat/example")
    ctx.ws.reload()
    assert ctx.cfg.project("api").target == "main"
    rewritten = (ctx.ws.root / "coban.yaml").read_text()
    assert "# feature target" in rewritten
    assert '# Prompt policy\nprompts: {}' in rewritten
    assert 'checks: ["pytest"]' in rewritten


@pytest.mark.parametrize("force", [False, True])
def test_finish_unlanded_feature(ctx: Ctx, feature_project: tuple[Path, Path], force: bool) -> None:
    from coban.config import ConfigError
    from coban.core.projects.service import ProjectService
    from tests.conftest import git

    repo, remote = feature_project
    if force:
        git(remote, "branch", "-D", "feat/example")
        assert "remote branch does not exist" in ProjectService.finish(ctx, "api", force=True)
        assert ctx.cfg.project("api").target == "main"
    else:
        with pytest.raises(ConfigError, match="not landed"):
            ProjectService.finish(ctx, "api")
        assert git(repo, "branch", "--show-current") == "feat/example"
        assert ctx.cfg.project("api").target == "feat/example"


@pytest.mark.parametrize("status", [
    "todo", "running", "changes_requested", "in_review", "approved", "blocked", "submitted",
])
def test_finish_refuses_active_tasks(ctx: Ctx, feature_project: tuple[Path, Path], status: str) -> None:
    from coban.config import ConfigError
    from coban.core.projects.service import ProjectService
    from coban.core.tasks.service import TaskService

    task = TaskService.create(ctx, "api", "Unfinished", status=status)
    with pytest.raises(ConfigError, match=rf"active task.*T-{task.id}\b"):
        ProjectService.finish(ctx, "api", force=True)
    assert ctx.cfg.project("api").target == "feat/example"


def test_finish_lists_all_refusing_tasks(ctx: Ctx, feature_project: tuple[Path, Path]) -> None:
    from coban.config import ConfigError
    from coban.core.projects.service import ProjectService
    from coban.core.tasks.service import TaskService

    first = TaskService.create(ctx, "api", "Blocked", status="blocked")
    second = TaskService.create(ctx, "api", "PR open", status="submitted")
    with pytest.raises(ConfigError, match=rf"T-{first.id}, T-{second.id}"):
        ProjectService.finish(ctx, "api", force=True)


@pytest.mark.parametrize("status", ["draft", "failed", "cancelled", "merged"])
def test_finish_allows_inactive_tasks(ctx: Ctx, feature_project: tuple[Path, Path], status: str) -> None:
    from coban.core.projects.service import ProjectService
    from coban.core.tasks.service import TaskService

    TaskService.create(ctx, "api", "Inactive", status=status)
    ProjectService.finish(ctx, "api", force=True)
    assert ctx.cfg.project("api").target == "main"


def test_finish_holds_project_merge_lock(
    ctx: Ctx, feature_project: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch,
) -> None:
    import fcntl
    import subprocess
    from typing import Any

    from coban.core.projects.service import ProjectService

    run = subprocess.run
    checked: set[str] = set()
    lock = ctx.ws.state_dir / "merge-api.lock"

    def check_lock(args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        for operation in ("switch", "pull", "branch"):
            if operation in args:
                with lock.open("a") as handle, pytest.raises(BlockingIOError):
                    fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                checked.add(operation)
        return run(args, **kwargs)

    monkeypatch.setattr(subprocess, "run", check_lock)
    ProjectService.finish(ctx, "api", force=True)
    assert checked == {"switch", "pull", "branch"}
    with lock.open("a") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)


@pytest.mark.parametrize("tracked", [False, True])
def test_finish_refuses_dirty_checkout(
    ctx: Ctx, feature_project: tuple[Path, Path], tracked: bool,
) -> None:
    from coban.config import ConfigError
    from coban.core.projects.service import ProjectService

    repo, _ = feature_project
    (repo / ("README.md" if tracked else "untracked.txt")).write_text("dirty\n")
    with pytest.raises(ConfigError, match="dirty"):
        ProjectService.finish(ctx, "api", force=True)
    assert ctx.cfg.project("api").target == "feat/example"


def test_finish_refuses_default_target(ctx: Ctx, feature_project: tuple[Path, Path]) -> None:
    from coban.config import ConfigError
    from coban.core.projects.service import ProjectService

    ctx.ws.edit_config(lambda config: config["projects"][0].update(target="main"))
    with pytest.raises(ConfigError, match="already targets the default branch"):
        ProjectService.finish(ctx, "api", force=True)


def test_finish_keeps_feature_and_target_when_default_diverged(
    ctx: Ctx, feature_project: tuple[Path, Path], tmp_path: Path,
) -> None:
    from coban import gitops
    from coban.core.projects.service import ProjectService
    from tests.conftest import git

    repo, remote = feature_project
    git(repo, "switch", "main")
    (repo / "local.txt").write_text("local\n")
    git(repo, "add", ".")
    git(repo, "commit", "-qm", "local work")
    git(repo, "switch", "feat/example")
    owner = tmp_path / "owner"
    git(tmp_path, "clone", str(remote), str(owner))
    git(owner, "merge", "--ff-only", "origin/feat/example")
    git(owner, "push", "origin", "main")
    with pytest.raises(gitops.GitError, match="pull"):
        ProjectService.finish(ctx, "api")
    assert ctx.cfg.project("api").target == "feat/example"
    assert git(repo, "rev-parse", "refs/heads/feat/example")


def test_finish_uses_remote_head_without_a_local_default_branch(
    ctx: Ctx, feature_project: tuple[Path, Path],
) -> None:
    from coban.core.projects.service import ProjectService
    from tests.conftest import git

    repo, remote = feature_project
    git(remote, "branch", "-m", "main", "trunk")
    git(remote, "update-ref", "refs/heads/trunk", git(repo, "rev-parse", "HEAD"))
    assert "ancestor" in ProjectService.finish(ctx, "api")
    assert git(repo, "branch", "--show-current") == "trunk"
    assert ctx.cfg.project("api").target == "trunk"
