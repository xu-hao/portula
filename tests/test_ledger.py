"""Focused tests for the append-only causal event log, conformance grading, claims, and probe fibers."""

from __future__ import annotations

import io
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess

import pytest

from portula import ledger, process
from portula.cli import main as cli_main
from portula.config import load_config
from portula.coord import build_baton_env_vars
from portula.store import BatonStore
from portula.validation import FIBER_KINDS, PROBE_AGENT_TYPES, PortulaError, normalize_fiber_kind

_STRIP = ("PORTULA_", "CLAUDE_", "CODEX_", "AGY_", "ANTIGRAVITY_")
_FIBER_ID_RE = re.compile(r"^fib-(\d+)-([0-9a-f]{8})$")


def clean_env(**extra: str) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith(_STRIP)}
    env.update(extra)
    return env


def run_cli(
    argv: list[str],
    *,
    cwd: Path,
    stdin_text: str = "",
    **env: str,
) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    code = cli_main(
        argv,
        stdin=io.StringIO(stdin_text),
        stdout=out,
        stderr=err,
        env=clean_env(**env),
        cwd=cwd,
    )
    return code, out.getvalue(), err.getvalue()


def run_json(argv: list[str], *, cwd: Path, **env: str) -> dict[str, object]:
    code, out, err = run_cli([*argv, "--json"], cwd=cwd, **env)
    assert code == 0, f"{argv} failed ({code}): {err}"
    assert err == "", f"unexpected stderr: {err}"
    parsed = json.loads(out)
    assert isinstance(parsed, dict)
    return parsed


def fire_hook(
    event: str,
    payload: dict[str, object],
    *,
    cwd: Path,
    host: str | None = None,
    now: str | None = None,
    **env: str,
) -> dict[str, object]:
    argv = ["hook", event]
    if host is not None:
        argv.extend(["--host", host])
    if now is not None:
        argv.extend(["--now", now])
    code, out, err = run_cli(argv, cwd=cwd, stdin_text=json.dumps(payload), **env)
    assert (code, err) == (0, "")
    parsed = json.loads(out)
    assert isinstance(parsed, dict)
    return parsed


def store_for(repo: Path) -> BatonStore:
    return BatonStore(load_config(start_dir=repo).roots)


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    path = tmp_path / "repo"
    path.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "main", str(path)], check=True)
    return path


def _pre_ledger_store(tmp_path: Path) -> tuple[Path, BatonStore]:
    """Create a 0.5.0-style database before ledger_events/policy_epochs/fiber_id existed."""
    repo = tmp_path / "legacy_repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
    store = store_for(repo)
    store.create()
    conn = sqlite3.connect(store.db_path)
    try:
        conn.executescript(
            """
            DROP TRIGGER IF EXISTS trg_ledger_events_no_update;
            DROP TRIGGER IF EXISTS trg_ledger_events_no_delete;
            DROP TABLE IF EXISTS ledger_outcomes;
            DROP TABLE IF EXISTS ledger_claims;
            DROP TABLE IF EXISTS ledger_events;
            DROP TABLE IF EXISTS policy_epochs;
            DROP TABLE IF EXISTS fiber_counter;
            DROP TABLE IF EXISTS org_nodes;
            CREATE TABLE org_nodes (
                node_id TEXT PRIMARY KEY,
                parent_node_id TEXT,
                baton TEXT,
                project TEXT,
                role TEXT NOT NULL CHECK (role IN (
                    'portfolio-coordinator', 'project-coordinator', 'epic-coordinator',
                    'leaf-worker', 'reviewer'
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
            CREATE INDEX idx_org_nodes_project ON org_nodes (project);
            """
        )
        t0, t1 = "2026-12-28T10:00:00Z", "2026-12-28T10:05:00Z"
        conn.execute(
            """
            INSERT INTO coordinator_baton (
                name, role, generation, host, session_id, launch_mode, status,
                created_at, updated_at, start_dir
            ) VALUES ('portfolio', 'portfolio-coordinator', 1, 'claude', 's-root', 'tmux', 'active', ?, ?, ?)
            """,
            (t0, t1, str(repo)),
        )
        conn.executemany(
            "INSERT INTO org_nodes VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [
                ("baton:portfolio", None, "portfolio", None, "portfolio-coordinator",
                 "claude", "s-root", None, None, None, "active", "baton", t0, t1, None),
                ("proj:1", "baton:portfolio", "portfolio", "portula", "project-coordinator",
                 "codex", "s-proj", None, 401, "Project 1", "active", "cli", t0, t1, None),
                ("worker:1", "proj:1", "portfolio", "portula", "leaf-worker",
                 "claude", "s-w1", None, 402, "Worker 1", "done", "hook", t0, t1, t1),
            ],
        )
        conn.commit()
    finally:
        conn.close()
    return repo, store


