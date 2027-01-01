"""Behavioral tests for multi-layer coordinator/worker hierarchies, hooks, migrations, and `portula org`."""

from __future__ import annotations

import io
import json
import os
from pathlib import Path
import re
import shlex
import sqlite3
import subprocess

import pytest

from portula.cli import main as cli_main
from portula.config import load_config
from portula.coord import build_baton_env_vars
from portula.org import build_org_view
from portula.store import BatonStore
from test_coord_handoff import fake_tmux_bin, init_git_repo  # noqa: F401 (autouse fake_tmux_bin)
from test_zellij_backend import windows_mux, zellij  # noqa: F401 (Windows fixtures)

_STRIP_PREFIXES = ("PORTULA_", "CLAUDE", "CODEX_", "AGY_", "ANTIGRAVITY_")

V020_SCHEMA_SQL = """
CREATE TABLE sessions (
    host TEXT NOT NULL CHECK (host IN ('codex', 'claude', 'agy')),
    session_id TEXT NOT NULL,
    role TEXT NOT NULL CHECK (role IN ('workstream-coordinator', 'epic-coordinator', 'leaf-worker', 'reviewer')),
    status TEXT NOT NULL CHECK (status IN ('active', 'released')),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    baton_released_at TEXT,
    PRIMARY KEY (host, session_id)
);

CREATE TABLE coordinator_baton (
    workstream TEXT PRIMARY KEY,
    generation INTEGER NOT NULL DEFAULT 1 CHECK (generation >= 1),
    host TEXT NOT NULL CHECK (host IN ('codex', 'claude', 'agy')),
    session_id TEXT,
    launch_mode TEXT NOT NULL DEFAULT 'tmux' CHECK (launch_mode IN ('tmux', 'agy-ls', 'codex-queue')),
    status TEXT NOT NULL CHECK (status IN ('pending_launch', 'active', 'released')),
    pending_prompt TEXT,
    reason TEXT,
    previous_host TEXT CHECK (previous_host IS NULL OR previous_host IN ('codex', 'claude', 'agy')),
    previous_session_id TEXT,
    last_handoff_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    start_dir TEXT,
    start_repository TEXT
);

CREATE TABLE coordinator_handoffs (
    handoff_id INTEGER PRIMARY KEY AUTOINCREMENT,
    workstream TEXT NOT NULL,
    generation INTEGER NOT NULL CHECK (generation >= 1),
    from_host TEXT CHECK (from_host IS NULL OR from_host IN ('codex', 'claude', 'agy')),
    from_session_id TEXT,
    to_host TEXT NOT NULL CHECK (to_host IN ('codex', 'claude', 'agy')),
    to_session_id TEXT,
    trigger TEXT NOT NULL CHECK (trigger IN ('start', 'manual', 'low-credit', 'attach-override')),
    reason TEXT,
    created_at TEXT NOT NULL
);
"""


def run_cli(
    argv: list[str],
    *,
    cwd: Path,
    stdin_text: str = "",
    env: dict[str, str] | None = None,
) -> tuple[int, str, str]:
    out = io.StringIO()
    err = io.StringIO()
    clean = {k: v for k, v in os.environ.items() if not k.startswith(_STRIP_PREFIXES)}
    if env:
        clean.update(env)
    code = cli_main(
        argv,
        stdin=io.StringIO(stdin_text),
        stdout=out,
        stderr=err,
        env=clean,
        cwd=cwd,
    )
    return code, out.getvalue(), err.getvalue()


def run_json(
    argv: list[str],
    *,
    cwd: Path,
    stdin_text: str = "",
    env: dict[str, str] | None = None,
) -> dict[str, object]:
    full_argv = argv if "--json" in argv else [*argv, "--json"]
    code, out, err = run_cli(full_argv, cwd=cwd, stdin_text=stdin_text, env=env)
    assert code == 0, err
    return json.loads(out)


def store_for(path: Path) -> BatonStore:
    return BatonStore(load_config(start_dir=path).roots)


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    return init_git_repo(tmp_path / "repo")


@pytest.mark.parametrize("value", ["portula", "team/core", "Core_2", "工具", "p" * 128])
def test_normalize_project_accepts_printable_identifiers(value: str) -> None:
    from portula.validation import normalize_project

    assert normalize_project(value) == value


@pytest.mark.parametrize(
    "value",
    [None, 41, "", "p" * 129, "two projects", " portula", "portula ", "a\tb", "a\nb",
     "a\x00b", "a\x7fb", "a\u0085b", "a\u00a0b", "a\u200bb"],
)
def test_normalize_project_rejects_invalid_identifiers(value: object) -> None:
    from portula.validation import PortulaError, normalize_project

    with pytest.raises(PortulaError, match="project"):
        normalize_project(value)


def test_normalize_project_honors_field_and_length_limit() -> None:
    from portula.validation import PortulaError, normalize_project

    assert normalize_project("core", max_len=4) == "core"
    with pytest.raises(PortulaError, match="--project"):
        normalize_project("cores", field="--project", max_len=4)


def test_project_registration_precedence_and_subtree_inheritance(repo: Path) -> None:
    def register(node_id: str, *args: str, **env: str) -> dict:
        result = run_json(
            ["org", "register", "--id", node_id, "--role", "leaf-worker", *args], cwd=repo, env=env,
        )
        assert result["format"] == "portula-org-node-v1"
        return result["node"]

    assert register("root", "--project", "portula")["project"] == "portula"
    assert register("epic", "--parent", "root")["project"] == "portula"
    assert register("leaf", PORTULA_PARENT_NODE="epic")["project"] == "portula"
    assert register("env", "--parent", "root", PORTULA_PROJECT="docs")["project"] == "docs"
    assert register("flag", "--parent", "root", "--project", "cli", PORTULA_PROJECT="bad value")["project"] == "cli"
    assert register("unassigned")["project"] is None

    # An omitted project preserves a recorded assignment, even if its parent changes project.
    run_json(["org", "update", "root", "--project", "next"], cwd=repo)
    assert register("leaf", "--parent", "root")["project"] == "portula"
    assert register("unassigned", "--parent", "root")["project"] == "next"
    assert {n["node_id"]: n["project"] for n in run_json(["org"], cwd=repo)["nodes"]}["epic"] == "portula"


def test_project_upsert_uses_effective_parent_and_preserves_assignments(repo: Path) -> None:
    store = store_for(repo)
    for node_id in ("first", "second"):
        store.upsert_org_node(node_id=node_id, role="project-coordinator", project=node_id)
    node = store.upsert_org_node(
        node_id="worker", role="leaf-worker", parent_node_id="first", inherit_parent_project=False,
    )
    assert node["project"] is None
    node = store.upsert_org_node(
        node_id="worker", role="reviewer", parent_node_id="second", source="hook",
        keep_existing_assignment=True,
    )
    assert (node["parent_node_id"], node["project"]) == ("first", "first")
    node = store.upsert_org_node(
        node_id="worker", role="reviewer", parent_node_id="second", project="explicit",
        keep_existing_assignment=True,
    )
    assert (node["parent_node_id"], node["project"]) == ("first", "explicit")
    node = store.upsert_org_node(
        node_id="worker", role="reviewer", parent_node_id="second", keep_existing_assignment=True,
    )
    assert node["project"] == "explicit"
    assert store.upsert_org_node(node_id="worker", role="reviewer", parent_node_id="second")["project"] == "explicit"
    assert store.upsert_org_node(node_id="orphan", role="reviewer", parent_node_id="missing")["project"] is None


def test_project_update_and_reparenting_only_fill_unassigned_nodes(repo: Path) -> None:
    store = store_for(repo)
    store.upsert_org_node(node_id="parent", role="project-coordinator", project="portula")
    store.upsert_org_node(node_id="worker", role="leaf-worker")

    def update(*args: str) -> dict:
        return run_json(["org", "update", "worker", *args], cwd=repo)["node"]

    assert update("--parent", "parent")["project"] == "portula"
    assert update("--clear-project")["project"] is None
    assert update("--label", "Still unassigned")["project"] is None
    assert update("--parent", "parent", "--project", "docs")["project"] == "docs"
    assert update("--clear-parent")["project"] == "docs"
    assert update("--parent", "parent")["project"] == "docs"
    assert update("--parent", "parent", "--clear-project")["project"] is None
    assert update("--project", "portula")["project"] == "portula"
    before = store.get_org_node("worker")
    from portula.validation import PortulaError

    with pytest.raises(PortulaError, match="--project.*--clear-project"):
        store.update_org_node("worker", project="docs", clear_project=True)
    code, _, _ = run_cli(["org", "update", "worker", "--project", "docs", "--clear-project"], cwd=repo)
    assert code == 2
    assert store.get_org_node("worker") == before


@pytest.mark.parametrize("project", ["", "bad value", "p" * 129, "a\u200bb"])
def test_project_cli_rejects_invalid_flags_and_environment(repo: Path, project: str) -> None:
    run_json(["org", "register", "--id", "worker", "--role", "leaf-worker"], cwd=repo)
    for args, env in (
        (["org", "--project", project], {}),
        (["org", "tree", "--project", project], {}),
        (["org", "register", "--id", "new", "--role", "leaf-worker", "--project", project], {}),
        (["org", "register", "--id", "new", "--role", "leaf-worker"], {"PORTULA_PROJECT": project}),
        (["org", "update", "worker", "--project", project], {}),
    ):
        code, _, err = run_cli(args, cwd=repo, env=env)
        assert code == 1 and "project" in err
    assert store_for(repo).get_org_node("new") is None
    assert store_for(repo).get_org_node("worker")["project"] is None


@pytest.mark.parametrize("subcommand", [[], ["tree"]], ids=["org", "tree"])
def test_project_filter_keeps_connecting_ancestors_and_combines_with_baton(repo: Path, subcommand: list[str]) -> None:
    store = store_for(repo)
    for node_id, parent, baton, project, status in (
        ("root", None, "ops", None, "done"),
        ("bridge", "root", "ops", "docs", "done"),
        ("match", "bridge", "ops", "portula", "active"),
        ("other", "match", "ops", "docs", "active"),
        ("history", "root", "ops", "portula", "done"),
        ("outside", None, "elsewhere", "portula", "waiting"),
    ):
        store.upsert_org_node(
            node_id=node_id, parent_node_id=parent, baton=baton, project=project,
            role="leaf-worker", status=status,
        )

    def view(*args: str) -> dict:
        return run_json(["org", *subcommand, "--project", "portula", *args], cwd=repo)

    filtered = view()
    assert filtered["format"] == "portula-org-v1"
    assert filtered["project"] == "portula"
    assert [n["node_id"] for n in filtered["nodes"]] == ["root", "bridge", "match", "outside"]
    assert filtered["counts"]["total"] == 4
    assert [n["node_id"] for n in view("--baton", "ops")["nodes"]] == ["root", "bridge", "match"]
    assert {n["node_id"] for n in view("--all")["nodes"]} == {"root", "bridge", "match", "history", "outside"}
    assert run_json(["org", *subcommand, "--project", "missing"], cwd=repo)["nodes"] == []
    assert run_json(["org", *subcommand], cwd=repo)["project"] is None

    # An active ancestor cannot keep an otherwise finished project visible.
    store.update_org_node("root", status="active")
    store.upsert_org_node(
        node_id="finished-project", parent_node_id="root", role="reviewer", project="archived", status="done",
    )
    assert run_json(["org", *subcommand, "--project", "archived"], cwd=repo)["nodes"] == []
    historical = run_json(["org", *subcommand, "--project", "archived", "--all"], cwd=repo)
    assert [n["node_id"] for n in historical["nodes"]] == ["root", "finished-project"]


def test_project_filter_does_not_create_a_missing_store(repo: Path) -> None:
    assert run_json(["org", "--project", "portula"], cwd=repo)["nodes"] == []
    assert not store_for(repo).roots.state_root.exists()


def test_project_store_validates_both_write_paths(repo: Path) -> None:
    from portula.validation import PortulaError

    store = store_for(repo)
    before = store.upsert_org_node(node_id="worker", role="leaf-worker", project="portula")
    with pytest.raises(PortulaError, match="project"):
        store.upsert_org_node(node_id="worker", role="reviewer", project="bad value")
    with pytest.raises(PortulaError, match="project"):
        store.update_org_node("worker", project="bad value")
    assert store.get_org_node("worker") == before


def test_project_assignment_survives_baton_synchronization(repo: Path) -> None:
    run_json(["coord", "--name", "ops", "--host", "codex", "--no-attach"], cwd=repo)
    node = run_json(["org", "update", "baton:ops", "--project", "portula"], cwd=repo)["node"]
    assert node["project"] == "portula"
    run_json(["handoff", "--release", "--name", "ops"], cwd=repo)
    node = store_for(repo).get_org_node("baton:ops")
    assert (node["status"], node["project"]) == ("released", "portula")


