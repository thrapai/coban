"""Tests for config."""

from pathlib import Path

import pytest
from pydantic import ValidationError

from coban.config import (
    EFFORTS,
    AgentDef,
    ConfigError,
    DefaultsDef,
    ProfileDef,
    WorkspaceConfig,
    load_agent,
    load_workspace_config,
    parse_duration,
)
from coban.core.context import Ctx
from coban.core.profiles.service import ProfileService
from tests.conftest import write_agent


@pytest.mark.parametrize("contents", ["", "bubi: {}\n"])
def test_workspace_config_defaults(tmp_path: Path, contents: str) -> None:
    path = tmp_path / "coban.yaml"
    path.write_text(contents)
    config = load_workspace_config(path)
    assert config.projects_dir == "~/.coban/projects"
    assert config.worktrees_dir == "~/.coban/worktrees"
    assert config.bubi.interval == 15
    assert not config.remote_control.coban
    assert not config.remote_control.sheep


def test_workspace_config_keeps_explicit_settings(tmp_path: Path) -> None:
    path = tmp_path / "coban.yaml"
    path.write_text("projects_dir: ~/coban/projects\nworktrees_dir: ~/coban/worktrees\n"
                    "bubi: {interval: 60s}\nremote_control: {coban: true}\n")
    config = load_workspace_config(path)
    assert config.projects_dir == "~/coban/projects"
    assert config.worktrees_dir == "~/coban/worktrees"
    assert config.bubi.interval == 60
    assert config.remote_control.coban


@pytest.mark.parametrize("setup", [None, [], ["  uv sync --locked  "]])
def test_project_setup_config(ctx: Ctx, setup: list[str] | None) -> None:
    write_agent(ctx.ws.root, "backend", "true")
    write_agent(ctx.ws.root, "qa", "true")
    if setup is not None:
        ctx.ws.edit_config(lambda config: config["projects"][0].update(setup=setup))
    assert ctx.cfg.project("api").setup == (setup or [])
    assert ctx.ws.validate().errors == []


def test_durations():
    assert parse_duration("90s") == 90
    assert parse_duration("15m") == 900
    assert parse_duration("2h") == 7200
    assert parse_duration(30) == 30
    with pytest.raises(ValueError):
        parse_duration("soon")


def test_agent_frontmatter(tmp_path):
    f = tmp_path / "be.md"
    f.write_text("---\nruntime: codex\nowns: ['api/**']\nlimits: {max_runtime: 10m}\n---\nHi\n")
    a = load_agent(f)
    assert (a.name, a.runtime, a.owns, a.limits.max_runtime, a.instructions) == (
        "be", "codex", ["api/**"], 600, "Hi")


@pytest.mark.parametrize("frontmatter,runtime", [
    ("", "codex"),
    ("role: worker\n", "codex"),
    ("role: reviewer\n", "claude"),
    ("role: qa\n", "codex"),
    ("role: reviewer\nruntime: custom-cli\n", "custom-cli"),
    ("role: worker\nruntime: claude\n", "claude"),
])
def test_agent_runtime_defaults_by_role(tmp_path: Path, frontmatter: str, runtime: str) -> None:
    path = tmp_path / "dev.md"
    path.write_text(f"---\n{frontmatter}---\nInstructions\n")
    assert load_agent(path).runtime == runtime


@pytest.mark.parametrize(("frontmatter", "runtime"), [
    ("role: reviewer\n", "claude"),
    ("runtime: shell\n", "shell"),
])
def test_legacy_model_belongs_to_agent_default_runtime(tmp_path: Path, frontmatter: str, runtime: str) -> None:
    path = tmp_path / "dev.md"
    path.write_text(f"---\n{frontmatter}model: role-model\n---\n")
    assert load_agent(path).models == {runtime: "role-model"}


def test_agent_rejects_both_model_fields(tmp_path: Path) -> None:
    path = tmp_path / "dev.md"
    path.write_text("---\nmodel: legacy\nmodels: {}\n---\n")
    with pytest.raises(ConfigError, match="use either model or models"):
        load_agent(path)


