"""How a project ended, recorded through `portula org`, and the completed projects in `portula tui`."""

from __future__ import annotations

from collections.abc import Sequence
from contextlib import closing
import io
import json
import os
from pathlib import Path
import sqlite3

import pytest
from textual.widgets import DataTable

from portula.cli import main as cli_main
from portula.store import BatonStore
from project_history import HISTORY_NOW, PROJECTS, correct, session_id, write_history
from test_coord_handoff import fake_tmux_bin, init_git_repo  # noqa: F401 (autouse fake_tmux_bin)
from test_zellij_backend import windows_mux, zellij  # noqa: F401 (Windows fixtures)
from test_tui import (
    _snapshot_store_dir,
    build,
    column,
    keys,
    loaded,
    pick,
    press,
    refresh,
    rendered_table_column,
    selected,
    store_for,
    text,
    until,
)

TREE_COLUMN = "PROJECT / NODE"
UNTAGGED = "(no project)"
TEXT_FORMATS = ("tree", "mobile", "markdown", "mermaid")


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    return init_git_repo(tmp_path / "repo")


def run(repo: Path, *argv: str) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    code = cli_main(list(argv), stdout=out, stderr=err, env=dict(os.environ), cwd=repo)
    return code, out.getvalue(), err.getvalue()


def org(repo: Path, *argv: str) -> dict[str, object]:
    code, out, err = run(repo, "org", *argv, "--json")
    assert code == 0, err
    return json.loads(out)


def nodes(repo: Path) -> dict[str, dict[str, object]]:
    return {str(node["node_id"]): node for node in org(repo, "--all")["nodes"]}


def at(hour: int, minute: int = 0) -> str:
    return f"2026-12-20T{hour:02d}:{minute:02d}:00Z"


def register(repo: Path, node_id: str, hour: int, *argv: str, role: str = "project-coordinator") -> None:
    org(repo, "register", "--id", node_id, "--role", role, "--now", at(hour), *argv)


def done(repo: Path, node_id: str, hour: int, *argv: str) -> None:
    org(repo, "done", node_id, "--now", at(hour), *argv)


def older_cli(repo: Path, node_id: str, status: str, hour: int) -> None:
    """Change a row's status as a release does that knows nothing of outcomes."""
    finished = None if status in ("active", "waiting") else at(hour)
    with closing(sqlite3.connect(store_for(repo).db_path)) as conn:
        conn.execute(
            "UPDATE org_nodes SET status = ?, updated_at = ?, finished_at = ? WHERE node_id = ?",
            (status, at(hour), finished, node_id),
        )
        conn.commit()


# Recording an outcome.


@pytest.mark.parametrize("outcome", ["completed", "stopped", "paused", "handed-over"])
def test_org_done_records_the_outcome_on_the_named_node_only(repo: Path, outcome: str) -> None:
    register(repo, "pj", 9, "--project", "alpha")
    register(repo, "leaf", 10, "--parent", "pj", role="leaf-worker")
    result = org(repo, "done", "pj", "--recursive", "--outcome", outcome, "--now", at(11))
    assert result["updated_node_ids"] == ["pj", "leaf"]
    assert (result["node"]["status"], result["node"]["outcome"]) == ("done", outcome)
    found = nodes(repo)
    assert (found["pj"]["outcome"], found["pj"]["finished_at"]) == (outcome, at(11))
    assert (found["leaf"]["status"], found["leaf"]["outcome"]) == ("done", None)

    register(repo, "other", 12)
    code, out, _err = run(repo, "org", "done", "other", "--outcome", outcome)
    assert code == 0 and f"status=done outcome={outcome}" in out


def test_org_update_records_the_outcome_of_a_finished_row_and_keeps_its_finish_time(repo: Path) -> None:
    register(repo, "pj", 9)
    done(repo, "pj", 10)
    result = org(repo, "update", "pj", "--project", "alpha", "--outcome", "stopped", "--now", at(12))
    assert result["node"]["outcome"] == "stopped" and result["node"]["finished_at"] == at(10)
    org(repo, "update", "pj", "--outcome", "completed", "--now", at(13))  # a correction, on its own
    org(repo, "update", "pj", "--label", "alpha: shipped", "--now", at(14))
    node = nodes(repo)["pj"]
    assert (node["project"], node["outcome"], node["finished_at"]) == ("alpha", "completed", at(10))

    register(repo, "live", 9)
    org(repo, "update", "live", "--status", "done", "--outcome", "paused", "--now", at(15))
    assert (nodes(repo)["live"]["outcome"], nodes(repo)["live"]["finished_at"]) == ("paused", at(15))


