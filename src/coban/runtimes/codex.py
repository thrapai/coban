"""Codex CLI sheep: interactive `codex`; turn-complete reported through `notify`."""

from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import subprocess
import tomllib
import uuid
from pathlib import Path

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
    reviewer_writable_dirs,
    unselect_option,
    update_trust_store,
    validate_linked_worktree,
    worktree_tool_reads,
)


def read_thread_id(notification: Path) -> str | None:
    """Read a UUID thread id safe to use in rollout glob patterns."""
    if not notification.exists():
        return None
    try:
        return str(uuid.UUID(str(json.loads(notification.read_text())["thread-id"])))
    except (ValueError, TypeError, KeyError):
        return None


def _worktree_options(spec: LaunchSpec) -> list[str]:
    # The Linux sandbox re-execs Codex, including when it is installed outside system paths.
    binary = shutil.which("codex", path=spec.env.get("PATH"))
    filesystem = {
        ":minimal": "read",
        **dict.fromkeys(worktree_tool_reads(spec), "read"),
        str(gitops.common_dir(spec.workdir)): "read",
        str(Path.home() / ".gitconfig"): "read",
    }
    if spec.role == "reviewer":
        filesystem[str(spec.workdir)] = "read"
        filesystem[str(spec.input_dir)] = "read"
        for path in reviewer_writable_dirs(spec.workdir):
            filesystem[str(path)] = "write"
    else:
        filesystem[str(spec.workdir)] = "write"
        filesystem[str(spec.workdir / ".git")] = "write"
        filesystem[str(spec.input_dir)] = "read"
        for path in spec.writable_dirs:
            filesystem[str(path)] = "write"
    if binary is not None:
        filesystem[str(Path(binary).resolve())] = "read"
    entries = ", ".join(f"{json.dumps(path, ensure_ascii=False)} = \"{access}\"" for path, access in filesystem.items())
    return [
        "-a", "never", "--strict-config",
        "-c", q('default_permissions="coban-worktree"'),
        "-c", q(f'permissions.coban-worktree.filesystem={{ {entries} }}'),
        "-c", "permissions.coban-worktree.network.enabled=false",
    ]


def _trust_project(contents: str, folder: str) -> str:
    config = tomllib.loads(contents)
    projects = config.setdefault("projects", {})
    if not isinstance(projects, dict):
        raise ValueError("expected a projects table")
    project = projects.setdefault(folder, {})
    if not isinstance(project, dict):
        raise ValueError("expected a project settings table")
    if project.get("trust_level") == "trusted":
        return contents
    project["trust_level"] = "trusted"
    escaped = json.dumps(folder, ensure_ascii=False).replace("\x7f", r"\u007f")
    setting = 'trust_level = "trusted"'
    header = f"[projects.{escaped}]"

    def matches(candidate: str) -> bool:
        try:
            return tomllib.loads(candidate) == config
        except tomllib.TOMLDecodeError:
            return False

    appended = contents + ("\n\n" if contents else "") + f"{header}\n{setting}\n"
    if matches(appended):
        return appended

    # Try edits in place and verify that no other parsed setting changed.
    for match in re.finditer(r"(?m)^\s*\[projects\s*\.[^\n]+\][ \t]*(?:#[^\n]*)?$", contents):
        inserted = contents[:match.end()] + f"\n{setting}" + contents[match.end():]
        if matches(inserted):
            return inserted
    for match in re.finditer(r"""(?m)(?:^|\.|\{\s*|,\s*)[ \t]*["']?trust_level["']?[ \t]*=[ \t]*(["'])untrusted\1""",
                             contents):
        replacement = contents[:match.start(1)] + '"trusted"' + contents[match.end():]
        if matches(replacement):
            return replacement
    # shortcut: use the CLI's config editor if nonstandard TOML layouts need automatic editing.
    raise ValueError("cannot safely edit the existing project trust entry")


