"""Inspect built-in runtime setup, sandbox prerequisites and recorded folder trust."""

from __future__ import annotations

import json
import os
import platform
import shlex
import shutil
import tomllib
from pathlib import Path

from coban.core.doctor.checks import Check, package_fix, probe, version_check
from coban.core.workspace.service import WorkspaceService
from coban.runtimes.claude import folder_trust_warning

_INSTALL = {
    "claude": "curl -fsSL https://claude.ai/install.sh | bash",
    "codex": "curl -fsSL https://chatgpt.com/codex/install.sh | sh",
    "agy": "curl -fsSL https://antigravity.google/cli/install.sh | bash",
    "qwen": "npm install -g @qwen-code/qwen-code",
}
_MINIMUM = {"agy": (1, 5, 27), "qwen": (0, 30, 3)}


def _has_env(*names: str) -> bool:
    return any(os.environ.get(name, "").strip() for name in names)


def _qwen_home() -> Path:
    return Path(os.environ.get("QWEN_HOME") or Path.home() / ".qwen").expanduser()


def _json_object(path: Path) -> dict[str, object]:
    try:
        value = json.loads(path.read_text())
    except (OSError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def _login_check(runtime: str) -> Check:
    name = f"{runtime}.auth"
    if runtime == "qwen":
        if _has_env("OPENAI_API_KEY") or _json_object(_qwen_home() / "oauth_creds.json").get("access_token"):
            return Check(name, "ok", "Found Qwen credential settings.")
        return Check(name, "warn", "Qwen credentials could not be verified. Check /auth or your profile provider args.",
                     "qwen")

    settings, args, fix = {
        "claude": (("ANTHROPIC_API_KEY", "CLAUDE_CODE_OAUTH_TOKEN"), ("auth", "status"), "claude auth login"),
        "codex": (("OPENAI_API_KEY", "CODEX_API_KEY"), ("login", "status"), "codex login"),
        "agy": (("GEMINI_API_KEY",), ("login", "--status"), "agy login"),
    }[runtime]
    if runtime != "codex" and _has_env(*settings):
        return Check(name, "ok", f"Found {runtime} credential settings.")
    result = probe(runtime, *args, cwd=Path.home())
    if result and result.returncode == 0:
        return Check(name, "ok", f"{runtime} reports a login.")
    if result and result.returncode == 1:
        if runtime == "claude":
            try:
                status = json.loads(result.stdout)
            except ValueError:
                status = None
            if isinstance(status, dict) and status.get("loggedIn") is False:
                return Check(name, "fail", "Claude Code reports that it is signed out.", fix)
        elif runtime == "agy":
            output = (result.stdout + result.stderr).lower()
            if not any(marker in output for marker in ("unknown", "unrecognized", "unexpected argument", "usage:")):
                return Check(name, "fail", "Antigravity reports that it is signed out.", fix)
        else:
            output = (result.stdout + result.stderr).lower()
            if "not logged in" in output or "not signed in" in output:
                if _has_env(*settings):
                    return Check(name, "warn", "Codex reports that it is signed out. "
                                 "An API key in the environment does not sign you in to Codex.", fix)
                return Check(name, "fail", f"{runtime} reports that it is signed out.", fix)
    return Check(name, "warn", f"Could not verify {runtime} login status.", fix)


def _codex_setup() -> Check:
    try:
        missing = WorkspaceService.codex_setup().missing
    except (OSError, ValueError):
        return Check("codex.setup", "warn", "Could not read the optional Codex rules file.")
    if missing:
        return Check("codex.setup", "warn", "Optional rules for Codex sessions with approval prompts are missing.",
                     "coban setup codex --apply")
    return Check("codex.setup", "ok", "Optional Codex rules are installed.")


def _agy_setup() -> Check:
    home = Path.home()
    settings = home / ".gemini"
    for directory in (settings / "config", settings / "antigravity-cli"):
        plugins = directory / "plugins"
        try:
            if plugins.is_dir() and any(plugins.iterdir()):
                backup = shlex.quote(f"{plugins}.disabled")
                fix = f"test ! -e {backup} && test ! -L {backup} && mv {shlex.quote(str(plugins))} {backup}"
                return Check("agy.setup", "fail", f"Antigravity sheep cannot inherit plugins from {plugins}. "
                             "Move the directory aside before launch.", fix)
        except OSError:
            return Check("agy.setup", "fail", f"Could not inspect Antigravity plugins in {plugins}.",
                         shlex.join(("chmod", "u+rx", str(plugins))))
    config = settings / "config/mcp_config.json"
    try:
        servers = json.loads(config.read_text()).get("mcpServers")
    except FileNotFoundError:
        servers = None
    except (OSError, ValueError, AttributeError):
        return Check("agy.setup", "fail", f"Cannot read Antigravity MCP configuration in {config}.",
                     shlex.join(("vi", str(config))))
    if servers:
        return Check("agy.setup", "fail", f"Antigravity sheep cannot inherit MCP servers from {config}. "
                     "Remove the entries from mcpServers.", shlex.join(("vi", str(config))))
    return Check("agy.setup", "ok", "No inherited Antigravity MCP servers or plugins were found.")


def runtime_checks(runtime: str) -> list[Check]:
    """Check installation, authentication and one-time setup for a built-in runtime."""
    installation = version_check(runtime, "--version", _INSTALL[runtime], minimum=_MINIMUM.get(runtime, ()))
    if installation.status == "fail":
        return [installation]
    checks = [installation, _login_check(runtime)]
    if runtime == "codex":
        checks.append(_codex_setup())
    elif runtime == "agy":
        checks.append(_agy_setup())
    return checks


def sandbox_checks(runtimes: set[str]) -> list[Check]:
    """Check the Linux dependencies used by configured worktree runtimes."""
    if platform.system() != "Linux":
        return []
    checks = []
    for package, command in (
        ("bubblewrap", ("bwrap", "--ro-bind", "/", "/", "--unshare-pid", "--", "/bin/true")),
        ("socat", ("socat",)),
        ("unshare", ("unshare", "--user", "--map-root-user", "--mount", "--pid", "--fork", "--net", "true")),
    ):
        binary = command[0]
        required = {"bwrap": {"claude", "qwen"}, "socat": {"claude"}, "unshare": {"agy"}}[binary]
        if not runtimes & required:
            continue
        name = f"sandbox.{binary}"
        if not shutil.which(binary):
            checks.append(Check(name, "fail", f"{binary} is needed by the configured worktree sandbox.",
                                package_fix(package)))
            continue
        result = probe(*command) if len(command) > 1 else None
        if len(command) == 1 or (result and result.returncode == 0):
            checks.append(Check(name, "ok", f"{binary} is available for the worktree sandbox."))
        else:
            checks.append(Check(name, "fail", f"{binary} could not create the required Linux namespaces. "
                                "Check the kernel and host policy for unprivileged user namespaces.",
                                shlex.join(command)))
    return checks


def trust_check(runtime: str, project: str, path: Path) -> Check | None:
    """Inspect recorded project trust without accepting it."""
    name = f"project.{project}.trust.{runtime}"
    if runtime == "claude":
        trusted = folder_trust_warning(path) is None
    elif runtime == "codex":
        home = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex").expanduser()
        try:
            with (home / "config.toml").open("rb") as config:
                projects = tomllib.load(config).get("projects")
        except (OSError, ValueError):
            projects = None
        entry = projects.get(str(path)) if isinstance(projects, dict) else None
        trusted = isinstance(entry, dict) and entry.get("trust_level") == "trusted"
    elif runtime == "agy":
        entries = _json_object(Path.home() / ".gemini/antigravity-cli/settings.json").get("trustedWorkspaces")
        trusted = isinstance(entries, list) and str(path) in entries
    else:
        home = _qwen_home()
        security = _json_object(home / "settings.json").get("security")
        folder_trust = security.get("folderTrust") if isinstance(security, dict) else None
        if not isinstance(folder_trust, dict) or folder_trust.get("enabled") is not True:
            return None
        entries = _json_object(home / "trustedFolders.json")
        entry = entries.get(str(path))
        trusted = entry in ("TRUST_FOLDER", "TRUST_PARENT") or (
            entry is None and any(entries.get(str(parent)) == "TRUST_PARENT" for parent in path.parents)
        )
    if trusted:
        return Check(name, "ok", f"{runtime} has recorded trust for {path}.")
    return Check(name, "warn", f"{runtime} has no recorded trust for {path}. "
                 "Open the CLI there and confirm trust if you trust the checkout.",
                 f"cd {shlex.quote(str(path))} && {runtime}")
