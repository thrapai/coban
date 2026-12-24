"""Per-runtime limit and context usage providers for the sidebar."""

from __future__ import annotations

import json
import logging
from abc import ABC, abstractmethod
from collections.abc import Collection
from dataclasses import dataclass
from datetime import datetime
from itertools import groupby
from pathlib import Path
from threading import Lock
from time import monotonic
from typing import Any

from coban.runtimes.agy import read_agy_usage

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class LimitWindow:
    """One rate-limit window reported by an agent runtime."""

    label: str
    used_percent: float
    resets_at: float | None = None
    group_label: str | None = None


@dataclass(frozen=True)
class ContextUsage:
    """Current context window usage percentage and optional token total."""

    used_percent: float
    tokens: int | None = None


@dataclass(frozen=True)
class RuntimeUsage:
    """Live rate-limit windows and optional context usage for one runtime."""

    label: str
    windows: list[LimitWindow]
    context: ContextUsage | None = None


def parse_epoch(value: object) -> float | None:
    """Parse an epoch timestamp (seconds, milliseconds, or ISO-8601 string)."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int | float):
        return value / 1000 if value > 1e12 else float(value)
    if isinstance(value, str):
        try:
            return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
        except ValueError:
            return None
    return None


def window_name(minutes: int) -> str:
    """Format a rate-limit window duration in minutes for compact display."""
    if minutes == 10080:
        return "week"
    return f"{minutes // 60}h" if minutes % 60 == 0 else f"{minutes}m"


def _find_key(node: Any, key: str) -> Any:
    if isinstance(node, dict):
        if key in node:
            return node[key]
        node = list(node.values())
    if isinstance(node, list):
        for item in node:
            if (found := _find_key(item, key)) is not None:
                return found
    return None


class UsageProvider(ABC):
    """Contract for reading live limits and context usage from one runtime."""

    name: str
    label: str

    @abstractmethod
    def read(self, workspace_root: Path) -> RuntimeUsage | None:
        """Read current limits and context for this runtime, or return None if unavailable."""


class CodexUsageProvider(UsageProvider):
    """Read the latest rate limits Codex wrote into its local session logs."""

    name = "codex"
    label = "Codex"

    def __init__(self, sessions_dir: Path | None = None) -> None:
        """Optionally override the Codex sessions root for tests."""
        self._sessions_dir = sessions_dir

    def read(self, workspace_root: Path) -> RuntimeUsage | None:
        """Return the most recent Codex rate-limit windows found in session JSONL files."""
        del workspace_root
        sessions_dir = self._sessions_dir or (Path.home() / ".codex" / "sessions")
        try:
            files = sorted(sessions_dir.glob("*/*/*/*.jsonl"), key=lambda p: p.stat().st_mtime, reverse=True)[:5]
        except OSError:
            return None
        for path in files:
            try:
                lines = path.read_text(errors="ignore").splitlines()
            except OSError:
                continue
            for line in reversed(lines):
                if '"rate_limits"' not in line:
                    continue
                try:
                    found = _find_key(json.loads(line), "rate_limits")
                except ValueError:
                    continue
                if isinstance(found, dict):
                    windows: list[LimitWindow] = []
                    for key in ("primary", "secondary"):
                        window = found.get(key) or {}
                        used = window.get("used_percent")
                        if isinstance(used, int | float) and not isinstance(used, bool):
                            minutes = window.get("window_minutes")
                            label = (
                                window_name(minutes)
                                if isinstance(minutes, int) and not isinstance(minutes, bool) and minutes > 0
                                else key
                            )
                            windows.append(
                                LimitWindow(
                                    label=label,
                                    used_percent=float(used),
                                    resets_at=parse_epoch(window.get("resets_at")),
                                )
                            )
                    if windows:
                        return RuntimeUsage(label=self.label, windows=windows)
        return None


class ClaudeUsageProvider(UsageProvider):
    """Read plan limits and context window stats cached by claude-statusline.py."""

    name = "claude"
    label = "Claude"

    def read(self, workspace_root: Path) -> RuntimeUsage | None:
        """Return Claude Code rate-limit windows and context usage from the workspace cache."""
        cache = workspace_root / ".cache" / "claude-limits.json"
        try:
            payload = json.loads(cache.read_text())
        except (OSError, ValueError):
            return None
        if not isinstance(payload, dict):
            return None

        windows: list[LimitWindow] = []
        limits = payload.get("rate_limits") or {}
        if isinstance(limits, dict):
            for key, minutes in (("five_hour", 300), ("seven_day", 10080)):
                window = limits.get(key) or {}
                if isinstance(window, dict) and window.get("used_percentage") is not None:
                    windows.append(
                        LimitWindow(
                            label=window_name(minutes),
                            used_percent=float(window["used_percentage"]),
                            resets_at=parse_epoch(window.get("resets_at")),
                        )
                    )

        context: ContextUsage | None = None
        ctx_window = payload.get("context_window") or {}
        if isinstance(ctx_window, dict) and ctx_window.get("used_percentage") is not None:
            usage = ctx_window.get("current_usage")
            tokens: int | None = None
            if isinstance(usage, dict) and usage:
                keys = ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens")
                tokens = sum(int(usage.get(key) or 0) for key in keys)
            context = ContextUsage(used_percent=float(ctx_window["used_percentage"]), tokens=tokens)

        if not windows and context is None:
            return None
        return RuntimeUsage(label=self.label, windows=windows, context=context)


class AgyUsageProvider(UsageProvider):
    """Cache Antigravity's model-group quotas between sidebar refreshes."""

    name = "agy"
    label = "Agy"
    _REFRESH_INTERVAL = 60.0
    _FAILURE_RETRY_INTERVAL = 15.0

    def __init__(self) -> None:
        """Start with an empty quota cache."""
        self._lock = Lock()
        self._expires_at = float("-inf")
        self._reading: RuntimeUsage | None = None

    def read(self, workspace_root: Path) -> RuntimeUsage | None:
        """Return the latest Antigravity quota windows, keeping the last good reading on failure."""
        del workspace_root
        with self._lock:
            if monotonic() >= self._expires_at:
                reading = self._fetch()
                if reading is not None:
                    self._reading = reading
                    self._expires_at = monotonic() + self._REFRESH_INTERVAL
                else:
                    self._expires_at = monotonic() + self._FAILURE_RETRY_INTERVAL
            return self._reading

    def _fetch(self) -> RuntimeUsage | None:
        windows: list[LimitWindow] = []
        # The sidebar's runtime label has seven columns.
        group_labels = {"Gemini Models": "agy Gem", "Claude and GPT models": "agy C/G"}
        for group in read_agy_usage() or []:
            label = group_labels.get(group.name, group.name or self.label)
            for bucket in group.buckets:
                used = (1 - bucket.remaining_fraction) * 100
                windows.append(LimitWindow(
                    label="week" if bucket.window == "weekly" else bucket.window or "quota",
                    used_percent=used,
                    resets_at=bucket.resets_at,
                    group_label=label,
                ))
        return RuntimeUsage(label=self.label, windows=windows) if windows else None


