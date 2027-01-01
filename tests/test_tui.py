"""Headless tests of `portula tui`: the org chart, the batons, their filters, and their modals."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from contextlib import closing
import io
import os
from pathlib import Path
import sqlite3
import threading

import pytest
from textual.widgets import DataTable, Input, OptionList, Static

from portula import process, tui
from portula.cli import main as cli_main
from portula.config import load_config
from portula.store import BatonStore
from test_coord_handoff import fake_tmux_bin, init_git_repo, write_executable  # noqa: F401 (autouse fake_tmux_bin)

SIZES = [(100, 32), (80, 24)]
NOW = "2026-12-20T15:00:00Z"
# The layers in tree order: a portfolio, its project and child coordinators,
# then an epic with a worker and a reviewer.
TREE = [
    ("pf:all", "portfolio-coordinator", ""),
    ("pj:portula", "project-coordinator", "└─ "),
    ("baton:ops", "portfolio-coordinator", "   └─ "),
    ("baton:ops-api", "project-coordinator", "      └─ "),
    ("epic:19", "epic-coordinator", "         └─ "),
    ("leaf:21", "leaf-worker", "            ├─ "),
    ("rev:21", "reviewer", "            └─ "),
]


def store_for(path: Path) -> BatonStore:
    return BatonStore(load_config(start_dir=path).roots)


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    return init_git_repo(tmp_path / "repo")


@pytest.fixture
def store(repo: Path) -> BatonStore:
    """A store with every layer, a finished worker, a released baton, and one handoff."""
    store = store_for(repo)
    register = store.upsert_org_node
    register(node_id="pf:all", role="portfolio-coordinator", host="claude", now="2026-12-20T12:00:00Z")
    register(
        node_id="pj:portula", role="project-coordinator", parent_node_id="pf:all", host="claude",
        label="portula releases", now="2026-12-20T12:01:00Z",
    )
    store.start_baton(
        name="ops", host="claude", start_dir=repo, session_id="claude-ops-1", status="active",
        now="2026-12-20T12:02:00Z",
    )
    store.update_org_node("baton:ops", parent_node_id="pj:portula", now="2026-12-20T12:02:30Z")
    store.start_baton(
        name="ops-api", host="codex", start_dir=repo, parent_name="ops",
        now="2026-12-20T12:03:00Z",
    )
    register(
        node_id="epic:19", role="epic-coordinator", parent_node_id="baton:ops-api", host="agy",
        label="Org chart epic", now="2026-12-20T12:04:00Z",
    )
    register(
        node_id="leaf:21", role="leaf-worker", parent_node_id="epic:19", host="codex",
        session_id="codex-leaf-21", pid=4242, label="Issue #21 TUI", now="2026-12-20T12:05:00Z",
    )
    register(
        node_id="rev:21", role="reviewer", parent_node_id="epic:19", host="claude",
        status="waiting", now="2026-12-20T12:06:00Z",
    )
    register(
        node_id="leaf:20", role="leaf-worker", parent_node_id="epic:19", host="codex",
        status="done", label="Issue #20 hierarchy", now="2026-12-20T12:07:00Z",
    )
    store.start_baton(
        name="old", host="agy", start_dir=repo, session_id="agy-old", status="active",
        now="2026-12-20T12:08:00Z",
    )
    store.release_baton(name="old", reason="finished", now="2026-12-20T12:09:00Z")
    store.handoff_baton(
        name="ops", to_host="codex", reason="claude ran low", trigger="low-credit",
        now="2026-12-20T12:10:00Z",
    )
    return store


def build(store: BatonStore, **options: object):
    options.setdefault("refresh_interval", 3600.0)
    options.setdefault("now", NOW)
    return tui.build_app(store, env=dict(os.environ), **options)


async def until(pilot, condition: Callable[[], object], *, what: str) -> None:
    """Let the app run until *condition* holds; reads finish on another thread."""
    for _ in range(400):
        await pilot.pause()
        if condition():
            return
        await asyncio.sleep(0.01)
    raise AssertionError(f"timed out waiting for {what}")


async def loaded(pilot) -> None:
    await until(pilot, lambda: pilot.app._snapshot is not None, what="the first read")
    await pilot.pause()


async def opened(pilot) -> None:
    """Wait for the first read, then expand the whole org chart."""
    await loaded(pilot)
    await pilot.press("E")
    await pilot.pause()


async def refresh(pilot) -> None:
    """Press `r` and wait for the read it starts."""
    before = pilot.app._snapshot
    await pilot.press("r")
    await until(pilot, lambda: pilot.app._snapshot is not before, what="a refresh")
    await pilot.pause()


def text(app, selector: str) -> str:
    return str(app.screen.query_one(selector, Static).content)


def column(app, table_id: str, label: str) -> list[str]:
    table = app.query_one(f"#{table_id}", DataTable)
    index = [str(c.label) for c in table.ordered_columns].index(label)
    return [table.get_row(row.key)[index].plain for row in table.ordered_rows]


def screen_lines(app) -> list[str]:
    comp = app.screen._compositor
    return [strip.text for strip in comp.render_strips(comp.size)]


def rendered_table_column(app, table_id: str, label: str) -> list[str]:
    """Return the actual visible terminal cell slices rendered on screen for *label*."""
    table = app.query_one(f"#{table_id}", DataTable)
    lines = screen_lines(app)
    x_offset = table.region.x - int(table.scroll_x)
    col_start = x_offset
    col_width = 0
    for col in table.ordered_columns:
        render_w = col.get_render_width(table)
        if str(col.label) == label:
            col_start += table.cell_padding
            col_width = col.width
            break
        col_start += render_w
    else:
        raise KeyError(label)

    header_h = table.header_height if table.show_header else 0
    cells: list[str] = []
    for row_idx in range(table.row_count):
        screen_y = table.region.y + header_h + row_idx - int(table.scroll_y)
        if table.region.y + header_h <= screen_y < table.region.y + table.region.height:
            line = lines[screen_y]
            cells.append(line[col_start : col_start + col_width].rstrip())
    return cells


def rendered_region_text(app, selector: str) -> str:
    """Return the actual terminal text rendered inside *selector*'s on-screen viewport."""
    widget = app.screen.query_one(selector)
    reg = widget.region
    lines = screen_lines(app)
    clipped = [
        lines[y][reg.x : reg.x + reg.width].rstrip()
        for y in range(reg.y, min(len(lines), reg.y + reg.height))
    ]
    return "\n".join(clipped)


def keys(app, table_id: str) -> list[str]:
    return [str(row.key.value) for row in app.query_one(f"#{table_id}", DataTable).ordered_rows]


def selected(app, table_id: str) -> str:
    table = app.query_one(f"#{table_id}", DataTable)
    return str(table.coordinate_to_cell_key(table.cursor_coordinate).row_key.value)


def files_under(path: Path) -> list[Path]:
    return sorted(path.rglob("*")) if path.exists() else []


async def pick(pilot, key: str, typed: str) -> None:
    """Open a filter picker with *key*, narrow it by typing, and apply the first match."""
    await pilot.press(key)
    await pilot.pause()
    assert pilot.app.screen.query_one("#filter-picker") is not None
    for character in typed:
        await pilot.press(character)
    await pilot.pause()
    await pilot.press("enter")
    await pilot.pause()


@pytest.mark.asyncio
@pytest.mark.parametrize("size", SIZES)
async def test_a_missing_store_is_shown_empty_and_is_not_created(
    repo: Path, size: tuple[int, int]
) -> None:
    store = store_for(repo)
    state_root = store.roots.state_root
    assert not state_root.exists()

    app = build(store)
    async with app.run_test(size=size) as pilot:
        await loaded(pilot)
        assert keys(app, "org") == [] and keys(app, "batons") == []
        assert "PORTULA │ ORG │ 0 active · 0 waiting" in text(app, "#subject")
        assert "history hidden · h show" in text(app, "#subject")
        assert "no org node selected" in text(app, "#detail")
        assert f"{state_root} · batons 0/0 open · read {NOW}" == text(app, "#status")

        await pilot.press("v")
        await pilot.pause()
        assert "PORTULA │ BATONS │ 0 open · 0 total" in text(app, "#subject")
        assert "no baton selected" in text(app, "#detail")
        await pilot.press("enter")  # nothing is selected, so nothing opens
        await pilot.press("m")
        await pilot.pause()
        assert "(no active org nodes)" in text(app, "#show-body")
        await pilot.press("escape")
        await pilot.press("h", "r")
        await pilot.pause()
    assert not state_root.exists(), files_under(state_root)


@pytest.mark.asyncio
@pytest.mark.parametrize("size", SIZES)
async def test_org_chart_draws_every_layer_as_a_tree_and_refreshes_in_place(
    store: BatonStore, size: tuple[int, int], monkeypatch: pytest.MonkeyPatch
) -> None:
    def no_clear(self, columns: bool = False):
        raise AssertionError("a refresh must not clear the table")

    monkeypatch.setattr(DataTable, "clear", no_clear)
    monkeypatch.setattr(process, "is_pid_alive", lambda _pid: True)
    app = build(store)
    async with app.run_test(size=size) as pilot:
        await opened(pilot)
        table = app.query_one("#org", DataTable)
        assert [str(c.label) for c in table.ordered_columns] == [
            "STATE", "PROJECT", "ROLE", "HOST", "BATON", "GEN", "NODE", "LABEL", "AGE",
        ]
        assert keys(app, "org") == [node_id for node_id, _role, _tree in TREE]
        assert column(app, "org", "PROJECT") == ["—"] * 7
        assert [f"{r['tree']}{r['node_id']}" for r in tui.org_rows(app._org_view)] == [
            f"{tree}{node_id}" for node_id, _role, tree in TREE
        ]
        expected_initial_nodes = (
            [
                "▼ pf:all",
                "└─ ▼ pj:portula",
                "   └─ ▼ baton:ops",
                    "  └─▼baton:ops-api",
                    "   └─▼epic:19",
                    "    ├─leaf:21",
                    "    └─rev:21",
            ]
            if size[0] >= 100
            else [
                "▼ pf:all",
                "└─▼pj:portula",
                " └─▼baton:ops",
                    "  └─▼ops-api",
                    "   └─▼epic:19",
                    "    ├─leaf:21",
                    "    └─rev:21",
            ]
        )
        assert column(app, "org", "NODE") == expected_initial_nodes
        assert rendered_table_column(app, "org", "NODE") == expected_initial_nodes
        # The epic coordinator is under its project coordinator, so the full tree is valid.
        assert column(app, "org", "STATE") == ["active", "active", "active", "active", "active", "active", "waiting"]
        assert column(app, "org", "HOST") == ["claude", "claude", "codex", "codex", "agy", "codex", "claude"]
        assert column(app, "org", "BATON") == ["—", "—", "ops", "ops-api", "ops-api", "ops-api", "ops-api"]
        assert column(app, "org", "GEN") == ["—", "—", "2", "1", "—", "—", "—"]
        assert column(app, "org", "AGE") == ["3h", "2h", "2h", "2h", "2h", "2h", "2h"]
        assert column(app, "org", "LABEL")[5] == "Issue #21 TUI"
        # Every column fits beside the others: nothing scrolls sideways from 80 columns up.
        assert table.virtual_size.width <= table.size.width
        assert "PORTULA │ ORG │ 6 active · 1 waiting · all batons · all projects · all roles · all hosts" in text(app, "#subject")
        assert text(app, "#subject").endswith("history hidden · h show · v batons")

        # The detail pane follows the cursor.
        assert "id pf:all · source cli" in text(app, "#detail")
        await pilot.press("down", "down")
        await pilot.pause()
        detail = text(app, "#detail")
        assert "── portfolio-coordinator · baton:ops" == text(app, "#rule")
        assert "id baton:ops · source baton" in detail
        assert "role portfolio-coordinator · status active · finished —" in detail
        assert "project — · baton ops · gen 2 · pid —" in detail
        assert "parent pj:portula · children 1" in detail
        assert "lineage pf:all → pj:portula" in detail
        assert "attach portula attach --name ops" in detail
        await pilot.press("down", "down", "down")
        await pilot.pause()
        detail = text(app, "#detail")
        assert selected(app, "org") == "leaf:21"
        assert "project — · baton ops-api · gen — · pid 4242" in detail
        assert "host codex · session codex-leaf-21 · agent —" in detail
        assert "label Issue #21 TUI" in detail
        assert "created 2026-12-20T12:05:00Z · updated 2026-12-20T12:05:00Z" in detail
        assert "attach" not in detail

        # Another process changes the store: a node joins above the cursor, one finishes below
        # it, and the selected one is relabelled. The rows change in place around the cursor.
        kept = {key: table.get_row(key)[6] for key in ("pf:all", "baton:ops")}
        store.upsert_org_node(
            node_id="epic:18", role="epic-coordinator", parent_node_id="baton:ops-api", host="agy",
            now="2026-12-20T12:03:30Z",
        )
        store.finish_org_node("rev:21", now="2026-12-20T14:00:00Z")
        store.update_org_node("leaf:21", label="Issue #21 TUI and tests", status="waiting")
        await refresh(pilot)
        expected_refreshed_nodes = (
            [
                "▼ pf:all",
                "└─ ▼ pj:portula",
                "   └─ ▼ baton:ops",
                "  └─▼baton:ops-api",
                    "         ├─ epic:18",
                "   └─▼epic:19",
                "    └─leaf:21",
            ]
            if size[0] >= 100
            else [
                "▼ pf:all",
                "└─▼pj:portula",
                " └─▼baton:ops",
                "  └─▼ops-api",
                "   ├─epic:18",
                "   └─▼epic:19",
                "    └─leaf:21",
            ]
        )
        assert column(app, "org", "NODE") == expected_refreshed_nodes
        assert rendered_table_column(app, "org", "NODE") == expected_refreshed_nodes
        assert selected(app, "org") == "leaf:21"
        assert all(table.get_row(key)[6] is cell for key, cell in kept.items())
        assert "label Issue #21 TUI and tests" in text(app, "#detail")
        assert "role leaf-worker · status waiting · finished —" in text(app, "#detail")
        assert "6 active · 1 waiting" in text(app, "#subject")  # epic:18 joined, rev:21 left


