#!/usr/bin/env python3
"""Warn Çoban when the chat reaches the handoff threshold."""

import json
import os
import sys
from contextlib import suppress
from pathlib import Path

CACHE = Path(__file__).resolve().parent.parent / ".cache"
FAILURE = CACHE / "handoff-failed"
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
    """Read the hook payload and print a handoff reminder when needed."""
    # The workspace tracks scripts in Git.
    sys.dont_write_bytecode = True
    from handoff_exchange import stage_exchange

    try:
        failure = FAILURE.read_text().strip()
    except OSError:
        failure = ""
    if failure and not FAILURE_WARNED.exists():
        if failure.startswith("Handoff paused"):
            print(f"{failure}. See .cache/handoff.log.")
        else:
            print(f"Last handoff clear failed: {failure}. See .cache/handoff.log.")
        with suppress(OSError):
            FAILURE_WARNED.write_text(f"{failure}\n")
    try:
        payload = json.load(sys.stdin)
        if not isinstance(payload, dict):
            return
        with suppress(OSError, ValueError):
            stage_exchange(CACHE, payload)
        transcript = payload.get("transcript_path")
        limit = int(os.environ.get("COBAN_HANDOFF_TOKENS", "200000"))
        if not isinstance(transcript, str) or not transcript:
            return
        tokens = _context_tokens(Path(transcript))
        if tokens < limit:
            return
    except (OSError, ValueError):
        return
    print(f"Context is at {tokens:,} tokens (limit {limit:,}). The owner can press Ctrl-b H to hand off.")


if __name__ == "__main__":
    main()
