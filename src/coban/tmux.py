"""tmux helpers. Set COBAN_TMUX_SOCKET to use a private tmux server (tests do)."""

from __future__ import annotations

import hashlib
import os
import re
import shlex
import signal
import subprocess
import sys
import time
from pathlib import Path


class TmuxError(Exception):
    """Report a failed tmux command when its caller requires success."""


def _base() -> list[str]:
    sock = os.environ.get("COBAN_TMUX_SOCKET")
    return ["tmux", "-L", sock] if sock else ["tmux"]


def tmux(*args: str, check: bool = True, input: str | None = None) -> str:
    """Run a command on the configured tmux server and return its output."""
    p = subprocess.run([*_base(), *args], capture_output=True, text=True, input=input)
    if check and p.returncode != 0:
        raise TmuxError(f"tmux {' '.join(args)}: {p.stderr.strip()}")
    return p.stdout.rstrip("\n")


def has_session(session: str) -> bool:
    """Check whether the exact session exists on the configured server."""
    return subprocess.run([*_base(), "has-session", "-t", f"={session}"],
                          capture_output=True).returncode == 0


def ensure_session(session: str, cwd: Path) -> None:
    """Create a wide pasture session if it does not already exist."""
    if not has_session(session):
        tmux("new-session", "-d", "-x", "240", "-s", session, "-n", "pasture", "-c", str(cwd))


def target(session: str, window: str) -> str:
    """Build an exact tmux session and window target."""
    return f"={session}:={window}"


def window_exists(tgt: str) -> bool:
    """Check whether a target has any panes."""
    return subprocess.run([*_base(), "list-panes", "-t", tgt],
                          capture_output=True).returncode == 0


def new_window(session: str, name: str, cwd: Path, command: str, log: Path | None = None) -> str:
    """Start `command` in a new detached window. The pane stays after exit so we can
    see how a sheep ended."""
    tgt = target(session, name)
    if window_exists(tgt):
        kill_window(tgt)
    tmux("new-window", "-d", "-t", f"={session}:", "-n", name, "-c", str(cwd), command)
    tmux("set-option", "-w", "-t", tgt, "remain-on-exit", "on", check=False)
    if log:
        log.parent.mkdir(parents=True, exist_ok=True)
        tmux("pipe-pane", "-o", "-t", tgt, f"cat >> '{log}'", check=False)
    return tgt


def is_alive(tgt: str) -> bool:
    """Check whether the target has a running first pane."""
    out = subprocess.run([*_base(), "list-panes", "-t", tgt, "-F", "#{pane_dead}"],
                         capture_output=True, text=True)
    return out.returncode == 0 and out.stdout.strip().startswith("0")


def has_live_pane(tgt: str, title: str) -> bool:
    """Find a running pane by its title within a window."""
    panes = tmux("list-panes", "-t", tgt, "-F", "#{pane_title}\t#{pane_dead}", check=False)
    return f"{title}\t0" in panes.splitlines()


def kill_window(tgt: str) -> None:
    """Terminate and wait for every pane's process tree before closing its window."""
    panes = tmux("list-panes", "-t", tgt, "-F", "#{pane_pid}\t#{pane_dead}", check=False)
    processes: dict[int, str] = {}
    for line in panes.splitlines():
        pid, dead = line.split("\t")
        if dead == "0":
            _collect_tree(int(pid), processes)
    for sig in (signal.SIGTERM, signal.SIGKILL):
        for pid, started in reversed(processes.items()):
            _signal_process(pid, started, sig)
            _signal_process(pid, started, signal.SIGCONT)
        deadline = time.monotonic() + 2
        while any(_process_alive(pid, started) for pid, started in processes.items()):
            if time.monotonic() >= deadline:
                break
            time.sleep(0.05)
        else:
            break
    else:
        raise TmuxError(f"Processes in {tgt} survived termination; worktree cleanup is unsafe")
    tmux("kill-window", "-t", tgt, check=False)


def _process_stat(pid: int) -> tuple[str, str]:
    try:
        fields = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()
        return fields[0], fields[19]
    except (FileNotFoundError, ProcessLookupError):
        return "", ""


def _process_alive(pid: int, started: str) -> bool:
    state, observed_start = _process_stat(pid)
    return state not in ("", "Z", "X") and observed_start == started


def _signal_process(pid: int, started: str, sig: signal.Signals) -> None:
    # A PID can be reused while we wait; never signal its replacement.
    if _process_stat(pid)[1] == started:
        try:
            os.kill(pid, sig)
        except ProcessLookupError:
            pass


def _collect_tree(pid: int, processes: dict[int, str]) -> None:
    state, started = _process_stat(pid)
    if state in ("", "Z", "X") or pid in processes:
        return
    processes[pid] = started
    for thread in Path(f"/proc/{pid}/task").glob("*"):
        try:
            children = (thread / "children").read_text().split()
        except (FileNotFoundError, ProcessLookupError):
            continue
        for child in children:
            _collect_tree(int(child), processes)