class CodexRuntime(TmuxRuntime):
    """Launch sandboxed Codex sessions and report completed turns through notify."""

    name = "codex"
    binary = "codex"
    supports_worktree_only = True
    narrow_git_writes = True
    live_ownership = False  # enforced at the review gate
    reports_idle = True
    interrupt_keys = ["Escape"]
    supported_efforts = ("none", "low", "medium", "high", "xhigh")
    prompt_patterns = [
        r"Allow command\?",
        r"Trust this folder\?",
        r"Do you trust",
        r"Would you like to (run|make|apply)",
        r"\bApprove\b.*\?",
    ]

    def ensure_folder_trust(
        self, paths: tuple[Path, ...], *, launch_env: dict[str, str] | None = None,
    ) -> str:
        """Record folder trust in the active Codex user config."""
        codex_home = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex").expanduser().absolute()
        store = codex_home / "config.toml"
        if launch_env is not None:
            launch_env["CODEX_HOME"] = str(codex_home)
        folders = ", ".join(str(path) for path in paths)

        def update(contents: str) -> str:
            for path in paths:
                contents = _trust_project(contents, str(path.resolve()))
            return contents

        try:
            update_trust_store(store, update)
        except (OSError, RuntimeError, ValueError) as exc:
            raise UserInputError(
                f"Could not record Codex folder trust in {store} for {folders}. "
                "Make the store writable and valid, then run `codex` in each folder and choose Trust and continue, "
                'or set trust_level = "trusted" in each [projects."<absolute folder path>"] table.'
            ) from exc
        return f"Trusted {folders} for Codex in {store}"

    def pending_prompt(self, screen: str) -> PendingPrompt | None:
        """Recognise folder and hook trust pickers and read complete command menus."""
        lines = [line.strip() for line in screen.splitlines()[-60:] if line.strip()]
        if lines[-1:] == ["enter confirm · esc skip"] and "Hooks need review" in lines:
            start = max(index for index, line in enumerate(lines) if line == "Hooks need review")
            picker = [line.removeprefix("›").lstrip() for line in lines[start:]]
            choices = ("1. Review hooks", "2. Trust all and continue", "3. Continue without trusting (hooks won't run)")
            first = next((index for index, line in enumerate(picker) if line.startswith("1. ")), None)
            if first is not None and " ".join(picker[first:-1]) == " ".join(choices):
                # Selection and text wrapping can change while the same picker is open.
                return PendingPrompt("\n".join((picker[0], " ".join(picker[1:first]), *choices, picker[-1])),
                                     kind="trust")
        if lines and re.fullmatch(r"enter continue · esc (?:quit|back(?: · \^c quit)?|cancel)", lines[-1]):
            choices = tuple(unselect_option(line) for line in lines[-3:-1])
            if (len(choices) == 2 and choices[0] == "1. Trust and continue"
                    and choices[1] in ("2. Quit", "2. Back to Agent Command Center", "2. Keep current directory")
                    and any(line.startswith("Trust this folder?") for line in lines[:-3])):
                return PendingPrompt("\n".join(("Trust this folder?", *choices, lines[-1])), kind="trust")
        menu = super().pending_prompt(screen)
        if menu is None:
            return None
        lines = menu.text.splitlines()
        if re.match(r"(?:Trust this folder\?|Do you trust\b)", lines[0]):
            return PendingPrompt("\n".join(unselect_option(line) for line in lines), kind="trust")
        if not re.fullmatch(r"(?:Would you like to run the following command|Allow command)\?",
                            lines[0]):
            return menu
        options = [i for i, line in enumerate(lines) if re.match(r"^[›❯>]?\s*\d+\.", line)]
        commands = [i for i, line in enumerate(lines[:options[0]]) if line.startswith("$ ")]
        once = any(re.fullmatch(r"[›❯>]?\s*1\. Yes, proceed \(y\)", line)
                   for line in lines)
        if not once or len(commands) != 1:
            return menu
        fragments = [lines[commands[0]][2:]]
        end = commands[0] + 1
        while end < options[0] and lines[end]:
            fragments.append(lines[end])
            end += 1
        if any(lines[end:options[0]]):
            return menu
        command = " ".join(fragments)
        if not command or "…" in command or "..." in command:
            return menu
        choices = permission_options(lines[options[0]:-1])
        can_cancel = (
            bool(choices) and choices[0] == "1. Yes, proceed (y)"
            and re.fullmatch(r"\d+\. No, .+ \(esc\)", choices[-1]) is not None
        )
        reason = " ".join(line for line in lines[1:commands[0]] if line).removeprefix("Reason: ")
        return PendingPrompt(
            "\n".join([*lines[:options[0]], *(unselect_option(line) for line in lines[options[0]:])]),
            command, ("y",), ("".join(fragments), "\n".join(fragments)),
            deny_keys=("Escape",) if can_cancel else (),
            reason=reason, options=choices,
        )

    def prepare(self, spec: LaunchSpec) -> None:
        """Discover writable roots and write the launch prompt and notify script."""
        if not spec.worktree_only:
            try:
                cache = subprocess.run(["uv", "cache", "dir"], cwd=spec.workdir, check=False,
                                       capture_output=True, text=True, env={**os.environ, **spec.env})
            except FileNotFoundError:
                cache = None
            if cache is not None and cache.returncode == 0 and cache.stdout.strip():
                cache_dir = Path(cache.stdout.strip()).expanduser().resolve()
                cache_dir.mkdir(parents=True, exist_ok=True)
                if cache_dir not in [path.resolve() for path in spec.writable_dirs]:
                    spec.writable_dirs.append(cache_dir)
        if spec.role == "reviewer":
            if spec.worktree_only:
                validate_linked_worktree(spec.workdir)
                spec.writable_dirs = []
                spec.env["GIT_OPTIONAL_LOCKS"] = "0"
            else:
                common = gitops.common_dir(spec.workdir).resolve()
                spec.writable_dirs = [path for path in spec.writable_dirs if path.resolve() != common]
        else:
            prepare_git_dirs(spec)
        # Codex has no "append system prompt" flag: instructions lead the first prompt.
        marker = f"coban-run-session:{spec.session_id}\n"
        write_text(
            spec.input_dir / "codex-prompt.md",
            f"{marker}\n{spec.system_prompt}\n\n---\n\n{spec.task_prompt}",
        )
        if spec.staged_dir is not None:
            write_text(spec.runtime_dir / "codex-prompt.md", marker)
        # Keep Codex's real thread id: it cannot accept our generated session id at launch.
        env = [f"{k}={v}" for k, v in spec.env.items() if k.startswith("COBAN_")]
        notify = " ".join(q(part) for part in ["env", *env, *spec.coban_cmd.split(),
                                             "hook", "codex-notify"])
        write_text(
            spec.input_dir / "notify.sh",
            "#!/bin/sh\n"
            f"printf '%s\\n' \"$1\" > {q(spec.runtime_dir / 'session.json')}\n"
            f"exec {notify} \"$1\"\n"
        )

    def command(self, spec: LaunchSpec) -> str:
        """Build Codex arguments, resuming only a thread backed by a rollout file."""
        a = spec.agent
        profile = spec.profile
        model = profile.model if profile is not None else a.model
        extra_args = profile.args if profile is not None else a.args
        notify = ["sh", str(spec.input_dir / "notify.sh")]
        parts = ["codex", "--no-alt-screen", "-C", q(spec.workdir)]
        if model:
            parts += ["-m", q(model)]
        if spec.worktree_only:
            parts += _worktree_options(spec)
        else:
            parts += ["-s", "workspace-write", "-a", "on-request"]
            for w in spec.writable_dirs:
                parts += ["--add-dir", q(w)]
        parts += ["-c", shlex.quote(f"notify={json.dumps(notify)}")]
        parts += ["-c", "notice.hide_rate_limit_model_nudge=true"]
        if not spec.worktree_only:
            parts += [q(arg) for arg in extra_args]
        if spec.effort is not None:
            parts += ["-c", shlex.quote(f'model_reasoning_effort="{spec.effort}"')]
        prompt = spec.input_dir / "codex-prompt.md"
        if spec.resume:
            notification = spec.runtime_dir / "session.json"
            thread_id = read_thread_id(notification)
            if thread_id and any(path.is_file() for path in
                                 (Path.home() / ".codex/sessions").glob(
                                     f"**/*-{thread_id}.jsonl")):
                parts += ["resume", q(thread_id)]
            resume_prompt = spec.input_dir / "resume.md"
            write_text(
                resume_prompt,
                f"{prompt.read_text()}\n\n(Resumed after a restart: check `git status` and "
                "`git log` to see what you already did, then continue.)"
            )
            prompt = resume_prompt
        parts.append(file_arg(prompt))
        return " ".join(parts)
