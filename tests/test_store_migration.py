"""Upgrades of the stores that 0.1.0, 0.2.0, and the version after it wrote: reading and first write."""

from __future__ import annotations

from contextlib import closing
import json
import os
from pathlib import Path
import shlex
import sqlite3

import pytest

import legacy_stores
from portula import tui
from portula.config import load_config
from portula.store import BatonStore
from test_coord_handoff import fake_tmux_bin, init_git_repo  # noqa: F401 (autouse fake_tmux_bin)
from test_zellij_backend import windows_mux, zellij  # noqa: F401 (Windows fixtures)
from test_org_hierarchy import run_cli, run_json

VERSIONS = ["0.1.0", "0.2.0", "unreleased"]
T0, T1, T2 = "2026-12-19T01:00:00Z", "2026-12-19T02:00:00Z", "2026-12-19T03:00:00Z"
NOW = "2026-12-19T04:00:00Z"


def legacy_rows(version: str, repo: Path) -> dict[str, list[dict[str, object]]]:
    """One coordinator history: `ops` went from Claude to Codex, `old` ended, and a worker ran."""
    folder = {} if version == "0.1.0" else {"start_dir": str(repo), "start_repository": str(repo / ".git")}
    stamps = {"created_at": T0, "updated_at": T1}
    rows: dict[str, list[dict[str, object]]] = {
        "sessions": [
            {"host": "claude", "session_id": "first", "role": "workstream-coordinator", "status": "released",
             **stamps, "baton_released_at": T1},
            {"host": "codex", "session_id": "second", "role": "workstream-coordinator", "status": "active", **stamps},
            {"host": "agy", "session_id": "worker", "role": "leaf-worker", "status": "active", **stamps},
            {"host": "agy", "session_id": "epic", "role": "epic-coordinator", "status": "active", **stamps},
        ],
        "coordinator_baton": [
            {"workstream": "ops", "generation": 2, "host": "codex", "session_id": "second", "status": "active",
             "reason": "claude ran low", "previous_host": "claude", "previous_session_id": "first",
             "last_handoff_at": T1, **stamps, **folder},
            {"workstream": "old", "host": "agy", "session_id": "agy-1", "launch_mode": "agy-ls",
             "status": "released", **stamps, **folder},
        ],
        "coordinator_handoffs": [
            {"workstream": "ops", "generation": 1, "to_host": "claude", "to_session_id": "first",
             "trigger": "start", "created_at": T0},
            {"workstream": "ops", "generation": 2, "from_host": "claude", "from_session_id": "first",
             "to_host": "codex", "to_session_id": "second", "trigger": "low-credit",
             "reason": "claude ran low", "created_at": T1},
        ],
    }
    if version == "unreleased":
        rows["coordinator_baton"].append(
            {"workstream": "ops-api", "host": "claude", "session_id": "child", "status": "active", **stamps,
             **folder, "parent_workstream": "ops"}
        )
        rows["sessions"].append(
            {"host": "claude", "session_id": "child", "role": "workstream-coordinator", "status": "active",
             **stamps}
        )
        node = {"status": "active", "created_at": T0, "updated_at": T1}
        rows["org_nodes"] = [
            {"node_id": "pf", "role": "portfolio-coordinator", "source": "cli", "label": "All work", **node},
            {"node_id": "ws:ops", "parent_node_id": "pf", "workstream": "ops", "host": "codex",
             "session_id": "second", "role": "workstream-coordinator", "source": "baton", **node},
            {"node_id": "ws:ops-api", "parent_node_id": "ws:ops", "workstream": "ops-api", "host": "claude",
             "role": "workstream-coordinator", "source": "baton", **node},
            {"node_id": "agy:worker", "parent_node_id": "ws:ops", "workstream": "ops", "host": "agy",
             "session_id": "worker", "role": "leaf-worker", "source": "hook", "pid": 42, **node},
            # The prefix was not reserved yet.
            {"node_id": "baton:ops", "parent_node_id": "agy:worker", "role": "reviewer", "source": "cli", **node},
        ]
    return rows


