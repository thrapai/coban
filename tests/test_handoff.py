"""Exercise the workspace's handoff helper against captured Claude Code panes."""

import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest

from coban.core.handoff.service import AUTO_SECTIONS, COBAN_SECTIONS, HANDOFF_REL_PATH
from coban.core.inbox.delivery import _WAKE_PROMPT
from tests.conftest import wait_for

_SCRIPTS = Path(__file__).resolve().parents[1] / "src/coban/templates/workspace/scripts"
_FIXTURES = Path(__file__).with_name("fixtures") / "handoff"
_RESUME_WITHOUT_EXCHANGE = (
    "Resume from memory/session-handoff.md, "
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
        "## Open questions to the owner\n\n- None",
        "## Next steps\n\n- Merge approved task.",
        "## Reminders\n\n- None",
    ]
    path.write_text("\n\n".join(sections) + "\n", encoding="utf-8")
    return path


@pytest.fixture
def workspace(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Install the helpers with tmux and sleep replaced at the subprocess boundary."""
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
    for name in ("handoff.sh", "context-check.py", "handoff_exchange.py"):
        shutil.copy(_SCRIPTS / name, scripts / name)
    tmux = scripts / "tmux"
    tmux.write_text(
        """#!/usr/bin/env bash
case "$1" in
    list-panes)
        if [ -n "${TMUX_PANE:-}" ]; then printf 'coban %%1 claude 122\n'; fi
        printf 'coban %%7 claude 123\n'
        ;;
    capture-pane)
        i=$(cat "$HANDOFF_TEST_ROOT/captures" 2>/dev/null || echo 0)
        i=$((i + 1))
        echo "$i" > "$HANDOFF_TEST_ROOT/captures"
        cat "$HANDOFF_TEST_ROOT/screen-$i"
        ;;
    send-keys) printf '%s\n' "${5:-$4}" >> "$HANDOFF_TEST_ROOT/sent" ;;
    display-message) printf '%s\n' "${@: -1}" >> "$HANDOFF_TEST_ROOT/displayed" ;;
esac
"""
    )
    tmux.chmod(0o755)
    sleep = scripts / "sleep"
    sleep.write_text("#!/usr/bin/env bash\n")
    sleep.chmod(0o755)
    monkeypatch.setenv("HANDOFF_TEST_ROOT", str(tmp_path))
    monkeypatch.setenv("PATH", str(scripts) + os.pathsep + os.environ["PATH"])
    monkeypatch.setenv("LC_ALL", "C")
    monkeypatch.delenv("TMUX_PANE", raising=False)
    monkeypatch.delenv("COBAN_UI_OWNER_ASKS", raising=False)
    return tmp_path


def _handoff(workspace: Path, action: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [str(workspace / "scripts/handoff.sh"), action], input="{}", capture_output=True, text=True, timeout=5,
    )


def _prepare(workspace: Path, transcript: Path = _FIXTURES / "last-exchange.jsonl") -> subprocess.CompletedProcess[str]:
    assert _handoff(workspace, "prepare").returncode == 0
    sent = workspace / "sent"
    prompt = sent.read_text().splitlines()[-1]
    sent.unlink()
    (workspace / "displayed").unlink()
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
    assert not (workspace / "scripts/__pycache__").exists()


def test_ready_skips_wake_turns_and_interrupt_markers(workspace: Path) -> None:
    """Keep the owner's exchange when Claude logs a wake turn and an interrupt."""
    transcript = workspace / "transcript.jsonl"
    transcript.write_text("".join(
        json.dumps({"type": role, "message": {"content": message}}) + "\n"
        for role, message in (
            ("user", "Is the sample ready?"),
            ("assistant", "Yes, it passed."),
            ("user", "[Request interrupted by user]"),
            ("user", _WAKE_PROMPT),
            ("assistant", "Inbox handled."),
        )
    ))

    assert _prepare(workspace, transcript).returncode == 0
    assert _handoff(workspace, "ready").returncode == 0
    assert (workspace / ".cache/handoff-exchange.txt").read_text() == (
        "Owner\n\nIs the sample ready?\n\nÇoban\n\nYes, it passed.\n"
    )


