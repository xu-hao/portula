"""An interactive, read-only terminal view of the org chart and the workstream batons."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Mapping, Sequence
import math
import shlex
import sys
import threading
from typing import TextIO

from . import frame
from .coord import tmux_session_name, tmux_session_states, tmux_socket_name
from .org import (
    MOBILE_ROLE_SHORT,
    build_org_view,
    format_age,
    render_org_mermaid,
    render_org_mobile,
)
from .store import BatonSnapshot, BatonStore
from .validation import HOSTS, ROLES, PortulaError, parse_iso_datetime, utc_now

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
_FLEXIBLE_COLUMN = 6
_DETAIL_LINES = 7

# Label, width in an 80-column terminal, and whether the column holds right-aligned amounts.
# With one cell of padding on each side of every column, each table is 80 cells wide.
_ORG_COLUMNS = (
    ("STATE", 8, False),
    ("ROLE", 11, False),
    ("HOST", 6, False),
    ("WS", 7, False),
    ("GEN", 3, True),
    ("NODE", 18, False),
    ("LABEL", 7, False),
    ("AGE", 4, False),
)
_BATON_COLUMNS = (
    ("STATE", 9, False),
    ("WORKSTREAM", 10, False),
    ("PARENT", 8, False),
    ("HOST", 6, False),
    ("GEN", 3, True),
    ("TMUX", 6, False),
    ("FOLDER", 11, False),
    ("SWAPS", 5, True),
    ("AGE", 4, False),
)
# Spare width goes to these columns in turn, each up to the given width; LABEL or FOLDER
# takes whatever is left.
_ORG_GROWTH = ((1, 15), (5, 24), (6, 16), (3, 12), (6, 24), (5, 36), (1, 22), (3, 16), (5, 44))
_BATON_GROWTH = ((0, 14), (1, 16), (2, 12), (6, 30), (1, 24), (2, 16))
_FULL_ROLE_WIDTH = max(map(len, ROLES))

_STATE_STYLES = {
    "active": "bold green",
    "waiting": "bold yellow",
    "pending_launch": "bold yellow",
    "done": "cyan",
    "failed": "bold red",
    "damaged": "bold red",
    "released": "#777777",
}
_TMUX_STYLES = {"alive": "green", "dead": "bold red"}


def _column_widths(
    columns: Sequence[tuple[str, int, bool]],
    growth: Sequence[tuple[int, int]],
    viewport_width: int,
) -> list[int]:
    """Every column's width: above 80 columns each one grows in turn, then the flexible one."""
    widths = [compact for _label, compact, _numeric in columns]
    extra = max(0, viewport_width - _COMPACT_TABLE_WIDTH)
    for index, cap in growth:
        step = min(extra, max(0, cap - widths[index]))
        widths[index] += step
        extra -= step
    widths[_FLEXIBLE_COLUMN] += extra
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
    """Read the store and its tmux sessions once, creating nothing."""
    snap = store.snapshot()
    open_workstreams = [
        str(baton["workstream"])
        for baton in snap.coordinator_batons
        if baton["status"] != "released"
    ]
    tmux = (
        tmux_session_states(store.roots.state_root, open_workstreams, env=env)
        if open_workstreams
        else {}
    )
    return {
        "captured_at": utc_now(now),
        "state_root": str(store.roots.state_root),
        "tmux_socket": tmux_socket_name(store.roots.state_root),
        "store": snap,
        "tmux": tmux,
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
        seconds = (parse_iso_datetime(captured_at) - parse_iso_datetime(created_at)).total_seconds()
    except PortulaError:
        return _NONE
    return format_age(int(seconds))


def _attach_command(workstream: object) -> str:
    return f"portula attach --workstream {shlex.quote(str(workstream))}"


def org_rows(
    view: Mapping[str, object], *, role: str | None = None, host: str | None = None
) -> list[dict[str, object]]:
    """The view's nodes in tree order, each with the ``tree`` lines that lead to it.

    A role or host filter keeps the matching nodes and the ancestors that connect them.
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
        if (role is None or node["role"] == role) and (host is None or node["host"] == host):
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


def _under_workstream(batons: Mapping[str, Mapping[str, object]], name: str, root: str) -> bool:
    seen: set[str] = set()
    current: str | None = name
    while current is not None and current not in seen:
        if current == root:
            return True
        seen.add(current)
        parent = batons.get(current, {}).get("parent_workstream")
        current = str(parent) if parent is not None else None
    return False


def baton_rows(
    snapshot: Mapping[str, object],
    *,
    workstream: str | None = None,
    host: str | None = None,
    history: bool = False,
) -> list[dict[str, object]]:
    """One row per workstream: its baton, tmux session, and handoffs, or what damaged it."""
    snap = snapshot["store"]
    tmux = snapshot["tmux"]
    assert isinstance(snap, BatonSnapshot) and isinstance(tmux, Mapping)
    captured_at = str(snapshot["captured_at"])
    batons = {str(baton["workstream"]): baton for baton in snap.coordinator_batons}
    rows: list[dict[str, object]] = []
    for name, baton in batons.items():
        handoffs = [entry for entry in snap.handoffs if entry["workstream"] == name]
        rows.append(
            {
                **baton,
                "state": baton["status"],
                "tmux": tmux.get(name, _NONE),
                "handoffs": handoffs,
                "swaps": sum(1 for entry in handoffs if entry["trigger"] != "start"),
                "age": _age(baton["created_at"], captured_at),
                "error": None,
            }
        )
    for damaged in snap.damaged_workstreams:
        rows.append(
            {
                "workstream": damaged["workstream"],
                "state": "damaged",
                "status": "damaged",
                "host": None,
                "tmux": _NONE,
                "handoffs": [
                    entry for entry in snap.handoffs if entry["workstream"] == damaged["workstream"]
                ],
                "swaps": None,
                "age": _NONE,
                "error": damaged["error"],
            }
        )
    rows.sort(key=lambda row: str(row["workstream"]))
    return [
        row
        for row in rows
        if (history or row["state"] != "released")
        and (host is None or row["host"] == host)
        and (workstream is None or _under_workstream(batons, str(row["workstream"]), workstream))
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
    """The baton that a ``ws:<workstream>`` node stands for, if it has one."""
    if node.get("source") != "baton" or node.get("workstream") is None:
        return None
    if node["node_id"] != f"ws:{node['workstream']}":
        return None
    return next(
        (baton for baton in snap.coordinator_batons if baton["workstream"] == node["workstream"]),
        None,
    )


def node_detail(node: Mapping[str, object] | None, snapshot: Mapping[str, object]) -> str:
    """The detail pane's lines for one org node."""
    if node is None:
        return "no org node selected\nstart a coordinator with: portula coord"
    snap = snapshot["store"]
    assert isinstance(snap, BatonSnapshot)
    baton = _backing_baton(node, snap)
    generation = baton["generation"] if baton is not None else node.get("generation")
    lines = [
        f"id {node['node_id']} · source {node['source']}",
        f"role {node['role']} · status {node['status']} · finished {_when(node.get('finished_at'))}",
        f"parent {_shown(node.get('parent_node_id'))} · workstream {_shown(node.get('workstream'))}"
        f" · gen {_shown(generation)}",
        f"host {_shown(node.get('host'))} · session {_shown(node.get('session_id'))}"
        f" · agent {_shown(node.get('agent_id'))} · pid {_shown(node.get('pid'))}",
    ]
    if baton is not None and baton["status"] != "released":
        lines.append(f"attach {_attach_command(baton['workstream'])}")
    lines.append(f"label {_shown(node.get('label'))}")
    lines.append(f"created {_when(node['created_at'])} · updated {_when(node['updated_at'])}")
    return "\n".join(lines)


def baton_detail(row: Mapping[str, object] | None, snapshot: Mapping[str, object]) -> str:
    """The detail pane's lines for one workstream baton."""
    if row is None:
        return "no workstream selected\nstart a coordinator with: portula coord"
    if row["state"] == "damaged":
        return f"workstream {row['workstream']} · state damaged\n{row['error']}"
    handoffs = row["handoffs"]
    assert isinstance(handoffs, list)
    lines = [
        f"workstream {row['workstream']} · state {row['state']} · gen {row['generation']}"
        f" · host {row['host']} · mode {row['launch_mode']}",
        f"parent {_shown(row.get('parent_workstream'))} · session {_shown(row.get('session_id'))}",
        f"folder {_shown(row.get('start_dir'))}",
        f"tmux {row['tmux']} · socket {snapshot['tmux_socket']}"
        f" · session {tmux_session_name(str(row['workstream']))}",
    ]
    if row["state"] != "released":
        lines.append(f"attach {_attach_command(row['workstream'])}")
    lines.append(
        f"last handoff {_handoff_line(handoffs[-1], brief=True)}" if handoffs else "last handoff —"
    )
    lines.append(f"reason {_shown(row.get('reason'))}")
    return "\n".join(lines)


def baton_modal(workstream: str, snapshot: Mapping[str, object]) -> str:
    """Everything recorded about one workstream's baton, with its whole handoff log."""
    row = next(
        (row for row in baton_rows(snapshot, history=True) if row["workstream"] == workstream),
        None,
    )
    if row is None:
        return f"workstream {workstream} is no longer recorded"
    handoffs = row["handoffs"]
    assert isinstance(handoffs, list)
    if row["state"] == "damaged":
        lines = [f"workstream {workstream}", "state damaged", str(row["error"])]
    else:
        prompt = row.get("pending_prompt")
        previous = (
            f"{row['previous_host']}:{_shown(row.get('previous_session_id'))}"
            if row.get("previous_host")
            else _NONE
        )
        lines = [
            f"workstream {workstream}",
            f"state {row['state']} · generation {row['generation']} · host {row['host']}"
            f" · launch mode {row['launch_mode']}",
            f"parent workstream {_shown(row.get('parent_workstream'))}",
            f"session {_shown(row.get('session_id'))}",
            f"previous {previous}",
            f"folder {_shown(row.get('start_dir'))}",
            f"repository {_shown(row.get('start_repository'))}",
            f"pending prompt {f'yes ({len(str(prompt))} characters)' if prompt else 'no'}",
            f"reason {_shown(row.get('reason'))}",
            f"created {_when(row['created_at'])} · updated {_when(row['updated_at'])}",
            f"last handoff {_when(row.get('last_handoff_at'))}",
            "",
            f"tmux {row['tmux']} · socket {snapshot['tmux_socket']}"
            f" · session {tmux_session_name(workstream)}",
            f"attach {_attach_command(workstream)}"
            if row["state"] != "released"
            else f"start again with: portula coord --workstream {shlex.quote(workstream)}",
        ]
    lines += ["", f"Handoffs, oldest first ({len(handoffs)})"]
    lines += [f"  {_handoff_line(entry)}" for entry in handoffs] or ["  (none)"]
    return "\n".join(lines)


def node_modal(node_id: str, snapshot: Mapping[str, object]) -> str:
    """Everything recorded about one org node: its ancestors, children, and baton."""
    snap = snapshot["store"]
    assert isinstance(snap, BatonSnapshot)
    nodes = {str(node["node_id"]): node for node in snap.org_nodes}
    node = nodes.get(node_id)
    if node is None:
        return f"org node {node_id} is no longer recorded"

    def brief(other: Mapping[str, object]) -> str:
        line = f"  {other['node_id']} · {other['role']} · {other['status']}"
        return f"{line} · {_single_line(other['label'])}" if other.get("label") else line

    ancestors: list[Mapping[str, object]] = []
    seen = {node_id}
    parent = node.get("parent_node_id")
    while parent is not None and str(parent) in nodes and str(parent) not in seen:
        seen.add(str(parent))
        ancestors.append(nodes[str(parent)])
        parent = nodes[str(parent)].get("parent_node_id")
    children = [other for other in snap.org_nodes if other.get("parent_node_id") == node_id]

    lines = [node_detail(node, snapshot), "", "Ancestors, top first"]
    lines += [brief(other) for other in reversed(ancestors)] or ["  (none: this is a top-level node)"]
    lines += ["", f"Children ({len(children)})"]
    lines += [brief(other) for other in children] or ["  (none)"]
    baton = _backing_baton(node, snap)
    if baton is not None:
        lines += ["", "Baton", baton_modal(str(baton["workstream"]), snapshot)]
    return "\n".join(lines)


def chat_preview(view: Mapping[str, object]) -> str:
    """The org chart as ``portula org`` prints it for a chat: mobile cards, then Mermaid."""
    options = ""
    if view.get("workstream"):
        options += f" --workstream {shlex.quote(str(view['workstream']))}"
    if view.get("include_all"):
        options += " --all"
    return (
        f"portula org --format mobile{options}\n\n{render_org_mobile(view)}\n"
        f"portula org --format mermaid{options}\n\n{render_org_mermaid(view)}"
    )


def _cell(value: object, style: str | None = None) -> "Text":
    """Render one fixed-width table value with an explicit overflow marker."""
    return Text(str(value), style=style or "", no_wrap=True, overflow="ellipsis")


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
) -> list[int]:
    """Column widths for the table's size, with the flexible one fitted around a scrollbar."""
    widths = _column_widths(columns, growth, table.size.width)
    header_height = table.header_height if table.show_header else 0
    if table.size.width >= _COMPACT_TABLE_WIDTH and row_count + header_height > table.size.height:
        fixed = sum(widths) - widths[_FLEXIBLE_COLUMN] + 2 * table.cell_padding * len(widths)
        available = table.size.width - table.scrollbar_size_vertical
        widths[_FLEXIBLE_COLUMN] = max(1, min(widths[_FLEXIBLE_COLUMN], available - fixed))
    return widths