def test_ledger_constants_and_probe_vocabulary() -> None:
    assert FIBER_KINDS == ("baton", "delegated", "probe")
    assert PROBE_AGENT_TYPES == frozenset({"research", "explore", "plan"})
    assert normalize_fiber_kind(" Probe ") == "probe"
    with pytest.raises(PortulaError):
        normalize_fiber_kind("baton", allowed=("delegated", "probe"))

    assert len(ledger.ANOMALY_CODES) == 9
    assert {
        "layer_skip_fork",
        "recursive_leaf_delegation",
        "inherited_env_leak",
        "terminal_resurrection",
        "out_of_band_reparent",
        "out_of_band_baton_override",
        "orphan_or_retired_parent",
        "pending_native_role",
        "missed_hook_lock_timeout",
    } == set(ledger.ANOMALY_CODES)
    assert ledger.role_tier("portfolio-coordinator") == 0
    assert ledger.role_tier("project-coordinator") == 1
    assert ledger.role_tier("epic-coordinator") == 2
    assert ledger.role_tier("leaf-worker") == 3
    assert ledger.role_tier("reviewer") == 3
    assert ledger.role_tier("leaf-worker", fiber_kind="probe") == 3


def test_sqlite_append_only_triggers_abort_update_and_delete(repo: Path) -> None:
    store = store_for(repo)
    store.upsert_org_node(
        node_id="proj:1",
        role="project-coordinator",
        now="2026-12-29T10:00:00Z",
    )
    events = store.list_ledger_events()
    assert len(events) == 1
    seq = events[0]["seq"]

    conn = sqlite3.connect(store.db_path)
    try:
        with pytest.raises(sqlite3.DatabaseError, match="ledger_events is append-only"):
            conn.execute("UPDATE ledger_events SET label = 'tampered' WHERE seq = ?", (seq,))
        with pytest.raises(sqlite3.DatabaseError, match="ledger_events is append-only"):
            conn.execute("DELETE FROM ledger_events WHERE seq = ?", (seq,))
    finally:
        conn.close()


def test_readonly_paths_and_genesis_backfill_zero_row_loss(tmp_path: Path) -> None:
    # Missing DB: read-only ledger methods return empty and never create state.
    empty_repo = tmp_path / "empty_repo"
    empty_repo.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "main", str(empty_repo)], check=True)
    empty_store = store_for(empty_repo)
    assert empty_store.list_ledger_events() == []
    assert empty_store.list_policy_epochs() == []
    assert empty_store.list_ledger_claims() == []
    assert empty_store.list_ledger_outcomes() == []
    assert not empty_store.roots.state_root.exists()

    # Pre-ledger DB: read-only queries work and leave DB bytes untouched.
    legacy_repo, store = _pre_ledger_store(tmp_path)
    before_bytes = store.db_path.read_bytes()
    assert store.list_ledger_events() == []
    assert store.list_policy_epochs() == []
    view = run_json(["org", "--all"], cwd=legacy_repo)
    assert [n["node_id"] for n in view["nodes"]] == ["baton:portfolio", "proj:1", "worker:1"]  # type: ignore[index]
    assert all(n["fiber_id"] is None for n in view["nodes"])  # type: ignore[index]
    assert store.db_path.read_bytes() == before_bytes

    # First write migrates schema, creates policy epoch 1, and backfills in topological order.
    reg = run_json(
        [
            "org",
            "register",
            "--id",
            "worker:2",
            "--role",
            "leaf-worker",
            "--parent",
            "proj:1",
            "--now",
            "2026-12-29T10:10:00Z",
        ],
        cwd=legacy_repo,
    )
    assert _FIBER_ID_RE.match(str(reg["node"]["fiber_id"]))  # type: ignore[index]

    epochs = store.list_policy_epochs()
    assert len(epochs) == 1
    assert epochs[0]["epoch_id"] == 1

    events = store.list_ledger_events()
    backfills = [e for e in events if e["event_type"] == "genesis.backfill"]
    assert [e["node_id"] for e in backfills] == ["baton:portfolio", "proj:1", "worker:1"]
    assert all(e["source"] == "migration" for e in backfills)
    assert all(e["trigger"] == "migration.genesis_backfill" for e in backfills)
    assert all(e["conformance"] == "allowed" for e in backfills)

    by_node = {e["node_id"]: e for e in backfills}
    assert by_node["baton:portfolio"]["fiber_kind"] == "baton"
    assert by_node["baton:portfolio"]["baton_generation"] == 1
    assert by_node["proj:1"]["parent_fiber_id"] == by_node["baton:portfolio"]["fiber_id"]
    assert by_node["worker:1"]["parent_fiber_id"] == by_node["proj:1"]["fiber_id"]
    assert by_node["worker:1"]["to_status"] == "done"

    forks = [e for e in events if e["event_type"] == "fiber.fork"]
    assert len(forks) == 1
    assert forks[0]["node_id"] == "worker:2"
    assert forks[0]["parent_fiber_id"] == by_node["proj:1"]["fiber_id"]