def test_an_outcome_is_refused_where_it_would_contradict_the_row(repo: Path) -> None:
    register(repo, "live", 9)
    register(repo, "waits", 9, "--status", "waiting")
    register(repo, "ended", 9)
    done(repo, "ended", 10)
    register(repo, "broken", 9)
    done(repo, "broken", 10, "--failed")
    code, _out, err = run(repo, "coord", "--name", "ops", "--host", "claude", "--no-attach", "--now", at(9))
    assert code == 0, err
    before = nodes(repo)
    for argv, message in (
        (["done", "live", "--failed", "--outcome", "completed"], "cannot combine --failed and --outcome"),
        (["update", "live", "--outcome", "completed"], "'live' is active"),
        (["update", "waits", "--outcome", "paused"], "'waits' is waiting"),
        (["update", "ended", "--status", "active", "--outcome", "completed"], "'ended' is active"),
        (["update", "ended", "--status", "failed", "--outcome", "completed"], "'ended' is failed"),
        (["update", "broken", "--outcome", "completed"], "'broken' is failed"),
        (["update", "baton:ops", "--outcome", "completed"], "'baton:ops' is active"),
        (["update", "nobody", "--outcome", "completed"], "unknown org node"),
    ):
        code, out, err = run(repo, "org", *argv)
        assert (code, out) == (1, "") and message in err, (argv, err)
    assert run(repo, "org", "done", "live", "--outcome", "finished")[0] == 2  # not one of the choices
    after = nodes(repo)
    assert {k: (v["status"], v["finished_at"], v["outcome"]) for k, v in after.items()} == {
        k: (v["status"], v["finished_at"], v["outcome"]) for k, v in before.items()
    }


def test_an_outcome_is_refused_on_a_finished_row_without_a_finish_time(repo: Path) -> None:
    register(repo, "pj", 9)
    done(repo, "pj", 10)
    with closing(sqlite3.connect(store_for(repo).db_path)) as conn:
        conn.execute("UPDATE org_nodes SET finished_at = NULL WHERE node_id = 'pj'")
        conn.commit()
    code, out, err = run(repo, "org", "update", "pj", "--outcome", "completed")
    assert (code, out) == (1, "") and "'pj' has no finish time" in err and "--status done" in err, err
    assert nodes(repo)["pj"]["outcome"] is None
    node = org(repo, "update", "pj", "--status", "done", "--outcome", "completed", "--now", at(12))["node"]
    assert (node["finished_at"], node["outcome"]) == (at(12), "completed")


def test_a_released_baton_node_takes_an_outcome(repo: Path) -> None:
    store = store_for(repo)
    store.start_baton(name="alpha", host="claude", start_dir=repo, status="active", now=at(9))
    store.release_baton(name="alpha", reason="finished", now=at(10))
    node = org(repo, "update", "baton:alpha", "--project", "alpha", "--outcome", "completed")["node"]
    assert (node["status"], node["finished_at"], node["outcome"]) == ("released", at(10), "completed")
    store.start_baton(name="alpha", host="codex", start_dir=repo, status="active", now=at(11))
    store.release_baton(name="alpha", now=at(12))
    assert nodes(repo)["baton:alpha"]["outcome"] is None


def test_an_outcome_lasts_only_while_the_row_stays_finished_as_it_was(repo: Path) -> None:
    register(repo, "pj", 9)
    done(repo, "pj", 10, "--outcome", "completed")
    older_cli(repo, "pj", "active", 11)
    assert nodes(repo)["pj"]["outcome"] is None
    older_cli(repo, "pj", "done", 12)
    assert nodes(repo)["pj"]["outcome"] is None, "the outcome belonged to the earlier finish"
    org(repo, "update", "pj", "--outcome", "completed")
    assert nodes(repo)["pj"]["outcome"] == "completed"
    done(repo, "pj", 13)
    assert nodes(repo)["pj"]["outcome"] is None


