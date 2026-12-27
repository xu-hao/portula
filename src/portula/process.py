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


__all__ = ["Origin", "launch_origin", "process_argv", "runs_baton"]