def test_agent_bad_field_names_file(tmp_path: Path) -> None:
    f = tmp_path / "x.md"
    f.write_text("---\nruntim: claude\n---\n")
    with pytest.raises(ConfigError, match="x.md") as error:
        load_agent(f)
    assert isinstance(error.value, ValueError)
    assert isinstance(error.value.__cause__, ValidationError)


def test_validate_reports_unknown_skill(ctx):
    write_agent(ctx.ws.root, "dev", "true", extra="skills: [nope]\n")
    assert any("unknown skill 'nope'" in p for p in ctx.ws.validate().errors)


@pytest.mark.parametrize("extra", [
    "effort: high\nefforts: [low, medium]\n",
    "effort: max\n",
    "effort: turbo\n",
    "efforts: [low, turbo]\n",
])
def test_agent_rejects_invalid_effort(ctx: Ctx, extra: str) -> None:
    write_agent(ctx.ws.root, "dev", "true", extra=extra)
    with pytest.raises(ConfigError, match="low.*medium.*high|low, medium|none.*low.*medium.*high.*xhigh.*max"):
        ctx.ws.agent("dev")


def test_agent_effort_defaults() -> None:
    agent = AgentDef(name="dev")
    assert agent.effort is None
    assert agent.efforts == ["low", "medium", "high"]
    assert agent.profile is None
    assert "runtime" not in agent.model_fields_set


def test_agent_accepts_profile_hint_and_expanded_efforts(tmp_path: Path) -> None:
    hinted = tmp_path / "docs.md"
    hinted.write_text("---\nrole: worker\nprofile: fast\n---\nWrite concise docs.\n")
    agent = load_agent(hinted)
    assert agent.profile == "fast"
    assert "runtime" not in agent.model_fields_set

    expanded = tmp_path / "deep.md"
    expanded.write_text("---\neffort: xhigh\nefforts: [none, low, medium, high, xhigh, max]\n---\n")
    deep = load_agent(expanded)
    assert deep.effort == "xhigh"
    assert tuple(deep.efforts) == EFFORTS


def test_workspace_profiles_and_defaults_parsing(tmp_path: Path) -> None:
    path = tmp_path / "coban.yaml"
    path.write_text(
        "profiles:\n"
        "  codex: {runtime: codex, model: gpt-6.2-sol, effort: medium, efforts: [low, medium, high, xhigh]}\n"
        "  neon: {runtime: agy, model: gemini-4-neon, efforts: []}\n"
        "  opus: {runtime: claude, model: claude-opus-5-5, effort: high, efforts: [medium, high, max],\n"
        "         permission_mode: acceptEdits, remote_control: true}\n"
        "defaults:\n"
        "  worker: codex\n"
        "  qa: neon\n"
        "  reviewer: opus\n"
    )
    cfg = load_workspace_config(path)
    assert cfg.profiles["codex"].model == "gpt-6.2-sol"
    assert cfg.profiles["codex"].efforts == ["low", "medium", "high", "xhigh"]
    assert cfg.profiles["neon"].efforts == []
    assert cfg.profiles["opus"].effort == "high"
    assert cfg.profiles["opus"].permission_mode == "acceptEdits"
    assert cfg.profiles["opus"].remote_control is True
    assert cfg.defaults == DefaultsDef(worker="codex", qa="neon", reviewer="opus")