def test_monotonic_fresh_fiber_ids_and_rollback_atomicity(repo: Path) -> None:
    store = store_for(repo)
    n1 = store.upsert_org_node(node_id="p1", role="project-coordinator", now="2026-12-29T10:00:00Z")
    n2 = store.upsert_org_node(node_id="p2", role="project-coordinator", now="2026-12-29T10:01:00Z")

    m1 = _FIBER_ID_RE.match(str(n1["fiber_id"]))
    m2 = _FIBER_ID_RE.match(str(n2["fiber_id"]))
    assert m1 and m2 and int(m2.group(1)) == int(m1.group(1)) + 1

    # Restarting a released baton allocates a brand-new fiber_id (never recycled).
    b1, _ = store.start_baton(name="ops", host="claude", start_dir=repo, now="2026-12-29T10:02:00Z")
    b1_node = store.get_org_node("baton:ops")
    assert b1_node is not None
    b1_fib = b1_node["fiber_id"]
    store.release_baton(name="ops", now="2026-12-29T10:03:00Z")
    store.start_baton(name="ops", host="codex", start_dir=repo, now="2026-12-29T10:04:00Z")
    b2_node = store.get_org_node("baton:ops")
    assert b2_node is not None and b2_node["fiber_id"] != b1_fib
    assert b1["generation"] == 1

    # Failed transaction mid-way rolls back both org_nodes and ledger_events.
    before_nodes = store.list_org_nodes()
    before_events = store.list_ledger_events()
    with pytest.raises(PortulaError, match="cannot be its own parent"):
        store.upsert_org_node(
            node_id="bad-self",
            role="leaf-worker",
            parent_node_id="bad-self",
            now="2026-12-29T10:05:00Z",
        )
    assert store.list_org_nodes() == before_nodes
    assert store.list_ledger_events() == before_events

    # Even if an exception happens after INSERT inside write_transaction, everything rolls back.
    with pytest.raises(RuntimeError, match="boom"):
        with store.write_transaction() as conn:
            conn.execute(
                """
                INSERT INTO org_nodes (
                    node_id, parent_node_id, baton, project, role, status, source,
                    created_at, updated_at, fiber_id, fiber_kind
                ) VALUES ('ghost', NULL, NULL, NULL, 'leaf-worker', 'active', 'cli',
                          '2026-12-29T10:06:00Z', '2026-12-29T10:06:00Z', 'fib-999-deadbeef', 'delegated')
                """
            )
            raise RuntimeError("boom")
    assert store.list_org_nodes() == before_nodes
    assert store.list_ledger_events() == before_events


