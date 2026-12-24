"""Exercise HandoffService, CLI commands, and MCP tools for writing and checking handoffs."""

from __future__ import annotations

import json
import os
import time
from pathlib import Path

import pytest
from typer.testing import CliRunner

from coban import mcp_server
from coban.cli import app
from coban.core.asks.service import AskService
from coban.core.context import Ctx
from coban.core.handoff.service import (
    AUTO_SECTIONS,
    COBAN_SECTIONS,
    HANDOFF_REL_PATH,
    HandoffService,
)
from coban.core.inbox.approvals import ApprovalRequest
from coban.core.inbox.service import InboxService
from coban.core.sheep.service import SheepService
from coban.core.tasks.service import TaskService
from coban.core.usage.service import UsageService
from tests.conftest import git, write_agent


def _init_project_with_origin(tmp_path: Path) -> tuple[Path, Path]:
    bare = tmp_path / "origin.git"
    git(tmp_path, "init", "--bare", "-q", "-b", "main", str(bare))
    clone = tmp_path / "api_clone"
    git(tmp_path, "clone", "-q", str(bare), str(clone))
    git(clone, "config", "user.email", "test@example.com")
    git(clone, "config", "user.name", "Test")
    (clone / "README.md").write_text("hello\n", encoding="utf-8")
    git(clone, "add", "README.md")
    git(clone, "commit", "-qm", "init")
    git(clone, "push", "-q", "-u", "origin", "main")
    return bare, clone


def _write_complete(ctx: Ctx, **overrides: str | None) -> Path:
    kwargs: dict[str, str | None] = {
        "what_we_were_doing": "Shipping handoff v1.",
        "drafts": "- None",
        "open_questions": "- None",
        "next_steps": "- Merge T-1 once checks pass.",
        "reminders": "- 2026-12-30: Check release notes.",
    }
    kwargs.update(overrides)
    return HandoffService.write(ctx, **kwargs)


def test_write_populates_tasks_sheep_asks_inbox_and_project_sync(ctx: Ctx, tmp_path: Path) -> None:
    """Write all required sections from coban state without mutating inbox delivery timestamps."""
    bare, repo = _init_project_with_origin(tmp_path)
    # Create a remote commit we are behind on, and two local commits ahead on a feature checkout.
    other = tmp_path / "other"
    git(tmp_path, "clone", "-q", str(bare), str(other))
    git(other, "config", "user.email", "test@example.com")
    git(other, "config", "user.name", "Test")
    (other / "remote.txt").write_text("from origin\n", encoding="utf-8")
    git(other, "add", "remote.txt")
    git(other, "commit", "-qm", "remote commit")
    git(other, "push", "-q", "origin", "main")
    git(repo, "fetch", "-q", "origin")

    (repo / "local1.txt").write_text("one\n", encoding="utf-8")
    git(repo, "add", "local1.txt")
    git(repo, "commit", "-qm", "local 1")
    (repo / "local2.txt").write_text("two\n", encoding="utf-8")
    git(repo, "add", "local2.txt")
    git(repo, "commit", "-qm", "local 2")

    local_only = tmp_path / "local_only"
    local_only.mkdir()
    git(local_only, "init", "-q", "-b", "dev")
    git(local_only, "config", "user.email", "test@example.com")
    git(local_only, "config", "user.name", "Test")
    (local_only / "a.txt").write_text("a\n", encoding="utf-8")
    git(local_only, "add", "a.txt")
    git(local_only, "commit", "-qm", "init")

    ctx.ws.edit_config(lambda cfg: cfg.update(projects=[
        {"name": "api", "path": str(repo), "target": "release"},
        {"name": "local", "path": str(local_only), "target": "dev"},
        {"name": "missing", "path": str(tmp_path / "does-not-exist"), "target": "main"},
    ]))

    write_agent(ctx.ws.root, "dev", "true")
    first = TaskService.create(ctx, "api", "Build handoff", agent="dev")
    second = TaskService.create(ctx, "api", "Follow-up", agent="dev", depends_on=[first.id])
    # Simulate a stale agent reference on a task to prove display tolerates it.
    ctx.store.x("UPDATE tasks SET agent='removed-agent' WHERE id=?", second.id)
    run = SheepService.add_run(ctx.store, first.id, "dev", "worker", "codex", "sess-1")

    ask = AskService.add(ctx, "decide", "Ship v1 today?", "Should we ship v1 today?", project="api")
    bark = InboxService.record_bark(ctx, "T-1 looks idle", first.id, run.id)
    approval_body = ApprovalRequest(
        menu="Approve?", command="pytest -q", path=None, reason="run tests",
        options=["Yes", "No"], sheep=run.name, task=f"T-{first.id}", owns=[],
        runtime="codex", target="coban:1", respawns=0, policy_reason="unmatched",
    ).model_dump_json()
    approval = InboxService.add_inbox(ctx.store, "approval", approval_body, first.id, run.id)

    path = HandoffService.write(ctx)
    assert path == ctx.ws.root / HANDOFF_REL_PATH
    text = path.read_text(encoding="utf-8")

    for heading in (*AUTO_SECTIONS, *COBAN_SECTIONS):
        assert f"## {heading}" in text
    assert f"T-{first.id}" in text and "Build handoff" in text
    assert f"T-{second.id}" in text and f"after T-{first.id}" in text
    assert f"- **dev-1** (worker, dev / codex) on **T-{first.id}**: starting" in text
    assert ask.id in text and "Ship v1 today?" in text
    assert f"Q-{bark.id}" in text and "T-1 looks idle" in text
    assert f"Q-{approval.id}" in text and "pytest -q" in text
    assert "**api**: target `release`, checkout `main`, ahead 2, behind 1 vs `origin/main`" in text
    assert "**local**: target `dev`, checkout `dev`, local only" in text
    assert "**missing**: target `main`, checkout missing" in text

    # Writing a handoff must not mark open inbox items as notified.
    assert InboxService.inbox_item(ctx.store, bark.id).notified_at is None
    assert InboxService.inbox_item(ctx.store, approval.id).notified_at is None

    # Default write leaves Çoban's sections as placeholders, so check fails until filled.
    result = HandoffService.check(ctx)
    assert not result.ok
    for heading in COBAN_SECTIONS:
        assert f"Required section is empty: {heading}" in result.problems


