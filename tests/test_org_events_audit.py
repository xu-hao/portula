"""Focused CLI and store tests for read-only `portula org events` and `portula org audit`."""

from __future__ import annotations

import io
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys

import pytest

from portula import process
from portula.cli import main as cli_main
from portula.config import load_config
from portula.store import BatonStore

_STRIP = ("PORTULA_", "CLAUDE_", "CODEX_", "AGY_", "ANTIGRAVITY_")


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


def store_for(repo: Path) -> BatonStore:
    return BatonStore(load_config(start_dir=repo).roots)


def _init_repo(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q", "-b", "main", str(path)], check=True)
    return path


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    return _init_repo(tmp_path / "repo")


def _pre_ledger_store(
    tmp_path: Path, *, dead_pid: int | None = None, state_dir: Path | None = None
) -> tuple[Path, BatonStore]:
    """Build a pre-ledger 0.5.0-style database without ledger_events/claims/outcomes."""
    legacy_repo = _init_repo(tmp_path / "legacy_repo")
    store = BatonStore(
        load_config(
            start_dir=legacy_repo,
            state_dir=str(state_dir) if state_dir is not None else None,
        ).roots
    )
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
            (t0, t1, str(legacy_repo)),
        )
        conn.executemany(
            "INSERT INTO org_nodes VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [
                ("baton:portfolio", None, "portfolio", None, "portfolio-coordinator",
                 "claude", "s-root", None, None, None, "active", "baton", t0, t1, None),
                ("worker:legacy", "baton:portfolio", "portfolio", "alpha", "leaf-worker",
                 "codex", "s-w1", None, dead_pid, "Legacy worker", "active", "cli", t0, t1, None),
            ],
        )
        conn.commit()
    finally:
        conn.close()
    return legacy_repo, store


def _spawn_reaped_dead_pid() -> int:
    proc = subprocess.Popen([sys.executable, "-c", ""])
    proc.wait(timeout=10)
    return proc.pid


def test_org_events_missing_and_legacy_stores_are_strictly_read_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    empty_repo = _init_repo(tmp_path / "empty_repo")
    empty_store = store_for(empty_repo)
    assert not empty_store.roots.state_root.exists()

    payload = run_json(["org", "events"], cwd=empty_repo)
    assert payload["format"] == "portula-ledger-v1"
    assert payload["capture_root"] == str(empty_store.roots.capture_root)
    assert payload["state_root"] == str(empty_store.roots.state_root)
    assert payload["head_seq"] == 0
    assert payload["events"] == []
    assert payload["filters"] == {
        "baton": None,
        "project": None,
        "node": None,
        "fiber": None,
        "since_seq": None,
        "limit": None,
        "violations": False,
    }
    assert not empty_store.roots.state_root.exists()

    code, out, err = run_cli(["org", "events"], cwd=empty_repo)
    assert (code, err) == (0, "")
    assert "(no ledger events)" in out
    assert not empty_store.roots.state_root.exists()

    # Audit on a missing store must also return empty residuals and create nothing.
    empty_audit = run_json(["org", "audit"], cwd=empty_repo)
    assert empty_audit["format"] == "portula-audit-v1"
    assert empty_audit["structure_residuals"] == {
        "total_events": 0,
        "allowed_events": 0,
        "violation_events": 0,
        "violation_rate": 0.0,
        "by_anomaly_code": {},
        "stale_dead_pid": {"count": 0, "nodes": []},
    }
    assert empty_audit["cost_residuals"]["handoffs"]["low_credit_rate"] == 0.0  # type: ignore[index]
    assert empty_audit["calibration_residuals"] == {
        "total_claims": 0,
        "scored_claims": 0,
        "pending_claims": 0,
        "cal": None,
        "bias": None,
        "flips": 0,
        "flip_rate": 0.0,
    }
    assert not empty_store.roots.state_root.exists()

    legacy_repo, legacy_store = _pre_ledger_store(tmp_path, dead_pid=None)
    before_bytes = legacy_store.db_path.read_bytes()
    legacy_payload = run_json(["org", "events"], cwd=legacy_repo)
    assert legacy_payload["format"] == "portula-ledger-v1"
    assert legacy_payload["head_seq"] == 0
    assert legacy_payload["events"] == []
    assert legacy_store.db_path.read_bytes() == before_bytes

    monkeypatch.setattr(process, "is_pid_alive", lambda pid: False)
    dead_state = tmp_path / "dead_state"
    legacy_dead_repo, legacy_dead_store = _pre_ledger_store(
        tmp_path / "dead", dead_pid=77777, state_dir=dead_state
    )
    before_dead = legacy_dead_store.db_path.read_bytes()
    legacy_audit = run_json(
        ["org", "audit", "--state-dir", str(dead_state)], cwd=legacy_dead_repo
    )
    assert legacy_audit["structure_residuals"]["total_events"] == 0  # type: ignore[index]
    assert legacy_audit["structure_residuals"]["stale_dead_pid"] == {  # type: ignore[index]
        "count": 1,
        "nodes": [
            {
                "node_id": "worker:legacy",
                "fiber_id": None,
                "pid": 77777,
                "status": "active",
                "role": "leaf-worker",
                "host": "codex",
                "label": "Legacy worker",
                "project": "alpha",
            }
        ],
    }
    assert legacy_dead_store.db_path.read_bytes() == before_dead


@pytest.mark.parametrize(
    "argv",
    [
        ["org", "events", "--since-seq", "-1"],
        ["org", "events", "--limit", "0"],
        ["org", "events", "--limit", "-3"],
        ["org", "events", "--baton", "bad baton"],
        ["org", "events", "--project", "bad project"],
        ["org", "events", "--node", "bad node"],
        ["org", "events", "--fiber", "bad fiber"],
        ["org", "audit", "--generation", "0"],
        ["org", "audit", "--generation", "-2"],
        ["org", "audit", "--baton", "bad baton"],
        ["org", "audit", "--project", "bad project"],
    ],
)
def test_org_events_and_audit_validate_arguments(repo: Path, argv: list[str]) -> None:
    code, out, err = run_cli(argv, cwd=repo)
    assert code == 1
    assert out == ""
    assert err.startswith("portula: ")
    assert not store_for(repo).roots.state_root.exists()