@pytest.mark.parametrize("fmt", TEXT_FORMATS)
def test_the_org_text_output_does_not_show_outcomes(repo: Path, fmt: str) -> None:
    register(repo, "pj", 9, "--project", "alpha")
    done(repo, "pj", 10)
    argv = ("org", "--all", "--format", fmt, "--now", at(15))
    before = run(repo, *argv)
    org(repo, "update", "pj", "--outcome", "completed")
    assert run(repo, *argv) == before


# The view.


async def completed(pilot) -> None:
    """Wait for the first read and switch to the completed projects."""
    await loaded(pilot)
    await press(pilot, "v", "v")
    assert "PORTULA │ COMPLETED │" in text(pilot.app, "#subject")


def listing(app) -> list[tuple[str, str]]:
    """The state and project of every row, whichever of them are collapsed."""
    return [
        (state, cell.split(" ", 1)[1] if cell[0] in "▶▼" else cell)
        for state, cell in zip(column(app, "completed", "STATE"), column(app, "completed", TREE_COLUMN))
    ]


@pytest.fixture
def history(repo: Path) -> BatonStore:
    store = store_for(repo)
    write_history(store, repo)
    return store


@pytest.fixture
def corrected(history: BatonStore, repo: Path) -> BatonStore:
    correct(lambda argv: org(repo, *argv))
    return history


@pytest.mark.asyncio
@pytest.mark.parametrize("size", [(120, 32), (80, 24), (55, 24)])
async def test_a_store_of_the_previous_release_shows_its_finished_rows_apart(
    history: BatonStore, size: tuple[int, int]
) -> None:
    recorded = history.snapshot().org_nodes
    before = _snapshot_store_dir(history.roots.state_root)
    app = build(history, now=HISTORY_NOW)
    async with app.run_test(size=size) as pilot:
        await completed(pilot)
        assert "0 completed · 0 running (+1 untagged)" in text(app, "#subject")
        assert listing(app) == [("—", UNTAGGED)], "no label is parsed into a project"
        # The finished rows, and what connects them: the baton, the running session, and its epic.
        assert 230 <= len(recorded) <= 250
        hidden = int(column(app, "completed", TREE_COLUMN)[0].split()[0][1:])
        finished = sum(1 for n in recorded if n["finished_at"])
        assert finished < hidden <= finished + 3
        assert "org update" in text(app, "#detail")
        # Expanded, it is an overview of the coordinator sessions to tag, each one collapsed.
        await press(pilot, "space")
        shown = keys(app, "completed")
        assert shown[:2] == ["no project", "baton:portfolio"]
        assert set(shown[2:-2]) == {str(n["node_id"]) for n in recorded if n["role"] == "project-coordinator"}
        await press(pilot, "E")
        assert len(keys(app, "completed")) == hidden + 1
    assert _snapshot_store_dir(history.roots.state_root) == before


@pytest.mark.asyncio
@pytest.mark.parametrize("size", [(120, 32), (80, 24), (55, 24)])
async def test_each_completed_project_is_one_row_newest_first(
    corrected: BatonStore, size: tuple[int, int]
) -> None:
    app = build(corrected, now=HISTORY_NOW)
    async with app.run_test(size=size) as pilot:
        await completed(pilot)
        table = app.query_one("#completed", DataTable)
        assert table.has_focus
        assert text(app, "#subject").startswith("PORTULA │ COMPLETED │ 2 completed · 1 running · all batons")
        expected = [
            ("completed", "retry-headers"),
            ("completed", "usage-billing"),
            ("no outcome", "theme-tokens"),
            ("no outcome", "audit-log"),
            ("—", UNTAGGED),
        ]
        assert listing(app) == expected
        # Five sessions, of which four have an epic with six workers and reviewers.
        shown = rendered_table_column(app, "completed", TREE_COLUMN)
        assert shown[:2] == ["▶33 retry-headers", "▶34 usage-billing"] if size[0] >= 80 else (
            [cell[:12] for cell in shown[:2]] == ["▶33 retry-he", "▶34 usage-bi"]
        )
        assert rendered_table_column(app, "completed", "STATE") == [state for state, _name in expected]
        finished = rendered_table_column(app, "completed", "FINISHED")
        day = ["2026-11-06", "2026-11-03", "2026-11-26", "2026-11-17", "—"]
        assert finished == (
            [f"{d} {t}" for d, t in zip(day, ("00:30", "08:30", "08:30", "16:30"))] + ["—"]
            if size[0] >= 80 else day
        )
        # From the first session's start to the finish of the one that ended the project.
        assert rendered_table_column(app, "completed", "TOOK") == ["1d", "1d", "23h", "1d", "—"]
        labels = column(app, "completed", "LABEL")
        assert labels[:2] == [
            "retry-headers: keep Retry-After on 429 retries", "usage-billing: ship usage-based invoices",
        ]
        # What the owner has to see fits; only ROLE may need a sideways scroll in a split pane.
        needed = sum(c.get_render_width(table) for c in table.ordered_columns[:5 if size[0] < 80 else 6])
        assert needed <= table.size.width
        if size[0] >= 80:
            assert table.max_scroll_x == 0

        # Expanding shows all sessions of the project, and nothing of another one.
        await press(pilot, "space")
        project_keys = keys(app, "completed")[1:34]
        sessions = [session_id("retry-headers", index) for index in range(5)]
        assert [key for key in project_keys if key in sessions] == [sessions[0], sessions[1], sessions[2], sessions[3], sessions[4]]
        assert all(any(key.startswith(s) for s in sessions) for key in project_keys)
        await press(pilot, "E")
        everything = set(keys(app, "completed"))
        for project, _goal, count, ending in PROJECTS:
            if ending in ("stopped", "paused", "failed", "running", "restarted"):
                assert not everything & {session_id(project, index) for index in range(count)}, project