def test_check_fails_when_handoff_file_is_missing(ctx: Ctx) -> None:
    result = HandoffService.check(ctx)
    assert not result.ok
    assert any("Handoff file not found" in problem for problem in result.problems)


def test_check_fails_on_missing_and_empty_sections(ctx: Ctx) -> None:
    path = HandoffService.handoff_path(ctx)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("# Session handoff\n\n## What we were doing\n\n<!-- TODO -->\n", encoding="utf-8")

    result = HandoffService.check(ctx)
    assert not result.ok
    assert "Required section is empty: What we were doing" in result.problems
    assert "Missing required section: Next steps" in result.problems
    assert not any("Projects" in problem for problem in result.problems)


@pytest.mark.parametrize("drafts_body, expected_error", [
    ("- Proposal without a path", "Draft entry has no file path"),
    ("- Missing draft: scratch/nope.md", "Draft file not found on disk: scratch/nope.md"),
    ("- [Missing](scratch/missing.md)", "Draft file not found on disk: scratch/missing.md"),
    ("- `/nonexistent/path/draft.md`", "Draft file not found on disk: /nonexistent/path/draft.md"),
    ("- Reply `scratch/a.md` and PR text `scratch/missing.md`", "Draft file not found on disk: scratch/missing.md"),
    ("- Reply: `scratch/missing.md` (based on `scratch/a.md`)", "Draft file not found on disk: scratch/missing.md"),
    ("- Replies:\n  - `scratch/a.md`\n  - `scratch/missing.md`", "Draft file not found on disk: scratch/missing.md"),
])
def test_check_fails_on_invalid_or_missing_draft_files(
    ctx: Ctx, drafts_body: str, expected_error: str,
) -> None:
    existing = ctx.ws.root / "scratch/a.md"
    existing.parent.mkdir(parents=True, exist_ok=True)
    existing.write_text("# Draft\n", encoding="utf-8")

    _write_complete(ctx, drafts=drafts_body)
    result = HandoffService.check(ctx)
    assert not result.ok
    assert any(expected_error in problem for problem in result.problems)


