"""Exercise the workspace's handoff helper from preparation through the fresh Claude launch."""

import json
import os
import shlex
import shutil
import subprocess
import sys
import time
from pathlib import Path
from uuid import UUID

import pytest

from coban.core.context import Ctx
from coban.core.handoff.service import AUTO_SECTIONS, COBAN_SECTIONS, HANDOFF_REL_PATH
from coban.core.inbox.delivery import _WAKE_PROMPT
from coban.core.inbox.service import InboxService
from tests.conftest import wait_for

_SCRIPTS = Path(__file__).resolve().parents[1] / "src/coban/templates/workspace/scripts"
_FIXTURES = Path(__file__).with_name("fixtures") / "handoff"
_RESUME_WITHOUT_EXCHANGE = (
    "Resume from memory/session-handoff.md, review owner asks with coban ask-owner list, "
    "start background coban inbox wait, handle anything pending, then give me a short status."
)
_RESUME = f"Quote .cache/handoff-exchange.txt verbatim first. {_RESUME_WITHOUT_EXCHANGE}"


def _write_valid_handoff(workspace: Path) -> Path:
    path = workspace / HANDOFF_REL_PATH
    path.parent.mkdir(parents=True, exist_ok=True)
    sections = [
        "# Session handoff",
        *[f"## {heading}\n\n- None" for heading in AUTO_SECTIONS],
        "## What we were doing\n\nFinishing the sample review.",
        "## Drafts in play\n\n- None",
        "## Next steps\n\n- Merge approved task.",
        "## Reminders\n\n- None",
    ]
    path.write_text("\n\n".join(sections) + "\n", encoding="utf-8")
    return path


@pytest.fixture
def workspace(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Install the helpers with tmux replaced at the subprocess boundary."""
    tmp_path = tmp_path / "handoff workspace"
    tmp_path.mkdir()
    (tmp_path / "coban.yaml").write_text("name: test\n", encoding="utf-8")
    bin_dir = tmp_path / ".coban/bin"
    bin_dir.mkdir(parents=True)
    shim = bin_dir / "coban"
    shim.write_text(f'#!/bin/sh\nexec {sys.executable} -m coban "$@"\n', encoding="utf-8")
    shim.chmod(0o755)
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    (tmp_path / ".cache").mkdir()
    _write_valid_handoff(tmp_path)
    for name in ("handoff.sh", "context-check.py"):
        shutil.copy(_SCRIPTS / name, scripts / name)
    tmux = scripts / "tmux"
    tmux.write_text(
        r"""#!/usr/bin/env bash
if [ "$1" = -L ]; then shift 2; fi
printf -v line '%s\037' "$@"
printf '%s\n' "$line" >> "$HANDOFF_TEST_ROOT/tmux-commands"
case "$1" in
    list-panes)
        if [ "${!#}" = '#{pane_dead}' ]; then
            printf '0\n'
        else
            printf '%%7\t0\tshepherd\n%%8\t0\tflock\n'
        fi
        ;;
    send-keys)
        if [ "$4" = -l ]; then printf '%s\n' "$5" > "$HANDOFF_TEST_ROOT/sent"; fi
        ;;
    display-message) printf '%s\n' "${!#}" > "$HANDOFF_TEST_ROOT/displayed" ;;
    respawn-pane) [ -z "${HANDOFF_TEST_FAIL_RESPAWN:-}" ] ;;
