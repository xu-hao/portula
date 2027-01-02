"""An interactive, read-only terminal view of the org chart, the batons, and the projects."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Mapping, Sequence
from datetime import datetime, timezone
import math
from pathlib import Path
import re
import shlex
import sys
import threading
from typing import TextIO

from . import frame, process
from .mux import select_mux_backend
from .org import (
    MOBILE_ROLE_SHORT,
    _format_step_seconds,
    _parse_stored_timestamp,
    build_org_view,
    build_project_view,
    format_age,
    render_org_mermaid,
    render_org_mobile,
)
from .store import BatonSnapshot, BatonStore
from .validation import HOSTS, ORG_OUTCOMES, ROLES, PortulaError, parse_iso_datetime, utc_now

try:
    from rich.text import Text
    from textual.app import App, ComposeResult
    from textual.binding import Binding
    from textual.containers import Vertical, VerticalScroll
    from textual.events import Resize
    from textual.screen import ModalScreen
    from textual.widgets import DataTable, Footer, Input, Label, OptionList, Static
    from textual.widgets.option_list import Option
except ImportError:  # pragma: no cover - the package declares Textual; the CLI guard is tested
    App = None


_MISSING = (
    "the org TUI needs Textual — install portula\n"
    "(the scriptable view is: portula org)"
)

_NONE = "—"
_COMPACT_TABLE_WIDTH = 80
# The column of each table that takes the width the others leave over: LABEL, and FOLDER.
_ORG_ROLE_COL = 2
_ORG_NODE_COL = 6
_ORG_FLEXIBLE = 7
_BATON_FLEXIBLE = 7
_DETAIL_LINES = 8
_PROJECT_NODE_COL = 1
_PROJECT_FINISHED_COL = 2
_PROJECT_FLEXIBLE = 4
_PROJECT_ROLE_COL = 5
# The nodes directly under a root of the org chart, which are the top-level projects, start collapsed.
_COLLAPSED_DEPTH = 1
_VIEWS = ("org", "batons", "projects")
_NO_PROJECT = "(no project)"

_UUID_RE = re.compile(
    r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
)
_LONG_HEX_RE = re.compile(r"(?<![0-9a-fA-F])[0-9a-fA-F]{16,}(?![0-9a-fA-F])")

# Label, width in an 80-column terminal, and whether the column holds right-aligned amounts.
# With one cell of padding on each side of every column, each table is 80 cells wide.
_ORG_COLUMNS = (
    ("STATE", 7, False),
    ("PROJECT", 11, False),
    ("ROLE", 4, False),
    ("HOST", 4, False),
    ("BATON", 5, False),
    ("GEN", 3, True),
    ("NODE", 13, False),
    ("LABEL", 12, False),
    ("AGE", 3, False),
)
_BATON_COLUMNS = (
    ("STATE", 8, False),
    ("BATON", 8, False),
    ("ROLE", 9, False),
    ("PARENT", 6, False),
    ("HOST", 5, False),
    ("GEN", 3, True),
    ("TMUX", 5, False),
    ("FOLDER", 8, False),
    ("SWAPS", 5, True),
    ("AGE", 3, False),
)
# FINISHED holds a date and time, or only the date where it is narrower.
_PROJECT_COLUMNS = (
    ("STATE", 10, False),
    ("PROJECT / NODE", 18, False),
    ("FINISHED", 16, False),
    ("TOOK", 4, False),
    ("LABEL", 16, False),
    ("ROLE", 4, False),
)
# Spare width goes to these columns in turn, each up to the given width; LABEL or FOLDER
# takes whatever is left.
_ORG_GROWTH = (
    (3, 5),
    (1, 16),
    (6, 19),
    (7, 21),
    (2, 8),
    (3, 6),
    (0, 8),
    (2, 11),
    (6, 23),
    (7, 28),
    (1, 20),
    (2, 15),
    (8, 4),
    (4, 10),
    (6, 27),
    (7, 40),
    (2, 22),
    (4, 14),
    (6, 32),
)
_BATON_GROWTH = (
    (4, 6), (9, 4), (6, 6), (2, 15), (0, 14), (1, 16), (3, 12), (7, 30), (2, 22), (1, 24), (3, 16),
)
_PROJECT_GROWTH = ((1, 24), (4, 28), (5, 11), (1, 30), (4, 44), (5, 22), (1, 36))
# Below 80 columns (e.g. a right-hand split pane), shrink these columns in turn to these floors
# so core columns (STATE..NODE) remain visible and unclipped.
_ORG_SHRINK = (
    (7, 6),
    (1, 7),
    (6, 10),
    (4, 4),
    (0, 6),
)
_BATON_SHRINK = (
    (7, 5),
    (2, 6),
    (0, 6),
    (1, 6),
    (3, 5),
)
_PROJECT_SHRINK = ((2, 10), (4, 7), (1, 14))
_FULL_ROLE_WIDTH = max(map(len, ROLES))

_STATE_STYLES = {
    "active": "bold green",
    "waiting": "bold yellow",
    "pending_launch": "bold yellow",
    "done": "cyan",
    "failed": "bold red",
    "damaged": "bold red",
    "completed": "bold green",
    "stopped": "cyan",
    "paused": "bold yellow",
    "restarted": "bold yellow",
    "no outcome": "bold yellow",
    "released": "#777777",
}
_TMUX_STYLES = {"alive": "green", "dead": "bold red"}


def _mux_line(snapshot: Mapping[str, object], row: Mapping[str, object]) -> str:
    """One detail line: the baton's session state, where its sessions live, and its session name."""
    backend = select_mux_backend()
    session = backend.session_label(Path(str(snapshot["state_root"])), str(row["name"]))
    return f"{backend.name} {row['tmux']} · socket {snapshot['tmux_socket']} · session {session}"


def _baton_columns() -> tuple[tuple[str, int, bool], ...]:
    """The baton table's columns, with the session column named after the platform's multiplexer."""
    name = select_mux_backend().name
    if name == "tmux":
        return _BATON_COLUMNS
    return tuple((name.upper(), len(name), numeric) if label == "TMUX" else (label, width, numeric)
                 for label, width, numeric in _BATON_COLUMNS)


def _column_widths(
    columns: Sequence[tuple[str, int, bool]],
    growth: Sequence[tuple[int, int]],
    viewport_width: int,
    flexible_column: int,
    shrink: Sequence[tuple[int, int]] = (),
) -> list[int]:
    """Every column's width: above 80 columns each grows in turn; below 80 each shrinks to its floor."""
    widths = [compact for _label, compact, _numeric in columns]
    if viewport_width < _COMPACT_TABLE_WIDTH:
        deficit = _COMPACT_TABLE_WIDTH - viewport_width
        for index, floor in shrink:
            step = min(deficit, max(0, widths[index] - floor))
            widths[index] -= step
            deficit -= step
            if deficit <= 0:
                break
        return widths
    extra = max(0, viewport_width - _COMPACT_TABLE_WIDTH)
    for index, cap in growth:
        step = min(extra, max(0, cap - widths[index]))
        widths[index] += step
        extra -= step
    widths[flexible_column] += extra
    return widths


async def _off_loop(operation: Callable[[], object]) -> object:
    """Run store and tmux reads without owning the event loop's default executor."""
    loop = asyncio.get_running_loop()
    future: asyncio.Future[object] = loop.create_future()

    def deliver(value: object = None, error: BaseException | None = None) -> None:
        if future.done():
            return
        if error is None:
            future.set_result(value)
        else:
            future.set_exception(error)

    def invoke() -> None:
        try:
            value = operation()
        except BaseException as exc:
            outcome: tuple[object, BaseException | None] = (None, exc)
        else:
            outcome = (value, None)
        try:
            loop.call_soon_threadsafe(deliver, *outcome)
        except RuntimeError:  # the view closed while the read ran
            pass

    threading.Thread(target=invoke, name="portula-tui-io", daemon=True).start()
    return await future


def read_snapshot(
    store: BatonStore, *, env: Mapping[str, str], now: str | None = None
) -> dict[str, object]:
    """Read the store, ledger events, PID liveness, and mux sessions once, creating nothing.

    The session states keep their ``tmux`` key whichever multiplexer the platform uses; a state
    that cannot be known, as when the multiplexer is not installed, reads ``—``.
    """
    backend = select_mux_backend()
    snap, events = store.read_snapshot_with_events()
    open_batons = [
        str(baton["name"])
        for baton in snap.coordinator_batons
        if baton["status"] != "released"
    ]
    tmux = (
        {
            name: "—" if probe.state == "unknown" else probe.state
            for name, probe in backend.list_states(
                store.roots.state_root, open_batons, env=env
            ).items()
        }
        if open_batons
        else {}
    )
    violation_fibers = {
        str(event["fiber_id"])
        for event in events
        if event.get("conformance") == "violation" and event.get("fiber_id") is not None
    }
    dead_pids = {
        str(node["node_id"])
        for node in snap.org_nodes
        if node.get("status") in ("active", "waiting")
        and type(node.get("pid")) is int
        and int(node["pid"]) >= 1
        and not process.is_pid_alive(int(node["pid"]))
    }
    return {
        "captured_at": utc_now(now),
        "state_root": str(store.roots.state_root),
        "mux_backend": backend.name,
        "tmux_socket": backend.socket_label(store.roots.state_root),
        "store": snap,
        "tmux": tmux,
        "ledger_events": events,
        "violation_fibers": violation_fibers,
        "dead_pids": dead_pids,
    }