@pytest.mark.parametrize("fmt", ["tree", "mobile", "markdown", "mermaid"])
def test_project_is_visible_in_every_org_renderer_and_confirmation(repo: Path, fmt: str) -> None:
    code, out, err = run_cli(
        ["org", "register", "--role", "project-coordinator", "--id", "root", "--project", "portula"], cwd=repo,
    )
    assert (code, err) == (0, "") and "project=portula" in out
    code, out, err = run_cli(["org", "--format", fmt], cwd=repo)
    assert (code, err) == (0, "") and "project=portula" in out
    for action in (["update", "root", "--project", "docs"], ["done", "root"]):
        code, out, err = run_cli(["org", *action], cwd=repo)
        assert (code, err) == (0, "") and "project=docs" in out


@pytest.mark.parametrize("width", [28, 40, 80])
def test_project_mobile_card_respects_width_for_long_identifiers(repo: Path, width: int) -> None:
    run_json(["org", "register", "--role", "leaf-worker", "--id", "worker", "--project", "p" * 128], cwd=repo)
    code, out, err = run_cli(["org", "--format", "mobile", "--width", str(width)], cwd=repo)
    assert (code, err) == (0, "")
    assert "project=" in out and "…" in out
    assert all(len(line) <= width for line in out.splitlines())


def test_project_renderer_escapes_markup_in_identifiers(repo: Path) -> None:
    from markdown_it import MarkdownIt

    project = 'core_<x>|["tag"]`*'
    run_json(["org", "register", "--id", "worker", "--role", "leaf-worker", "--project", project], cwd=repo)
    code, markdown, err = run_cli(["org", "--format", "markdown"], cwd=repo)
    assert (code, err) == (0, "")
    rendered = MarkdownIt().render(markdown)
    assert "<x>" not in rendered and "&lt;x&gt;" in rendered
    assert 'project=core\\_&lt;x&gt;|\\["tag"\\]\\`\\*' in markdown
    code, mermaid, err = run_cli(["org", "--format", "mermaid"], cwd=repo)
    assert (code, err) == (0, "")
    assert "project=core_#60;x#62;#124;#91;#quot;tag#quot;#93;#96;*" in mermaid


# ---------------------------------------------------------------------------
# 1. 0.2.0 SQLite in-place migration (sessions CHECK & coordinator_baton)
# ---------------------------------------------------------------------------


def test_v020_sqlite_store_reads_cleanly_and_migrates_sessions_and_batons_in_place(
    repo: Path,
) -> None:
    store = store_for(repo)
    state_root = store.roots.state_root
    state_root.mkdir(parents=True, mode=0o777 if os.name == "nt" else 0o700)
    (state_root / "store.json").write_text('{"format": "portula-store-v2"}\n', encoding="utf-8")
    (state_root / "store.json").chmod(0o600)

    db_path = store.db_path
    os.close(os.open(db_path, os.O_RDWR | os.O_CREAT, 0o600))
    conn = sqlite3.connect(db_path)
    conn.execute("PRAGMA journal_mode = WAL")
    conn.executescript(V020_SCHEMA_SQL)
    conn.execute(
        """
        INSERT INTO sessions (host, session_id, role, status, created_at, updated_at, baton_released_at)
        VALUES
            ('claude', 'old-coord', 'workstream-coordinator', 'released',
             '2026-12-19T01:00:00Z', '2026-12-19T02:00:00Z', '2026-12-19T02:00:00Z'),
            ('codex', 'active-coord', 'workstream-coordinator', 'active',
             '2026-12-19T02:00:00Z', '2026-12-19T02:05:00Z', NULL),
            ('agy', 'worker-1', 'leaf-worker', 'active',
             '2026-12-19T02:10:00Z', '2026-12-19T02:10:00Z', NULL)
        """
    )
    conn.execute(
        """
        INSERT INTO coordinator_baton (
            workstream, generation, host, session_id, launch_mode, status,
            created_at, updated_at, start_dir, start_repository
        ) VALUES (
            'legacy', 2, 'codex', 'active-coord', 'tmux', 'active',
            '2026-12-19T01:00:00Z', '2026-12-19T02:05:00Z', ?, ?
        )
        """,
        (str(repo), str(repo / ".git")),
    )
    conn.commit()
    conn.close()

    # Read-only commands work before migration without creating `org_nodes`, synthesizing `baton:legacy`.
    org_before = run_json(["org", "--now", "2026-12-19T02:15:00Z"], cwd=repo)
    assert [n["node_id"] for n in org_before["nodes"]] == ["baton:legacy"]  # type: ignore[index]
    status_before = run_json(["status"], cwd=repo)
    assert status_before["coordinator_batons"][0]["parent_name"] is None  # type: ignore[index]
    assert [n["node_id"] for n in status_before["org_nodes"]] == ["baton:legacy"]  # type: ignore[index]

    check_conn = sqlite3.connect(db_path)
    tables_before = {
        row[0]
        for row in check_conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'"
        ).fetchall()
    }
    check_conn.close()
    assert "org_nodes" not in tables_before

    # First write upgrades `sessions` CHECK constraint, adds `parent_name`, and backfills `org_nodes`.
    for role, sid, host in (
        ("epic-coordinator", "ep-1", "claude"),
        ("project-coordinator", "pj-1", "agy"),
    ):
        key = "conversationId" if host == "agy" else "session_id"
        code, out, err = run_cli(
            ["hook", "session-start", "--host", host, "--now", "2026-12-19T02:20:00Z"],
            cwd=repo,
            stdin_text=json.dumps({key: sid, "cwd": str(repo)}),
            env={"PORTULA_ROLE": role},
        )
        assert code == 0, err
        assert role in out

    # Every pre-existing row (including `baton_released_at`) is preserved intact.
    verify_conn = sqlite3.connect(db_path)
    verify_conn.row_factory = sqlite3.Row
    rows = {
        (r["host"], r["session_id"]): dict(r)
        for r in verify_conn.execute("SELECT * FROM sessions").fetchall()
    }
    verify_conn.close()
    assert rows[("claude", "old-coord")]["baton_released_at"] == "2026-12-19T02:00:00Z"
    assert rows[("claude", "old-coord")]["status"] == "released"
    assert rows[("codex", "active-coord")]["status"] == "active"
    assert rows[("agy", "worker-1")]["role"] == "leaf-worker"
    assert rows[("claude", "ep-1")]["role"] == "epic-coordinator"
    assert rows[("agy", "pj-1")]["role"] == "project-coordinator"

    # Starting a child baton with `--parent legacy` links under the backfilled `baton:legacy` node.
    child = run_json(
        [
            "coord",
            "--name",
            "child-ws",
            "--parent",
            "legacy",
            "--host",
            "claude",
            "--no-attach",
            "--now",
            "2026-12-19T02:25:00Z",
        ],
        cwd=repo,
    )
    assert child["baton"]["parent_name"] == "legacy"  # type: ignore[index]
    org_after = run_json(["org", "--baton", "legacy", "--now", "2026-12-19T02:30:00Z"], cwd=repo)
    assert [(n["node_id"], n["depth"]) for n in org_after["nodes"]] == [  # type: ignore[index]
        ("baton:legacy", 0),
        ("baton:child-ws", 1),
    ]


# ---------------------------------------------------------------------------
# 2. Parent/child batons (`portula coord --parent`) & cycle rejection
# ---------------------------------------------------------------------------


def test_parent_child_batons_reattach_conflicts_cycles_and_baton_sync(repo: Path) -> None:
    # Self-parenting is refused before any state is written.
    code, _, err = run_cli(
        ["coord", "--name", "alpha", "--parent", "alpha", "--host", "claude", "--no-attach"],
        cwd=repo,
    )
    assert code == 1 and "cannot be its own parent" in err
    assert not store_for(repo).roots.state_root.exists()

    umbrella = run_json(
        [
            "coord",
            "--name",
            "umbrella",
            "--host",
            "claude",
            "--no-attach",
            "--now",
            "2026-12-20T10:00:00Z",
        ],
        cwd=repo,
    )
    assert umbrella["baton"]["parent_name"] is None  # type: ignore[index]

    child = run_json(
        [
            "coord",
            "--name",
            "child",
            "--parent",
            "umbrella",
            "--host",
            "codex",
            "--no-attach",
            "--now",
            "2026-12-20T10:01:00Z",
        ],
        cwd=repo,
    )
    assert child["baton"]["parent_name"] == "umbrella"  # type: ignore[index]

    # Human-readable `coord` and `status` outputs show `parent=umbrella`.
    code, coord_text, err = run_cli(
        ["coord", "--name", "child", "--no-attach"],
        cwd=repo,
    )
    assert code == 0 and "parent=umbrella" in coord_text, err

    code, status_text, err = run_cli(["status"], cwd=repo)
    assert code == 0 and "parent=umbrella" in status_text and "org_nodes: 2 active, 2 total" in status_text

    # Re-attaching with the same `--parent` succeeds; a conflicting `--parent` fails closed.
    reattached = run_json(
        ["coord", "--name", "child", "--parent", "umbrella", "--no-attach"],
        cwd=repo,
    )
    assert reattached["action"] == "reattach"
    assert reattached["baton"]["parent_name"] == "umbrella"  # type: ignore[index]

    code, _, err = run_cli(
        ["coord", "--name", "child", "--parent", "other", "--no-attach"],
        cwd=repo,
    )
    assert code == 1 and "omit --parent to re-attach or pass --force-new" in err

    code, _, err = run_cli(
        ["coord", "--name", "umbrella", "--parent", "other", "--no-attach"],
        cwd=repo,
    )
    assert code == 1 and "omit --parent to re-attach or pass --force-new" in err

    # Multi-hop cycle rejection: umbrella -> child -> leaf, then overriding umbrella --parent leaf fails.
    run_json(
        [
            "coord",
            "--name",
            "leaf",
            "--parent",
            "child",
            "--host",
            "agy",
            "--no-attach",
            "--now",
            "2026-12-20T10:02:00Z",
        ],
        cwd=repo,
    )
    code, _, err = run_cli(
        [
            "coord",
            "--name",
            "umbrella",
            "--parent",
            "leaf",
            "--host",
            "claude",
            "--force-new",
            "--no-attach",
        ],
        cwd=repo,
    )
    assert code == 1 and "cycle" in err
    assert store_for(repo).get_baton("umbrella")["generation"] == 1  # type: ignore[index]

    # Attach, handoff, and release preserve `parent_name` and synchronize `baton:child` in `org_nodes`.
    run_json(
        ["org", "update", "baton:child", "--label", "Child baton", "--now", "2026-12-20T10:03:00Z"],
        cwd=repo,
    )
    attached = run_json(["attach", "--name", "child", "--print-command"], cwd=repo)
    assert attached["baton"]["parent_name"] == "umbrella"  # type: ignore[index]

    handed = run_json(
        [
            "handoff",
            "--name",
            "child",
            "--to",
            "agy",
            "--prompt",
            "Continue child baton.",
            "--now",
            "2026-12-20T10:04:00Z",
        ],
        cwd=repo,
    )
    assert handed["baton"]["parent_name"] == "umbrella"  # type: ignore[index]
    ws_child_node = store_for(repo).get_org_node("baton:child")
    assert ws_child_node is not None
    assert ws_child_node["host"] == "agy"
    assert ws_child_node["parent_node_id"] == "baton:umbrella"
    assert ws_child_node["label"] == "Child baton"
    assert ws_child_node["status"] == "active"

    run_json(
        ["handoff", "--name", "child", "--release", "--now", "2026-12-20T10:05:00Z"],
        cwd=repo,
    )
    released_node = store_for(repo).get_org_node("baton:child")
    assert released_node is not None
    assert released_node["status"] == "released"
    assert released_node["finished_at"] == "2026-12-20T10:05:00Z"

    # Notice: `baton:leaf` (active) sits under `baton:child` (released) -> default `portula org` keeps `baton:child`
    # as connecting ancestor so `baton:leaf` stays attached to `baton:umbrella`!
    tree_live = run_json(["org", "--now", "2026-12-20T10:06:00Z"], cwd=repo)
    assert [n["node_id"] for n in tree_live["nodes"]] == ["baton:umbrella", "baton:child", "baton:leaf"]  # type: ignore[index]

    # Once `leaf` is also released, neither `child` nor `leaf` appears without `--all`, while `--all` shows all 3.
    run_json(
        ["handoff", "--name", "leaf", "--release", "--now", "2026-12-20T10:07:00Z"],
        cwd=repo,
    )
    tree_after_leaf = run_json(["org", "--now", "2026-12-20T10:08:00Z"], cwd=repo)
    assert [n["node_id"] for n in tree_after_leaf["nodes"]] == ["baton:umbrella"]  # type: ignore[index]

    tree_all = run_json(["org", "--all", "--now", "2026-12-20T10:08:00Z"], cwd=repo)
    assert [n["node_id"] for n in tree_all["nodes"]] == ["baton:umbrella", "baton:child", "baton:leaf"]  # type: ignore[index]

    # Starting `child` with `--force-new` and omitting `--parent` clears `parent_name`.
    restarted = run_json(
        [
            "coord",
            "--name",
            "child",
            "--host",
            "claude",
            "--force-new",
            "--no-attach",
            "--now",
            "2026-12-20T10:09:00Z",
        ],
        cwd=repo,
    )
    assert restarted["baton"]["parent_name"] is None  # type: ignore[index]
    assert store_for(repo).get_org_node("baton:child")["parent_node_id"] is None  # type: ignore[index]