def kill_window_later(tgt: str, seconds: float = 3) -> None:
    """Kill a window from inside itself without cutting off the caller."""
    command = shlex.join(["env", f"COBAN_TMUX_SOCKET={os.environ.get('COBAN_TMUX_SOCKET', '')}",
                          sys.executable, "-c", "import sys; from coban.tmux import kill_window; "
                          "kill_window(sys.argv[1])", tgt])
    tmux("run-shell", "-b", f"sleep {seconds}; {command}", check=False)


def paste(tgt: str, text: str, enter: bool = True) -> None:
    """Paste literal text through a private buffer and optionally submit it."""
    buf = f"coban-{os.getpid()}-{time.monotonic_ns()}"
    tmux("load-buffer", "-b", buf, "-", input=text)
    tmux("paste-buffer", "-d", "-p", "-b", buf, "-t", tgt)
    if enter:
        time.sleep(0.3)
        tmux("send-keys", "-t", tgt, "Enter")


def send_keys(tgt: str, *keys: str) -> None:
    """Send tmux key names to the target pane."""
    tmux("send-keys", "-t", tgt, *keys)


def capture(tgt: str, lines: int = 60) -> str:
    """Read joined pane output, tolerating a missing target."""
    return tmux("capture-pane", "-p", "-J", "-t", tgt, "-S", f"-{lines}", check=False)


def prompt_has_text(screen: str) -> bool:
    """Read Claude's last input box, treating an unrecognized screen as occupied."""
    return prompt_text(screen) != ""


def prompt_text(screen: str) -> str | None:
    """Read Claude's composer, including the titled border in an attached session."""
    boxes = re.split(r"(?m)^[ \t]*[─━-]{3,}(?:[ \t]+[^\n]+?[ \t]+[─━-]+)?[ \t]*$", screen)
    for box in reversed(boxes):
        text = box.lstrip()
        if text.startswith(("❯", ">")):
            return text[1:].strip()
    return None


def owner_is_typing(tgt: str, quiet: int) -> bool:
    """Protect attached clients' drafts and recent input before delivering a bark."""
    # shortcut: tmux checks are snapshots; hook-only delivery would close the remaining race.
    try:
        clients = tmux("list-clients", "-t", tgt.split(":")[0], "-F", "#{client_activity}")
        if not clients.strip():
            return False
        activity = max(float(line) for line in clients.splitlines())
        screen = capture(tgt)
        if not screen:
            return False
        return prompt_has_text(screen) or time.time() - activity < quiet
    except (TmuxError, ValueError):
        return False


def screen_hash(tgt: str) -> str:
    """Fingerprint recent pane output to detect activity."""
    return hashlib.sha1(capture(tgt, 40).encode(), usedforsecurity=False).hexdigest()[:12]


def attach(tgt: str) -> None:
    """Switch the current client to `tgt`, or attach until it detaches."""
    session = tgt.split(":")[0]
    if os.environ.get("TMUX") and not os.environ.get("COBAN_TMUX_SOCKET"):
        tmux("switch-client", "-t", tgt)
        return
    tmux("select-window", "-t", tgt, check=False)
    result = subprocess.run([*_base(), "attach-session", "-t", session])
    if result.returncode:
        raise SystemExit(result.returncode)


def panel_width(window_columns: int) -> int:
    """Compute a bounded sidebar width: 25% of the window, 36–50 cols, never over half."""
    width = max(36, min(50, window_columns * 25 // 100))
    return min(width, max(1, window_columns // 2))


def open_sidebar_pane(tgt: str, cwd: Path, command: str, title: str = "flock") -> str:
    """Open the sidebar in a detached right-hand split and hide the tmux status bar."""
    raw_cols = tmux("display-message", "-p", "-t", tgt, "#{window_width}")
    try:
        cols = int(raw_cols.strip())
    except ValueError:
        cols = 160
    width = panel_width(cols)
    pane = tmux(
        "split-window", "-h", "-d", "-P", "-F", "#{pane_id}",
        "-l", str(width), "-c", str(cwd), "-t", tgt, command,
    )
    tmux("select-pane", "-t", pane, "-T", title, check=False)
    tmux("set-option", "-t", pane, "status", "off", check=False)
    return pane


def fit_sidebar_pane(pane_id: str | None = None) -> None:
    """Resize the running sidebar tmux pane back to its bounded width when tmux changes it."""
    pane = pane_id or os.environ.get("TMUX_PANE")
    if not pane:
        return
    output = tmux("display-message", "-p", "-t", pane, "#{window_width} #{pane_width}", check=False)
    parts = output.split()
    if len(parts) != 2:
        return
    try:
        cols, current = int(parts[0]), int(parts[1])
    except ValueError:
        return
    desired = panel_width(cols)
    if current != desired:
        tmux("resize-pane", "-t", pane, "-x", str(desired), check=False)
