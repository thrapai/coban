"""Run interactive Qwen Code CLI sheep and parse its confirmation menus."""

from __future__ import annotations

import re
import shlex

from coban.core.sheep.staging import write_text
from coban.runtimes.base import LaunchSpec, PendingPrompt, TmuxRuntime, file_arg, unselect_option
from coban.runtimes.bwrap import qwen_sandbox_prefix

_COMPOSER_BORDER = re.compile(
    r"(?m)^[ \t]*[─━-]{3,}(?:[ \t]+[^\n─━]+[ \t]+[─━-]{2,})?[ \t]*$"
)
_STATUS = re.compile(r"^➜\s+\S")
_COMPOSER_FOOTER_HINT = re.compile(r"(?i)^(?:esc(?:ape)? to cancel|\? for shortcuts)$")
_WAITING = re.compile(r"^(?:[\u2800-\u28ff]\s+)?Waiting for user confirmation(?:\.{3}|…)$")
_OPTION = re.compile(r"^(?:[›❯>]\s*)?(\d+)\.\s+\S")
_ALLOW_EXEC = re.compile(r"^Allow execution of: '[^']+'(?:,\s*'[^']+')*\?$")
_SHELL_HEADER = re.compile(r"^\?\s+Shell\s+\S")
_TRUST = re.compile(r"^Do you trust\b")
_ONCE = "1. Yes, allow once"


def _has_live_composer(screen: str) -> bool:
    parts = _COMPOSER_BORDER.split(screen)
    if len(parts) < 3 or not parts[-2].lstrip().startswith(">"):
        return False
    footer_lines = [row.strip() for row in parts[-1].splitlines() if row.strip()]
    return all(
        _STATUS.match(line) is not None or _COMPOSER_FOOTER_HINT.match(line) is not None
        for line in footer_lines
    )


def _has_approval_mode(args: list[str]) -> bool:
    return any(
        arg in ("--approval-mode", "-y", "--yolo") or arg.startswith("--approval-mode=")
        for arg in args
    )


class QwenRuntime(TmuxRuntime):
    """Launch an interactive Qwen Code session in the task worktree."""

    name = binary = "qwen"
    supports_worktree_only = True
    accepts_worktree_args = True
    interrupt_keys = ["Escape"]
    supported_efforts = ()
    prompt_patterns = [
        r"Allow execution of:",
        r"Do you trust\b",
        r"Apply this change\?",
    ]

    def _fallback_prompt(self, screen: str) -> PendingPrompt | None:
        menu = super().pending_prompt(screen)
        if menu is None:
            return None
        lines = menu.text.splitlines()
        if any(_COMPOSER_BORDER.fullmatch(line) or _STATUS.match(line) for line in lines[:-1]):
            return None
        if lines and _TRUST.match(lines[0]):
            return PendingPrompt(menu.text, kind="trust")
        return menu

    def pending_prompt(self, screen: str) -> PendingPrompt | None:
        """Recognise live Qwen Code confirmation menus and expose one-time shell approval."""
        if _has_live_composer(screen):
            return None
        rows = screen.splitlines()[-60:]
        visible = [index for index, row in enumerate(rows) if row.strip()]
        lines = [rows[index].strip() for index in visible]
        if not lines or _WAITING.fullmatch(lines[-1]) is None:
            return self._fallback_prompt(screen)

        option_indices: list[int] = []
        option_numbers: list[int] = []
        index = len(lines) - 2
        while index >= 0 and (match := _OPTION.match(lines[index])) is not None:
            option_indices.append(index)
            option_numbers.append(int(match.group(1)))
            index -= 1
        option_indices.reverse()
        option_numbers.reverse()
        if len(option_indices) < 2 or option_numbers != list(range(1, len(option_indices) + 1)):
            return None

        question_idx = option_indices[0] - 1
        if question_idx < 0 or not lines[question_idx].endswith("?"):
            return None

        normalized = [unselect_option(line) for line in lines]
        if _TRUST.match(lines[question_idx]):
            return PendingPrompt("\n".join(normalized[question_idx:]), kind="trust")
        if _ALLOW_EXEC.fullmatch(lines[question_idx]) is None:
            return PendingPrompt("\n".join(normalized[question_idx:]))

        headers = [i for i, line in enumerate(lines[:question_idx]) if _SHELL_HEADER.match(line)]
        if not headers:
            return PendingPrompt("\n".join(normalized[question_idx:]))

        start = headers[-1]
        # The waiting spinner changes while the menu stays open.
        menu = "\n".join([*normalized[start:-1], "Waiting for user confirmation"])
        if (
            len(headers) != 1
            or sum(1 for line in lines if _ALLOW_EXEC.fullmatch(line)) != 1
            or sum(1 for line in lines if _WAITING.fullmatch(line)) != 1
            or start + 1 == question_idx
            or normalized[option_indices[0]] != _ONCE
        ):
            return PendingPrompt(menu)

        command_rows = rows[visible[start + 1] : visible[question_idx - 1] + 1]
        fragments = [row.strip() for row in command_rows]
        command = " ".join(fragments)
        if not all(fragments) or "…" in command or "..." in command:
            return PendingPrompt(menu)
        choices = tuple(normalized[i] for i in option_indices)
        alternates = ("".join(fragments), "\n".join(fragments)) if len(fragments) > 1 else ()
        return PendingPrompt(
            menu, command, ("1",), alternates,
            deny_keys=("Escape",) if choices[-1].endswith(". No, suggest changes (esc)") else (),
            reason=lines[start], options=choices,
        )

    def prepare(self, spec: LaunchSpec) -> None:
        """Stage the interactive task prompt, adding restart guidance on resume."""
        prompt = spec.task_prompt
        if spec.resume:
            prompt += (
                "\n\n(Resumed after a restart: check `git status` and "
                "`git log` to see what you already did, then continue.)"
            )
        write_text(spec.input_dir / "qwen-prompt.md", prompt)

    def command(self, spec: LaunchSpec) -> str:
        """Build Qwen Code arguments, expanding `{run}` in profile or agent args."""
        profile = spec.profile
        model = profile.model if profile is not None else spec.agent.model
        raw_args = profile.args if profile is not None else spec.agent.args
        extra_args = [arg.replace("{run}", spec.run_name) for arg in raw_args]
        parts = qwen_sandbox_prefix(spec) if spec.worktree_only else []
        parts += ["qwen", *extra_args]
        if model:
            parts += ["-m", model]
        if not _has_approval_mode(extra_args):
            parts += ["--approval-mode", "yolo" if spec.worktree_only else "auto-edit"]
        return (
            f"{shlex.join(parts)}"
            f" --append-system-prompt {file_arg(spec.input_dir / 'system.md')}"
            f" -i {file_arg(spec.input_dir / 'qwen-prompt.md')}"
        )