esac
"""
    )
    tmux.chmod(0o755)
    monkeypatch.setenv("HANDOFF_TEST_ROOT", str(tmp_path))
    monkeypatch.setenv("PATH", str(scripts) + os.pathsep + os.environ["PATH"])
    monkeypatch.setenv("TMUX_PANE", "%7")
    return tmp_path


def _handoff(workspace: Path, action: str, **payload: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [str(workspace / "scripts/handoff.sh"), action], input=json.dumps(payload),
        capture_output=True, text=True, timeout=5,
    )


def _prepare(workspace: Path, transcript: Path = _FIXTURES / "last-exchange.jsonl") -> subprocess.CompletedProcess[str]:
    result = _handoff(workspace, "prepare")
    assert result.returncode == 0, result.stderr
    sent = workspace / "sent"
    prompt = sent.read_text().splitlines()[-1]
    sent.unlink()
    (workspace / "displayed").unlink(missing_ok=True)
    return subprocess.run(
        ["python3", str(workspace / "scripts/context-check.py")],
        input=json.dumps({"prompt": prompt, "transcript_path": str(transcript)}),
        capture_output=True, text=True, timeout=5,
    )


def test_ready_saves_the_last_real_exchange(workspace: Path) -> None:
    transcript = _FIXTURES / "last-exchange.jsonl"
    assert _prepare(workspace, transcript).returncode == 0
    exchange = workspace / ".cache/handoff-exchange.txt"
    assert not exchange.exists()
    assert _handoff(workspace, "ready").returncode == 0
    assert _handoff(workspace, "ready").returncode == 0
    assert exchange.read_text() == (
        "Owner\n\n  Can you check the sample?\nKeep this wording: café.  \n\n"
        "Çoban\n\n  The sample passed.\n\nTwo checks ran.  \nDone ✓\n"
    )
    assert exchange.stat().st_mode & 0o777 == 0o600


@pytest.mark.parametrize("prompt_already_logged", [False, True])
def test_automatic_handoff_saves_the_threshold_turn(
    workspace: Path, monkeypatch: pytest.MonkeyPatch, prompt_already_logged: bool,
) -> None:
    """Quote the threshold prompt and its answer after the hook requests a handoff."""
    transcript = workspace / "transcript.jsonl"
    prompt = "What did the sample check find?"

    def append(role: str, message: dict[str, object]) -> None:
        with transcript.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps({"type": role, "message": message}) + "\n")

    append("user", {"content": "Did the check run?"})
    append("assistant", {"content": "Yes.", "usage": {"input_tokens": 42}})
    user_message = {"content": [{"type": "text", "text": prompt}]}
    if prompt_already_logged:
        append("user", user_message)
    monkeypatch.setenv("COBAN_HANDOFF_TOKENS", "40")
    hook = subprocess.run(
        ["python3", str(workspace / "scripts/context-check.py")],
        input=json.dumps({"prompt": prompt, "transcript_path": str(transcript)}),
        capture_output=True, text=True, timeout=5, check=True,
    )
    assert "Context is at 42 tokens (limit 40)." in hook.stdout

    if not prompt_already_logged:
        append("user", user_message)
    append("assistant", {"id": "answer-1", "content": "The sample passed."})
    append("assistant", {"id": "answer-2", "content": "Two checks ran."})
    append("assistant", {"content": [{
        "type": "tool_use", "id": "ready", "name": "Bash", "input": {"command": "scripts/handoff.sh ready"},
    }]})
    ready = _handoff(workspace, "ready")
    assert ready.returncode == 0, ready.stderr
    append("user", {"content": [{"type": "tool_result", "tool_use_id": "ready", "content": "Handoff saved."}]})
    append("assistant", {"id": "closing-line", "content": "Notes saved."})
    assert _handoff(workspace, "ready").returncode == 0
    assert (workspace / ".cache/handoff-exchange.txt").read_text() == (
        f"Owner\n\n{prompt}\n\nÇoban\n\nThe sample passed.\nTwo checks ran.\n"
    )


@pytest.mark.parametrize("automatic", [False, True])
@pytest.mark.parametrize("wake_prompt", [
    pytest.param(_WAKE_PROMPT, id="bubi-paste"),
    pytest.param(
        "<task-notification>\n<task-id>waiter</task-id>\n<status>completed</status>\n"
        "<summary>Background command coban inbox wait completed</summary>\n</task-notification>",
        id="inbox-wait-completion",
    ),
])
def test_ready_skips_wake_turns_and_interrupt_markers(
    workspace: Path, monkeypatch: pytest.MonkeyPatch, automatic: bool, wake_prompt: str,
) -> None:
    """Keep the owner's exchange when Claude logs a wake turn and an interrupt."""
    transcript = workspace / "transcript.jsonl"
    transcript.write_text("".join(
        json.dumps({"type": role, "message": {"content": message, "usage": {"input_tokens": 42}}}) + "\n"
        for role, message in (
            ("user", "Is the sample ready?"),
            ("assistant", "Yes, it passed."),
            ("user", "[Request interrupted by user]"),
            ("user", wake_prompt),
        )
    ))

    if automatic:
        monkeypatch.setenv("COBAN_HANDOFF_TOKENS", "40")
        hook = subprocess.run(
            ["python3", str(workspace / "scripts/context-check.py")],
            input=json.dumps({"prompt": wake_prompt, "transcript_path": str(transcript)}),
            capture_output=True, text=True, timeout=5, check=True,
        )
        assert "Context is at 42 tokens (limit 40)." in hook.stdout
    with transcript.open("a", encoding="utf-8") as stream:
        stream.write(json.dumps({"type": "assistant", "message": {"content": "Inbox handled."}}) + "\n")
    if not automatic:
        assert _prepare(workspace, transcript).returncode == 0
    assert _handoff(workspace, "ready").returncode == 0
    assert (workspace / ".cache/handoff-exchange.txt").read_text() == (
        "Owner\n\nIs the sample ready?\n\nÇoban\n\nYes, it passed.\n"
    )


