"""Idempotent workspace migration from legacy runtime fields to named profiles."""

from __future__ import annotations

from pathlib import Path

import pytest
from typer.testing import CliRunner

from coban.cli import app
from coban.config import ConfigError, split_frontmatter
from coban.core.agents.service import AgentService
from coban.core.context import Ctx
from coban.core.projects.service import ProjectService
from coban.core.tasks.service import TaskService
from coban.core.workspace.service import WorkspaceService
from coban.workspace import init_workspace


def _make_workspace(
    tmp_path: Path,
    project_repo: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    name: str = "mig",
    agents: dict[str, str] | None = None,
    extra_config: str = "",
) -> Ctx:
    ws = init_workspace(tmp_path / name, name=name)
    monkeypatch.setenv("COBAN_WORKSPACE", str(ws.root))
    ws.edit_config(lambda data: (data.pop("profiles", None), data.pop("defaults", None)))
    cfg_path = ws.root / "coban.yaml"
    cfg = cfg_path.read_text()
    cfg = cfg.replace("projects_dir: ~/.coban/projects", f"projects_dir: {tmp_path / 'projects'}")
    cfg = cfg.replace("worktrees_dir: ~/.coban/worktrees", f"worktrees_dir: {tmp_path / 'wt'}")
    if extra_config:
        cfg = cfg.rstrip() + "\n\n" + extra_config.lstrip()
    cfg_path.write_text(cfg)
    if agents is not None:
        for path in (ws.root / "agents").glob("*.md"):
            path.unlink()
        for wf in (ws.root / "workflows").glob("*.y*ml"):
            wf.unlink()
        for agent_name, content in agents.items():
            (ws.root / "agents" / f"{agent_name}.md").write_text(content)
    c = Ctx(ws)
    ProjectService.add(c, path=str(project_repo))
    return c


def _launch_snapshot(ctx: Ctx, role: str, agent_name: str, task_id: int | None = None) -> tuple[object, ...]:
    agent = ctx.ws.agent(agent_name)
    if task_id is not None:
        task = TaskService.task(ctx.store, task_id)
        resolved = TaskService.resolve_for_task(ctx, task, role, agent=agent)
    else:
        resolved = TaskService.resolve_launch(ctx, role, agent=agent)
    return (
        resolved.profile.runtime,
        resolved.profile.model,
        resolved.effort,
        tuple(resolved.profile.args),
        resolved.profile.permission_mode or "acceptEdits",
        resolved.profile.remote_control,
    )