@pytest.mark.parametrize("drafts_body", [
    "- Reply on api/web split: `scratch/a.md`",
    "- PR text for branch `feat/new`: `scratch/a.md`",
    "- Node.js upgrade note: `scratch/a.md`",
    "- Proposal is in scratch/a.md.",
    "- Release notes: `scratch/a.md`\n  Still needs the migration note from T-12.",
])
def test_check_accepts_existing_draft_entry_formats(ctx: Ctx, drafts_body: str) -> None:
    draft = ctx.ws.root / "scratch/a.md"
    draft.parent.mkdir(parents=True, exist_ok=True)
    draft.write_text("# Draft\n", encoding="utf-8")

    _write_complete(ctx, drafts=drafts_body)
    result = HandoffService.check(ctx)
    assert result.ok, result.problems


def test_check_accepts_existing_draft_files(ctx: Ctx, tmp_path: Path) -> None:
    rel_draft = ctx.ws.root / "scratch/proposal.md"
    rel_draft.parent.mkdir(parents=True, exist_ok=True)
    rel_draft.write_text("# Proposal\n", encoding="utf-8")
    abs_draft = tmp_path / "notes.txt"
    abs_draft.write_text("notes\n", encoding="utf-8")

    _write_complete(
        ctx,
        drafts=(
            "- API proposal: `scratch/proposal.md`\n"
            f"- [External notes]({abs_draft})"
        ),
    )
    result = HandoffService.check(ctx)
    assert result.ok, result.problems


@pytest.mark.parametrize("intervening_prompt", [
    "also mention X",
    "[Request interrupted by user]",
    "Bubi has pending inbox items.",
])
def test_check_allows_inflight_ready_call_after_intervening_prompt(
    ctx: Ctx, tmp_path: Path, intervening_prompt: str,
) -> None:
    """In-flight check/ready calls must not mark a freshly written handoff stale in any turn."""
    transcript = tmp_path / "session.jsonl"
    now = time.time()
    records = [
        {"type": "user", "timestamp": now - 60, "message": {"content": "Check status"}},
        {
            "type": "assistant", "timestamp": now - 50,
            "message": {"id": "m1", "content": [{"type": "text", "text": "All green"}]},
        },
        {
            "type": "user", "timestamp": now - 40,
            "message": {"content": "🧹 Handoff before restarting: run coban handoff write."},
        },
        {"type": "user", "timestamp": now - 30, "message": {"content": intervening_prompt}},
        {
            "type": "assistant", "timestamp": now - 20,
            "message": {
                "id": "m2",
                "content": [
                    {"type": "text", "text": "Updating handoff."},
                    {
                        "type": "tool_use", "id": "tu_edit", "name": "Edit",
                        "input": {"file_path": str(HANDOFF_REL_PATH)},
                    },
                ],
            },
        },
        {
            "type": "user", "timestamp": now - 15,
            "message": {"content": [{"type": "tool_result", "tool_use_id": "tu_edit", "content": "ok"}]},
        },
        # Separate assistant message invoking `scripts/handoff.sh ready` (two JSONL lines sharing message.id).
        {
            "type": "assistant", "timestamp": now + 5,
            "message": {"id": "m3", "content": [{"type": "text", "text": "Running ready."}]},
        },
        {
            "type": "assistant", "timestamp": now + 10,
            "message": {
                "id": "m3",
                "content": [{
                    "type": "tool_use", "id": "tu_ready", "name": "Bash",
                    "input": {"command": "scripts/handoff.sh ready"},
                }],
            },
        },
    ]
    transcript.write_text("\n".join(json.dumps(r) for r in records) + "\n", encoding="utf-8")
    UsageService.record_coban_session(ctx, "sess-1", str(transcript))
    path = _write_complete(ctx)

    # Older than the last Çoban message before the current turn (now - 50) -> fails.
    os.utime(path, (now - 55, now - 55))
    stale = HandoffService.check(ctx)
    assert not stale.ok
    assert any("older than the latest Çoban message" in problem for problem in stale.problems)

    # Written during the edit call (now - 18), before the separate ready call (now + 10) -> passes.
    os.utime(path, (now - 18, now - 18))
    fresh = HandoffService.check(ctx)
    assert fresh.ok, fresh.problems