@pytest.mark.asyncio
async def test_a_refresh_keeps_the_scrolled_viewport_and_fits_a_scrollbar(store: BatonStore) -> None:
    for number in range(40):
        store.upsert_org_node(
            node_id=f"leaf:extra-{number:02d}", role="leaf-worker", parent_node_id="epic:19",
            label="a label long enough to need all of the flexible column and more",
            now=f"2026-12-20T13:{number:02d}:00Z",
        )
    app = build(store)
    async with app.run_test(size=(80, 24)) as pilot:
        await opened(pilot)
        table = app.query_one("#org", DataTable)
        assert table.row_count == 47 and table.max_scroll_y > 0
        assert table.max_scroll_x == 0, "LABEL leaves room for the vertical scrollbar"
        await pilot.press(*["down"] * 30)
        await pilot.pause()
        key, viewport = selected(app, "org"), (table.scroll_x, table.scroll_y)
        assert viewport[1] > 0

        store.upsert_org_node(node_id="pf:other", role="portfolio-coordinator", now="2026-12-20T11:00:00Z")
        store.finish_org_node("leaf:extra-00")
        await refresh(pilot)
        await pilot.pause()
        assert keys(app, "org")[0] == "pf:other" and "leaf:extra-00" not in keys(app, "org")
        assert selected(app, "org") == key
        assert (table.scroll_x, table.scroll_y) == viewport

        # A wider terminal gives LABEL the room, and a narrower one takes it back.
        narrow = table.ordered_columns[7].width
        await pilot.resize_terminal(120, 30)
        await pilot.pause()
        await pilot.pause()
        assert table.ordered_columns[7].width > narrow and table.max_scroll_x == 0
        assert selected(app, "org") == key