class Legacy:
    """A legacy store named with ``--state-dir``, as 0.1.0's own notice names it."""

    def __init__(self, tmp_path: Path, version: str) -> None:
        self.version = version
        self.repo = init_git_repo(tmp_path / "repo")
        self.root = tmp_path / "state"
        self.database = legacy_stores.write_store(self.root, version, legacy_rows(version, self.repo))
        self.children = ["ops-api"] if version == "unreleased" else []

    def json(self, *argv: str, **env: str) -> dict[str, object]:
        command = [*argv, "--state-dir", str(self.root), "--now", NOW]
        return run_json(command, cwd=self.repo, env=env)

    def content(self) -> list[str]:
        """Everything in the database, tables included, in the order that SQLite dumps it."""
        conn = sqlite3.connect(f"file:{self.database}?mode=ro", uri=True)
        try:
            return list(conn.iterdump())
        finally:
            conn.close()

    def schema(self) -> dict[str, str]:
        return schema_of(self.database)


def schema_of(database: Path) -> dict[str, str]:
    conn = sqlite3.connect(database)
    try:
        return dict(conn.execute("SELECT name, sql FROM sqlite_master WHERE sql IS NOT NULL").fetchall())
    finally:
        conn.close()


@pytest.fixture(params=VERSIONS)
def legacy(request: pytest.FixtureRequest, tmp_path: Path) -> Legacy:
    return Legacy(tmp_path, request.param)


def assert_history(legacy: Legacy) -> None:
    """The store reads as the same history under this release's names and roles."""
    status = legacy.json("status")
    batons = {b["name"]: b for b in status["coordinator_batons"]}
    assert {"ops", "old", *legacy.children} <= set(batons)
    ops = batons["ops"]
    assert (ops["role"], ops["generation"], ops["host"], ops["session_id"]) == (
        "portfolio-coordinator", 2, "codex", "second",
    )
    assert (ops["reason"], ops["previous_session_id"], ops["last_handoff_at"], ops["created_at"]) == (
        "claude ran low", "first", T1, T0,
    )
    assert ops["start_dir"] == (None if legacy.version == "0.1.0" else str(legacy.repo))
    assert (batons["old"]["status"], batons["old"]["launch_mode"]) == ("released", "agy-ls")
    for child in legacy.children:
        assert (batons[child]["role"], batons[child]["parent_name"]) == ("project-coordinator", "ops")
    handoffs = [h for h in status["handoffs"] if h["name"] == "ops"]
    assert [(h["generation"], h["trigger"], h["to_session_id"]) for h in handoffs][:2] == [
        (1, "start", "first"), (2, "low-credit", "second"),
    ]
    sessions = {
        s["session_id"]: (s["role"], s["baton_holder"])
        for s in [*status["active_sessions"], *status["historical_sessions"]]
    }
    expected = {
        "first": ("portfolio-coordinator", True), "second": ("portfolio-coordinator", True),
        "worker": ("leaf-worker", False), "epic": ("epic-coordinator", False),
    }
    if legacy.children:
        expected["child"] = ("project-coordinator", True)
    assert sessions == expected


def assert_org(legacy: Legacy) -> None:
    nodes = {n["node_id"]: n for n in legacy.json("org", "--all")["nodes"]}
    assert all(node["project"] is None for node in nodes.values())
    assert (nodes["baton:ops"]["role"], nodes["baton:ops"]["source"]) == ("portfolio-coordinator", "baton")
    assert nodes["baton:old"]["status"] == "released"
    assert not any(node_id.startswith("ws:") for node_id in nodes)
    if legacy.version == "unreleased":
        assert nodes["baton:ops"]["parent_node_id"] == "pf"
        assert (nodes["baton:ops-api"]["parent_node_id"], nodes["baton:ops-api"]["role"]) == (
            "baton:ops", "project-coordinator",
        )
        worker = nodes["agy:worker"]
        assert (worker["parent_node_id"], worker["baton"], worker["pid"]) == ("baton:ops", "ops", 42)
        # A node that used the name of a baton's own node keeps its place under another name.
        assert (nodes["node:baton:ops"]["role"], nodes["node:baton:ops"]["parent_node_id"]) == (
            "reviewer", "agy:worker",
        )