def _single_line(value: object) -> str:
    return " ".join(str(value).split())


def _shown(value: object) -> str:
    return _NONE if value is None or value == "" else _single_line(value)


def _when(value: object) -> str:
    """A timestamp to the second, which is as much as a line of the view has room for."""
    text = _shown(value)
    whole, point, fraction = text.partition(".")
    return f"{whole}Z" if point and fraction.endswith("Z") else text


def _tail(text: str, width: int) -> str:
    """Keep the end of a path, which tells folders apart, when it does not fit."""
    if len(text) <= width:
        return text
    return "…" + text[len(text) - width + 1 :] if width > 1 else "…"


def _age(created_at: object, captured_at: str) -> str:
    try:
        seconds = (
            parse_iso_datetime(captured_at) - _parse_stored_timestamp(created_at)
        ).total_seconds()
    except PortulaError:
        return _NONE
    return format_age(int(seconds))


def _compact_node_id(node_id: object) -> str:
    """Shorten embedded UUIDs and long hex IDs for compact table display; keep short human IDs."""
    text = str(node_id)
    text = _UUID_RE.sub(lambda match: f"{match.group(0)[:8]}…", text)
    return _LONG_HEX_RE.sub(lambda match: f"{match.group(0)[:8]}…", text)


def _compact_tree_prefix(tree: str, max_len: int) -> str:
    """Compress 3-cell tree indentation (`│  `, `├─ `) to 1-cell stems + 2-cell connector."""
    if not tree or max_len <= 0:
        return ""
    parts: list[str] = []
    for pos in range(0, len(tree), 3):
        chunk = tree[pos : pos + 3]
        if chunk == "│  ":
            parts.append("│")
        elif chunk == "   ":
            parts.append(" ")
        elif chunk in ("├─ ", "└─ "):
            parts.append(chunk[:2])
        else:
            parts.append(chunk.rstrip())
    compact = "".join(parts)
    if len(compact) <= max_len:
        return compact
    if max_len <= 2:
        return compact[-max_len:]
    return "…" + compact[-(max_len - 1) :]


def _fit_node_id(node_id: object, budget: int) -> str:
    """Fit a compacted node identifier into *budget* cells without hiding distinguishing tokens."""
    compact = _compact_node_id(node_id)
    if budget <= 0 or len(compact) <= budget:
        return compact

    parts = compact.split(":")
    if len(parts) == 3 and parts[0] in HOSTS:
        host_p, sess_p, agent_p = parts
        sess_short = f"{sess_p[:4]}…" if len(sess_p) > 5 else sess_p
        agent_short = f"{agent_p[:6]}…" if len(agent_p) > 7 else agent_p
        for cand in (
            f"{host_p}:{sess_short}:{agent_p}",
            f"{sess_short}:{agent_p}",
            f"{sess_short}:{agent_short}",
            f":{agent_p}",
        ):
            if len(cand) <= budget:
                return cand
        return f":{agent_p}"

    if len(parts) == 2 and parts[0] in HOSTS:
        host_p, rest = parts
        if budget - (len(host_p) + 1) >= 6:
            return compact
        return rest

    if compact.startswith("baton:"):
        bname = compact[6:]
        short_baton = f"b:{bname}"
        if len(short_baton) <= budget:
            return short_baton
        if len(bname) <= budget:
            return bname

    return compact


def _node_cell_text(node: Mapping[str, object], width: int) -> str:
    """Format an org row's tree branch and identifier to remain legible within *width* cells.

    A node with children has ``▼`` before its identifier, or ``▶`` and the number of nodes it hides.
    The row of a project has its name.
    """
    full_tree = str(node["tree"])
    group = node.get("group")
    compact_id = _compact_node_id(node["node_id"]) if group is None else _project_name(group)
    hidden = node.get("hidden")
    marker = "" if hidden is None else f"▶{hidden} " if hidden else "▼ "
    full = f"{full_tree}{marker}{compact_id}"
    if len(full) <= width or group is not None:
        return full
    if not hidden:
        marker = marker.rstrip()
    max_prefix = max(2, width - 7 - len(marker))
    prefix = _compact_tree_prefix(full_tree, max_prefix) + marker
    budget = max(1, width - len(prefix))
    return f"{prefix}{_fit_node_id(node['node_id'], budget)}"


def _attach_command(name: object) -> str:
    return f"portula attach --name {shlex.quote(str(name))}"


def org_rows(
    view: Mapping[str, object],
    *,
    project: str | None = None,
    role: str | None = None,
    host: str | None = None,
) -> list[dict[str, object]]:
    """The view's nodes in tree order, each with the ``tree`` lines that lead to it.

    A project, role, or host filter keeps the matching nodes and the ancestors that connect them.
    """
    nodes = view["nodes"]
    assert isinstance(nodes, list)
    parents: list[int | None] = []
    path: list[int] = []
    for index, node in enumerate(nodes):
        depth = int(node["depth"])
        del path[depth:]
        parents.append(path[-1] if path else None)
        path.append(index)

    kept: set[int] = set()
    for index, node in enumerate(nodes):
        if (
            (project is None or node.get("project") == project)
            and (role is None or node["role"] == role)
            and (host is None or node["host"] == host)
        ):
            current: int | None = index
            while current is not None and current not in kept:
                kept.add(current)
                current = parents[current]
    shown = [nodes[index] for index in sorted(kept)]

    # A node is its parent's last child if no later node comes at its depth before a shallower one.
    last = [True] * len(shown)
    later: set[int] = set()
    for index in range(len(shown) - 1, -1, -1):
        depth = int(shown[index]["depth"])
        last[index] = depth not in later
        later = {seen for seen in later if seen < depth} | {depth}

    rows: list[dict[str, object]] = []
    open_branches: list[bool] = []
    for index, node in enumerate(shown):
        depth = int(node["depth"])
        del open_branches[depth:]
        open_branches.extend([False] * (depth + 1 - len(open_branches)))
        open_branches[depth] = not last[index]
        tree = ""
        if depth:
            tree = "".join("│  " if more else "   " for more in open_branches[1:depth])
            tree += "└─ " if last[index] else "├─ "
        rows.append({**node, "tree": tree})
    return rows


def fold_rows(
    rows: Sequence[Mapping[str, object]], expanded: Mapping[str, bool]
) -> tuple[list[dict[str, object]], dict[str, str]]:
    """The ``org_rows`` outside collapsed nodes, and the collapsed node over each of the others.

    Each row gets ``hidden``: ``None`` for a leaf, ``0`` for a node whose children are shown, and
    the number of its descendants among *rows* for a collapsed one.
    """
    shown: list[dict[str, object]] = []
    hidden_under: dict[str, str] = {}
    collapsed: dict[str, object] | None = None
    for index, row in enumerate(rows):
        depth = int(row["depth"])
        node_id = str(row["node_id"])
        if collapsed is not None and depth > int(collapsed["depth"]):
            collapsed["hidden"] = int(collapsed["hidden"]) + 1
            hidden_under[node_id] = str(collapsed["node_id"])
            continue
        parent = index + 1 < len(rows) and int(rows[index + 1]["depth"]) > depth
        shown.append({**row, "hidden": 0 if parent else None})
        collapsed = shown[-1] if parent and not expanded[node_id] else None
    return shown, hidden_under


def _project_name(group: Mapping[str, object]) -> str:
    return _NO_PROJECT if group["project"] is None else str(group["project"])


def _project_title(group: Mapping[str, object]) -> str:
    return "nodes without a project" if group["project"] is None else f"project {group['project']}"


def project_rows(
    groups: Sequence[Mapping[str, object]],
    *,
    project: str | None = None,
    role: str | None = None,
    host: str | None = None,
) -> list[dict[str, object]]:
    """The ``org_rows`` of ``build_project_view`` groups, each below a row of its own.

    That row has the ``group``, and a key with a space in it, which no node ID has. What the tree
    starts with collapsed has ``folded``: these rows, and each coordinator without a project.
    """
    nodes: list[dict[str, object]] = []
    for group in groups:
        if project is not None and group["project"] != project:
            continue
        members = group["nodes"]
        assert isinstance(members, list)
        if members:
            nodes.append(
                {
                    "node_id": _project_key(group),
                    "parent_node_id": None,
                    "depth": 0,
                    "role": None,
                    "host": None,
                    "group": group,
                    "folded": True,
                }
            )
            untagged = group["project"] is None
            nodes.extend(
                {**node, "folded": untagged and node["role"] == "project-coordinator"}
                for node in members
            )
    return org_rows({"nodes": nodes}, role=role, host=host)


def _project_key(group: Mapping[str, object]) -> str:
    return "no project" if group["project"] is None else f"project {group['project']}"