SCENARIOS: dict[str, tuple[list[tuple[str, ...]], str | None]] = {
    "completed": ([("start", "a", "9"), ("done", "a", "10", "completed")], "completed"),
    "successor completed": (
        [("start", "a", "9"), ("done", "a", "10", "handed-over"), ("start", "b", "10"),
         ("done", "b", "11", "completed")],
        "completed",
    ),
    "handed over after its successor completed": (
        [("start", "a", "9"), ("start", "b", "10"), ("done", "b", "11", "completed"),
         ("done", "a", "12", "handed-over")],
        "completed",
    ),
    "a straggler finished later": (
        [("start", "a", "9"), ("worker", "w", "10", "a"), ("done", "a", "11", "completed"),
         ("done", "w", "12")],
        "completed",
    ),
    "a straggler still runs": (
        [("start", "a", "9"), ("worker", "w", "10", "a"), ("done", "a", "11", "completed")], None,
    ),
    "stopped": ([("start", "a", "9"), ("done", "a", "10", "stopped")], None),
    "paused": ([("start", "a", "9"), ("done", "a", "10", "paused")], None),
    "paused, then completed": (
        [("start", "a", "9"), ("done", "a", "10", "paused"), ("start", "b", "11"),
         ("done", "b", "12", "completed")],
        "completed",
    ),
    "completed, then stopped": (
        [("start", "a", "9"), ("start", "b", "9"), ("done", "a", "10", "completed"),
         ("done", "b", "11", "stopped")],
        None,
    ),
    "completed and stopped at the same time": (
        [("start", "a", "9"), ("start", "b", "9"), ("done", "a", "10", "completed"),
         ("done", "b", "10", "stopped")],
        None,
    ),
    "failed": ([("start", "a", "9"), ("done", "a", "10", "failed")], None),
    "failed after completion": (
        [("start", "a", "9"), ("start", "b", "9"), ("done", "a", "10", "completed"),
         ("done", "b", "11", "failed")],
        None,
    ),
    "a failed worker does not fail the project": (
        [("start", "a", "9"), ("worker", "w", "10", "a"), ("done", "w", "11", "failed"),
         ("done", "a", "12", "completed")],
        "completed",
    ),
    "handed over only": ([("start", "a", "9"), ("done", "a", "10", "handed-over")], "no outcome"),
    "no outcome": ([("start", "a", "9"), ("done", "a", "10")], "no outcome"),
    "a worker's outcome is not the project's": (
        [("start", "a", "9"), ("worker", "w", "10", "a"), ("done", "w", "11", "completed"),
         ("done", "a", "12", "handed-over")],
        "no outcome",
    ),
    "running": ([("start", "a", "9")], None),
    "waiting": ([("start", "a", "9"), ("older", "a", "10", "waiting")], None),
    "started again": (
        [("start", "a", "9"), ("done", "a", "10", "completed"), ("start", "b", "11")], None,
    ),
    "started again and handed over": (
        [("start", "a", "9"), ("done", "a", "10", "completed"), ("start", "b", "11"),
         ("done", "b", "12", "handed-over")],
        None,
    ),
    "started again and finished without an outcome": (
        [("start", "a", "9"), ("done", "a", "10", "completed"), ("start", "b", "11"), ("done", "b", "12")],
        None,
    ),
    "the same row started again and finished by an older release": (
        [("start", "a", "9"), ("done", "a", "10", "completed"), ("older", "a", "11", "active"),
         ("older", "a", "12", "done")],
        None,
    ),
    "a stopped row ran again after another one completed": (
        [("start", "a", "9"), ("start", "b", "9"), ("done", "a", "10", "completed"),
         ("done", "b", "11", "stopped"), ("older", "b", "12", "active"), ("older", "b", "13", "done")],
        None,
    ),
    "an earlier session that had handed over ran again": (
        [("start", "a", "9"), ("done", "a", "10", "handed-over"), ("start", "b", "10"),
         ("done", "b", "11", "completed"), ("older", "a", "12", "active"), ("done", "a", "13")],
        None,
    ),
    "an earlier session that never had an outcome ran again": (
        [("start", "a", "9"), ("done", "a", "10"), ("start", "b", "10"),
         ("done", "b", "11", "completed"), ("older", "a", "12", "active"), ("older", "a", "13", "done")],
        None,
    ),
    "a session open at the completion was closed later without an outcome": (
        [("start", "a", "9"), ("start", "b", "10"), ("done", "b", "11", "completed"), ("done", "a", "12")],
        None,
    ),
    "a session without an outcome finished at the same time": (
        [("start", "a", "9"), ("start", "b", "10"), ("done", "b", "11", "completed"), ("done", "a", "11")],
        "completed",
    ),
    "a session that ran again was then closed as handed over": (
        [("start", "a", "9"), ("done", "a", "10", "handed-over"), ("start", "b", "10"),
         ("done", "b", "11", "completed"), ("older", "a", "12", "active"),
         ("done", "a", "13", "handed-over")],
        "completed",
    ),
    "started again and completed again": (
        [("start", "a", "9"), ("done", "a", "10", "completed"), ("older", "a", "11", "active"),
         ("done", "a", "12", "completed")],
        "completed",
    ),
}


