"""Prove the report's privacy, preview and submission contracts."""

import json
import subprocess
from collections.abc import Iterator
from email.message import Message
from pathlib import Path
from unittest.mock import Mock
from urllib.parse import parse_qs, urlsplit

import pytest
import yaml
from typer.testing import CliRunner

from coban import mcp_server
from coban.cli import app
from coban.core.doctor.checks import Check
from coban.core.doctor.service import DoctorReport
from coban.core.errors import UserInputError
from coban.core.feedback.service import FeedbackService, ReportKind

TEST_REPOSITORY = "https://github.com/example-org/example-repo"
SSH_PROJECT_URL = "git@github.com:example-org/internal-api.git"


@pytest.fixture
def transports(monkeypatch: pytest.MonkeyPatch) -> Iterator[tuple[Mock, Mock]]:
    """Block real GitHub and browser calls throughout each test."""
    def unexpected(*args: object, **kwargs: object) -> None:
        pytest.fail("Unexpected subprocess or browser request")

    run = Mock(side_effect=unexpected)
    browser = Mock(side_effect=unexpected)
    with monkeypatch.context() as boundaries:
        boundaries.setattr("subprocess.run", run)
        boundaries.setattr("webbrowser.open", browser)
        yield run, browser


@pytest.fixture
def report_environment(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, transports: tuple[Mock, Mock]) -> Path:
    """Supply private workspace identifiers and deterministic host diagnostics."""
    home = tmp_path / "home"
    home.mkdir()
    project = home / "src" / "secret-project"
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "coban.yaml").write_text(yaml.safe_dump({
        "projects": [{"name": "secret-project", "path": str(project), "url": SSH_PROJECT_URL}],
        "profiles": {"standard": {"runtime": "codex"}},
        "defaults": {"worker": "standard"},
    }))
    monkeypatch.chdir(workspace)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr("getpass.getuser", lambda: "private-user")
    monkeypatch.setattr("socket.gethostname", lambda: "private-host.example.test")
    monkeypatch.setattr("platform.system", lambda: "Linux")
    monkeypatch.setattr("platform.release", lambda: "6.8.0-microsoft-standard-WSL2")
    monkeypatch.setattr("platform.python_version", lambda: "3.12.8")
    package_info = Message()
    package_info["Project-URL"] = f"Repository, {TEST_REPOSITORY}"
    monkeypatch.setattr("coban.core.feedback.service.metadata", lambda _: package_info)
    monkeypatch.setattr("coban.core.doctor.service.DoctorService.check", lambda: DoctorReport(
        ok=[
            Check("tmux", "ok", "tmux 3.4"),
            Check("git", "ok", "git version 2.45.0"),
            Check("uv", "ok", "uv 0.9.0"),
            Check("codex", "ok", "codex-cli 0.174.0 (extra private text)"),
            Check("git.user.name", "ok", "Unpublished commit identity"),
        ],
        warn=[Check("codex.auth", "warn", "Private credential status", "Private repair command")],
        fail=[Check("project.secret-project", "fail", f"Checkout not found at {project}")],
    ))
    return home


