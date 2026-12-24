"""Exercise Antigravity quota display and refresh through the sidebar registry."""

from __future__ import annotations

import json
import subprocess
from datetime import UTC, datetime
from pathlib import Path

import pytest

from coban.core.context import Ctx
from coban.sidebar import usage as usage_module
from coban.sidebar.data import load_snapshot, render_limits_section
from coban.sidebar.usage import AgyUsageProvider, default_usage_registry


def test_agy_limits_from_host_capture(ctx: Ctx, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setenv("PATH", str(tmp_path), prepend=":")
    now = 0.0
    monkeypatch.setattr(usage_module, "monotonic", lambda: now)
    fixture = Path(__file__).parent / "fixtures/usage/agy-usage.json"
    executable = tmp_path / "agy"
    executable.write_text(f"#!/bin/sh\n[ \"$*\" = 'usage --json' ] || exit 1\n/bin/cat '{fixture}'\n")
    executable.chmod(0o755)

    ctx.ws.edit_config(lambda config: config.update(
        ui={"panel_usage": True},
        profiles={
            "codex": {"runtime": "codex"},
            "neon": {"runtime": "agy", "model": "gemini-4-neon", "efforts": []},
            "claude": {"runtime": "claude"},
        },
    ))
    registry = default_usage_registry()
    snapshot = load_snapshot(ctx, registry)
    gemini, claude_gpt = snapshot.runtime_usage
    assert [(window.label, round(window.used_percent)) for window in gemini.windows] == [("week", 5), ("5h", 18)]
    assert [window.resets_at for window in gemini.windows] == [1797427039, 1796840239]
    assert [(window.label, window.used_percent, window.resets_at) for window in claude_gpt.windows] == [
        ("week", 0, None), ("5h", 0, None),
    ]
    assert gemini.context is claude_gpt.context is None
    rendered = render_limits_section(snapshot, 36, now=1796830000)
    assert rendered is not None
    assert "agy Gem" in rendered.plain and "agy C/G" in rendered.plain
    assert "━━" in rendered.plain and "18%" in rendered.plain
    executable.write_text("#!/bin/sh\nexit 1\n")
    now = 59
    assert registry.read_all(ctx.ws.root) == snapshot.runtime_usage
    now = 60
    assert registry.read_all(ctx.ws.root) == snapshot.runtime_usage
    updated_group = {
        "name": "Gemini Models",
        "buckets": [{"window": "5h", "remaining_fraction": 0.5, "reset_time": "2026-12-10T18:00:00+00:00"}],
    }
    updated_payload = json.dumps({"command": {"data": {"groups": [updated_group]}}})
    executable.write_text(f"#!/bin/sh\nprintf '%s' '{updated_payload}'\n")
    now = 74
    assert registry.read_all(ctx.ws.root) == snapshot.runtime_usage
    now = 75
    refreshed = registry.read_all(ctx.ws.root)
    assert len(refreshed) == 1
    assert refreshed[0].label == "agy Gem"
    assert [(window.label, round(window.used_percent)) for window in refreshed[0].windows] == [("5h", 50)]


def test_exhausted_agy_limit_renders_reset_time(ctx: Ctx, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep the reset time visible when a quota window is fully used."""
    reset = datetime(2026, 12, 9, 18, 30, tzinfo=UTC)
    group = {
        "name": "Gemini Models",
        "buckets": [{"window": "5h", "remaining_fraction": 0, "reset_time": reset.isoformat()}],
    }
    payload = json.dumps({"command": {"data": {"groups": [group]}}})
    monkeypatch.setattr(subprocess, "run", lambda command, **kwargs: subprocess.CompletedProcess(command, 0, payload))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    ctx.ws.edit_config(lambda config: config.update(
        ui={"panel_usage": True},
        profiles={
            "codex": {"runtime": "codex"},
            "neon": {"runtime": "agy", "model": "gemini-4-neon", "efforts": []},
            "claude": {"runtime": "claude"},
        },
    ))

    snapshot = load_snapshot(ctx, default_usage_registry())
    rendered = render_limits_section(snapshot, 36, now=reset.timestamp() - 1800)

    assert rendered is not None
    row, = (line for line in rendered.plain.splitlines() if "agy Gem" in line)
    assert "100%" in row
    assert row.endswith(reset.astimezone().strftime("%H:%M"))


@pytest.mark.parametrize("failure", ["missing", "exit", "timeout", "json", "shape"])
def test_agy_failure_is_cached(
    failure: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = 0

    def usage(command: list[str], *, timeout: float, **kwargs: object) -> subprocess.CompletedProcess[str]:
        nonlocal calls
        calls += 1
        assert command == ["agy", "usage", "--json"]
        assert 0 < timeout <= 5 and kwargs["check"] is True
        if failure == "missing":
            raise FileNotFoundError("agy")
        if failure == "exit":
            raise subprocess.CalledProcessError(1, command)
        if failure == "timeout":
            raise subprocess.TimeoutExpired(command, timeout)
        return subprocess.CompletedProcess(command, 0, stdout="invalid" if failure == "json" else "{}")

    now = 0.0
    provider = AgyUsageProvider()
    with monkeypatch.context() as patch:
        patch.setattr(usage_module, "monotonic", lambda: now)
        patch.setattr(subprocess, "run", usage)
        assert provider.read(tmp_path) is None
        assert provider.read(tmp_path) is None
        assert calls == 1
        now = 14.0
        assert provider.read(tmp_path) is None
        assert calls == 1
        now = 15.0
        assert provider.read(tmp_path) is None
    assert calls == 2


def test_sidebar_filters_usage_providers_to_configured_profile_runtimes(
    ctx: Ctx, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Only runtimes referenced by configured profiles (plus Claude for Çoban) are queried."""
    called = False

    def fail_if_agy() -> object:
        nonlocal called
        called = True
        raise AssertionError("agy usage provider should not run when no profile uses agy")

    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setattr(usage_module, "read_agy_usage", fail_if_agy)
    ctx.ws.edit_config(lambda config: config.update(
        ui={"panel_usage": True},
        profiles={"codex": {"runtime": "codex"}, "opus": {"runtime": "claude"}},
    ))

    snapshot = load_snapshot(ctx, default_usage_registry())
    assert snapshot.runtime_usage == []
    assert not called