@pytest.mark.parametrize("payload", [
    {"model": "missing-runtime"},
    {"runtime": "codex", "unknown": 1},
    {"runtime": "codex", "effort": "turbo"},
    {"runtime": "codex", "efforts": ["low", "turbo"]},
    {"runtime": "codex", "effort": "high", "efforts": ["low", "medium"]},
    {"runtime": "agy", "effort": "low", "efforts": []},
    {"runtime": "claude", "effort": "max"},
])
def test_profile_def_validation_rejects_invalid_definitions(payload: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        ProfileDef.model_validate(payload)


def test_profile_service_implicit_and_explicit_profiles(tmp_path: Path) -> None:
    minimal = tmp_path / "minimal.yaml"
    minimal.write_text("name: minimal\n")
    cfg = load_workspace_config(minimal)
    assert cfg.profiles == {}
    listed = ProfileService.list(cfg)
    assert listed == {"codex": ProfileDef(runtime="codex"), "claude": ProfileDef(runtime="claude")}
    assert ProfileService.get(cfg, "codex") == ProfileDef(runtime="codex")
    with pytest.raises(ConfigError, match="unknown profile 'missing'"):
        ProfileService.get(cfg, "missing")

    explicit = WorkspaceConfig(profiles={"fast": ProfileDef(runtime="claude")})
    assert list(ProfileService.list(explicit)) == ["fast"]
    empty = WorkspaceConfig(profiles={})
    assert ProfileService.list(empty) == {}


def test_profile_service_effective_efforts_intersects_runtime_support() -> None:
    cfg = WorkspaceConfig(runtimes={"gem": {"command": "gem {effort}"}})  # type: ignore[arg-type]
    assert ProfileService.effective_efforts(cfg, ProfileDef(runtime="codex")) == ["low", "medium", "high"]
    assert ProfileService.effective_efforts(cfg, ProfileDef(runtime="claude")) == ["low", "medium", "high"]
    assert ProfileService.effective_efforts(cfg, ProfileDef(runtime="agy")) == ["low", "medium", "high"]
    assert ProfileService.effective_efforts(cfg, ProfileDef(runtime="shell")) == []
    assert ProfileService.effective_efforts(cfg, ProfileDef(runtime="gem")) == ["low", "medium", "high"]
    assert ProfileService.effective_efforts(cfg, ProfileDef(runtime="agy", efforts=[])) == []
    assert ProfileService.effective_efforts(
        cfg, ProfileDef(runtime="claude", efforts=["medium", "high", "max"]),
    ) == ["medium", "high", "max"]
    assert ProfileService.effective_efforts(
        cfg, ProfileDef(runtime="plugin"), supported_efforts=("low", "max"),
    ) == ["low"]


def test_profile_service_resolution_order_and_effort_validation() -> None:
    cfg = WorkspaceConfig.model_validate({
        "profiles": {
            "codex": {"runtime": "codex", "effort": "medium", "efforts": ["low", "medium", "high", "xhigh"]},
            "qa-prof": {"runtime": "agy", "model": "gemini-4-hydrogen", "effort": "low"},
            "opus": {"runtime": "claude", "effort": "high", "efforts": ["medium", "high", "max"]},
            "fast": {"runtime": "claude", "efforts": ["low", "medium"]},
            "neon": {"runtime": "agy", "model": "gemini-4-neon", "efforts": []},
        },
        "defaults": {"worker": "codex", "qa": "qa-prof", "reviewer": "opus"},
    })
    worker = AgentDef(name="backend", role="worker")
    hinted_worker = AgentDef(name="docs", role="worker", profile="fast")
    qa_agent = AgentDef(name="qa", role="qa")
    hinted_qa = AgentDef(name="qa-fast", role="qa", profile="fast")
    reviewer = AgentDef(name="reviewer", role="reviewer")
    hinted_reviewer = AgentDef(name="rev-fast", role="reviewer", profile="fast")

    # Worker: task -> agent -> defaults.worker
    assert ProfileService.resolve(cfg, "worker", agent=worker).name == "codex"
    assert ProfileService.resolve(cfg, "worker", agent=worker).effort == "medium"
    assert ProfileService.resolve(cfg, "worker", agent=hinted_worker).name == "fast"
    assert ProfileService.resolve(cfg, "worker", agent=hinted_worker).effort is None
    assert ProfileService.resolve(
        cfg, "worker", task_profile="opus", agent=hinted_worker, task_effort="max",
    ).name == "opus"
    assert ProfileService.resolve(
        cfg, "worker", task_profile="opus", agent=hinted_worker, task_effort="max",
    ).effort == "max"

    # QA agents launched as run.role == "worker" still inspect agent.role == "qa"
    assert ProfileService.resolve(cfg, "worker", agent=qa_agent).name == "qa-prof"
    assert ProfileService.resolve(cfg, "qa", agent=qa_agent).name == "qa-prof"
    assert ProfileService.resolve(cfg, "worker", agent=hinted_qa).name == "fast"
    assert ProfileService.resolve(cfg, "worker", task_profile="codex", agent=hinted_qa).name == "codex"

    # defaults.qa falls back to defaults.worker when omitted
    no_qa_default = cfg.model_copy(update={"defaults": DefaultsDef(worker="codex", reviewer="opus")})
    assert ProfileService.resolve(no_qa_default, "worker", agent=qa_agent).name == "codex"
    assert ProfileService.resolve(no_qa_default, "qa").name == "codex"

    # Reviewer: task review_profile -> reviewer_agent.profile -> defaults.reviewer
    assert ProfileService.resolve(cfg, "reviewer", agent=reviewer).name == "opus"
    assert ProfileService.resolve(cfg, "reviewer", agent=reviewer).effort == "high"
    assert ProfileService.resolve(cfg, "reviewer", agent=hinted_reviewer).name == "fast"
    assert ProfileService.resolve(
        cfg, "reviewer", task_profile="codex", agent=hinted_reviewer, task_effort="xhigh",
    ).effort == "xhigh"

    # Effort validation against resolved profile's efforts
    with pytest.raises(ConfigError, match="effort 'high' for profile 'neon' is not allowed; allowed levels: none"):
        ProfileService.resolve(cfg, "worker", task_profile="neon", task_effort="high")
    with pytest.raises(
        ConfigError, match="review_effort 'low' for profile 'opus' is not allowed; allowed levels: medium, high, max",
    ):
        ProfileService.resolve(cfg, "reviewer", agent=reviewer, task_effort="low")
    with pytest.raises(ConfigError, match="unknown role 'admin'"):
        ProfileService.resolve(cfg, "admin")
    shell_cfg = WorkspaceConfig.model_validate({
        "profiles": {"sh": {"runtime": "shell", "effort": "low"}},
        "defaults": {"worker": "sh", "reviewer": "sh"},
    })
    with pytest.raises(ConfigError, match="effort 'low' for profile 'sh' is not allowed; allowed levels: none"):
        ProfileService.resolve(shell_cfg, "worker")


def test_read_rules_can_be_disabled_or_overridden(tmp_path: Path) -> None:
    path = tmp_path / "coban.yaml"
    path.write_text("prompts: {read: [cat, git show]}\n")
    assert load_workspace_config(path).prompts.read == ["cat", "git show"]
    path.write_text("prompts: {read: []}\n")
    assert load_workspace_config(path).prompts.read == []


def test_workspace_approval_policy_path(tmp_path: Path) -> None:
    """Prefer the configured policy and warn when relying on the legacy default."""
    from coban.workspace import Workspace, init_workspace

    ws = init_workspace(tmp_path / "workspace")
    default = ws.root / "approvals.md"
    legacy = ws.root / ".claude/skills/coban/approvals.md"
    assert ws.approval_policy_path == default and default.is_file()
    assert not ws.coban_warnings()
    default.unlink()
    legacy.parent.mkdir(parents=True, exist_ok=True)
    legacy.write_text("# Legacy workspace policy\n")
    assert ws.approval_policy_path == legacy
    assert any("deprecated" in warning for warning in ws.coban_warnings())

    (ws.root / "coban.yaml").write_text("prompts: {policy: policy/permissions.md}\n")
    ws = Workspace(ws.root)
    assert ws.approval_policy_path == ws.root / "policy/permissions.md"
    assert not ws.coban_warnings()