def _queue_clear_screens(workspace: Path, shortcuts: bool = False) -> None:
    screen = (_FIXTURES / "coban-pane-draft.txt").read_text().replace(
        "please tell me when the example is ready.", "",
    ).replace(" · 1 shell · ↓ to manage", "")
    if shortcuts:
        screen = screen.replace("❯ \n", ">\n").replace(
            "  Opus 5.5 · 5h 34% · week 47% · context 34%\n  ⏵⏵ auto mode on",
            "  Remote Control is active\n  ? for shortcuts",
        )
    (workspace / "screen-1").write_text(screen)
    # The update banner and prompt UI survive /clear, while the conversation goes away.
    cleared = "".join(screen.splitlines(keepends=True)[-6:])
    (workspace / "screen-2").write_text(cleared)
    (workspace / "screen-3").write_text(cleared)


@pytest.mark.parametrize("fixture, remove_interrupt, reason", [
    ("coban-pane-draft.txt", False, "prompt is not empty"),
    ("coban-pane-busy.txt", False, "Claude is working"),
    ("coban-pane-busy.txt", True, "Claude is working"),
])
def test_clear_waits_while_pane_has_a_draft_or_active_turn(
    workspace: Path, fixture: str, remove_interrupt: bool, reason: str,
) -> None:
    screen = (_FIXTURES / fixture).read_text()
    if remove_interrupt:
        screen = screen.replace(" · esc to interrupt", "")
    (workspace / "screen-1").write_text(screen)
    assert _prepare(workspace).returncode == 0
    assert _handoff(workspace, "ready").returncode == 0
    assert _handoff(workspace, "clear").returncode == 1
    assert not (workspace / "sent").exists()
    assert (workspace / ".cache/handoff-ready").exists()
    log = (workspace / ".cache/handoff.log").read_text()
    assert f"idle check: {reason}" in log
    assert screen.splitlines()[-1] in log


@pytest.mark.parametrize("request_state", ["fresh", "stale", "unarmed"])
def test_on_stop_clears_and_resumes_only_after_a_fresh_manual_request(
    workspace: Path, monkeypatch: pytest.MonkeyPatch, request_state: str,
) -> None:
    monkeypatch.setenv("TMUX_PANE", "%7")
    assert _prepare(workspace).returncode == 0
    assert _handoff(workspace, "ready").returncode == 0
    marker = workspace / ".cache/handoff-ready"
    if request_state == "stale":
        marker.write_text(str(int(time.time()) - 3601))
    if request_state == "unarmed":
        (workspace / ".cache/handoff-ready.asked").unlink()
    _queue_clear_screens(workspace)
    result = _handoff(workspace, "on-stop")
    assert result.returncode == 0 and result.stdout == ""
    log = workspace / ".cache/handoff.log"
    assert "on-stop seen" in log.read_text()
    if request_state != "fresh":
        assert "starting clear worker" not in log.read_text()
        assert marker.exists()
        assert not (workspace / "sent").exists()
        return
    wait_for(lambda: "resume sent" in log.read_text(), timeout=5, interval=0.01)
    assert not marker.exists()
    assert (workspace / "sent").read_text().splitlines() == [
        "/clear",
        _RESUME,
    ]
    assert (workspace / "captures").read_text().strip() == "3"
    assert "/clear sent" in log.read_text()
    assert "pane found: %7" in log.read_text()