# ---------------------------------------------------------------------------
# 3. `session-start` child & delegated discovery + baton security invariants
# ---------------------------------------------------------------------------


def test_untracked_helper_payloads_never_create_store_or_record_nodes(
    repo: Path, tmp_path: Path
) -> None:
    env_file = tmp_path / "claude.env"
    claude_helper = {"session_id": "untracked-1", "agent_id": "sub-1", "agent_type": "Explore"}
    agy_helper = {
        "conversationId": "agy-sub-1",
        "parentConversationId": "agy-parent-1",
        "rootConversationId": "agy-parent-1",
    }

    for host, payload in (("claude", claude_helper), ("agy", agy_helper)):
        code, out, err = run_cli(
            ["hook", "session-start", "--host", host],
            cwd=repo,
            stdin_text=json.dumps(payload),
            env={"CLAUDE_ENV_FILE": str(env_file)},
        )
        assert (code, json.loads(out), err) == (0, {}, "")
    assert not store_for(repo).roots.state_root.exists()
    assert not env_file.exists()

    # Even when a store exists for another baton, unrelated ordinary subagents stay unrecorded.
    run_json(
        ["coord", "--name", "ops", "--host", "claude", "--no-attach", "--now", "2026-12-20T11:00:00Z"],
        cwd=repo,
    )
    for host, payload in (("claude", claude_helper), ("agy", agy_helper)):
        code, out, err = run_cli(
            ["hook", "session-start", "--host", host],
            cwd=repo,
            stdin_text=json.dumps(payload),
            env={"CLAUDE_ENV_FILE": str(env_file)},
        )
        assert (code, json.loads(out), err) == (0, {}, "")
    assert [n["node_id"] for n in store_for(repo).list_org_nodes()] == ["baton:ops"]
    assert not env_file.exists()


def test_claude_and_agy_helper_discovery_preserves_baton_and_tracks_multi_layer_children(
    repo: Path, tmp_path: Path
) -> None:
    store = store_for(repo)
    claude_baton, _ = store.start_baton(
        name="ops",
        role="project-coordinator",
        host="claude",
        start_dir=repo,
        session_id="claude-coord-1",
        status="active",
        now="2026-12-20T12:00:00Z",
    )
    claude_env = build_baton_env_vars(claude_baton, state_root=store.roots.state_root)
    env_file = tmp_path / "claude.env"

    # A helper inherits the project environment. Its hook records its own role and leaves the baton alone.
    code, out, err = run_cli(
        ["hook", "session-start", "--host", "claude", "--now", "2026-12-20T12:01:00Z"],
        cwd=repo,
        stdin_text=json.dumps(
            {
                "session_id": "claude-coord-1",
                "agent_id": "agent-exp",
                "agent_type": "Explore",
                "cwd": str(repo),
            }
        ),
        env={**claude_env, "CLAUDE_ENV_FILE": str(env_file)},
    )
    assert (code, json.loads(out), err) == (0, {}, "")
    assert not env_file.exists()
    assert store.get_baton("ops")["session_id"] == "claude-coord-1"  # type: ignore[index]
    assert store.get_baton("ops")["generation"] == 1  # type: ignore[index]
    assert store.snapshot().sessions == []

    explore_node = store.get_org_node("claude:claude-coord-1:agent-exp")
    assert explore_node is not None
    assert explore_node["parent_node_id"] == "baton:ops"
    assert explore_node["baton"] == "ops"
    assert explore_node["role"] == "leaf-worker"
    assert explore_node["label"] == "Explore"
    assert explore_node["source"] == "hook"
    assert explore_node["status"] == "active"

    # Claude subagent with `agent_type="reviewer"` and custom `PORTULA_LABEL`.
    code, out, err = run_cli(
        ["hook", "session-start", "--host", "claude", "--now", "2026-12-20T12:02:00Z"],
        cwd=repo,
        stdin_text=json.dumps(
            {
                "session_id": "claude-coord-1",
                "agent_id": "agent-rev",
                "agent_type": "reviewer",
            }
        ),
        env={"PORTULA_LABEL": "PR #21 review"},
    )
    assert (code, json.loads(out), err) == (0, {}, "")
    rev_node = store.get_org_node("claude:claude-coord-1:agent-rev")
    assert rev_node is not None
    assert (rev_node["role"], rev_node["label"], rev_node["parent_node_id"]) == (
        "reviewer",
        "PR #21 review",
        "baton:ops",
    )

    # Antigravity 3-layer hierarchy: baton:agy-ws -> agy:conv-epic -> agy:conv-leaf
    agy_baton, _ = store.start_baton(
        name="agy-ws",
        role="project-coordinator",
        host="agy",
        start_dir=repo,
        session_id="conv-root",
        status="active",
        now="2026-12-20T12:03:00Z",
    )
    agy_env = build_baton_env_vars(agy_baton, state_root=store.roots.state_root)

    # Layer 1 helper: epic-coordinator spawned by conv-root
    code, out, err = run_cli(
        ["hook", "session-start", "--host", "agy", "--now", "2026-12-20T12:04:00Z"],
        cwd=repo,
        stdin_text=json.dumps(
            {
                "conversationId": "conv-epic",
                "rootConversationId": "conv-root",
                "cwd": str(repo),
            }
        ),
        env={**agy_env, "PORTULA_ROLE": "epic-coordinator", "PORTULA_LABEL": "Epic #19"},
    )
    assert (code, json.loads(out), err) == (0, {}, "")

    # Layer 2 helper: leaf-worker spawned by conv-epic (parentConversationId=conv-epic, rootConversationId=conv-root)
    code, out, err = run_cli(
        ["hook", "session-start", "--host", "agy", "--now", "2026-12-20T12:05:00Z"],
        cwd=repo,
        stdin_text=json.dumps(
            {
                "conversationId": "conv-leaf",
                "parentConversationId": "conv-epic",
                "rootConversationId": "conv-root",
                "cwd": str(repo),
            }
        ),
        env={"PORTULA_LABEL": "Ticket #20"},
    )
    assert (code, json.loads(out), err) == (0, {}, "")

    # Baton on agy-ws remains untouched on conv-root.
    assert store.get_baton("agy-ws")["session_id"] == "conv-root"  # type: ignore[index]
    agy_tree = run_json(["org", "--baton", "agy-ws", "--now", "2026-12-20T12:06:00Z"], cwd=repo)
    assert [(n["node_id"], n["role"], n["depth"]) for n in agy_tree["nodes"]] == [  # type: ignore[index]
        ("baton:agy-ws", "project-coordinator", 0),
        ("agy:conv-epic", "epic-coordinator", 1),
        ("agy:conv-leaf", "leaf-worker", 2),
    ]


@pytest.mark.parametrize(
    "role",
    [
        "project-coordinator",
        "epic-coordinator",
        "leaf-worker",
        "reviewer",
    ],
)
def test_delegated_roles_register_in_org_nodes_and_cannot_move_batons(
    repo: Path, role: str
) -> None:
    run_json(
        ["coord", "--name", "ops", "--role", "project-coordinator", "--host", "codex", "--no-attach",
         "--now", "2026-12-20T13:00:00Z"],
        cwd=repo,
    )
    sid = f"sid-{role}"
    code, out, err = run_cli(
        ["hook", "session-start", "--host", "codex", "--now", "2026-12-20T13:01:00Z"],
        cwd=repo,
        stdin_text=json.dumps({"thread_id": sid, "cwd": str(repo)}),
        env={
            "PORTULA_ROLE": role,
            "PORTULA_BATON_NAME": "ops",
            "PORTULA_LABEL": f"Task for {role}",
        },
    )
    assert code == 0, err
    assert json.loads(out)["hookSpecificOutput"]["additionalContext"] == f"portula: role={role}"

    node = store_for(repo).get_org_node(f"codex:{sid}")
    assert node is not None
    assert (node["role"], node["parent_node_id"], node["baton"], node["label"]) == (
        role,
        "baton:ops",
        "ops",
        f"Task for {role}",
    )

    # None of the delegated roles (including project and epic coordinators) may hand off or release a baton.
    code, _, err = run_cli(
        ["handoff", "--name", "ops", "--to", "claude"],
        cwd=repo,
        env={"CODEX_THREAD_ID": sid},
    )
    assert code == 1 and role in err


def test_a_portfolio_role_in_the_environment_is_never_delegated(repo: Path) -> None:
    run_json(["coord", "--name", "ops", "--host", "codex", "--no-attach"], cwd=repo)
    before = store_for(repo).snapshot()
    code, out, err = run_cli(
        ["hook", "session-start", "--host", "codex"], cwd=repo, stdin_text=json.dumps({"thread_id": "t"}),
        env={"PORTULA_ROLE": "portfolio-coordinator", "PORTULA_BATON_NAME": "ops", "PORTULA_LABEL": "All"},
    )
    assert (code, json.loads(out), err) == (0, {}, "")
    assert store_for(repo).snapshot() == before


# ---------------------------------------------------------------------------
# 4. `portula org` CLI (`tree`, `register`, `update`, `done`) & 5 formats
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("fmt", ["tree", "mobile", "markdown", "mermaid", "json"])
def test_org_is_strictly_read_only_when_store_is_missing(
    tmp_path: Path, fmt: str
) -> None:
    plain = tmp_path / "outside-git"
    plain.mkdir()
    for sub in ([], ["tree"]):
        code, out, err = run_cli(["org", *sub, "--format", fmt], cwd=plain)
        assert (code, err) == (0, "")
        assert out.strip() != ""
    assert not store_for(plain).roots.state_root.exists()