@pytest.mark.asyncio
@pytest.mark.parametrize("name", SCENARIOS)
async def test_only_a_project_that_ended_completed_is_listed_as_completed(repo: Path, name: str) -> None:
    steps, state = SCENARIOS[name]
    for step, node_id, hour, *rest in steps:
        if step == "start":
            register(repo, node_id, int(hour), "--project", "alpha")
        elif step == "worker":
            register(repo, node_id, int(hour), "--parent", rest[0], role="leaf-worker")
        elif step == "older":
            older_cli(repo, node_id, rest[0], int(hour))
        else:
            how = {(): (), ("failed",): ("--failed",)}.get(tuple(rest), ("--outcome", *rest))
            done(repo, node_id, int(hour), *how)
    app = build(store_for(repo))
    async with app.run_test(size=(100, 32)) as pilot:
        await completed(pilot)
        assert listing(app) == ([(state, "alpha")] if state else [])
        running = any(n["status"] in ("active", "waiting") for n in nodes(repo).values())
        assert (
            f"{int(state == 'completed')} completed · {int(running)} running · " in text(app, "#subject")
        )


@pytest.mark.asyncio
async def test_a_row_without_a_project_belongs_to_its_nearest_ancestors(repo: Path) -> None:
    register(repo, "top", 8, role="portfolio-coordinator")
    register(repo, "a", 9, "--parent", "top")
    register(repo, "epic", 9, "--parent", "a", role="epic-coordinator")
    register(repo, "leaf", 9, "--parent", "epic", role="leaf-worker")
    register(repo, "guest", 9, "--parent", "epic", "--project", "beta")
    register(repo, "back", 9, "--parent", "guest", "--project", "alpha", role="reviewer")
    register(repo, "idle", 9, "--parent", "top", role="reviewer")
    done(repo, "guest", 11, "--outcome", "completed", "--recursive")
    done(repo, "a", 12, "--recursive")
    org(repo, "update", "a", "--project", "alpha", "--outcome", "completed")
    app = build(store_for(repo))
    async with app.run_test(size=(120, 32)) as pilot:
        await completed(pilot)
        # `top` and `idle` run and have no project; nothing of them has finished.
        assert column(app, "completed", TREE_COLUMN) == ["▶4 alpha", "▶1 beta"]
        await press(pilot, "E")
        assert column(app, "completed", TREE_COLUMN) == [
            "▼ alpha", "└─ ▼ a", "   └─ ▼ epic", "      ├─ leaf", "      └─ back", "▼ beta", "└─ guest",
        ]
        assert "0 running" in text(app, "#subject") and "untagged" not in text(app, "#subject")

        done(repo, "idle", 13)
        await refresh(pilot)
        assert column(app, "completed", TREE_COLUMN)[-1] == f"▶2 {UNTAGGED}"
        await press(pilot, *["down"] * 9, "space")
        assert list(zip(column(app, "completed", "STATE"), column(app, "completed", TREE_COLUMN)))[-3:] == [
            ("—", f"▼ {UNTAGGED}"), ("active", "└─ ▼ top"), ("!done", "   └─ idle"),  # a reviewer right below a portfolio
        ]