class UsageProviderRegistry:
    """Registry of per-runtime usage providers rendered by the sidebar."""

    def __init__(self, providers: list[UsageProvider] | None = None) -> None:
        """Initialize the registry with an optional ordered list of providers."""
        self._providers: dict[str, UsageProvider] = {}
        for provider in providers or []:
            self.register(provider)

    def register(self, provider: UsageProvider) -> None:
        """Register or replace a runtime usage provider by its name."""
        self._providers[provider.name] = provider

    def read_all(
        self,
        workspace_root: Path,
        *,
        runtimes: Collection[str] | None = None,
    ) -> list[RuntimeUsage]:
        """Collect available usage snapshots from registered providers, optionally filtered by runtime."""
        results: list[RuntimeUsage] = []
        for provider in self._providers.values():
            if runtimes is not None and provider.name not in runtimes:
                continue
            try:
                reading = provider.read(workspace_root)
            except (OSError, ValueError, TypeError) as exc:
                logger.debug("Usage provider %s failed: %s", provider.name, exc)
                continue
            if reading is None:
                continue
            if any(window.group_label is not None for window in reading.windows):
                for label, windows in groupby(reading.windows, key=lambda window: window.group_label):
                    results.append(RuntimeUsage(label or reading.label, list(windows)))
            elif reading.windows or reading.context is not None:
                results.append(reading)
        return results


def default_usage_registry() -> UsageProviderRegistry:
    """Build a registry preloaded with the built-in runtime usage providers."""
    return UsageProviderRegistry([CodexUsageProvider(), ClaudeUsageProvider(), AgyUsageProvider()])
