"""Capture-only screenshot options shared by CLI, MCP and the sheep outbox."""

import re
import shlex
from urllib.parse import SplitResult, urlsplit

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from coban.core.errors import UserInputError


def local_url(url: str) -> SplitResult:
    """Accept only loopback HTTP(S) or absolute local file URLs."""
    try:
        if any(ord(char) <= 32 or ord(char) == 127 for char in url) or "\\" in url:
            raise ValueError
        parsed = urlsplit(url)
        if parsed.scheme == "http" and parsed.hostname in ("localhost", "127.0.0.1"):
            if parsed.port != 0 and "@" not in parsed.netloc:
                return parsed
        if parsed.scheme == "file" and not parsed.netloc and parsed.path.startswith("/") and not parsed.query:
            return parsed
    except ValueError:
        pass
    raise UserInputError("shot URL must use HTTP on localhost or 127.0.0.1, or an absolute file:// path")


def parse_step(step: str) -> tuple[str, ...]:
    """Decode one quoted capture interaction with its exact argument count."""
    try:
        words = shlex.split(step)
    except ValueError as exc:
        raise UserInputError("quote shot step arguments as shell words") from exc
    arity = {"click": 2, "fill": 3, "press": 2, "wait": 2}
    if not words or len(words) != arity.get(words[0]) or not words[1]:
        raise UserInputError("use click <css>, fill <css> <text>, press <key>, or wait <css|ms>")
    return tuple(words)


def milliseconds(value: str) -> int | None:
    """Read a bounded decimal wait, or leave a CSS selector to the browser."""
    if not re.fullmatch(r"[0-9]+", value):
        return None
    if len(value) > 5 or int(value) > 5000:
        raise UserInputError("shot waits must be at most 5000 milliseconds")
    return int(value)


def _validate_css(selector: str) -> None:
    if ">>" in selector:
        raise UserInputError("shot selectors must be CSS selectors")


class ShotOptions(BaseModel):
    """The only inputs accepted from a screenshot caller."""

    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    url: str = Field(max_length=4096)
    widths: list[int] = Field(default_factory=lambda: [1280], min_length=1, max_length=6)
    selector: str | None = Field(default=None, min_length=1, max_length=2048)
    wait_for: str | None = Field(default=None, min_length=1, max_length=2048)
    name: str = Field(default="shot", pattern=r"^[a-zA-Z0-9][a-zA-Z0-9_-]{0,47}$")
    steps: list[str] = Field(default_factory=list, max_length=6)

    @model_validator(mode="after")
    def validate_capture(self) -> "ShotOptions":
        """Reject invalid capture inputs before submitting or running a browser."""
        local_url(self.url)
        if not all(200 <= width <= 2560 for width in self.widths):
            raise UserInputError("shot widths must be between 200 and 2560 pixels")
        if self.selector is not None:
            _validate_css(self.selector)
        if self.wait_for is not None and milliseconds(self.wait_for) is None:
            _validate_css(self.wait_for)
        for step in self.steps:
            if len(step) > 4096:
                raise UserInputError("shot steps must be at most 4096 characters")
            words = parse_step(step)
            if words[0] in ("click", "fill") or (words[0] == "wait" and milliseconds(words[1]) is None):
                _validate_css(words[1])
        return self

    @staticmethod
    def from_args(
        url: str, widths: list[int] | None, selector: str | None, wait_for: str | None,
        name: str, steps: list[str] | None,
    ) -> "ShotOptions":
        """Build options from either frontend with user-facing validation errors."""
        try:
            return ShotOptions(
                url=url, widths=[1280] if widths is None else widths, selector=selector,
                wait_for=wait_for, name=name, steps=steps or [],
            )
        except ValidationError as exc:
            problem = exc.errors(include_input=False)[0]
            field = ".".join(map(str, problem["loc"]))
            raise UserInputError(f"Invalid shot {field}: {problem['msg']}") from exc