@pytest.mark.asyncio
async def test_the_store_is_read_on_a_timer_and_never_on_the_event_loop(
    store: BatonStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    loop_thread = threading.current_thread()
    gate = threading.Event()
    gate.set()
    running = 0
    most = 0
    readers: list[str] = []
    real_read = tui.read_snapshot

    def read(*args: object, **kwargs: object):
        nonlocal running, most
        running += 1
        most = max(most, running)
        readers.append(threading.current_thread().name)
        try:
            assert threading.current_thread() is not loop_thread
            assert gate.wait(10)
            return real_read(*args, **kwargs)
        finally:
            running -= 1

    monkeypatch.setattr(tui, "read_snapshot", read)
    app = build(store, refresh_interval=0.05)
    async with app.run_test(size=(100, 32)) as pilot:
        await loaded(pilot)
        # Without a key, the next read shows what another process registered.
        store.upsert_org_node(node_id="pf:later", role="portfolio-coordinator", now="2026-12-20T14:00:00Z")
        await until(pilot, lambda: "pf:later" in keys(app, "org"), what="the periodic read")

        # While one read is held up, the keyboard still works and no second read starts.
        gate.clear()
        await until(pilot, lambda: running == 1, what="a read to start")
        count = len(readers)
        await pilot.press("r", "r", "v")
        await pilot.pause()
        await asyncio.sleep(0.2)
        assert "PORTULA │ BATONS" in text(app, "#subject")
        assert (running, len(readers)) == (1, count)
        gate.set()
        # The `r` pressed meanwhile is not lost: one more read follows the held one at once.
        await until(pilot, lambda: len(readers) > count, what="the pending refresh")
    assert most == 1
    assert set(readers) == {"portula-tui-io"}


@pytest.mark.asyncio
async def test_a_store_that_cannot_be_read_is_reported_and_the_last_rows_stay(
    store: BatonStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = build(store)
    async with app.run_test(size=(100, 32)) as pilot:
        await loaded(pilot)
        shown = keys(app, "org")

        def fail(*args: object, **kwargs: object):
            raise tui.PortulaError("state: timed out waiting for another portula process")

        monkeypatch.setattr(tui, "read_snapshot", fail)
        await pilot.press("r")
        await until(pilot, lambda: "unavailable" in text(app, "#status"), what="the failure")
        await pilot.resize_terminal(90, 30)  # redrawing the last rows keeps the report
        await pilot.pause()
        assert text(app, "#status") == "unavailable · state: timed out waiting for another portula process"
        assert keys(app, "org") == shown


@pytest.mark.asyncio
@pytest.mark.parametrize("size", SIZES)
async def test_history_and_the_baton_role_and_host_filters(
    store: BatonStore, size: tuple[int, int]
) -> None:
    app = build(store)
    async with app.run_test(size=size) as pilot:
        await opened(pilot)
        assert "leaf:20" not in keys(app, "org") and "baton:old" not in keys(app, "org")

        await pilot.press("h")
        await pilot.pause()
        assert "history shown · h hide" in text(app, "#subject")
        assert {"leaf:20", "baton:old"} <= set(keys(app, "org"))
        states = dict(zip(keys(app, "org"), column(app, "org", "STATE")))
        assert (states["leaf:20"], states["baton:old"]) == ("done", "released")
        await pilot.press("h")
        await pilot.pause()
        assert "leaf:20" not in keys(app, "org")

        # Role: the matching nodes stay with the ancestors that connect them.
        await pilot.press("f")
        await pilot.pause()
        options = app.screen.query_one("#filter-options", OptionList)
        assert [str(options.get_option_at_index(i).prompt) for i in range(options.option_count)] == [
            "All roles", "portfolio-coordinator", "project-coordinator", "epic-coordinator",
            "leaf-worker", "reviewer",
        ]
        await pilot.press("escape")
        await pilot.pause()
        assert len(keys(app, "org")) == 7, "Esc keeps the current filter"
        await pick(pilot, "f", "review")
        expected_reviewer_nodes = (
            ["▼ pf:all", "└─ ▼ pj:portula", "   └─ ▼ baton:ops", "  └─▼baton:ops-api", "   └─▼epic:19", "    └─rev:21"]
            if size[0] >= 100
            else ["▼ pf:all", "└─▼pj:portula", " └─▼baton:ops", "  └─▼ops-api", "   └─▼epic:19", "    └─rev:21"]
        )
        assert column(app, "org", "NODE") == expected_reviewer_nodes
        assert rendered_table_column(app, "org", "NODE") == expected_reviewer_nodes
        assert "all batons · all projects · reviewer · all hosts" in text(app, "#subject")
        assert "5 active · 1 waiting" in text(app, "#subject")
        await pick(pilot, "f", "all")
        assert len(keys(app, "org")) == 7

        # Host.
        await pick(pilot, "o", "agy")
        assert keys(app, "org") == ["pf:all", "pj:portula", "baton:ops", "baton:ops-api", "epic:19"]
        assert "all roles · agy" in text(app, "#subject")
        await pilot.press("o")
        await pilot.pause()
        options = app.screen.query_one("#filter-options", OptionList)
        assert [str(options.get_option_at_index(i).prompt) for i in range(options.option_count)] == [
            "All hosts", "agy", "claude", "codex",
        ]
        assert options.highlighted == 1, "the picker opens on the current filter"
        await pilot.press("tab", "up", "enter")  # Tab reaches the choices
        await pilot.pause()
        assert len(keys(app, "org")) == 7

        # Baton: its subtree, as `portula org --baton` scopes it.
        await pilot.press("b")
        await pilot.pause()
        options = app.screen.query_one("#filter-options", OptionList)
        assert [str(options.get_option_at_index(i).prompt) for i in range(options.option_count)] == [
            "All batons", "old", "ops", "ops-api",
        ]
        assert app.screen.query_one("#filter-query", Input).has_focus
        await pilot.press("escape")
        await pick(pilot, "b", "ops-a")
        assert keys(app, "org") == ["baton:ops-api", "epic:19", "leaf:21", "rev:21"]
        assert "3 active · 1 waiting · ops-api · all projects · all roles" in text(app, "#subject")

        # All three filters reach the batons.
        await pilot.press("v")
        await pilot.pause()
        assert keys(app, "batons") == ["ops-api"]
        assert "ops-api · all roles · all hosts · history hidden · v completed" in text(app, "#subject")
        await pick(pilot, "b", "all")
        assert keys(app, "batons") == ["ops", "ops-api"]
        await pick(pilot, "f", "project")
        assert keys(app, "batons") == ["ops-api"]
        assert "all batons · project-coordinator · all hosts" in text(app, "#subject")
        await pick(pilot, "f", "all")
        await pilot.press("h")
        await pilot.pause()
        assert keys(app, "batons") == ["old", "ops", "ops-api"]
        assert "history shown · v completed" in text(app, "#subject")
        await pick(pilot, "o", "codex")
        assert keys(app, "batons") == ["ops", "ops-api"]


@pytest.mark.asyncio
async def test_the_baton_option_scopes_the_view_from_the_start(store: BatonStore) -> None:
    app = build(store, baton="ops-api", now="2026-12-20T15:00:00.123456Z")
    async with app.run_test(size=(100, 32)) as pilot:
        await loaded(pilot)
        assert keys(app, "org") == ["baton:ops-api", "epic:19"]
        assert text(app, "#status").endswith("· read 2026-12-20T15:00:00Z"), "times are shown to the second"
        assert "3 active · 1 waiting · ops-api" in text(app, "#subject")
        await pilot.press("b")
        await pilot.pause()
        assert app.screen.query_one("#filter-options", OptionList).highlighted == 3


LISTING_TMUX = """
import sys
if "list-sessions" in sys.argv:
    tag = "ops".encode().hex()
    print("portula-ops 0 " + tag)
    print("portula-ops-api 1 " + "ops-api".encode().hex())
    print("portula-shared 0 " + tag)
    sys.exit(0)
sys.exit(1)
"""


@pytest.mark.asyncio
@pytest.mark.parametrize("size", SIZES)
@pytest.mark.skipif(os.name == "nt", reason="expects tmux session states from a POSIX script")
async def test_batons_view_lists_every_baton_with_its_tmux_session_and_handoffs(
    store: BatonStore, repo: Path, fake_tmux_bin: Path, size: tuple[int, int]  # noqa: F811
) -> None:
    write_executable(fake_tmux_bin / "tmux", LISTING_TMUX)
    store.start_baton(name="shared", host="agy", start_dir=repo, now="2026-12-20T12:30:00Z")
    store.start_baton(name="idle", host="agy", start_dir=repo, now="2026-12-20T12:31:00Z")
    # A record that this release cannot use: the others are still listed.
    store.start_baton(name="broken", host="agy", start_dir=repo, now="2026-12-20T12:32:00Z")
    with closing(sqlite3.connect(store.db_path)) as conn:
        conn.execute("PRAGMA ignore_check_constraints = ON")
        conn.execute("UPDATE coordinator_baton SET generation = 0 WHERE name = 'broken'")
        conn.commit()
    app = build(store, refresh_interval=0.05)
    async with app.run_test(size=size) as pilot:
        await loaded(pilot)
        org = app.query_one("#org", DataTable)
        batons = app.query_one("#batons", DataTable)
        assert org.display and not batons.display
        await pilot.press("v")
        await pilot.pause()
        assert batons.display and batons.has_focus and not org.display
        assert [str(c.label) for c in batons.ordered_columns] == [
            "STATE", "BATON", "ROLE", "PARENT", "HOST", "GEN", "TMUX", "FOLDER", "SWAPS", "AGE",
        ]
        assert keys(app, "batons") == ["broken", "idle", "ops", "ops-api", "shared"]
        assert column(app, "batons", "STATE") == [
            "damaged", "pending_launch", "pending_launch", "pending_launch", "pending_launch",
        ]
        full = ["—", *["portfolio-coordinator"] * 2, "project-coordinator", "portfolio-coordinator"]
        short = ["—", "portfolio-coord", "portfolio-coord", "project-coord", "portfolio-coord"]
        assert column(app, "batons", "ROLE") in (full, short)
        assert column(app, "batons", "PARENT") == ["—", "—", "—", "ops", "—"]
        assert column(app, "batons", "HOST") == ["—", "agy", "codex", "codex", "agy"]
        assert column(app, "batons", "GEN") == ["—", "1", "2", "1", "1"]
        # `shared` runs under a session that was started for another baton.
        assert column(app, "batons", "TMUX") == ["—", "absent", "alive", "dead", "—"]
        assert column(app, "batons", "SWAPS") == ["—", "0", "1", "0", "0"]
        assert column(app, "batons", "AGE") == ["—", "2h", "2h", "2h", "2h"]
        folder = column(app, "batons", "FOLDER")[2]
        assert folder == str(repo) or (folder.startswith("…") and str(repo).endswith(folder[1:]))
        assert batons.virtual_size.width <= batons.size.width
        assert "PORTULA │ BATONS │ 4 open · 5 total · all batons · all roles · all hosts · history hidden · v completed" == text(app, "#subject")
        assert "batons 4/5 open · 1 damaged baton · read" in text(app, "#status")

        assert "baton broken · state damaged" in text(app, "#detail")
        assert "--force-new" in text(app, "#detail")
        await pilot.press("down", "down")
        await pilot.pause()
        detail = text(app, "#detail")
        assert "── baton ops" == text(app, "#rule")
        assert "baton ops · state pending_launch · gen 2 · host codex · mode tmux" in detail
        assert f"folder {repo}" in detail
        assert "tmux alive · socket portula-" in detail and "· session portula-ops" in detail
        assert "attach portula attach --name ops" in detail
        assert "last handoff 2026-12-20T12:10:00Z low-credit: claude → codex · claude ran low" in detail

        # Enter: the whole record and the handoff log, oldest first, kept current while open.
        await pilot.press("enter")
        await pilot.pause()
        assert text(app, "#show-title") == "Baton ops"
        body = text(app, "#show-body")
        assert "state pending_launch · generation 2 · host codex · launch mode tmux" in body
        assert "previous claude:claude-ops-1" in body
        assert "Handoffs, oldest first (2)" in body
        assert [line for line in body.splitlines() if line.startswith("  #")] == [
            "  #1 2026-12-20T12:02:00Z gen 1 start: — → claude:claude-ops-1",
            "  #4 2026-12-20T12:10:00Z gen 2 low-credit: claude:claude-ops-1 → codex · claude ran low",
        ]
        store.handoff_baton(name="ops", to_host="agy", reason="back to agy", now="2026-12-20T14:30:00Z")
        await until(pilot, lambda: "Handoffs, oldest first (3)" in text(app, "#show-body"), what="the next read")
        assert "manual: codex → agy · back to agy" in text(app, "#show-body")
        await pilot.press("enter")
        await pilot.pause()
        assert not app.screen.query("#show")
        assert selected(app, "batons") == "ops"
        assert column(app, "batons", "SWAPS")[2] == "2"

        # Tab switches as `v` does, and comes back to the row that was selected there.
        await pilot.press("tab")
        await pilot.pause()
        assert app.query_one("#completed").has_focus and not batons.display and not org.display
        await pilot.press("tab")
        await pilot.pause()
        assert org.display and org.has_focus and not batons.display
        assert "PORTULA │ ORG" in text(app, "#subject")
        await pilot.press("tab")
        await pilot.pause()
        assert batons.display and selected(app, "batons") == "ops"


@pytest.mark.asyncio
@pytest.mark.parametrize("size", SIZES)
async def test_enter_shows_a_node_with_its_ancestors_children_and_baton(
    store: BatonStore, size: tuple[int, int]
) -> None:
    app = build(store, refresh_interval=0.05)
    async with app.run_test(size=size) as pilot:
        await opened(pilot)
        await pilot.press("down", "down", "enter")
        await pilot.pause()
        assert text(app, "#show-title") == "portfolio-coordinator · baton:ops"
        body = text(app, "#show-body")
        assert "id baton:ops · source baton" in body
        ancestors = body[body.index("Ancestors, top first") : body.index("Children")]
        assert [line.strip() for line in ancestors.splitlines()[1:3]] == [
            "pf:all · portfolio-coordinator · active",
            "pj:portula · project-coordinator · active · portula releases",
        ]
        children = body[body.index("Children (1)") : body.index("Baton")]
        assert "baton:ops-api · project-coordinator · active" in children
        assert "Handoffs, oldest first (2)" in body and "low-credit: claude:claude-ops-1 → codex" in body

        # A nested coordinator's open modal follows the store.
        store.upsert_org_node(
            node_id="epic:22", role="epic-coordinator", parent_node_id="baton:ops-api", label="Next epic",
        )
        await pilot.press("escape")
        await pilot.pause()
        assert not app.screen.query("#show")
        await pilot.press("down", "enter")
        await pilot.pause()
        body = text(app, "#show-body")
        assert text(app, "#show-title") == "project-coordinator · baton:ops-api"
        await until(
            pilot,
            lambda: "Children (2)" in text(app, "#show-body") and "epic:22" in text(app, "#show-body"),
            what="the next read",
        )
        body = text(app, "#show-body")
        assert "Children (2)" in body
        assert "epic:19 · epic-coordinator · active · Org chart epic" in body
        assert "epic:22 · epic-coordinator · active · Next epic" in body
        await pilot.press("escape")
        await pilot.pause()
        await pilot.press("down", "enter")
        await pilot.pause()

        # A node without a baton, including children that the history filter hides.
        body = text(app, "#show-body")
        assert text(app, "#show-title") == "epic-coordinator · epic:19"
        assert "leaf:20 · leaf-worker · done · Issue #20 hierarchy" in body
        assert "rev:21 · reviewer · waiting" in body
        assert "Baton" not in body


@pytest.mark.asyncio
@pytest.mark.parametrize("size", SIZES)
async def test_m_previews_the_chat_renderings_and_question_mark_lists_the_keys(
    store: BatonStore, repo: Path, size: tuple[int, int]
) -> None:
    def org(*options: str) -> str:
        out = io.StringIO()
        assert cli_main(["org", *options, "--now", NOW], stdout=out, stderr=io.StringIO(), cwd=repo) == 0
        return out.getvalue()

    app = build(store)
    async with app.run_test(size=size) as pilot:
        await loaded(pilot)
        await pilot.press("m")
        await pilot.pause()
        assert text(app, "#show-title") == "Org chart for chat · mobile and Mermaid"
        assert text(app, "#show-body") == (
            f"portula org --format mobile\n\n{org('--format', 'mobile')}\n"
            f"portula org --format mermaid\n\n{org('--format', 'mermaid')}"
        )
        await pilot.press("q")  # closes the modal, not the app
        await pilot.pause()
        assert app.is_running and not app.screen.query("#show")

        # The preview follows the baton and history filters.
        await pilot.press("h")
        await pick(pilot, "b", "ops-a")
        await pilot.press("m")
        await pilot.pause()
        scoped = ("--baton", "ops-api", "--all")
        assert text(app, "#show-body") == (
            f"portula org --format mobile --baton ops-api --all\n\n{org('--format', 'mobile', *scoped)}\n"
            f"portula org --format mermaid --baton ops-api --all\n\n{org('--format', 'mermaid', *scoped)}"
        )
        await pilot.press("escape")

        await pilot.press("question_mark")
        await pilot.pause()
        assert text(app, "#show-title") == "Keys"
        listed = text(app, "#show-body")
        assert listed.splitlines()[:18] == [
            "v, tab switch between the org chart, the batons, and the completed projects",
            "enter  everything about the selected row",
            "space  expand or collapse the selected org node",
            "right  expand the org node, or go to its first child",
            "left   collapse the org node, or go to its parent",
            "E      expand every org node",
            "C      collapse back to the top-level projects",
            "[, ]   scroll the detail pane up or down",
            "h      hide finished and released history",
            "P      show probe fibers",
            "b      baton filter",
            "p      project filter",
            "f      role filter",
            "o      host filter",
            "m      the org chart for a chat: mobile and Mermaid",
            "r      read the store now",
            "?      these keys",
            "q      quit",
        ]
        await pilot.press("enter")
        await pilot.pause()
        assert not app.screen.query("#show")
        await pilot.press("q")
        await pilot.pause()
    assert not app.is_running


def run_cli(argv: list[str], *, cwd: Path) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    code = cli_main(argv, stdout=out, stderr=err, env=dict(os.environ), cwd=cwd)
    return code, out.getvalue(), err.getvalue()


@pytest.mark.parametrize(
    ("argv", "message"),
    [
        (["tui", "--json"], "portula: tui: the interactive view has no --json; use `portula org --json` or `portula status --json`\n"),
        (["tui", "--refresh-interval", "0"], "portula: tui: --refresh-interval must be a number of seconds above 0\n"),
        (["tui", "--refresh-interval", "-1"], "portula: tui: --refresh-interval must be a number of seconds above 0\n"),
        (["tui", "--refresh-interval", "nan"], "portula: tui: --refresh-interval must be a number of seconds above 0\n"),
        (["tui", "--refresh-interval", "inf"], "portula: tui: --refresh-interval must be a number of seconds above 0\n"),
        (["tui", "--baton", "no/such name"], None),
    ],
)
def test_tui_options_are_checked_before_the_view_starts(
    repo: Path, monkeypatch: pytest.MonkeyPatch, argv: list[str], message: str | None
) -> None:
    monkeypatch.setattr(tui, "run", lambda *args, **kwargs: pytest.fail("the view must not start"))
    code, out, err = run_cli(argv, cwd=repo)
    assert (code, out) == (1, "")
    assert err == message if message is not None else err.startswith("portula: --baton:")
    assert not store_for(repo).roots.state_root.exists()


def test_tui_passes_its_options_to_the_view(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[dict[str, object]] = []

    def run(store: BatonStore, **options: object) -> int:
        calls.append({"state_root": store.roots.state_root, **options})
        return 0

    monkeypatch.setattr(tui, "run", run)
    assert run_cli(["tui"], cwd=repo) == (0, "", "")
    assert run_cli(
        ["tui", "--baton", "ops", "--refresh-interval", "0.5", "--now", NOW], cwd=repo
    ) == (0, "", "")
    state_root = store_for(repo).roots.state_root
    assert [
        {key: call[key] for key in ("state_root", "baton", "refresh_interval", "now")}
        for call in calls
    ] == [
        {"state_root": state_root, "baton": None, "refresh_interval": 1.0, "now": None},
        {"state_root": state_root, "baton": "ops", "refresh_interval": 0.5, "now": NOW},
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("size", [(55, 24), (60, 24)])
async def test_narrow_split_pane_widths_render_cleanly(
    store: BatonStore, size: tuple[int, int]
) -> None:
    app = build(store)
    async with app.run_test(size=size) as pilot:
        await loaded(pilot)
        table = app.query_one("#org", DataTable)
        # Core columns STATE..NODE must fit completely within a narrow split pane (no clipped NODE).
        cols = list(table.ordered_columns)
        node_end = sum(col.get_render_width(table) for col in cols[:7])
        assert node_end <= table.size.width, (
            f"NODE column ends at {node_end}, exceeding split width {table.size.width}"
        )
        assert rendered_table_column(app, "org", "NODE")[0] == "▼ pf:all"
        # Switching to batons view also renders without errors.
        await pilot.press("v")
        await pilot.pause()
        assert keys(app, "batons") == ["ops", "ops-api"]


def test_without_textual_tui_names_the_scriptable_view_and_exits_2(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(tui, "App", None)
    code, out, err = run_cli(["tui"], cwd=repo)
    assert (code, out) == (2, "")
    assert err == tui._MISSING + "\n"
    assert err == "the org TUI needs Textual — install portula\n(the scriptable view is: portula org)\n"
    assert not store_for(repo).roots.state_root.exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("size", SIZES)
async def test_org_table_project_and_label_budget_and_compact_uuid_nodes(
    repo: Path, size: tuple[int, int]
) -> None:
    store = store_for(repo)
    root_uuid = "claude:00112233-4455-6677-8899-aabbccddeeff"
    proj_id = "claude:a1b2c3d4-e5f6-7890-abcd-ef1234567890"
    epic_id = "agy:22334455-6677-8899-aabb-ccddeeff0011"
    worker_uuid = "codex:33445566-7788-99aa-bbcc-ddeeff001122"
    subagent_id = f"{proj_id}:998877665544332211"
    other_id = "agy:e474ebfc-8b68-4180-8321-60de23d4e666"

    store.upsert_org_node(
        node_id=root_uuid, role="portfolio-coordinator",
        host="claude", session_id="00112233-4455-6677-8899-aabbccddeeff",
        label="Portfolio root UUID", now="2026-12-20T12:00:00Z",
    )
    store.upsert_org_node(
        node_id=proj_id, role="project-coordinator", parent_node_id=root_uuid,
        project="portula-core", host="claude", session_id="a1b2c3d4-e5f6-7890-abcd-ef1234567890",
        pid=5150, label="Overhaul TUI layout for PROJECT and LABEL", now="2026-12-20T12:01:00Z",
    )
    store.upsert_org_node(
        node_id=epic_id, role="epic-coordinator", parent_node_id=proj_id,
        project="portula-core", host="agy", session_id="22334455-6677-8899-aabb-ccddeeff0011",
        pid=5151, label="Epic #40 org table visibility", now="2026-12-20T12:01:30Z",
    )
    store.upsert_org_node(
        node_id=worker_uuid, role="leaf-worker", parent_node_id=epic_id,
        project="portula-core", host="codex", session_id="33445566-7788-99aa-bbcc-ddeeff001122",
        pid=5152, label="Ticket #42 TUI table widths", now="2026-12-20T12:02:00Z",
    )
    store.upsert_org_node(
        node_id=subagent_id, role="reviewer", parent_node_id=worker_uuid,
        project="portula-core", host="claude", session_id="a1b2c3d4-e5f6-7890-abcd-ef1234567890",
        agent_id="998877665544332211", pid=5153, label="Depth-4 subagent review",
        now="2026-12-20T12:02:30Z",
    )
    store.upsert_org_node(
        node_id=other_id, role="project-coordinator", parent_node_id=root_uuid,
        project="docs-site", host="agy", session_id="e474ebfc-8b68-4180-8321-60de23d4e666",
        pid=6262, label="Sphinx CLI reference updates", now="2026-12-20T12:03:00Z",
    )

    app = build(store)
    async with app.run_test(size=size) as pilot:
        await opened(pilot)
        table = app.query_one("#org", DataTable)
        widths = {str(col.label): col.width for col in table.ordered_columns}
        assert table.virtual_size.width <= table.size.width and table.max_scroll_x == 0
        # PROJECT and LABEL receive primary horizontal width budget from 80 columns upward.
        assert widths["PROJECT"] >= 11 and widths["LABEL"] >= 11
        if size[0] >= 100:
            assert widths["PROJECT"] >= 16 and widths["LABEL"] >= 20
        assert widths["PROJECT"] + widths["LABEL"] > widths["NODE"] + widths["BATON"] + widths["GEN"]

        # Assert actual rendered terminal cells on screen across depths 0..4 for UUID & subagent nodes.
        rendered_projects = rendered_table_column(app, "org", "PROJECT")
        rendered_nodes = rendered_table_column(app, "org", "NODE")
        rendered_labels = rendered_table_column(app, "org", "LABEL")
        assert len(rendered_nodes) == 6
        assert rendered_projects[0] == "—"
        assert all(cell.startswith("portula-co") for cell in rendered_projects[1:5])
        assert rendered_projects[5] == "docs-site"
        assert rendered_labels[1].startswith("Overhaul T")

        for cell, expected_token in zip(
            rendered_nodes,
            ("00112", "a1b2", "22334", "33445", "998877", "e474e"),
        ):
            assert expected_token in cell, f"expected {expected_token!r} in rendered cell {cell!r} at {size}"

        # Selecting the compacted UUID node shows full metadata in detail pane and Enter modal.
        await pilot.press("down")
        await pilot.pause()
        detail_screen = rendered_region_text(app, "#detail")
        assert f"── project-coordinator · {proj_id}" == text(app, "#rule")
        assert f"id {proj_id} · source cli" in detail_screen
        assert "project portula-core" in detail_screen
        assert "pid 5150" in detail_screen

        await pilot.press("enter")
        await pilot.pause()
        assert text(app, "#show-title") == f"project-coordinator · {proj_id}"
        body = text(app, "#show-body")
        assert f"id {proj_id} · source cli" in body
        assert "project portula-core" in body and f"parent {root_uuid}" in body
        assert "pid 5150" in body
        assert f"{root_uuid} · portfolio-coordinator · active · Portfolio root UUID" in body
        assert f"{epic_id} · epic-coordinator · project=portula-core · active · Epic #40 org table visibility" in body
        await pilot.press("escape")
        await pilot.pause()


@pytest.mark.asyncio
@pytest.mark.parametrize("size", SIZES)
async def test_rendered_short_human_ids_remain_visible_across_depths_zero_to_four(
    store: BatonStore, size: tuple[int, int]
) -> None:
    app = build(store)
    async with app.run_test(size=size) as pilot:
        await opened(pilot)
        rendered_nodes = rendered_table_column(app, "org", "NODE")
        assert len(rendered_nodes) == 7
        for cell, expected_id in zip(
            rendered_nodes,
            ("pf:all", "pj:portula", "baton:ops", "ops-api", "epic:19", "leaf:21", "rev:21"),
        ):
            assert expected_id in cell, f"expected {expected_id!r} in rendered cell {cell!r} at {size}"


@pytest.mark.asyncio
@pytest.mark.parametrize("size", SIZES)
async def test_detail_pane_renders_all_metadata_with_four_uuid_ancestors_without_clipping(
    repo: Path, size: tuple[int, int]
) -> None:
    store = store_for(repo)
    store.start_baton(
        name="portfolio", host="claude", start_dir=repo, session_id="coord-1", status="active",
        now="2026-12-20T12:00:00Z",
    )
    anc1 = "claude:11111111-1111-1111-1111-111111111111"
    anc2 = "agy:22222222-2222-2222-2222-222222222222"
    anc3 = "codex:33333333-3333-3333-3333-333333333333"
    leaf_id = "claude:44444444-4444-4444-4444-444444444444"
    store.upsert_org_node(
        node_id=anc1, role="project-coordinator", parent_node_id="baton:portfolio",
        project="portula-core", host="claude", session_id="11111111-1111-1111-1111-111111111111",
        now="2026-12-20T12:01:00Z",
    )
    store.upsert_org_node(
        node_id=anc2, role="epic-coordinator", parent_node_id=anc1,
        project="portula-core", host="agy", session_id="22222222-2222-2222-2222-222222222222",
        now="2026-12-20T12:02:00Z",
    )
    store.upsert_org_node(
        node_id=anc3, role="epic-coordinator", parent_node_id=anc2,
        project="portula-core", host="codex", session_id="33333333-3333-3333-3333-333333333333",
        now="2026-12-20T12:03:00Z",
    )
    store.upsert_org_node(
        node_id=leaf_id, role="leaf-worker", parent_node_id=anc3,
        project="portula-core", host="claude", session_id="44444444-4444-4444-4444-444444444444",
        pid=9876, label="Four-ancestor detail visibility", now="2026-12-20T12:04:00Z",
    )

    app = build(store)
    async with app.run_test(size=size) as pilot:
        await opened(pilot)
        await pilot.press("down", "down", "down", "down")
        await pilot.pause()
        assert selected(app, "org") == leaf_id

        # Check the actual rendered terminal viewport of the detail pane (not Static.content).
        visible_detail = rendered_region_text(app, "#detail-scroll")
        assert f"id {leaf_id} · source cli" in visible_detail
        assert "project portula-core · baton portfolio · gen — · pid 9876" in visible_detail
        assert "label Four-ancestor detail visibility" in visible_detail
        assert "created 2026-12-20T12:04:00Z · updated 2026-12-20T12:04:00Z" in visible_detail
        assert f"parent {anc3} · children 0" in visible_detail
        assert "lineage baton:portfolio →" in visible_detail and "33333333…" in visible_detail

        # Even if a very long label wraps across multiple lines, scrolling #detail-scroll reaches the bottom lines.
        store.update_org_node(
            leaf_id,
            label=" ".join(["very-long-detail-segment"] * 10),
            now="2026-12-20T12:06:00Z",
        )
        await refresh(pilot)
        detail_scroll = app.query_one("#detail-scroll")
        detail_scroll.scroll_end(animate=False)
        await pilot.pause()
        scrolled_detail = rendered_region_text(app, "#detail-scroll")
        assert "created 2026-12-20T12:04:00Z · updated 2026-12-20T12:06:00Z" in scrolled_detail
        assert "lineage baton:portfolio →" in scrolled_detail

        # Enter modal remains clear and lists full uncompacted ancestor UUIDs.
        await pilot.press("enter")
        await pilot.pause()
        modal_body = text(app, "#show-body")
        for full_anc in ("baton:portfolio", anc1, anc2, anc3):
            assert full_anc in modal_body
        await pilot.press("escape")
        await pilot.pause()


@pytest.mark.asyncio
@pytest.mark.parametrize("size", SIZES)
async def test_p_project_filter_picker_subject_and_chat_preview(
    repo: Path, size: tuple[int, int]
) -> None:
    store = store_for(repo)
    store.start_baton(
        name="portfolio", host="claude", start_dir=repo, session_id="coord-1", status="active",
        now="2026-12-20T12:00:00Z",
    )
    store.upsert_org_node(
        node_id="pj:alpha", role="project-coordinator", parent_node_id="baton:portfolio",
        project="project-alpha", host="claude", label="Alpha work", now="2026-12-20T12:01:00Z",
    )
    store.upsert_org_node(
        node_id="leaf:alpha-1", role="leaf-worker", parent_node_id="pj:alpha",
        project="project-alpha", host="codex", label="Alpha ticket", now="2026-12-20T12:02:00Z",
    )
    store.upsert_org_node(
        node_id="leaf:alpha-done", role="leaf-worker", parent_node_id="pj:alpha",
        project="project-alpha", host="codex", status="done", label="Alpha done",
        now="2026-12-20T12:02:30Z",
    )
    store.upsert_org_node(
        node_id="pj:beta", role="project-coordinator", parent_node_id="baton:portfolio",
        project="project-beta", host="agy", label="Beta work", now="2026-12-20T12:03:00Z",
    )

    def org(*options: str) -> str:
        out = io.StringIO()
        assert cli_main(["org", *options, "--now", NOW], stdout=out, stderr=io.StringIO(), cwd=repo) == 0
        return out.getvalue()

    app = build(store)
    async with app.run_test(size=size) as pilot:
        await opened(pilot)
        assert keys(app, "org") == ["baton:portfolio", "pj:alpha", "leaf:alpha-1", "pj:beta"]

        # Opening `p` lists known projects and Esc preserves current filter.
        await pilot.press("p")
        await pilot.pause()
        assert text(app, "#filter-title") == "Project filter"
        options = app.screen.query_one("#filter-options", OptionList)
        assert [str(options.get_option_at_index(i).prompt) for i in range(options.option_count)] == [
            "All projects", "project-alpha", "project-beta",
        ]
        await pilot.press("escape")
        await pilot.pause()
        assert len(keys(app, "org")) == 4

        # Filtering by project-alpha preserves connecting ancestor baton:portfolio.
        await pick(pilot, "p", "alpha")
        assert keys(app, "org") == ["baton:portfolio", "pj:alpha", "leaf:alpha-1"]
        assert "all batons · project-alpha · all roles · all hosts" in text(app, "#subject")

        # Chat preview forwards `--project project-alpha` and matches `portula org --project`.
        await pilot.press("m")
        await pilot.pause()
        assert text(app, "#show-body") == (
            f"portula org --format mobile --project project-alpha\n\n"
            f"{org('--format', 'mobile', '--project', 'project-alpha')}\n"
            f"portula org --format mermaid --project project-alpha\n\n"
            f"{org('--format', 'mermaid', '--project', 'project-alpha')}"
        )
        await pilot.press("escape")
        await pilot.pause()

        # Combining project filter with role on an unassigned ancestor does not falsely match that ancestor.
        await pick(pilot, "f", "portfolio")
        assert keys(app, "org") == []
        await pick(pilot, "f", "all")
        assert keys(app, "org") == ["baton:portfolio", "pj:alpha", "leaf:alpha-1"]

        # Showing history includes finished project-alpha rows and adds `--all` in chat preview.
        await pilot.press("h")
        await pilot.pause()
        assert keys(app, "org") == ["baton:portfolio", "pj:alpha", "leaf:alpha-1", "leaf:alpha-done"]
        await pilot.press("m")
        await pilot.pause()
        assert "portula org --format mobile --project project-alpha --all" in text(app, "#show-body")
        assert "portula org --format mermaid --project project-alpha --all" in text(app, "#show-body")
        await pilot.press("escape")
        await pilot.pause()

        # Typing "all" in `p` lifts the project filter.
        await pilot.press("h")
        await pick(pilot, "p", "all")
        assert keys(app, "org") == ["baton:portfolio", "pj:alpha", "leaf:alpha-1", "pj:beta"]
        assert "all batons · all projects · all roles · all hosts" in text(app, "#subject")


@pytest.mark.asyncio
@pytest.mark.parametrize("size", SIZES)
async def test_tui_preserves_stable_project_ordering_across_host_switch_and_continuation(
    repo: Path, size: tuple[int, int]
) -> None:
    store = store_for(repo)
    store.start_baton(
        name="portfolio", host="claude", start_dir=repo, session_id="coord-1", status="active",
        now="2026-12-20T12:00:00Z",
    )
    alpha_old = "claude:11111111-1111-1111-1111-111111111111"
    alpha_new = "agy:33333333-3333-3333-3333-333333333333"
    beta_id = "codex:22222222-2222-2222-2222-222222222222"
    store.upsert_org_node(
        node_id=alpha_old, role="project-coordinator", parent_node_id="baton:portfolio",
        project="project-alpha", host="claude", label="Alpha on claude", now="2026-12-20T12:01:00Z",
    )
    store.upsert_org_node(
        node_id="legacy:old", role="project-coordinator", parent_node_id="baton:portfolio",
        host="claude", label="Legacy unlabelled", now="2026-12-20T12:02:00Z",
    )
    store.upsert_org_node(
        node_id="worker:legacy-1", role="leaf-worker", parent_node_id="legacy:old",
        host="codex", label="Legacy worker", now="2026-12-20T12:02:30Z",
    )
    store.upsert_org_node(
        node_id=beta_id, role="project-coordinator", parent_node_id="baton:portfolio",
        project="project-beta", host="codex", label="Beta on codex", now="2026-12-20T12:05:00Z",
    )

    app = build(store)
    async with app.run_test(size=size) as pilot:
        await opened(pilot)
        assert keys(app, "org") == ["baton:portfolio", alpha_old, "legacy:old", "worker:legacy-1", beta_id]

        # project-alpha switches hosts; legacy:old is replaced and its older live worker is reparented.
        store.finish_org_node(alpha_old, now="2026-12-20T12:19:00Z")
        store.upsert_org_node(
            node_id=alpha_new, role="project-coordinator", parent_node_id="baton:portfolio",
            project="project-alpha", host="agy", label="Alpha on agy", now="2026-12-20T12:20:00Z",
        )
        store.finish_org_node("legacy:old", now="2026-12-20T12:24:00Z")
        store.upsert_org_node(
            node_id="legacy:new", role="project-coordinator", parent_node_id="baton:portfolio",
            host="agy", label="Legacy continuation", now="2026-12-20T12:25:00Z",
        )
        store.update_org_node("worker:legacy-1", parent_node_id="legacy:new", now="2026-12-20T12:25:30Z")

        await refresh(pilot)
        assert keys(app, "org") == ["baton:portfolio", alpha_new, "legacy:new", beta_id]
        await pilot.press("E")
        await pilot.pause()
        # Active view: project-alpha stays before legacy:new (anchored to 12:02:30Z), both before project-beta.
        assert keys(app, "org") == ["baton:portfolio", alpha_new, "legacy:new", "worker:legacy-1", beta_id]

        # History view: predecessors stay grouped with their replacements before project-beta.
        await pilot.press("h")
        await pilot.pause()
        assert keys(app, "org") == [
            "baton:portfolio",
            alpha_old,
            alpha_new,
            "legacy:old",
            "legacy:new",
            "worker:legacy-1",
            beta_id,
        ]


@pytest.mark.asyncio
async def test_p_picker_empty_state_combined_baton_host_filters_and_chat_shell_quoting(
    repo: Path,
) -> None:
    store = store_for(repo)
    store.start_baton(
        name="ops", role="project-coordinator", host="claude", start_dir=repo, session_id="ops-1", status="active",
        now="2026-12-20T12:00:00Z",
    )
    store.start_baton(
        name="ops-api", host="claude", start_dir=repo, parent_name="ops", status="active",
        now="2026-12-20T12:00:30Z",
    )
    store.start_baton(
        name="web", role="project-coordinator", host="codex", start_dir=repo, session_id="web-1", status="active",
        now="2026-12-20T12:00:45Z",
    )
    store.upsert_org_node(
        node_id="unassigned:1", role="leaf-worker", parent_node_id="baton:ops",
        host="codex", label="No project yet", now="2026-12-20T12:01:00Z",
    )

    def org(*options: str) -> str:
        out = io.StringIO()
        assert cli_main(["org", *options, "--now", NOW], stdout=out, stderr=io.StringIO(), cwd=repo) == 0
        return out.getvalue()

    app = build(store)
    async with app.run_test(size=(80, 24)) as pilot:
        await opened(pilot)

        # (b) Empty project picker when no non-null projects exist.
        await pilot.press("p")
        await pilot.pause()
        assert text(app, "#filter-title") == "Project filter"
        options = app.screen.query_one("#filter-options", OptionList)
        assert [str(options.get_option_at_index(i).prompt) for i in range(options.option_count)] == [
            "All projects",
        ]
        assert options.highlighted == 0
        for ch in "missing":
            await pilot.press(ch)
        await pilot.pause()
        assert options.highlighted is None
        await pilot.press("enter")  # no match highlighted -> stays open, changes nothing
        await pilot.pause()
        assert app.screen.query("#filter-picker")
        await pilot.press("escape")
        await pilot.pause()
        assert not app.screen.query("#filter-picker")
        assert keys(app, "org") == ["baton:ops", "baton:ops-api", "unassigned:1", "baton:web"]

        # Populate multi-baton, multi-project, multi-host nodes plus a special-character project via CLI.
        special_proj = "team'alpha;$beta\"v2"
        assert run_cli(
            [
                "org", "register", "--role", "project-coordinator", "--id", "pj:api-alpha",
                "--parent", "baton:ops-api", "--project", "project-alpha", "--host", "claude",
                "--now", "2026-12-20T12:02:00Z",
            ],
            cwd=repo,
        )[0] == 0
        assert run_cli(
            [
                "org", "register", "--role", "leaf-worker", "--id", "leaf:api-codex",
                "--parent", "pj:api-alpha", "--project", "project-alpha", "--host", "codex",
                "--now", "2026-12-20T12:02:10Z",
            ],
            cwd=repo,
        )[0] == 0
        assert run_cli(
            [
                "org", "register", "--role", "leaf-worker", "--id", "leaf:api-agy",
                "--parent", "pj:api-alpha", "--project", "project-alpha", "--host", "agy",
                "--now", "2026-12-20T12:02:20Z",
            ],
            cwd=repo,
        )[0] == 0
        assert run_cli(
            [
                "org", "register", "--role", "leaf-worker", "--id", "leaf:ops-codex",
                "--parent", "baton:ops", "--project", "project-alpha", "--host", "codex",
                "--now", "2026-12-20T12:02:30Z",
            ],
            cwd=repo,
        )[0] == 0
        assert run_cli(
            [
                "org", "register", "--role", "leaf-worker", "--id", "leaf:web-codex",
                "--parent", "baton:web", "--project", "project-alpha", "--host", "codex",
                "--now", "2026-12-20T12:02:40Z",
            ],
            cwd=repo,
        )[0] == 0
        assert run_cli(
            [
                "org", "register", "--role", "leaf-worker", "--id", "leaf:special",
                "--parent", "baton:ops-api", "--project", special_proj, "--host", "codex",
                "--now", "2026-12-20T12:03:00Z",
            ],
            cwd=repo,
        )[0] == 0
        await refresh(pilot)

        # (a) Combine baton (`b`), project (`p`), and host (`o`) filters simultaneously.
        await pick(pilot, "b", "ops-api")
        await pick(pilot, "p", "project-alpha")
        await pick(pilot, "o", "codex")
        assert keys(app, "org") == ["baton:ops-api", "pj:api-alpha", "leaf:api-codex"]
        assert "ops-api · project-alpha · all roles · codex" in text(app, "#subject")

        # (c) Special characters in project are shell-quoted in `m` chat preview.
        await pick(pilot, "o", "all")
        await pick(pilot, "p", "team'alpha")
        assert keys(app, "org") == ["baton:ops-api", "leaf:special"]
        await pilot.press("m")
        await pilot.pause()
        import shlex
        quoted_proj = shlex.quote(special_proj)
        preview = text(app, "#show-body")
        assert preview == (
            f"portula org --format mobile --baton ops-api --project {quoted_proj}\n\n"
            f"{org('--format', 'mobile', '--baton', 'ops-api', '--project', special_proj)}\n"
            f"portula org --format mermaid --baton ops-api --project {quoted_proj}\n\n"
            f"{org('--format', 'mermaid', '--baton', 'ops-api', '--project', special_proj)}"
        )
        cmd_line = preview.splitlines()[0]
        assert shlex.split(cmd_line) == [
            "portula", "org", "--format", "mobile", "--baton", "ops-api", "--project", special_proj,
        ]
        await pilot.press("escape")
        await pilot.pause()

    # Public chat_preview helper also shell-quotes project values containing spaces and quotes.
    spaced_preview = tui.chat_preview(
        {
            "baton": "ops",
            "project": "alpha 'v2' $prod",
            "include_all": False,
            "nodes": [],
            "roots": [],
        }
    )
    assert "portula org --format mobile --baton ops --project 'alpha '\"'\"'v2'\"'\"' $prod'" in spaced_preview


@pytest.mark.asyncio
async def test_p_picker_drops_renamed_or_cleared_projects_on_refresh(repo: Path) -> None:
    store = store_for(repo)
    store.upsert_org_node(
        node_id="pj:1", role="project-coordinator", project="ephemeral-alpha",
        host="claude", now="2026-12-20T12:00:00Z",
    )
    store.upsert_org_node(
        node_id="pj:2", role="project-coordinator", project="ephemeral-beta",
        host="codex", now="2026-12-20T12:01:00Z",
    )

    app = build(store)
    async with app.run_test(size=(80, 24)) as pilot:
        await loaded(pilot)
        await pilot.press("p")
        await pilot.pause()
        options = app.screen.query_one("#filter-options", OptionList)
        assert [str(options.get_option_at_index(i).prompt) for i in range(options.option_count)] == [
            "All projects", "ephemeral-alpha", "ephemeral-beta",
        ]
        await pilot.press("escape")
        await pilot.pause()

        # Rename pj:1's project and clear pj:2's project; stale names must vanish after refresh.
        store.update_org_node("pj:1", project="durable-alpha", now="2026-12-20T12:05:00Z")
        store.update_org_node("pj:2", clear_project=True, now="2026-12-20T12:05:30Z")
        await refresh(pilot)

        await pilot.press("p")
        await pilot.pause()
        options = app.screen.query_one("#filter-options", OptionList)
        assert [str(options.get_option_at_index(i).prompt) for i in range(options.option_count)] == [
            "All projects", "durable-alpha",
        ]
        await pilot.press("escape")


@pytest.mark.asyncio
async def test_tui_loads_deep_hidden_finished_history_without_recursion_error(repo: Path) -> None:
    store = store_for(repo)
    store.upsert_org_node(
        node_id="active:root", role="portfolio-coordinator", project="live-proj",
        host="claude", label="Live root", now="2026-12-20T12:00:00Z",
    )
    with store.write_transaction() as conn:
        rows = [
            (
                f"hist:{idx:04d}",
                f"hist:{idx - 1:04d}" if idx > 0 else None,
                None,
                "old-proj",
                "leaf-worker",
                "codex",
                None,
                None,
                None,
                f"step {idx}",
                "done",
                "cli",
                "2026-12-20T10:00:00Z",
                "2026-12-20T10:00:00Z",
                "2026-12-20T10:00:00Z",
            )
            for idx in range(1150)
        ]
        conn.executemany(
            """
            INSERT INTO org_nodes (
                node_id, parent_node_id, baton, project, role, host, session_id,
                agent_id, pid, label, status, source, created_at, updated_at, finished_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            rows,
        )

    app = build(store)
    async with app.run_test(size=(80, 24)) as pilot:
        await loaded(pilot)
        assert keys(app, "org") == ["active:root"]
        await pilot.press("h")
        await pilot.pause()
        assert column(app, "org", "NODE")[:2] == ["▼ hist:0000", "└─▶1148 hist:0001"]
        await pilot.press("E")
        await pilot.pause()
        assert len(keys(app, "org")) == 1151


@pytest.mark.asyncio
@pytest.mark.parametrize("size", SIZES)
async def test_tui_violation_and_dead_pid_badges_preserve_width_budget(
    repo: Path, size: tuple[int, int], monkeypatch: pytest.MonkeyPatch
) -> None:
    store = store_for(repo)
    live_pid = os.getpid()
    dead_pid = 999991
    monkeypatch.setattr(process, "is_pid_alive", lambda pid: pid == live_pid)

    store.upsert_org_node(
        node_id="proj:main",
        role="project-coordinator",
        project="portula-core",
        host="claude",
        label="Main coordinator",
        now="2026-12-29T10:00:00Z",
    )
    store.upsert_org_node(
        node_id="leaf:healthy",
        role="leaf-worker",
        parent_node_id="proj:main",
        project="portula-core",
        host="codex",
        pid=live_pid,
        label="Healthy worker",
        now="2026-12-29T10:00:10Z",
    )
    store.upsert_org_node(
        node_id="leaf:viol",
        role="leaf-worker",
        parent_node_id="proj:main",
        project="portula-core",
        host="agy",
        pid=live_pid,
        inherited_env_leak=True,
        raw_agent_type="custom-sub",
        proc_ancestor_node_id="proj:main",
        env_claimed_parent_id="baton:portfolio",
        env_claimed_role="project-coordinator",
        label="Leaked worker",
        now="2026-12-29T10:00:20Z",
    )
    store.upsert_org_node(
        node_id="leaf:dead",
        role="leaf-worker",
        parent_node_id="proj:main",
        project="portula-core",
        host="codex",
        status="waiting",
        pid=dead_pid,
        label="Dead waiting worker",
        now="2026-12-29T10:00:30Z",
    )
    store.upsert_org_node(
        node_id="leaf:done-dead",
        role="leaf-worker",
        parent_node_id="proj:main",
        project="portula-core",
        host="codex",
        status="done",
        pid=dead_pid,
        label="Finished dead worker",
        now="2026-12-29T10:00:40Z",
    )

    app = build(store)
    async with app.run_test(size=size) as pilot:
        await loaded(pilot)
        table = app.query_one("#org", DataTable)
        widths = {str(col.label): col.width for col in table.ordered_columns}
        assert table.virtual_size.width <= table.size.width and table.max_scroll_x == 0
        assert widths["PROJECT"] >= 11 and widths["LABEL"] >= 11
        if size[0] >= 100:
            assert widths["PROJECT"] >= 16 and widths["LABEL"] >= 20

        states = dict(zip(keys(app, "org"), column(app, "org", "STATE")))
        rendered_states = dict(zip(keys(app, "org"), rendered_table_column(app, "org", "STATE")))
        assert states["proj:main"] == "active"
        assert states["leaf:healthy"] == "active"
        assert "!" in states["leaf:viol"]
        assert "!" in rendered_states["leaf:viol"]
        assert "!" in states["leaf:dead"]
        assert "!" in rendered_states["leaf:dead"]

        # Finished node with dead PID does not get a stale dead-PID `!` badge.
        await pilot.press("h")
        await pilot.pause()
        hist_states = dict(zip(keys(app, "org"), column(app, "org", "STATE")))
        assert hist_states["leaf:done-dead"] == "done"


@pytest.mark.asyncio
@pytest.mark.parametrize("size", SIZES)
async def test_tui_P_toggles_probe_fibers_independently_of_project_filter(
    repo: Path, size: tuple[int, int]
) -> None:
    store = store_for(repo)
    store.upsert_org_node(
        node_id="proj:main",
        role="project-coordinator",
        project="alpha",
        host="claude",
        label="Alpha coordinator",
        now="2026-12-29T10:00:00Z",
    )
    store.upsert_org_node(
        node_id="leaf:delegated",
        role="leaf-worker",
        parent_node_id="proj:main",
        project="alpha",
        host="codex",
        fiber_kind="delegated",
        label="Delegated ticket",
        now="2026-12-29T10:00:10Z",
    )
    store.upsert_org_node(
        node_id="probe:research",
        role="leaf-worker",
        parent_node_id="proj:main",
        project="alpha",
        host="claude",
        fiber_kind="probe",
        label="Research probe",
        now="2026-12-29T10:00:20Z",
    )

    app = build(store)
    async with app.run_test(size=size) as pilot:
        await loaded(pilot)
        assert keys(app, "org") == ["proj:main", "leaf:delegated"]
        assert "[probes]" not in text(app, "#subject")

        # Shift+P shows probe fibers and displays [probes] indicator.
        await pilot.press("P")
        await pilot.pause()
        assert keys(app, "org") == ["proj:main", "leaf:delegated", "probe:research"]
        assert "[probes]" in text(app, "#subject")

        # Help modal reflects the toggle state.
        await pilot.press("question_mark")
        await pilot.pause()
        assert "P      hide probe fibers" in text(app, "#show-body")
        await pilot.press("escape")
        await pilot.pause()

        # Lowercase `p` still opens the Project filter picker.
        await pilot.press("p")
        await pilot.pause()
        assert text(app, "#filter-title") == "Project filter"
        await pilot.press("escape")
        await pilot.pause()

        # Pressing Shift+P again hides probe fibers.
        await pilot.press("P")
        await pilot.pause()
        assert keys(app, "org") == ["proj:main", "leaf:delegated"]
        assert "[probes]" not in text(app, "#subject")


@pytest.mark.asyncio
@pytest.mark.parametrize("size", SIZES)
async def test_tui_enter_modal_shows_chronological_fiber_timeline_and_dead_pid_warning(
    repo: Path, size: tuple[int, int], monkeypatch: pytest.MonkeyPatch
) -> None:
    store = store_for(repo)
    dead_pid = 999992
    monkeypatch.setattr(process, "is_pid_alive", lambda _pid: False)

    store.upsert_org_node(
        node_id="proj:main",
        role="project-coordinator",
        project="alpha",
        host="claude",
        now="2026-12-29T10:00:00Z",
    )
    store.upsert_org_node(
        node_id="leaf:traced",
        role="leaf-worker",
        parent_node_id="proj:main",
        project="alpha",
        host="claude",
        pid=dead_pid,
        raw_agent_type="research-helper",
        proc_ancestor_node_id="proj:main",
        env_claimed_parent_id="baton:portfolio",
        env_claimed_role="project-coordinator",
        inherited_env_leak=True,
        label="Traced worker",
        now="2026-12-29T10:00:10Z",
    )
    store.update_org_node(
        "leaf:traced",
        status="waiting",
        now="2026-12-29T10:00:40Z",
    )
    store.update_org_node(
        "leaf:traced",
        status="active",
        now="2026-12-29T10:01:40Z",
    )

    app = build(store)
    async with app.run_test(size=size) as pilot:
        await loaded(pilot)
        await pilot.press("down", "enter")
        await pilot.pause()
        body = text(app, "#show-body")
        assert f"stale dead PID {dead_pid}" in body
        assert "Fiber timeline" in body
        assert "fiber.fork" in body
        assert "fiber.status" in body
        assert "inherited_env_leak" in body
        assert "proc=proj:main" in body
        assert "env=baton:portfolio" in body
        assert "research-helper" in body
        assert "30s" in body
        assert "60s" in body
        timeline = body[body.index("Fiber timeline") :]
        assert timeline.index("fiber.fork") < timeline.index("10:00:40Z") < timeline.index("10:01:40Z")
        await pilot.press("escape")
        await pilot.pause()


@pytest.fixture
def projects(repo: Path) -> BatonStore:
    """A portfolio baton above three projects: a two-level one, a one-level one, and a leaf."""
    store = store_for(repo)
    store.start_baton(
        name="portfolio", host="claude", start_dir=repo, session_id="coord-1", status="active",
        now="2026-12-20T12:00:00Z",
    )
    for minute, (node_id, role, parent) in enumerate(
        (
            ("pj:alpha", "project-coordinator", "baton:portfolio"),
            ("epic:a", "epic-coordinator", "pj:alpha"),
            ("leaf:a1", "leaf-worker", "epic:a"),
            ("rev:a2", "reviewer", "epic:a"),
            ("pj:beta", "project-coordinator", "baton:portfolio"),
            ("leaf:b1", "leaf-worker", "pj:beta"),
            ("pj:gamma", "project-coordinator", "baton:portfolio"),
        ),
        start=1,
    ):
        store.upsert_org_node(
            node_id=node_id, role=role, parent_node_id=parent, host="claude",
            now=f"2026-12-20T12:{minute:02d}:00Z",
        )
    return store


OVERVIEW = ["baton:portfolio", "pj:alpha", "pj:beta", "pj:gamma"]
WHOLE = [
    "baton:portfolio", "pj:alpha", "epic:a", "leaf:a1", "rev:a2", "pj:beta", "leaf:b1", "pj:gamma",
]


async def press(pilot, *pressed: str) -> None:
    await pilot.press(*pressed)
    await pilot.pause()


@pytest.mark.asyncio
@pytest.mark.parametrize("size", [*SIZES, (55, 24)])
async def test_the_org_chart_opens_on_the_top_level_projects_with_hidden_counts(
    projects: BatonStore, size: tuple[int, int]
) -> None:
    app = build(projects)
    async with app.run_test(size=size) as pilot:
        await loaded(pilot)
        assert keys(app, "org") == OVERVIEW
        shown = rendered_table_column(app, "org", "NODE")
        # The marker and the count stay when the identifier has to be cut.
        assert shown == {
            100: ["▼ baton:portfolio", "├─ ▶3 pj:alpha", "├─ ▶1 pj:beta", "└─ pj:gamma"],
            80: ["▼b:portfolio", "├─▶3 pj:alpha", "├─ ▶1 pj:beta", "└─ pj:gamma"],
            55: ["▼portfolio", "├─▶3 pj:a…", "├─▶1 pj:b…", "└─pj:gamma"],
        }[size[0]]
        # The header still counts the nodes that a collapsed project hides.
        assert "8 active · 0 waiting" in text(app, "#subject")

        await press(pilot, "down", "space")
        assert keys(app, "org") == ["baton:portfolio", "pj:alpha", "epic:a", "leaf:a1", "rev:a2", "pj:beta", "pj:gamma"]
        assert ["▼" in cell for cell in rendered_table_column(app, "org", "NODE")] == [
            True, True, True, False, False, False, False,
        ]


@pytest.mark.asyncio
async def test_space_toggles_the_highlighted_node_and_enter_still_opens_it(projects: BatonStore) -> None:
    app = build(projects)
    async with app.run_test(size=(100, 32)) as pilot:
        await loaded(pilot)
        await press(pilot, "space")  # the root itself collapses, over nested collapsed projects
        assert keys(app, "org") == ["baton:portfolio"]
        assert column(app, "org", "NODE") == ["▶7 baton:portfolio"]
        await press(pilot, "space")
        assert keys(app, "org") == OVERVIEW, "nested state comes back as it was"

        await press(pilot, "down", "down", "space")
        assert keys(app, "org") == ["baton:portfolio", "pj:alpha", "pj:beta", "leaf:b1", "pj:gamma"]
        assert selected(app, "org") == "pj:beta" and "id pj:beta" in text(app, "#detail")
        await press(pilot, "enter")
        assert text(app, "#show-title") == "project-coordinator · pj:beta"
        await press(pilot, "space", "left", "right", "escape")  # not the modal's keys
        assert keys(app, "org") == ["baton:portfolio", "pj:alpha", "pj:beta", "leaf:b1", "pj:gamma"]
        await press(pilot, "space")
        assert keys(app, "org") == OVERVIEW

        await press(pilot, "end", "down", "down", "space")  # a leaf has nothing to toggle
        assert selected(app, "org") == "pj:gamma" and keys(app, "org") == OVERVIEW


@pytest.mark.asyncio
async def test_right_and_left_walk_the_tree(projects: BatonStore) -> None:
    app = build(projects)
    async with app.run_test(size=(100, 32)) as pilot:
        await loaded(pilot)
        steps = [
            ("right", "pj:alpha", 4),  # the root is expanded: its first child
            ("right", "pj:alpha", 7),  # expands
            ("right", "epic:a", 7),
            ("right", "leaf:a1", 7),
            ("right", "leaf:a1", 7),  # a leaf has nowhere to go
            ("down", "rev:a2", 7),
            ("left", "epic:a", 7),  # the parent, not the sibling above
            ("left", "epic:a", 5),  # collapses
            ("left", "pj:alpha", 5),  # already collapsed: the parent
            ("left", "pj:alpha", 4),
            ("left", "baton:portfolio", 4),
            ("left", "baton:portfolio", 1),
            ("left", "baton:portfolio", 1),  # a collapsed root has no parent
            ("right", "baton:portfolio", 4),
        ]
        for number, (key, node_id, count) in enumerate(steps):
            await press(pilot, key)
            assert (selected(app, "org"), len(keys(app, "org"))) == (node_id, count), (number, key)
            assert f"id {node_id} ·" in text(app, "#detail")
        # epic:a was collapsed before pj:alpha was, and still is.
        await press(pilot, "right", "right")
        assert column(app, "org", "NODE")[1:3] == ["├─ ▼ pj:alpha", "│  └─ ▶2 epic:a"]


@pytest.mark.asyncio
async def test_expand_all_and_collapse_all_keep_the_highlight_on_a_visible_row(projects: BatonStore) -> None:
    app = build(projects)
    async with app.run_test(size=(100, 32)) as pilot:
        await loaded(pilot)
        await press(pilot, "down", "down", "E")
        assert keys(app, "org") == WHOLE and selected(app, "org") == "pj:beta"
        await press(pilot, "up", "up")
        assert selected(app, "org") == "leaf:a1"
        await press(pilot, "C")
        assert keys(app, "org") == OVERVIEW
        assert selected(app, "org") == "pj:alpha", "the collapsed ancestor, not the row that took its place"
        assert "id pj:alpha ·" in text(app, "#detail")

        # C is the startup view even from a collapsed root or a collapsed epic.
        await press(pilot, "left", "left")
        assert keys(app, "org") == ["baton:portfolio"]
        await press(pilot, "C")
        assert keys(app, "org") == OVERVIEW and selected(app, "org") == "baton:portfolio"

        # E also reaches nodes that a filter leaves out at the time.
        await pick(pilot, "f", "review")
        assert keys(app, "org") == ["baton:portfolio", "pj:alpha"]
        assert column(app, "org", "NODE")[1] == "└─ ▶2 pj:alpha", "the count follows the filter"
        await press(pilot, "E")
        assert keys(app, "org") == ["baton:portfolio", "pj:alpha", "epic:a", "rev:a2"]
        await pick(pilot, "f", "all")
        assert keys(app, "org") == WHOLE


@pytest.mark.asyncio
async def test_expand_state_and_highlight_survive_refresh_filters_and_resize(projects: BatonStore) -> None:
    app = build(projects, refresh_interval=0.05)
    async with app.run_test(size=(100, 32)) as pilot:
        await loaded(pilot)
        await press(pilot, "down", "space", "down")
        shown = ["baton:portfolio", "pj:alpha", "epic:a", "leaf:a1", "rev:a2", "pj:beta", "pj:gamma"]
        assert keys(app, "org") == shown and selected(app, "org") == "epic:a"

        # Several timed reads.
        for _ in range(3):
            before = app._snapshot
            await until(pilot, lambda: app._snapshot is not before, what="a periodic read")
        assert keys(app, "org") == shown and selected(app, "org") == "epic:a"

        await pilot.resize_terminal(80, 24)
        await pilot.pause()
        assert keys(app, "org") == shown and selected(app, "org") == "epic:a"

        # A baton filter, whose own top level is one deeper, and a role filter.
        projects.start_baton(
            name="api", role="project-coordinator", host="codex", start_dir=projects.roots.state_root.parent,
            now="2026-12-20T12:30:00Z",
        )
        projects.update_org_node("baton:api", parent_node_id="pj:alpha")
        projects.upsert_org_node(
            node_id="epic:api", role="epic-coordinator", parent_node_id="baton:api",
            now="2026-12-20T12:31:00Z",
        )
        projects.upsert_org_node(
            node_id="leaf:api", role="leaf-worker", parent_node_id="epic:api",
            now="2026-12-20T12:32:00Z",
        )
        api = ["baton:api", "epic:api", "leaf:api"]
        await until(pilot, lambda: "leaf:api" in keys(app, "org"), what="the new baton")
        await press(pilot, "down", "down", "down", "down")
        assert selected(app, "org") == "epic:api"
        await pick(pilot, "b", "api")
        assert keys(app, "org") == api and selected(app, "org") == "epic:api"
        await pick(pilot, "f", "leaf")
        assert keys(app, "org") == api and selected(app, "org") == "epic:api"
        await press(pilot, "space")
        assert keys(app, "org") == api[:2]
        await pick(pilot, "f", "all")
        await pick(pilot, "b", "all")
        assert keys(app, "org") == [*shown[:5], *api[:2], *shown[5:]]
        assert selected(app, "org") == "epic:api"

        # The batons view and back.
        await press(pilot, "v", "space", "E", "C", "right", "left", "v", "E", "C", "v")
        assert keys(app, "org") == [*shown[:5], *api[:2], *shown[5:]]
        assert selected(app, "org") == "epic:api"


@pytest.mark.asyncio
async def test_new_nodes_follow_the_startup_rule(projects: BatonStore) -> None:
    def add(node_id: str, parent: str | None, second: int, role: str = "leaf-worker") -> None:
        projects.upsert_org_node(
            node_id=node_id, role=role, parent_node_id=parent, host="codex",
            now=f"2026-12-20T13:00:{second:02d}Z",
        )

    app = build(projects)
    async with app.run_test(size=(100, 32)) as pilot:
        await loaded(pilot)
        await press(pilot, "down", "down", "space")  # expand pj:beta only
        add("leaf:a3", "epic:a", 1)  # under a collapsed project: hidden, and counted
        add("leaf:b2", "pj:beta", 2)  # under an expanded one: shown
        add("leaf:g1", "pj:gamma", 3)  # a leaf project's first child
        add("pj:delta", "baton:portfolio", 4, "project-coordinator")  # a new top-level project
        add("epic:d", "pj:delta", 5, "epic-coordinator")
        add("leaf:d1", "epic:d", 6)
        add("pj:other", None, 7, "project-coordinator")  # a new project root
        add("leaf:o1", "pj:other", 9)
        await refresh(pilot)
        assert column(app, "org", "NODE") == [
            "▼ baton:portfolio", "├─ ▶4 pj:alpha", "├─ ▼ pj:beta", "│  ├─ leaf:b1", "│  └─ leaf:b2",
            "├─ ▶1 pj:gamma", "└─ ▶2 pj:delta", "▼ pj:other", "└─ leaf:o1",
        ]
        assert selected(app, "org") == "pj:beta"

        # A finished descendant leaves the count; the last one takes the marker with it.
        projects.finish_org_node("leaf:a3")
        projects.finish_org_node("leaf:g1")
        # A new project coordinator can be attached to the active portfolio.
        projects.update_org_node("pj:other", parent_node_id="baton:portfolio")
        await refresh(pilot)
        assert column(app, "org", "NODE") == [
            "▼ baton:portfolio", "├─ ▶3 pj:alpha", "├─ ▼ pj:beta", "│  ├─ leaf:b1", "│  └─ leaf:b2",
            "├─ pj:gamma", "├─ ▶2 pj:delta", "└─ ▶1 pj:other",
        ]

        # The highlighted row is moved under a collapsed project: the highlight goes there.
        await press(pilot, "down")
        assert selected(app, "org") == "leaf:b1"
        projects.update_org_node("leaf:b1", parent_node_id="epic:a")
        await refresh(pilot)
        assert "leaf:b1" not in keys(app, "org") and selected(app, "org") == "pj:alpha"


@pytest.mark.asyncio
async def test_a_node_that_left_the_store_starts_over_when_it_returns(projects: BatonStore) -> None:
    app = build(projects)
    async with app.run_test(size=(100, 32)) as pilot:
        await loaded(pilot)
        await press(pilot, "down", "down", "space")
        assert "leaf:b1" in keys(app, "org")
        with closing(sqlite3.connect(projects.db_path)) as conn:
            saved = conn.execute("SELECT * FROM org_nodes WHERE node_id = 'pj:beta'").fetchone()
            conn.execute("DELETE FROM org_nodes WHERE node_id = 'pj:beta'")
            conn.commit()
        await refresh(pilot)
        assert "pj:beta" not in keys(app, "org")
        with closing(sqlite3.connect(projects.db_path)) as conn:
            conn.execute(f"INSERT INTO org_nodes VALUES ({', '.join('?' * len(saved))})", saved)
            conn.commit()
        await refresh(pilot)
        assert keys(app, "org") == OVERVIEW, "nothing is remembered about a node that was gone"


@pytest.mark.asyncio
async def test_a_node_first_seen_under_a_baton_filter_keeps_that_state_without_it(
    projects: BatonStore, repo: Path
) -> None:
    projects.start_baton(name="api", role="epic-coordinator", host="codex", start_dir=repo, now="2026-12-20T12:30:00Z")
    projects.update_org_node("baton:api", parent_node_id="pj:alpha")
    for node_id, role, parent in (
        ("epic:api", "epic-coordinator", "baton:api"), ("leaf:api", "leaf-worker", "epic:api"),
    ):
        projects.upsert_org_node(
            node_id=node_id, role=role, parent_node_id=parent, now="2026-12-20T12:31:00Z",
        )
    app = build(projects, baton="api")
    async with app.run_test(size=(100, 32)) as pilot:
        await loaded(pilot)
        assert keys(app, "org") == ["baton:api", "epic:api"]
        await pick(pilot, "b", "all")
        assert keys(app, "org") == OVERVIEW
        await press(pilot, "home", "C", "right", "right")
        assert "leaf:api" in keys(app, "org"), "C starts over from the depths in this view"

    app = build(projects, baton="api")
    async with app.run_test(size=(100, 32)) as pilot:
        await loaded(pilot)
        await pick(pilot, "b", "all")
        while selected(app, "org") != "pj:alpha":
            await press(pilot, "up")
        await press(pilot, "right")
        assert "epic:api" in keys(app, "org") and "leaf:api" not in keys(app, "org")


@pytest.mark.asyncio
async def test_tree_keys_scroll_the_highlight_into_view(projects: BatonStore) -> None:
    for number in range(40):
        projects.upsert_org_node(
            node_id=f"leaf:a-{number:02d}", role="leaf-worker", parent_node_id="pj:alpha",
            now=f"2026-12-20T13:{number:02d}:00Z",
        )
    app = build(projects)
    async with app.run_test(size=(80, 24)) as pilot:
        await loaded(pilot)
        table = app.query_one("#org", DataTable)

        def in_view() -> bool:
            height = table.size.height - table.header_height
            return table.scroll_y <= table.cursor_row < table.scroll_y + height

        await press(pilot, "down", "space", *["down"] * 35)
        await pilot.pause()
        assert table.scroll_y > 0 and in_view()
        await press(pilot, "left")
        await pilot.pause()
        assert selected(app, "org") == "pj:alpha" and in_view()
        await press(pilot, "right", *["down"] * 34, "C")
        await pilot.pause()
        assert selected(app, "org") == "pj:alpha" and in_view() and keys(app, "org") == OVERVIEW


@pytest.mark.asyncio
async def test_left_and_right_keep_scrolling_the_batons_and_shift_scrolls_the_org_chart(
    projects: BatonStore,
) -> None:
    app = build(projects)
    async with app.run_test(size=(55, 24)) as pilot:
        await loaded(pilot)
        for name, right, left in (("org", "shift+right", "shift+left"), ("batons", "right", "left")):
            table = app.query_one(f"#{name}", DataTable)
            assert table.has_focus and table.max_scroll_x > 0
            # The table publishes its virtual width before Textual lays out its scrollbar.
            # The row-cursor scroll action accepts a key only once horizontal scrolling is enabled.
            await until(pilot, lambda: table.allow_horizontal_scroll, what=f"{name} scroll layout")
            before = keys(app, name)
            await pilot.press(right)
            await until(pilot, lambda: table.scroll_x > 0, what=f"{name} to scroll right")
            await pilot.press(left)
            await until(pilot, lambda: table.scroll_x == 0, what=f"{name} to scroll left")
            assert keys(app, name) == before
            await press(pilot, "v")


def _snapshot_store_dir(folder: Path) -> dict[str, tuple[object, ...]]:
    found: dict[str, tuple[object, ...]] = {}
    for path in (folder, *sorted(folder.rglob("*"))):
        info = path.lstat()
        content = path.read_bytes() if path.is_file() else b""
        found[str(path.relative_to(folder))] = (
            info.st_ino,
            oct(info.st_mode),
            info.st_size,
            info.st_mtime_ns,
            info.st_ctime_ns,
            content,
        )
    return found


@pytest.mark.asyncio
async def test_tui_never_creates_or_modifies_wal_and_shm_sidecars(
    repo: Path,
) -> None:
    import subprocess
    import sys

    store = store_for(repo)
    store.start_baton(
        name="ops", host="claude", start_dir=repo, status="active", now="2026-12-29T10:00:00Z"
    )
    store.upsert_org_node(
        node_id="proj:alpha",
        role="project-coordinator",
        parent_node_id="baton:ops",
        project="alpha",
        host="claude",
        now="2026-12-29T10:00:10Z",
    )

    # 1. Cleanly checkpointed WAL store (no -wal or -shm on disk): TUI must not create them.
    conn = sqlite3.connect(store.db_path)
    try:
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    finally:
        conn.close()
    for suffix in ("-wal", "-shm"):
        store.db_path.with_name(store.db_path.name + suffix).unlink(missing_ok=True)
    before_closed = _snapshot_store_dir(store.roots.state_root)
    assert "portula.sqlite3-shm" not in before_closed
    assert "portula.sqlite3-wal" not in before_closed

    app = build(store)
    async with app.run_test(size=(100, 32)) as pilot:
        await loaded(pilot)
        assert keys(app, "org") == ["baton:ops", "proj:alpha"]
        await pilot.press("r", "v", "v", "v", "enter")
        await pilot.pause()
        await pilot.press("escape")
        await pilot.pause()
    assert _snapshot_store_dir(store.roots.state_root) == before_closed

    # 2. Active/crashed uncheckpointed WAL writer (-wal and -shm present on disk):
    # TUI must read the uncheckpointed row while leaving the entire store directory untouched.
    writer = (
        "import os, sqlite3, sys\n"
        "conn = sqlite3.connect(sys.argv[1], isolation_level=None)\n"
        "conn.execute('PRAGMA journal_mode = WAL')\n"
        "conn.execute('PRAGMA wal_autocheckpoint = 0')\n"
        "conn.execute(\"INSERT INTO org_nodes ("
        "node_id, parent_node_id, baton, project, role, host, status, source, "
        "created_at, updated_at, fiber_id, fiber_kind) VALUES ("
        "'leaf:wal-tui', 'proj:alpha', 'ops', 'alpha', 'leaf-worker', 'codex', 'active', 'cli', "
        "'2026-12-29T10:01:00Z', '2026-12-29T10:01:00Z', 'fib-888-cafebabe', 'delegated')\")\n"
        "os._exit(0)\n"
    )
    subprocess.run([sys.executable, "-c", writer, str(store.db_path)], check=True)
    assert store.db_path.with_name(store.db_path.name + "-wal").stat().st_size > 0
    assert store.db_path.with_name(store.db_path.name + "-shm").exists()
    before_wal = _snapshot_store_dir(store.roots.state_root)

    app2 = build(store)
    async with app2.run_test(size=(100, 32)) as pilot:
        await opened(pilot)
        assert "leaf:wal-tui" in keys(app2, "org")
        await pilot.press("r")
        await pilot.pause()
    assert _snapshot_store_dir(store.roots.state_root) == before_wal