@pytest.mark.parametrize("submitted", [True, False])
def test_clear_retries_enter_when_resume_is_left_in_prompt(workspace: Path, submitted: bool) -> None:
    """Wait for the background turn and retry the draft without typing it again."""
    _queue_clear_screens(workspace)
    draft = (_FIXTURES / "coban-pane-resume-draft.txt").read_text().replace(
        "session-handoff memory", "memory/session-handoff.md",
    )
    (workspace / "screen-3").write_text(draft.replace(" · 1 shell · ↓ to manage", " · esc to interrupt"))
    (workspace / "screen-4").write_text(draft)
    if submitted:
        queued = (workspace / "screen-2").read_text().replace("❯ \n", "❯ An unrelated draft\n")
        (workspace / "screen-5").write_text(
            f"  Queued: {_RESUME}\n{queued.rstrip()} · press up to edit queued messages\n",
        )
    else:
        (workspace / "screen-5").write_text(draft)
        (workspace / "screen-6").write_text(draft)

    assert _prepare(workspace).returncode == 0
    assert _handoff(workspace, "ready").returncode == 0
    assert _handoff(workspace, "clear").returncode == (0 if submitted else 1)
    assert (workspace / "sent").read_text().splitlines() == ["/clear", _RESUME, "Enter"] + (
        [] if submitted else ["Enter"]
    )
    log = (workspace / ".cache/handoff.log").read_text()
    assert log.index("Claude is working") < log.index("resume Enter sent")
    if not submitted:
        reason = "resume prompt typed but not sent; press Enter in Çoban's pane"
        assert (workspace / ".cache/handoff-failed").read_text().strip() == reason
        assert (workspace / "displayed").read_text().strip() == reason


def test_on_stop_keeps_recent_log_lines_within_size_limit(workspace: Path) -> None:
    log = workspace / ".cache/handoff.log"
    log.write_text("Old log line\n" * 20_000)
    assert _handoff(workspace, "on-stop").returncode == 0
    assert log.stat().st_size <= 200_000
    assert log.read_text().splitlines()[-1].endswith("on-stop seen")


def test_failed_clear_is_reported_by_next_context_hook_until_success(workspace: Path) -> None:
    transcript = workspace / "transcript.jsonl"
    transcript.write_text('{"type":"assistant","message":{"usage":{"input_tokens":1}}}\n')

    def context() -> str:
        return subprocess.run(
            ["python3", str(workspace / "scripts/context-check.py")],
            input=json.dumps({"transcript_path": str(transcript)}),
            capture_output=True, text=True, check=True,
        ).stdout

    assert _prepare(workspace).returncode == 0
    assert _handoff(workspace, "ready").returncode == 0
    assert _handoff(workspace, "clear").returncode == 1
    reason = (workspace / "displayed").read_text().strip()
    assert "could not capture the Çoban pane" in reason
    assert "Press Ctrl-b K to retry" in reason
    assert reason in (workspace / ".cache/handoff.log").read_text()
    assert context().strip() == f"{reason}. See .cache/handoff.log."
    assert context() == ""
    _queue_clear_screens(workspace, shortcuts=True)
    (workspace / "captures").unlink()
    assert _handoff(workspace, "clear").returncode == 0
    assert not (workspace / ".cache/handoff-failed").exists()
    assert not (workspace / ".cache/handoff-failed.warned").exists()
    assert context() == ""


