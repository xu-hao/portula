"""Which agent process a portula command runs under, read from Linux ``/proc``."""

from collections.abc import Sequence
import os
from pathlib import Path
from typing import Literal

from .validation import HOSTS

# launched: the host that `portula coord` runs in the coordinator pane (hooks and tools included).
# nested: another agent session that the coordinator started, however it got there.
# outside: no coordinator pane of this baton is above this process.
# unknown: the processes above cannot be read, or a sandbox hides them.
Origin = Literal["launched", "nested", "outside", "unknown"]

_PROC = Path("/proc")
# The kernel's fixed name for the PID namespace that contains every other one.
_INITIAL_PID_NAMESPACE = "pid:[4026531836]"


def process_argv(pid: int) -> list[str]:
    """Return the command line of *pid*, or an empty list if it cannot be read."""
    try:
        raw = (_PROC / str(pid) / "cmdline").read_bytes()
    except OSError:
        return []
    return [os.fsdecode(part) for part in raw.rstrip(b"\0").split(b"\0")] if raw else []


def _read_proc_stat(pid: int) -> tuple[str, int] | None:
    """Return ``(state, ppid)`` from ``/proc/<pid>/stat``, or ``None`` if missing or invalid."""
    try:
        raw = (_PROC / str(pid) / "stat").read_bytes()
    except OSError:
        return None
    head, sep, tail = raw.rpartition(b")")
    if sep != b")" or b"(" not in head:
        return None
    try:
        stat_pid = int(head.partition(b"(")[0].strip())
        fields = tail.split()
        state_raw = fields[0]
        ppid = int(fields[1])
    except (ValueError, IndexError):
        return None
    if stat_pid < 1 or ppid < 0 or len(state_raw) != 1 or not state_raw.isalpha():
        return None
    return state_raw.decode("ascii"), ppid


def is_pid_alive(pid: int) -> bool:
    """Return whether *pid* has a readable ``/proc/<pid>/stat`` entry in a live process state."""
    if isinstance(pid, bool) or not isinstance(pid, int) or pid < 1:
        return False
    parsed = _read_proc_stat(pid)
    if parsed is None:
        return False
    state, _ppid = parsed
    return state not in ("Z", "X", "x")


def ancestor_pids(start_pid: int | None = None, *, max_depth: int = 64) -> list[int]:
    """Walk ``/proc/<pid>/stat`` upward from *start_pid* (default ``os.getppid()``).

    Stops cleanly on ``pid <= 1``, a parent cycle, a missing or unreadable ``/proc`` entry, or
    *max_depth*.
    """
    if isinstance(max_depth, bool) or not isinstance(max_depth, int) or max_depth <= 0:
        return []
    pid = os.getppid() if start_pid is None else start_pid
    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 1:
        return []
    ancestors: list[int] = []
    seen: set[int] = set()
    while pid > 1 and pid not in seen and len(ancestors) < max_depth:
        parsed = _read_proc_stat(pid)
        if parsed is None:
            break
        _state, ppid = parsed
        seen.add(pid)
        ancestors.append(pid)
        pid = ppid
    return ancestors


def _parent_and_group(pid: int) -> tuple[int, int]:
    """Return the parent and the process group of *pid*, or zeros if they cannot be read."""
    try:
        # The command name before the last ")" may itself contain spaces and parentheses.
        fields = (_PROC / str(pid) / "stat").read_bytes().rpartition(b")")[2].split()
        return int(fields[1]), int(fields[2])
    except (OSError, ValueError, IndexError):
        return 0, 0


def runs_baton(argv: Sequence[str], name: str) -> bool:
    """Whether *argv* is the loop that holds *name*'s tmux pane, of this release or an earlier one."""
    if "_coord-run" not in argv:
        return False
    options = argv[argv.index("_coord-run") + 1 :]
    # A pane that 0.1.0 or 0.2.0 started names it with --workstream, and may still run.
    return any(
        flag in ("--name", "--workstream") and value == name for flag, value in zip(options, options[1:])
    )


def _is_host(argv: Sequence[str], *, script: bool) -> bool:
    """Whether *argv* runs a host; with *script*, also as ``<interpreter> /path/to/<host>``."""
    return any(os.path.basename(arg) in HOSTS for arg in argv[: 2 if script else 1])


def _sees_every_process(name: str) -> bool:
    """Whether a chain that ends at PID 1 is the whole chain, and not the inside of a sandbox.

    In a container, PID 1 is not the system's, but a sandbox within it would hide the pane as well.
    """
    try:
        if os.readlink(_PROC / "self/ns/pid") == _INITIAL_PID_NAMESPACE:
            return True
        pids = [int(name) for name in os.listdir(_PROC) if name.isdecimal()]
    except OSError:
        return False
    return any(runs_baton(process_argv(pid), name) for pid in pids)


def launch_origin(name: str) -> Origin:
    """Tell the coordinator that `portula coord` launched from any session below it.

    An environment and a first-come session ID cannot: children inherit the one and may be first
    with the other, and ``/clear`` or ``/new`` changes the coordinator's own ID. The environment may
    even be another terminal's: Codex's shared background server keeps that of whoever started it.
    """
    above: list[tuple[list[str], int]] = []
    pid = os.getppid()
    while pid != 1:
        argv = process_argv(pid)
        if not argv:
            return "unknown"
        if runs_baton(argv, name):
            break
        parent, group = _parent_and_group(pid)
        above.append((argv, group))
        pid = parent
    else:
        return "outside" if _sees_every_process(name) else "unknown"
    above.reverse()
    if not above:
        return "outside"
    # A host may be installed as a script that runs the real program as its child. That child must
    # stay in the terminal's foreground group, unlike what a host starts through its tools.
    host = 0
    while host + 1 < len(above):
        (argv, group), (child_argv, child_group) = above[host : host + 2]
        if _is_host(argv, script=False) or not _is_host(child_argv, script=True) or child_group != group:
            break
        host += 1
    return "nested" if any(_is_host(argv, script=True) for argv, _ in above[host + 1 :]) else "launched"


__all__ = ["Origin", "ancestor_pids", "is_pid_alive", "launch_origin", "process_argv", "runs_baton"]