@pytest.mark.parametrize(("original", "replacement"), [
    ("{home}/notes", "~/notes"),
    ("private-user", "[redacted]"),
    ("PRIVATE-HOST.example.test", "[redacted]"),
    ("private-host", "[redacted]"),
    ("private-user@private-host:~/x$ coban up", "[redacted]@[redacted]:~/x$ coban up"),
    ("private-user@private-host.example.test", "[redacted]"),
    ("maintainer@example.test", "[redacted]"),
    ("access_token=short-value", "[redacted]"),
    ("--api-key short-value", "[redacted]"),
    ('"api_key": "contains a space"', "[redacted]"),
    (r'"api_key": "contains an \"escaped\" quote"', "[redacted]"),
    ("Authorization: Bearer abc+123==", "[redacted]"),
    ("ghp_example1234567890", "[redacted]"),
    ("0123456789abcdef0123456789abcdef", "[redacted]"),
    ("h3C2fd1SZUoK0YL8dA9f1XuP6g3sK2Tf", "[redacted]"),
    ("q7Zp-V3xK9_mT2bLw8RsYc4NdJ6fHgA1uEoXiQ5tBvM", "[redacted]"),
    ("q7Zp+V3xK9/mT2bLw8RsYc4NdJ6fHgA1uEoXiQ5tBvM=", "[redacted]"),
    ("-----BEGIN PRIVATE KEY-----\nkey material\n-----END PRIVATE KEY-----", "[redacted]"),
    ("secret-project", "project-1"),
    (SSH_PROJECT_URL, "project-1"),
    ("{home}/src/secret-project/subdir", "project-1/subdir"),
    ("~/src/secret-project/subdir", "project-1/subdir"),
    ('File "/x/lib/python3.12/site-packages/coban/core/sheep/service.py", line 12', None),
    (
        'File "{home}/.coban/worktrees/example-ws/web/T-606/src/coban/core/sheep/service.py", line 12',
        'File "~/.coban/worktrees/example-ws/web/T-606/src/coban/core/sheep/service.py", line 12',
    ),
    ("/Users/example/Python3/site-packages/coban/service.py", None),
    ("coban/T-606-feat-report-coban-report-files-bugs-and", None),
    ("test_delete_rejects_target_used_by_run", None),
    ("test_T47_delete_rejects_target_used_by_run", None),
    ("https://github.com/example/Repo1/blob/main/src/coban/core/service.py", None),
])
def test_report_redacts_every_field(report_environment: Path, original: str, replacement: str | None) -> None:
    original = original.format(home=report_environment)
    draft = FeedbackService.draft(ReportKind.BUG, original, original, original, original, original)
    expected = original if replacement is None else replacement
    assert draft.title == expected
    for heading in ("Description", "What happened", "What was expected", "Steps to reproduce"):
        assert f"### {heading}\n\n{expected}\n" in draft.body


def test_environment_only_uses_version_numbers_and_diagnostic_names(report_environment: Path) -> None:
    result = CliRunner().invoke(app, ["report", "--dry-run"])
    assert result.exit_code == 0, result.output
    assert result.output.startswith("### Environment\n")
    for item in (
        "Python: 3.12.8", "OS: Linux", "WSL: yes", "tmux: 3.4", "git: 2.45.0",
        "uv: 0.9.0", "codex: 0.174.0", "standard (codex)", "OK: tmux, git, uv, codex, git.user.name",
        "WARN: codex.auth", "FAIL: project.project-1",
    ):
        assert item in result.output
    for item in (
        "extra private text", "Unpublished commit identity", "Private credential status", "Private repair command",
        "Checkout not found", "secret-project", "github.com",
    ):
        assert item not in result.output


@pytest.mark.parametrize("reply", ["no\n", "\n", ""])
def test_cli_requires_confirmation(report_environment: Path, reply: str) -> None:
    result = CliRunner().invoke(
        app, ["report", "feature", "--title", "An idea", "--description", "A private-user note"], input=reply,
    )
    assert "A [redacted] note" in result.output
    assert "A private-user note" not in result.output
    assert result.output.index("### Environment") < result.output.index("Continue")
    assert result.exit_code == 1


def test_cli_dry_run_reads_description_from_stdin(report_environment: Path) -> None:
    result = CliRunner().invoke(
        app, ["report", "question", "--dry-run", "--title", "How?", "--description", "-"],
        input="First line\nSecond line\n",
    )
    assert result.exit_code == 0, result.output
    assert "First line\nSecond line" in result.output
    assert "Continue" not in result.output
    assert "github.com" not in result.output


def test_cli_prompts_for_bug_fields_without_echoing_private_input(report_environment: Path) -> None:
    result = CliRunner().invoke(
        app, ["report", "bug", "--dry-run"], input="A bug\nprivate-user\nStopped\nContinues\nRestart\n",
    )
    assert result.exit_code == 0, result.output
    assert "private-user" not in result.output
    assert "### Description\n\n[redacted]" in result.output
    assert "### What happened\n\nStopped" in result.output
    assert "### What was expected\n\nContinues" in result.output
    assert "### Steps to reproduce\n\nRestart" in result.output