def test_org_register_update_done_env_inference_and_validation(repo: Path) -> None:
    # Conflicting `--json` + non-json `--format`, and `--width < 28` fail closed.
    code, _, err = run_cli(["org", "--json", "--format", "mobile"], cwd=repo)
    assert code == 1 and "cannot combine --json with --format mobile" in err

    code, _, err = run_cli(["org", "--format", "mobile", "--width", "27"], cwd=repo)
    assert code == 1 and "--width must be an integer >= 28" in err

    # `baton:` prefix is reserved for batons.
    code, _, err = run_cli(
        ["org", "register", "--role", "portfolio-coordinator", "--id", "baton:fake"],
        cwd=repo,
    )
    assert code == 1 and "reserved for coordinator batons" in err

    # Build a full 6-layer org hierarchy:
    # portfolio:root -> project:core -> baton:parent -> baton:child -> claude:epic-1 -> codex:worker-1 + claude:epic-1:rev-1
    pf = run_json(
        [
            "org",
            "register",
            "--role",
            "portfolio-coordinator",
            "--id",
            "portfolio:root",
            "--host",
            "claude",
            "--label",
            "Q4 Portfolio",
            "--now",
            "2026-12-20T14:00:00Z",
        ],
        cwd=repo,
    )
    assert pf["node"]["node_id"] == "portfolio:root"  # type: ignore[index]

    pj = run_json(
        [
            "org",
            "register",
            "--role",
            "project-coordinator",
            "--id",
            "project:core",
            "--parent",
            "portfolio:root",
            "--host",
            "agy",
            "--label",
            "portula core",
            "--now",
            "2026-12-20T14:01:00Z",
        ],
        cwd=repo,
    )
    assert pj["node"]["parent_node_id"] == "portfolio:root"  # type: ignore[index]

    parent_coord = run_json(
        [
            "coord",
            "--name",
            "parent-ws",
            "--role",
            "project-coordinator",
            "--host",
            "claude",
            "--no-attach",
            "--now",
            "2026-12-20T14:02:00Z",
        ],
        cwd=repo,
    )
    # Re-parent `baton:parent-ws` under `project:core`.
    run_json(
        [
            "org",
            "update",
            "baton:parent-ws",
            "--parent",
            "project:core",
            "--label",
            "Release stream",
            "--now",
            "2026-12-20T14:02:30Z",
        ],
        cwd=repo,
    )

    child_coord = run_json(
        [
            "coord",
            "--name",
            "child-ws",
            "--parent",
            "parent-ws",
            "--host",
            "codex",
            "--no-attach",
            "--now",
            "2026-12-20T14:03:00Z",
        ],
        cwd=repo,
    )
    managed_child_env = child_coord["attach_plan"]["env"]  # type: ignore[index]

    # `org register` inside managed coordinator env infers `--parent baton:child-ws` and `--baton child-ws`.
    epic = run_json(
        [
            "org",
            "register",
            "--role",
            "epic-coordinator",
            "--host",
            "claude",
            "--session-id",
            "epic-19",
            "--label",
            'Epic #19 (org & TUI) [phase 1] "core"',
            "--now",
            "2026-12-20T14:04:00Z",
        ],
        cwd=repo,
        env=managed_child_env,  # type: ignore[arg-type]
    )
    assert epic["node"]["node_id"] == "claude:epic-19"  # type: ignore[index]
    assert epic["node"]["parent_node_id"] == "baton:child-ws"  # type: ignore[index]
    assert epic["node"]["baton"] == "child-ws"  # type: ignore[index]

    # `org register` with `PORTULA_PARENT_NODE` + `CODEX_THREAD_ID` infers host, session_id, parent, and baton.
    worker = run_json(
        [
            "org",
            "register",
            "--role",
            "leaf-worker",
            "--pid",
            "4242",
            "--label",
            "Issue #20 <sqlite & mobile org chart> | VeryLongTicketIdentifierForMobileTruncationCheck",
            "--now",
            "2026-12-20T14:05:00Z",
        ],
        cwd=repo,
        env={"PORTULA_PARENT_NODE": "claude:epic-19", "CODEX_THREAD_ID": "w-20"},
    )
    assert worker["node"]["node_id"] == "codex:w-20"  # type: ignore[index]
    assert worker["node"]["parent_node_id"] == "claude:epic-19"  # type: ignore[index]
    assert worker["node"]["baton"] == "child-ws"  # type: ignore[index]
    assert worker["node"]["pid"] == 4242  # type: ignore[index]

    reviewer = run_json(
        [
            "org",
            "register",
            "--role",
            "reviewer",
            "--host",
            "claude",
            "--session-id",
            "epic-19",
            "--agent-id",
            "rev-1",
            "--parent",
            "claude:epic-19",
            "--status",
            "waiting",
            "--label",
            "Reviewing PR #21 {gate}",
            "--now",
            "2026-12-20T14:06:00Z",
        ],
        cwd=repo,
    )
    assert reviewer["node"]["node_id"] == "claude:epic-19:rev-1"  # type: ignore[index]

    # Cycle rejection in `org update`: portfolio:root cannot become a child of codex:w-20!
    code, _, err = run_cli(
        ["org", "update", "portfolio:root", "--parent", "codex:w-20"],
        cwd=repo,
    )
    assert code == 1 and "cycle" in err

    # Unknown node and empty `org update` fail closed.
    code, _, err = run_cli(["org", "update", "missing:node", "--status", "done"], cwd=repo)
    assert code == 1 and "unknown org node" in err
    code, _, err = run_cli(["org", "update", "codex:w-20"], cwd=repo)
    assert code == 1 and "specify at least one" in err

    # Verify JSON snapshot structure (`portula-org-v1`).
    now_ts = "2026-12-20T14:10:00Z"
    snap = run_json(["org", "--now", now_ts], cwd=repo)
    assert snap["format"] == "portula-org-v1"
    assert snap["counts"] == {
        "total": 7,
        "active": 6,
        "waiting": 1,
        "done": 0,
        "failed": 0,
        "released": 0,
    }
    assert [(n["node_id"], n["depth"]) for n in snap["nodes"]] == [  # type: ignore[index]
        ("portfolio:root", 0),
        ("project:core", 1),
        ("baton:parent-ws", 2),
        ("baton:child-ws", 3),
        ("claude:epic-19", 4),
        ("codex:w-20", 5),
        ("claude:epic-19:rev-1", 5),
    ]
    _ = parent_coord


def test_all_five_org_formats_mobile_widths_and_mermaid_escaping(repo: Path) -> None:
    run_json(
        [
            "org",
            "register",
            "--role",
            "portfolio-coordinator",
            "--id",
            "portfolio:root",
            "--host",
            "claude",
            "--label",
            "Top Portfolio",
            "--now",
            "2026-12-20T14:00:00Z",
        ],
        cwd=repo,
    )
    run_json(
        [
            "coord",
            "--name",
            "parent-ws",
            "--role",
            "project-coordinator",
            "--host",
            "claude",
            "--no-attach",
            "--now",
            "2026-12-20T14:01:00Z",
        ],
        cwd=repo,
    )
    run_json(
        ["org", "update", "baton:parent-ws", "--parent", "portfolio:root", "--now", "2026-12-20T14:01:30Z"],
        cwd=repo,
    )
    run_json(
        [
            "coord",
            "--name",
            "child-ws",
            "--parent",
            "parent-ws",
            "--host",
            "codex",
            "--no-attach",
            "--now",
            "2026-12-20T14:02:00Z",
        ],
        cwd=repo,
    )
    run_json(
        [
            "org",
            "register",
            "--role",
            "epic-coordinator",
            "--id",
            "claude:epic-19-very-long-session-identifier",
            "--parent",
            "baton:child-ws",
            "--host",
            "claude",
            "--label",
            'Epic #19 (org) [TUI] "chat" {v1} <tag> | pipe',
            "--now",
            "2026-12-20T14:03:00Z",
        ],
        cwd=repo,
    )
    run_json(
        [
            "org",
            "register",
            "--role",
            "leaf-worker",
            "--id",
            "agy:worker-20-extremely-long-conversation-uuid-string",
            "--parent",
            "claude:epic-19-very-long-session-identifier",
            "--host",
            "agy",
            "--label",
            "Implement #20 multi-layer org chart for Claude Mobile",
            "--now",
            "2026-12-20T14:04:00Z",
        ],
        cwd=repo,
    )
    run_json(
        [
            "org",
            "register",
            "--role",
            "reviewer",
            "--id",
            "codex:rev-20",
            "--parent",
            "claude:epic-19-very-long-session-identifier",
            "--host",
            "codex",
            "--status",
            "waiting",
            "--label",
            "Independent review",
            "--now",
            "2026-12-20T14:05:00Z",
        ],
        cwd=repo,
    )

    now_ts = "2026-12-20T14:10:00Z"

    # 1. `tree` format (default, and identical between `portula org` and `portula org tree`)
    code, tree_out, err = run_cli(["org", "--now", now_ts], cwd=repo)
    assert (code, err) == (0, "")
    code2, tree_sub_out, err2 = run_cli(["org", "tree", "--now", now_ts], cwd=repo)
    assert (code2, err2, tree_sub_out) == (0, "", tree_out)
    assert "├─ " in tree_out and "└─ " in tree_out
    assert "portfolio:root" in tree_out and "gen=1" in tree_out and "age=10m" in tree_out

    # 2. `mobile` format across narrow phone widths (28, 32, 40, 56): every line <= width!
    for width in (28, 32, 40, 56):
        code, mob_out, err = run_cli(
            ["org", "--format", "mobile", "--width", str(width), "--now", now_ts],
            cwd=repo,
        )
        assert (code, err) == (0, "")
        mob_lines = mob_out.splitlines()
        assert len(mob_lines) >= 12
        overlong = [(len(line), line) for line in mob_lines if len(line) > width]
        assert overlong == [], f"Lines exceeded mobile width {width}: {overlong}"
        assert "●" in mob_out and "◐" in mob_out

    # 3. `markdown` format
    code, md_out, err = run_cli(["org", "--format", "markdown", "--now", now_ts], cwd=repo)
    assert (code, err) == (0, "")
    assert md_out.startswith("- ● **portfolio:root**")
    assert "    - ● **baton:child-ws**" in md_out
    assert "`epic-coordinator`" in md_out

    # 4. `mermaid` format: valid `flowchart TD`, deterministic `n0 --> n1` edges, and escaped special chars
    code, mmd_out, err = run_cli(["org", "--format", "mermaid", "--now", now_ts], cwd=repo)
    assert (code, err) == (0, "")
    assert mmd_out.startswith("flowchart TD\n")
    assert "n0 --> n1" in mmd_out and "class n0 active" in mmd_out and "class n5 waiting" in mmd_out
    for line in mmd_out.splitlines():
        match = re.fullmatch(r'  (n\d+)\["(.*)"\]', line)
        if match:
            inner = match.group(2)
            without_br = inner.replace("<br/>", "")
            # Inside `["..."]`, no raw unescaped `"`, `[`, `]`, `(`, `)`, `{`, `}`, `<`, `>`, or `|` may remain.
            assert not any(ch in without_br for ch in '"[](){}<>|`'), inner
            assert "#35;19" in inner or "#35;" in inner or "#" not in without_br

    # 5. Lifecycle transitions (`org done`, `org done --failed`, reactivating clears `finished_at`)
    done_res = run_json(
        ["org", "done", "agy:worker-20-extremely-long-conversation-uuid-string", "--now", "2026-12-20T14:11:00Z"],
        cwd=repo,
    )
    assert done_res["node"]["status"] == "done"  # type: ignore[index]
    assert done_res["node"]["finished_at"] == "2026-12-20T14:11:00Z"  # type: ignore[index]

    fail_res = run_json(
        ["org", "done", "codex:rev-20", "--failed", "--label", "Check failed", "--now", "2026-12-20T14:12:00Z"],
        cwd=repo,
    )
    assert fail_res["node"]["status"] == "failed"  # type: ignore[index]
    assert fail_res["node"]["finished_at"] == "2026-12-20T14:12:00Z"  # type: ignore[index]
    assert fail_res["node"]["label"] == "Check failed"  # type: ignore[index]

    # Baton nodes refuse `org done` (they are released via `portula handoff --release`).
    code, _, err = run_cli(["org", "done", "baton:child-ws"], cwd=repo)
    assert code == 1 and "portula handoff --release" in err

    # Default view hides `done` and `failed` leaves; `--all` shows `✓` and `✕`.
    live_mob = run_cli(["org", "--format", "mobile", "--now", "2026-12-20T14:13:00Z"], cwd=repo)[1]
    assert "✓" not in live_mob and "✕" not in live_mob
    all_mob = run_cli(["org", "--all", "--format", "mobile", "--now", "2026-12-20T14:13:00Z"], cwd=repo)[1]
    assert "✓" in all_mob and "✕" in all_mob

    # Moving a finished node back to `active` clears `finished_at`; `--clear-parent` detaches it.
    reopened = run_json(
        [
            "org",
            "update",
            "codex:rev-20",
            "--status",
            "active",
            "--clear-parent",
            "--now",
            "2026-12-20T14:14:00Z",
        ],
        cwd=repo,
    )
    assert reopened["node"]["status"] == "active"  # type: ignore[index]
    assert reopened["node"]["finished_at"] is None  # type: ignore[index]
    assert reopened["node"]["parent_node_id"] is None  # type: ignore[index]


# ---------------------------------------------------------------------------
# 6. Baton-node lifecycle guard and explicit helper role precedence
# ---------------------------------------------------------------------------


def test_org_update_refuses_status_role_and_baton_drift_on_baton_nodes(repo: Path) -> None:
    run_json(
        ["coord", "--name", "umbrella", "--host", "claude", "--no-attach", "--now", "2026-12-21T09:00:00Z"],
        cwd=repo,
    )
    run_json(
        ["coord", "--name", "ops", "--role", "project-coordinator", "--host", "claude", "--no-attach",
         "--now", "2026-12-21T09:01:00Z"],
        cwd=repo,
    )

    baton_status = store_for(repo).get_baton("ops")["status"]  # type: ignore[index]
    assert baton_status in ("pending_launch", "active")
    for status in ("done", "failed", "released", "active"):
        code, out, err = run_cli(["org", "update", "baton:ops", "--status", status], cwd=repo)
        assert (code, out) == (1, "")
        assert "baton:ops" in err and "portula handoff --release" in err
    # A refused status rejects the whole update, including the label that came with it.
    code, _, err = run_cli(
        ["org", "update", "baton:ops", "--status", "done", "--label", "must not stick"], cwd=repo
    )
    assert code == 1 and "portula handoff --release" in err
    for flag, value in (("--role", "leaf-worker"), ("--baton", "umbrella")):
        code, out, err = run_cli(["org", "update", "baton:ops", flag, value], cwd=repo)
        assert (code, out) == (1, "")
        assert "baton:ops" in err

    node = store_for(repo).get_org_node("baton:ops")
    assert node is not None
    assert (node["status"], node["role"], node["baton"], node["label"], node["finished_at"]) == (
        "active",  # every unreleased baton shows as an active node
        "project-coordinator",
        "ops",
        None,
        None,
    )
    assert store_for(repo).get_baton("ops")["status"] == baton_status  # type: ignore[index]

    # Annotating and parenting the baton node stay allowed, as do values that restate the baton.
    updated = run_json(
        [
            "org",
            "update",
            "baton:ops",
            "--label",
            "Ops baton",
            "--parent",
            "baton:umbrella",
            "--role",
            "project-coordinator",
            "--baton",
            "ops",
            "--now",
            "2026-12-21T09:02:00Z",
        ],
        cwd=repo,
    )
    assert updated["node"]["label"] == "Ops baton"  # type: ignore[index]
    assert updated["node"]["parent_node_id"] == "baton:umbrella"  # type: ignore[index]
    assert updated["node"]["status"] == "active"  # type: ignore[index]
    assert store_for(repo).get_baton("ops")["parent_name"] == "umbrella"  # type: ignore[index]

    cleared = run_json(
        ["org", "update", "baton:ops", "--clear-parent", "--now", "2026-12-21T09:03:00Z"], cwd=repo
    )
    assert cleared["node"]["parent_node_id"] is None  # type: ignore[index]
    assert cleared["node"]["label"] == "Ops baton"  # type: ignore[index]
    assert store_for(repo).get_baton("ops")["parent_name"] is None  # type: ignore[index]


