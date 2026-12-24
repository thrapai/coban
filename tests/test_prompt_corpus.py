"""Parametrized prompt parser corpus for Claude Code, Codex and Antigravity."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any, Literal

import pytest
import yaml
from pydantic import BaseModel, ConfigDict, Field, model_validator

from coban.config import WorkspaceConfig
from coban.runtimes import get_runtime

_CORPUS_DIR = Path(__file__).parent / "fixtures" / "prompts"
_CURSOR_PREFIX = re.compile(r"^[›❯>]\s*")
_NUMBERED_OPTION = re.compile(r"^\d+\.\s")
_UNNUMBERED_OPTION = re.compile(r"^(?:Yes|No),\s")
_FOOTER_LINE = re.compile(
    r"^(?:↑/↓\s|(?:esc to cancel|enter to confirm|enter confirm|press enter to)\b)",
    re.IGNORECASE,
)


def _key_selects_option(key: str, option: str) -> bool:
    if key.isdigit():
        return option.startswith(f"{key}. ")
    if len(key) == 1 and key.isalpha():
        return f"({key.lower()})" in option.lower()
    return False


def _is_option_line(raw_line: str, stripped_line: str) -> bool:
    return bool(
        _CURSOR_PREFIX.match(raw_line)
        or _NUMBERED_OPTION.match(stripped_line)
        or _UNNUMBERED_OPTION.match(stripped_line)
    )


def _is_trailing_line(stripped_line: str) -> bool:
    cleaned = stripped_line.strip()
    return not cleaned or bool(_FOOTER_LINE.match(cleaned))


class _PromptExpectation(BaseModel):
    model_config = ConfigDict(extra="forbid")

    runtime: Literal["claude", "codex", "agy"]
    kind: Literal["permission", "trust", "unknown"] | None
    command: str | None = None
    command_alternates: list[str] = Field(default_factory=list)
    terminal_wrap: bool = False
    path: str | None = None
    approve_keys: list[str] = Field(default_factory=list)
    options: list[str] = Field(default_factory=list)
    once_option: str | None = None
    no_option: str | None = None
    xfail: str | None = None

    @model_validator(mode="after")
    def _check_consistency(self) -> _PromptExpectation:
        if self.kind is None:
            if any((
                self.command is not None,
                self.command_alternates,
                self.terminal_wrap,
                self.path is not None,
                self.approve_keys,
                self.options,
                self.once_option is not None,
                self.no_option is not None,
            )):
                raise ValueError("Non-prompt fixtures (kind: null) must not set prompt fields")
            return self
        if not self.options:
            raise ValueError("Prompt fixtures must list their offered options")
        if self.once_option is not None and self.once_option not in self.options:
            raise ValueError(f"once_option {self.once_option!r} must be listed in options")
        if self.no_option is not None and self.no_option not in self.options:
            raise ValueError(f"no_option {self.no_option!r} must be listed in options")
        if self.once_option is not None and self.no_option is not None and self.once_option == self.no_option:
            raise ValueError("once_option and no_option must not be the same option")
        if self.approve_keys:
            if self.once_option is None:
                raise ValueError("once_option is required when approve_keys is set")
            first_key = self.approve_keys[0]
            if not _key_selects_option(first_key, self.once_option):
                raise ValueError(
                    f"approve_keys[0] ({first_key!r}) does not select once_option ({self.once_option!r})"
                )
        return self


def _load_expectation(sidecar: Path) -> _PromptExpectation:
    raw = yaml.safe_load(sidecar.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError(f"Expected YAML mapping in {sidecar}")
    return _PromptExpectation.model_validate(raw)


def _assert_options_block(menu_text: str, expected_options: list[str]) -> None:
    raw_lines = menu_text.splitlines()
    lines = [_CURSOR_PREFIX.sub("", line) for line in raw_lines]
    option_lines = "\n".join(expected_options).splitlines()

    if _NUMBERED_OPTION.match(option_lines[0]) and not option_lines[0].startswith("1. "):
        pytest.fail(f"Numbered options must start at '1. ', got {option_lines[0]!r}")

    block_len = len(option_lines)
    for start in range(len(lines) - block_len + 1):
        if lines[start : start + block_len] != option_lines:
            continue
        if start > 0 and _is_option_line(raw_lines[start - 1], lines[start - 1]):
            continue
        if all(_is_trailing_line(line) for line in lines[start + block_len :]):
            return

    expected_block = "\n".join(option_lines)
    parsed_block = "\n".join(lines)
    pytest.fail(
        "Expected options did not match the full option block in parsed menu.\n"
        f"Expected:\n{expected_block}\n\n"
        f"Parsed menu:\n{parsed_block}"
    )


def _corpus_cases() -> list[Any]:
    cases: list[Any] = []
    for screen_path in sorted(_CORPUS_DIR.glob("*.txt")):
        sidecar = screen_path.with_suffix(".yaml")
        if not sidecar.is_file():
            cases.append(pytest.param(screen_path, None, id=screen_path.stem))
            continue
        expected = _load_expectation(sidecar)
        marks = [pytest.mark.xfail(reason=expected.xfail, strict=True)] if expected.xfail else []
        cases.append(pytest.param(screen_path, expected, id=screen_path.stem, marks=marks))
    return cases


def test_prompt_corpus_files_are_paired() -> None:
    """Every screen capture in the corpus has a matching YAML sidecar and vice versa."""
    screens = {path.stem for path in _CORPUS_DIR.glob("*.txt")}
    sidecars = {path.stem for path in _CORPUS_DIR.glob("*.yaml")}
    others = [path.name for path in _CORPUS_DIR.iterdir() if path.suffix not in {".txt", ".yaml"}]
    assert screens, "Prompt fixture corpus must not be empty"
    assert screens == sidecars, (
        f"Unpaired corpus files: missing sidecars={screens - sidecars}, "
        f"orphan sidecars={sidecars - screens}"
    )
    assert not others, f"Unexpected files in prompt corpus: {others}"


@pytest.mark.parametrize(("screen_path", "expected"), _corpus_cases())
def test_prompt_corpus(screen_path: Path, expected: _PromptExpectation | None) -> None:
    """Parse each recorded prompt screen and verify kind, command, path, keys and options."""
    assert expected is not None, f"Missing YAML sidecar for {screen_path.name}"
    runtime = get_runtime(expected.runtime, WorkspaceConfig())
    menu = runtime.pending_prompt(screen_path.read_text(encoding="utf-8"))
    if expected.kind is None:
        assert menu is None
        return

    assert menu is not None, f"Expected {expected.kind!r} prompt for {screen_path.name}, got None"
    assert menu.kind == expected.kind
    assert menu.command == expected.command
    assert menu.command_alternates == tuple(expected.command_alternates)
    assert menu.terminal_wrap is expected.terminal_wrap
    assert menu.approve_keys == tuple(expected.approve_keys)
    if expected.path is not None:
        assert expected.path in menu.text

    _assert_options_block(menu.text, expected.options)