def _project_badge(group: Mapping[str, object]) -> str:
    """Display badge for one project group returned by ``build_project_view``."""
    state = str(group["state"])
    if state == "unrecorded":
        return "no outcome"
    if state != "running":
        return state
    session = group["session"]
    assert isinstance(session, Mapping)
    if session["status"] in ("active", "waiting"):
        return str(session["status"])
    nodes = group["nodes"]
    assert isinstance(nodes, list)
    live = {str(node["status"]) for node in nodes if node["status"] in ("active", "waiting")}
    if live:
        return "active" if "active" in live else "waiting"
    return "active"


def _sort_project_groups(groups: Sequence[Mapping[str, object]]) -> list[dict[str, object]]:
    """Order running projects first, then other projects, then untagged rows; newest first."""

    def latest_activity(group: Mapping[str, object]) -> datetime:
        if group["project"] is None:
            return datetime.min.replace(tzinfo=timezone.utc)
        if group["state"] == "running":
            nodes = group["nodes"]
            assert isinstance(nodes, list)
            if nodes:
                return max(
                    _parse_stored_timestamp(node.get("finished_at") or node["updated_at"])
                    for node in nodes
                )
        session = group["session"]
        assert isinstance(session, Mapping)
        return _parse_stored_timestamp(session.get("finished_at") or session["updated_at"])

    ordered = [dict(group) for group in groups]
    ordered.sort(key=lambda group: str(group["project"] or ""))
    ordered.sort(key=latest_activity, reverse=True)
    ordered.sort(
        key=lambda group: 2 if group["project"] is None else 0 if group["state"] == "running" else 1
    )
    return ordered


class _Tree:
    """The rows of one tree table, and which of its nodes are expanded.

    A node is expanded or not as the keys set it, else as it started when it was first seen under
    its parent. A filter that changes its depth changes neither.
    """

    def __init__(self, starts_collapsed: Callable[[Mapping[str, object]], bool]) -> None:
        self._starts_collapsed = starts_collapsed
        self.rows: dict[str, dict[str, object]] = {}
        self._known: set[str] = set()
        self._toggled: dict[str, bool] = {}
        self._started: dict[tuple[str, object], bool] = {}

    def fold(
        self,
        nodes: Sequence[Mapping[str, object]],
        recorded: set[tuple[str, object]],
    ) -> dict[str, str]:
        """Set ``rows`` to the shown ones of *nodes*; return the collapsed node over each other one.

        *recorded* has every node of the store with its parent, whatever the filters leave out.
        """
        self._known = {node_id for node_id, _parent in recorded}
        # Forget nodes that left the store, and the parents that nodes had before.
        self._started = {k: v for k, v in self._started.items() if k in recorded}
        self._toggled = {k: v for k, v in self._toggled.items() if k in self._known}
        expanded: dict[str, bool] = {}
        for node in nodes:
            node_id = str(node["node_id"])
            started = self._started.setdefault(
                (node_id, node.get("parent_node_id")), not self._starts_collapsed(node)
            )
            expanded[node_id] = self._toggled.get(node_id, started)
        rows, hidden_under = fold_rows(nodes, expanded)
        self.rows = {str(row["node_id"]): row for row in rows}
        return hidden_under

    def expand(self, node_id: str, expanded: bool) -> None:
        self._toggled[node_id] = expanded

    def expand_all(self) -> None:
        self._toggled = dict.fromkeys(self._known, True)

    def start_over(self) -> None:
        self._toggled.clear()
        self._started.clear()


def _under_baton(batons: Mapping[str, Mapping[str, object]], name: str, root: str) -> bool:
    seen: set[str] = set()
    current: str | None = name
    while current is not None and current not in seen:
        if current == root:
            return True
        seen.add(current)
        parent = batons.get(current, {}).get("parent_name")
        current = str(parent) if parent is not None else None
    return False


def baton_rows(
    snapshot: Mapping[str, object],
    *,
    baton: str | None = None,
    role: str | None = None,
    host: str | None = None,
    history: bool = False,
) -> list[dict[str, object]]:
    """One row per baton: its record, tmux session, and handoffs, or what damaged it."""
    snap = snapshot["store"]
    tmux = snapshot["tmux"]
    assert isinstance(snap, BatonSnapshot) and isinstance(tmux, Mapping)
    captured_at = str(snapshot["captured_at"])
    batons = {str(record["name"]): record for record in snap.coordinator_batons}
    rows: list[dict[str, object]] = []
    for name, record in batons.items():
        handoffs = [entry for entry in snap.handoffs if entry["name"] == name]
        rows.append(
            {
                **record,
                "state": record["status"],
                "tmux": tmux.get(name, _NONE),
                "handoffs": handoffs,
                "swaps": sum(1 for entry in handoffs if entry["trigger"] != "start"),
                "age": _age(record["created_at"], captured_at),
                "error": None,
            }
        )
    for damaged in snap.damaged_batons:
        rows.append(
            {
                "name": damaged["name"],
                "state": "damaged",
                "status": "damaged",
                "host": None,
                "tmux": _NONE,
                "handoffs": [
                    entry for entry in snap.handoffs if entry["name"] == damaged["name"]
                ],
                "swaps": None,
                "age": _NONE,
                "error": damaged["error"],
            }
        )
    rows.sort(key=lambda row: str(row["name"]))
    return [
        row
        for row in rows
        if (history or row["state"] != "released")
        and (role is None or row.get("role") == role)
        and (host is None or row["host"] == host)
        and (baton is None or _under_baton(batons, str(row["name"]), baton))
    ]


def _handoff_line(entry: Mapping[str, object], *, brief: bool = False) -> str:
    """One handoff-log row; *brief* leaves out what the detail pane has no room for."""

    def party(host: object, session: object) -> str:
        if host is None:
            return _NONE
        return f"{host}:{_single_line(session)}" if session and not brief else str(host)

    line = (
        f"{entry['trigger']}: {party(entry['from_host'], entry['from_session_id'])} → "
        f"{party(entry['to_host'], entry['to_session_id'])}"
    )
    if brief:
        line = f"{_when(entry['created_at'])} {line}"
    else:
        line = f"#{entry['handoff_id']} {_when(entry['created_at'])} gen {entry['generation']} {line}"
    return f"{line} · {_single_line(entry['reason'])}" if entry.get("reason") else line


def _backing_baton(
    node: Mapping[str, object], snap: BatonSnapshot
) -> dict[str, object] | None:
    """The baton that a ``baton:<name>`` node stands for, if it has one."""
    if node.get("source") != "baton" or node.get("baton") is None:
        return None
    if node["node_id"] != f"baton:{node['baton']}":
        return None
    return next(
        (baton for baton in snap.coordinator_batons if baton["name"] == node["baton"]),
        None,
    )


def _node_lineage(
    node: Mapping[str, object], snap: BatonSnapshot
) -> tuple[list[Mapping[str, object]], list[Mapping[str, object]]]:
    """Return ``(ancestors_nearest_first, direct_children)`` for *node* from *snap*."""
    node_id = str(node["node_id"])
    nodes = {str(other["node_id"]): other for other in snap.org_nodes}
    ancestors: list[Mapping[str, object]] = []
    seen = {node_id}
    parent = node.get("parent_node_id")
    while parent is not None and str(parent) in nodes and str(parent) not in seen:
        seen.add(str(parent))
        ancestors.append(nodes[str(parent)])
        parent = nodes[str(parent)].get("parent_node_id")
    children = [other for other in snap.org_nodes if other.get("parent_node_id") == node_id]
    return ancestors, children


def node_detail(
    node: Mapping[str, object] | None,
    snapshot: Mapping[str, object],
    *,
    compact_lineage: bool = True,
) -> str:
    """The detail pane's lines for one org node."""
    if node is None:
        return "no org node selected\nstart a coordinator with: portula coord"
    snap = snapshot["store"]
    assert isinstance(snap, BatonSnapshot)
    baton = _backing_baton(node, snap)
    generation = baton["generation"] if baton is not None else node.get("generation")
    ancestors, children = _node_lineage(node, snap)
    fmt_ancestor = _compact_node_id if compact_lineage else str
    lineage = (
        " → ".join(fmt_ancestor(other["node_id"]) for other in reversed(ancestors))
        if ancestors
        else _NONE
    )
    raw_agent = node.get("agent_id")
    shown_agent = (
        (_compact_node_id(raw_agent) if compact_lineage else _single_line(raw_agent))
        if raw_agent
        else _NONE
    )
    outcome = f" · outcome {node['outcome']}" if node.get("outcome") else ""
    lines = [
        f"id {node['node_id']} · source {node['source']}",
        f"role {node['role']} · status {node['status']} · finished {_when(node.get('finished_at'))}"
        f"{outcome}",
        f"project {_shown(node.get('project'))} · baton {_shown(node.get('baton'))}"
        f" · gen {_shown(generation)} · pid {_shown(node.get('pid'))}",
        f"host {_shown(node.get('host'))} · session {_shown(node.get('session_id'))}"
        f" · agent {shown_agent}",
    ]
    if baton is not None and baton["status"] != "released":
        lines.append(f"attach {_attach_command(baton['name'])}")
    lines.extend(
        [
            f"label {_shown(node.get('label'))}",
            f"created {_when(node['created_at'])} · updated {_when(node['updated_at'])}",
            f"parent {_shown(node.get('parent_node_id'))} · children {len(children)}",
            f"lineage {lineage}",
        ]
    )
    return "\n".join(lines)