@pytest.mark.parametrize("follow_up_calls", [
    [("Bash", "coban ask-owner done A-1")],
    [("Bash", "coban handoff check")],
    [("Bash", "scripts/handoff.sh ready"), ("Write", "scratch/a.md")],
])
def test_check_allows_completed_tool_calls_between_write_and_ready(
    ctx: Ctx, tmp_path: Path, follow_up_calls: list[tuple[str, str]],
) -> None:
    """Completed tool calls in the handoff turn must not make the saved handoff look stale."""
    transcript = tmp_path / "session.jsonl"
    now = time.time()
    records: list[dict[str, object]] = [
        {"type": "user", "timestamp": now - 60, "message": {"content": "Check status"}},
        {
            "type": "assistant", "timestamp": now - 50,
            "message": {"id": "m1", "content": [{"type": "text", "text": "All green"}]},
        },
        {
            "type": "user", "timestamp": now - 40,
            "message": {"content": "🧹 Handoff before restarting: run coban handoff write."},
        },
        {
            "type": "assistant", "timestamp": now - 20,
            "message": {
                "id": "m2",
                "content": [{
                    "type": "tool_use", "id": "tu_edit", "name": "Edit",
                    "input": {"file_path": str(HANDOFF_REL_PATH)},
                }],
            },
        },
        {
            "type": "user", "timestamp": now - 15,
            "message": {"content": [
                {"type": "tool_result", "tool_use_id": "tu_edit", "content": "ok"},
                {"type": "text", "text": "<system-reminder>keep going</system-reminder>"},
            ]},
        },
    ]
    for index, (tool_name, target) in enumerate(follow_up_calls, start=1):
        tool_id = f"tu_step_{index}"
        offset = 10 - index * 3
        records.extend([
            {
                "type": "assistant", "timestamp": now - offset,
                "message": {
                    "id": f"m_step_{index}",
                    "content": [{"type": "tool_use", "id": tool_id, "name": tool_name, "input": {"arg": target}}],
                },
            },
            {
                "type": "user", "timestamp": now - offset + 1,
                "message": {"content": [{"type": "tool_result", "tool_use_id": tool_id, "content": "done"}]},
            },
        ])
    records.append({
        "type": "assistant", "timestamp": now + 10,
        "message": {
            "id": "m_ready",
            "content": [{
                "type": "tool_use", "id": "tu_ready", "name": "Bash",
                "input": {"command": "scripts/handoff.sh ready"},
            }],
        },
    })
    transcript.write_text("\n".join(json.dumps(r) for r in records) + "\n", encoding="utf-8")
    UsageService.record_coban_session(ctx, "sess-1", str(transcript))
    path = _write_complete(ctx)

    # Older than m1 (now - 50) -> fails.
    os.utime(path, (now - 55, now - 55))
    stale = HandoffService.check(ctx)
    assert not stale.ok
    assert any("older than the latest Çoban message" in problem for problem in stale.problems)

    # Written during Edit (now - 18), before the follow-up tool calls and ready -> passes.
    os.utime(path, (now - 18, now - 18))
    fresh = HandoffService.check(ctx)
    assert fresh.ok, fresh.problems


def test_check_detects_stale_handoff_against_coban_transcript(ctx: Ctx, tmp_path: Path) -> None:
    transcript = tmp_path / "session.jsonl"
    now = time.time()
    transcript.write_text(
        json.dumps({"type": "user", "timestamp": now - 30, "message": {"content": "Check status"}}) + "\n"
        + json.dumps({
            "type": "assistant", "timestamp": now - 10,
            "message": {"id": "m1", "content": "All green"},
        }) + "\n"
        + json.dumps({
            "type": "user", "timestamp": now - 5,
            "message": {"content": "Check handoff"},
        }) + "\n"
        + json.dumps({
            "type": "assistant", "timestamp": now + 10,
            "message": {
                "id": "m2",
                "content": [{"type": "tool_use", "id": "tu_check", "name": "mcp__coban__check_handoff", "input": {}}],
            },
        }) + "\n",
        encoding="utf-8",
    )
    UsageService.record_coban_session(ctx, "sess-1", str(transcript))
    path = _write_complete(ctx)

    # Older than the earlier Çoban message -> fails.
    os.utime(path, (now - 20, now - 20))
    stale = HandoffService.check(ctx)
    assert not stale.ok
    assert any("older than the latest Çoban message" in problem for problem in stale.problems)

    # Newer than the earlier Çoban message (even though older than the in-flight check_handoff call) -> passes.
    os.utime(path, (now - 2, now - 2))
    fresh = HandoffService.check(ctx)
    assert fresh.ok, fresh.problems


