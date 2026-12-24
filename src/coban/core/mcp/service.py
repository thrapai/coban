"""Dispatch stable MCP tool calls across coban reinstalls."""

from __future__ import annotations

import json
import subprocess
import sys
from _thread import LockType
from collections.abc import Callable
from contextlib import redirect_stdout
from dataclasses import dataclass, field
from threading import Lock
from typing import Any

from coban import STARTED_INSTALL, gitops, install_stamp, tmux
from coban.config import ConfigError
from coban.core.context import Ctx
from coban.core.errors import UserInputError


@dataclass
class McpSession:
    """Keep the connected tool surface separate from the currently served install."""

    surface: dict[str, str]
    stamp: str = STARTED_INSTALL
    installed_surface: dict[str, str] | None = None
    lock: LockType = field(default_factory=Lock)


class McpService:
    """Use fresh installed code without replacing the client's connected tool surface."""

    RECONNECT_NOTE = "new MCP tools available: reconnect /mcp when convenient"

    @staticmethod
    def error_message(error: Exception) -> str:
        """Preserve user-facing errors and keep unexpected failures concise."""
        if isinstance(error, (UserInputError, ConfigError, gitops.GitError, tmux.TmuxError)):
            return str(error)
        return f"{type(error).__name__}: {error}"

    @staticmethod
    def call(session: McpSession, name: str, arguments: dict[str, Any],
             local: Callable[..., str]) -> str:
        """Refresh on install changes and keep incompatible tools on their old handlers."""
        with session.lock:
            current = install_stamp()
            if current != session.stamp:
                installed = McpService._request({"tool": None})
                # Record the child's stamp: installation may have changed during discovery.
                session.stamp = installed["stamp"]
                session.installed_surface = installed["surface"]
                changed = session.surface != session.installed_surface
                Ctx.open().store.put("mcp.tools_changed", str(changed))
            installed_surface = session.installed_surface
        if installed_surface is not None and installed_surface.get(name) == session.surface[name]:
            return McpService._request({"tool": name, "arguments": arguments,
                                        "signature": session.surface[name]})
        return local(**arguments)

    @staticmethod
    def execute(request: dict[str, Any], handlers: dict[str, Callable[..., str]],
                surface: dict[str, str]) -> dict[str, Any] | str:
        """Handle a single JSON transport request in a fresh installed process."""
        name = request["tool"]
        if name is None:
            return {"stamp": STARTED_INSTALL, "surface": surface}
        if name not in handlers:
            raise ValueError(f"unknown MCP tool: {name}")
        if "signature" in request and request["signature"] != surface[name]:
            raise RuntimeError("MCP tool changed during reinstall; retry the call")
        # Tool diagnostics must never corrupt the JSON transport on stdout.
        with redirect_stdout(sys.stderr):
            try:
                return handlers[name](**request.get("arguments", {}))
            except Exception as exc:
                return {"error": McpService.error_message(exc)}

    @staticmethod
    def _request(request: dict[str, Any]) -> Any:
        completed = subprocess.run(
            [sys.executable, "-m", "coban", "mcp-call"],
            input=json.dumps(request), capture_output=True, text=True,
        )
        if completed.returncode:
            raise RuntimeError(f"installed coban MCP call failed: {completed.stderr.strip()}")
        response = json.loads(completed.stdout)
        if isinstance(response, dict) and "error" in response:
            raise UserInputError(response["error"])
        return response
