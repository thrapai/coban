"""Render a bounded screenshot in an isolated Chromium context."""

from __future__ import annotations

import json
import mimetypes
import os
import shlex
import shutil
import stat
import time
from collections.abc import Callable
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import TYPE_CHECKING
from urllib.parse import unquote, urljoin, urlsplit

from coban.core.errors import UserInputError
from coban.core.outbox.files import open_directory
from coban.core.shot.models import ShotOptions, milliseconds, parse_step

if TYPE_CHECKING:
    from playwright.sync_api import Page, Route, StorageState  # ty: ignore[import-not-found]


def require_browser() -> None:
    """Report missing host setup before starting a preview."""
    try:
        import playwright.sync_api  # ty: ignore[import-not-found]  # noqa: F401
    except ImportError as exc:
        raise UserInputError(
            "Install Coban with the shot extra on the host, then run playwright install chromium."
        ) from exc
    if not shutil.which("bwrap"):
        raise UserInputError("Install bubblewrap on the Coban host to isolate screenshot browser networking.")


def capture(
    options: ShotOptions, url: str, *, root: Path | None, storage: StorageState | None,
    save: Callable[[int, bytes], None],
) -> None:
    """Visit one local origin and save a PNG per requested width."""
    require_browser()
    from playwright.sync_api import Error as BrowserError  # ty: ignore[import-not-found]
    from playwright.sync_api import sync_playwright  # ty: ignore[import-not-found]

    origin = urlsplit(url).netloc
    scheme = urlsplit(url).scheme
    deadline = time.monotonic() + 90

    def route_request(route: Route) -> None:
        request = route.request
        parsed = urlsplit(request.url)
        if (parsed.scheme, parsed.netloc) != (scheme, origin):
            route.abort()
        elif root is not None:
            _serve_file(route, root, unquote(parsed.path))
        else:
            try:
                response = route.fetch(max_redirects=0, max_retries=0, timeout=5000)
                location = response.headers.get("location")
                redirect = urlsplit(urljoin(request.url, location)) if location else parsed
                if (redirect.scheme, redirect.netloc) == (scheme, origin):
                    route.fulfill(response=response)
                else:
                    route.abort()
                response.dispose()
            except BrowserError:
                route.abort()

    with TemporaryDirectory(prefix="coban-chromium-") as directory, sync_playwright() as playwright:
        executable = playwright.chromium.executable_path
        if not Path(executable).is_file():
            raise UserInputError("Chromium is missing on the Coban host. Run playwright install chromium.")
        launcher = Path(directory) / "chromium"
        command = ["bwrap", "--unshare-net", "--die-with-parent", "--bind", "/", "/", "--", executable]
        launcher.write_text(f'#!/bin/sh\nexec {shlex.join(command)} "$@"\n')
        launcher.chmod(0o700)
        try:
            browser = playwright.chromium.launch(executable_path=str(launcher), chromium_sandbox=True, timeout=10000)
            for width in dict.fromkeys(options.widths):
                context = browser.new_context(
                    viewport={"width": width, "height": 900}, device_scale_factor=1, accept_downloads=False,
                    service_workers="block", storage_state=storage,
                )
                try:
                    context.route("**/*", route_request)
                    context.route_web_socket("**/*", lambda socket: socket.close())
                    page = context.new_page()
                    page.on("popup", lambda popup: popup.close())
                    _timeout(page, deadline)
                    response = page.goto(url, wait_until="load")
                    if response is None or response.status >= 400:
                        raise UserInputError("The local screenshot page did not return a successful response.")
                    for step in options.steps:
                        _timeout(page, deadline)
                        _interact(page, parse_step(step))
                    _timeout(page, deadline)
                    if options.wait_for is not None:
                        _wait(page, options.wait_for)
                    _timeout(page, deadline)
                    if options.selector:
                        image = page.locator("css=" + options.selector).screenshot(animations="disabled")
                    else:
                        image = page.screenshot(full_page=True, animations="disabled")
                    save(width, image)
                finally:
                    context.close()
        except BrowserError as exc:
            detail = str(exc).strip().split("\n", 1)[0]
            raise UserInputError(f"Chromium capture failed. {detail}".rstrip()) from exc


def _serve_file(route: Route, root: Path, url_path: str) -> None:
    relative = Path(url_path.lstrip("/"))
    if not relative.name or ".." in relative.parts or route.request.method != "GET":
        route.abort()
        return
    try:
        with open_directory(root / relative.parent) as directory:
            fd = os.open(relative.name, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW, dir_fd=directory)
            with os.fdopen(fd, "rb") as stream:
                info = os.fstat(stream.fileno())
                if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > 16 * 1024 * 1024:
                    route.abort()
                    return
                content = stream.read(16 * 1024 * 1024 + 1)
    except (OSError, ValueError):
        route.fulfill(status=404, body="File unavailable")
        return
    if len(content) > 16 * 1024 * 1024:
        route.abort()
        return
    content_type = mimetypes.guess_type(relative.name)[0] or "application/octet-stream"
    route.fulfill(status=200, content_type=content_type, body=content)


def _timeout(page: Page, deadline: float) -> None:
    remaining = int((deadline - time.monotonic()) * 1000)
    if remaining <= 0:
        raise UserInputError("Screenshot capture exceeded 90 seconds.")
    page.set_default_timeout(min(5000, remaining))


def _wait(page: Page, target: str) -> None:
    duration = milliseconds(target)
    if duration is None:
        page.locator("css=" + target).wait_for()
    else:
        page.wait_for_timeout(duration)


def _interact(page: Page, step: tuple[str, ...]) -> None:
    action, target, *arguments = step
    match action:
        case "click":
            page.locator("css=" + target).click()
        case "fill":
            page.locator("css=" + target).fill(arguments[0])
        case "press":
            page.keyboard.press(target)
        case "wait":
            _wait(page, target)


def storage_state(path: Path, origin: str) -> StorageState:
    """Load owner-only state and rebase its single preview origin to the allocated port."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(stream.fileno())
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                    or info.st_mode & 0o077 or info.st_size > 4 * 1024 * 1024):
                raise ValueError
            data = json.load(stream)
        hostname = urlsplit(origin).hostname
        origins = [entry for entry in data["origins"] if urlsplit(entry["origin"]).hostname == hostname]
        if len(origins) > 1:
            origins = [entry for entry in origins if entry["origin"] == origin]
            if not origins:
                raise ValueError
        return {
            "cookies": [cookie for cookie in data["cookies"] if cookie["domain"] == hostname],
            "origins": [{**entry, "origin": origin} for entry in origins],
        }
    except (OSError, ValueError, TypeError, KeyError) as exc:
        raise UserInputError(
            "Cannot load preview.storage_state. Use an owner-only Playwright state for one preview."
        ) from exc
