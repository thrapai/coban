"""Scratch setup, warnings, cleanup and command contracts."""

import json
import os
import shutil
import time
from pathlib import Path

import pytest
from typer.testing import CliRunner

from coban.cli import app
from coban.core.context import Ctx
from coban.core.errors import UserInputError
from coban.core.scratch.service import ScratchService
from coban.core.tasks.service import TaskService
from coban.core.tasks.types import TaskStatus
from coban.core.workspace.service import WorkspaceService
from coban.store import tid
from coban.workspace import init_workspace
from tests.conftest import git


def test_init_creates_scratch_and_ignore_rules(tmp_path: Path) -> None:
    ws = WorkspaceService.init(tmp_path)
    assert (tmp_path / "scratch/README.md").is_file()
    assert "Secrets" in (tmp_path / "scratch/README.md").read_text()
    assert (tmp_path / "scratch/inbox").is_dir()
    assert (tmp_path / "scratch/sheep").is_dir()
    ignored = ["scratch/inbox/input.csv", "scratch/sheep/T-1/input.csv", ".cache/report.html"]
    assert git(tmp_path, "check-ignore", *ignored).splitlines() == ignored
    assert [file.path for file in ScratchService.list_files(ws.root)] == ["scratch/README.md"]
    assert not ScratchService.warnings(ws.root)
    assert "scratch/README.md" in git(tmp_path, "ls-files", "--others", "--exclude-standard")


def test_validate_reports_setup_once_and_secret_names(tmp_path: Path) -> None:
    ws = init_workspace(tmp_path)
    shutil.rmtree(tmp_path / "scratch")
    assert sum("scratch/" in warning for warning in ws.validate().warnings) == 1
    (tmp_path / "scratch").mkdir()
    (tmp_path / ".gitignore").write_text("")
    assert sum("scratch/" in warning for warning in ws.validate().warnings) == 1
    for name in (".env.prod", "cert.pem", "private.key", "id_rsa", "my-secret", "token.csv", "credentials"):
        (tmp_path / "scratch" / name).touch()
    warnings = ws.validate().warnings
    assert sum("looks like a secret" in warning for warning in warnings) == 7
    assert all("mode 600" in warning for warning in warnings if "looks like a secret" in warning)


def test_cleanup_keeps_recent_files_readme_and_symlink_targets(tmp_path: Path) -> None:
    ws = init_workspace(tmp_path / "ws")
    scratch = ws.root / "scratch"
    old = scratch / "nested/old.csv"
    old.parent.mkdir()
    old.touch()
    recent = scratch / "recent.csv"
    recent.touch()
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "keep.csv").touch()
    (scratch / "link").symlink_to(outside, target_is_directory=True)
    for path in (old, scratch / "README.md"):
        os.utime(path, (time.time() - 8 * 86400,) * 2)
    with pytest.raises(UserInputError, match="Confirm"):
        ScratchService.clean(ws.root)
    assert ScratchService.clean(ws.root, yes=True) == ["scratch/nested/old.csv"]
    assert recent.exists()
    ScratchService.clean(ws.root, all_files=True, yes=True)
    assert (scratch / "README.md").exists()
    assert (outside / "keep.csv").exists()


def test_cli_lists_warns_and_confirms_cleanup(ctx: Ctx) -> None:
    path = ctx.ws.root / "scratch/token.csv"
    path.write_text("input")
    runner = CliRunner()
    result = runner.invoke(app, ["scratch"])
    assert result.exit_code == 0, result.output
    assert "5 bytes" in result.output and "d old" in result.output
    assert "looks like a secret" in result.output
    result = runner.invoke(app, ["scratch", "clean", "--all"], input="n\n")
    assert result.exit_code != 0 and path.exists()
    result = runner.invoke(app, ["scratch", "clean", "--all", "--yes"])
    assert result.exit_code == 0, result.output
    assert "Removed scratch/token.csv" in result.output
    assert not path.exists()