def test_check_parses_iso_timestamps_and_block_content_from_cached_transcript(
    ctx: Ctx, tmp_path: Path,
) -> None:
    transcript = tmp_path / "claude.jsonl"
    transcript.write_text(
        "not-json\n"
        + json.dumps({
            "type": "user",
            "timestamp": "2026-12-23T12:00:00Z",
            "message": {"content": [{"type": "text", "text": "Hello"}]},
        }) + "\n"
        + json.dumps({
            "type": "assistant",
            "timestamp": "2026-12-23T12:05:00Z",
            "message": {"content": [{"type": "text", "text": "Hi there"}]},
        }) + "\n",
        encoding="utf-8",
    )
    cache = ctx.ws.root / ".cache"
    cache.mkdir(exist_ok=True)
    (cache / "handoff-transcript").write_text(f"{transcript}\n", encoding="utf-8")
    path = _write_complete(ctx)

    # 2026-12-23T12:00:00Z is 1798027200; 12:05:00Z is 1798027500.
    os.utime(path, (1798027200, 1798027200))
    assert not HandoffService.check(ctx).ok
    os.utime(path, (1798027600, 1798027600))
    assert HandoffService.check(ctx).ok


def test_write_reports_in_sync_and_unpushed_feature_branch(ctx: Ctx, tmp_path: Path) -> None:
    _bare, synced = _init_project_with_origin(tmp_path)
    feature = tmp_path / "feature_clone"
    git(tmp_path, "clone", "-q", str(_bare), str(feature))
    git(feature, "config", "user.email", "test@example.com")
    git(feature, "config", "user.name", "Test")
    git(feature, "checkout", "-qb", "feat/new")
    (feature / "f.txt").write_text("x\n", encoding="utf-8")
    git(feature, "add", "f.txt")
    git(feature, "commit", "-qm", "feat commit")

    ctx.ws.edit_config(lambda cfg: cfg.update(projects=[
        {"name": "synced", "path": str(synced), "target": "main"},
        {"name": "feat", "path": str(feature), "target": "main"},
    ]))
    text = HandoffService.write(ctx).read_text(encoding="utf-8")
    assert "**synced**: target `main`, checkout `main`, in sync with `origin/main` (pushed)" in text
    assert "**feat**: target `main`, checkout `feat/new`, local only (not pushed; ahead 1 vs `origin/HEAD`)" in text


def test_cli_and_mcp_handoff_write_and_check(ctx: Ctx, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("COBAN_WORKSPACE", str(ctx.ws.root))
    monkeypatch.setattr(mcp_server, "_c", lambda: ctx)
    runner = CliRunner()

    # CLI write with placeholders -> check exits 1.
    wrote = runner.invoke(app, ["handoff", "write"])
    assert wrote.exit_code == 0, wrote.output
    assert str(HANDOFF_REL_PATH) in wrote.output

    failed = runner.invoke(app, ["handoff", "check"])
    assert failed.exit_code == 1
    assert "Required section is empty: What we were doing" in failed.output

    # MCP write with all sections -> MCP check and CLI check both succeed.
    mcp_wrote = mcp_server.write_handoff(
        what_we_were_doing="Implementing handoff checks.",
        drafts="- None",
        open_questions="- Which channel should we ship to?",
        next_steps="- Run full test suite.",
        reminders="- 2026-12-31: Review year-end tasks.",
    )
    assert str(HANDOFF_REL_PATH) in mcp_wrote
    notes = HandoffService.handoff_path(ctx).read_text()
    assert "### Questions for the owner\n\n- Which channel should we ship to?" in notes
    mcp_checked = json.loads(mcp_server.check_handoff())
    assert mcp_checked["ok"] is True
    assert mcp_checked["problems"] == []

    passed = runner.invoke(app, ["handoff", "check"])
    assert passed.exit_code == 0, passed.output
    assert "handoff ready" in passed.output