def test_helper_discovery_honors_explicit_role_and_keeps_refined_role_on_refire(repo: Path) -> None:
    store = store_for(repo)
    store.start_baton(
        name="ops", role="project-coordinator",
        host="claude",
        start_dir=repo,
        session_id="claude-coord-1",
        status="active",
        now="2026-12-21T10:00:00Z",
    )

    def fire(agent_id: str, agent_type: str | None, env: dict[str, str], minute: int) -> dict[str, object]:
        payload: dict[str, object] = {"session_id": "claude-coord-1", "agent_id": agent_id}
        if agent_type is not None:
            payload["agent_type"] = agent_type
        code, out, err = run_cli(
            ["hook", "session-start", "--host", "claude", "--now", f"2026-12-21T10:{minute:02d}:00Z"],
            cwd=repo,
            stdin_text=json.dumps(payload),
            env=env,
        )
        assert (code, json.loads(out), err) == (0, {}, "")
        node = store.get_org_node(f"claude:claude-coord-1:{agent_id}")
        assert node is not None
        return node

    # An explicit PORTULA_ROLE wins over a delegated agent_type, leaf-worker included.
    assert fire("a-leaf", "reviewer", {"PORTULA_ROLE": "leaf-worker"}, 1)["role"] == "leaf-worker"
    assert fire("a-epic", "reviewer", {"PORTULA_ROLE": "epic-coordinator"}, 2)["role"] == (
        "epic-coordinator"
    )
    # agent_type decides only when PORTULA_ROLE is unset, empty, or not a delegated role.
    assert fire("a-unset", "reviewer", {}, 3)["role"] == "reviewer"
    assert fire("a-empty", "reviewer", {"PORTULA_ROLE": "  "}, 4)["role"] == "reviewer"
    assert fire("a-coord", "reviewer", {"PORTULA_ROLE": "portfolio-coordinator"}, 5)["role"] == (
        "reviewer"
    )
    assert fire("a-bogus", "reviewer", {"PORTULA_ROLE": "not-a-role"}, 6)["role"] == "reviewer"
    assert fire("a-plain", "Explore", {}, 7)["role"] == "leaf-worker"

    # A re-fired session-start with no explicit role keeps a role refined by an earlier hook or the CLI.
    assert fire("a-unset", "Explore", {}, 8)["role"] == "reviewer"
    assert fire("a-epic", None, {"PORTULA_ROLE": "portfolio-coordinator"}, 9)["role"] == (
        "epic-coordinator"
    )
    refined = run_json(
        [
            "org",
            "update",
            "claude:claude-coord-1:a-plain",
            "--role",
            "epic-coordinator",
            "--label",
            "Billing epic",
            "--now",
            "2026-12-21T10:10:00Z",
        ],
        cwd=repo,
    )
    assert refined["node"]["role"] == "epic-coordinator"  # type: ignore[index]
    replayed = fire("a-plain", "Explore", {}, 11)
    assert (replayed["role"], replayed["label"], replayed["parent_node_id"], replayed["status"]) == (
        "epic-coordinator",
        "Explore",
        "baton:ops",
        "active",
    )

    # An explicit role or delegated agent_type on a re-fire still replaces the recorded role.
    assert fire("a-plain", "reviewer", {}, 12)["role"] == "reviewer"
    assert fire("a-plain", "reviewer", {"PORTULA_ROLE": "leaf-worker"}, 13)["role"] == "leaf-worker"


@pytest.mark.parametrize("host", ["claude", "agy"])
def test_native_worker_keeps_project_membership_and_cli_refinements(repo: Path, host: str) -> None:
    store = store_for(repo)
    store.start_baton(name="portfolio", host="codex", start_dir=repo, session_id="root", status="active")
    env = {
        "PORTULA_ROLE": "project-coordinator",
        "PORTULA_PARENT_NODE": "baton:portfolio",
        "PORTULA_LABEL": "billing: ship billing",
    }
    project = f"{host}:billing"
    if host == "claude":
        session = {"session_id": "billing"}
        helper = {**session, "agent_id": "worker", "agent_type": "leaf-worker"}
        worker = "claude:billing:worker"
    else:
        session = {"conversationId": "billing"}
        helper = {"conversationId": "worker", "parentConversationId": "billing", "rootConversationId": "root"}
        worker = "agy:worker"

    def fire(event: str, payload: dict[str, str]) -> None:
        code, _, err = run_cli(
            ["hook", event, "--host", host], cwd=repo, env=env, stdin_text=json.dumps(payload)
        )
        assert (code, err) == (0, "")

    fire("session-start", session)
    fire("session-start", helper)
    node = store.get_org_node(worker)
    assert node is not None
    assert (node["parent_node_id"], node["role"]) == (project, "leaf-worker")
    assert node["label"] != env["PORTULA_LABEL"]

    run_json(["org", "register", "--id", "epic", "--role", "epic-coordinator", "--parent", project], cwd=repo)
    run_json(
        ["org", "update", worker, "--parent", "epic", "--role", "reviewer", "--label", "PR #12 review"],
        cwd=repo,
    )
    for event in (["session-start", "pre-invocation"] if host == "agy" else ["session-start"]):
        fire(event, helper)
        node = store.get_org_node(worker)
        assert node is not None
        assert (node["parent_node_id"], node["role"], node["label"]) == ("epic", "reviewer", "PR #12 review")

    run_json(["org", "done", project, "--recursive"], cwd=repo)
    for key in (project, "epic", worker):
        node = store.get_org_node(key)
        assert node is not None and node["status"] == "done"


@pytest.mark.parametrize("host", ["claude", "agy"])
def test_native_worker_follows_reparented_cli_project(repo: Path, host: str) -> None:
    store = store_for(repo)
    for name in ("portfolio", "other"):
        store.start_baton(name=name, host="codex", start_dir=repo, session_id=name, status="active")
    env = {
        "PORTULA_ROLE": "project-coordinator",
        "PORTULA_PARENT_NODE": "baton:portfolio",
        "PORTULA_LABEL": "billing: ship billing",
    }
    project = f"{host}:proj-1"
    if host == "claude":
        session = {"session_id": "proj-1"}
        helper = {**session, "agent_id": "worker"}
        worker = "claude:proj-1:worker"
    else:
        session = {"conversationId": "proj-1"}
        helper = {"conversationId": "worker", "parentConversationId": "proj-1"}
        worker = "agy:worker"

    def fire(payload: dict[str, str]) -> None:
        code, _, err = run_cli(
            ["hook", "session-start", "--host", host], cwd=repo, env=env, stdin_text=json.dumps(payload)
        )
        assert (code, err) == (0, "")

    fire(session)
    fire(helper)
    node = store.get_org_node(worker)
    assert node is not None and (node["parent_node_id"], node["baton"]) == (project, "portfolio")
    run_json(["org", "update", project, "--parent", "baton:other", "--baton", "other"], cwd=repo)
    fire(helper)
    node = store.get_org_node(worker)
    assert node is not None
    assert (node["parent_node_id"], node["baton"], node["role"]) == (project, "other", "leaf-worker")
    run_json(["org", "done", project, "--recursive"], cwd=repo)
    node = store.get_org_node(worker)
    assert node is not None and node["status"] == "done"


@pytest.mark.parametrize("host", ["claude", "agy"])
def test_native_project_bootstrap_and_worker_dispatch(repo: Path, host: str) -> None:
    store = store_for(repo)
    store.start_baton(name="portfolio", host=host, start_dir=repo, session_id="root", status="active")

    def fire(payload: dict[str, str]) -> None:
        code, out, err = run_cli(
            ["hook", "session-start", "--host", host], cwd=repo, stdin_text=json.dumps(payload),
        )
        assert (code, json.loads(out), err) == (0, {}, "")

    if host == "claude":
        project_payload = {"session_id": "root", "agent_id": "proj-a", "agent_type": "general-purpose"}
        worker_payload = {**project_payload, "agent_id": "worker-b", "agent_type": "reviewer"}
        project, worker = "claude:root:proj-a", "claude:root:worker-b"
        project_sid, agent = "root", "proj-a"
    else:
        project_payload = {"conversationId": "proj-a", "parentConversationId": "root", "typeName": "general-purpose"}
        worker_payload = {"conversationId": "worker-b", "parentConversationId": "proj-a"}
        project, worker = "agy:proj-a", "agy:worker-b"
        project_sid, agent = "proj-a", None

    fire(project_payload)
    assert store.get_org_node(project) is None

    # Exercise the shipped bootstrap with the same payload and launch handle a host supplies.
    from markdown_it import MarkdownIt

    reference = (
        Path(__file__).resolve().parents[1]
        / "skills/portfolio-coordinator/references/project-charter-and-relay.md"
    )
    block, = [
        token.content for token in MarkdownIt().parse(reference.read_text(encoding="utf-8"))
        if token.type == "fence" and token.info == f"sh native-{host}-project"
    ]
    register, inspect = (shlex.split(line) for line in block.splitlines())
    for command in (register, inspect):
        assert command[0] == "portula"
    created = run_json(register[1:], cwd=repo)["node"]
    nodes = run_json(inspect[1:], cwd=repo)["nodes"]
    row, = [n for n in nodes if n["node_id"] == project]
    assert (row["parent_node_id"], row["role"], row["status"], row["project"]) == (
        "baton:portfolio", "project-coordinator", "active", "billing",
    )
    assert (row["host"], row["session_id"], row["agent_id"]) == (host, project_sid, agent)
    assert (row["fiber_id"], row["label"]) == (created["fiber_id"], "billing: ship billing")

    # The host can repeat the original project hook after the portfolio has assigned its label.
    fire(project_payload)
    nodes = run_json(inspect[1:], cwd=repo)["nodes"]
    replayed, = [n for n in nodes if n["node_id"] == project]
    assert (replayed["fiber_id"], replayed["parent_node_id"], replayed["role"], replayed["project"]) == (
        created["fiber_id"], "baton:portfolio", "project-coordinator", "billing",
    )
    assert replayed["label"] == "billing: ship billing"

    fire(worker_payload)
    if host == "claude":
        assert store.get_org_node(worker) is None
        run_json(
            ["org", "register", "--role", "leaf-worker", "--host", host, "--session-id", "root",
             "--agent-id", "worker-b", "--parent", project, "--label", "Issue #9"], cwd=repo,
        )
    else:
        run_json(["org", "update", worker, "--label", "Issue #9"], cwd=repo)
    fire(worker_payload)
    node = store.get_org_node(worker)
    assert node is not None
    assert (node["parent_node_id"], node["role"], node["project"], node["label"]) == (
        project, "leaf-worker", "billing", "Issue #9",
    )
    run_json(["org", "done", project, "--recursive"], cwd=repo)
    node = store.get_org_node(worker)
    assert node is not None and node["status"] == "done"


def test_project_hook_seeds_a_missing_label_and_accepts_explicit_changes(repo: Path) -> None:
    store_for(repo).start_baton(name="portfolio", host="claude", start_dir=repo, session_id="root", status="active")
    run_json(
        ["org", "register", "--host", "claude", "--session-id", "root", "--agent-id", "proj-a",
         "--parent", "baton:portfolio", "--role", "project-coordinator", "--project", "billing"],
        cwd=repo,
    )
    payload = {"session_id": "root", "agent_id": "proj-a", "agent_type": "general-purpose"}
    for env, expected in [
        ({}, "general-purpose"),
        ({"PORTULA_LABEL": "Billing launch"}, "Billing launch"),
        ({}, "Billing launch"),
    ]:
        code, out, err = run_cli(
            ["hook", "session-start", "--host", "claude"], cwd=repo, env=env, stdin_text=json.dumps(payload),
        )
        assert (code, json.loads(out), err) == (0, {}, "")
        nodes = run_json(["org"], cwd=repo)["nodes"]
        row, = [n for n in nodes if n["node_id"] == "claude:root:proj-a"]
        assert (row["label"], row["project"]) == (expected, "billing")