def project_detail(group: Mapping[str, object], *, captured_at: str | None = None) -> str:
    """The detail pane's lines for the row of one project, or of the nodes without one."""
    nodes = group["nodes"]
    assert isinstance(nodes, list)
    if group["project"] is None:
        return (
            f"{len(nodes)} nodes: the finished ones of no project, and what connects them\n"
            "give a coordinator, and with it its whole subtree, a project and say how it ended:\n"
            f"portula org update NODE --project PROJECT --outcome {{{','.join(ORG_OUTCOMES)}}}"
        )
    session, sessions, state = group["session"], group["sessions"], str(group["state"])
    assert isinstance(session, Mapping) and isinstance(sessions, list)
    if state == "running":
        badge = _project_badge(group)
        elapsed = _age(group["created_at"], captured_at) if captured_at is not None else group["took"]
        summary = f"{badge} · elapsed {elapsed}"
        session_label = "last session"
    elif state == "unrecorded":
        summary = f"no recorded outcome, finished {_when(group['finished_at'])} · took {group['took']}"
        session_label = "last session"
    elif state == "restarted":
        summary = f"restarted {_when(group['finished_at'])} · took {group['took']}"
        session_label = "last session"
    else:
        summary = f"{state} {_when(group['finished_at'])} · took {group['took']}"
        session_label = "recorded on"
    lines = [
        f"project {group['project']} · {summary}",
        f"{session_label} {session['node_id']} · {session['role']} · {_shown(session.get('host'))}",
        f"label {_shown(session.get('label'))}",
        f"{len(sessions)} coordinator {'session' if len(sessions) == 1 else 'sessions'}"
        f" · {len(nodes)} nodes · first created {_when(group['created_at'])}",
    ]
    if state == "unrecorded":
        lines.append(
            f"to say how it ended: portula org update {session['node_id']} "
            f"--outcome {{{','.join(ORG_OUTCOMES)}}}"
        )
    return "\n".join(lines)


def project_modal(group: Mapping[str, object], *, captured_at: str | None = None) -> str:
    """The project's detail and all of its coordinator sessions, or all rows without a project."""
    sessions = group["nodes"] if group["project"] is None else group["sessions"]
    assert isinstance(sessions, list)
    heading = "Nodes" if group["project"] is None else "Coordinator sessions, oldest first"
    lines = [project_detail(group, captured_at=captured_at), "", f"{heading} ({len(sessions)})"]
    for node in sessions:
        bits = [str(node["node_id"]), str(node["role"]), str(node["status"])]
        bits += [str(node["outcome"])] if node.get("outcome") else []
        bits += [_single_line(node["label"])] if node.get("label") else []
        lines.append("  " + " · ".join(bits))
    return "\n".join(lines)


def baton_detail(row: Mapping[str, object] | None, snapshot: Mapping[str, object]) -> str:
    """The detail pane's lines for one baton."""
    if row is None:
        return "no baton selected\nstart a coordinator with: portula coord"
    if row["state"] == "damaged":
        return f"baton {row['name']} · state damaged\n{row['error']}"
    handoffs = row["handoffs"]
    assert isinstance(handoffs, list)
    lines = [
        f"baton {row['name']} · state {row['state']} · gen {row['generation']}"
        f" · host {row['host']} · mode {row['launch_mode']}",
        f"role {row['role']} · parent {_shown(row.get('parent_name'))} · session {_shown(row.get('session_id'))}",
        f"folder {_shown(row.get('start_dir'))}",
        _mux_line(snapshot, row),
    ]
    if row["state"] != "released":
        lines.append(f"attach {_attach_command(row['name'])}")
    lines.append(
        f"last handoff {_handoff_line(handoffs[-1], brief=True)}" if handoffs else "last handoff —"
    )
    lines.append(f"reason {_shown(row.get('reason'))}")
    return "\n".join(lines)


def baton_modal(name: str, snapshot: Mapping[str, object]) -> str:
    """Everything recorded about one baton, with its whole handoff log."""
    row = next(
        (row for row in baton_rows(snapshot, history=True) if row["name"] == name),
        None,
    )
    if row is None:
        return f"baton {name} is no longer recorded"
    handoffs = row["handoffs"]
    assert isinstance(handoffs, list)
    if row["state"] == "damaged":
        lines = [f"baton {name}", "state damaged", str(row["error"])]
    else:
        prompt = row.get("pending_prompt")
        previous = (
            f"{row['previous_host']}:{_shown(row.get('previous_session_id'))}"
            if row.get("previous_host")
            else _NONE
        )
        lines = [
            f"baton {name}",
            f"state {row['state']} · generation {row['generation']} · host {row['host']}"
            f" · launch mode {row['launch_mode']}",
            f"role {row['role']} · parent {_shown(row.get('parent_name'))}",
            f"session {_shown(row.get('session_id'))}",
            f"previous {previous}",
            f"folder {_shown(row.get('start_dir'))}",
            f"repository {_shown(row.get('start_repository'))}",
            f"pending prompt {f'yes ({len(str(prompt))} characters)' if prompt else 'no'}",
            f"reason {_shown(row.get('reason'))}",
            f"created {_when(row['created_at'])} · updated {_when(row['updated_at'])}",
            f"last handoff {_when(row.get('last_handoff_at'))}",
            "",
            _mux_line(snapshot, row),
            f"attach {_attach_command(name)}"
            if row["state"] != "released"
            else f"start again with: portula coord --name {shlex.quote(name)}",
        ]
    lines += ["", f"Handoffs, oldest first ({len(handoffs)})"]
    lines += [f"  {_handoff_line(entry)}" for entry in handoffs] or ["  (none)"]
    return "\n".join(lines)


def _timeline_line(event: Mapping[str, object]) -> str:
    """Format one chronological ``ledger_events`` row for the node detail modal."""
    bits = [
        f"#{event['seq']}",
        _when(event["recorded_at"]),
        str(event["event_type"]),
        f"trigger={event['trigger']}",
    ]
    if event.get("from_status") is not None or event.get("to_status") is not None:
        from_st = _shown(event.get("from_status"))
        to_st = _shown(event.get("to_status"))
        bits.append(f"{from_st}→{to_st}")
    if event.get("from_role") is not None and event.get("to_role") is not None and event["from_role"] != event["to_role"]:
        bits.append(f"role={event['from_role']}→{event['to_role']}")
    elif event.get("to_role") is not None:
        bits.append(f"role={event['to_role']}")
    if event.get("conformance") == "violation":
        bits.append(f"VIOLATION:{event.get('anomaly_code') or 'unknown'}")
    else:
        bits.append("allowed")
    if event.get("proc_ancestor_node_id") is not None:
        bits.append(f"proc={event['proc_ancestor_node_id']}")
    if event.get("env_claimed_parent_id") is not None or event.get("env_claimed_role") is not None:
        bits.append(f"env={_shown(event.get('env_claimed_parent_id'))}:{_shown(event.get('env_claimed_role'))}")
    if event.get("raw_agent_type") is not None:
        bits.append(f"raw_agent_type={event['raw_agent_type']}")
    if event.get("launch_origin") is not None:
        bits.append(f"origin={event['launch_origin']}")
    if event.get("source") is not None:
        bits.append(f"src={event['source']}")
    wall = _format_step_seconds(event.get("step_wall_seconds"))
    if wall is not None:
        bits.append(f"wall={wall}")
    return " ".join(bits)


def node_modal(node_id: str, snapshot: Mapping[str, object]) -> str:
    """Everything recorded about one org node: ancestors, children, baton, and fiber timeline."""
    snap = snapshot["store"]
    assert isinstance(snap, BatonSnapshot)
    nodes = {str(node["node_id"]): node for node in snap.org_nodes}
    node = nodes.get(node_id)
    if node is None:
        return f"org node {node_id} is no longer recorded"

    def brief(other: Mapping[str, object]) -> str:
        bits = [f"  {other['node_id']}", str(other["role"])]
        if other.get("project") is not None:
            bits.append(f"project={other['project']}")
        bits.append(str(other["status"]))
        if other.get("label"):
            bits.append(_single_line(other["label"]))
        return " · ".join(bits)

    ancestors, children = _node_lineage(node, snap)
    dead_pids = snapshot.get("dead_pids") or ()
    lines = [node_detail(node, snapshot, compact_lineage=False)]
    if node_id in dead_pids:
        lines.append(
            f"WARNING: stale dead PID {_shown(node.get('pid'))} (OS process is not alive)"
        )
    lines += ["", "Ancestors, top first"]
    lines += [brief(other) for other in reversed(ancestors)] or ["  (none: this is a top-level node)"]
    lines += ["", f"Children ({len(children)})"]
    lines += [brief(other) for other in children] or ["  (none)"]
    baton = _backing_baton(node, snap)
    if baton is not None:
        lines += ["", "Baton", baton_modal(str(baton["name"]), snapshot)]

    fiber_id = node.get("fiber_id")
    raw_events = snapshot.get("ledger_events") or ()
    timeline = sorted(
        (
            ev
            for ev in raw_events
            if fiber_id is not None and ev.get("fiber_id") == fiber_id
        ),
        key=lambda ev: int(ev["seq"]),
    )
    heading = (
        f"Fiber timeline ({fiber_id}), oldest first ({len(timeline)})"
        if fiber_id is not None
        else f"Fiber timeline, oldest first ({len(timeline)})"
    )
    lines += ["", heading]
    lines += [f"  {_timeline_line(ev)}" for ev in timeline] or ["  (none)"]
    return "\n".join(lines)