def test_paused_handoff_keeps_marker_until_manual_retry(
    workspace: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Keep the ready marker on pause and wait for the owner to retry."""
    monkeypatch.setenv("TMUX_PANE", "%7")
    transcript = workspace / "transcript.jsonl"
    transcript.write_text('{"type":"assistant","message":{"usage":{"input_tokens":1}}}\n')

    def context() -> str:
        return subprocess.run(
            ["python3", str(workspace / "scripts/context-check.py")],
            input=json.dumps({"transcript_path": str(transcript)}),
            capture_output=True, text=True, check=True,
        ).stdout

    assert _prepare(workspace).returncode == 0
    assert _handoff(workspace, "ready").returncode == 0
    marker = workspace / ".cache/handoff-ready"
    failure = workspace / ".cache/handoff-failed"
    (workspace / "screen-1").write_text((_FIXTURES / "coban-pane-draft.txt").read_text())
    assert _handoff(workspace, "on-stop").returncode == 0
    wait_for(failure.exists, timeout=5, interval=0.01)
    assert marker.exists()
    assert not (workspace / "sent").exists()
    assert "Press Ctrl-b K to retry" in failure.read_text()

    warning = context().strip()
    assert warning.startswith("Handoff paused:")
    assert "Press Ctrl-b K to retry" in warning
    assert context() == ""

    (workspace / "captures").unlink()
    _queue_clear_screens(workspace)
    assert _handoff(workspace, "on-stop").returncode == 0
    assert marker.exists()
    assert not (workspace / "sent").exists()
    assert _handoff(workspace, "clear").returncode == 0
    assert not marker.exists()
    assert not failure.exists()
    assert not (workspace / ".cache/handoff-failed.warned").exists()
    assert (workspace / "sent").read_text().splitlines() == ["/clear", _RESUME]
    assert context() == ""


def test_ready_requires_a_manual_request(workspace: Path) -> None:
    """The ready command and Stop hook cannot arm a handoff by themselves."""
    assert _handoff(workspace, "ready").returncode == 1
    assert not (workspace / ".cache/handoff-ready").exists()
    assert not (workspace / ".cache/handoff-exchange.txt").exists()
    assert _handoff(workspace, "on-stop").returncode == 0
    assert not (workspace / "sent").exists()


@pytest.mark.parametrize("action", ["on-stop", "clear"])
@pytest.mark.parametrize("has_owner_message", [False, True])
def test_handoff_resumes_without_a_complete_exchange(
    workspace: Path, action: str, has_owner_message: bool,
) -> None:
    """Resume with the latest message if available and discard a stale exchange."""
    transcript = workspace / "transcript.jsonl"
    messages = [
        ("user", _RESUME_WITHOUT_EXCHANGE),
        ("assistant", "Resumed."),
        ("user", _WAKE_PROMPT),
        ("assistant", "Inbox handled."),
    ]
    if has_owner_message:
        messages.extend([
            ("user", "An earlier question."),
            ("assistant", "An earlier answer."),
            ("user", "An unanswered question."),
        ])
    transcript.write_text("".join(
        json.dumps({"type": role, "message": {"content": message}}) + "\n"
        for role, message in messages
    ))
    exchange = workspace / ".cache/handoff-exchange.txt"
    exchange.write_text("Stale exchange.")
    _queue_clear_screens(workspace)

    assert _prepare(workspace, transcript).returncode == 0
    assert _handoff(workspace, "ready").returncode == 0
    assert _handoff(workspace, action).returncode == 0
    log = workspace / ".cache/handoff.log"
    wait_for(lambda: "resume sent" in log.read_text(), timeout=5, interval=0.01)
    if has_owner_message:
        assert exchange.read_text() == "Owner\n\nAn unanswered question.\n"
        resume = _RESUME
    else:
        assert not exchange.exists()
        resume = _RESUME_WITHOUT_EXCHANGE
    assert (workspace / "sent").read_text().splitlines() == ["/clear", resume]


def test_prepare_clears_failure_state(workspace: Path) -> None:
    failure = workspace / ".cache/handoff-failed"
    warned = workspace / ".cache/handoff-failed.warned"
    failure.write_text("Handoff paused: timed out. Press Ctrl-b K to retry\n")
    warned.write_text(failure.read_text())

    assert _handoff(workspace, "prepare").returncode == 0
    assert not failure.exists()
    assert not warned.exists()


def test_ready_refuses_incomplete_handoff_and_succeeds_after_fixing(workspace: Path) -> None:
    """Refuse to arm /clear when coban handoff check fails, then allow retry once fixed."""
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
            "message": {"content": "🧹 Handoff before /clear: run coban handoff write."},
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