# --- reading ----------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "command",
    [
        ["status"], ["org", "--all"], ["org", "--format", "mermaid"], ["org", "--baton", "ops"],
        ["attach", "--name", "ops", "--print-command"],
    ],
    ids=" ".join,
)
def test_reading_commands_work_on_a_legacy_store_without_changing_it(legacy: Legacy, command: list[str]) -> None:
    before = legacy.content()
    code, out, err = run_cli([*command, "--state-dir", str(legacy.root)], cwd=legacy.repo)
    assert (code, err) == (0, "")
    assert "ops" in out and "workstream" not in out
    assert legacy.content() == before


def test_a_legacy_store_reads_as_the_same_history(legacy: Legacy) -> None:
    before = legacy.content()
    assert_history(legacy)
    assert_org(legacy)
    assert legacy.content() == before


@pytest.mark.asyncio
async def test_the_interactive_view_shows_a_legacy_store_without_changing_it(legacy: Legacy) -> None:
    before = legacy.content()
    store = BatonStore(load_config(start_dir=legacy.repo, state_dir=legacy.root).roots)
    app = tui.build_app(store, env=dict(os.environ), refresh_interval=3600.0, now=NOW)
    async with app.run_test(size=(120, 32)) as pilot:
        for _ in range(400):
            await pilot.pause(0.01)
            if app._snapshot is not None:
                break
        await pilot.press("h", "v")
        await pilot.pause()
        table = app.query_one("#batons")
        assert sorted(str(row.key.value) for row in table.ordered_rows) == sorted(["old", "ops", *legacy.children])
        assert app.query_one("#org").row_count >= 2
    assert legacy.content() == before


@pytest.mark.parametrize("version", ["0.1.0", "0.2.0"])
def test_only_a_0_1_0_store_in_the_repository_is_reported(tmp_path: Path, version: str) -> None:
    repo = init_git_repo(tmp_path / "repo")
    old = repo / ".git" / "portula"
    database = legacy_stores.write_store(old, version, legacy_rows(version, repo))
    before = database.read_bytes()
    for command in (["status"], ["coord", "--host", "codex", "--no-attach"]):
        code, _, err = run_cli(command, cwd=repo)
        assert code == 0, err
        release = f"Release it with: portula handoff --release --name ops --state-dir {shlex.quote(str(old))}"
        assert (release in err) is (version == "0.1.0")
        assert (err == "") is (version != "0.1.0")
    assert database.read_bytes() == before
    assert sorted(p.name for p in old.iterdir()) == ["portula.sqlite3", "store.json"]


# --- the first write --------------------------------------------------------------------------

WRITES = {
    "coord": ["coord", "--name", "new", "--host", "claude", "--no-attach"],
    "coord-child": ["coord", "--name", "new", "--parent", "ops", "--host", "claude", "--no-attach"],
    "release": ["handoff", "--release", "--name", "ops"],
    "handoff": ["handoff", "--to", "agy", "--name", "ops"],
    "register": ["org", "register", "--role", "project-coordinator", "--id", "project:first", "--parent", "baton:ops"],
}


def assert_migration_integrity(database: Path) -> None:
    with closing(sqlite3.connect(database)) as conn:
        assert conn.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
        released = conn.execute("SELECT baton_released_at FROM sessions WHERE session_id = 'first'").fetchone()
    assert released == (T1,)


def test_a_failed_migration_integrity_assertion_closes_its_connection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    legacy = Legacy(tmp_path, "0.2.0")
    legacy.json(*WRITES["register"])

    class BadIntegrity(sqlite3.Connection):
        def execute(self, sql: str, parameters: tuple[object, ...] = (), /) -> sqlite3.Cursor:
            if sql == "PRAGMA integrity_check":
                sql = "SELECT 'simulated corruption'"
            return super().execute(sql, parameters)

    with closing(sqlite3.connect(legacy.database, factory=BadIntegrity)) as conn:
        monkeypatch.setattr(sqlite3, "connect", lambda database: conn)
        with pytest.raises(AssertionError, match="simulated corruption"):
            assert_migration_integrity(legacy.database)
        with pytest.raises(sqlite3.ProgrammingError, match="closed database"):
            conn.execute("SELECT 1")


