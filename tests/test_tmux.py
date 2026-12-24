"""Tests for tmux."""

import shlex
import subprocess
from pathlib import Path
from typing import Any

import pytest


@pytest.mark.parametrize("inside,private", [(False, False), (True, False), (True, True)])
def test_attach_returns_after_client_detaches(
    monkeypatch: pytest.MonkeyPatch, inside: bool, private: bool,
) -> None:
    from coban import tmux

    calls: list[tuple[list[str], dict[str, Any]]] = []

    def run(args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append((args, kwargs))
        return subprocess.CompletedProcess(args, 0, stdout="", stderr="")

    monkeypatch.setattr(subprocess, "run", run)
    monkeypatch.setattr(tmux.os, "execvp", lambda *args: pytest.fail("attach replaced coban"))
    if inside:
        monkeypatch.setenv("TMUX", "socket,123,0")
    else:
        monkeypatch.delenv("TMUX", raising=False)
    if private:
        monkeypatch.setenv("COBAN_TMUX_SOCKET", "private")
    else:
        monkeypatch.delenv("COBAN_TMUX_SOCKET", raising=False)
    base = ["tmux", "-L", "private"] if private else ["tmux"]
    tmux.attach("=workspace:=coban")
    if inside and not private:
        assert calls == [(base + ["switch-client", "-t", "=workspace:=coban"],
                          {"capture_output": True, "text": True, "input": None})]
    else:
        assert calls[0][0] == base + ["select-window", "-t", "=workspace:=coban"]
        assert calls[1] == (base + ["attach-session", "-t", "=workspace"], {})


def test_attach_failure_exits_with_tmux_status(monkeypatch: pytest.MonkeyPatch) -> None:
    from coban import tmux

    monkeypatch.delenv("TMUX", raising=False)
    monkeypatch.setattr(subprocess, "run", lambda args, **kwargs:
                        subprocess.CompletedProcess(args, 1, stdout="", stderr="no terminal"))
    with pytest.raises(SystemExit) as error:
        tmux.attach("=workspace:=coban")
    assert error.value.code == 1


def test_kill_window_later_silences_missing_window(monkeypatch: pytest.MonkeyPatch) -> None:
    """Delayed cleanup must not show a shell failure on the attached client."""
    from coban import tmux

    calls: list[list[str]] = []

    def run(args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append(args)
        return subprocess.CompletedProcess(args, 0, stdout="", stderr="")

    monkeypatch.setattr(tmux.subprocess, "run", run)
    monkeypatch.setenv("COBAN_TMUX_SOCKET", "test-socket")
    tmux.kill_window_later("=coban-coban-ws:=reviewer-195")

    assert calls[0][:5] == ["tmux", "-L", "test-socket", "run-shell", "-b"]
    command = calls[0][5]
    assert command.startswith("sleep 3; ")
    args = shlex.split(command.removeprefix("sleep 3; "))
    assert args[:2] == ["env", "COBAN_TMUX_SOCKET=test-socket"]
    assert args[-1] == "=coban-coban-ws:=reviewer-195"
    assert "kill_window(sys.argv[1])" in args[-2]


@pytest.mark.parametrize("exists", [False, True])
def test_tmux_session_starts_wide_only_when_created(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, exists: bool,
) -> None:
    from coban import tmux

    calls: list[list[str]] = []

    def run(args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append(args)
        return subprocess.CompletedProcess(
            args, int(not exists and "has-session" in args), stdout="", stderr="")

    monkeypatch.setattr(tmux.subprocess, "run", run)
    monkeypatch.delenv("COBAN_TMUX_SOCKET", raising=False)
    tmux.ensure_session("sheep", tmp_path)
    assert calls[0] == ["tmux", "has-session", "-t", "=sheep"]
    if exists:
        assert len(calls) == 1
    else:
        assert calls[1] == ["tmux", "new-session", "-d", "-x", "240", "-s", "sheep",
                            "-n", "pasture", "-c", str(tmp_path)]
