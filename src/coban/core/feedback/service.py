"""Build redacted Coban reports and deliver confirmed drafts to GitHub."""

from __future__ import annotations

import getpass
import json
import os
import platform
import re
import shutil
import socket
import subprocess
import webbrowser
from contextlib import redirect_stderr
from dataclasses import dataclass
from enum import StrEnum
from hashlib import sha256
from importlib.metadata import PackageNotFoundError, metadata
from io import StringIO
from pathlib import Path
from typing import Literal
from urllib.parse import urlencode

from coban import __version__
from coban.config import ConfigError, WorkspaceConfig
from coban.core.doctor.checks import probe
from coban.core.doctor.service import DoctorReport, DoctorService
from coban.core.errors import UserInputError
from coban.core.profiles.service import ProfileService
from coban.workspace import Workspace

_SECRET_VALUE = r"""(?:"(?:[^"\\\n]|\\.)*"|'(?:[^'\\\n]|\\.)*'|[^\s,;`]+)"""
_SECRET = (
    r"-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?(?:-----END [A-Z ]*PRIVATE KEY-----|\Z)"
    r"|\bbearer\s+[\w./+~=-]+"
    r"""|["']?\b[\w-]*(?:api[-_ ]?key|access[-_ ]?key(?:[-_ ]id)?|token|password|secret|authorization)"""
    rf"""["']?\s*[:=]\s*(?:(?:bearer|basic)\s+)?{_SECRET_VALUE}"""
    rf"|--(?:api-key|token|password|secret)\s+{_SECRET_VALUE}"
    r"|\b(?:gh[pousr]_|github_pat_|glpat-|npm_|pypi-|sk[-_]|xox[baprs]-|AIza|AKIA|ASIA)[\w-]{8,}"
    r"|\beyJ[\w-]+(?:\.[\w-]+){1,2}\b"
)
_EMAIL = r"\b[\w.+%-]+@[\w.-]+\.[a-z]{2,}\b"
_BASE64_CHAR = r"[A-Za-z0-9_+/-]"
_ALPHANUMERIC = r"[A-Za-z0-9]"
# shortcut: unlabeled tokens use a conservative heuristic, add explicit patterns for new credential formats.
_OPAQUE = (
    # Keep slash-prefixed paths out and require all three character classes in one segment.
    rf"(?-i:(?<![\w+/-])(?!/)(?={_BASE64_CHAR}*(?<!{_ALPHANUMERIC})"
    rf"(?={_ALPHANUMERIC}*[A-Z])(?={_ALPHANUMERIC}*[a-z])(?={_ALPHANUMERIC}*[0-9]){_ALPHANUMERIC}{{12,}})"
    rf"{_BASE64_CHAR}{{32,}}={{0,2}}(?![\w+/-]))"
    r"|(?<![\w-])(?:[a-f0-9]{32,}|(?=[a-z0-9]*[a-z])(?=[a-z0-9]*[0-9])[a-z0-9]{32,})(?![\w-])"
)
_CONTROL = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]|[\x00-\x08\x0b-\x1f\x7f-\x9f\u202a-\u202e\u2066-\u2069]")
_VERSION = re.compile(r"\b\d+(?:\.\d+)+(?:[a-z]\d*|-[a-zA-Z0-9.]+)?\b")
_GITHUB_REPO = re.compile(r"https://github\.com/([a-zA-Z0-9-]+/[a-zA-Z0-9_.-]+)/?")


class ReportKind(StrEnum):
    """Select the issue sections and GitHub label."""

    BUG = "bug"
    FEATURE = "feature"
    QUESTION = "question"


_LABELS = {ReportKind.BUG: "bug", ReportKind.FEATURE: "enhancement", ReportKind.QUESTION: "question"}


@dataclass(frozen=True)
class IssueDraft:
    """Hold the exact text and destination to show before approval."""

    repository: str
    label: str
    title: str
    body: str

    @property
    def confirmation(self) -> str:
        """Bind an MCP confirmation to all fields of the preview."""
        fields = json.dumps([self.repository, self.label, self.title, self.body])
        return sha256(fields.encode()).hexdigest()