def test_baton_and_fiber_lifecycle_events_cascade_cause_seq_and_wall_seconds(repo: Path) -> None:
    store = store_for(repo)

    # Full baton lifecycle: start -> activate -> adopt_session -> handoff -> release (+ fiber.retire)
    baton, _ = store.start_baton(
        name="main", host="claude", start_dir=repo, now="2026-12-29T10:00:00Z"
    )
    assert baton["status"] == "pending_launch"
    store.activate_baton(
        name="main", expected_generation=1, session_id="c-1", now="2026-12-29T10:00:10Z"
    )
    store.adopt_coordinator_session(
        name="main", generation=1, host="claude", session_id="c-2", now="2026-12-29T10:00:25Z"
    )
    store.handoff_baton(
        name="main", to_host="codex", trigger="manual", reason="test", now="2026-12-29T10:01:00Z"
    )
    store.release_baton(name="main", reason="done", now="2026-12-29T10:01:30Z")

    baton_node = store.get_org_node("baton:main")
    assert baton_node is not None
    baton_events = store.list_ledger_events(fiber_id=str(baton_node["fiber_id"]))
    assert [e["event_type"] for e in baton_events] == [
        "baton.start",
        "baton.activate",
        "baton.adopt_session",
        "baton.handoff",
        "baton.release",
        "fiber.retire",
    ]
    assert [e["step_wall_seconds"] for e in baton_events] == [None, 10.0, 15.0, 35.0, 30.0, 0.0]
    assert baton_events[-1]["cause_seq"] == baton_events[-2]["seq"]
    assert all(e["conformance"] == "allowed" for e in baton_events)

    # Fiber lifecycle + recursive cascade_done with cause_seq
    store.start_baton(name="pf", host="claude", start_dir=repo, status="active", now="2026-12-29T10:02:00Z")
    store.upsert_org_node(
        node_id="proj:1",
        role="project-coordinator",
        parent_node_id="baton:pf",
        now="2026-12-29T10:02:10Z",
    )
    store.upsert_org_node(
        node_id="epic:1",
        role="epic-coordinator",
        parent_node_id="proj:1",
        now="2026-12-29T10:02:20Z",
    )
    store.upsert_org_node(
        node_id="w:1",
        role="leaf-worker",
        parent_node_id="epic:1",
        now="2026-12-29T10:02:30Z",
    )
    store.update_org_node("w:1", status="waiting", now="2026-12-29T10:02:45Z")
    store.update_org_node("w:1", label="updated label", now="2026-12-29T10:03:00Z")

    w1_events = store.list_ledger_events(node_id="w:1")
    assert [e["event_type"] for e in w1_events] == ["fiber.fork", "fiber.status", "fiber.reconcile"]
    assert [e["step_wall_seconds"] for e in w1_events] == [None, 15.0, 15.0]

    _, updated = store.finish_org_node("proj:1", recursive=True, now="2026-12-29T10:04:00Z")
    assert updated == ["proj:1", "epic:1", "w:1"]

    proj_retire = [e for e in store.list_ledger_events(node_id="proj:1") if e["event_type"] == "fiber.retire"][0]
    epic_retire = [e for e in store.list_ledger_events(node_id="epic:1") if e["event_type"] == "fiber.retire"][0]
    w1_retire = [e for e in store.list_ledger_events(node_id="w:1") if e["event_type"] == "fiber.retire"][0]

    assert proj_retire["cause_seq"] is None
    assert epic_retire["trigger"] == "cascade_done"
    assert epic_retire["cause_seq"] == proj_retire["seq"]
    assert w1_retire["trigger"] == "cascade_done"
    assert w1_retire["cause_seq"] == proj_retire["seq"]
    assert w1_retire["from_status"] == "waiting"
    assert w1_retire["to_status"] == "done"
    assert w1_retire["step_wall_seconds"] == 60.0