def test_migrate_minimal_workspace_is_idempotent_and_validates_clean(
    tmp_path: Path, project_repo: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    c = _make_workspace(
        tmp_path,
        project_repo,
        monkeypatch,
        agents={"reviewer": "---\nrole: reviewer\n---\nReview carefully.\n"},
    )
    before_reviewer = _launch_snapshot(c, "reviewer", "reviewer")
    before_worker = TaskService.resolve_launch(c, "worker")

    first = WorkspaceService.migrate_profiles(c)
    assert first.changed is True
    assert first.config_changed is True
    assert first.agents_updated == ()
    assert first.tasks_updated == ()
    assert first.summary == "Migrated workspace to profiles: coban.yaml"
    assert set(c.cfg.profiles) == {"codex", "claude"}
    assert c.cfg.defaults.worker == "codex"
    assert c.cfg.defaults.reviewer == "claude"
    assert c.cfg.defaults.qa is None
    assert (c.ws.root / "agents/reviewer.md").read_text() == "---\nrole: reviewer\n---\nReview carefully.\n"

    # Re-run is a strict no-op.
    config_text = (c.ws.root / "coban.yaml").read_text()
    second = WorkspaceService.migrate_profiles(c)
    assert second.changed is False
    assert second.changes == ()
    assert second.summary is None
    assert (c.ws.root / "coban.yaml").read_text() == config_text

    # Launches identically and validates clean.
    assert _launch_snapshot(c, "reviewer", "reviewer") == before_reviewer
    after_worker = TaskService.resolve_launch(c, "worker")
    assert (after_worker.profile.runtime, after_worker.profile.model, after_worker.effort) == (
        before_worker.profile.runtime, before_worker.profile.model, before_worker.effort,
    )
    validation = AgentService.validate(c)
    assert validation.errors == []
    assert validation.warnings == []


def test_migrate_per_agent_runtime_model_efforts_and_deduplication(
    tmp_path: Path, project_repo: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    backend_body = "\nKeep services small.\n\n- Keep tests fast.\n"
    docs_body = "\nKeep guides short and scannable.\n"
    c = _make_workspace(
        tmp_path,
        project_repo,
        monkeypatch,
        extra_config=(
            "# Model overrides\n"
            "models:\n"
            "  codex: gpt-5.4\n"
            "  claude: claude-opus-4\n"
            "  agy: gemini-4-neon\n"
        ),
        agents={
            "backend": (
                "---\n"
                "description: Backend services\n"
                "runtime: codex\n"
                "effort: medium\n"
                "skills: []\n"
                "owns: ['src/**']\n"
                "# keep this comment\n"
                "---" + backend_body
            ),
            "frontend": (
                "---\n"
                "description: Frontend UI\n"
                "runtime: codex\n"
                "effort: medium\n"
                "owns: ['web/**']\n"
                "---\nBuild UI.\n"
            ),
            "docs": (
                "---\n"
                "description: Docs writer\n"
                "runtime: claude\n"
                "model: claude-sonnet-4\n"
                "effort: low\n"
                "efforts: [low, medium]\n"
                "permission_mode: default\n"
                "remote_control: true\n"
                "owns: ['docs/**']\n"
                "---" + docs_body
            ),
            "qa": (
                "---\n"
                "description: QA verifier\n"
                "role: qa\n"
                "runtime: agy\n"
                "efforts: []\n"
                "---\nVerify changes.\n"
            ),
            "reviewer": (
                "---\n"
                "description: Code reviewer\n"
                "role: reviewer\n"
                "effort: high\n"
                "efforts: [medium, high]\n"
                "---\nReview diffs.\n"
            ),
        },
    )

    before_snaps = {
        ("worker", "backend"): _launch_snapshot(c, "worker", "backend"),
        ("worker", "frontend"): _launch_snapshot(c, "worker", "frontend"),
        ("worker", "docs"): _launch_snapshot(c, "worker", "docs"),
        ("qa", "qa"): _launch_snapshot(c, "qa", "qa"),
        ("reviewer", "reviewer"): _launch_snapshot(c, "reviewer", "reviewer"),
    }

    # Validate before migration emits warnings pointing to `coban migrate` and exits 0.
    before_val = CliRunner().invoke(app, ["agent", "validate"])
    assert before_val.exit_code == 0, before_val.output
    assert "legacy models:" in before_val.output
    assert "coban migrate" in before_val.output

    # Dry run plans changes without writing anything.
    before_files = {
        path: path.read_bytes()
        for path in [c.ws.root / "coban.yaml", *(c.ws.root / "agents").glob("*.md")]
    }
    dry = WorkspaceService.migrate_profiles(c, dry_run=True)
    assert dry.changed is True
    assert dry.config_changed is True
    assert set(dry.agents_updated) == {"backend", "frontend", "docs", "qa", "reviewer"}
    assert dry.changes
    for path, raw in before_files.items():
        assert path.read_bytes() == raw

    # Real migration applies cleanly.
    applied = WorkspaceService.migrate_profiles(c)
    assert applied == dry

    # Check profiles and defaults in coban.yaml.
    assert "models" not in (c.ws.root / "coban.yaml").read_text()
    assert c.cfg.models == {}
    assert set(c.cfg.profiles) == {"codex", "claude", "claude-docs", "agy"}
    assert c.cfg.profiles["codex"].model == "gpt-5.4"
    assert c.cfg.profiles["codex"].effort == "medium"
    assert c.cfg.profiles["claude"].model == "claude-opus-4"
    assert c.cfg.profiles["claude"].effort == "high"
    assert c.cfg.profiles["claude"].efforts == ["medium", "high"]
    assert c.cfg.profiles["claude-docs"].model == "claude-sonnet-4"
    assert c.cfg.profiles["claude-docs"].effort == "low"
    assert c.cfg.profiles["claude-docs"].efforts == ["low", "medium"]
    assert c.cfg.profiles["claude-docs"].permission_mode == "default"
    assert c.cfg.profiles["claude-docs"].remote_control is True
    assert c.cfg.profiles["agy"].model == "gemini-4-neon"
    assert c.cfg.profiles["agy"].efforts == []

    assert c.cfg.defaults.worker == "codex"
    assert c.cfg.defaults.qa == "agy"
    assert c.cfg.defaults.reviewer == "claude"

    # Comments in coban.yaml and agent frontmatter are preserved; instructions untouched.
    cfg_text = (c.ws.root / "coban.yaml").read_text()
    assert "# Çoban workspace." in cfg_text
    assert "# default reviewer agent" in cfg_text

    backend_text = (c.ws.root / "agents/backend.md").read_text()
    assert backend_text.endswith("---" + backend_body)
    assert "# keep this comment" in backend_text
    assert "'src/**'" in backend_text
    assert "profile:" not in backend_text
    assert "runtime:" not in backend_text

    docs_text = (c.ws.root / "agents/docs.md").read_text()
    assert docs_text.endswith("---" + docs_body)
    docs_meta, _ = split_frontmatter(docs_text)
    assert docs_meta["profile"] == "claude-docs"
    for legacy_key in ("runtime", "model", "effort", "efforts", "permission_mode", "remote_control"):
        assert legacy_key not in docs_meta

    for inheriting in ("frontend", "qa", "reviewer"):
        meta, _ = split_frontmatter((c.ws.root / f"agents/{inheriting}.md").read_text())
        assert "profile" not in meta
        assert "runtime" not in meta

    # Every agent resolves to the exact same launch parameters as before.
    for (role, agent_name), expected in before_snaps.items():
        assert _launch_snapshot(c, role, agent_name) == expected

    # Validates clean with no errors and no warnings.
    validation = AgentService.validate(c)
    assert validation.errors == []
    assert validation.warnings == []

    # Second run is a no-op.
    after_files = {
        path: path.read_bytes()
        for path in [c.ws.root / "coban.yaml", *(c.ws.root / "agents").glob("*.md")]
    }
    rerun = WorkspaceService.migrate_profiles(c)
    assert rerun.changed is False
    assert rerun.changes == ()
    for path, raw in after_files.items():
        assert path.read_bytes() == raw


def test_migrate_preserves_implicit_worker_runtime_when_majority_uses_another(
    tmp_path: Path, project_repo: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    c = _make_workspace(
        tmp_path,
        project_repo,
        monkeypatch,
        agents={
            "alpha": "---\nruntime: claude\n---\nAlpha.\n",
            "beta": "---\nruntime: claude\n---\nBeta.\n",
            "plain": "---\ndescription: Implicit codex worker\n---\nPlain.\n",
            "reviewer": "---\nrole: reviewer\n---\nReview.\n",
        },
    )
    before = {name: _launch_snapshot(c, "worker", name) for name in ("alpha", "beta", "plain")}

    result = WorkspaceService.migrate_profiles(c)
    assert result.changed is True
    assert c.cfg.defaults.worker == "claude"
    plain_meta, _ = split_frontmatter((c.ws.root / "agents/plain.md").read_text())
    assert plain_meta["profile"] == "codex"
    for name, expected in before.items():
        assert _launch_snapshot(c, "worker", name) == expected
    assert WorkspaceService.migrate_profiles(c).changed is False
    assert AgentService.validate(c).errors == []
    assert AgentService.validate(c).warnings == []


def test_migrate_per_runtime_args_unconfined_and_confined(
    tmp_path: Path, project_repo: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    c = _make_workspace(
        tmp_path,
        project_repo,
        monkeypatch,
        extra_config=(
            "runtimes:\n"
            "  gem:\n"
            "    command: gem -m {model} {prompt_file}\n"
        ),
        agents={
            "runner-a": "---\nruntime: shell\nargs: ['-e', '-u']\n---\necho a\n",
            "runner-b": "---\nruntime: gem\nmodel: gem-2\nargs: ['--fast']\n---\nWork.\n",
            "confined": "---\nruntime: claude\nargs: ['--verbose']\n---\nWork.\n",
            "reviewer": "---\nrole: reviewer\nruntime: shell\n---\ncoban review approve\n",
        },
    )
    before = {
        ("worker", "runner-a"): _launch_snapshot(c, "worker", "runner-a"),
        ("worker", "runner-b"): _launch_snapshot(c, "worker", "runner-b"),
        ("worker", "confined"): _launch_snapshot(c, "worker", "confined"),
        ("reviewer", "reviewer"): _launch_snapshot(c, "reviewer", "reviewer"),
    }

    first = WorkspaceService.migrate_profiles(c)
    assert first.changed is True
    assert c.cfg.profiles["gem"].args == ["--fast"]
    assert c.cfg.profiles["claude"].args == ["--verbose"]
    assert any(p.runtime == "shell" and p.args == ["-e", "-u"] for p in c.cfg.profiles.values())
    assert any(p.runtime == "shell" and p.args == [] for p in c.cfg.profiles.values())

    for (role, agent_name), expected in before.items():
        assert _launch_snapshot(c, role, agent_name) == expected

    # Validation passes with 0 errors and only the confined-runtime args warning (no legacy warning).
    validation = AgentService.validate(c)
    assert validation.errors == []
    assert len(validation.warnings) == 1
    assert "profile 'claude' sets args on confined runtime 'claude'" in validation.warnings[0]
    assert "coban migrate" not in validation.warnings[0]

    assert WorkspaceService.migrate_profiles(c).changed is False


def test_migrate_open_tasks_and_mirrors_while_leaving_terminal_tasks(
    tmp_path: Path, project_repo: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    c = _make_workspace(
        tmp_path,
        project_repo,
        monkeypatch,
        extra_config="models:\n  codex: gpt-5.4\n  claude: claude-opus-4\n",
        agents={
            "backend": "---\nruntime: codex\n---\nBuild.\n",
            "reviewer": "---\nrole: reviewer\neffort: high\nefforts: [medium, high]\n---\nReview.\n",
        },
    )
    open_override = TaskService.create(
        c, "api", "Open override", agent="backend",
        runtime="claude", review_runtime="codex", effort="low", review_effort="high", status="todo",
    )
    running_override = TaskService.create(
        c, "api", "Running override", agent="backend",
        runtime="agy", status="running",
    )
    terminal_task = TaskService.create(
        c, "api", "Merged task", agent="backend",
        runtime="claude", status="merged",
    )

    before_open_worker = _launch_snapshot(c, "worker", "backend", open_override.id)
    before_open_reviewer = _launch_snapshot(c, "reviewer", "reviewer", open_override.id)
    before_running_worker = _launch_snapshot(c, "worker", "backend", running_override.id)
    before_running_reviewer = _launch_snapshot(c, "reviewer", "reviewer", running_override.id)

    # Validate before migration warns about open tasks (not terminal tasks).
    before_warnings = "\n".join(AgentService.validate(c).warnings)
    assert f"T-{open_override.id}" in before_warnings
    assert f"T-{running_override.id}" in before_warnings
    assert f"T-{terminal_task.id}" not in before_warnings

    # Dry run does not mutate DB rows or mirror files.
    open_mirror = next((c.ws.tasks_dir / "api").glob(f"T-{open_override.id}-*.md"))
    before_mirror_text = open_mirror.read_text()
    dry = WorkspaceService.migrate_profiles(c, dry_run=True)
    assert dry.tasks_updated == (open_override.id, running_override.id)
    assert open_mirror.read_text() == before_mirror_text
    assert TaskService.task(c.store, open_override.id).runtime == "claude"

    # Real migration rewrites open task rows and re-exports mirrors.
    applied = WorkspaceService.migrate_profiles(c)
    assert applied.changed is True
    assert applied.tasks_updated == (open_override.id, running_override.id)
    assert "2 task mirrors" in (applied.summary or "")

    migrated_open = TaskService.task(c.store, open_override.id)
    assert migrated_open.runtime is None
    assert migrated_open.review_runtime is None
    assert migrated_open.profile == "claude-task"
    assert migrated_open.review_profile == "codex-task"

    migrated_running = TaskService.task(c.store, running_override.id)
    assert migrated_running.runtime is None
    assert migrated_running.profile == "agy"
    assert migrated_running.review_profile == "agy-task"
    assert "agy" in c.cfg.profiles
    assert "agy-task" in c.cfg.profiles

    # Terminal task is untouched.
    untouched = TaskService.task(c.store, terminal_task.id)
    assert untouched.runtime == "claude"
    assert untouched.profile is None

    # Open task Markdown mirrors now carry profile/review_profile without runtime/review_runtime.
    mirror_meta, _ = split_frontmatter(open_mirror.read_text())
    assert mirror_meta["profile"] == "claude-task"
    assert mirror_meta["review_profile"] == "codex-task"
    assert "runtime" not in mirror_meta
    assert "review_runtime" not in mirror_meta

    # Launch resolution matches pre-migration runtime/model/effort for both workers and reviewers.
    assert _launch_snapshot(c, "worker", "backend", open_override.id) == before_open_worker
    assert _launch_snapshot(c, "reviewer", "reviewer", open_override.id) == before_open_reviewer
    assert _launch_snapshot(c, "worker", "backend", running_override.id) == before_running_worker
    assert _launch_snapshot(c, "reviewer", "reviewer", running_override.id) == before_running_reviewer

    # Validations are completely clean and re-running migration is a no-op.
    validation = AgentService.validate(c)
    assert validation.errors == []
    assert validation.warnings == []
    assert WorkspaceService.migrate_profiles(c).changed is False


def test_migrate_rejects_mixed_profile_and_legacy_fields_without_writing(
    tmp_path: Path, project_repo: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    c = _make_workspace(
        tmp_path,
        project_repo,
        monkeypatch,
        extra_config="models:\n  codex: gpt-5.4\n",
        agents={
            "broken": "---\nprofile: codex\nruntime: codex\n---\nBroken.\n",
            "reviewer": "---\nrole: reviewer\n---\nReview.\n",
        },
    )
    before_cfg = (c.ws.root / "coban.yaml").read_bytes()
    before_agent = (c.ws.root / "agents/broken.md").read_bytes()

    with pytest.raises(ConfigError, match="cannot mix profile with legacy field"):
        WorkspaceService.migrate_profiles(c)

    assert (c.ws.root / "coban.yaml").read_bytes() == before_cfg
    assert (c.ws.root / "agents/broken.md").read_bytes() == before_agent


def test_migrate_starter_workspace_preserves_comments_and_workflows(
    tmp_path: Path, project_repo: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    c = _make_workspace(tmp_path, project_repo, monkeypatch)
    (c.ws.root / "agents/backend.md").write_text(
        "---\ndescription: Backend\nruntime: codex\neffort: medium\n"
        "skills: [git-hygiene]\nowns: []\n# reviewed_by: none\n---\nBackend.\n"
    )
    (c.ws.root / "agents/frontend.md").write_text(
        "---\ndescription: Frontend\nruntime: codex\neffort: medium\n---\nFrontend.\n"
    )
    (c.ws.root / "agents/qa.md").write_text(
        "---\ndescription: QA\nruntime: codex\neffort: medium\n---\nQA.\n"
    )
    (c.ws.root / "agents/reviewer.md").write_text(
        "---\ndescription: Reviewer\nrole: reviewer\neffort: medium\nefforts: [medium, high]\n---\nReview.\n"
    )
    before = {
        ("worker", "backend"): _launch_snapshot(c, "worker", "backend"),
        ("worker", "frontend"): _launch_snapshot(c, "worker", "frontend"),
        ("qa", "qa"): _launch_snapshot(c, "qa", "qa"),
        ("reviewer", "reviewer"): _launch_snapshot(c, "reviewer", "reviewer"),
    }

    applied = WorkspaceService.migrate_profiles(c)
    assert applied.changed is True
    assert applied.config_changed is True
    assert set(applied.agents_updated) == {"backend", "frontend", "qa", "reviewer"}
    assert set(c.cfg.profiles) == {"codex", "claude"}
    assert c.cfg.defaults.worker == "codex"
    assert c.cfg.defaults.qa is None
    assert c.cfg.defaults.reviewer == "claude"

    cfg_text = (c.ws.root / "coban.yaml").read_text()
    assert "# Any other CLI agent, no code needed:" in cfg_text
    assert "# reviewed_by: none" in (c.ws.root / "agents/backend.md").read_text()

    for (role, agent_name), expected in before.items():
        assert _launch_snapshot(c, role, agent_name) == expected

    validation = AgentService.validate(c)
    assert validation.errors == []
    assert validation.warnings == []
    assert WorkspaceService.migrate_profiles(c).changed is False


def test_migrate_partially_migrated_workspace_preserves_existing_profiles(
    tmp_path: Path, project_repo: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    c = _make_workspace(
        tmp_path,
        project_repo,
        monkeypatch,
        extra_config=(
            "profiles:\n"
            "  main-codex:\n"
            "    runtime: codex\n"
            "    model: gpt-5.4\n"
            "  claude:\n"
            "    runtime: claude\n"
            "defaults:\n"
            "  worker: main-codex\n"
            "  reviewer: claude\n"
            "models:\n"
            "  codex: gpt-5.4\n"
        ),
        agents={
            "backend": "---\nprofile: main-codex\n---\nBuild.\n",
            "docs": "---\nruntime: claude\nmodel: claude-haiku-4\n---\nWrite docs.\n",
            "reviewer": "---\nrole: reviewer\n---\nReview.\n",
        },
    )

    applied = WorkspaceService.migrate_profiles(c)
    assert applied.changed is True
    assert "main-codex" in c.cfg.profiles
    assert "claude-docs" in c.cfg.profiles
    assert c.cfg.defaults.worker == "main-codex"
    assert c.cfg.models == {}
    docs_meta, _ = split_frontmatter((c.ws.root / "agents/docs.md").read_text())
    assert docs_meta["profile"] == "claude-docs"
    assert "runtime" not in docs_meta
    assert AgentService.validate(c).errors == []
    assert AgentService.validate(c).warnings == []
    assert WorkspaceService.migrate_profiles(c).changed is False


def test_migrate_task_override_preserves_reviewer_spillover_and_agent_fields(
    tmp_path: Path, project_repo: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    c = _make_workspace(
        tmp_path,
        project_repo,
        monkeypatch,
        extra_config="models:\n  codex: gpt-5.4\n  claude: claude-opus-4\n",
        agents={
            "backend": (
                "---\n"
                "runtime: codex\n"
                "effort: high\n"
                "efforts: [medium, high]\n"
                "permission_mode: default\n"
                "remote_control: true\n"
                "---\nBuild.\n"
            ),
            "plain": "---\nruntime: codex\n---\nPlain.\n",
            "solo": "---\nruntime: codex\nreviewed_by: none\n---\nSolo.\n",
            "reviewer": "---\nrole: reviewer\n---\nReview.\n",
        },
    )
    spillover_task = TaskService.create(
        c, "api", "Spillover", agent="plain", runtime="codex", status="todo",
    )
    carryover_task = TaskService.create(
        c, "api", "Carryover", agent="backend", runtime="claude", status="todo",
    )
    no_review_task = TaskService.create(
        c, "api", "No review", agent="solo", runtime="codex", status="todo",
    )

    before = {
        (spillover_task.id, "worker", "plain"): _launch_snapshot(c, "worker", "plain", spillover_task.id),
        (spillover_task.id, "reviewer", "reviewer"): _launch_snapshot(c, "reviewer", "reviewer", spillover_task.id),
        (carryover_task.id, "worker", "backend"): _launch_snapshot(c, "worker", "backend", carryover_task.id),
        (carryover_task.id, "reviewer", "reviewer"): _launch_snapshot(c, "reviewer", "reviewer", carryover_task.id),
        (no_review_task.id, "worker", "solo"): _launch_snapshot(c, "worker", "solo", no_review_task.id),
    }

    applied = WorkspaceService.migrate_profiles(c)
    assert applied.changed is True

    # Reviewer spillover from task.runtime writes review_profile for reviewed tasks only.
    migrated_spillover = TaskService.task(c.store, spillover_task.id)
    assert migrated_spillover.runtime is None
    assert migrated_spillover.profile == "codex"
    assert migrated_spillover.review_profile == "codex"

    migrated_no_review = TaskService.task(c.store, no_review_task.id)
    assert migrated_no_review.runtime is None
    assert migrated_no_review.profile == "codex"
    assert migrated_no_review.review_profile is None

    # Task runtime override preserves the agent's effort/efforts/permission_mode/remote_control.
    migrated_carryover = TaskService.task(c.store, carryover_task.id)
    assert migrated_carryover.runtime is None
    assert migrated_carryover.profile == "claude-task"
    assert migrated_carryover.review_profile == "claude"
    assert c.cfg.profiles["claude"].effort is None
    assert c.cfg.profiles["claude-task"].effort == "high"
    assert c.cfg.profiles["claude-task"].efforts == ["medium", "high"]
    assert c.cfg.profiles["claude-task"].permission_mode == "default"
    assert c.cfg.profiles["claude-task"].remote_control is True

    for (task_id, role, agent_name), expected in before.items():
        assert _launch_snapshot(c, role, agent_name, task_id) == expected

    validation = AgentService.validate(c)
    assert validation.errors == []
    assert validation.warnings == []
    assert WorkspaceService.migrate_profiles(c).changed is False


def test_migrate_rejects_invalid_planned_profile_before_writing(
    tmp_path: Path, project_repo: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    c = _make_workspace(
        tmp_path,
        project_repo,
        monkeypatch,
        agents={
            "backend": "---\nruntime: codex\neffort: max\nefforts: [high, max]\n---\nBuild.\n",
            "reviewer": "---\nrole: reviewer\n---\nReview.\n",
        },
    )
    before_cfg = (c.ws.root / "coban.yaml").read_bytes()
    before_agent = (c.ws.root / "agents/backend.md").read_bytes()

    with pytest.raises(ConfigError, match="does not support effort 'max'"):
        WorkspaceService.migrate_profiles(c)

    assert (c.ws.root / "coban.yaml").read_bytes() == before_cfg
    assert (c.ws.root / "agents/backend.md").read_bytes() == before_agent