@pytest.fixture
def two(repo: Path) -> BatonStore:
    """Two completed projects of two batons, on two hosts."""
    store = store_for(repo)
    for hour, (name, host, outcome) in enumerate(
        (("alpha", "claude", "completed"), ("beta", "codex", "completed")), start=9
    ):
        store.start_baton(name=f"b-{name}", host=host, start_dir=repo, status="active", now=at(8))
        register(repo, f"pj:{name}", hour, "--project", name, "--parent", f"baton:b-{name}", "--host", host)
        register(repo, f"epic:{name}", hour, "--parent", f"pj:{name}", "--host", host, role="epic-coordinator")
        register(repo, f"leaf:{name}", hour, "--parent", f"epic:{name}", "--host", "agy", role="leaf-worker")
        register(repo, f"rev:{name}", hour, "--parent", f"epic:{name}", "--host", host, role="reviewer")
        done(repo, f"pj:{name}", hour + 2, "--recursive", "--outcome", outcome, "--label", f"{name}: shipped")
    return store


@pytest.mark.asyncio
async def test_the_tree_keys_work_as_in_the_org_chart_and_keep_their_own_state(two: BatonStore, repo: Path) -> None:
    app = build(two)
    async with app.run_test(size=(100, 32)) as pilot:
        await loaded(pilot)
        chart = keys(app, "org")
        await press(pilot, "v")
        assert "v completed" in text(app, "#subject")
        await press(pilot, "tab")
        assert text(app, "#subject").endswith("v org")
        top = keys(app, "completed")
        assert len(top) == 2 and column(app, "completed", TREE_COLUMN) == ["▶4 beta", "▶4 alpha"]
        for number, (key, count, cell) in enumerate((
            ("left", 2, "▶4 beta"),  # collapsed, and without a parent
            ("right", 6, "▼ beta"),
            ("right", 6, "└─ ▼ pj:beta"),
            ("right", 6, "   └─ ▼ epic:beta"),
            ("left", 4, "   └─ ▶2 epic:beta"),
            ("left", 4, "└─ ▼ pj:beta"),
            ("space", 3, "└─ ▶3 pj:beta"),
            ("space", 4, "└─ ▼ pj:beta"),  # the epic inside is still collapsed
            ("E", 10, "└─ ▼ pj:beta"),
            ("C", 2, "▶4 beta"),
        )):
            await press(pilot, key)
            row = app.query_one("#completed", DataTable).cursor_row
            assert (len(keys(app, "completed")), column(app, "completed", TREE_COLUMN)[row]) == (count, cell), (number, key)

        # The state and the selection survive reads, filters, a resize, and the other views.
        await press(pilot, "right", "right", "right", "right")
        assert selected(app, "completed") == "leaf:beta"
        await refresh(pilot)
        await pick(pilot, "f", "leaf")
        assert column(app, "completed", TREE_COLUMN)[:2] == ["▼ beta", "└─ ▼ pj:beta"]
        assert "rev:beta" not in keys(app, "completed")
        await pick(pilot, "f", "all")
        await pilot.resize_terminal(80, 24)
        await press(pilot, "v")
        assert keys(app, "org") == chart, "expanding a project here expands nothing there"
        await press(pilot, "E", "C", "v", "v")
        assert selected(app, "completed") == "leaf:beta" and len(keys(app, "completed")) == 6

        # The project starts again: its row goes, and comes back expanded when it completes.
        register(repo, "pj:beta-2", 13, "--project", "beta")
        await refresh(pilot)
        assert column(app, "completed", TREE_COLUMN) == ["▶4 alpha"]
        assert "1 completed · 1 running" in text(app, "#subject")
        done(repo, "pj:beta-2", 14, "--outcome", "completed", "--label", "beta: shipped again")
        await refresh(pilot)
        assert column(app, "completed", TREE_COLUMN)[0] == "▼ beta"
        assert column(app, "completed", "LABEL")[0] == "beta: shipped again"
        assert column(app, "completed", "TOOK")[0] == "4h"


