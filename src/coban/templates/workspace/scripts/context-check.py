#!/usr/bin/env python3
"""Request a handoff when Çoban's chat reaches the context threshold."""

import json
import os
import subprocess
import sys
from contextlib import suppress
from pathlib import Path

WORKSPACE = Path(__file__).resolve().parent.parent
CACHE = WORKSPACE / ".cache"
STATE = WORKSPACE / ".coban/runtime/coban/handoff-state"
FAILURE_WARNED = CACHE / "handoff-failed.warned"


def _context_tokens(transcript: Path) -> int:
    with transcript.open("rb") as stream:
        stream.seek(0, os.SEEK_END)
        # shortcut: the last 2 MB usually include assistant usage, scan farther if large tool output hides it.
        start = max(0, stream.tell() - 2_000_000)
        if start:
            stream.seek(start - 1)
            stream.readline()
        else:
            stream.seek(0)
        lines = stream.read().decode("utf-8", "replace").splitlines()
    for line in reversed(lines):
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        if not isinstance(entry, dict):
            continue
        if entry.get("isCompactSummary") is True or "compact_boundary" in (entry.get("type"), entry.get("subtype")):
            break
        if entry.get("type") == "assistant":
            usage = (entry.get("message") or {}).get("usage")
            if usage:
                return sum(
                    usage.get(key) or 0
                    for key in ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens")
                )
    return 0


def main() -> None:
    """Stage a requested exchange and start a handoff at the threshold."""
    with suppress(OSError):
        state = STATE.read_text().strip()
        if state.startswith("failed — ") and (
            not FAILURE_WARNED.is_file() or FAILURE_WARNED.stat().st_mtime_ns < STATE.stat().st_mtime_ns
        ):
            print(f"Handoff failed: {state.removeprefix('failed — ')}. See .cache/handoff.log.")
            FAILURE_WARNED.write_text("")
    try:
        payload = json.load(sys.stdin)
        if not isinstance(payload, dict):
            return
        transcript = payload.get("transcript_path")
        if not isinstance(transcript, str) or not transcript:
            return
        handoff = str(WORKSPACE / "scripts/handoff.sh")
        prompt = payload.get("prompt")
        if (
            isinstance(prompt, str)
            and prompt.startswith(("🧹 Handoff before restarting:", "🧹 Handoff before /clear:"))
            and (CACHE / "handoff-ready.asked").is_file()
        ):
            subprocess.run([handoff, "stage", "--transcript", transcript], capture_output=True, check=True, timeout=5)
            return
        limit = int(os.environ.get("COBAN_HANDOFF_TOKENS", "200000"))
        tokens = _context_tokens(Path(transcript))
        if tokens < limit:
            return
        result = subprocess.run(
            [handoff, "automatic"], input=json.dumps(payload), capture_output=True,
            text=True, check=True, timeout=5,
        )
        if result.stdout:
            print(f"Context is at {tokens:,} tokens (limit {limit:,}). {result.stdout.strip()}")
    except (OSError, ValueError, subprocess.SubprocessError):
        return


if __name__ == "__main__":
    main()