@pytest.mark.parametrize("gh_status", [None, 1, 0])
def test_cli_submits_reviewed_text_or_offers_form(
    report_environment: Path, monkeypatch: pytest.MonkeyPatch, transports: tuple[Mock, Mock], gh_status: int | None,
) -> None:
    commands: list[tuple[str, ...]] = []
    opened: list[str] = []

    def run(command: tuple[str, ...], **kwargs: object) -> subprocess.CompletedProcess[str]:
        commands.append(command)
        if command[1:3] == ("auth", "status"):
            return subprocess.CompletedProcess(command, gh_status or 0, "", "private status output")
        return subprocess.CompletedProcess(command, 0, f"{TEST_REPOSITORY}/issues/5\n", "")

    def open_form(url: str, **kwargs: object) -> bool:
        opened.append(url)
        return True

    monkeypatch.setattr("shutil.which", lambda _: "/bin/gh" if gh_status is not None else None)
    transports[0].side_effect = run
    transports[1].side_effect = open_form
    result = CliRunner().invoke(
        app, ["report", "feature", "--title", "A&B", "--description", "For private-user"], input="yes\n",
    )
    assert result.exit_code == 0, result.output
    assert "private status output" not in result.output
    if gh_status == 0:
        assert commands[0] == ("/bin/gh", "auth", "status", "--hostname", "github.com")
        executable, issue, create, repo_flag, repo, title_flag, title, body_flag, body, label_flag, label = commands[1]
        assert (executable, issue, create) == ("/bin/gh", "issue", "create")
        assert (repo_flag, repo) == ("--repo", "example-org/example-repo")
        assert (title_flag, title, body_flag, label_flag, label) == (
            "--title", "A&B", "--body", "--label", "enhancement",
        )
        assert body in result.output
        assert f"{TEST_REPOSITORY}/issues/5" in result.output
        assert not opened
    else:
        assert len(commands) == (0 if gh_status is None else 1)
        url, = opened
        assert url.startswith(f"{TEST_REPOSITORY}/issues/new?")
        assert url in result.output
        query = parse_qs(urlsplit(url).query)
        assert query["title"] == ["A&B"]
        assert query["labels"] == ["enhancement"]
        assert query["body"][0] in result.output


def test_mcp_requires_confirmation_for_the_exact_preview(
    report_environment: Path, monkeypatch: pytest.MonkeyPatch, transports: tuple[Mock, Mock],
) -> None:
    arguments = {"kind": "question", "title": "A question", "description": "Hello private-host."}
    draft = json.loads(mcp_server.report(**arguments))
    assert "Hello [redacted]." in draft["body"]
    assert draft["status"] == "confirmation_required"
    changed = json.loads(
        mcp_server.report(**(arguments | {"description": "Edited"}), confirmation=draft["confirmation"]),
    )
    assert changed["status"] == "confirmation_required"
    assert draft["confirmation"] != changed["confirmation"]
    dry_run = json.loads(mcp_server.report(**arguments, dry_run=True, confirmation=draft["confirmation"]))
    assert dry_run["status"] == "preview"
    monkeypatch.setattr("shutil.which", lambda _: None)
    submitted = json.loads(mcp_server.report(**arguments, confirmation=draft["confirmation"]))
    assert submitted["status"] == "open_form"
    assert parse_qs(urlsplit(submitted["url"]).query)["body"] == [draft["body"]]
    transports[1].assert_not_called()


def test_failed_create_reports_uncertainty_without_replaying(
    report_environment: Path, transports: tuple[Mock, Mock], monkeypatch: pytest.MonkeyPatch,
) -> None:
    run, browser = transports
    run.side_effect = [
        subprocess.CompletedProcess(("gh",), 0, "", ""),
        subprocess.CompletedProcess(("gh",), 1, "", "private GitHub error"),
    ]
    monkeypatch.setattr("shutil.which", lambda _: "/bin/gh")
    result = CliRunner().invoke(
        app, ["report", "question", "--title", "A question", "--description", "Help"], input="yes\n",
    )
    assert isinstance(result.exception, UserInputError)
    assert "Check the repository before retrying." in str(result.exception)
    assert "private GitHub error" not in str(result.exception)
    assert run.call_count == 2
    browser.assert_not_called()
