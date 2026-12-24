"""Claude Code sheep: interactive `claude` with Çoban hooks via --settings."""

from __future__ import annotations

import errno
import json
import os
import re
import shlex
import shutil
from pathlib import Path
from typing import Any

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
    prepare_git_dirs,
    q,
    unselect_option,
    update_trust_store,
    worktree_tool_reads,
)

EDIT_TOOLS = "Edit|Write|MultiEdit|NotebookEdit"
_WORKER_TOOLS = "Bash,Read,Write,Edit,Glob,Grep,NotebookEdit,Skill,TodoWrite"
_REVIEWER_TOOLS = "Bash,Read,Glob,Grep,Skill,TodoWrite"
ADD_DIRECTORY_HEADING = "Adding a new directory:"


def _trust_store() -> Path:
    config_dir = os.environ.get("CLAUDE_CONFIG_DIR")
    return (Path(config_dir).expanduser().absolute() if config_dir else Path.home()) / ".claude.json"


def folder_trust_warning(repo: Path, *, config_path: Path | None = None) -> str | None:
    """Read Claude's trust setting without accepting trust on the owner's behalf."""
    try:
        config = json.loads((config_path or Path.home() / ".claude.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        config = {}
    projects = config.get("projects", {}) if isinstance(config, dict) else {}
    entry = projects.get(str(repo.resolve()), {}) if isinstance(projects, dict) else {}
    if isinstance(entry, dict) and entry.get("hasTrustDialogAccepted") is True:
        return None
    return (f"Warning: Claude folder trust for {repo} needs the owner: "
            f"run `claude` in {repo} and choose Yes, I trust this folder.")


def _workspace_state_dir(spec: LaunchSpec) -> Path | None:
    workspace = spec.env.get("COBAN_WORKSPACE")
    if workspace:
        state_dir = Path(workspace) / ".coban"
        if state_dir in spec.writable_dirs:
            return state_dir
    return None


class ClaudeRuntime(TmuxRuntime):
    """Launch Claude Code with ownership and session lifecycle hooks."""

    name = "claude"
    binary = "claude"
    supports_worktree_only = True
    live_ownership = True
    reports_idle = True
    interrupt_keys = ["Escape"]
    confirms_prompt = True
    supported_efforts = ("low", "medium", "high", "xhigh", "max")
    prompt_patterns = [
        r"Bash command$",
        r"Do you want to (proceed|make this edit|create|allow|run)",
        r"I trust this folder",
        r"New MCP server found",
        r"trust the files in this folder",
        r"Do you trust",
        r"❯\s*1\.\s*Yes",
    ]

    def ensure_folder_trust(
        self, paths: tuple[Path, ...], *, launch_env: dict[str, str] | None = None,
    ) -> str:
        """Record folder trust in Claude Code's project settings."""
        store = _trust_store()
        if launch_env is not None and os.environ.get("CLAUDE_CONFIG_DIR"):
            launch_env["CLAUDE_CONFIG_DIR"] = str(store.parent)
        folders = ", ".join(str(path) for path in paths)

        def update(contents: str) -> str:
            config = json.loads(contents) if contents else {}
            if not isinstance(config, dict):
                raise ValueError("expected a JSON object")
            projects = config.setdefault("projects", {})
            if not isinstance(projects, dict):
                raise ValueError("expected a projects object")
            changed = False
            for path in paths:
                project = projects.setdefault(str(path.resolve()), {})
                if not isinstance(project, dict):
                    raise ValueError("expected a project settings object")
                if project.get("hasTrustDialogAccepted") is not True:
                    project["hasTrustDialogAccepted"] = True
                    changed = True
            return json.dumps(config, indent=2, ensure_ascii=False) + "\n" if changed else contents

        try:
            update_trust_store(store, update)
        except (OSError, RuntimeError, ValueError) as exc:
            raise UserInputError(
                f"Could not record Claude Code folder trust in {store} for {folders}. "
                "Make the store writable and valid, then run `claude` in each folder and choose "
                "Yes, I trust this folder, or set projects[absolute folder path].hasTrustDialogAccepted to true."
            ) from exc
        return f"Trusted {folders} for Claude Code in {store}"

    def folder_trust_warning(self, path: Path) -> str | None:
        """Check Claude Code folder trust without accepting it."""
        return folder_trust_warning(path, config_path=_trust_store())

    def exited_trust_prompt(self, screen: str) -> PendingPrompt | None:
        """Recognize a retained menu or Claude Code's folder trust exit message."""
        if re.search(r"(?m)^\s*Claude Code didn['’]t start because this folder isn['’]t trusted\.\s*$", screen):
            return PendingPrompt("Claude Code exited at trust prompt", kind="trust")
        return super().exited_trust_prompt(screen)

    def pending_prompt(self, screen: str) -> PendingPrompt | None:
        """Recognise trust and Bash menus, retaining ambiguous command joins."""
        lines = [line.strip() for line in screen.strip().splitlines()[-60:]]
        for start, line in enumerate(lines):
            adding = line == ADD_DIRECTORY_HEADING or line.startswith(f"{ADD_DIRECTORY_HEADING} ")
            if not adding and not re.match(
                r"^(?:Quick safety check:|Is this a project you created or one "
                r"you trust\?|Do you trust|trust the files in this folder)", line
            ):
                continue
            yes = "Yes, add it" if adding else "Yes, I trust this folder"
            options = [i for i in range(start + 1, len(lines)) if re.fullmatch(
                rf"[›❯>]?\s*(?:\d+[.)]\s*)?(?:{yes}|No, exit)", lines[i])]
            if (len(options) == 2
                    and any(yes in lines[i] for i in options)
                    and any("No, exit" in lines[i] for i in options)
                    and all(not tail or re.match(
                        r"(?i)^(?:enter to (?:confirm|continue)|press enter to (?:confirm|continue)"
                        r"|esc(?:ape)? to cancel|[─━\-]{3,})", tail)
                            for tail in lines[options[-1] + 1:])):
                menu_lines = lines[start:]
                if adding and line == ADD_DIRECTORY_HEADING:
                    path_index = next(i for i, value in enumerate(menu_lines[1:], 1) if value)
                    if menu_lines[path_index].startswith("/"):
                        menu_lines[:path_index + 1] = [f"{ADD_DIRECTORY_HEADING} {menu_lines[path_index]}"]
                return PendingPrompt("\n".join(re.sub(r"^[›❯>]\s*", "", line)
                                               for line in menu_lines), kind="trust")
        menu = super().pending_prompt(screen)
        if menu is None and lines[-2:] == ["Do you want to proceed?", "❯ 1. Yes"] and "Bash command" in lines:
            start = lines.index("Bash command")
            if lines[start + 1:start + 2] == ["Run shell command"]:
                menu = PendingPrompt("\n".join(lines[start:]))
                if not re.fullmatch(r"╌{3,}", lines[start + 2]):
                    return menu
        if menu is None or not menu.text.startswith("Bash command\n"):
            return menu
        lines = menu.text.splitlines()
        if lines.count("Bash command") != 1 or lines.count("Do you want to proceed?") != 1:
            return menu
        question = lines.index("Do you want to proceed?")
        once = any(re.fullmatch(r"[›❯>]?\s*1\. Yes", line) for line in lines[question + 1:])
        borders = [i for i, line in enumerate(lines) if re.fullmatch(r"╌{3,}", line)]
        if not once or len(borders) != 2 or borders[1] >= question:
            return menu
        commands = lines[borders[0] + 1:borders[1]]
        if not commands:
            return menu
        fragments = [line.removeprefix("│ ") for line in commands]
        if any(not fragment for fragment in fragments):
            return menu
        command = " ".join(fragments)
        if not command or "…" in command or "..." in command:
            return menu
        # Short lines can be real shell newlines; only a filled box supplies wrap evidence.
        width = cell_len(lines[borders[0]])
        terminal_wrap = (
            len(fragments) > 1 and cell_len(lines[borders[1]]) == width
            and all(cell_len(line) == width for line in commands[:-1])
            and cell_len(commands[-1]) <= width
        )
        footer = next((i for i in range(question + 1, len(lines))
                       if re.match(r"(?i)^esc to cancel\b", lines[i])), len(lines))
        choices = permission_options(lines[question + 1:footer])
        can_cancel = footer < len(lines) and bool(choices) and choices[0] == "1. Yes"
        return PendingPrompt(
            "\n".join([*lines[:question + 1], *(unselect_option(line) for line in lines[question + 1:])]),
            command, ("1", "Enter"), ("".join(fragments), "\n".join(fragments)),
            terminal_wrap=terminal_wrap, deny_keys=("Escape",) if can_cancel else (),
            reason="\n".join(line for line in lines[borders[1] + 1:question] if line),
            options=choices,
        )

    def hook(self, spec: LaunchSpec, name: str) -> str:
        """Build a hook invocation carrying the run's Coban environment."""
        env = " ".join(f"{k}={shlex.quote(v)}" for k, v in spec.env.items()
                       if k.startswith("COBAN_"))
        return f"env {env} {spec.coban_cmd} hook {name}"

    def settings(self, spec: LaunchSpec) -> dict[str, Any]:
        """Build Claude's hook settings and baseline command permissions."""
        def _hook_entries(name: str) -> list[dict[str, list[dict[str, str]]]]:
            return [{"hooks": [{"type": "command", "command": self.hook(spec, name)}]}]

        allowed = ["Bash(coban:*)", "Bash(git status:*)", "Bash(git diff:*)",
                   "Bash(git log:*)", "Bash(git show:*)"]
        permissions: dict[str, Any] = {"allow": allowed}
        settings = {
            "hooks": {
                "PreToolUse": [{"matcher": EDIT_TOOLS, "hooks": [
                    {"type": "command", "command": self.hook(spec, "claude-pre-tool")}]}],
                "Stop": _hook_entries("claude-stop"),
                "UserPromptSubmit": _hook_entries("claude-busy"),
            },
            "permissions": permissions,
        }
        if spec.worktree_only:
            common = gitops.common_dir(spec.workdir)
            permissions.update(
                blockWritesOutsideWorkingDirectories=True,
                deny=[f"Edit(/{spec.workdir / '.git'})", f"Edit(/{spec.input_dir}/**)"],
            )
            settings["disableClaudeAiConnectors"] = True
            settings["disableSkillShellExecution"] = True
            settings["sandbox"] = {
                "enabled": True,
                "failIfUnavailable": True,
                "allowUnsandboxedCommands": False,
                "filesystem": {
                    "denyRead": ["/"],
                    "allowRead": [
                        "/bin", "/sbin", "/usr", "/lib", "/lib64", "/etc",
                        str(Path.home() / ".gitconfig"),
                        str(spec.workdir), str(common),
                        *worktree_tool_reads(spec),
                    ],
                    # Claude automatically mounts the common Git directory writable.
                    "denyWrite": [str(common), str(spec.workdir / ".git"), str(spec.input_dir)],
                },
            }
        else:
            allowed.extend(["Bash(git add:*)", "Bash(git commit:*)"])
            # Claude prompts for trust with --add-dir, which can load code from that directory.
            if (state_dir := _workspace_state_dir(spec)) is not None:
                permissions["additionalDirectories"] = [str(state_dir)]
        return settings

    def prepare(self, spec: LaunchSpec) -> None:
        """Write hook settings and expose requested skills through a local plugin."""
        if spec.worktree_only:
            missing = [
                package for binary, package in (("bwrap", "bubblewrap"), ("socat", "socat"))
                if shutil.which(binary, path=spec.env.get("PATH")) is None
            ]
            if missing:
                raise FileNotFoundError(errno.ENOENT, "Claude sandbox dependencies missing", ", ".join(missing))
            if not (spec.workdir / ".git").is_file():
                raise UserInputError("Worktree-only launches require a linked Git worktree")
            worktree = spec.workdir.resolve()
            temp = (worktree / spec.env.get("TMPDIR", ".")).resolve()
            if temp == worktree or not temp.is_dir() or not temp.is_relative_to(worktree):
                raise UserInputError("Worktree-only launches require temporary files in the checkout")
            # Keep the proxy socket path short and restore the absolute path for tool commands.
            bash_env = spec.input_dir / "bash-env"
            write_text(bash_env, f"export TMPDIR={q(temp)}\n")
            spec.env["TMPDIR"] = str(temp.relative_to(worktree))
            spec.env["CLAUDE_CODE_SHELL"] = "/bin/bash"
            spec.env["BASH_ENV"] = str(bash_env)
            spec.env["CLAUDE_CODE_TMPDIR"] = str(temp)
            spec.env["GIT_OPTIONAL_LOCKS"] = "0"
        else:
            prepare_git_dirs(spec)
        d = spec.input_dir
        write_text(d / "settings.json", json.dumps(self.settings(spec), indent=2))
        if spec.skills:
            plugin = d / "plugin"
            (plugin / ".claude-plugin").mkdir(parents=True, exist_ok=True)
            write_text(
                plugin / ".claude-plugin" / "plugin.json",
                json.dumps({"name": "flock", "description": "Skills from the Çoban workspace"}),
            )
            skills = plugin / "skills"
            skills.mkdir(exist_ok=True)
            for s in spec.skills:
                link = skills / s.name
                target = Path(s.path).parent
                if spec.staged_dir is not None:
                    if link.is_symlink() and link.readlink() == target:
                        continue
                    link.unlink(missing_ok=True)
                    link.symlink_to(target, target_is_directory=True)
                elif not link.exists():
                    link.symlink_to(target, target_is_directory=True)

    def command(self, spec: LaunchSpec) -> str:
        """Build Claude arguments with the prompt after all variadic flags."""
        a = spec.agent
        profile = spec.profile
        model = profile.model if profile is not None else a.model
        extra_args = profile.args if profile is not None else a.args
        if profile is not None:
            permission_mode = "acceptEdits" if spec.role == "reviewer" else (profile.permission_mode or "acceptEdits")
        else:
            permission_mode = a.permission_mode
        d = spec.input_dir
        parts = ["claude"]
        if spec.resume:
            parts += ["--resume", spec.session_id]
        else:
            parts += ["--session-id", spec.session_id, "-n", spec.run_name]
        # Variadic flags (--add-dir, and possibly the agent's own args) come first:
        # the prompt must follow a single-value flag or Claude swallows it as a value.
        if spec.worktree_only:
            # Raw args can re-enable inherited tools and external directory grants.
            tools = _REVIEWER_TOOLS if spec.role == "reviewer" else _WORKER_TOOLS
            parts += ["--restricted", "--strict-mcp-config", "--no-chrome", "--tools", tools]
        else:
            state_dir = _workspace_state_dir(spec)
            for w in spec.writable_dirs:
                if w != state_dir:
                    parts += ["--add-dir", q(w)]
            parts += [q(arg) for arg in extra_args]
        if spec.effort is not None:
            parts += ["--effort", q(spec.effort)]
        if spec.skills:
            parts += ["--plugin-dir", q(d / "plugin")]
        if model:
            parts += ["--model", q(model)]
        if spec.remote_control:
            parts += ["--remote-control", q(f"coban-{spec.run_name}")]
        parts += ["--permission-mode", q(permission_mode)]
        parts += ["--append-system-prompt", file_arg(d / "system.md")]
        parts += ["--settings", q(d / "settings.json")]
        parts.append(file_arg(d / "prompt.md"))
        return " ".join(parts)