def test_ready_refuses_incomplete_handoff_and_succeeds_after_fixing(workspace: Path) -> None:
    """Refuse to arm a restart when coban handoff check fails, then allow retry once fixed."""
    handoff_file = workspace / HANDOFF_REL_PATH
    handoff_file.write_text(
        "# Session handoff\n\n"
        + "\n\n".join(f"## {heading}\n\n- None" for heading in AUTO_SECTIONS)
        + "\n\n"
        + "\n\n".join(f"## {heading}\n\n<!-- fill me -->" for heading in COBAN_SECTIONS)
        + "\n",
        encoding="utf-8",
    )
    assert _prepare(workspace).returncode == 0
    refused = _handoff(workspace, "ready")
    assert refused.returncode == 1
    assert "Required section is empty: What we were doing" in refused.stderr
    assert "Handoff is incomplete." in refused.stderr
    assert not (workspace / ".cache/handoff-ready").exists()
    assert (workspace / ".cache/handoff-ready.asked").exists()
    assert (workspace / ".cache/handoff-exchange.pending").exists()

    _write_valid_handoff(workspace)
    accepted = _handoff(workspace, "ready")
    assert accepted.returncode == 0, accepted.stderr
    assert (workspace / ".cache/handoff-ready").exists()
    assert (workspace / ".cache/handoff-exchange.txt").exists()


def test_ready_refuses_handoff_older_than_latest_coban_message(workspace: Path) -> None:
    """Reject a stale handoff file using the staged transcript timestamp."""
    transcript = workspace / "transcript.jsonl"
    now = time.time()
    transcript.write_text(
        json.dumps({"type": "user", "timestamp": now - 20, "message": {"content": "Status?"}}) + "\n"
        + json.dumps({"type": "assistant", "timestamp": now - 10, "message": {"content": "All good."}}) + "\n"
        + json.dumps({
            "type": "user", "timestamp": now - 5,
            "message": {"content": "🧹 Handoff before restarting: run coban handoff write."},
        }) + "\n"
        + json.dumps({
            "type": "assistant", "timestamp": now,
            "message": {
                "id": "m_ready",
                "content": [{
                    "type": "tool_use", "id": "tu_ready", "name": "Bash",
                    "input": {"command": "scripts/handoff.sh ready"},
                }],
            },
        }) + "\n",
        encoding="utf-8",
    )
    handoff_file = workspace / HANDOFF_REL_PATH
    os.utime(handoff_file, (now - 60, now - 60))

    assert _prepare(workspace, transcript).returncode == 0
    refused = _handoff(workspace, "ready")
    assert refused.returncode == 1
    assert "older than the latest Çoban message" in refused.stderr
    assert not (workspace / ".cache/handoff-ready").exists()

    os.utime(handoff_file, (now - 2, now - 2))
    assert _handoff(workspace, "ready").returncode == 0
    assert (workspace / ".cache/handoff-ready").exists()


def _tmux_commands(workspace: Path) -> list[list[str]]:
    path = workspace / "tmux-commands"
    return [line.rstrip("\x1f").split("\x1f") for line in path.read_text().splitlines()] if path.exists() else []