def test_org_events_filters_since_seq_limit_project_and_text_output(repo: Path) -> None:
    store = store_for(repo)
    store.start_baton(name="ops", host="claude", start_dir=repo, now="2026-12-29T10:00:00Z")
    store.start_baton(name="web", host="codex", start_dir=repo, now="2026-12-29T10:00:10Z")

    alpha_proj = store.upsert_org_node(
        node_id="proj:alpha",
        role="project-coordinator",
        parent_node_id="baton:ops",
        baton="ops",
        project="alpha",
        host="claude",
        now="2026-12-29T10:01:00Z",
    )
    alpha_leaf = store.upsert_org_node(
        node_id="leaf:alpha-1",
        role="leaf-worker",
        parent_node_id="proj:alpha",
        baton="ops",
        project="alpha",
        host="codex",
        now="2026-12-29T10:01:30Z",
    )
    # Deliberate violation: layer skip / recursive leaf delegation under leaf:alpha-1.
    store.upsert_org_node(
        node_id="leaf:alpha-bad",
        role="leaf-worker",
        parent_node_id="leaf:alpha-1",
        baton="ops",
        project="alpha",
        host="agy",
        raw_agent_type="custom",
        proc_ancestor_node_id="leaf:alpha-1",
        env_claimed_parent_id="baton:ops",
        env_claimed_role="project-coordinator",
        inherited_env_leak=True,
        now="2026-12-29T10:02:00Z",
    )
    store.update_org_node(
        "leaf:alpha-1",
        status="waiting",
        now="2026-12-29T10:02:30Z",
    )
    # Unrelated project beta on baton web.
    store.upsert_org_node(
        node_id="proj:beta",
        role="project-coordinator",
        parent_node_id="baton:web",
        baton="web",
        project="beta",
        host="codex",
        now="2026-12-29T10:03:00Z",
    )
    # Unassigned sibling under proj:alpha (inherit_parent_project=False) must NOT leak into --project alpha.
    unassigned = store.upsert_org_node(
        node_id="leaf:unassigned",
        role="leaf-worker",
        parent_node_id="proj:alpha",
        baton="ops",
        project=None,
        inherit_parent_project=False,
        host="codex",
        now="2026-12-29T10:03:05Z",
    )
    # Node born in alpha (detail_json carries project=alpha on fork) and later cleared:
    # its fork matches via detail_json, while its post-clear reconcile event does not.
    cleared = store.upsert_org_node(
        node_id="leaf:cleared",
        role="leaf-worker",
        parent_node_id="proj:alpha",
        baton="ops",
        project="alpha",
        host="codex",
        now="2026-12-29T10:03:10Z",
    )
    store.update_org_node("leaf:cleared", clear_project=True, now="2026-12-29T10:03:20Z")
    # Hook lock timeout event carrying project only in detail_json.
    timeout_ev = store.record_hook_lock_timeout(
        host="claude",
        session_id="s-timeout",
        baton="ops",
        detail={"project": "alpha", "note": "lock busy"},
        now="2026-12-29T10:04:00Z",
    )

    all_view = run_json(["org", "events"], cwd=repo)
    assert all_view["format"] == "portula-ledger-v1"
    all_events = all_view["events"]
    assert isinstance(all_events, list)
    head_seq = all_view["head_seq"]
    assert isinstance(head_seq, int)
    assert head_seq == all_events[-1]["seq"]
    assert [e["seq"] for e in all_events] == sorted(e["seq"] for e in all_events)

    # --baton
    web_view = run_json(["org", "events", "--baton", "web"], cwd=repo)
    assert web_view["head_seq"] == head_seq
    assert web_view["filters"]["baton"] == "web"  # type: ignore[index]
    assert {e["node_id"] for e in web_view["events"]} == {"baton:web", "proj:beta"}  # type: ignore[attr-defined]

    # --node
    node_view = run_json(["org", "events", "--node", "leaf:alpha-1"], cwd=repo)
    assert [e["event_type"] for e in node_view["events"]] == ["fiber.fork", "fiber.status"]  # type: ignore[attr-defined]

    # --fiber
    fiber_view = run_json(["org", "events", "--fiber", str(alpha_leaf["fiber_id"])], cwd=repo)
    assert [e["node_id"] for e in fiber_view["events"]] == ["leaf:alpha-1", "leaf:alpha-1"]  # type: ignore[attr-defined]

    # --project matches org_nodes.project and detail_json["project"], excludes beta and unassigned node.
    alpha_view = run_json(["org", "events", "--project", "alpha"], cwd=repo)
    alpha_nodes = {e["node_id"] for e in alpha_view["events"]}  # type: ignore[attr-defined]
    assert {"proj:alpha", "leaf:alpha-1", "leaf:alpha-bad"} <= alpha_nodes
    assert timeout_ev["seq"] in {e["seq"] for e in alpha_view["events"]}  # type: ignore[attr-defined]
    assert "proj:beta" not in alpha_nodes
    assert unassigned["node_id"] not in alpha_nodes
    cleared_events = [e["event_type"] for e in alpha_view["events"] if e["node_id"] == cleared["node_id"]]  # type: ignore[attr-defined]
    assert cleared_events == ["fiber.fork"]
    assert alpha_proj["node_id"] in alpha_nodes

    # --since-seq returns strictly seq > N while head_seq stays global max.
    cutoff = int(all_events[2]["seq"])
    since_view = run_json(["org", "events", "--since-seq", str(cutoff)], cwd=repo)
    assert since_view["head_seq"] == head_seq
    assert since_view["filters"]["since_seq"] == cutoff  # type: ignore[index]
    assert [e["seq"] for e in since_view["events"]] == [e["seq"] for e in all_events if e["seq"] > cutoff]  # type: ignore[attr-defined]

    # --violations
    viol_view = run_json(["org", "events", "--violations"], cwd=repo)
    assert viol_view["filters"]["violations"] is True  # type: ignore[index]
    viol_events = viol_view["events"]
    assert isinstance(viol_events, list)
    assert {e["anomaly_code"] for e in viol_events} == {"inherited_env_leak", "missed_hook_lock_timeout"}
    assert all(e["conformance"] == "violation" for e in viol_events)

    # --limit applied AFTER --project and --violations filtering (not before!).
    limited_viol = run_json(["org", "events", "--project", "alpha", "--violations", "--limit", "1"], cwd=repo)
    assert limited_viol["head_seq"] == head_seq
    assert len(limited_viol["events"]) == 1  # type: ignore[arg-type]
    assert limited_viol["events"][0]["anomaly_code"] == "inherited_env_leak"  # type: ignore[index]

    limited_alpha = run_json(["org", "events", "--project", "alpha", "--limit", "2"], cwd=repo)
    assert len(limited_alpha["events"]) == 2  # type: ignore[arg-type]
    assert limited_alpha["events"][0]["node_id"] == "proj:alpha"  # type: ignore[index]
    assert limited_alpha["events"][1]["node_id"] == "leaf:alpha-1"  # type: ignore[index]

    # Human text mode includes key event metadata and violation markers.
    code, text_out, err = run_cli(["org", "events", "--project", "alpha"], cwd=repo)
    assert (code, err) == (0, "")
    assert f"head_seq={head_seq}" in text_out
    assert "inherited_env_leak" in text_out
    assert "missed_hook_lock_timeout" in text_out
    assert "leaf:alpha-1" in text_out
    assert "60s" in text_out


