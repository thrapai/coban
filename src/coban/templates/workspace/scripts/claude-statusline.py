#!/usr/bin/env python3
"""Claude Code status line: saves the plan limits Claude Code reports for coban sidebar, prints a short line."""

import json
import sys
import time
from pathlib import Path

CACHE = Path(__file__).resolve().parent.parent / ".cache" / "claude-limits.json"

try:
    data = json.load(sys.stdin)
except ValueError:
    data = {}

limits = data.get("rate_limits") or {}
context = data.get("context_window") or {}
if limits or context or CACHE.exists():
    CACHE.parent.mkdir(parents=True, exist_ok=True)
    tmp = CACHE.with_suffix(".tmp")
    tmp.write_text(json.dumps({"saved_at": time.time(), "rate_limits": limits, "context_window": context}))
    tmp.replace(CACHE)

parts = []
model = (data.get("model") or {}).get("display_name")
if model:
    parts.append(model)
for key, label in (("five_hour", "5h"), ("seven_day", "week")):
    used = (limits.get(key) or {}).get("used_percentage")
    if used is not None:
        parts.append(f"{label} {float(used):.0f}%")
used = context.get("used_percentage")
if used is not None:
    parts.append(f"context {float(used):.0f}%")
line = " · ".join(parts)
print(f"Claude {line}" if line and not line.startswith("Claude") else line)