@dataclass(frozen=True)
class Submission:
    """Return a filed issue or a prefilled form for the owner to submit."""

    status: Literal["filed", "open_form"]
    url: str


@dataclass(frozen=True)
class _Environment:
    doctor: DoctorReport
    workspace: Workspace | None
    config: WorkspaceConfig | None

    @classmethod
    def collect(cls) -> _Environment:
        # Workspace discovery can print paths on stderr when the override disagrees.
        with redirect_stderr(StringIO()):
            doctor = DoctorService.check()
            try:
                workspace = Workspace.find()
            except (ConfigError, OSError, UnicodeError):
                return cls(doctor, None, None)
            try:
                return cls(doctor, workspace, workspace.config)
            except (ConfigError, OSError, UnicodeError):
                return cls(doctor, workspace, None)

    def format(self) -> str:
        system = platform.system()
        wsl = system == "Linux" and (
            "microsoft" in platform.release().lower() or os.environ.get("WSL_INTEROP")
            or os.environ.get("WSL_DISTRO_NAME")
        )
        lines = [
            "### Environment", "", f"- Coban: {__version__}", f"- Python: {platform.python_version()}",
            f"- OS: {system}", f"- WSL: {'yes' if wsl else 'no'}",
        ]
        profiles = ProfileService.list(self.config) if self.config else {}
        runtimes = {"claude"} | {profile.runtime for profile in profiles.values()}
        checks = [*self.doctor.ok, *self.doctor.warn, *self.doctor.fail]
        runtimes.update(check.name for check in checks if check.name in {"codex", "agy", "qwen"})
        for tool in dict.fromkeys(("tmux", "git", "uv", *sorted(runtimes))):
            version = next(
                (match[0] for check in checks if check.name == tool
                 and (check.status == "ok" or " is installed. Coban needs " in check.message)
                 and (match := _VERSION.search(check.message))),
                "unavailable",
            )
            lines.append(f"- {tool}: {version}")
        configured = ", ".join(f"{name} ({profile.runtime})" for name, profile in sorted(profiles.items()))
        lines.append(f"- Profiles: {configured or 'none'}")
        if self.config:
            defaults = ", ".join(
                f"{role}={ProfileService.default_name(self.config, role)}" for role in ("worker", "qa", "reviewer")
            )
            lines.append(f"- Default profiles: {defaults}")
        lines.extend(("", "Doctor checks"))
        for status, group in (("OK", self.doctor.ok), ("WARN", self.doctor.warn), ("FAIL", self.doctor.fail)):
            lines.append(f"- {status}: {', '.join(dict.fromkeys(check.name for check in group)) or 'none'}")
        return "\n".join(lines)

    def redactor(self) -> tuple[re.Pattern[str], dict[str, str]]:
        hostname = socket.gethostname()
        try:
            username = getpass.getuser()
        except (OSError, KeyError):
            username = None
        replacements = {
            value.casefold(): "[redacted]"
            for value in (username, hostname, hostname.split(".")[0], os.environ.get("COMPUTERNAME"))
            if value
        }
        home_path = Path.home()
        replacements[str(home_path).casefold()] = "~"
        if home := os.environ.get("USERPROFILE"):
            replacements[home.casefold()] = "~"
        if self.workspace:
            replacements[str(self.workspace.root).casefold()] = "[workspace]"
        project_urls: list[str] = []
        if self.config and self.workspace:
            for index, project in enumerate(self.config.projects, start=1):
                alias = f"project-{index}"
                if project.url:
                    project_urls.append(project.url.casefold())
                for value in (project.name, project.path, project.url):
                    if value:
                        replacements[value.casefold()] = alias
                try:
                    path = self.workspace.project_path(project)
                except (OSError, RuntimeError, ValueError):
                    continue
                replacements[str(path).casefold()] = alias
                if path.is_relative_to(home_path):
                    replacements[f"~/{path.relative_to(home_path)}".casefold()] = alias
        known = "|".join(re.escape(value) for value in sorted(replacements, key=len, reverse=True))
        # A Git SSH URL starts like an email, and an email can start with the local username.
        urls = "|".join(re.escape(url) for url in sorted(project_urls, key=len, reverse=True))
        project_pattern = rf"(?P<project_url>(?<![\w@-])(?:{urls})(?![\w@-]))|" if urls else ""
        pattern = re.compile(
            rf"{_SECRET}|{project_pattern}{_EMAIL}|(?P<known>(?<![\w-])(?:{known})(?![\w-]))|{_OPAQUE}",
            re.IGNORECASE,
        )
        return pattern, replacements


