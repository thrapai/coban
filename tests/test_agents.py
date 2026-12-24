"""Agent services preserve starter files and reject overwrites."""

from importlib.metadata import EntryPoint

import pytest
from typer.testing import CliRunner

from coban.cli import app
from coban.core.agents.service import AgentService
from coban.core.context import Ctx
from coban.core.errors import UserInputError
from tests.conftest import write_agent


@pytest.mark.parametrize("custom", [False, True])
def test_create_agent_preserves_starter_and_readers(ctx: Ctx, custom: bool) -> None:
    if custom:
        path = AgentService.create(ctx, "dev", "codex", " model ", "reviewer",
                                   ["src/**", "docs/**"], ' A "helper" 🐑 ')
        frontmatter = (
            'description: " A \\"helper\\" \\ud83d\\udc11 "\nruntime: codex\n'
            'models:\n  "codex": " model "\nrole: reviewer\nowns: ["src/**", "docs/**"]\n'
        )
    else:
        path = AgentService.create(ctx, "dev")
        frontmatter = 'description: ""\nrole: worker\nowns: []\n'
    expected = (
        "---\n" + frontmatter + "---\n\nYou are the dev on this team.\n\n"
        "- What you're responsible for: ...\n- How you work: ...\n"
        "- What good looks like: ...\n"
    )
    assert path.read_bytes() == expected.encode()
    assert AgentService.show(ctx, "dev") == expected
    assert AgentService.list(ctx)["dev"].runtime == "codex"
    with pytest.raises(UserInputError, match="already exists"):
        AgentService.create(ctx, "dev")
    assert path.read_bytes() == expected.encode()


def test_create_agent_profile_writes_only_non_default_hint(ctx: Ctx) -> None:
    from coban.config import ConfigError

    ctx.ws.edit_config(lambda config: config.update(
        profiles={
            "codex": {"runtime": "codex", "effort": "medium"},
            "fast": {"runtime": "claude", "model": "claude-sonnet-5", "effort": "low"},
            "opus": {"runtime": "claude", "effort": "high"},
        },
        defaults={"worker": "codex", "reviewer": "opus"},
    ))
    default_worker = AgentService.create(ctx, "default-worker", profile="codex")
    assert "profile:" not in default_worker.read_text()
    assert "runtime:" not in default_worker.read_text()

    docs = AgentService.create(ctx, "docs", profile="fast")
    assert "profile: fast\n" in docs.read_text()
    assert AgentService.list(ctx)["docs"].profile == "fast"

    second_reviewer = AgentService.create(ctx, "second-reviewer", role="reviewer")
    assert "profile:" not in second_reviewer.read_text()
    assert "runtime:" not in second_reviewer.read_text()
    assert AgentService.resolve_display(ctx, AgentService.list(ctx)["second-reviewer"])[:2] == ("opus", "claude")

    with pytest.raises(ConfigError, match="unknown profile 'missing'"):
        AgentService.create(ctx, "bad", profile="missing")
    with pytest.raises(UserInputError, match="cannot combine profile"):
        AgentService.create(ctx, "mixed", runtime="codex", profile="fast")