@pytest.mark.parametrize("host", ["agy", "claude"])
def test_helper_explicit_assignment_to_direct_parent(repo: Path, host: str) -> None:
    sid = "billing" if host == "agy" else "proj-1"
    project = f"{host}:{sid}"
    run_json(
        ["org", "register", "--id", project, "--role", "project-coordinator",
         "--host", host, "--session-id", sid],
        cwd=repo,
    )
    if host == "agy":
        payload = {"conversationId": "worker", "parentConversationId": sid}
        worker = "agy:worker"
    else:
        payload = {"session_id": sid, "agent_id": "worker"}
        worker = f"claude:{sid}:worker"

    code, _, err = run_cli(
        ["hook", "session-start", "--host", host],
        cwd=repo,
        stdin_text=json.dumps(payload),
        env={
            "PORTULA_PARENT_NODE": project,
            "PORTULA_ROLE": "reviewer",
            "PORTULA_LABEL": "review task",
        },
    )
    assert (code, err) == (0, "")
    node = store_for(repo).get_org_node(worker)
    assert node is not None
    assert (node["parent_node_id"], node["role"], node["label"]) == (project, "reviewer", "review task")


def test_native_helper_root_fallback_and_explicit_worker_assignment(repo: Path) -> None:
    run_json(["org", "register", "--id", "project", "--role", "project-coordinator"], cwd=repo)
    run_json(
        ["org", "register", "--id", "epic", "--role", "epic-coordinator", "--host", "agy",
         "--session-id", "billing", "--parent", "project", "--label", "Billing"],
        cwd=repo,
    )
    run_json(["org", "register", "--id", "sub", "--role", "epic-coordinator", "--parent", "epic"], cwd=repo)
    payload = {"conversationId": "child", "parentConversationId": "unknown",
               "rootConversationId": "billing", "agent_type": "reviewer"}
    for env, expected in [
        ({"PORTULA_ROLE": "epic-coordinator", "PORTULA_LABEL": "Billing"}, ("epic", "reviewer", "reviewer")),
        ({"PORTULA_PARENT_NODE": "sub", "PORTULA_ROLE": "leaf-worker", "PORTULA_LABEL": "Fix"},
         ("sub", "leaf-worker", "Fix")),
    ]:
        code, _, err = run_cli(
            ["hook", "session-start", "--host", "agy"], cwd=repo, env=env, stdin_text=json.dumps(payload)
        )
        assert (code, err) == (0, "")
        node = store_for(repo).get_org_node("agy:child")
        assert node is not None
        assert (node["parent_node_id"], node["role"], node["label"]) == expected


@pytest.mark.parametrize("baton_role", ["project-coordinator", "epic-coordinator"])
@pytest.mark.parametrize("exported", [True, False], ids=["baton-role-exported", "baton-role-looked-up"])
def test_the_role_a_helper_inherits_from_its_baton_is_not_its_own(
    repo: Path, baton_role: str, exported: bool
) -> None:
    store = store_for(repo)
    baton, _ = store.start_baton(
        name="ops", host="claude", role=baton_role, start_dir=repo, session_id="coord", status="active",
    )
    inherited = build_baton_env_vars(baton, state_root=store.roots.state_root)
    assert inherited["PORTULA_ROLE"] == baton_role
    if not exported:
        del inherited["PORTULA_BATON_ROLE"]

    def fire(agent_id: str, agent_type: str | None = None, **env: str) -> str:
        payload = {"session_id": "coord", "agent_id": agent_id}
        if agent_type is not None:
            payload["agent_type"] = agent_type
        code, out, err = run_cli(
            ["hook", "session-start", "--host", "claude"],
            cwd=repo, stdin_text=json.dumps(payload), env={**inherited, **env},
        )
        assert (code, json.loads(out), err) == (0, {}, "")
        node = store.get_org_node(f"claude:coord:{agent_id}")
        assert node is not None and node["parent_node_id"] == "baton:ops"
        return str(node["role"])

    # The inherited role neither overrides the agent's type nor stands in for a missing one.
    assert fire("rev", "reviewer") == "reviewer"
    assert fire("explore", "Explore") == "leaf-worker"
    assert fire("bare") == "leaf-worker"
    # Nor does it replace a role that an earlier hook or the CLI recorded.
    assert fire("rev") == "reviewer"
    run_json(["org", "update", "claude:coord:bare", "--role", "reviewer"], cwd=repo)
    assert fire("bare") == "reviewer"
    assert fire("bare", "Explore") == "reviewer"

    # A role that was given to the helper still wins: another one, or the same one with a task.
    other = {"project-coordinator": "epic-coordinator", "epic-coordinator": "project-coordinator"}[baton_role]
    assert fire("other", "reviewer", PORTULA_ROLE=other) == other
    assert fire("labelled", "reviewer", PORTULA_LABEL="Epic #3") == baton_role
    assert fire("parented", "reviewer", PORTULA_PARENT_NODE="baton:ops") == baton_role
    assert fire("rev", PORTULA_ROLE="leaf-worker") == "leaf-worker"


# ---------------------------------------------------------------------------
# 7. Recursive org-subtree completion (`portula org done <node_id> --recursive`)
# ---------------------------------------------------------------------------


def test_org_done_recursive_completes_multi_level_subtree_safely(repo: Path) -> None:
    run_json(
        [
            "coord",
            "--name",
            "portfolio",
            "--host",
            "claude",
            "--no-attach",
            "--now",
            "2026-12-27T09:00:00Z",
        ],
        cwd=repo,
    )
    # Direct `org done --recursive` on an unknown node or a baton node fails closed without mutating anything.
    code, _, err = run_cli(["org", "done", "missing:proj", "--recursive"], cwd=repo)
    assert code == 1 and "unknown org node 'missing:proj'" in err

    run_json(
        [
            "org",
            "register",
            "--role",
            "project-coordinator",
            "--id",
            "proj:billing",
            "--parent",
            "baton:portfolio",
            "--host",
            "claude",
            "--label",
            "billing-api: usage metering",
            "--now",
            "2026-12-27T09:01:00Z",
        ],
        cwd=repo,
    )
    code, _, err = run_cli(["org", "done", "baton:portfolio", "--recursive"], cwd=repo)
    assert code == 1 and "portula handoff --release" in err
    assert store_for(repo).get_org_node("proj:billing")["status"] == "active"  # type: ignore[index]

    # Build a multi-level subtree under `proj:billing`:
    # - epic:1 (active) -> worker:1a (already done @ 09:05), worker:1b (active), rev:1b (waiting), worker:1c (already failed @ 09:06)
    # - epic:2 (already done @ 09:07) -> worker:2a (waiting straggler), worker:2b (already released @ 09:08)
    # - baton:child-ops (source='baton', re-parented under proj:billing) -> worker:baton-owned (active)
    # And a sibling project `proj:sdk` -> `worker:sdk-1` that must stay untouched.
    nodes_to_register = [
        ("epic-coordinator", "epic:1", "proj:billing", "active", "Epic #1 metering", "2026-12-27T09:02:00Z"),
        ("leaf-worker", "worker:1a", "epic:1", "done", "Ticket #1a schema", "2026-12-27T09:05:00Z"),
        ("leaf-worker", "worker:1b", "epic:1", "active", "Ticket #1b aggregator", "2026-12-27T09:05:10Z"),
        ("reviewer", "rev:1b", "epic:1", "waiting", "Review PR #1b", "2026-12-27T09:05:20Z"),
        ("leaf-worker", "worker:1c", "epic:1", "failed", "Ticket #1c spike", "2026-12-27T09:06:00Z"),
        ("epic-coordinator", "epic:2", "proj:billing", "done", "Epic #2 invoices", "2026-12-27T09:07:00Z"),
        ("leaf-worker", "worker:2a", "epic:2", "waiting", "Ticket #2a straggler", "2026-12-27T09:07:30Z"),
        ("leaf-worker", "worker:2b", "epic:2", "released", "Ticket #2b released", "2026-12-27T09:08:00Z"),
        ("project-coordinator", "proj:sdk", "baton:portfolio", "active", "sdk: 429 retry headers", "2026-12-27T09:09:00Z"),
        ("leaf-worker", "worker:sdk-1", "proj:sdk", "active", "Ticket #42 retry", "2026-12-27T09:09:30Z"),
    ]
    for role, nid, parent, status, label, stamp in nodes_to_register:
        run_json(
            [
                "org",
                "register",
                "--role",
                role,
                "--id",
                nid,
                "--parent",
                parent,
                "--host",
                "codex",
                "--status",
                status,
                "--label",
                label,
                "--now",
                stamp,
            ],
            cwd=repo,
        )

    run_json(
        ["coord", "--name", "child-ops", "--role", "epic-coordinator", "--host", "agy", "--no-attach",
         "--now", "2026-12-27T09:10:00Z"],
        cwd=repo,
    )
    run_json(
        ["org", "update", "baton:child-ops", "--parent", "proj:billing", "--now", "2026-12-27T09:10:10Z"],
        cwd=repo,
    )
    run_json(
        [
            "org",
            "register",
            "--role",
            "leaf-worker",
            "--id",
            "worker:baton-owned",
            "--parent",
            "baton:child-ops",
            "--host",
            "agy",
            "--label",
            "Owned by separate child baton",
            "--now",
            "2026-12-27T09:10:20Z",
        ],
        cwd=repo,
    )

    # Complete `proj:billing` recursively with `--json`.
    finish_ts = "2026-12-27T09:20:00Z"
    res = run_json(
        [
            "org",
            "done",
            "proj:billing",
            "--recursive",
            "--label",
            "billing-api: paused (resumable)",
            "--now",
            finish_ts,
        ],
        cwd=repo,
    )
    assert res["format"] == "portula-org-node-v1"
    assert res["action"] == "done"
    assert res["recursive"] is True
    assert res["updated_node_ids"] == [
        "proj:billing",
        "epic:1",
        "worker:1b",
        "rev:1b",
        "worker:2a",
    ]
    assert res["node"]["status"] == "done"  # type: ignore[index]
    assert res["node"]["label"] == "billing-api: paused (resumable)"  # type: ignore[index]
    assert res["node"]["finished_at"] == finish_ts  # type: ignore[index]

    store = store_for(repo)
    # Newly finished descendants get status='done' and finished_at=finish_ts, keeping their own labels!
    for nid, expected_label in (
        ("epic:1", "Epic #1 metering"),
        ("worker:1b", "Ticket #1b aggregator"),
        ("rev:1b", "Review PR #1b"),
        ("worker:2a", "Ticket #2a straggler"),
    ):
        node = store.get_org_node(nid)
        assert node is not None
        assert (node["status"], node["label"], node["finished_at"]) == ("done", expected_label, finish_ts)

    # Already-terminal descendants keep their original status, label, updated_at, and finished_at untouched!
    for nid, exp_status, exp_label, exp_ts in (
        ("worker:1a", "done", "Ticket #1a schema", "2026-12-27T09:05:00Z"),
        ("worker:1c", "failed", "Ticket #1c spike", "2026-12-27T09:06:00Z"),
        ("epic:2", "done", "Epic #2 invoices", "2026-12-27T09:07:00Z"),
        ("worker:2b", "released", "Ticket #2b released", "2026-12-27T09:08:00Z"),
    ):
        node = store.get_org_node(nid)
        assert node is not None
        assert (node["status"], node["label"], node["updated_at"], node["finished_at"]) == (
            exp_status,
            exp_label,
            exp_ts,
            exp_ts,
        )

    # Child baton (`source == "baton"`) and its worker, plus sibling `proj:sdk`, remain active!
    for nid in ("baton:child-ops", "worker:baton-owned", "proj:sdk", "worker:sdk-1"):
        node = store.get_org_node(nid)
        assert node is not None and node["status"] == "active"

    # Human-readable CLI text output shows `updated=2` when >1 node is finished, and omits `updated=` for 1 node.
    code, text_multi, err = run_cli(
        ["org", "done", "proj:sdk", "--recursive", "--failed", "--label", "sdk: stopped", "--now", "2026-12-27T09:25:00Z"],
        cwd=repo,
    )
    assert (code, err) == (0, "")
    assert "org node proj:sdk action=done role=project-coordinator status=failed" in text_multi
    assert "label='sdk: stopped'" in text_multi
    assert "updated=2" in text_multi
    assert store.get_org_node("worker:sdk-1")["status"] == "failed"  # type: ignore[index]
    assert store.get_org_node("worker:sdk-1")["label"] == "Ticket #42 retry"  # type: ignore[index]

    code, text_single, err = run_cli(
        ["org", "done", "worker:baton-owned", "--now", "2026-12-27T09:26:00Z"],
        cwd=repo,
    )
    assert (code, err) == (0, "")
    assert "updated=" not in text_single