def _redact(text: str, pattern: re.Pattern[str], replacements: dict[str, str]) -> str:
    clean = _CONTROL.sub("", text.replace("\r\n", "\n").replace("\r", "\n"))
    return pattern.sub(
        lambda match: replacements.get(match[0].casefold(), "[redacted]") if match.lastgroup else "[redacted]",
        clean,
    )


def _repository() -> str:
    try:
        urls = metadata("coban").get_all("Project-URL") or []
    except PackageNotFoundError:
        urls = []
    for value in urls:
        label, _, url = value.partition(",")
        if label.strip().lower() == "repository" and (match := _GITHUB_REPO.fullmatch(url.strip())):
            return match[1]
    raise UserInputError("Coban's installed package metadata has no GitHub repository URL.")


class FeedbackService:
    """Prepare a preview and submit only after the caller confirms that preview."""

    @staticmethod
    def environment() -> str:
        """Return the redacted environment block for a manual issue."""
        environment = _Environment.collect()
        return _redact(environment.format(), *environment.redactor())

    @staticmethod
    def draft(
        kind: ReportKind, title: str, description: str,
        happened: str = "", expected: str = "", steps: str = "",
    ) -> IssueDraft:
        """Build a redacted issue from the supplied fields and the local diagnostics."""
        sections = [("Description", description)]
        if kind == ReportKind.BUG:
            sections.extend([
                ("What happened", happened), ("What was expected", expected), ("Steps to reproduce", steps),
            ])
        for heading, content in [("Title", title), *sections]:
            if not _CONTROL.sub("", content).strip():
                raise UserInputError(f"{heading} is required for this report.")
        environment = _Environment.collect()
        redactor = environment.redactor()
        parts = [f"### {heading}\n\n{_redact(content, *redactor)}" for heading, content in sections]
        parts.append(_redact(environment.format(), *redactor))
        return IssueDraft(
            _repository(), _LABELS[kind], _redact(" ".join(title.splitlines()), *redactor).strip(), "\n\n".join(parts),
        )

    @staticmethod
    def submit(draft: IssueDraft) -> Submission:
        """Create the confirmed issue through gh or return its prefilled GitHub form."""
        gh = shutil.which("gh")
        auth = probe(gh, "auth", "status", "--hostname", "github.com") if gh else None
        base = f"https://github.com/{draft.repository}/issues/"
        if gh and auth and auth.returncode == 0:
            try:
                result = subprocess.run(
                    (gh, "issue", "create", "--repo", draft.repository, "--title", draft.title,
                     "--body", draft.body, "--label", draft.label),
                    env={**os.environ, "GH_HOST": "github.com", "GH_PROMPT_DISABLED": "1"},
                    stdin=subprocess.DEVNULL, capture_output=True, text=True, errors="replace", timeout=30, check=False,
                )
            except (OSError, subprocess.TimeoutExpired) as exc:
                raise UserInputError("Could not verify issue creation. Check the repository before retrying.") from exc
            url = result.stdout.strip()
            if result.returncode or not re.fullmatch(rf"{re.escape(base)}[0-9]+", url):
                raise UserInputError("Could not verify issue creation. Check the repository before retrying.")
            return Submission("filed", url)
        query = urlencode({"title": draft.title, "body": draft.body, "labels": draft.label})
        return Submission("open_form", f"{base}new?{query}")

    @staticmethod
    def open_form(submission: Submission) -> None:
        """Open a prefilled form when a browser is available."""
        if submission.status == "open_form":
            try:
                webbrowser.open(submission.url, new=2)
            except (OSError, webbrowser.Error):
                # The caller also receives the URL for manual use.
                return
