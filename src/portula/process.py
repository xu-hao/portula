"""Which agent process a portula command runs under, read from Linux ``/proc``."""

from collections.abc import Sequence
import os
from pathlib import Path
from typing import Literal

from .validation import HOSTS

# launched: the host that `portula coord` runs in the coordinator pane (hooks and tools included).
# nested: another agent session that the coordinator started, however it got there.
# unknown: no coordinator pane of this workstream is above this process.
Origin = Literal["launched", "nested", "unknown"]


def process_argv(pid: int) -> list[str]:
    """Return the command line of *pid*, or an empty list if it cannot be read."""
    try:
        raw = Path(f"/proc/{pid}/cmdline").read_bytes()
    except OSError:
        return []
    return [os.fsdecode(part) for part in raw.rstrip(b"\0").split(b"\0")] if raw else []


def _parent_and_group(pid: int) -> tuple[int, int]:
    """Return the parent and the process group of *pid*, or zeros if they cannot be read."""
    try:
        # The command name before the last ")" may itself contain spaces and parentheses.
        fields = Path(f"/proc/{pid}/stat").read_bytes().rpartition(b")")[2].split()
        return int(fields[1]), int(fields[2])
    except (OSError, ValueError, IndexError):
        return 0, 0


def runs_workstream(argv: Sequence[str], workstream: str) -> bool:
    """Whether *argv* is the loop that holds *workstream*'s tmux pane, of this release or 0.1.0."""
    if "_coord-run" not in argv:
        return False
    options = argv[argv.index("_coord-run") + 1 :]
    return ("--workstream", workstream) in zip(options, options[1:])


def _is_host(argv: Sequence[str], *, script: bool) -> bool:
    """Whether *argv* runs a host; with *script*, also as ``<interpreter> /path/to/<host>``."""
    return any(os.path.basename(arg) in HOSTS for arg in argv[: 2 if script else 1])


def launch_origin(workstream: str) -> Origin:
    """Tell the coordinator that `portula coord` launched from any session below it.

    An environment and a first-come session ID cannot: children inherit the one and may be first
    with the other, and ``/clear`` or ``/new`` changes the coordinator's own ID.
    """
    above: list[tuple[list[str], int]] = []
    pid = os.getppid()
    while pid > 1:
        argv = process_argv(pid)
        if runs_workstream(argv, workstream):
            break
        parent, group = _parent_and_group(pid)
        above.append((argv, group))
        pid = parent
    else:
        return "unknown"
    above.reverse()
    if not above:
        return "unknown"
    # A host may be installed as a script that runs the real program as its child. That child must
    # stay in the terminal's foreground group, unlike what a host starts through its tools.
    host = 0
    while host + 1 < len(above):
        (argv, group), (child_argv, child_group) = above[host : host + 2]
        if _is_host(argv, script=False) or not _is_host(child_argv, script=True) or child_group != group:
            break
        host += 1
    return "nested" if any(_is_host(argv, script=True) for argv, _ in above[host + 1 :]) else "launched"


__all__ = ["Origin", "launch_origin", "process_argv", "runs_workstream"]
