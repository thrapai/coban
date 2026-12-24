"""Run Google Antigravity CLI sheep with session-local permissions."""

from __future__ import annotations

import json
import os
import re
import shlex
import subprocess
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from rich.cells import cell_len

from coban import gitops
from coban.core.errors import UserInputError
from coban.core.sheep.staging import write_text
from coban.runtimes.base import (
    LaunchSpec,
    PendingPrompt,
    TmuxRuntime,
    file_arg,
    permission_options,
    reviewer_writable_dirs,
    worktree_tool_reads,
)

_STATUS = re.compile(
    r"(?:(?P<cancel>esc to cancel)\s+|\? for shortcuts\s+)?(?:(?:accept-edits|auto|default|plan) · )?"
    r"(?P<model>[^·]+) · (?:none|low|medium|high|xhigh|max)"
)
_TRUST = "Do you trust the contents of this project?"
_COMMAND = "Run this command?"
_REQUEST = "Requesting permission for:"
_FILE_ACCESS = re.compile(r"\bfile access\b", re.IGNORECASE)
_NUMBERED_OPTION = re.compile(r"^(\d+)[.)]\s+\S")
_COMPOSER_BORDER = re.compile(r"(?m)^[ \t]*[─━-]{3,}[ \t]*$")
_ACCEPT_EDITS_HINT = "Accept-edits mode: file edits auto-approved (shift+tab to cycle)"
_ACTIVITY = re.compile(
    r"(?i)^(?:[\u2801-\u28ff]\s+|(?:\d+/\d+ steps · )?Running command(?:\.{3}|…)"
    r"|Waiting for \S|(?:Working|Thinking).*\([0-9]+s)"
)
_QUEUE_ENTRY = re.compile(r"(?m)^[ \t]*▸[ \t]+([^\n]*(?:\n[ \t]+(?![ \t]*▸)[^\n]*)*)")
_QUEUE_SHORTCUT = re.compile(r"\s*\(alt\+m\s+to\s+send\s+immediately\)\s*$")
_QUEUE_FOOTER = "Press up to edit queued messages"


def _composer(screen: str) -> tuple[str, str, str] | None:
    parts = _COMPOSER_BORDER.split(screen)
    if len(parts) < 3 or not parts[-2].lstrip().startswith(">"):
        return None
    before, prompt, footer = parts[-3:]
    return before, prompt.lstrip()[1:].strip(), footer


def _has_live_composer(screen: str) -> bool:
    composer = _composer(screen)
    if composer is None:
        return False
    _, _, footer = composer
    return all(
        line in ("esc to cancel", "? for shortcuts", _QUEUE_FOOTER)
        or _STATUS.fullmatch(line) is not None
        or _ACTIVITY.match(line) is not None
        for row in footer.splitlines()
        if (line := row.strip())
    )


def _queue(before: str, footer: str) -> list[re.Match[str]]:
    # Live queue entries are contiguous and immediately above the composer.
    end = len(before)
    entries = []
    for entry in reversed(list(_QUEUE_ENTRY.finditer(before))):
        if before[entry.end():end].strip():
            break
        entries.append(entry)
        end = entry.start()
    if _QUEUE_FOOTER not in footer and not any(_QUEUE_SHORTCUT.search(entry[1]) for entry in entries):
        return []
    return list(reversed(entries))


def _file_access_prompt(details: list[str], rows: list[str], can_cancel: bool) -> PendingPrompt:
    menu = "\n".join([*details, *rows])
    choices = permission_options(rows)
    reason = details[0]
    path = None
    if details[:-1] in (["File access"], ["File access outside workspace"]) and details[-1].startswith("/"):
        path = details[-1]
    elif len(details) == 1 and (inline := re.fullmatch(r"File access to (/.+) is outside the workspace", reason)):
        path = inline[1]
    if (
        can_cancel and path and "…" not in path and "..." not in path
        and len(choices) == 3 and choices[0] == "1. Allow once"
        and choices[1].startswith("2. Always allow") and choices[2] == "3. Deny"
    ):
        return PendingPrompt(
            menu, manual_approve_keys=("1",), deny_keys=("Escape",), path=path, reason=reason, options=choices,
        )
    return PendingPrompt(menu)


