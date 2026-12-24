"""Start and reuse a configured preview in a private host-side sandbox."""

import fcntl
import os
import select
import shutil
import signal
import socket
import stat
import subprocess
import time
from collections.abc import Generator
from contextlib import ExitStack, contextmanager, suppress
from http.client import HTTPConnection, HTTPException
from pathlib import Path
from socketserver import BaseRequestHandler, ThreadingTCPServer
from tempfile import TemporaryDirectory
from threading import Thread
from urllib.parse import urlsplit

from coban.config import PreviewDef
from coban.core.errors import UserInputError
from coban.locks import file_lock

# Unix socket paths have a 108-byte limit, so use a short private directory.
_TEMP_ROOT = "/tmp"  # nosec B108


def _stop(process: subprocess.Popen[bytes]) -> None:
    if process.poll() is not None:
        return
    with suppress(ProcessLookupError):
        os.killpg(process.pid, signal.SIGTERM)
    try:
        process.wait(timeout=2)
    except subprocess.TimeoutExpired:
        with suppress(ProcessLookupError):
            os.killpg(process.pid, signal.SIGKILL)
        process.wait()


def _start(processes: ExitStack, args: list[str], log: Path) -> subprocess.Popen[bytes]:
    try:
        fd = os.open(log, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
    except OSError as exc:
        raise UserInputError(f"Cannot open the project preview log at {log}.") from exc
    with os.fdopen(fd, "wb") as output:
        process = subprocess.Popen(
            args, stdin=subprocess.DEVNULL, stdout=output, stderr=subprocess.STDOUT, start_new_session=True,
        )
    processes.callback(_stop, process)
    return process


def _preview_error(reason: str, log: Path) -> UserInputError:
    message = f"{reason} See {log} for build and server output."
    try:
        fd = os.open(log, os.O_RDONLY | os.O_NOFOLLOW)
        with os.fdopen(fd, "rb") as output:
            size = output.seek(0, os.SEEK_END)
            output.seek(max(0, size - 4096))
            lines = output.read(4096).decode("utf-8", errors="replace").splitlines()[-20:]
    except OSError:
        return UserInputError(message)
    tail = "\n".join("".join(char for char in line if char.isprintable() or char == "\t") for line in lines)
    if tail.strip():
        message += f"\n\nRecent preview output\n{tail}"
    return UserInputError(message)


def _relay_connection(endpoint: Path, client: socket.socket) -> None:
    with suppress(OSError), socket.socket(socket.AF_UNIX) as upstream:
        # Pin the socket inode so a preview cannot replace it with a link to a host socket.
        fd = os.open(endpoint, os.O_PATH | os.O_NOFOLLOW)
        try:
            if not stat.S_ISSOCK(os.fstat(fd).st_mode):
                return
            upstream.settimeout(10)
            upstream.connect(f"/proc/self/fd/{fd}")
        finally:
            os.close(fd)
        client.settimeout(10)
        peers = {client: upstream, upstream: client}
        while peers:
            readable, _, _ = select.select(list(peers), [], [], 10)
            if not readable:
                return
            for source in readable:
                chunk = source.recv(65536)
                if chunk:
                    peers[source].sendall(chunk)
                else:
                    peers.pop(source).shutdown(socket.SHUT_WR)


@contextmanager
def _relay(endpoint: Path) -> Generator[int]:
    class RelayHandler(BaseRequestHandler):
        def handle(self) -> None:
            _relay_connection(endpoint, self.request)

    with ThreadingTCPServer(("127.0.0.1", 0), RelayHandler) as relay:
        relay.daemon_threads = True
        server = Thread(target=relay.serve_forever, kwargs={"poll_interval": 0.1}, daemon=True)
        server.start()
        try:
            yield relay.server_address[1]
        finally:
            relay.shutdown()
            server.join()


def _launch_preview(processes: ExitStack, worktree: Path, preview: PreviewDef, log: Path) -> int:
    ready = urlsplit(preview.ready)
    if (not preview.ready.startswith("/") or preview.ready.startswith("//") or ready.fragment
            or any(ord(char) <= 32 or ord(char) == 127 for char in preview.ready)):
        raise UserInputError("preview.ready must be a local path such as / or /health")
    bwrap = shutil.which("bwrap")
    socat = shutil.which("socat")
    if not bwrap or not socat:
        raise UserInputError("Install bubblewrap and socat on the Coban host to start project previews.")
    bridge = Path(processes.enter_context(TemporaryDirectory(prefix="coban-shot-", dir=_TEMP_ROOT)))
    endpoint = bridge / "preview.sock"
    port = processes.enter_context(_relay(endpoint))
    runtimes = Path.home() / ".local/share/mise/installs"
    path = "/usr/local/bin:/usr/bin:/bin"
    mounts = ["--ro-bind", "/usr", "/usr"]
    for directory in ("/bin", "/lib", "/lib64", "/sbin"):
        if Path(directory).exists():
            mounts.extend(("--ro-bind", directory, directory))
    for file in ("/etc/hosts", "/etc/passwd", "/etc/group", "/etc/nsswitch.conf"):
        mounts.extend(("--ro-bind-try", file, file))
    if runtimes.is_dir():
        mounts.extend(("--ro-bind", str(runtimes), str(runtimes)))
        path = ":".join([*(entry for entry in os.get_exec_path() if Path(entry).is_relative_to(runtimes)), path])
    env = {"PATH": path, "HOME": _TEMP_ROOT, **preview.env, "PORT": str(port), "HOST": "127.0.0.1"}
    settings = [arg for key, value in env.items() for arg in ("--setenv", key, value)]
    app = _start(processes, [
        bwrap, "--unshare-all", "--die-with-parent", "--clearenv", *settings, *mounts,
        "--dev", "/dev", "--proc", "/proc",
        "--tmpfs", _TEMP_ROOT, "--bind", str(worktree), str(worktree), "--bind", str(bridge), str(bridge),
        "--chdir", str(worktree), "--", "/bin/bash", "-c",
        '"$1" "UNIX-LISTEN:$2,fork" "TCP4:127.0.0.1:$PORT" & exec /bin/bash -c "$3"',
        "coban-preview", socat, str(endpoint), preview.command,
    ], log)
    deadline = time.monotonic() + 90
    while time.monotonic() < deadline:
        if app.poll() is not None:
            raise _preview_error("Project preview exited.", log)
        connection = HTTPConnection("127.0.0.1", port, timeout=1)
        try:
            connection.request("GET", preview.ready)
            if 200 <= connection.getresponse().status < 400:
                return port
        except (OSError, HTTPException):
            pass
        finally:
            connection.close()
        time.sleep(0.2)
    raise _preview_error("Project preview did not become ready in 90 seconds.", log)


@contextmanager
def running_preview(state_dir: Path, task_id: int, worktree: Path, preview: PreviewDef) -> Generator[int]:
    """Share an active preview for the worktree and stop it after the last capture."""
    guard = state_dir / f"preview-{task_id}.lock"
    with (state_dir / f"preview-{task_id}.lease").open("a+") as lease, ExitStack() as processes:
        with file_lock(guard):
            try:
                fcntl.flock(lease, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                owner = False
                fcntl.flock(lease, fcntl.LOCK_SH)
                lease.seek(0)
                port = int(lease.read())
            else:
                owner = True
                port = _launch_preview(processes, worktree, preview, state_dir / f"preview-{task_id}.log")
                lease.seek(0)
                lease.truncate()
                lease.write(str(port))
                lease.flush()
                fcntl.flock(lease, fcntl.LOCK_SH)
        try:
            yield port
        finally:
            if owner:
                # The process that started the server owns cleanup after the last borrower.
                while True:
                    with file_lock(guard):
                        try:
                            fcntl.flock(lease, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        except BlockingIOError:
                            fcntl.flock(lease, fcntl.LOCK_SH)
                        else:
                            processes.close()
                            break
                    time.sleep(0.1)