def test_mcp_cleanup_requires_confirmation(ctx: Ctx) -> None:
    from coban import mcp_server

    path = ctx.ws.root / "scratch/input.csv"
    path.touch()
    result = json.loads(mcp_server.handlers["list_scratch"]())
    assert any(file["path"] == "scratch/input.csv" for file in result["files"])
    preview = json.loads(mcp_server.handlers["clean_scratch"](all_files=True))
    assert preview["confirmation_required"] and path.exists()
    result = json.loads(mcp_server.handlers["clean_scratch"](all_files=True, yes=True))
    assert result["removed"] == ["scratch/input.csv"]
    assert not path.exists()


def test_cleanup_removes_terminal_task_folders_and_keeps_other_inputs(ctx: Ctx) -> None:
    root = ctx.ws.root
    inbox = root / "scratch/inbox/input.csv"
    inbox.write_text("owner material")
    sheep = root / "scratch/sheep"
    merged, cancelled, running = (
        sheep / tid(TaskService.add_task(ctx.store, "api", status, status=status).id)
        for status in (TaskStatus.MERGED, TaskStatus.CANCELLED, TaskStatus.RUNNING)
    )
    unknown = sheep / "T-999"
    (merged / "nested").mkdir(parents=True)
    (merged / "nested/input.csv").touch()
    (merged / "inbox-link").symlink_to(inbox.parent, target_is_directory=True)
    cancelled.mkdir()
    for folder in (unknown, running):
        folder.mkdir()
        (folder / "input.csv").touch()
    for path in (inbox, running / "input.csv"):
        os.utime(path, (time.time() - 8 * 86400,) * 2)

    files = {file.path for file in ScratchService.list_files(root)}
    assert {"scratch/inbox/input.csv", f"scratch/sheep/{merged.name}/nested/input.csv"} <= files
    expected = [str(folder.relative_to(root)) for folder in (merged, cancelled)]
    assert [file.path for file in ScratchService.candidates(root)] == expected
    assert ScratchService.clean(root, yes=True) == expected
    assert not merged.exists()
    assert not cancelled.exists()
    assert ScratchService.clean(root, all_files=True, yes=True) == []
    assert inbox.read_text() == "owner material"
    assert (running / "input.csv").exists()
    assert (unknown / "input.csv").exists()


@pytest.mark.parametrize("linked_task", [False, True])
def test_cleanup_never_follows_attachment_directory_links(ctx: Ctx, linked_task: bool) -> None:
    root = ctx.ws.root
    task = TaskService.add_task(ctx.store, "api", "Merged", status=TaskStatus.MERGED)
    sheep = root / "scratch/sheep"
    inbox = root / "scratch/inbox"
    owner_folder = inbox / tid(task.id)
    owner_folder.mkdir()
    attachment = owner_folder / "keep.csv"
    attachment.touch()
    if linked_task:
        (sheep / tid(task.id)).symlink_to(owner_folder, target_is_directory=True)
    else:
        shutil.rmtree(sheep)
        sheep.symlink_to(inbox, target_is_directory=True)
    assert ScratchService.clean(root, all_files=True, yes=True) == []
    assert attachment.exists()


def test_scratch_root_symlink_is_not_traversed(tmp_path: Path) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "old.csv").touch()
    root = tmp_path / "ws"
    root.mkdir()
    (root / "scratch").symlink_to(outside, target_is_directory=True)
    assert ScratchService.clean(root, all_files=True, yes=True) == []
    assert ScratchService.warnings(root)
    assert (outside / "old.csv").exists()


def test_cleanup_rejects_invalid_age_without_removing_files(tmp_path: Path) -> None:
    ws = init_workspace(tmp_path)
    path = tmp_path / "scratch/input.csv"
    path.touch()
    with pytest.raises(UserInputError, match="not a duration"):
        ScratchService.clean(ws.root, older="yesterday", yes=True)
    assert path.exists()