def _numbered_prompt(lines: list[str], options: list[str]) -> PendingPrompt | None:
    end = len(lines)
    if end and lines[end - 1] == "esc to cancel":
        end -= 1
    if end and lines[end - 1].startswith("↑/↓ Navigate"):
        end -= 1

    if not end or not _NUMBERED_OPTION.match(options[end - 1]):
        return None

    start = end - 1
    count = 0
    # agy can wrap option text onto unindented rows.
    for index in range(start, -1, -1):
        line = lines[index]
        if option := _NUMBERED_OPTION.match(options[index]):
            start = index
            count += 1
            if option[1] == "1":
                break
        elif (line.startswith((">", "↑/↓ Navigate")) or line == "esc to cancel"
              or _COMPOSER_BORDER.fullmatch(line) or _ACTIVITY.match(line) or _STATUS.fullmatch(line)):
            break
    if count < 2:
        return None

    can_cancel = lines[-2:] == ["↑/↓ Navigate · enter Confirm", "esc to cancel"]
    for heading in range(start - 1, -1, -1):
        line = lines[heading]
        if line.startswith(">") or _ACTIVITY.match(line):
            break
        if _COMPOSER_BORDER.fullmatch(line):
            if heading and lines[heading - 1] == "File access":
                return _file_access_prompt([lines[heading - 1], *options[heading + 1:start]],
                                           options[start:end], can_cancel)
            if heading and _FILE_ACCESS.search(lines[heading - 1]):
                return PendingPrompt("\n".join([lines[heading - 1], *options[heading + 1:end]]))
            break
        if _FILE_ACCESS.search(line):
            if (heading >= 2 and lines[heading - 2] == "File access"
                    and _COMPOSER_BORDER.fullmatch(lines[heading - 1])):
                return _file_access_prompt(options[heading:start], options[start:end], can_cancel)
            return PendingPrompt("\n".join(options[heading:end]))

    if end == len(lines) and not any(line.startswith(">") for line in lines[start:end]):
        return None
    return PendingPrompt("\n".join(options[start:end]), kind="unknown")


@dataclass(frozen=True)
class AgyUsageBucket:
    """A quota window and its remaining allowance."""

    window: str | None
    remaining_fraction: float
    resets_at: float | None


@dataclass(frozen=True)
class AgyUsageGroup:
    """Models sharing a set of Antigravity quota windows."""

    name: str
    models: list[str]
    buckets: list[AgyUsageBucket]


def read_agy_usage() -> list[AgyUsageGroup] | None:
    """Read Antigravity model quotas from the CLI, if available."""
    try:
        result = subprocess.run(["agy", "usage", "--json"], capture_output=True, text=True, timeout=5, check=True)
        groups = json.loads(result.stdout)["command"]["data"]["groups"]
    except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError):
        return None
    if not isinstance(groups, list):
        return None

    readings = []
    for group in groups:
        if not isinstance(group, dict):
            continue
        name = str(group.get("name", ""))
        models = str(group.get("description", "")).removeprefix("Models within this group: ").split(",")
        buckets = group.get("buckets")
        readings.append(AgyUsageGroup(name, models, _parse_usage_buckets(buckets)))
    return readings


def _parse_usage_buckets(buckets: object) -> list[AgyUsageBucket]:
    if not isinstance(buckets, list):
        return []
    readings = []
    for bucket in buckets:
        if not isinstance(bucket, dict):
            continue
        remaining = bucket.get("remaining_fraction")
        if not isinstance(remaining, int | float) or isinstance(remaining, bool) or not 0 <= remaining <= 1:
            continue
        window = bucket.get("window")
        reset_time = bucket.get("reset_time")
        resets_at = None
        if isinstance(reset_time, str):
            try:
                reset = datetime.fromisoformat(reset_time)
                if reset.tzinfo is not None:
                    resets_at = reset.timestamp()
            except (ValueError, OverflowError, OSError):
                resets_at = None
        readings.append(AgyUsageBucket(window if isinstance(window, str) else None, remaining, resets_at))
    return readings