def test_org_done_non_recursive_leaves_active_and_waiting_children_untouched(repo: Path) -> None:
    for role, nid, parent, status, label in (
        ("project-coordinator", "proj:solo", None, "active", "solo project"),
        ("epic-coordinator", "epic:solo-1", "proj:solo", "active", "active child"),
        ("reviewer", "rev:solo-1", "proj:solo", "waiting", "waiting child"),
    ):
        argv = [
            "org",
            "register",
            "--role",
            role,
            "--id",
            nid,
            "--status",
            status,
            "--label",
            label,
            "--now",
            "2026-12-27T10:00:00Z",
        ]
        if parent is not None:
            argv.extend(["--parent", parent])
        run_json(argv, cwd=repo)

    res = run_json(
        ["org", "done", "proj:solo", "--label", "parent closed only", "--now", "2026-12-27T10:05:00Z"],
        cwd=repo,
    )
    assert res["format"] == "portula-org-node-v1"
    assert res["action"] == "done"
    assert res["recursive"] is False
    assert res["updated_node_ids"] == ["proj:solo"]
    assert res["node"]["status"] == "done"  # type: ignore[index]
    assert res["node"]["label"] == "parent closed only"  # type: ignore[index]

    store = store_for(repo)
    assert store.get_org_node("epic:solo-1")["status"] == "active"  # type: ignore[index]
    assert store.get_org_node("epic:solo-1")["finished_at"] is None  # type: ignore[index]
    assert store.get_org_node("rev:solo-1")["status"] == "waiting"  # type: ignore[index]
    assert store.get_org_node("rev:solo-1")["finished_at"] is None  # type: ignore[index]

    # Direct BatonStore.finish_org_node(..., recursive=False) also leaves children untouched.
    node_dict, updated_ids = store.finish_org_node(
        "epic:solo-1",
        failed=True,
        recursive=False,
        now="2026-12-27T10:06:00Z",
    )
    assert node_dict["status"] == "failed"
    assert updated_ids == ["epic:solo-1"]
    assert store.get_org_node("rev:solo-1")["status"] == "waiting"  # type: ignore[index]


def test_org_done_recursive_guards_against_preexisting_db_cycles(repo: Path) -> None:
    for nid in ("cycle:a", "cycle:b", "cycle:c"):
        run_json(
            [
                "org",
                "register",
                "--role",
                "epic-coordinator",
                "--id",
                nid,
                "--status",
                "waiting" if nid == "cycle:c" else "active",
                "--label",
                f"Label {nid}",
                "--now",
                "2026-12-27T10:00:00Z",
            ],
            cwd=repo,
        )
    # Inject a parent_node_id cycle directly in SQLite (`cycle:a -> cycle:b -> cycle:c -> cycle:a`).
    conn = sqlite3.connect(store_for(repo).db_path)
    conn.execute("UPDATE org_nodes SET parent_node_id = 'cycle:c' WHERE node_id = 'cycle:a'")
    conn.execute("UPDATE org_nodes SET parent_node_id = 'cycle:a' WHERE node_id = 'cycle:b'")
    conn.execute("UPDATE org_nodes SET parent_node_id = 'cycle:b' WHERE node_id = 'cycle:c'")
    conn.commit()
    conn.close()

    res = run_json(
        ["org", "done", "cycle:a", "--recursive", "--now", "2026-12-27T10:05:00Z"],
        cwd=repo,
    )
    assert res["recursive"] is True
    assert res["updated_node_ids"] == ["cycle:a", "cycle:b", "cycle:c"]
    for nid in ("cycle:a", "cycle:b", "cycle:c"):
        node = store_for(repo).get_org_node(nid)
        assert node is not None and node["status"] == "done"
        assert node["label"] == f"Label {nid}"


# ---------------------------------------------------------------------------
# 8. Stable project ordering across host switches and continuations (#42)
# ---------------------------------------------------------------------------


def test_stable_project_ordering_across_host_switch_and_continuation(repo: Path) -> None:
    run_json(
        ["coord", "--name", "portfolio", "--host", "claude", "--no-attach", "--now", "2026-12-28T09:59:00Z"],
        cwd=repo,
    )
    # Initial project order: project-alpha (10:00), project-gamma (10:02), project-beta (10:05).
    run_json(
        [
            "org", "register", "--role", "project-coordinator", "--id", "proj:alpha-claude",
            "--parent", "baton:portfolio", "--project", "project-alpha", "--host", "claude",
            "--label", "Alpha wave 1", "--now", "2026-12-28T10:00:00Z",
        ],
        cwd=repo,
    )
    run_json(
        [
            "org", "register", "--role", "leaf-worker", "--id", "worker:alpha-1",
            "--parent", "proj:alpha-claude", "--host", "codex",
            "--label", "Alpha ticket", "--now", "2026-12-28T10:01:00Z",
        ],
        cwd=repo,
    )
    run_json(
        [
            "org", "register", "--role", "project-coordinator", "--id", "proj:gamma-old",
            "--parent", "baton:portfolio", "--project", "project-gamma", "--host", "codex",
            "--status", "released", "--label", "Gamma initial", "--now", "2026-12-28T10:02:00Z",
        ],
        cwd=repo,
    )
    run_json(
        [
            "org", "register", "--role", "project-coordinator", "--id", "proj:beta-codex",
            "--parent", "baton:portfolio", "--project", "project-beta", "--host", "codex",
            "--label", "Beta wave 1", "--now", "2026-12-28T10:05:00Z",
        ],
        cwd=repo,
    )

    # Host switch for project-alpha (predecessor marked done) and continuation for project-gamma
    # (predecessor released), both with newer created_at than project-beta.
    run_json(["org", "done", "proj:alpha-claude", "--now", "2026-12-28T10:14:00Z"], cwd=repo)
    run_json(
        [
            "org", "register", "--role", "project-coordinator", "--id", "proj:alpha-agy",
            "--parent", "baton:portfolio", "--project", "project-alpha", "--host", "agy",
            "--label", "Alpha wave 2", "--now", "2026-12-28T10:15:00Z",
        ],
        cwd=repo,
    )
    run_json(
        ["org", "update", "worker:alpha-1", "--parent", "proj:alpha-agy", "--now", "2026-12-28T10:15:30Z"],
        cwd=repo,
    )
    run_json(
        [
            "org", "register", "--role", "project-coordinator", "--id", "proj:gamma-new",
            "--parent", "baton:portfolio", "--project", "project-gamma", "--host", "claude",
            "--label", "Gamma resumed", "--now", "2026-12-28T10:20:00Z",
        ],
        cwd=repo,
    )

    # Active view (`include_all=False`) pins alpha -> gamma -> beta by earliest project birth.
    live = run_json(["org", "--now", "2026-12-28T10:30:00Z"], cwd=repo)
    assert [n["node_id"] for n in live["nodes"]] == [  # type: ignore[index]
        "baton:portfolio",
        "proj:alpha-agy",
        "worker:alpha-1",
        "proj:gamma-new",
        "proj:beta-codex",
    ]

    # Full history (`include_all=True`) keeps predecessors and replacements grouped in birth order.
    full = run_json(["org", "--all", "--now", "2026-12-28T10:30:00Z"], cwd=repo)
    assert [n["node_id"] for n in full["nodes"]] == [  # type: ignore[index]
        "baton:portfolio",
        "proj:alpha-claude",
        "proj:alpha-agy",
        "worker:alpha-1",
        "proj:gamma-old",
        "proj:gamma-new",
        "proj:beta-codex",
    ]

    code, tree_text, err = run_cli(["org", "--format", "tree", "--now", "2026-12-28T10:30:00Z"], cwd=repo)
    assert (code, err) == (0, "")
    assert tree_text.index("proj:alpha-agy") < tree_text.index("proj:gamma-new") < tree_text.index("proj:beta-codex")


def test_stable_ordering_for_unlabelled_continuation_with_reparented_older_children(repo: Path) -> None:
    run_json(
        ["coord", "--name", "portfolio", "--host", "claude", "--no-attach", "--now", "2026-12-28T09:59:00Z"],
        cwd=repo,
    )
    run_json(
        [
            "org", "register", "--role", "project-coordinator", "--id", "legacy:alpha-old",
            "--parent", "baton:portfolio", "--host", "claude",
            "--now", "2026-12-28T10:00:00Z",
        ],
        cwd=repo,
    )
    run_json(
        [
            "org", "register", "--role", "leaf-worker", "--id", "worker:legacy-1",
            "--parent", "legacy:alpha-old", "--host", "codex",
            "--now", "2026-12-28T10:01:00Z",
        ],
        cwd=repo,
    )
    run_json(
        [
            "org", "register", "--role", "project-coordinator", "--id", "proj:beta",
            "--parent", "baton:portfolio", "--project", "project-beta", "--host", "codex",
            "--now", "2026-12-28T10:05:00Z",
        ],
        cwd=repo,
    )
    run_json(
        [
            "org", "register", "--role", "project-coordinator", "--id", "legacy:other",
            "--parent", "baton:portfolio", "--host", "agy",
            "--now", "2026-12-28T10:06:00Z",
        ],
        cwd=repo,
    )

    # Mark old unlabelled coordinator done, register a newer unlabelled continuation, and reparent its older worker.
    run_json(["org", "done", "legacy:alpha-old", "--now", "2026-12-28T10:10:00Z"], cwd=repo)
    run_json(
        [
            "org", "register", "--role", "project-coordinator", "--id", "legacy:alpha-new",
            "--parent", "baton:portfolio", "--host", "agy",
            "--now", "2026-12-28T10:15:00Z",
        ],
        cwd=repo,
    )
    run_json(
        ["org", "update", "worker:legacy-1", "--parent", "legacy:alpha-new", "--now", "2026-12-28T10:15:30Z"],
        cwd=repo,
    )

    live = run_json(["org", "--now", "2026-12-28T10:30:00Z"], cwd=repo)
    assert [n["node_id"] for n in live["nodes"]] == [  # type: ignore[index]
        "baton:portfolio",
        "legacy:alpha-new",
        "worker:legacy-1",
        "proj:beta",
        "legacy:other",
    ]

    full = run_json(["org", "--all", "--now", "2026-12-28T10:30:00Z"], cwd=repo)
    assert [n["node_id"] for n in full["nodes"]] == [  # type: ignore[index]
        "baton:portfolio",
        "legacy:alpha-old",
        "legacy:alpha-new",
        "worker:legacy-1",
        "proj:beta",
        "legacy:other",
    ]


def test_stable_project_ordering_normalizes_iso8601_and_same_project_siblings(repo: Path) -> None:
    # Top-level roots with explicit project + mixed ISO-8601 timezone offsets and fractional seconds.
    run_json(
        [
            "org", "register", "--role", "project-coordinator", "--id", "root:alpha-old",
            "--project", "project-alpha", "--status", "done",
            "--now", "2026-12-28T12:00:00+02:00",  # 10:00:00Z
        ],
        cwd=repo,
    )
    run_json(
        [
            "org", "register", "--role", "project-coordinator", "--id", "root:beta",
            "--project", "project-beta",
            "--now", "2026-12-28T10:00:30.500000Z",
        ],
        cwd=repo,
    )
    run_json(
        [
            "org", "register", "--role", "project-coordinator", "--id", "root:alpha-new",
            "--project", "project-alpha",
            "--now", "2026-12-28T10:10:00Z",
        ],
        cwd=repo,
    )
    # Within the same project, siblings still order by their own created_at (UTC-normalized).
    run_json(
        [
            "org", "register", "--role", "leaf-worker", "--id", "w:later",
            "--parent", "root:alpha-new", "--project", "project-alpha",
            "--now", "2026-12-28T10:12:00Z",
        ],
        cwd=repo,
    )
    run_json(
        [
            "org", "register", "--role", "leaf-worker", "--id", "w:earlier",
            "--parent", "root:alpha-new", "--project", "project-alpha",
            "--now", "2026-12-28T12:11:00+02:00",  # 10:11:00Z
        ],
        cwd=repo,
    )

    live = run_json(["org", "--now", "2026-12-28T10:30:00Z"], cwd=repo)
    assert [n["node_id"] for n in live["nodes"]] == [  # type: ignore[index]
        "root:alpha-new",
        "w:earlier",
        "w:later",
        "root:beta",
    ]


