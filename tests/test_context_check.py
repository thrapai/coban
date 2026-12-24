"""Exercise the workspace's context handoff hook using a transcript."""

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
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    script = scripts / "context-check.py"
    shutil.copy(_SCRIPT, script)
    shutil.copy(_SCRIPT.with_name("handoff_exchange.py"), scripts)
    automatic = scripts / "handoff.sh"
    automatic.write_text("#!/bin/sh\ntest \"$1\" = automatic && echo 'Save the handoff for a fresh session.'\n")
    automatic.chmod(0o755)
    transcript = tmp_path / "transcript.jsonl"
    records = [
        {"type": "assistant", "message": {"usage": {"input_tokens": 210_001}}},
        boundary,
    ]

    def run_hook() -> str:
        transcript.write_text("".join(json.dumps(record) + "\n" for record in records))
        return subprocess.run(
            ["python3", str(script)], input=json.dumps({"transcript_path": str(transcript)}),
            env={**os.environ, "COBAN_HANDOFF_TOKENS": "40"},
            capture_output=True, text=True, check=True,
        ).stdout

    assert run_hook() == ""
    records.append({"type": "assistant", "message": {"usage": {"input_tokens": 9}}})
    assert run_hook() == ""
    records.append({"type": "assistant", "message": {"usage": {
        "input_tokens": 3, "cache_read_input_tokens": 32, "cache_creation_input_tokens": 7,
    }}})
    assert run_hook() == "Context is at 42 tokens (limit 40). Save the handoff for a fresh session.\n"


def test_context_check_reports_restart_failure_once(tmp_path: Path) -> None:
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    script = scripts / "context-check.py"
    shutil.copy(_SCRIPT, script)
    shutil.copy(_SCRIPT.with_name("handoff_exchange.py"), scripts)
    cache = tmp_path / ".cache"
    cache.mkdir()
    state = tmp_path / ".coban/runtime/coban/handoff-state"
    state.parent.mkdir(parents=True)
    state.write_text("failed — Draft file not found on disk: scratch/proposal.md\n")

    def run_hook() -> str:
        return subprocess.run(
            ["python3", str(script)], input="{}", capture_output=True, text=True, check=True,
        ).stdout

    assert run_hook().strip() == (
        "Handoff failed: Draft file not found on disk: scratch/proposal.md. See .cache/handoff.log."
    )
    assert run_hook() == ""
