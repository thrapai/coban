"""Exercise the workspace's context reminder hook using a transcript."""

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

_SCRIPT = Path(__file__).resolve().parents[1] / "src/coban/templates/workspace/scripts/context-check.py"


@pytest.mark.parametrize("boundary", [
    {"type": "user", "isCompactSummary": True},
    {"type": "system", "subtype": "compact_boundary"},
])
def test_context_check_counts_only_usage_after_compaction(tmp_path: Path, boundary: dict[str, object]) -> None:
    transcript = tmp_path / "transcript.jsonl"
    records = [
        {"type": "assistant", "message": {"usage": {"input_tokens": 210_001}}},
        boundary,
    ]

    def run_hook() -> str:
        transcript.write_text("".join(json.dumps(record) + "\n" for record in records))
        return subprocess.run(
            ["python3", str(_SCRIPT)], input=json.dumps({"transcript_path": str(transcript)}),
            env={**os.environ, "COBAN_HANDOFF_TOKENS": "40"},
            capture_output=True, text=True, check=True,
        ).stdout

    assert run_hook() == ""
    records.append({"type": "assistant", "message": {"usage": {"input_tokens": 9}}})
    assert run_hook() == ""
    records.append({"type": "assistant", "message": {"usage": {
        "input_tokens": 3, "cache_read_input_tokens": 32, "cache_creation_input_tokens": 7,
    }}})
    assert run_hook() == "Context is at 42 tokens (limit 40). The owner can press Ctrl-b H to hand off.\n"


@pytest.mark.parametrize("reason, expected", [
    (
        "Handoff paused: timed out waiting for an empty Çoban prompt (prompt is not empty). "
        "Press Ctrl-b K to retry",
        "Handoff paused: timed out waiting for an empty Çoban prompt (prompt is not empty). "
        "Press Ctrl-b K to retry. See .cache/handoff.log.",
    ),
    (
        "resume prompt typed but not sent; press Enter in Çoban's pane",
        "Last handoff clear failed: resume prompt typed but not sent; press Enter in Çoban's pane. "
        "See .cache/handoff.log.",
    ),
])
def test_context_check_warns_once_for_paused_and_failed_handoff(
    tmp_path: Path, reason: str, expected: str,
) -> None:
    """Show a handoff pause or failure warning once instead of repeating it on every prompt."""
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    script = scripts / "context-check.py"
    shutil.copy(_SCRIPT, script)
    shutil.copy(_SCRIPT.with_name("handoff_exchange.py"), scripts)
    cache = tmp_path / ".cache"
    cache.mkdir()
    (cache / "handoff-failed").write_text(f"{reason}\n")
    transcript = tmp_path / "transcript.jsonl"
    transcript.write_text('{"type":"assistant","message":{"usage":{"input_tokens":1}}}\n')

    def run_hook() -> str:
        return subprocess.run(
            ["python3", str(script)], input=json.dumps({"transcript_path": str(transcript)}),
            capture_output=True, text=True, check=True,
        ).stdout

    assert run_hook().strip() == expected
    assert run_hook() == ""