def test_deep_hidden_finished_chain_of_1150_nodes_never_raises_recursion_error(repo: Path) -> None:
    run_json(
        [
            "org", "register", "--role", "portfolio-coordinator", "--id", "active:root",
            "--project", "project-live", "--host", "claude", "--label", "Active root",
            "--now", "2026-12-28T12:00:00Z",
        ],
        cwd=repo,
    )
    store = store_for(repo)
    with store.write_transaction() as conn:
        rows = [
            (
                f"hist:{idx:04d}",
                f"hist:{idx - 1:04d}" if idx > 0 else None,
                None,
                None if idx % 2 == 0 else "project-old",
                "leaf-worker",
                "codex",
                None,
                None,
                None,
                f"finished step {idx}",
                "done",
                "cli",
                "2026-12-28T10:00:00Z",
                "2026-12-28T10:00:00Z",
                "2026-12-28T10:00:00Z",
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

    # Hidden history (`include_all=False`) returns active:root cleanly via both build_org_view and CLI.
    live_view = build_org_view(store, include_all=False, now="2026-12-28T12:30:00Z")
    assert [n["node_id"] for n in live_view["nodes"]] == ["active:root"]  # type: ignore[index]
    live = run_json(["org", "--now", "2026-12-28T12:30:00Z"], cwd=repo)
    assert [n["node_id"] for n in live["nodes"]] == ["active:root"]  # type: ignore[index]

    # Full history (`include_all=True`) and every text/diagram renderer handle 1,150-level depth iteratively.
    full = build_org_view(store, include_all=True, now="2026-12-28T12:30:00Z")
    assert full["counts"] == {
        "total": 1151,
        "active": 1,
        "waiting": 0,
        "done": 1150,
        "failed": 0,
        "released": 0,
    }
    assert full["nodes"][0]["node_id"] == "hist:0000"  # type: ignore[index]
    assert full["nodes"][1149] == {  # type: ignore[index]
        **full["nodes"][1149],  # type: ignore[index]
        "node_id": "hist:1149",
        "depth": 1149,
    }
    assert full["nodes"][1150]["node_id"] == "active:root"  # type: ignore[index]

    for fmt in ("tree", "mobile", "markdown", "mermaid"):
        code, rendered, err = run_cli(
            ["org", "--all", "--format", fmt, "--now", "2026-12-28T12:30:00Z"],
            cwd=repo,
        )
        assert (code, err) == (0, "")
        assert "active:root" in rendered and "hist:0000" in rendered
        if fmt != "mobile":
            assert "hist:1149" in rendered


def test_project_ordering_tie_breaking_on_equal_origin_and_created_at(repo: Path) -> None:
    run_json(
        ["coord", "--name", "portfolio", "--host", "claude", "--no-attach", "--now", "2026-12-28T09:00:00Z"],
        cwd=repo,
    )
    # Two distinct projects born at the exact same timestamp break ties by project name `p`.
    # Within the same project `p` introduced under an unassigned parent, ties break by
    # `(project_origin[p], p, created_at, node_id)`.
    for nid, proj, created in (
        ("node:z-beta", "project-beta", "2026-12-28T10:00:00Z"),
        ("node:z-alpha-late", "project-alpha", "2026-12-28T10:05:00Z"),
        ("node:m-alpha-tie", "project-alpha", "2026-12-28T10:02:00Z"),
        ("node:b-alpha-tie", "project-alpha", "2026-12-28T10:02:00Z"),
        ("node:y-alpha-origin", "project-alpha", "2026-12-28T10:00:00Z"),
    ):
        run_json(
            [
                "org", "register", "--role", "project-coordinator", "--id", nid,
                "--parent", "baton:portfolio", "--project", proj,
                "--now", created,
            ],
            cwd=repo,
        )
    # Same-project children under `node:y-alpha-origin` with identical `created_at` break ties by `node_id`.
    for wid in ("worker:z-tie", "worker:a-tie"):
        run_json(
            [
                "org", "register", "--role", "leaf-worker", "--id", wid,
                "--parent", "node:y-alpha-origin", "--project", "project-alpha",
                "--now", "2026-12-28T10:03:00Z",
            ],
            cwd=repo,
        )

    view = run_json(["org", "--now", "2026-12-28T10:30:00Z"], cwd=repo)
    assert [n["node_id"] for n in view["nodes"]] == [  # type: ignore[index]
        "baton:portfolio",
        "node:y-alpha-origin",
        "worker:a-tie",
        "worker:z-tie",
        "node:b-alpha-tie",
        "node:m-alpha-tie",
        "node:z-alpha-late",
        "node:z-beta",
    ]


def test_multi_level_nested_project_boundaries_ordering_and_filtering(repo: Path) -> None:
    # Earlier finished predecessor gives project-c the earliest origin (09:50Z),
    # project-a starts at 10:00Z, project-b at 10:05Z, project-d at 10:06Z.
    run_json(
        [
            "org", "register", "--role", "project-coordinator", "--id", "pred:c-old",
            "--project", "project-c", "--status", "done",
            "--now", "2026-12-28T09:50:00Z",
        ],
        cwd=repo,
    )
    run_json(
        [
            "org", "register", "--role", "project-coordinator", "--id", "root:a",
            "--project", "project-a", "--now", "2026-12-28T10:00:00Z",
        ],
        cwd=repo,
    )
    # Children under `root:a` (`project-a`):
    # - `child:a-same` continues `project-a` (keyed by own created_at 10:03Z)
    # - `child:b` crosses boundary into `project-b` (origin 10:05Z)
    # - `child:c` crosses boundary into `project-c` (anchored to 09:50Z despite 10:15Z created_at!)
    run_json(
        [
            "org", "register", "--role", "epic-coordinator", "--id", "child:b",
            "--parent", "root:a", "--project", "project-b", "--now", "2026-12-28T10:05:00Z",
        ],
        cwd=repo,
    )
    run_json(
        [
            "org", "register", "--role", "leaf-worker", "--id", "child:a-same",
            "--parent", "root:a", "--project", "project-a", "--now", "2026-12-28T10:03:00Z",
        ],
        cwd=repo,
    )
    run_json(
        [
            "org", "register", "--role", "epic-coordinator", "--id", "child:c",
            "--parent", "root:a", "--project", "project-c", "--now", "2026-12-28T10:15:00Z",
        ],
        cwd=repo,
    )
    # Grandchildren under `child:b` (`project-b`):
    # - `grand:d` crosses into `project-d` (origin 10:06Z)
    # - `grand:b-same` continues `project-b` (own created_at 10:08Z)
    # - `grand:a-reentry` crosses back into `project-a` (anchored to project-a origin 10:00Z despite 10:20Z!)
    run_json(
        [
            "org", "register", "--role", "leaf-worker", "--id", "grand:d",
            "--parent", "child:b", "--project", "project-d", "--now", "2026-12-28T10:06:00Z",
        ],
        cwd=repo,
    )
    run_json(
        [
            "org", "register", "--role", "leaf-worker", "--id", "grand:b-same",
            "--parent", "child:b", "--project", "project-b", "--now", "2026-12-28T10:08:00Z",
        ],
        cwd=repo,
    )
    run_json(
        [
            "org", "register", "--role", "leaf-worker", "--id", "grand:a-reentry",
            "--parent", "child:b", "--project", "project-a", "--now", "2026-12-28T10:20:00Z",
        ],
        cwd=repo,
    )

    live = run_json(["org", "--now", "2026-12-28T10:30:00Z"], cwd=repo)
    assert [n["node_id"] for n in live["nodes"]] == [  # type: ignore[index]
        "root:a",
        "child:c",
        "child:a-same",
        "child:b",
        "grand:a-reentry",
        "grand:d",
        "grand:b-same",
    ]

    # Filtering by `project-a` retains `child:b` (`project-b`) as connecting ancestor for `grand:a-reentry`,
    # while excluding `child:c`, `grand:d`, and `grand:b-same`.
    only_a = run_json(["org", "--project", "project-a", "--now", "2026-12-28T10:30:00Z"], cwd=repo)
    assert [n["node_id"] for n in only_a["nodes"]] == [  # type: ignore[index]
        "root:a",
        "child:a-same",
        "child:b",
        "grand:a-reentry",
    ]

    # Filtering by `project-b` retains `root:a` as connecting ancestor for `child:b`/`grand:b-same`,
    # while excluding `grand:a-reentry` and `grand:d`.
    only_b = run_json(["org", "--project", "project-b", "--now", "2026-12-28T10:30:00Z"], cwd=repo)
    assert [n["node_id"] for n in only_b["nodes"]] == [  # type: ignore[index]
        "root:a",
        "child:b",
        "grand:b-same",
    ]


def test_build_org_view_handles_malformed_parent_cycles_and_attached_children(repo: Path) -> None:
    run_json(
        [
            "org", "register", "--role", "project-coordinator", "--id", "cycle:a",
            "--project", "project-alpha", "--now", "2026-12-28T10:02:00Z",
        ],
        cwd=repo,
    )
    run_json(
        [
            "org", "register", "--role", "project-coordinator", "--id", "cycle:b",
            "--project", "project-beta", "--now", "2026-12-28T10:01:00Z",
        ],
        cwd=repo,
    )
    run_json(
        [
            "org", "register", "--role", "leaf-worker", "--id", "child:of-a",
            "--parent", "cycle:a", "--project", "project-alpha", "--now", "2026-12-28T10:03:00Z",
        ],
        cwd=repo,
    )
    run_json(
        [
            "org", "register", "--role", "epic-coordinator", "--id", "cycle:self",
            "--now", "2026-12-28T10:04:00Z",
        ],
        cwd=repo,
    )
    # Inject a 2-node parent cycle (`cycle:a -> cycle:b -> cycle:a`) and a self-cycle (`cycle:self -> cycle:self`).
    conn = sqlite3.connect(store_for(repo).db_path)
    conn.execute("UPDATE org_nodes SET parent_node_id = 'cycle:b' WHERE node_id = 'cycle:a'")
    conn.execute("UPDATE org_nodes SET parent_node_id = 'cycle:a' WHERE node_id = 'cycle:b'")
    conn.execute("UPDATE org_nodes SET parent_node_id = 'cycle:self' WHERE node_id = 'cycle:self'")
    conn.commit()
    conn.close()

    view = run_json(["org", "--now", "2026-12-28T10:30:00Z"], cwd=repo)
    assert [(n["node_id"], n["depth"]) for n in view["nodes"]] == [  # type: ignore[index]
        ("cycle:b", 0),
        ("cycle:a", 0),
        ("child:of-a", 1),
        ("cycle:self", 0),
    ]
    for fmt in ("tree", "mobile", "markdown", "mermaid"):
        code, rendered, err = run_cli(["org", "--format", fmt, "--now", "2026-12-28T10:30:00Z"], cwd=repo)
        assert (code, err) == (0, "")
        assert "child:of-a" in rendered


def test_build_org_view_normalizes_naive_timestamps_mixed_with_offsets_and_z(repo: Path) -> None:
    for nid, proj, ts in (
        ("n:offset-plus2", "proj-1", "2026-12-28T12:00:00+02:00"),  # 10:00:00 UTC
        ("n:naive-t", "proj-2", "2026-12-28T10:04:00Z"),             # overwritten with naive below
        ("n:offset-zero", "proj-3", "2026-12-28T10:02:00+00:00"),    # 10:02:00 UTC
        ("n:naive-space", "proj-4", "2026-12-28T10:04:00Z"),         # overwritten with naive space below
        ("n:utc-z", "proj-5", "2026-12-28T10:04:00Z"),               # 10:04:00 UTC
    ):
        run_json(
            [
                "org", "register", "--role", "project-coordinator", "--id", nid,
                "--project", proj, "--now", ts,
            ],
            cwd=repo,
        )
    # Write naive ISO-8601 timestamps directly into SQLite (as legacy/manual rows might store).
    conn = sqlite3.connect(store_for(repo).db_path)
    conn.execute("UPDATE org_nodes SET created_at = '2026-12-28T10:01:00' WHERE node_id = 'n:naive-t'")
    conn.execute("UPDATE org_nodes SET created_at = '2026-12-28 10:03:00' WHERE node_id = 'n:naive-space'")
    conn.commit()
    conn.close()

    view = run_json(["org", "--now", "2026-12-28T10:30:00Z"], cwd=repo)
    assert [n["node_id"] for n in view["nodes"]] == [  # type: ignore[index]
        "n:offset-plus2",
        "n:naive-t",
        "n:offset-zero",
        "n:naive-space",
        "n:utc-z",
    ]
    ages = {n["node_id"]: n["age_seconds"] for n in view["nodes"]}  # type: ignore[index]
    assert ages == {
        "n:offset-plus2": 1800,
        "n:naive-t": 1740,
        "n:offset-zero": 1680,
        "n:naive-space": 1620,
        "n:utc-z": 1560,
    }