def test_agent_validate_checks_map_keys_without_loading_plugins(ctx: Ctx, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("coban.runtimes.entry_points", lambda *, group: [
        EntryPoint("plugin-cli", "missing_module:Runtime", group),
    ])
    ctx.ws.edit_config(lambda config: config.update(
        runtimes={"custom-cli": {"command": "custom {model}"}},
        models={"custom-cli": "workspace-model", "unknown-workspace": "model"},
    ))
    write_agent(ctx.ws.root, "backend", "true", extra=(
        "models: {codex: model, custom-cli: model, plugin-cli: model, unknown-agent: model}\n"
    ))
    write_agent(ctx.ws.root, "qa", "true")
    result = CliRunner().invoke(app, ["agent", "validate"])
    assert result.exit_code == 1
    assert "workspace models: unknown runtime 'unknown-workspace'" in result.output
    assert "agent backend models: unknown runtime 'unknown-agent'" in result.output
    assert result.output.count("unknown runtime") == 2


def test_agent_validate_checks_profiles_efforts_defaults_and_agent_hints(
    ctx: Ctx, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("coban.runtimes.entry_points", lambda *, group: [
        EntryPoint("plugin-cli", "missing_module:Runtime", group),
    ])
    ctx.ws.edit_config(lambda config: config.update(
        runtimes={"gem": {"command": "gem -m {model} {effort}"}},
        profiles={
            "bad-rt": {"runtime": "nonexistent"},
            "bad-codex": {"runtime": "codex", "efforts": ["low", "max"]},
            "bad-claude": {"runtime": "claude", "efforts": ["none", "high"]},
            "bad-shell-default": {"runtime": "shell", "effort": "low"},
            "bad-shell-list": {"runtime": "shell", "efforts": ["low"]},
            "ok-agy": {"runtime": "agy", "effort": "max", "efforts": ["none", "low", "medium", "high", "xhigh", "max"]},
            "ok-yaml": {"runtime": "gem", "effort": "max", "efforts": ["max"]},
            "ok-plugin": {"runtime": "plugin-cli", "effort": "xhigh", "efforts": ["xhigh"]},
            "ok-shell": {"runtime": "shell"},
        },
        defaults={"worker": "missing-worker", "qa": "missing-qa", "reviewer": "missing-reviewer"},
    ))
    (ctx.ws.root / "agents/reviewer.md").write_text("---\nrole: reviewer\nprofile: ok-agy\n---\nReview\n")
    (ctx.ws.root / "agents/broken.md").write_text("---\nrole: worker\nprofile: missing-prof\nruntime: codex\n---\n")
    result = AgentService.validate(ctx)
    errors = "\n".join(result.errors)
    assert "profile bad-rt: unknown runtime 'nonexistent'" in errors
    assert (
        "profile bad-codex: runtime 'codex' does not support effort 'max' "
        "(supported: none, low, medium, high, xhigh)"
    ) in errors
    assert (
        "profile bad-claude: runtime 'claude' does not support effort 'none' "
        "(supported: low, medium, high, xhigh, max)"
    ) in errors
    assert "profile bad-shell-default: runtime 'shell' does not support effort 'low' (supported: none)" in errors
    assert "profile bad-shell-list: runtime 'shell' does not support effort 'low' (supported: none)" in errors
    assert "defaults.worker: unknown profile 'missing-worker'" in errors
    assert "defaults.qa: unknown profile 'missing-qa'" in errors
    assert "defaults.reviewer: unknown profile 'missing-reviewer'" in errors
    assert "agent broken: unknown profile 'missing-prof'" in errors
    assert "agent broken: cannot mix profile with legacy field(s): runtime" in errors
    for valid_profile in ("ok-agy", "ok-yaml", "ok-plugin", "ok-shell"):
        assert valid_profile not in errors


def test_agent_validate_profile_warnings_exit_zero(ctx: Ctx) -> None:
    ctx.ws.edit_config(lambda config: config.update(
        runtimes={"gem": {"command": "gem {model}"}},
        profiles={
            "codex": {"runtime": "codex", "args": ["--full-auto"]},
            "agy-dup": {"runtime": "agy", "model": "gemini-4-hydrogen-high", "effort": "medium"},
            "agy-clean": {"runtime": "agy", "model": "gemini-4-hydrogen-high"},
            "gem": {"runtime": "gem", "args": ["--fast"]},
            "shell": {"runtime": "shell", "args": ["-x"]},
        },
        defaults={"worker": "codex", "reviewer": "agy-dup"},
    ))
    (ctx.ws.root / "agents/reviewer.md").write_text("---\nrole: reviewer\n---\nReview\n")
    (ctx.ws.root / "agents/backend.md").write_text("---\nrole: worker\nprofile: codex\n---\nBuild\n")
    (ctx.ws.root / "agents/qa.md").write_text("---\nrole: qa\nprofile: agy-clean\n---\nTest\n")
    result = CliRunner().invoke(app, ["agent", "validate"])
    assert result.exit_code == 0, result.output
    assert "profile 'codex' sets args on confined runtime 'codex'" in result.output
    assert "profile 'agy-dup' model 'gemini-4-hydrogen-high' already carries an effort suffix" in result.output
    assert "agy-clean" not in result.output
    assert "profile 'gem'" not in result.output
    assert "profile 'shell'" not in result.output


def test_agent_validate_reports_legacy_warnings_before_and_clean_after_migrate(ctx: Ctx) -> None:
    from coban.core.tasks.service import TaskService
    from coban.core.workspace.service import WorkspaceService

    ctx.ws.edit_config(lambda config: config.update(models={"codex": "gpt-5.4"}))
    (ctx.ws.root / "agents/backend.md").write_text("---\nruntime: codex\neffort: medium\n---\nBuild.\n")
    (ctx.ws.root / "agents/qa.md").write_text("---\nrole: qa\nruntime: codex\n---\nTest.\n")
    (ctx.ws.root / "agents/confined.md").write_text("---\nruntime: claude\nargs: ['--verbose']\n---\nWork.\n")
    (ctx.ws.root / "agents/reviewer.md").write_text("---\nrole: reviewer\nruntime: claude\n---\nReview.\n")
    task = TaskService.create(
        ctx, "api", "Legacy override", agent="backend", runtime="codex", review_runtime="claude", status="todo",
    )

    before = CliRunner().invoke(app, ["agent", "validate"])
    assert before.exit_code == 0, before.output
    assert "coban.yaml uses legacy models:" in before.output
    assert "agent backend uses legacy frontmatter field(s): effort, runtime" in before.output
    assert "agent confined sets args on confined runtime 'claude'" in before.output
    assert f"task T-{task.id} uses legacy runtime, review_runtime" in before.output
    assert before.output.count("coban migrate") >= 4

    WorkspaceService.migrate_profiles(ctx)
    after = AgentService.validate(ctx)
    assert after.errors == []
    assert not any("coban migrate" in warning for warning in after.warnings)
    assert any("sets args on confined runtime 'claude'" in warning for warning in after.warnings)