@pytest.mark.asyncio
async def test_the_filters_apply_as_in_the_org_chart(two: BatonStore, repo: Path) -> None:
    app = build(two)
    async with app.run_test(size=(120, 32)) as pilot:
        await completed(pilot)
        await pick(pilot, "p", "alpha")
        assert column(app, "completed", TREE_COLUMN) == ["▶4 alpha"]
        assert "1 completed · 0 running · all batons · alpha · all roles" in text(app, "#subject")
        await pick(pilot, "p", "all")
        await pick(pilot, "f", "review")
        assert column(app, "completed", TREE_COLUMN) == ["▶3 beta", "▶3 alpha"], "matches and what connects them"
        await pick(pilot, "f", "all")
        await pick(pilot, "o", "codex")
        assert column(app, "completed", TREE_COLUMN) == ["▶3 beta"]
        await pick(pilot, "o", "all")
        await pick(pilot, "b", "b-alpha")
        assert column(app, "completed", TREE_COLUMN) == ["▶4 alpha"]

        # A filter hides rows; it does not change how a project ended.
        register(repo, "pj:elsewhere", 13, "--project", "alpha", "--parent", "baton:b-beta")
        await refresh(pilot)
        assert keys(app, "completed") == []
        assert "0 completed · 1 running" in text(app, "#subject")
        await pick(pilot, "b", "all")
        assert "1 completed · 1 running" in text(app, "#subject")


@pytest.mark.asyncio
async def test_the_detail_pane_and_enter_describe_the_project_and_its_nodes(two: BatonStore, repo: Path) -> None:
    register(repo, "pj:gamma", 9, "--project", "gamma")
    done(repo, "pj:gamma", 10)
    app = build(two)
    async with app.run_test(size=(100, 32)) as pilot:
        await completed(pilot)
        assert text(app, "#rule") == "── project beta"
        detail = text(app, "#detail")
        assert "project beta · completed 2026-12-20T12:00:00Z · took 2h" in detail
        assert "recorded on pj:beta · project-coordinator · codex" in detail
        assert "label beta: shipped" in detail
        assert "1 coordinator session · 4 nodes · first created 2026-12-20T10:00:00Z" in detail
        await press(pilot, "enter")
        assert text(app, "#show-title") == "project beta"
        assert "pj:beta · project-coordinator · done · completed · beta: shipped" in text(app, "#show-body")
        org(repo, "update", "pj:beta", "--outcome", "stopped")
        app.action_refresh()
        await until(pilot, lambda: "not completed" in text(app, "#show-body"), what="the open project to change")
        await press(pilot, "escape", "home", "right", "right")
        assert selected(app, "completed") == "pj:alpha"
        assert "status done · finished 2026-12-20T11:00:00Z · outcome completed" in text(app, "#detail")
        await press(pilot, "enter")
        assert text(app, "#show-title") == "project-coordinator · pj:alpha"
        await press(pilot, "escape", *["down"] * 9)
        assert "no recorded outcome" in text(app, "#detail")
        assert "portula org update pj:gamma --outcome" in text(app, "#detail")


@pytest.mark.asyncio
async def test_the_other_views_do_not_change_with_outcomes(two: BatonStore, repo: Path) -> None:
    async def tables() -> list[object]:
        app = build(two)
        async with app.run_test(size=(120, 32)) as pilot:
            await loaded(pilot)
            seen: list[object] = []
            for _ in range(2):
                await press(pilot, "E")
                for name in ("org", "batons"):
                    table = app.query_one(f"#{name}", DataTable)
                    seen.append([[c.plain for c in table.get_row(r.key)] for r in table.ordered_rows])
                await press(pilot, "h")
            return seen

    before = await tables()
    org(repo, "update", "pj:beta", "--outcome", "stopped")
    assert await tables() == before
