"""Tests for install."""

import os
from pathlib import Path

import pytest


def test_install_stamp_changes_when_package_is_replaced(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import coban

    package = tmp_path / "__init__.py"
    package.write_text("original")
    monkeypatch.setattr(coban, "__file__", str(package))
    original = coban.install_stamp()
    replacement = tmp_path / "replacement.py"
    replacement.write_text("original")
    stat = package.stat()
    os.utime(replacement, ns=(stat.st_atime_ns, stat.st_mtime_ns))
    replacement.replace(package)
    assert coban.install_stamp() != original
    assert coban.install_stamp().startswith(coban.__version__ + ":")
    package.unlink()
    assert coban.install_stamp() != original


def test_install_stamp_ignores_hardlink_count(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import coban

    package = tmp_path / "__init__.py"
    package.write_text("original")
    monkeypatch.setattr(coban, "__file__", str(package))
    original = coban.install_stamp()
    link = tmp_path / "cache-link"
    link.hardlink_to(package)
    assert coban.install_stamp() == original
    link.unlink()
    assert coban.install_stamp() == original