@pytest.mark.skipif(os.name == "nt", reason="includes Linux /proc-based environment leak repair")
def test_all_nine_anomaly_codes_including_live_hook_env_leak(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = store_for(repo)
    baton, _ = store.start_baton(
        name="pf", host="claude", start_dir=repo, status="active", now="2026-12-29T11:00:00Z"
    )
    store.upsert_org_node(
        node_id="proj:1",
        role="project-coordinator",
        parent_node_id="baton:pf",
        now="2026-12-29T11:00:05Z",
    )

    # A direct leaf is refused. A nested portfolio row records a separate layer skip.
    with pytest.raises(PortulaError, match="portfolio coordinator may dispatch only"):
        store.upsert_org_node(
            node_id="skip:leaf", role="leaf-worker", parent_node_id="baton:pf",
            now="2026-12-29T11:00:10Z",
        )
    assert store.list_ledger_events(node_id="skip:leaf") == []
    store.upsert_org_node(
        node_id="skip:portfolio",
        role="portfolio-coordinator",
        parent_node_id="proj:1",
        now="2026-12-29T11:00:11Z",
    )
    assert store.list_ledger_events(node_id="skip:portfolio")[-1]["anomaly_code"] == "layer_skip_fork"

    # 2. recursive_leaf_delegation
    store.upsert_org_node(
        node_id="w:valid",
        role="leaf-worker",
        parent_node_id="proj:1",
        now="2026-12-29T11:00:15Z",
    )
    assert store.list_ledger_events(node_id="w:valid")[-1]["conformance"] == "allowed"
    store.upsert_org_node(
        node_id="w:under-leaf",
        role="leaf-worker",
        parent_node_id="w:valid",
        now="2026-12-29T11:00:20Z",
    )
    assert store.list_ledger_events(node_id="w:under-leaf")[-1]["anomaly_code"] == "recursive_leaf_delegation"

    # 3. inherited_env_leak (via live hooks.py /proc resolution)
    proc = tmp_path / "proc"
    for pid, ppid in ((1, 0), (100, 1), (200, 100), (300, 200)):
        entry = proc / str(pid)
        entry.mkdir(parents=True)
        (entry / "stat").write_text(f"{pid} (agent) S {ppid} {pid} {pid} 0\n", encoding="utf-8")
    monkeypatch.setattr(process, "_PROC", proc)
    delegated_env = {
        **build_baton_env_vars(baton, state_root=store.roots.state_root),
        "PORTULA_ROLE": "project-coordinator",
        "PORTULA_PARENT_NODE": "baton:pf",
        "PORTULA_PROJECT": "portula",
        "PORTULA_LABEL": "Project A",
    }
    monkeypatch.setattr(os, "getppid", lambda: 200)
    fire_hook(
        "session-start",
        {"session_id": "proj-proc"},
        cwd=repo,
        host="claude",
        now="2026-12-29T11:00:25Z",
        **delegated_env,
    )
    monkeypatch.setattr(os, "getppid", lambda: 300)
    fire_hook(
        "session-start",
        {"thread_id": "leaked-worker"},
        cwd=repo,
        host="codex",
        now="2026-12-29T11:00:30Z",
        **delegated_env,
    )
    leak_ev = store.list_ledger_events(node_id="codex:leaked-worker")[-1]
    assert leak_ev["conformance"] == "violation"
    assert leak_ev["residual_kind"] == "structure"
    assert leak_ev["anomaly_code"] == "inherited_env_leak"
    assert leak_ev["proc_ancestor_node_id"] == "claude:proj-proc"
    assert leak_ev["env_claimed_parent_id"] == "baton:pf"
    assert leak_ev["env_claimed_role"] == "project-coordinator"

    # 4. terminal_resurrection
    store.finish_org_node("w:valid", now="2026-12-29T11:00:35Z")
    store.update_org_node("w:valid", status="active", now="2026-12-29T11:00:40Z")
    assert store.list_ledger_events(node_id="w:valid")[-1]["anomaly_code"] == "terminal_resurrection"

    # 5. out_of_band_reparent (vs allowed initial attach from None)
    store.upsert_org_node(node_id="unparented", role="leaf-worker", now="2026-12-29T11:00:45Z")
    store.update_org_node("unparented", parent_node_id="proj:1", now="2026-12-29T11:00:46Z")
    assert store.list_ledger_events(node_id="unparented")[-1]["conformance"] == "allowed"
    store.upsert_org_node(
        node_id="proj:2",
        role="project-coordinator",
        parent_node_id="baton:pf",
        now="2026-12-29T11:00:47Z",
    )
    store.update_org_node("unparented", parent_node_id="proj:2", now="2026-12-29T11:00:50Z")
    assert store.list_ledger_events(node_id="unparented")[-1]["anomaly_code"] == "out_of_band_reparent"

    # 6. out_of_band_baton_override (force_new override + replace_baton_session)
    store.start_baton(
        name="pf",
        host="codex",
        start_dir=repo,
        session_id="cx-1",
        force_new=True,
        now="2026-12-29T11:00:55Z",
    )
    assert store.list_ledger_events(node_id="baton:pf")[-1]["anomaly_code"] == "out_of_band_baton_override"
    store.replace_baton_session(
        name="pf",
        expected_generation=2,
        expected_session_id="cx-1",
        session_id="cx-2",
        now="2026-12-29T11:01:00Z",
    )
    assert store.list_ledger_events(node_id="baton:pf")[-1]["anomaly_code"] == "out_of_band_baton_override"

    # 7. orphan_or_retired_parent
    store.upsert_org_node(
        node_id="orphan:1",
        role="leaf-worker",
        parent_node_id="does-not-exist",
        now="2026-12-29T11:01:05Z",
    )
    assert store.list_ledger_events(node_id="orphan:1")[-1]["anomaly_code"] == "orphan_or_retired_parent"
    store.finish_org_node("proj:2", now="2026-12-29T11:01:08Z")
    store.upsert_org_node(
        node_id="retired-parent:1",
        role="leaf-worker",
        parent_node_id="proj:2",
        now="2026-12-29T11:01:10Z",
    )
    assert store.list_ledger_events(node_id="retired-parent:1")[-1]["anomaly_code"] == "orphan_or_retired_parent"

    # 8. pending_native_role (non-probe Claude subagent without explicit PORTULA_ROLE)
    store.upsert_org_node(
        node_id="proj:claude",
        role="project-coordinator",
        parent_node_id="baton:pf",
        host="claude",
        session_id="s-proj",
        now="2026-12-29T11:01:12Z",
    )
    fire_hook(
        "session-start",
        {"session_id": "s-proj", "agent_id": "native-1", "agent_type": "general-purpose"},
        cwd=repo,
        host="claude",
        now="2026-12-29T11:01:15Z",
        PORTULA_PARENT_NODE="proj:claude",
    )
    pending_ev = store.list_ledger_events(node_id="claude:s-proj:native-1")[-1]
    assert pending_ev["fiber_kind"] == "delegated"
    assert pending_ev["anomaly_code"] == "pending_native_role"

    # 9. missed_hook_lock_timeout
    timeout_ev = store.record_hook_lock_timeout(
        host="claude",
        session_id="s-proj",
        agent_id="native-timeout",
        node_id="claude:s-proj:native-timeout",
        baton="pf",
        pid=200,
        ppid=100,
        now="2026-12-29T11:01:20Z",
    )
    assert timeout_ev["conformance"] == "violation"
    assert timeout_ev["residual_kind"] == "structure"
    assert timeout_ev["anomaly_code"] == "missed_hook_lock_timeout"

    recorded_anomalies = {
        e["anomaly_code"] for e in store.list_ledger_events(conformance="violation") if e["anomaly_code"]
    }
    assert recorded_anomalies == set(ledger.ANOMALY_CODES)


def test_claims_registration_and_mechanical_outcome_scoring(repo: Path) -> None:
    store = store_for(repo)
    w_done = store.upsert_org_node(
        node_id="w:done",
        role="leaf-worker",
        project="portula",
        host="claude",
        now="2026-12-29T12:00:00Z",
    )
    w_fail = store.upsert_org_node(
        node_id="w:fail",
        role="leaf-worker",
        project="portula",
        host="codex",
        now="2026-12-29T12:00:00Z",
    )

    c1 = store.register_claim(
        node_id="w:done",
        expected_outcome="done",
        p_success=0.8,
        predicted_active_seconds=25.0,
        predicted_total_seconds=40.0,
        now="2026-12-29T12:00:00Z",
    )
    c2 = store.register_claim(
        fiber_id=str(w_fail["fiber_id"]),
        expected_outcome="done",
        p_success=0.75,
        predicted_active_seconds=10.0,
        predicted_total_seconds=20.0,
        now="2026-12-29T12:00:00Z",
    )
    assert c1["fiber_id"] == w_done["fiber_id"]
    assert c2["node_id"] == "w:fail"
    assert store.list_ledger_outcomes() == []

    # Active 20s -> waiting 15s -> active 10s -> done (total 45s, active 30s)
    store.update_org_node("w:done", status="waiting", now="2026-12-29T12:00:20Z")
    store.update_org_node("w:done", status="active", now="2026-12-29T12:00:35Z")
    store.finish_org_node("w:done", now="2026-12-29T12:00:45Z")

    store.finish_org_node("w:fail", failed=True, now="2026-12-29T12:00:30Z")

    outcomes = {o["claim_id"]: o for o in store.list_ledger_outcomes()}
    o1 = outcomes[c1["claim_id"]]
    assert o1["actual_status"] == "done"
    assert o1["actual_success"] == 1
    assert o1["residual"] == pytest.approx(0.2)
    assert o1["calibration_error"] == pytest.approx(0.2)
    assert o1["flip"] == 0
    assert o1["actual_active_seconds"] == pytest.approx(30.0)
    assert o1["actual_total_seconds"] == pytest.approx(45.0)

    o2 = outcomes[c2["claim_id"]]
    assert o2["actual_status"] == "failed"
    assert o2["actual_success"] == 0
    assert o2["residual"] == pytest.approx(-0.75)
    assert o2["calibration_error"] == pytest.approx(0.75)
    assert o2["flip"] == 1
    assert o2["actual_active_seconds"] == pytest.approx(30.0)
    assert o2["actual_total_seconds"] == pytest.approx(30.0)


def test_probe_classification_register_kind_and_default_org_hiding(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    store = store_for(repo)
    store.start_baton(name="pf", host="claude", start_dir=repo, status="active", now="2026-12-29T13:00:00Z")
    run_json(
        [
            "org",
            "register",
            "--id",
            "proj:1",
            "--role",
            "project-coordinator",
            "--parent",
            "baton:pf",
            "--host",
            "claude",
            "--session-id",
            "s-proj",
            "--now",
            "2026-12-29T13:00:01Z",
        ],
        cwd=repo,
    )

    # Probe helpers via hook (research, Explore, Plan across agent_type / typeName / subagent_type).
    fire_hook(
        "session-start",
        {"session_id": "s-proj", "agent_id": "p-explore", "agent_type": "Explore"},
        cwd=repo,
        host="claude",
        now="2026-12-29T13:00:02Z",
    )
    fire_hook(
        "session-start",
        {"session_id": "s-proj", "agent_id": "p-research", "typeName": "research"},
        cwd=repo,
        host="claude",
        now="2026-12-29T13:00:03Z",
    )
    fire_hook(
        "session-start",
        {"session_id": "s-proj", "agent_id": "p-plan", "subagent_type": "Plan"},
        cwd=repo,
        host="claude",
        now="2026-12-29T13:00:04Z",
    )
    # Probe agent_type WITH explicit PORTULA_ROLE becomes delegated, not probe.
    fire_hook(
        "session-start",
        {"session_id": "s-proj", "agent_id": "d-explicit", "agent_type": "Explore"},
        cwd=repo,
        host="claude",
        now="2026-12-29T13:00:05Z",
        PORTULA_ROLE="leaf-worker",
        PORTULA_PARENT_NODE="proj:1",
    )
    # Explicit CLI --kind probe and --kind delegated.
    probe_cli = run_json(
        [
            "org",
            "register",
            "--id",
            "probe:cli",
            "--role",
            "leaf-worker",
            "--kind",
            "probe",
            "--parent",
            "proj:1",
            "--now",
            "2026-12-29T13:00:06Z",
        ],
        cwd=repo,
    )
    assert probe_cli["node"]["fiber_kind"] == "probe"  # type: ignore[index]

    assert store.get_org_node("claude:s-proj:p-explore")["fiber_kind"] == "probe"  # type: ignore[index]
    assert store.get_org_node("claude:s-proj:p-research")["fiber_kind"] == "probe"  # type: ignore[index]
    assert store.get_org_node("claude:s-proj:p-plan")["fiber_kind"] == "probe"  # type: ignore[index]
    assert store.get_org_node("claude:s-proj:d-explicit")["fiber_kind"] == "delegated"  # type: ignore[index]

    # raw_agent_type is stored on ledger_events.
    explore_ev = store.list_ledger_events(node_id="claude:s-proj:p-explore")[-1]
    assert explore_ev["raw_agent_type"] == "Explore"
    assert explore_ev["fiber_kind"] == "probe"
    assert explore_ev["conformance"] == "allowed"

    # Default `portula org` hides probes; `--probes` and `--all` show them.
    default_view = run_json(["org"], cwd=repo)
    default_ids = {n["node_id"] for n in default_view["nodes"]}  # type: ignore[index]
    assert {"baton:pf", "proj:1", "claude:s-proj:d-explicit"} == default_ids

    probes_view = run_json(["org", "--probes"], cwd=repo)
    probes_ids = {n["node_id"] for n in probes_view["nodes"]}  # type: ignore[index]
    assert {
        "baton:pf",
        "proj:1",
        "claude:s-proj:d-explicit",
        "claude:s-proj:p-explore",
        "claude:s-proj:p-research",
        "claude:s-proj:p-plan",
        "probe:cli",
    } == probes_ids

    all_view = run_json(["org", "--all"], cwd=repo)
    assert {n["node_id"] for n in all_view["nodes"]} == probes_ids  # type: ignore[index]

    # Default text tree hides probe nodes; --probes shows them; --kind baton is refused.
    code_tree, out_tree, err_tree = run_cli(["org"], cwd=repo)
    assert (code_tree, err_tree) == (0, "")
    assert "p-explore" not in out_tree and "probe:cli" not in out_tree

    code_ptree, out_ptree, err_ptree = run_cli(["org", "--probes"], cwd=repo)
    assert (code_ptree, err_ptree) == (0, "")
    assert "p-explore" in out_ptree and "probe:cli" in out_ptree

    bad_code, _, bad_err = run_cli(
        ["org", "register", "--id", "bad:kind", "--role", "leaf-worker", "--kind", "baton"],
        cwd=repo,
    )
    captured = capsys.readouterr()
    assert bad_code == 2
    assert "invalid choice" in (bad_err + captured.err)


def test_policy_epoch_versioning_baton_claim_scoring_and_hook_timeout_failopen(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg_a = tmp_path / "cfg_a.toml"
    cfg_a.write_text("[coord]\nlow_headroom_pct = 10.0\n", encoding="utf-8")
    cfg_b = tmp_path / "cfg_b.toml"
    cfg_b.write_text("[coord]\nlow_headroom_pct = 15.0\n", encoding="utf-8")

    store_a = BatonStore(
        load_config(start_dir=repo, config_path=cfg_a).roots,
        coord=load_config(start_dir=repo, config_path=cfg_a).coord,
    )
    store_a.start_baton(
        name="main", host="claude", start_dir=repo, status="active", now="2026-12-29T13:30:00Z"
    )
    baton_claim = store_a.register_claim(
        node_id="baton:main",
        expected_outcome="released",
        p_success=0.25,
        now="2026-12-29T13:30:00Z",
    )

    # Switch to cfg_b: next write creates policy epoch 2 and scores claim on baton.release.
    store_b = BatonStore(
        load_config(start_dir=repo, config_path=cfg_b).roots,
        coord=load_config(start_dir=repo, config_path=cfg_b).coord,
    )
    store_b.release_baton(name="main", now="2026-12-29T13:30:20Z")

    epochs = store_b.list_policy_epochs()
    assert len(epochs) == 2
    assert epochs[0]["low_headroom_pct"] == 10.0
    assert epochs[1]["low_headroom_pct"] == 15.0

    outcomes = store_b.list_ledger_outcomes(node_id="baton:main")
    assert len(outcomes) == 1
    assert outcomes[0]["claim_id"] == baton_claim["claim_id"]
    assert outcomes[0]["actual_status"] == "released"
    assert outcomes[0]["actual_success"] == 0
    assert outcomes[0]["actual_total_seconds"] == pytest.approx(20.0)

    # Hook lock-timeout fail-open path in hooks.py records missed_hook_lock_timeout when lock frees.
    from portula import hooks as hooks_mod

    def raise_lock_timeout(*args: object, **kwargs: object) -> dict[str, object]:
        raise PortulaError("state: timed out after 2s waiting for another portula process on store.lock")

    monkeypatch.setattr(hooks_mod, "_handle_session_start", raise_lock_timeout)
    out = hooks_mod.run_hook(
        "session-start",
        json.dumps({"session_id": "locked-sid", "cwd": str(repo)}),
        host="claude",
        now="2026-12-29T13:31:00Z",
        cwd=repo,
        env=clean_env(),
    )
    assert out == {}
    timeouts = store_b.list_ledger_events(anomaly_code="missed_hook_lock_timeout")
    assert len(timeouts) == 1
    assert timeouts[0]["node_id"] == "claude:locked-sid"
    assert timeouts[0]["source"] == "hook"