def chat_preview(view: Mapping[str, object]) -> str:
    """The org chart as ``portula org`` prints it for a chat: mobile cards, then Mermaid."""
    options = ""
    if view.get("baton"):
        options += f" --baton {shlex.quote(str(view['baton']))}"
    if view.get("project"):
        options += f" --project {shlex.quote(str(view['project']))}"
    if view.get("include_all"):
        options += " --all"
    elif view.get("include_probes"):
        options += " --probes"
    return (
        f"portula org --format mobile{options}\n\n{render_org_mobile(view)}\n"
        f"portula org --format mermaid{options}\n\n{render_org_mermaid(view)}"
    )


def _cell(value: object, style: str | None = None) -> "Text":
    """Render one fixed-width table value with an explicit overflow marker."""
    return Text(str(value), style=style or "", no_wrap=True, overflow="ellipsis")


def _role_cell(role: object, *, full: bool) -> "Text":
    """Render a role by its full name, or by its short one where that would not fit."""
    return _cell(_shown(role) if full else MOBILE_ROLE_SHORT.get(str(role), _shown(role)))


def _number_cell(value: object) -> "Text":
    """Render one amount, or the label over a column of them, against the right edge."""
    return Text(str(value), justify="right", no_wrap=True, overflow="ellipsis")


def _cell_equal(a: object, b: object) -> bool:
    """Compare table cells by both content and formatting."""
    if isinstance(a, Text) and isinstance(b, Text):
        return a.plain == b.plain and a.style == b.style and a.justify == b.justify
    return a == b


def _fitted_widths(
    table: "DataTable",
    columns: Sequence[tuple[str, int, bool]],
    growth: Sequence[tuple[int, int]],
    row_count: int,
    flexible_column: int,
    shrink: Sequence[tuple[int, int]] = (),
) -> list[int]:
    """Column widths for the table's size, with the flexible one fitted around a scrollbar."""
    widths = _column_widths(columns, growth, table.size.width, flexible_column, shrink=shrink)
    header_height = table.header_height if table.show_header else 0
    if table.size.width >= _COMPACT_TABLE_WIDTH and row_count + header_height > table.size.height:
        fixed = sum(widths) - widths[flexible_column] + 2 * table.cell_padding * len(widths)
        # The style's size: the table's own is 0 until the rows being added bring the scrollbar.
        available = table.size.width - table.styles.scrollbar_size_vertical
        widths[flexible_column] = max(1, min(widths[flexible_column], available - fixed))
    return widths