def _check_mcp(spec: LaunchSpec) -> None:
    # agy has no session flag that disables server discovery.
    home = Path(spec.env.get("HOME") or Path.home()) / ".gemini"
    for root in (spec.workdir / ".agents", home / "config", home / "antigravity-cli"):
        plugins = root / "plugins"
        if plugins.is_dir() and any(plugins.iterdir()):
            raise UserInputError(f"Antigravity sheep cannot inherit MCP servers from plugins in {plugins}")
    for root in (spec.workdir / ".agents", spec.workdir / ".antigravitycli"):
        config = root / "mcp_config.json"
        if config.exists() or config.is_symlink():
            raise UserInputError(f"Antigravity sheep cannot inherit MCP configuration from {config}")
    try:
        listed = subprocess.run(
            ["agy", "mcp", "list"], check=False, cwd=spec.workdir, env=os.environ | spec.env,
            capture_output=True, text=True, timeout=20,
        )
    except (OSError, UnicodeError, subprocess.TimeoutExpired) as exc:
        raise UserInputError("Could not check Antigravity MCP configuration. Run `agy mcp list` on the host.") from exc
    if listed.returncode or listed.stdout.strip().rstrip(".") != "No MCP servers configured":
        raise UserInputError("Antigravity sheep require an empty MCP configuration. Check `agy mcp list` on the host.")


def _effort_is_unsupported(spec: LaunchSpec, args: list[str]) -> bool:
    # The model list shows effort variants, but /effort checks the exact launch flags without prompting a model.
    try:
        result = subprocess.run(
            [*args, "-p", "/effort"], check=False, cwd=spec.workdir, env=os.environ | spec.env,
            stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=5,
        )
    except (OSError, UnicodeError, subprocess.TimeoutExpired):
        return False
    return "--effort is not supported for model" in (result.stdout + result.stderr)