@pytest.mark.parametrize("write", WRITES)
def test_the_first_write_upgrades_the_store_in_place(legacy: Legacy, tmp_path: Path, write: str) -> None:
    written = legacy.json(*WRITES[write])

    # The upgraded database is the one that a new store has, with nothing left over.
    fresh = tmp_path / "fresh"
    run_json(["coord", "--host", "codex", "--no-attach", "--state-dir", str(fresh)], cwd=legacy.repo)
    assert legacy.schema() == schema_of(fresh / "portula.sqlite3")
    assert_migration_integrity(legacy.database)

    batons = {b["name"]: b for b in legacy.json("status")["coordinator_batons"]}
    if write in ("release", "handoff"):
        assert batons["ops"]["status"] == ("released" if write == "release" else "pending_launch")
    else:
        assert_history(legacy)
        assert_org(legacy)
    if write == "register":
        assert (written["node"]["parent_node_id"], written["node"]["baton"]) == ("baton:ops", "ops")
    if write == "coord-child":
        assert (batons["new"]["role"], batons["new"]["parent_name"]) == ("project-coordinator", "ops")

    # The next write finds nothing left to upgrade.
    legacy.json("org", "register", "--role", "project-coordinator", "--id", "later", "--parent", "baton:ops")
    assert {"baton:ops", "later"} <= {n["node_id"] for n in legacy.json("org", "--all")["nodes"]}


def test_a_coordinator_that_a_legacy_baton_left_is_not_active_again_after_the_upgrade(legacy: Legacy) -> None:
    for session_id, told in (("first", False), ("second", True)):
        host = {"first": "claude", "second": "codex"}[session_id]
        code, out, err = run_cli(
            ["hook", "session-start", "--host", host, "--state-dir", str(legacy.root)],
            cwd=legacy.repo,
            stdin_text=json.dumps({"session_id": session_id, "source": "resume", "cwd": str(legacy.repo)}),
        )
        assert code == 0, err
        assert bool(json.loads(out)) is told
    legacy.json(*WRITES["register"])
    sessions = legacy.json("status")["active_sessions"]
    assert {s["session_id"] for s in sessions} == {
        "second", "worker", "epic", *(["child"] if legacy.children else []),
    }


def test_a_failed_upgrade_leaves_the_legacy_store_as_it_was(legacy: Legacy) -> None:
    before = legacy.content()
    code, _, err = run_cli(
        ["org", "register", "--role", "reviewer", "--id", "rev", "--parent", "rev", "--state-dir", str(legacy.root)],
        cwd=legacy.repo,
    )
    assert code == 1 and "cannot be its own parent" in err
    assert legacy.content() == before


def test_a_damaged_legacy_record_stays_damaged_and_stops_nothing_else(legacy: Legacy) -> None:
    conn = sqlite3.connect(legacy.database)
    conn.execute("PRAGMA ignore_check_constraints = ON")
    conn.execute("UPDATE coordinator_baton SET generation = 0 WHERE workstream = 'old'")
    conn.commit()
    conn.close()
    for step in ("read", "written"):
        status = legacy.json("status")
        assert [d["name"] for d in status["damaged_batons"]] == ["old"], step
        assert "ops" in {b["name"] for b in status["coordinator_batons"]}
        legacy.json(*WRITES["register"])
    replaced = legacy.json("coord", "--name", "old", "--host", "codex", "--force-new", "--no-attach")
    assert replaced["baton"]["host"] == "codex"
    assert legacy.json("status")["damaged_batons"] == []


