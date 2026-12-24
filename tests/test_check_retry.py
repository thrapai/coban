"""Check commands retry signal crashes once, but not normal failures or timeouts."""

import shlex
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

from coban.core.review.service import ReviewService


def test_checks_receive_eof_and_noninteractive_environment(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Checks get EOF and override prompting flags while preserving the parent environment."""
    monkeypatch.setenv("CI", "0")
    monkeypatch.setenv("npm_config_yes", "true")
    monkeypatch.setenv("COBAN_CHECK_TEST", "inherited")
    script = (
        "import os, sys; assert sys.stdin.read() == ''; "
        "assert os.environ['CI'] == '1'; assert os.environ['npm_config_yes'] == 'false'; "
        "assert os.environ['COBAN_CHECK_TEST'] == 'inherited'"
    )
    command = f"{shlex.quote(sys.executable)} -c {shlex.quote(script)}"
    with patch("coban.core.review.service.subprocess.run", wraps=subprocess.run) as run:
        result = ReviewService.run_checks([command], tmp_path, 5)

    assert result.passed, result.output
    assert run.call_args.kwargs["stdin"] == subprocess.DEVNULL


@pytest.mark.parametrize("failure", [1, 139, "timeout"])
def test_first_failure_skips_remaining_checks(tmp_path: Path, failure: int | str) -> None:
    """Failures, exhausted retries and timeouts skip every later command in the report."""
    outcome = (
        subprocess.TimeoutExpired("first", 10)
        if failure == "timeout" else subprocess.CompletedProcess("first", failure, "failure output", "")
    )
    with patch("coban.core.review.service.subprocess.run", side_effect=[outcome, outcome]) as run:
        result = ReviewService.run_checks(["first", "second", "third"], tmp_path, 10)

    assert not result.passed
    assert "`first`: FAILED" in result.output
    assert "`second`: skipped (earlier check failed)" in result.output
    assert "`third`: skipped (earlier check failed)" in result.output
    assert run.call_count == (2 if failure == 139 else 1)


@pytest.mark.parametrize("returncode", [-11, -9, 134, 137, 139])
@pytest.mark.parametrize("second_returncode", [0, 139, 1])
def test_signal_crash_uses_second_result(
    tmp_path: Path, returncode: int, second_returncode: int,
) -> None:
    """A crash gets exactly one retry and reports its outcome and original exit."""
    results = [
        subprocess.CompletedProcess("check", returncode, "first output", ""),
        subprocess.CompletedProcess("check", second_returncode, "second output", ""),
    ]
    with patch("coban.core.review.service.subprocess.run", side_effect=results) as run:
        result = ReviewService.run_checks(["check"], tmp_path, 10)

    assert result.passed == (second_returncode == 0)
    status = "passed" if result.passed else "FAILED"
    assert f"`check`: {status} (retried after exit {returncode})" in result.output
    assert "first output" not in result.output
    if not result.passed:
        assert "second output" in result.output
    assert run.call_count == 2
    assert run.call_args_list[0] == run.call_args_list[1]


@pytest.mark.parametrize("returncode", [0, 1, 2, 128, 255])
def test_ordinary_exit_is_not_retried(tmp_path: Path, returncode: int) -> None:
    """Ordinary exits retain their result without retrying."""
    result = subprocess.CompletedProcess("check", returncode, "output", "")
    with patch("coban.core.review.service.subprocess.run", return_value=result) as run:
        result = ReviewService.run_checks(["check"], tmp_path, 10)

    assert result.passed == (returncode == 0)
    assert "retried" not in result.output
    run.assert_called_once()


@pytest.mark.parametrize("after_crash", [False, True])
def test_timeout_is_not_retried(tmp_path: Path, after_crash: bool) -> None:
    """A timeout ends the check, including when the retry times out."""
    results = []
    if after_crash:
        results.append(subprocess.CompletedProcess("check", 139, "", ""))
    results.append(subprocess.TimeoutExpired("check", 10))
    with patch("coban.core.review.service.subprocess.run", side_effect=results) as run:
        result = ReviewService.run_checks(["check"], tmp_path, 10)

    assert not result.passed
    assert "timed out after 10s" in result.output
    assert ("retried after exit 139" in result.output) == after_crash
    assert run.call_count == (2 if after_crash else 1)