def test_org_audit_residuals_exact_arithmetic_dead_pid_and_scoping(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = store_for(repo)
    dead_pid = _spawn_reaped_dead_pid()
    live_pid = os.getpid()

    # Baton ops (project-unassigned portfolio baton): start (gen 1) + low-credit (gen 2) + manual (gen 3).
    store.start_baton(name="ops", host="claude", start_dir=repo, session_id="s-ops-1", now="2026-12-29T10:00:00Z")
    store.handoff_baton(
        name="ops", to_host="codex", trigger="low-credit", reason="low headroom", now="2026-12-29T10:05:00Z"
    )
    store.handoff_baton(
        name="ops", to_host="agy", trigger="manual", reason="rotate", now="2026-12-29T10:10:00Z"
    )
    # Baton alpha-b assigned to project alpha: start (gen 1) + low-credit (gen 2).
    store.start_baton(name="alpha-b", host="claude", start_dir=repo, session_id="s-ab-1", now="2026-12-29T10:00:00Z")
    store.update_org_node("baton:alpha-b", project="alpha", now="2026-12-29T10:00:30Z")
    store.handoff_baton(
        name="alpha-b", to_host="codex", trigger="low-credit", reason="quota", now="2026-12-29T10:04:00Z"
    )

    # Project alpha coordinator (done) and two workers:
    # - w1 (tier 3, leaf-worker, codex): active 60s -> waiting 120s -> active 30s -> done (active=90s, waiting=120s).
    # - w2 (tier 3, leaf-worker, claude): active with REAL dead PID, failed after 45s.
    # - w3 (tier 3, reviewer, agy): active with REAL dead PID (must show in stale_dead_pid without mutation!).
    # - w4 (tier 3, leaf-worker, codex): waiting with live_pid (must NOT show in stale_dead_pid).
    # - w5 (tier 3, leaf-worker, codex): done with dead_pid (terminal -> must NOT show in stale_dead_pid).
    store.upsert_org_node(
        node_id="proj:alpha",
        role="project-coordinator",
        parent_node_id="baton:alpha-b",
        project="alpha",
        host="claude",
        now="2026-12-29T10:00:00Z",
    )
    w1 = store.upsert_org_node(
        node_id="leaf:w1",
        role="leaf-worker",
        parent_node_id="proj:alpha",
        project="alpha",
        host="codex",
        now="2026-12-29T10:00:00Z",
    )
    store.update_org_node("leaf:w1", status="waiting", now="2026-12-29T10:01:00Z")  # +60 active
    store.update_org_node("leaf:w1", status="active", now="2026-12-29T10:03:00Z")   # +120 waiting
    store.finish_org_node("leaf:w1", now="2026-12-29T10:03:30Z")                    # +30 active -> done

    w2 = store.upsert_org_node(
        node_id="leaf:w2",
        role="leaf-worker",
        parent_node_id="proj:alpha",
        project="alpha",
        host="claude",
        now="2026-12-29T10:00:00Z",
    )
    store.finish_org_node("leaf:w2", failed=True, now="2026-12-29T10:00:45Z")       # +45 active -> failed

    store.upsert_org_node(
        node_id="rev:dead",
        role="reviewer",
        parent_node_id="proj:alpha",
        project="alpha",
        host="agy",
        pid=dead_pid,
        label="Dead reviewer",
        now="2026-12-29T10:01:00Z",
    )
    store.upsert_org_node(
        node_id="leaf:live",
        role="leaf-worker",
        parent_node_id="proj:alpha",
        project="alpha",
        host="codex",
        status="waiting",
        pid=live_pid,
        now="2026-12-29T10:01:00Z",
    )
    store.upsert_org_node(
        node_id="leaf:done-dead",
        role="leaf-worker",
        parent_node_id="proj:alpha",
        project="alpha",
        host="codex",
        status="done",
        pid=dead_pid,
        now="2026-12-29T10:01:00Z",
    )

    # Deliberate violation on project alpha (inherited_env_leak).
    store.upsert_org_node(
        node_id="leaf:leak",
        role="leaf-worker",
        parent_node_id="proj:alpha",
        project="alpha",
        host="agy",
        inherited_env_leak=True,
        now="2026-12-29T10:02:00Z",
    )
    # Released baton on project beta.
    store.start_baton(name="beta-b", host="agy", start_dir=repo, now="2026-12-29T10:00:00Z")
    store.update_org_node("baton:beta-b", project="beta", now="2026-12-29T10:00:10Z")
    store.release_baton(name="beta-b", now="2026-12-29T10:05:00Z")

    # Calibration claims:
    # - c1 on w1 (done -> actual=1): p=0.8 -> residual=+0.2, |res|=0.2, flip=0
    # - c2 on w2 (failed -> actual=0): p=0.7 -> residual=-0.7, |res|=0.7, flip=1
    # - c3 pending on leaf:live (unscored)
    store.register_claim(
        claim_id="c1",
        fiber_id=str(w1["fiber_id"]),
        node_id="leaf:w1",
        project="alpha",
        p_success=0.8,
        expected_outcome="done",
        now="2026-12-29T10:00:05Z",
    )
    store.register_claim(
        claim_id="c2",
        fiber_id=str(w2["fiber_id"]),
        node_id="leaf:w2",
        project="alpha",
        p_success=0.7,
        expected_outcome="done",
        now="2026-12-29T10:00:05Z",
    )
    store.register_claim(
        claim_id="c3",
        node_id="leaf:live",
        project="alpha",
        p_success=0.6,
        expected_outcome="done",
        now="2026-12-29T10:01:05Z",
    )
    # Score c1 and c2 by re-finishing? No — claims must exist before retire! Let's register on fresh nodes.
    s1 = store.upsert_org_node(
        node_id="leaf:s1", role="leaf-worker", parent_node_id="proj:alpha", project="alpha",
        host="codex", now="2026-12-29T10:10:00Z",
    )
    s2 = store.upsert_org_node(
        node_id="leaf:s2", role="leaf-worker", parent_node_id="proj:alpha", project="alpha",
        host="claude", now="2026-12-29T10:10:00Z",
    )
    store.register_claim(claim_id="sc1", node_id="leaf:s1", p_success=0.8, now="2026-12-29T10:10:01Z")
    store.register_claim(claim_id="sc2", node_id="leaf:s2", p_success=0.7, now="2026-12-29T10:10:01Z")
    store.finish_org_node("leaf:s1", now="2026-12-29T10:10:10Z")              # +10 active, actual=1, res=+0.2, flip=0
    store.finish_org_node("leaf:s2", failed=True, now="2026-12-29T10:10:20Z") # +20 active, actual=0, res=-0.7, flip=1
    assert s1["fiber_id"] and s2["fiber_id"]

    # Snapshot exact DB bytes & state before audit to prove zero mutation.
    before_nodes = store.list_org_nodes()
    before_events = store.list_ledger_events()
    before_bytes = store.db_path.read_bytes()

    audit = run_json(["org", "audit"], cwd=repo)
    assert audit["format"] == "portula-audit-v1"
    # DB must remain strictly untouched (no status rewrite, no appended event).
    assert store.list_org_nodes() == before_nodes
    assert store.list_ledger_events() == before_events
    assert store.db_path.read_bytes() == before_bytes

    struct = audit["structure_residuals"]
    assert struct["violation_events"] == 1  # type: ignore[index]
    assert struct["by_anomaly_code"] == {"inherited_env_leak": 1}  # type: ignore[index]
    assert struct["total_events"] == struct["allowed_events"] + struct["violation_events"]  # type: ignore[index]
    assert struct["violation_rate"] == pytest.approx(1 / struct["total_events"])  # type: ignore[index]
    stale = struct["stale_dead_pid"]  # type: ignore[index]
    assert stale["count"] == 1
    assert stale["nodes"][0]["node_id"] == "rev:dead"
    assert stale["nodes"][0]["pid"] == dead_pid
    assert stale["nodes"][0]["status"] == "active"
    assert stale["nodes"][0]["role"] == "reviewer"
    assert stale["nodes"][0]["host"] == "agy"
    assert stale["nodes"][0]["label"] == "Dead reviewer"
    assert stale["nodes"][0]["project"] == "alpha"

    # Global handoffs: ops(start, low-credit, manual)=3, alpha-b(start, low-credit)=2, beta-b(start)=1 -> 2/6.
    handoffs = audit["cost_residuals"]["handoffs"]  # type: ignore[index]
    assert handoffs["total"] == 6
    assert handoffs["low_credit"] == 2
    assert handoffs["low_credit_rate"] == pytest.approx(2 / 6)

    # Scoped to --project alpha: exact active/waiting seconds, terminal outcomes, handoffs, calibration.
    alpha_audit = run_json(["org", "audit", "--project", "alpha"], cwd=repo)
    cost = alpha_audit["cost_residuals"]
    # w1: 90 active + 120 waiting (codex)
    # w2: 45 active (claude)
    # s1: 10 active (codex)
    # s2: 20 active (claude)
    # baton:alpha-b: org_nodes status active from 10:00:00 -> 10:00:30 reconcile (+30 active on claude, tier 0)
    #                then baton.handoff from pending_launch at 10:04:00 (excluded from active/waiting)
    assert cost["active_seconds"] == pytest.approx(195.0)  # type: ignore[index]
    assert cost["waiting_seconds"] == pytest.approx(120.0)  # type: ignore[index]
    assert cost["by_tier"]["0"] == {"active_seconds": pytest.approx(30.0), "waiting_seconds": pytest.approx(0.0)}  # type: ignore[index]
    assert cost["by_tier"]["3"] == {"active_seconds": pytest.approx(165.0), "waiting_seconds": pytest.approx(120.0)}  # type: ignore[index]
    assert cost["by_role"]["portfolio-coordinator"] == {"active_seconds": pytest.approx(30.0), "waiting_seconds": pytest.approx(0.0)}  # type: ignore[index]
    assert cost["by_role"]["leaf-worker"] == {"active_seconds": pytest.approx(165.0), "waiting_seconds": pytest.approx(120.0)}  # type: ignore[index]
    assert cost["by_host"]["codex"] == {"active_seconds": pytest.approx(100.0), "waiting_seconds": pytest.approx(120.0)}  # type: ignore[index]
    assert cost["by_host"]["claude"] == {"active_seconds": pytest.approx(95.0), "waiting_seconds": pytest.approx(0.0)}  # type: ignore[index]
    assert cost["terminal_outcomes"] == {"done": 3, "failed": 2, "released": 0, "total": 5}  # type: ignore[index]
    # Only alpha-b belongs to project alpha (ops has project=None, beta-b has project=beta).
    assert alpha_audit["cost_residuals"]["handoffs"]["total"] == 2  # type: ignore[index]
    assert alpha_audit["cost_residuals"]["handoffs"]["low_credit"] == 1  # type: ignore[index]
    assert alpha_audit["cost_residuals"]["handoffs"]["low_credit_rate"] == pytest.approx(0.5)  # type: ignore[index]

    cal = alpha_audit["calibration_residuals"]
    # sc1 (+0.2, |0.2|, flip=0), sc2 (-0.7, |0.7|, flip=1); c1, c2, c3 are unscored/pending.
    assert cal["scored_claims"] == 2  # type: ignore[index]
    assert cal["pending_claims"] == 3  # type: ignore[index]
    assert cal["total_claims"] == 5  # type: ignore[index]
    assert cal["cal"] == pytest.approx(0.45)  # type: ignore[index]
    assert cal["bias"] == pytest.approx(-0.25)  # type: ignore[index]
    assert cal["flips"] == 1  # type: ignore[index]
    assert cal["flip_rate"] == pytest.approx(0.5)  # type: ignore[index]

    # Scoped to --baton ops --generation 2: only generation 2 events & handoffs.
    gen2 = run_json(["org", "audit", "--baton", "ops", "--generation", "2"], cwd=repo)
    assert gen2["filters"] == {"baton": "ops", "project": None, "generation": 2}
    assert gen2["cost_residuals"]["handoffs"]["total"] == 1  # type: ignore[index]
    assert gen2["cost_residuals"]["handoffs"]["low_credit"] == 1  # type: ignore[index]
    assert gen2["cost_residuals"]["handoffs"]["low_credit_rate"] == pytest.approx(1.0)  # type: ignore[index]
    assert gen2["structure_residuals"]["total_events"] == 1  # type: ignore[index]

    # Human text mode prints all 3 sections cleanly.
    code, text_out, err = run_cli(["org", "audit", "--project", "alpha"], cwd=repo)
    assert (code, err) == (0, "")
    assert "structure_residuals" in text_out
    assert "inherited_env_leak" in text_out
    assert "stale_dead_pid: 1" in text_out
    assert "rev:dead" in text_out
    assert "cost_residuals" in text_out
    assert "calibration_residuals" in text_out
    assert "cal=" in text_out and "bias=" in text_out and "flips=1" in text_out

    # Ensure monkeypatched is_pid_alive is respected when checking stale_dead_pid.
    monkeypatch.setattr(process, "is_pid_alive", lambda pid: True)
    all_live = run_json(["org", "audit", "--project", "alpha"], cwd=repo)
    assert all_live["structure_residuals"]["stale_dead_pid"] == {"count": 0, "nodes": []}  # type: ignore[index]


def test_org_events_and_audit_are_stdlib_only(repo: Path) -> None:
    if sys.platform == "win32":
        python_flag = "-I"
        source_path_setup = ""
    else:
        python_flag = "-P"
        src_dir = str(Path(__file__).resolve().parents[1] / "src")
        source_path_setup = f"sys.path.insert(0, {src_dir!r}); "
    script = (
        f"import sys; {source_path_setup}sys.modules['textual'] = None; "
        "from pathlib import Path; import io; "
        "from portula.cli import main; "
        "out = io.StringIO(); "
        f"rc1 = main(['org', 'events', '--json'], stdout=out, stderr=io.StringIO(), cwd=Path({str(repo)!r})); "
        f"rc2 = main(['org', 'audit', '--json'], stdout=io.StringIO(), stderr=io.StringIO(), cwd=Path({str(repo)!r})); "
        "assert rc1 == 0 and rc2 == 0"
    )
    proc = subprocess.run([sys.executable, python_flag, "-c", script], capture_output=True, text=True, check=False)
    assert proc.returncode == 0, proc.stderr


def _snapshot_store_dir(folder: Path) -> dict[str, tuple[object, ...]] | None:
    if not folder.exists():
        return None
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


_WAL_PRE_LEDGER_WRITER = """
import os, sqlite3, sys
conn = sqlite3.connect(sys.argv[1], isolation_level=None)
conn.execute("PRAGMA journal_mode = WAL")
conn.execute("PRAGMA wal_autocheckpoint = 0")
conn.execute(
    "INSERT INTO org_nodes VALUES ("
    "'worker:wal-unckpt', 'baton:portfolio', 'portfolio', 'alpha', 'leaf-worker', "
    "'codex', 's-wal', NULL, NULL, 'Uncheckpointed WAL worker', 'active', 'cli', "
    "'2026-12-28T10:06:00Z', '2026-12-28T10:06:00Z', NULL)"
)
os._exit(0)
"""


_WAL_LEDGER_WRITER = """
import os, sqlite3, sys
conn = sqlite3.connect(sys.argv[1], isolation_level=None)
conn.execute("PRAGMA journal_mode = WAL")
conn.execute("PRAGMA wal_autocheckpoint = 0")
conn.execute(
    "INSERT INTO ledger_events ("
    "recorded_at, policy_epoch_id, baton, baton_generation, tier, fiber_id, node_id, "
    "fiber_kind, event_type, trigger, source, host, conformance"
    ") VALUES ("
    "'2026-12-29T10:05:00Z', 1, 'ops', NULL, 3, 'fib-999-deadbeef', 'leaf:wal', "
    "'delegated', 'fiber.fork', 'cli.org_register', 'cli', 'codex', 'allowed')"
)
os._exit(0)
"""


def test_org_events_audit_and_store_readers_never_touch_wal_or_shm_sidecars(
    tmp_path: Path,
) -> None:
    # 1. Missing store: CLI and direct BatonStore snapshot readers create nothing.
    missing_repo = _init_repo(tmp_path / "missing_repo")
    missing_store = store_for(missing_repo)
    assert _snapshot_store_dir(missing_store.roots.state_root) is None
    assert missing_store.read_ledger_events_snapshot() == (0, [])
    assert missing_store.read_audit_snapshot()["events"] == []
    snap_missing, events_missing = missing_store.read_snapshot_with_events()
    assert snap_missing.org_nodes == [] and events_missing == []
    assert _snapshot_store_dir(missing_store.roots.state_root) is None

    # 2a. Pre-ledger WAL database cleanly closed (no -wal/-shm files on disk):
    # mode=ro without untouched=True creates/modifies -shm sidecar; readers must leave dir untouched.
    pre_closed_state = tmp_path / "pre_closed_state"
    pre_closed_repo, pre_closed_store = _pre_ledger_store(
        tmp_path / "pre_closed", dead_pid=None, state_dir=pre_closed_state
    )
    conn = sqlite3.connect(pre_closed_store.db_path)
    try:
        conn.execute("PRAGMA journal_mode = WAL")
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    finally:
        conn.close()
    for suffix in ("-wal", "-shm"):
        pre_closed_store.db_path.with_name(pre_closed_store.db_path.name + suffix).unlink(
            missing_ok=True
        )
    before_pre_closed = _snapshot_store_dir(pre_closed_state)
    assert before_pre_closed is not None
    assert "portula.sqlite3-shm" not in before_pre_closed
    assert "portula.sqlite3-wal" not in before_pre_closed

    assert pre_closed_store.read_ledger_events_snapshot() == (0, [])
    assert _snapshot_store_dir(pre_closed_state) == before_pre_closed
    assert pre_closed_store.read_audit_snapshot()["events"] == []
    assert _snapshot_store_dir(pre_closed_state) == before_pre_closed
    snap_pc, events_pc = pre_closed_store.read_snapshot_with_events()
    assert len(snap_pc.org_nodes) == 2 and events_pc == []
    assert _snapshot_store_dir(pre_closed_state) == before_pre_closed
    assert run_json(["org", "events", "--state-dir", str(pre_closed_state)], cwd=pre_closed_repo)["events"] == []
    assert _snapshot_store_dir(pre_closed_state) == before_pre_closed
    assert run_json(["org", "audit", "--state-dir", str(pre_closed_state)], cwd=pre_closed_repo)["structure_residuals"]["total_events"] == 0  # type: ignore[index]
    assert _snapshot_store_dir(pre_closed_state) == before_pre_closed

    # 2b. Pre-ledger WAL database with uncheckpointed -wal and -shm sidecars:
    # must observe uncheckpointed WAL rows while keeping -wal/-shm and dir byte-identical.
    pre_wal_state = tmp_path / "pre_wal_state"
    pre_wal_repo, pre_wal_store = _pre_ledger_store(
        tmp_path / "pre_wal", dead_pid=None, state_dir=pre_wal_state
    )
    subprocess.run(
        [sys.executable, "-c", _WAL_PRE_LEDGER_WRITER, str(pre_wal_store.db_path)],
        check=True,
    )
    wal_path = pre_wal_store.db_path.with_name(pre_wal_store.db_path.name + "-wal")
    shm_path = pre_wal_store.db_path.with_name(pre_wal_store.db_path.name + "-shm")
    assert wal_path.stat().st_size > 0
    assert shm_path.exists()
    before_pre_wal = _snapshot_store_dir(pre_wal_state)

    assert pre_wal_store.read_ledger_events_snapshot() == (0, [])
    assert _snapshot_store_dir(pre_wal_state) == before_pre_wal
    audit_pw = pre_wal_store.read_audit_snapshot()
    assert any(n["node_id"] == "worker:wal-unckpt" for n in audit_pw["snapshot"].org_nodes)  # type: ignore[attr-defined]
    assert _snapshot_store_dir(pre_wal_state) == before_pre_wal
    snap_pw, _ = pre_wal_store.read_snapshot_with_events()
    assert any(n["node_id"] == "worker:wal-unckpt" for n in snap_pw.org_nodes)
    assert _snapshot_store_dir(pre_wal_state) == before_pre_wal
    assert run_json(["org", "events", "--state-dir", str(pre_wal_state)], cwd=pre_wal_repo)["head_seq"] == 0
    assert _snapshot_store_dir(pre_wal_state) == before_pre_wal
    assert run_json(["org", "audit", "--state-dir", str(pre_wal_state)], cwd=pre_wal_repo)["structure_residuals"]["total_events"] == 0  # type: ignore[index]
    assert _snapshot_store_dir(pre_wal_state) == before_pre_wal

    # 3. Ledger-enabled WAL database (both with uncheckpointed -wal/-shm and cleanly closed).
    ledger_repo = _init_repo(tmp_path / "ledger_repo")
    ledger_store = store_for(ledger_repo)
    ledger_store.start_baton(
        name="ops", host="claude", start_dir=ledger_repo, status="active", now="2026-12-29T10:00:00Z"
    )
    ledger_store.register_claim(
        claim_id="clm-wal", node_id="baton:ops", p_success=0.8, now="2026-12-29T10:00:05Z"
    )
    conn = sqlite3.connect(ledger_store.db_path)
    try:
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    finally:
        conn.close()
    for suffix in ("-wal", "-shm"):
        ledger_store.db_path.with_name(ledger_store.db_path.name + suffix).unlink(missing_ok=True)
    before_ledger_closed = _snapshot_store_dir(ledger_store.roots.state_root)
    assert "portula.sqlite3-shm" not in before_ledger_closed  # type: ignore[operator]

    assert ledger_store.read_ledger_events_snapshot()[0] >= 1
    assert _snapshot_store_dir(ledger_store.roots.state_root) == before_ledger_closed
    assert ledger_store.read_audit_snapshot()["claims"][0]["claim_id"] == "clm-wal"  # type: ignore[index]
    assert _snapshot_store_dir(ledger_store.roots.state_root) == before_ledger_closed
    assert len(ledger_store.read_snapshot_with_events()[1]) >= 1
    assert _snapshot_store_dir(ledger_store.roots.state_root) == before_ledger_closed
    assert run_json(["org", "events"], cwd=ledger_repo)["head_seq"] >= 1
    assert _snapshot_store_dir(ledger_store.roots.state_root) == before_ledger_closed
    assert run_json(["org", "audit"], cwd=ledger_repo)["calibration_residuals"]["total_claims"] == 1  # type: ignore[index]
    assert _snapshot_store_dir(ledger_store.roots.state_root) == before_ledger_closed

    subprocess.run(
        [sys.executable, "-c", _WAL_LEDGER_WRITER, str(ledger_store.db_path)],
        check=True,
    )
    assert ledger_store.db_path.with_name(ledger_store.db_path.name + "-wal").stat().st_size > 0
    assert ledger_store.db_path.with_name(ledger_store.db_path.name + "-shm").exists()
    before_ledger_wal = _snapshot_store_dir(ledger_store.roots.state_root)

    head_wal, ev_wal = ledger_store.read_ledger_events_snapshot()
    assert any(e["node_id"] == "leaf:wal" for e in ev_wal) and head_wal >= 2
    assert _snapshot_store_dir(ledger_store.roots.state_root) == before_ledger_wal
    audit_wal = ledger_store.read_audit_snapshot()
    assert any(e["node_id"] == "leaf:wal" for e in audit_wal["events"])  # type: ignore[attr-defined]
    assert _snapshot_store_dir(ledger_store.roots.state_root) == before_ledger_wal
    _, ev_tui = ledger_store.read_snapshot_with_events()
    assert any(e["node_id"] == "leaf:wal" for e in ev_tui)
    assert _snapshot_store_dir(ledger_store.roots.state_root) == before_ledger_wal
    cli_ev = run_json(["org", "events"], cwd=ledger_repo)
    assert any(e["node_id"] == "leaf:wal" for e in cli_ev["events"])  # type: ignore[attr-defined]
    assert _snapshot_store_dir(ledger_store.roots.state_root) == before_ledger_wal
    cli_audit = run_json(["org", "audit"], cwd=ledger_repo)
    assert cli_audit["structure_residuals"]["total_events"] == len(ev_wal)  # type: ignore[index]
    assert _snapshot_store_dir(ledger_store.roots.state_root) == before_ledger_wal


def test_org_audit_generation_preserves_predecessor_host_role_and_status(repo: Path) -> None:
    store = store_for(repo)
    # Baton ops:
    # - gen 1: active on claude for 60s -> handoff to codex (gen 2, step=60s)
    # - gen 2: pending_launch 15s (excluded), active on codex for 45s -> handoff to agy (gen 3, step=45s)
    # - gen 3: pending_launch 10s (excluded), active on agy for 30s -> release (gen 3, step=30s)
    store.start_baton(
        name="ops", host="claude", start_dir=repo, session_id="s-1", status="active",
        now="2026-12-29T10:00:00Z",
    )
    store.handoff_baton(
        name="ops", to_host="codex", trigger="low-credit", reason="quota", now="2026-12-29T10:01:00Z",
    )
    store.activate_baton(
        name="ops", expected_generation=2, session_id="s-2", now="2026-12-29T10:01:15Z",
    )
    store.handoff_baton(
        name="ops", to_host="agy", trigger="manual", reason="rotate", now="2026-12-29T10:02:00Z",
    )
    store.activate_baton(
        name="ops", expected_generation=3, session_id="s-3", now="2026-12-29T10:02:10Z",
    )
    store.release_baton(name="ops", now="2026-12-29T10:02:40Z")

    unfiltered = run_json(["org", "audit", "--baton", "ops"], cwd=repo)
    assert unfiltered["cost_residuals"]["active_seconds"] == pytest.approx(135.0)  # type: ignore[index]
    assert unfiltered["cost_residuals"]["by_host"] == {  # type: ignore[index]
        "agy": {"active_seconds": pytest.approx(30.0), "waiting_seconds": pytest.approx(0.0)},
        "claude": {"active_seconds": pytest.approx(60.0), "waiting_seconds": pytest.approx(0.0)},
        "codex": {"active_seconds": pytest.approx(45.0), "waiting_seconds": pytest.approx(0.0)},
    }

    gen2 = run_json(["org", "audit", "--baton", "ops", "--generation", "2"], cwd=repo)
    assert gen2["cost_residuals"]["active_seconds"] == pytest.approx(60.0)  # type: ignore[index]
    assert gen2["cost_residuals"]["waiting_seconds"] == pytest.approx(0.0)  # type: ignore[index]
    assert gen2["cost_residuals"]["by_host"] == {  # type: ignore[index]
        "claude": {"active_seconds": pytest.approx(60.0), "waiting_seconds": pytest.approx(0.0)},
    }
    assert gen2["cost_residuals"]["by_role"] == {  # type: ignore[index]
        "portfolio-coordinator": {"active_seconds": pytest.approx(60.0), "waiting_seconds": pytest.approx(0.0)},
    }
    assert gen2["cost_residuals"]["by_tier"] == {  # type: ignore[index]
        "0": {"active_seconds": pytest.approx(60.0), "waiting_seconds": pytest.approx(0.0)},
    }

    gen3 = run_json(["org", "audit", "--baton", "ops", "--generation", "3"], cwd=repo)
    assert gen3["cost_residuals"]["active_seconds"] == pytest.approx(75.0)  # type: ignore[index]
    assert gen3["cost_residuals"]["by_host"] == {  # type: ignore[index]
        "agy": {"active_seconds": pytest.approx(30.0), "waiting_seconds": pytest.approx(0.0)},
        "codex": {"active_seconds": pytest.approx(45.0), "waiting_seconds": pytest.approx(0.0)},
    }

    # Override changing host, role, and tier across generation boundary:
    # gen 1: claude portfolio-coordinator (tier 0) active 50s
    # gen 2: baton.override -> codex project-coordinator (tier 1) active 20s -> release
    store.start_baton(
        name="ovr", host="claude", role="portfolio-coordinator", start_dir=repo,
        status="active", now="2026-12-29T11:00:00Z",
    )
    store.start_baton(
        name="ovr", host="codex", role="project-coordinator", start_dir=repo,
        status="active", force_new=True, now="2026-12-29T11:00:50Z",
    )
    store.release_baton(name="ovr", now="2026-12-29T11:01:10Z")

    ovr_gen2 = run_json(["org", "audit", "--baton", "ovr", "--generation", "2"], cwd=repo)
    assert ovr_gen2["cost_residuals"]["by_host"] == {  # type: ignore[index]
        "claude": {"active_seconds": pytest.approx(50.0), "waiting_seconds": pytest.approx(0.0)},
        "codex": {"active_seconds": pytest.approx(20.0), "waiting_seconds": pytest.approx(0.0)},
    }
    assert ovr_gen2["cost_residuals"]["by_role"] == {  # type: ignore[index]
        "portfolio-coordinator": {"active_seconds": pytest.approx(50.0), "waiting_seconds": pytest.approx(0.0)},
        "project-coordinator": {"active_seconds": pytest.approx(20.0), "waiting_seconds": pytest.approx(0.0)},
    }
    assert ovr_gen2["cost_residuals"]["by_tier"] == {  # type: ignore[index]
        "0": {"active_seconds": pytest.approx(50.0), "waiting_seconds": pytest.approx(0.0)},
        "1": {"active_seconds": pytest.approx(20.0), "waiting_seconds": pytest.approx(0.0)},
    }


def test_org_audit_generation_isolates_claims_and_outcomes_across_handoffs(repo: Path) -> None:
    store = store_for(repo)
    store.start_baton(
        name="ops", host="claude", start_dir=repo, status="active", now="2026-12-29T10:00:00Z"
    )
    baton_node = store.get_org_node("baton:ops")
    assert baton_node is not None and baton_node["fiber_id"] is not None
    baton_fiber = str(baton_node["fiber_id"])

    # Generation 1 claim on persistent baton fiber + child fiber created in gen 1.
    c1 = store.register_claim(
        claim_id="baton-g1",
        node_id="baton:ops",
        expected_outcome="released",
        p_success=0.8,
        now="2026-12-29T10:00:10Z",
    )
    store.upsert_org_node(
        node_id="proj:alpha",
        role="project-coordinator",
        parent_node_id="baton:ops",
        project="alpha",
        host="claude",
        now="2026-12-29T10:00:15Z",
    )
    store.upsert_org_node(
        node_id="leaf:g1",
        role="leaf-worker",
        parent_node_id="proj:alpha",
        project="alpha",
        host="codex",
        now="2026-12-29T10:00:20Z",
    )
    store.register_claim(
        claim_id="child-g1",
        node_id="leaf:g1",
        p_success=0.9,
        now="2026-12-29T10:00:25Z",
    )
    store.finish_org_node("leaf:g1", now="2026-12-29T10:00:35Z")

    # Generation 2 claim on the SAME persistent baton fiber + child fiber in gen 2.
    store.handoff_baton(
        name="ops", to_host="codex", trigger="low-credit", now="2026-12-29T10:01:00Z"
    )
    store.activate_baton(
        name="ops", expected_generation=2, session_id="s-2", now="2026-12-29T10:01:05Z"
    )
    c2 = store.register_claim(
        claim_id="baton-g2",
        node_id="baton:ops",
        expected_outcome="released",
        p_success=0.4,
        now="2026-12-29T10:01:10Z",
    )
    store.upsert_org_node(
        node_id="leaf:g2",
        role="leaf-worker",
        parent_node_id="proj:alpha",
        project="alpha",
        host="codex",
        now="2026-12-29T10:01:20Z",
    )
    store.register_claim(
        claim_id="child-g2",
        node_id="leaf:g2",
        p_success=0.2,
        now="2026-12-29T10:01:25Z",
    )
    store.finish_org_node("leaf:g2", failed=True, now="2026-12-29T10:01:35Z")

    # Generation 3 claim registered via fiber_id (still same persistent baton fiber) + pending child.
    store.handoff_baton(
        name="ops", to_host="agy", trigger="manual", now="2026-12-29T10:02:00Z"
    )
    store.activate_baton(
        name="ops", expected_generation=3, session_id="s-3", now="2026-12-29T10:02:05Z"
    )
    c3 = store.register_claim(
        claim_id="baton-g3",
        fiber_id=baton_fiber,
        expected_outcome="done",
        p_success=0.9,
        now="2026-12-29T10:02:10Z",
    )
    store.upsert_org_node(
        node_id="leaf:g3",
        role="leaf-worker",
        parent_node_id="proj:alpha",
        project="alpha",
        host="agy",
        now="2026-12-29T10:02:20Z",
    )
    store.register_claim(
        claim_id="child-g3",
        node_id="leaf:g3",
        p_success=0.6,
        now="2026-12-29T10:02:25Z",
    )

    assert c1["fiber_id"] == c2["fiber_id"] == c3["fiber_id"] == baton_fiber

    # Before release: each generation sees ONLY its own pending baton claim (never gen 3 in gen 1/2!).
    for gen in (1, 2, 3):
        scoped_before = run_json(["org", "audit", "--baton", "ops", "--generation", str(gen)], cwd=repo)
        assert scoped_before["calibration_residuals"] == {
            "total_claims": 1,
            "scored_claims": 0,
            "pending_claims": 1,
            "cal": None,
            "bias": None,
            "flips": 0,
            "flip_rate": 0.0,
        }

    # Release scores baton-g1 (cal=0.8, bias=-0.8, flip=1), baton-g2 (cal=0.4, bias=-0.4, flip=0),
    # and baton-g3 (cal=0.9, bias=-0.9, flip=1). Each generation's outcomes stay strictly isolated.
    store.release_baton(name="ops", now="2026-12-29T10:03:00Z")

    for gen, exp_cal, exp_bias, exp_flips in (
        (1, 0.8, -0.8, 1),
        (2, 0.4, -0.4, 0),
        (3, 0.9, -0.9, 1),
    ):
        for argv in (
            ["org", "audit", "--baton", "ops", "--generation", str(gen)],
            ["org", "audit", "--generation", str(gen)],
        ):
            cal = run_json(argv, cwd=repo)["calibration_residuals"]
            assert cal["total_claims"] == 1  # type: ignore[index]
            assert cal["scored_claims"] == 1  # type: ignore[index]
            assert cal["pending_claims"] == 0  # type: ignore[index]
            assert cal["cal"] == pytest.approx(exp_cal)  # type: ignore[index]
            assert cal["bias"] == pytest.approx(exp_bias)  # type: ignore[index]
            assert cal["flips"] == exp_flips  # type: ignore[index]
            assert cal["flip_rate"] == pytest.approx(float(exp_flips))  # type: ignore[index]

    # Restarting released baton allocates a new fiber_id at generation 4; gen 1..3 remain untouched.
    store.start_baton(
        name="ops", host="claude", start_dir=repo, status="active", force_new=True,
        now="2026-12-29T10:04:00Z",
    )
    store.register_claim(
        claim_id="baton-g4", node_id="baton:ops", p_success=0.7, now="2026-12-29T10:04:10Z"
    )
    assert run_json(["org", "audit", "--baton", "ops", "--generation", "1"], cwd=repo)["calibration_residuals"]["total_claims"] == 1  # type: ignore[index]
    assert run_json(["org", "audit", "--baton", "ops", "--generation", "4"], cwd=repo)["calibration_residuals"] == {
        "total_claims": 1,
        "scored_claims": 0,
        "pending_claims": 1,
        "cal": None,
        "bias": None,
        "flips": 0,
        "flip_rate": 0.0,
    }
    # Unfiltered --baton ops still covers all 7 claims (4 baton + 3 child).
    full_ops = run_json(["org", "audit", "--baton", "ops"], cwd=repo)["calibration_residuals"]
    assert full_ops["total_claims"] == 7  # type: ignore[index]
    assert full_ops["scored_claims"] == 5  # type: ignore[index]
    assert full_ops["pending_claims"] == 2  # type: ignore[index]

    # Legacy/direct claim rows without detail_json["baton_generation"] also resolve strictly
    # via the (fiber_id, baton_generation) chronological window.
    store.start_baton(
        name="win", host="claude", start_dir=repo, status="active", now="2026-12-29T11:00:00Z"
    )
    win_node = store.get_org_node("baton:win")
    assert win_node is not None and win_node["fiber_id"] is not None
    win_fiber = str(win_node["fiber_id"])
    store.handoff_baton(name="win", to_host="codex", trigger="manual", now="2026-12-29T11:01:00Z")
    store.handoff_baton(name="win", to_host="agy", trigger="manual", now="2026-12-29T11:02:00Z")
    with store.write_transaction() as conn:
        conn.execute(
            """
            INSERT INTO ledger_claims (
                claim_id, fiber_id, node_id, expected_outcome, p_success,
                source, detail_json, created_at
            ) VALUES ('win-g2-nodetail', ?, 'baton:win', 'done', 0.65, 'cli', NULL, '2026-12-29T11:01:20Z')
            """,
            (win_fiber,),
        )
    assert run_json(["org", "audit", "--baton", "win", "--generation", "1"], cwd=repo)["calibration_residuals"]["total_claims"] == 0  # type: ignore[index]
    assert run_json(["org", "audit", "--baton", "win", "--generation", "2"], cwd=repo)["calibration_residuals"]["total_claims"] == 1  # type: ignore[index]
    assert run_json(["org", "audit", "--baton", "win", "--generation", "3"], cwd=repo)["calibration_residuals"]["total_claims"] == 0  # type: ignore[index]