def build_app(
    store: BatonStore,
    *,
    env: Mapping[str, str],
    workstream: str | None = None,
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
            self.live = live  # ("node", node ID) or ("baton", workstream), re-read on refresh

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
            *DataTable.BINDINGS[1:],
        ]
        resize_callback: Callable[[], None] | None = None

        def on_resize(self, _event: Resize) -> None:
            if self.resize_callback is not None:
                self.call_after_refresh(self.resize_callback)

    class OrgApp(App):
        TITLE = "portula"
        CSS = frame.CSS + f"""
        #org {{ height: 1fr; }}
        #batons {{ height: 1fr; display: none; }}
        #detail {{ height: {_DETAIL_LINES}; min-height: {_DETAIL_LINES}; max-height: {_DETAIL_LINES}; }}
        #status {{ height: auto; max-height: 2; }}
        """
        ENABLE_COMMAND_PALETTE = False
        BINDINGS = [
            Binding("v", "view", "view"),
            Binding("h", "history", "history"),
            Binding("w", "workstream", "workstream"),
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
            self._workstream_filter = workstream
            self._role_filter: str | None = None
            self._host_filter: str | None = None
            self._known_workstreams: set[str] = {workstream} if workstream else set()
            self._snapshot: dict[str, object] | None = None
            self._org_view: dict[str, object] | None = None
            self._org_rows: dict[str, dict[str, object]] = {}
            self._baton_rows: dict[str, dict[str, object]] = {}
            self._subjects = {"org": "PORTULA │ ORG │ loading", "batons": "PORTULA │ BATONS │ loading"}
            self._message = "reading …"
            self._read_error: str | None = None
            self._reading = False
            self._refresh_pending = False
            self._refresh_timer = None

        def compose(self) -> ComposeResult:
            with Vertical():
                yield Static(self._subjects["org"], markup=False, classes="subject", id="subject")
                yield RunTable(id="org", cursor_type="row")
                yield RunTable(id="batons", cursor_type="row")
                yield Static("", markup=False, classes="detail-rule", id="rule")
                yield Static("reading the store …", markup=False, classes="detail", id="detail")
                yield Static(self._message, markup=False, classes="status", id="status")
            yield Footer()

        def on_mount(self) -> None:
            for name, columns, growth in (
                ("org", _ORG_COLUMNS, _ORG_GROWTH),
                ("batons", _BATON_COLUMNS, _BATON_GROWTH),
            ):
                table = self.query_one(f"#{name}", RunTable)
                table.resize_callback = self._render_resized_table
                table.cell_padding = 1
                widths = _column_widths(columns, growth, table.size.width)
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
        ) -> None:
            selected = self._cursor_key(table)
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
                order_by = columns[_FLEXIBLE_COLUMN].key
                positions = {
                    id(table.get_cell(key, order_by)): index for index, key in enumerate(desired)
                }
                table.sort(order_by, key=lambda value: positions[id(value)])
            if selected in rendered:
                table.move_cursor(row=desired.index(selected), scroll=False)
            # A structural change can make the cursor watcher scroll the selection into view
            # once dimensions settle; put the user's viewport back after that.
            table.call_after_refresh(
                table.scroll_to,
                x=viewport[0],
                y=viewport[1],
                animate=False,
                force=True,
                immediate=True,
            )

        def _render_snapshot(self) -> None:
            snapshot = self._snapshot
            assert snapshot is not None
            snap = snapshot["store"]
            assert isinstance(snap, BatonSnapshot)
            captured_at = str(snapshot["captured_at"])
            self._known_workstreams.update(str(b["workstream"]) for b in snap.coordinator_batons)
            self._known_workstreams.update(d["workstream"] for d in snap.damaged_workstreams)
            self._known_workstreams.update(
                str(n["workstream"]) for n in snap.org_nodes if n.get("workstream") is not None
            )
            problem = ""
            try:
                view = build_org_view(
                    store,
                    workstream=self._workstream_filter,
                    include_all=self._show_history,
                    now=captured_at,
                    snapshot=snap,
                )
            except PortulaError as exc:
                view, problem = None, f"org chart unavailable · {exc} · "
            self._org_view = view
            nodes = (
                org_rows(view, role=self._role_filter, host=self._host_filter)
                if view is not None
                else []
            )
            self._org_rows = {str(node["node_id"]): node for node in nodes}
            org_table = self.query_one("#org", DataTable)
            org_widths = _fitted_widths(org_table, _ORG_COLUMNS, _ORG_GROWTH, len(nodes))
            full_roles = org_widths[1] >= _FULL_ROLE_WIDTH
            self._reconcile(
                org_table,
                org_widths,
                {
                    str(node["node_id"]): (
                        _cell(node["status"], _STATE_STYLES.get(str(node["status"]))),
                        _cell(
                            node["role"]
                            if full_roles
                            else MOBILE_ROLE_SHORT.get(str(node["role"]), node["role"])
                        ),
                        _cell(_shown(node.get("host"))),
                        _cell(_shown(node.get("workstream"))),
                        _number_cell(_shown(node.get("generation"))),
                        _cell(f"{node['tree']}{node['node_id']}"),
                        _cell(_shown(node.get("label"))),
                        _cell(node["age"]),
                    )
                    for node in nodes
                },
            )

            batons = baton_rows(
                snapshot,
                workstream=self._workstream_filter,
                host=self._host_filter,
                history=self._show_history,
            )
            self._baton_rows = {str(row["workstream"]): row for row in batons}
            baton_table = self.query_one("#batons", DataTable)
            baton_widths = _fitted_widths(baton_table, _BATON_COLUMNS, _BATON_GROWTH, len(batons))
            self._reconcile(
                baton_table,
                baton_widths,
                {
                    str(row["workstream"]): (
                        _cell(row["state"], _STATE_STYLES.get(str(row["state"]))),
                        _cell(row["workstream"]),
                        _cell(_shown(row.get("parent_workstream"))),
                        _cell(_shown(row.get("host"))),
                        _number_cell(_shown(row.get("generation"))),
                        _cell(row["tmux"], _TMUX_STYLES.get(str(row["tmux"]))),
                        _cell(_tail(_shown(row.get("start_dir")), baton_widths[_FLEXIBLE_COLUMN])),
                        _number_cell(_shown(row.get("swaps"))),
                        _cell(row["age"]),
                    )
                    for row in batons
                },
            )

            workstream_text = self._workstream_filter or "all workstreams"
            host_text = self._host_filter or "all hosts"
            self._subjects["org"] = (
                f"PORTULA │ ORG │ {sum(1 for n in nodes if n['status'] == 'active')} active · "
                f"{sum(1 for n in nodes if n['status'] == 'waiting')} waiting · "
                f"{workstream_text} · {self._role_filter or 'all roles'} · {host_text} · "
                f"history {'shown · h hide' if self._show_history else 'hidden · h show'} · v batons"
            )
            total = len(snap.coordinator_batons)
            opened = sum(1 for b in snap.coordinator_batons if b["status"] != "released")
            self._subjects["batons"] = (
                f"PORTULA │ BATONS │ {opened} open · {total} total · {workstream_text} · "
                f"{host_text} · history {'shown' if self._show_history else 'hidden'} · v org"
            )
            damaged = len(snap.damaged_workstreams)
            warning = (
                f"{damaged} damaged {'workstream' if damaged == 1 else 'workstreams'} · "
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

        def _update_status(self) -> None:
            self.query_one("#status", Static).update(self._read_error or self._message)

        def _update_subject(self) -> None:
            self.query_one("#subject", Static).update(self._subjects[self._view])

        def _selected_node(self) -> dict[str, object] | None:
            key = self._cursor_key(self.query_one("#org", DataTable))
            return self._org_rows.get(key) if key else None

        def _selected_baton(self) -> dict[str, object] | None:
            key = self._cursor_key(self.query_one("#batons", DataTable))
            return self._baton_rows.get(key) if key else None

        def _update_detail(self) -> None:
            snapshot = self._snapshot
            if snapshot is None:
                return
            if self._view == "org":
                node = self._selected_node()
                rule = f"── {node['role']} · {node['node_id']}" if node else "── no org node selected"
                detail = node_detail(node, snapshot)
            else:
                row = self._selected_baton()
                rule = f"── workstream {row['workstream']}" if row else "── no workstream selected"
                detail = baton_detail(row, snapshot)
            self.query_one("#rule", Static).update(rule)
            self.query_one("#detail", Static).update(detail)
            if isinstance(self.screen, Show) and self.screen.live is not None:
                kind, key = self.screen.live
                self.screen.update_body(
                    node_modal(key, snapshot) if kind == "node" else baton_modal(key, snapshot)
                )

        def on_data_table_row_highlighted(self, _event: DataTable.RowHighlighted) -> None:
            if self.is_running:
                self._update_detail()

        def on_data_table_row_selected(self, event: DataTable.RowSelected) -> None:
            # Enter belongs to the focused table; this event is the single activation boundary.
            snapshot = self._snapshot
            if snapshot is None:
                return
            if event.data_table.id == "org":
                node = self._selected_node()
                if node is not None:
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
                    name = str(row["workstream"])
                    self.push_screen(
                        Show(
                            f"Workstream {name}",
                            baton_modal(name, snapshot),
                            wide=True,
                            live=("baton", name),
                        )
                    )

        # Keys.

        def check_action(self, action: str, parameters: tuple[object, ...]) -> bool | None:
            # Batons have no role.
            return self._view == "org" if action == "role" else True

        def action_view(self) -> None:
            self._view = "batons" if self._view == "org" else "org"
            for name in ("org", "batons"):
                table = self.query_one(f"#{name}", RunTable)
                table.display = self._view == name
                if self._view == name:
                    table.focus()
            self.refresh_bindings()
            self._update_subject()
            self._update_detail()

        def action_history(self) -> None:
            self._show_history = not self._show_history
            if self._snapshot is not None:
                self._render_snapshot()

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

        def action_workstream(self) -> None:
            self._pick(
                "Workstream filter",
                "All workstreams",
                sorted(self._known_workstreams, key=str.casefold),
                "_workstream_filter",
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
            self.push_screen(
                Show(
                    "Keys",
                    "\n".join(
                        f"{key:<7}{meaning}"
                        for key, meaning in (
                            ("v, tab", "switch between the org chart and the batons"),
                            ("enter", "everything about the selected row"),
                            ("h", f"{history} finished and released history"),
                            ("w", "workstream filter"),
                            ("f", "role filter (org chart)"),
                            ("o", "host filter"),
                            ("m", "the org chart for a chat: mobile and Mermaid"),
                            ("r", "read the store now"),
                            ("?", "these keys"),
                            ("q", "quit"),
                        )
                    )
                    + "\n\nThe view only reads. Change the org chart with `portula org`,"
                    + "\nand batons with `portula coord` and `portula handoff`.",
                )
            )

    return OrgApp()


def run(
    store: BatonStore,
    *,
    env: Mapping[str, str],
    workstream: str | None = None,
    refresh_interval: float = 1.0,
    now: str | None = None,
    stream: TextIO | None = None,
) -> int:
    """Run the view until the user quits; without Textual, say so and return 2."""
    if App is None:
        print(_MISSING, file=stream if stream is not None else sys.stderr)
        return 2
    build_app(
        store, env=env, workstream=workstream, refresh_interval=refresh_interval, now=now
    ).run()
    return 0


__all__ = [
    "baton_detail",
    "baton_modal",
    "baton_rows",
    "build_app",
    "chat_preview",
    "node_detail",
    "node_modal",
    "org_rows",
    "read_snapshot",
    "run",
]