def build_app(
    store: BatonStore,
    *,
    env: Mapping[str, str],
    baton: str | None = None,
    refresh_interval: float = 1.0,
    now: str | None = None,
):
    """Build the view. It reads *store* and never creates or changes it."""
    if App is None:  # pragma: no cover
        raise RuntimeError(_MISSING)
    if not (math.isfinite(refresh_interval) and refresh_interval > 0):
        raise ValueError("refresh_interval must be a positive number of seconds")

    class Show(ModalScreen[None]):
        BINDINGS = [Binding("escape,enter,q", "close", "close")]

        def __init__(
            self,
            title: str,
            body: str,
            *,
            wide: bool = False,
            live: tuple[str, str] | None = None,
        ) -> None:
            super().__init__()
            self.title_text = title
            self.body_text = body
            self.wide = wide
            # ("node", node ID), ("baton", its name), or ("project", its row's key), re-read on refresh
            self.live = live

        def compose(self) -> ComposeResult:
            with Vertical(id="show", classes="wide" if self.wide else ""):
                yield Label(self.title_text, markup=False, id="show-title")
                with VerticalScroll(id="show-scroll"):
                    yield Static(self.body_text, markup=False, id="show-body")
                yield Static("Enter close", markup=False, id="show-keys", classes="status")

        def on_mount(self) -> None:
            if self.wide:
                self.query_one("#show", Vertical).styles.height = "94%"
                self.query_one("#show-scroll", VerticalScroll).styles.height = "1fr"

        def update_body(self, body: str) -> None:
            if body == self.body_text:
                return
            self.body_text = body
            if self.is_mounted:
                self.query_one("#show-body", Static).update(body)

        def action_close(self) -> None:
            self.dismiss(None)

    class FilterPicker(ModalScreen[tuple[bool, str | None]]):
        BINDINGS = [Binding("escape", "cancel", "keep current filter")]

        def __init__(
            self, title: str, all_label: str, choices: list[str], current: str | None
        ) -> None:
            super().__init__()
            self.title_text = title
            self.all_label = all_label
            self.choices = choices
            self.current = current
            self._visible_choices: list[tuple[str | None, str]] = []

        def compose(self) -> ComposeResult:
            with Vertical(id="filter-picker"):
                yield Label(self.title_text, markup=False, id="filter-title")
                yield Input(placeholder="Type to narrow choices", id="filter-query")
                yield OptionList(id="filter-options")
                yield Static(
                    "Type to narrow · Tab choices · Enter apply · Esc keep current",
                    markup=False,
                    id="filter-keys",
                    classes="status",
                )

        def on_mount(self) -> None:
            self._render_options("")
            self.query_one("#filter-query", Input).focus()

        def _render_options(self, query: str) -> None:
            needle = query.strip().casefold()
            matches = [
                (choice, choice)
                for choice in self.choices
                if not needle or needle in choice.casefold()
            ]
            self._visible_choices = [(None, self.all_label), *matches]
            options = self.query_one("#filter-options", OptionList)
            options.clear_options()
            options.add_options(
                Option(Text(label, no_wrap=True, overflow="ellipsis"), id=f"filter-choice-{index}")
                for index, (_value, label) in enumerate(self._visible_choices)
            )
            if needle:
                # Typing "all" reaches the first entry, which lifts the filter.
                lifts = needle in self.all_label.casefold()
                options.highlighted = 1 if matches else (0 if lifts else None)
                return
            options.highlighted = next(
                (
                    index
                    for index, (value, _label) in enumerate(self._visible_choices)
                    if value == self.current
                ),
                0,
            )

        def _accept(self, index: int | None) -> None:
            if index is None or not 0 <= index < len(self._visible_choices):
                return
            self.dismiss((True, self._visible_choices[index][0]))

        def on_input_changed(self, event: Input.Changed) -> None:
            self._render_options(event.value)

        def on_input_submitted(self, _event: Input.Submitted) -> None:
            self._accept(self.query_one("#filter-options", OptionList).highlighted)

        def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
            self._accept(event.option_index)

        def action_cancel(self) -> None:
            self.dismiss((False, None))

    class RunTable(DataTable):
        # Enter stays with DataTable.RowSelected: an App-level Enter binding would fire as well.
        # Tab is bound here, on the focused table, so that it switches views without taking the
        # key from a filter picker, where it moves between the search field and the choices.
        BINDINGS = [
            Binding("enter", "select_cursor", "details"),
            Binding("tab", "app.view", "switch view", show=False),
            Binding("left_square_bracket", "app.detail_up", "scroll detail up", show=False),
            Binding("right_square_bracket", "app.detail_down", "scroll detail down", show=False),
            *DataTable.BINDINGS[1:],
        ]
        resize_callback: Callable[[], None] | None = None

        def on_resize(self, _event: Resize) -> None:
            if self.resize_callback is not None:
                self.call_after_refresh(self.resize_callback)

    class OrgTable(RunTable):
        # The tree keys are bound on this table alone, so that Left and Right go on scrolling the
        # batons sideways; here Shift+Left and Shift+Right do that.
        BINDINGS = [
            Binding("space", "app.tree_toggle", "expand or collapse", show=False),
            Binding("right", "app.tree_right", "expand", show=False),
            Binding("left", "app.tree_left", "collapse", show=False),
            Binding("E", "app.tree_expand_all", "expand all", show=False),
            Binding("C", "app.tree_collapse_all", "collapse all", show=False),
            Binding("shift+right", "cursor_right", "scroll right", show=False),
            Binding("shift+left", "cursor_left", "scroll left", show=False),
        ]

    class OrgApp(App):
        TITLE = "portula"
        CSS = frame.CSS + f"""
        #org {{ height: 1fr; }}
        #batons, #projects {{ height: 1fr; display: none; }}
        #detail-scroll {{ height: {_DETAIL_LINES}; min-height: {_DETAIL_LINES};
                          max-height: {_DETAIL_LINES}; overflow-y: auto;
                          background: #ffffff; color: #111111; }}
        #detail {{ height: auto; }}
        #status {{ height: auto; max-height: 2; }}
        """
        ENABLE_COMMAND_PALETTE = False
        BINDINGS = [
            Binding("v", "view", "view"),
            Binding("h", "history", "history"),
            Binding("P", "probes", "probes"),
            Binding("b", "baton", "baton"),
            Binding("p", "project", "project"),
            Binding("f", "role", "role"),
            Binding("o", "host", "host"),
            Binding("m", "chat", "chat"),
            Binding("question_mark", "keys", "keys"),
            Binding("r", "refresh", "refresh"),
            Binding("q", "quit", "quit"),
        ]

        def __init__(self) -> None:
            super().__init__()
            self.theme = "textual-light"
            self._view = "org"
            self._show_history = False
            self._show_probes = False
            self._baton_filter = baton
            self._project_filter: str | None = None
            self._role_filter: str | None = None
            self._host_filter: str | None = None
            self._known_batons: set[str] = {baton} if baton else set()
            self._known_projects: set[str] = set()
            self._snapshot: dict[str, object] | None = None
            self._org_view: dict[str, object] | None = None
            self._trees = {
                "org": _Tree(lambda node: int(node["depth"]) == _COLLAPSED_DEPTH),
                "projects": _Tree(lambda node: bool(node["folded"])),
            }
            self._projects: dict[str, dict[str, object]] = {}
            self._baton_rows: dict[str, dict[str, object]] = {}
            self._detail_target: tuple[str, str | None] = ("org", None)
            self._subjects = {name: f"PORTULA │ {name.upper()} │ loading" for name in _VIEWS}
            self._message = "reading …"
            self._read_error: str | None = None
            self._reading = False
            self._refresh_pending = False
            self._refresh_timer = None

        def compose(self) -> ComposeResult:
            with Vertical():
                yield Static(self._subjects["org"], markup=False, classes="subject", id="subject")
                yield OrgTable(id="org", cursor_type="row")
                yield RunTable(id="batons", cursor_type="row")
                yield OrgTable(id="projects", cursor_type="row")
                yield Static("", markup=False, classes="detail-rule", id="rule")
                with VerticalScroll(id="detail-scroll", can_focus=False):
                    yield Static("reading the store …", markup=False, classes="detail", id="detail")
                yield Static(self._message, markup=False, classes="status", id="status")
            yield Footer()

        def on_mount(self) -> None:
            for name, columns, growth, flexible, shrink in (
                ("org", _ORG_COLUMNS, _ORG_GROWTH, _ORG_FLEXIBLE, _ORG_SHRINK),
                ("batons", _baton_columns(), _BATON_GROWTH, _BATON_FLEXIBLE, _BATON_SHRINK),
                ("projects", _PROJECT_COLUMNS, _PROJECT_GROWTH, _PROJECT_FLEXIBLE, _PROJECT_SHRINK),
            ):
                table = self.query_one(f"#{name}", RunTable)
                table.resize_callback = self._render_resized_table
                table.cell_padding = 1
                widths = _column_widths(columns, growth, table.size.width, flexible, shrink=shrink)
                for (label, _compact, numeric), width in zip(columns, widths):
                    table.add_column(_number_cell(label) if numeric else label, width=width)
            self.action_refresh()

        # Reading: one read at a time, off the paint and keyboard loop.

        def _cancel_refresh_timer(self) -> None:
            if self._refresh_timer is not None:
                self._refresh_timer.stop()
                self._refresh_timer = None

        def _schedule_refresh(self) -> None:
            self._cancel_refresh_timer()
            if self.is_running:
                self._refresh_timer = self.set_timer(refresh_interval, self._periodic_refresh)

        def _periodic_refresh(self) -> None:
            self._refresh_timer = None
            if self._reading:
                self._schedule_refresh()
                return
            self._start_refresh()

        def action_refresh(self) -> None:
            self._cancel_refresh_timer()
            if self._reading:
                self._refresh_pending = True
                return
            self._start_refresh()

        def _start_refresh(self) -> None:
            self._cancel_refresh_timer()
            if not self.is_running:
                return
            self._reading = True

            async def work() -> None:
                try:
                    result = await _off_loop(lambda: read_snapshot(store, env=env, now=now))
                except (PortulaError, OSError) as exc:
                    self._read_done(None, exc)
                    return
                assert isinstance(result, dict)
                self._read_done(result, None)

            # `_reading` is the overlap guard. The worker tracks the delivery; the read itself
            # runs on its own thread.
            self.run_worker(work, group="portula-snapshot")

        def _read_done(self, snapshot: dict[str, object] | None, error: Exception | None) -> None:
            if not self.is_running:
                return
            self._reading = False
            if snapshot is None:
                # The rows of the last read stay; a resize must not put its status back either.
                self._read_error = f"unavailable · {error}"
                self._update_status()
                if self._snapshot is None:
                    self.query_one("#detail", Static).update(f"the store cannot be read\n{error}")
            else:
                self._read_error = None
                self._snapshot = snapshot
                self._render_snapshot()
            if self._refresh_pending:
                self._refresh_pending = False
                self._start_refresh()
            else:
                self._schedule_refresh()

        # Rendering: rows are reconciled by key, never cleared.

        def _render_resized_table(self) -> None:
            if self._snapshot is not None:
                self._render_snapshot()

        def _cursor_key(self, table: DataTable) -> str | None:
            if table.row_count == 0 or table.cursor_row is None:
                return None
            return str(table.coordinate_to_cell_key(table.cursor_coordinate).row_key.value)

        def _reconcile(
            self,
            table: DataTable,
            widths: list[int],
            rendered: dict[str, tuple[Text, ...]],
            flexible_column: int,
            hidden_under: Mapping[str, str] | None = None,
            reveal: bool = False,
        ) -> None:
            """Show *rendered*. A selected row that a collapse hides gives way to the collapsed one.

            The viewport stays, except that *reveal* or such a move brings the selection into it.
            """
            selected = self._cursor_key(table)
            if hidden_under and selected in hidden_under:
                selected, reveal = hidden_under[selected], True
            viewport = (table.scroll_x, table.scroll_y)
            columns = table.ordered_columns
            resized = [column.width for column in columns] != widths
            for column, width in zip(columns, widths):
                column.width = width
            # A fixed width takes effect at once, but DataTable updates its virtual width on a
            # later pass; keep the scroll range accurate now.
            table.virtual_size = table.virtual_size.with_width(
                sum(column.get_render_width(table) for column in columns)
            )
            desired = list(rendered)
            existing = [str(row.key.value) for row in table.ordered_rows]
            # DataTable.clear() publishes scroll_y=0 at once, so every refresh would snap to the
            # top. Add before removing so that replacing rows never shrinks the scroll range.
            for key in desired:
                if key not in existing:
                    table.add_row(*rendered[key], key=key)
            for key in existing:
                if key not in rendered:
                    table.remove_row(key)
            for key in desired:
                for column, old, new in zip(columns, table.get_row(key), rendered[key]):
                    if not _cell_equal(old, new):
                        table.update_cell(key, column.key, new)
            if resized or [str(row.key.value) for row in table.ordered_rows] != desired:
                # Order by the cell objects the table now holds; sorting also repaints the
                # rows at their new widths.
                order_by = columns[flexible_column].key
                positions = {
                    id(table.get_cell(key, order_by)): index for index, key in enumerate(desired)
                }
                table.sort(order_by, key=lambda value: positions[id(value)])
            if selected in rendered:
                table.move_cursor(row=desired.index(selected), scroll=False)
            # A structural change can make the cursor watcher scroll the selection into view
            # once dimensions settle; put the user's viewport back after that.
            def settle() -> None:
                table.scroll_to(
                    x=viewport[0], y=viewport[1], animate=False, force=True, immediate=True
                )
                if reveal:
                    table.move_cursor(row=table.cursor_row)

            table.call_after_refresh(settle)

        def _render_snapshot(self, *, reveal: bool = False) -> None:
            snapshot = self._snapshot
            assert snapshot is not None
            snap = snapshot["store"]
            assert isinstance(snap, BatonSnapshot)
            captured_at = str(snapshot["captured_at"])
            self._known_batons.update(str(b["name"]) for b in snap.coordinator_batons)
            self._known_batons.update(d["name"] for d in snap.damaged_batons)
            self._known_batons.update(
                str(n["baton"]) for n in snap.org_nodes if n.get("baton") is not None
            )
            self._known_projects = {
                str(n["project"]) for n in snap.org_nodes if n.get("project") is not None
            }
            problem = ""
            try:
                view = build_org_view(
                    store,
                    baton=self._baton_filter,
                    project=self._project_filter,
                    include_all=self._show_history,
                    include_probes=self._show_probes,
                    now=captured_at,
                    snapshot=snap,
                )
            except PortulaError as exc:
                view, problem = None, f"org chart unavailable · {exc} · "
            self._org_view = view
            nodes = (
                org_rows(
                    view,
                    project=self._project_filter,
                    role=self._role_filter,
                    host=self._host_filter,
                )
                if view is not None
                else []
            )
            recorded = {(str(n["node_id"]), n.get("parent_node_id")) for n in snap.org_nodes}
            hidden_under = self._trees["org"].fold(nodes, recorded)
            rows = list(self._trees["org"].rows.values())
            violation_fibers = snapshot.get("violation_fibers") or set()
            dead_pids = snapshot.get("dead_pids") or set()
            org_table = self.query_one("#org", DataTable)
            org_widths = _fitted_widths(
                org_table, _ORG_COLUMNS, _ORG_GROWTH, len(rows), _ORG_FLEXIBLE, shrink=_ORG_SHRINK
            )
            full_roles = org_widths[_ORG_ROLE_COL] >= _FULL_ROLE_WIDTH
            node_col_width = org_widths[_ORG_NODE_COL]

            def state_cell(node: Mapping[str, object]) -> Text:
                flagged = (
                    (node.get("fiber_id") is not None and str(node["fiber_id"]) in violation_fibers)
                    or str(node["node_id"]) in dead_pids
                )
                label = f"!{node['status']}" if flagged else str(node["status"])
                style = "bold red" if flagged else _STATE_STYLES.get(str(node["status"]))
                return _cell(label, style)

            self._reconcile(
                org_table,
                org_widths,
                {
                    str(node["node_id"]): (
                        state_cell(node),
                        _cell(_shown(node.get("project"))),
                        _role_cell(node["role"], full=full_roles),
                        _cell(_shown(node.get("host"))),
                        _cell(_shown(node.get("baton"))),
                        _number_cell(_shown(node.get("generation"))),
                        _cell(_node_cell_text(node, node_col_width)),
                        _cell(_shown(node.get("label"))),
                        _cell(node["age"]),
                    )
                    for node in rows
                },
                _ORG_FLEXIBLE,
                hidden_under,
                reveal,
            )

            if self._view == "projects":  # it goes through the whole history, so only when shown
                problem = self._render_projects(snap, recorded, state_cell, reveal) or problem

            batons = baton_rows(
                snapshot,
                baton=self._baton_filter,
                role=self._role_filter,
                host=self._host_filter,
                history=self._show_history,
            )
            self._baton_rows = {str(row["name"]): row for row in batons}
            baton_table = self.query_one("#batons", DataTable)
            baton_widths = _fitted_widths(
                baton_table, _baton_columns(), _BATON_GROWTH, len(batons), _BATON_FLEXIBLE, shrink=_BATON_SHRINK
            )
            full_baton_roles = baton_widths[2] >= _FULL_ROLE_WIDTH
            self._reconcile(
                baton_table,
                baton_widths,
                {
                    str(row["name"]): (
                        _cell(row["state"], _STATE_STYLES.get(str(row["state"]))),
                        _cell(row["name"]),
                        _role_cell(row.get("role"), full=full_baton_roles),
                        _cell(_shown(row.get("parent_name"))),
                        _cell(_shown(row.get("host"))),
                        _number_cell(_shown(row.get("generation"))),
                        _cell(row["tmux"], _TMUX_STYLES.get(str(row["tmux"]))),
                        _cell(_tail(_shown(row.get("start_dir")), baton_widths[_BATON_FLEXIBLE])),
                        _number_cell(_shown(row.get("swaps"))),
                        _cell(row["age"]),
                    )
                    for row in batons
                },
                _BATON_FLEXIBLE,
            )

            baton_text = self._baton_filter or "all batons"
            project_text = self._project_filter or "all projects"
            host_text = self._host_filter or "all hosts"
            probes_text = " · [probes]" if self._show_probes else ""
            self._subjects["org"] = (
                f"PORTULA │ ORG │ {sum(1 for n in nodes if n['status'] == 'active')} active · "
                f"{sum(1 for n in nodes if n['status'] == 'waiting')} waiting · "
                f"{baton_text} · {project_text} · {self._role_filter or 'all roles'} · {host_text}"
                f"{probes_text} · "
                f"history {'shown · h hide' if self._show_history else 'hidden · h show'} · v batons"
            )
            total = len(snap.coordinator_batons)
            opened = sum(1 for b in snap.coordinator_batons if b["status"] != "released")
            self._subjects["batons"] = (
                f"PORTULA │ BATONS │ {opened} open · {total} total · {baton_text} · "
                f"{self._role_filter or 'all roles'} · {host_text} · "
                f"history {'shown' if self._show_history else 'hidden'} · v projects"
            )
            damaged = len(snap.damaged_batons)
            warning = (
                f"{damaged} damaged {'baton' if damaged == 1 else 'batons'} · "
                if damaged
                else ""
            )
            self._message = (
                f"{problem}{snapshot['state_root']} · batons {opened}/{total} open · "
                f"{warning}read {_when(captured_at)}"
            )
            self._update_status()
            self._update_subject()
            self._update_detail()

        def _render_projects(
            self,
            snap: BatonSnapshot,
            recorded: set[tuple[str, object]],
            state_cell: Callable[[Mapping[str, object]], Text],
            reveal: bool,
        ) -> str:
            """Show all projects, and return what stopped it, if anything did."""
            assert self._snapshot is not None
            captured_at, problem = str(self._snapshot["captured_at"]), ""
            try:
                groups = _sort_project_groups(
                    build_project_view(
                        store, baton=self._baton_filter, now=captured_at, snapshot=snap
                    )
                )
            except PortulaError as exc:
                groups, problem = [], f"projects unavailable · {exc} · "
            self._projects = {_project_key(group): group for group in groups}

            def filtered(chosen: Sequence[Mapping[str, object]]) -> list[dict[str, object]]:
                return project_rows(
                    chosen, project=self._project_filter, role=self._role_filter, host=self._host_filter
                )

            listed = filtered(groups)
            passing = [row["group"]["state"] for row in listed if "group" in row]
            tree = self._trees["projects"]
            hidden_under = tree.fold(listed, recorded | {(key, None) for key in self._projects})
            table = self.query_one("#projects", DataTable)
            widths = _fitted_widths(
                table,
                _PROJECT_COLUMNS,
                _PROJECT_GROWTH,
                len(tree.rows),
                _PROJECT_FLEXIBLE,
                shrink=_PROJECT_SHRINK,
            )

            def cells(row: Mapping[str, object]) -> tuple[Text, ...]:
                group = row.get("group")
                if group is None:
                    state, label = state_cell(row), row.get("label")
                    finished = row.get("finished_at")
                    took = (
                        _age(row["created_at"], str(finished))
                        if finished
                        else _age(row["created_at"], captured_at)
                    )
                elif group["project"] is None:
                    state, label, finished, took = _cell(_NONE), None, None, _NONE
                else:
                    badge = _project_badge(group)
                    state = _cell(badge, _STATE_STYLES.get(badge))
                    label = group["session"].get("label")
                    if group["state"] == "running":
                        finished = None
                        took = _age(group["created_at"], captured_at)
                    else:
                        finished, took = group["finished_at"], group["took"]
                # The date alone, where the time of day would not fit whole.
                shown = _shown(finished)[:16 if widths[_PROJECT_FINISHED_COL] >= 16 else 10]
                return (
                    state,
                    _cell(_node_cell_text(row, widths[_PROJECT_NODE_COL])),
                    _cell(shown.replace("T", " ")),
                    _cell(took),
                    _cell(_shown(label)),
                    _role_cell(row["role"], full=widths[_PROJECT_ROLE_COL] >= _FULL_ROLE_WIDTH),
                )

            self._reconcile(
                table,
                widths,
                {key: cells(row) for key, row in tree.rows.items()},
                _PROJECT_FLEXIBLE,
                hidden_under,
                reveal,
            )
            # Coordinators without a project may run projects that this count cannot tell apart.
            untagged = sum(
                1
                for group in groups
                if self._project_filter is None and self._role_filter in (None, "project-coordinator")
                for node in group.get("live", ())
                if self._host_filter in (None, node["host"])
            )
            self._subjects["projects"] = (
                f"PORTULA │ PROJECTS │ {passing.count('running')} running · "
                f"{passing.count('completed')} completed{f' (+{untagged} untagged)' if untagged else ''} · "
                f"{self._baton_filter or 'all batons'} · {self._project_filter or 'all projects'} · "
                f"{self._role_filter or 'all roles'} · {self._host_filter or 'all hosts'} · v org"
            )
            return problem

        def _update_status(self) -> None:
            self.query_one("#status", Static).update(self._read_error or self._message)

        def _update_subject(self) -> None:
            self.query_one("#subject", Static).update(self._subjects[self._view])

        def _selected_node(self) -> dict[str, object] | None:
            """The selected row of the tree that is shown."""
            key = self._cursor_key(self.query_one(f"#{self._view}", DataTable))
            return self._trees[self._view].rows.get(key) if key else None

        def _selected_baton(self) -> dict[str, object] | None:
            key = self._cursor_key(self.query_one("#batons", DataTable))
            return self._baton_rows.get(key) if key else None

        def _update_detail(self) -> None:
            snapshot = self._snapshot
            if snapshot is None:
                return
            if self._view in self._trees:
                node = self._selected_node()
                target: tuple[str, str | None] = (
                    self._view,
                    str(node["node_id"]) if node is not None else None,
                )
                captured_at = str(snapshot["captured_at"])
                if node is not None and "group" in node:
                    rule = f"── {_project_title(node['group'])}"
                    detail = project_detail(node["group"], captured_at=captured_at)
                elif node is None and self._view == "projects":
                    rule = "── no project selected"
                    detail = (
                        "no project recorded\n"
                        "tag a coordinator with: portula org update NODE --project PROJECT"
                    )
                else:
                    rule = f"── {node['role']} · {node['node_id']}" if node else "── no org node selected"
                    detail = node_detail(node, snapshot)
            else:
                row = self._selected_baton()
                target = ("batons", str(row["name"]) if row is not None else None)
                rule = f"── baton {row['name']}" if row else "── no baton selected"
                detail = baton_detail(row, snapshot)
            self.query_one("#rule", Static).update(rule)
            self.query_one("#detail", Static).update(detail)
            if target != self._detail_target:
                self._detail_target = target
                self.query_one("#detail-scroll", VerticalScroll).scroll_home(animate=False)
            if isinstance(self.screen, Show) and self.screen.live is not None:
                kind, key = self.screen.live
                if kind == "project":
                    group = self._projects.get(key)
                    body = (
                        project_modal(group, captured_at=str(snapshot["captured_at"]))
                        if group
                        else f"{key} is no longer recorded"
                    )
                else:
                    body = node_modal(key, snapshot) if kind == "node" else baton_modal(key, snapshot)
                self.screen.update_body(body)

        def action_detail_up(self) -> None:
            self.query_one("#detail-scroll", VerticalScroll).scroll_up(animate=False)

        def action_detail_down(self) -> None:
            self.query_one("#detail-scroll", VerticalScroll).scroll_down(animate=False)

        def on_data_table_row_highlighted(self, _event: DataTable.RowHighlighted) -> None:
            if self.is_running:
                self._update_detail()

        def on_data_table_row_selected(self, event: DataTable.RowSelected) -> None:
            # Enter belongs to the focused table; this event is the single activation boundary.
            snapshot = self._snapshot
            if snapshot is None:
                return
            if event.data_table.id in self._trees:
                node = self._selected_node()
                if node is not None and "group" in node:
                    self.push_screen(
                        Show(
                            _project_title(node["group"]),
                            project_modal(node["group"], captured_at=str(snapshot["captured_at"])),
                            wide=True,
                            live=("project", str(node["node_id"])),
                        )
                    )
                elif node is not None:
                    node_id = str(node["node_id"])
                    self.push_screen(
                        Show(
                            f"{node['role']} · {node_id}",
                            node_modal(node_id, snapshot),
                            wide=True,
                            live=("node", node_id),
                        )
                    )
            elif event.data_table.id == "batons":
                row = self._selected_baton()
                if row is not None:
                    name = str(row["name"])
                    self.push_screen(
                        Show(
                            f"Baton {name}",
                            baton_modal(name, snapshot),
                            wide=True,
                            live=("baton", name),
                        )
                    )

        # Keys.

        def action_view(self) -> None:
            self._view = _VIEWS[(_VIEWS.index(self._view) + 1) % len(_VIEWS)]
            if self._view == "projects" and self._snapshot is not None:
                self._render_snapshot()
            for name in _VIEWS:
                table = self.query_one(f"#{name}", RunTable)
                table.display = self._view == name
                if self._view == name:
                    table.focus()
            self._update_subject()
            self._update_detail()

        def action_history(self) -> None:
            self._show_history = not self._show_history
            if self._snapshot is not None:
                self._render_snapshot()

        def action_probes(self) -> None:
            self._show_probes = not self._show_probes
            if self._snapshot is not None:
                self._render_snapshot()

        # The tree: rows are in tree order, so a node's first child is the row below it.

        def _expand(self, node: Mapping[str, object], expanded: bool) -> None:
            self._trees[self._view].expand(str(node["node_id"]), expanded)
            self._render_snapshot(reveal=True)

        def action_tree_toggle(self) -> None:
            node = self._selected_node()
            if node is not None and node["hidden"] is not None:
                self._expand(node, node["hidden"] != 0)

        def action_tree_right(self) -> None:
            node = self._selected_node()
            if node is None or node["hidden"] is None:
                return
            if node["hidden"]:
                self._expand(node, True)
            else:
                table = self.query_one(f"#{self._view}", DataTable)
                table.move_cursor(row=table.cursor_row + 1)

        def action_tree_left(self) -> None:
            node = self._selected_node()
            if node is None:
                return
            if node["hidden"] == 0:
                self._expand(node, False)
                return
            table = self.query_one(f"#{self._view}", DataTable)
            rows = list(self._trees[self._view].rows.values())
            for index in range(table.cursor_row - 1, -1, -1):
                if int(rows[index]["depth"]) < int(node["depth"]):
                    table.move_cursor(row=index)
                    return

        def action_tree_expand_all(self) -> None:
            if self._snapshot is not None:
                self._trees[self._view].expand_all()
                self._render_snapshot(reveal=True)

        def action_tree_collapse_all(self) -> None:
            if self._snapshot is not None:
                self._trees[self._view].start_over()
                self._render_snapshot(reveal=True)

        def _pick(
            self, title: str, all_label: str, choices: list[str], attribute: str
        ) -> None:
            def picked(result: tuple[bool, str | None] | None) -> None:
                accepted, value = result or (False, None)
                if not accepted or getattr(self, attribute) == value:
                    return
                setattr(self, attribute, value)
                if self._snapshot is not None:
                    self._render_snapshot()
                self.action_refresh()

            self.push_screen(
                FilterPicker(title, all_label, choices, getattr(self, attribute)), picked
            )

        def action_baton(self) -> None:
            self._pick(
                "Baton filter",
                "All batons",
                sorted(self._known_batons, key=str.casefold),
                "_baton_filter",
            )

        def action_project(self) -> None:
            self._pick(
                "Project filter",
                "All projects",
                sorted(self._known_projects, key=str.casefold),
                "_project_filter",
            )

        def action_role(self) -> None:
            self._pick("Role filter", "All roles", list(ROLES), "_role_filter")

        def action_host(self) -> None:
            self._pick("Host filter", "All hosts", sorted(HOSTS), "_host_filter")

        def action_chat(self) -> None:
            if self._org_view is not None:
                self.push_screen(
                    Show("Org chart for chat · mobile and Mermaid", chat_preview(self._org_view), wide=True)
                )

        def action_keys(self) -> None:
            history = "hide" if self._show_history else "show"
            probes = "hide" if self._show_probes else "show"
            self.push_screen(
                Show(
                    "Keys",
                    "\n".join(
                        f"{key:<7}{meaning}"
                        for key, meaning in (
                            ("v, tab", "switch between the org chart, the batons, and the projects"),
                            ("enter", "everything about the selected row"),
                            ("space", "expand or collapse the selected org node"),
                            ("right", "expand the org node, or go to its first child"),
                            ("left", "collapse the org node, or go to its parent"),
                            ("E", "expand every org node"),
                            ("C", "collapse back to the top-level projects"),
                            ("[, ]", "scroll the detail pane up or down"),
                            ("h", f"{history} finished and released history"),
                            ("P", f"{probes} probe fibers"),
                            ("b", "baton filter"),
                            ("p", "project filter"),
                            ("f", "role filter"),
                            ("o", "host filter"),
                            ("m", "the org chart for a chat: mobile and Mermaid"),
                            ("r", "read the store now"),
                            ("?", "these keys"),
                            ("q", "quit"),
                        )
                    )
                    + "\n\nLeft and Right scroll a narrow batons table sideways;"
                    + "\nShift+Left and Shift+Right scroll a narrow org chart."
                    + "\n\nThe tree keys work on the projects view too. That list always has"
                    + "\nthe history and the probes, so `h` and `P` do not change it."
                    + "\n\nThe view only reads. Change the org chart with `portula org`,"
                    + "\nand batons with `portula coord` and `portula handoff`.",
                )
            )

    return OrgApp()


def run(
    store: BatonStore,
    *,
    env: Mapping[str, str],
    baton: str | None = None,
    refresh_interval: float = 1.0,
    now: str | None = None,
    stream: TextIO | None = None,
) -> int:
    """Run the view until the user quits; without Textual, say so and return 2."""
    if App is None:
        print(_MISSING, file=stream if stream is not None else sys.stderr)
        return 2
    build_app(
        store, env=env, baton=baton, refresh_interval=refresh_interval, now=now
    ).run()
    return 0


__all__ = [
    "baton_detail",
    "baton_modal",
    "baton_rows",
    "build_app",
    "chat_preview",
    "fold_rows",
    "node_detail",
    "node_modal",
    "org_rows",
    "project_detail",
    "project_modal",
    "project_rows",
    "read_snapshot",
    "run",
]