class AgyRuntime(TmuxRuntime):
    """Launch an interactive Antigravity session in the task worktree."""

    name = binary = "agy"
    supports_worktree_only = True
    interrupt_keys = ["Escape"]
    supported_efforts = ("none", "low", "medium", "high", "xhigh", "max")
    prompt_patterns = [
        re.escape(_COMMAND),
        r"(?:🔓\s*)?Allow sandbox bypass for command execution\?",
        re.escape(_TRUST),
    ]

    @staticmethod
    def has_empty_prompt(screen: str) -> bool:
        """Recognise an empty Antigravity composer, including its mode hint."""
        composer = _composer(screen)
        return composer is not None and composer[1] in ("", _ACCEPT_EDITS_HINT)

    @staticmethod
    def is_working(screen: str) -> bool:
        """Read the activity around the live composer, away from scrollback."""
        composer = _composer(screen)
        if composer is None:
            return False
        before, _, footer = composer
        for row in footer.splitlines():
            line = row.strip()
            if line == "esc to cancel" or _ACTIVITY.match(line) or (
                (status := _STATUS.fullmatch(line)) and status["cancel"]
            ):
                return True
        queue = _queue(before, footer)
        if queue:
            before = before[:queue[0].start()]
        for row in reversed(before.splitlines()):
            line = row.strip()
            if line and not line.startswith("└ Tip:"):
                return _ACTIVITY.match(line) is not None
        return False

    @staticmethod
    def queued_messages(screen: str) -> list[tuple[str, bool]]:
        """Read live queue previews with their immediate-send availability."""
        composer = _composer(screen)
        if composer is None:
            return []
        before, _, footer = composer
        messages = []
        for entry in _queue(before, footer):
            preview = entry[1]
            shortcut = _QUEUE_SHORTCUT.search(preview)
            messages.append((preview if shortcut is None else preview[:shortcut.start()], shortcut is not None))
        return messages

    def _fallback_prompt(self, screen: str, lines: list[str], options: list[str]) -> PendingPrompt | None:
        menu = super().pending_prompt(screen)
        if menu is None or any(
            line == "esc to cancel"
            or _COMPOSER_BORDER.fullmatch(line)
            or _ACTIVITY.match(line)
            or _STATUS.fullmatch(line)
            for line in menu.text.splitlines()[:-1]
        ):
            return _numbered_prompt(lines, options)
        return menu

    def pending_prompt(self, screen: str) -> PendingPrompt | None:
        """Recognise live Antigravity menus and expose one-time command approval."""
        if _has_live_composer(screen):
            return None
        rows = screen.splitlines()[-60:]
        visible = [index for index, row in enumerate(rows) if row.strip()]
        lines = [rows[index].strip() for index in visible]
        status = _STATUS.fullmatch(lines[-1]) if lines else None
        if status:
            if status["cancel"]:
                lines[-1] = status["cancel"]
            else:
                lines.pop()
        options = [line.removeprefix(">").lstrip() for line in lines]
        if options[-3:] == ["Yes, I trust this folder", "No, exit", "↑/↓ Navigate · enter Confirm"] and _TRUST in lines:
            return PendingPrompt("\n".join(options[lines.index(_TRUST):]), kind="trust")
        once = "1. Yes, run command"
        two_option = [_COMMAND, once, "2. No, cancel"]
        compact = status is None and options[-3:] == two_option
        full = (len(lines) >= 5 and lines[-1] == "esc to cancel"
                and lines[-2].startswith("↑/↓ Navigate · tab Amend")
                and (options[-3] == "4. No, cancel" or options[-5:-2] == two_option))
        if not (compact or full) or _COMMAND not in lines:
            return self._fallback_prompt(screen, lines, options)
        heading = max(index for index, line in enumerate(lines) if line == _COMMAND)
        if options[heading + 1] != once:
            return self._fallback_prompt(screen, lines, options)
        requests = [index for index, line in enumerate(lines[:heading]) if line == _REQUEST]
        if not requests:
            return PendingPrompt("\n".join(options[heading:]))
        start = requests[0]
        menu = "\n".join(options[start:])
        if len(requests) != 1 or lines.count(_COMMAND) != 1 or start + 1 == heading:
            return PendingPrompt(menu)
        divider = lines[start - 1] if start >= 2 and lines[start - 2] == "Command" else ""
        framed = re.fullmatch(r"─{3,}", divider) is not None
        if full and not framed:
            return PendingPrompt(menu)
        command_rows = rows[visible[start + 1]:visible[heading - 1] + 1]
        fragments = [row.strip() for row in command_rows]
        command = " ".join(fragments)
        if not all(fragments) or "…" in command or "..." in command:
            return PendingPrompt(menu)
        choices = permission_options(options[heading + 1:-2] if full else options[heading + 1:])
        deny_keys = ("Escape",) if full else ("2",)
        # A filled divider is the only evidence that the rows are wraps rather than shell newlines.
        width = len(divider)
        terminal_wrap = (len(fragments) > 1 and framed
                         and all(cell_len(row.rstrip()) == width for row in command_rows[:-1])
                         and cell_len(command_rows[-1].rstrip()) <= width)
        alternates = ("".join(fragments), "\n".join(fragments)) if len(fragments) > 1 else ()
        return PendingPrompt(menu, command, ("1",), alternates, terminal_wrap=terminal_wrap,
                             deny_keys=deny_keys, reason=lines[start], options=choices)

    def prepare(self, spec: LaunchSpec) -> None:
        """Stage the launch prompt and set the CLI's filesystem and command policy."""
        if not spec.worktree_only or not (spec.workdir / ".git").is_file():
            raise UserInputError("Antigravity sheep require a confined linked Git worktree")
        common = gitops.common_dir(spec.workdir).resolve()
        gitops.validate_worktree(spec.workdir, common)
        try:
            subprocess.run(
                ["unshare", "--user", "--map-root-user", "--mount", "--pid", "--fork", "--net", "true"],
                check=True, capture_output=True, env=os.environ | spec.env, timeout=5,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            raise UserInputError("Antigravity sheep require `unshare` and enabled Linux user namespaces") from exc
        _check_mcp(spec)
        inputs = spec.input_dir
        worktree = spec.workdir.resolve()
        if spec.role == "reviewer":
            worktree_rules = [
                f"read_file({worktree})",
                *(f"write_file({path})" for path in reviewer_writable_dirs(worktree)),
            ]
        else:
            # Antigravity's write grant includes recursive reads and mounts the checkout read-write.
            worktree_rules = [f"write_file({worktree})"]
        settings = {
            "toolPermission": "proceed-in-sandbox",
            "allowNonWorkspaceAccess": False,
            "trustedWorkspaces": [str(worktree)],
            "permissions": {
                "allow": [
                    *worktree_rules,
                    f"read_file({common})",
                    *(f"read_file({path})" for path in worktree_tool_reads(spec)),
                ],
                "ask": [],
                # Bypass-only rules are enterprise-only. Coban leaves bypass prompts to the owner.
                "deny": ["mcp(*)", *(
                    f"write_file({path})" for path in (common, worktree / ".git", inputs.resolve())
                )],
            },
        }
        spec.env["GIT_OPTIONAL_LOCKS"] = "0"
        write_text(inputs / "agy-settings.json", json.dumps(settings, indent=2))
        prompt = f"{spec.system_prompt}\n\n---\n\n{spec.task_prompt}"
        if spec.resume:
            prompt += ("\n\n(Resumed after a restart: check `git status` and "
                       "`git log` to see what you already did, then continue.)")
        write_text(inputs / "agy-prompt.md", prompt)

    def command(self, spec: LaunchSpec) -> str:
        """Apply the profile's model and effort without granting extra workspace directories."""
        model = spec.profile.model if spec.profile is not None else spec.agent.model
        parts = ["agy", "--sandbox", "--mode", "accept-edits", "--settings", str(spec.input_dir / "agy-settings.json")]
        if model:
            parts += ["--model", model]
        if spec.effort is not None:
            with_effort = [*parts, "--effort", spec.effort]
            if not _effort_is_unsupported(spec, with_effort):
                parts = with_effort
        return f"{shlex.join(parts)} --prompt-interactive {file_arg(spec.input_dir / 'agy-prompt.md')}"

    def quota_reset_at(self, model: str | None, screen: str, now: float) -> float | None:
        """Read the latest reset time across exhausted buckets for the selected model."""
        footer = screen.rstrip().rpartition("\n")[2].strip()
        status = _STATUS.fullmatch(footer)
        model_name = _model_name(status["model"] if status else model or "")
        groups = read_agy_usage()
        if not groups or (not model_name and len(groups) != 1):
            return None
        resets = []
        for group in groups:
            if model_name and model_name not in {_model_name(name) for name in [group.name, *group.models]}:
                continue
            for bucket in group.buckets:
                if bucket.remaining_fraction == 0 and bucket.resets_at is not None and bucket.resets_at > now:
                    resets.append(bucket.resets_at)
        return max(resets, default=None)


def _model_name(model: str) -> str:
    name = model.lower().strip().removeprefix("gemini-pro-")
    name = " ".join(re.sub(r"[-.()]", " ", name).split())
    if name == "orchestrator":
        return "orchestrator carbon"  # agy models lists Carbon without a suffix.
    return re.sub(r" (?:none|low|medium|high|xhigh|max)$", "", name)