def projectless_store(tmp_path: Path) -> tuple[Path, BatonStore]:
    """Freeze the org table from 0.5.0, before project was a column."""
    repo = init_git_repo(tmp_path / "repo")
    store = BatonStore(load_config(start_dir=repo).roots)
    store.create()
    conn = sqlite3.connect(store.db_path)
    try:
        conn.executescript("""
            DROP TABLE org_nodes;
            CREATE TABLE org_nodes (
                node_id TEXT PRIMARY KEY,
                parent_node_id TEXT,
                baton TEXT,
                role TEXT NOT NULL CHECK (role IN (
                    'portfolio-coordinator', 'project-coordinator', 'epic-coordinator', 'leaf-worker', 'reviewer'
                )),
                host TEXT CHECK (host IS NULL OR host IN ('codex', 'claude', 'agy')),
                session_id TEXT,
                agent_id TEXT,
                pid INTEGER,
                label TEXT,
                status TEXT NOT NULL CHECK (status IN ('active', 'waiting', 'done', 'failed', 'released')),
                source TEXT NOT NULL CHECK (source IN ('baton', 'hook', 'cli')),
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                finished_at TEXT
            );
            CREATE INDEX idx_org_nodes_baton ON org_nodes (baton);
            CREATE INDEX idx_org_nodes_parent ON org_nodes (parent_node_id);
        """)
        conn.executemany(
            "INSERT INTO org_nodes VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [
                ("project", None, "ops", "project-coordinator", "claude", "parent", None, 42,
                 "Project", "active", "cli", T0, T1, None),
                ("worker", "project", "ops", "leaf-worker", "claude", "parent", "worker", 43,
                 "Issue #41", "waiting", "hook", T0, T2, None),
                ("review", "project", "ops", "reviewer", None, None, None, None,
                 "Review", "done", "cli", T0, T2, T2),
            ],
        )
        conn.commit()
    finally:
        conn.close()
    return repo, store


def database_rows(store: BatonStore) -> tuple[list[dict[str, object]], list[str]]:
    conn = sqlite3.connect(store.db_path)
    conn.row_factory = sqlite3.Row
    try:
        rows = [dict(row) for row in conn.execute("SELECT * FROM org_nodes ORDER BY node_id")]
        return rows, list(conn.iterdump())
    finally:
        conn.close()


def test_projectless_store_reads_without_writes_and_migrates_without_row_loss(tmp_path: Path) -> None:
    repo, store = projectless_store(tmp_path)
    before, dump = database_rows(store)
    view = run_json(["org", "--all"], cwd=repo)
    assert len(view["nodes"]) == 3 and all(n["project"] is None for n in view["nodes"])
    assert run_json(["org", "--project", "portula"], cwd=repo)["nodes"] == []
    assert database_rows(store) == (before, dump)

    node = run_json(
        ["org", "register", "--id", "new", "--role", "reviewer", "--project", "portula"], cwd=repo,
    )["node"]
    assert node["project"] == "portula"
    after, _ = database_rows(store)
    old_rows = [row for row in after if row["node_id"] != "new"]
    assert all(
        row["fiber_id"] and str(row["fiber_id"]).startswith("fib-") and row["fiber_kind"] == "delegated"
        for row in old_rows
    )
    assert [
        {k: v for k, v in row.items() if k not in ("fiber_id", "fiber_kind")}
        for row in old_rows
    ] == [{**row, "project": None} for row in before]
    conn = sqlite3.connect(store.db_path)
    try:
        columns = {row[1]: row for row in conn.execute("PRAGMA table_info(org_nodes)")}
        assert columns["project"][2:5] == ("TEXT", 0, None)
        assert [row[2] for row in conn.execute("PRAGMA index_info(idx_org_nodes_project)")] == ["project"]
        assert conn.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
    finally:
        conn.close()

    # The migration is idempotent, and an existing non-null assignment survives later writes.
    run_json(["org", "register", "--id", "new", "--role", "reviewer"], cwd=repo)
    assert store.get_org_node("new")["project"] == "portula"
    assert len(store.list_org_nodes()) == 4


def test_failed_first_write_rolls_back_project_column_and_index(tmp_path: Path) -> None:
    repo, store = projectless_store(tmp_path)
    before = database_rows(store)
    code, _, err = run_cli(
        ["org", "register", "--id", "new", "--role", "reviewer", "--parent", "new", "--project", "portula"],
        cwd=repo,
    )
    assert code == 1 and "cannot be its own parent" in err
    assert database_rows(store) == before