@pytest.mark.parametrize("trigger, with_exchange", [("on-stop", True), ("restart", False)])
def test_handoff_respawns_same_pane_with_fresh_session(workspace: Path, trigger: str, with_exchange: bool) -> None:
    transcript = workspace / "transcript.jsonl"
    transcript.write_text(_FIXTURES.joinpath("last-exchange.jsonl").read_text() if with_exchange else "")
    assert _prepare(workspace, transcript).returncode == 0
    ctx = Ctx.open(workspace)
    old_id = "51a047c8-7ee7-49b5-8b05-d827c808fd97"
    ctx.store.put("coban.session_id", old_id)
    handoff = workspace / HANDOFF_REL_PATH
    handoff.write_text(handoff.read_text().replace("## Projects\n\n- None", "## Projects\n\nStale snapshot"))
    with transcript.open("a") as stream:
        ready = {
            "type": "tool_use", "id": "ready", "name": "Bash", "input": {"command": "scripts/handoff.sh ready"},
        }
        entry = {"type": "assistant", "timestamp": time.time(), "message": {"content": [ready]}}
        stream.write(json.dumps(entry) + "\n")
    assert _handoff(workspace, "ready").returncode == 0
    with transcript.open("a") as stream:
        for role, content in (
            ("user", [{"type": "tool_result", "tool_use_id": "ready", "content": "Handoff saved."}]),
            ("assistant", "Notes saved. Resuming in a fresh session."),
        ):
            stream.write(json.dumps({"type": role, "timestamp": time.time(), "message": {"content": content}}) + "\n")
    InboxService.record_bark(ctx, "A new item arrived after ready", None, None)
    assert _handoff(workspace, trigger, transcript_path=str(transcript)).returncode == 0
    state = ctx.ws.runtime_dir / "coban/handoff-state"
    wait_for(lambda: state.read_text().strip() == "resumed", timeout=10)
    respawn, = [args for args in _tmux_commands(workspace) if args[0] == "respawn-pane"]
    assert respawn[:6] == ["respawn-pane", "-k", "-t", "%7", "-c", str(workspace)]
    pipe, = [args for args in _tmux_commands(workspace) if args[0] == "pipe-pane"]
    assert pipe == ["pipe-pane", "-t", "%7", f"cat >> {shlex.quote(str(ctx.ws.logs_dir / 'coban.log'))}"]
    script = Path(shlex.split(respawn[6])[0]).read_text()
    launch = shlex.split("claude " + script.split("\nclaude ", 1)[1].split("\nexit_code=", 1)[0])
    new_id = launch[launch.index("--session-id") + 1]
    assert str(UUID(new_id)) == new_id != old_id
    assert ctx.store.get("coban.session_id") == new_id
    assert "--resume" not in launch
    assert launch[-1] == (_RESUME if with_exchange else _RESUME_WITHOUT_EXCHANGE)
    assert "Stale snapshot" not in handoff.read_text()
    assert "Finishing the sample review." in handoff.read_text()
    assert "A new item arrived after ready" in handoff.read_text()
    assert not (workspace / "sent").exists()
    assert not (workspace / ".cache/handoff-ready").exists()
    log = (workspace / ".cache/handoff.log").read_text()
    assert all(step in log for step in ("saving", "checking", "restarting", "resumed"))


@pytest.mark.parametrize("reason", ["Handoff file not found", "older than the latest Çoban message"])
def test_stop_refuses_invalid_handoff(workspace: Path, reason: str) -> None:
    transcript = workspace / "transcript.jsonl"
    transcript.touch()
    assert _prepare(workspace, transcript).returncode == 0
    assert _handoff(workspace, "ready").returncode == 0
    if reason == "Handoff file not found":
        (workspace / HANDOFF_REL_PATH).unlink()
    else:
        transcript.write_text("".join(
            json.dumps({"type": role, "timestamp": time.time(), "message": {"content": message}}) + "\n"
            for role, message in (("user", "One more thing"), ("assistant", "I checked it."))
        ))
    assert _handoff(workspace, "on-stop", transcript_path=str(transcript)).returncode == 0
    ctx = Ctx.open(workspace)
    state = ctx.ws.runtime_dir / "coban/handoff-state"
    wait_for(lambda: state.read_text().startswith("failed"), timeout=10)
    wait_for(lambda: (workspace / "displayed").exists(), timeout=3)
    assert reason in state.read_text()
    assert reason in (workspace / "displayed").read_text()
    assert (workspace / ".cache/handoff-ready").exists()
    assert not any(args[0] == "respawn-pane" for args in _tmux_commands(workspace))


@pytest.mark.parametrize("marker", [None, "0"])
def test_stop_ignores_missing_or_stale_ready_marker(workspace: Path, marker: str | None) -> None:
    assert _prepare(workspace).returncode == 0
    if marker is not None:
        (workspace / ".cache/handoff-ready").write_text(marker)
    commands = _tmux_commands(workspace)
    assert _handoff(workspace, "on-stop").returncode == 0
    assert _tmux_commands(workspace) == commands


def test_restart_rejection_keeps_the_old_session(
    workspace: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert _prepare(workspace).returncode == 0
    assert _handoff(workspace, "ready").returncode == 0
    ctx = Ctx.open(workspace)
    ctx.store.put("coban.session_id", "old-session")
    monkeypatch.setenv("HANDOFF_TEST_FAIL_RESPAWN", "1")
    assert _handoff(workspace, "restart").returncode == 1
    assert ctx.store.get("coban.session_id") == "old-session"
    assert (workspace / ".cache/handoff-ready").exists()
