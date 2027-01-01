"""Recompute every table and numeric claim in docs/causal-ledger.md against live portula code."""

from __future__ import annotations

import ast
import io
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys

import pytest

from portula import hooks, ledger, org, process
from portula.cli import main as cli_main
from portula.config import CoordConfig, load_config
from portula.coord import build_baton_env_vars
from portula.store import BatonStore

ROOT = Path(__file__).resolve().parents[1]
DOCS = ROOT / "docs"
REPORT = DOCS / "causal-ledger.md"
CONF_PY = DOCS / "conf.py"
DOCS_INDEX = DOCS / "index.md"
DOCS_CLI = DOCS / "cli.md"
README = ROOT / "README.md"
CHANGELOG = ROOT / "CHANGELOG.md"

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


def store_for(
    repo: Path, *, coord: CoordConfig | None = None, state_dir: Path | None = None
) -> BatonStore:
    cfg = load_config(
        start_dir=repo,
        state_dir=str(state_dir) if state_dir is not None else None,
    )
    return BatonStore(cfg.roots, coord=coord if coord is not None else cfg.coord)


def _init_repo(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q", "-b", "main", str(path)], check=True)
    return path


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    return _init_repo(tmp_path / "repo")


class FakeProc:
    """Synthetic ``/proc`` hierarchy for deterministic lineage and liveness checks."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.root.mkdir(parents=True, exist_ok=True)

    def add(
        self,
        pid: int,
        ppid: int,
        *,
        state: str = "S",
        comm: str = "agent",
        argv: tuple[str, ...] = (),
        pgrp: int | None = None,
    ) -> Path:
        entry = self.root / str(pid)
        entry.mkdir(parents=True, exist_ok=True)
        grp = pid if pgrp is None else pgrp
        (entry / "stat").write_text(
            f"{pid} ({comm}) {state} {ppid} {grp} {grp} 0\n",
            encoding="utf-8",
        )
        if argv:
            (entry / "cmdline").write_bytes(b"\0".join(a.encode("utf-8") for a in argv) + b"\0")
        return entry


def table(header: str) -> list[list[str]]:
    """Return rows below the Markdown table whose header starts with ``| <header> |``."""
    assert REPORT.is_file(), f"missing report: {REPORT}"
    lines = iter(REPORT.read_text(encoding="utf-8").splitlines())
    try:
        next(line for line in lines if line.startswith(f"| {header} |"))
    except StopIteration as exc:
        raise AssertionError(f"table starting with '| {header} |' not found in {REPORT}") from exc
    next(lines)  # separator row
    rows: list[list[str]] = []
    for line in lines:
        if not line.startswith("|"):
            break
        rows.append([cell.strip().replace("`", "") for cell in line.strip("|").split("|")])
    assert rows, f"table '{header}' has no data rows"
    return rows


def _snapshot_dir(folder: Path) -> dict[str, tuple[object, ...]] | None:
    if not folder.exists():
        return None
    snap: dict[str, tuple[object, ...]] = {}
    for path in (folder, *sorted(folder.rglob("*"))):
        info = path.lstat()
        content = path.read_bytes() if path.is_file() else b""
        snap[str(path.relative_to(folder))] = (
            info.st_ino,
            oct(info.st_mode),
            info.st_size,
            info.st_mtime_ns,
            info.st_ctime_ns,
            content,
        )
    return snap


def _pre_ledger_store(tmp_path: Path, *, state_dir: Path | None = None) -> tuple[Path, BatonStore]:
    """Create a 3-row pre-ledger WAL database without ledger tables or fiber_id."""
    legacy_repo = _init_repo(tmp_path / "legacy_repo")
    store = store_for(legacy_repo, state_dir=state_dir)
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
                (
                    "baton:portfolio", None, "portfolio", None, "portfolio-coordinator",
                    "claude", "s-root", None, None, None, "active", "baton", t0, t1, None,
                ),
                (
                    "proj:billing", "baton:portfolio", "portfolio", "billing-api", "project-coordinator",
                    "codex", "s-proj", None, 401, "Billing API", "active", "cli", t0, t1, None,
                ),
                (
                    "worker:1", "proj:billing", "portfolio", "billing-api", "leaf-worker",
                    "claude", "s-w1", None, 402, "Worker 1", "done", "hook", t0, t1, t1,
                ),
            ],
        )
        conn.commit()
    finally:
        conn.close()
    return legacy_repo, store


_WAL_LEGACY_WRITER = """
import os, sqlite3, sys
conn = sqlite3.connect(sys.argv[1], isolation_level=None)
conn.execute("PRAGMA journal_mode = WAL")
conn.execute("PRAGMA wal_autocheckpoint = 0")
conn.execute(
    "UPDATE org_nodes SET label = 'Billing API (WAL)' WHERE node_id = 'proj:billing'"
)
os._exit(0)
"""


# ---------------------------------------------------------------------------
# 1. Sphinx configuration, navigation links, and self-containment hygiene
# ---------------------------------------------------------------------------


def test_sphinx_dollarmath_and_navigation_links() -> None:
    tree = ast.parse(CONF_PY.read_text(encoding="utf-8"), filename=str(CONF_PY))
    myst_exts: list[str] | None = None
    for node in tree.body:
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name) and target.id == "myst_enable_extensions":
                    myst_exts = ast.literal_eval(node.value)
    assert myst_exts is not None and "dollarmath" in myst_exts

    assert REPORT.is_file(), "docs/causal-ledger.md must exist"
    assert "causal-ledger" in DOCS_INDEX.read_text(encoding="utf-8")
    assert "causal-ledger.md" in DOCS_CLI.read_text(encoding="utf-8")
    assert "docs/causal-ledger.md" in README.read_text(encoding="utf-8")
    assert "#46" in CHANGELOG.read_text(encoding="utf-8")


# ---------------------------------------------------------------------------
# 2. Four-tier hierarchy and ALLOWED_LAYER_EDGES
# ---------------------------------------------------------------------------


def test_role_tiers_and_allowed_edges_table() -> None:
    rows = table("Role")
    expected_rows: list[list[str]] = []
    for role in ("portfolio-coordinator", "project-coordinator", "epic-coordinator", "leaf-worker", "reviewer"):
        tier = ledger.role_tier(role)
        assert tier is not None
        allowed_children = sorted(dst for src, dst in ledger.ALLOWED_LAYER_EDGES if src == tier)
        child_str = ", ".join(str(c) for c in allowed_children) if allowed_children else "none"
        expected_rows.append([role, str(tier), child_str])
    probe_tier = ledger.role_tier("leaf-worker", fiber_kind="probe")
    assert probe_tier == 3
    expected_rows.append(["probe (fiber_kind)", str(probe_tier), "none"])
    assert rows == expected_rows


# ---------------------------------------------------------------------------
# 3. /proc lineage and passive PORTULA_* env-leak decision matrix
# ---------------------------------------------------------------------------


PROC_CASES = [
    "Passive env leak (inherited)",
    "Passive env leak + distinct project",
    "Explicit child naming ancestor",
    "Same-PID /clear via sh wrapper",
    "Zombie ancestor (state Z) skipped",
    "Unmanaged PORTULA_BATON_NAME, parentless ancestor",
]


def test_every_proc_case_in_report_is_checked() -> None:
    assert [row[0] for row in table("Case")] == PROC_CASES


def _parse_anc_pid_desc(desc: str) -> tuple[int, str, bool]:
    """Parse ``'<pid> (state S|state Z|self)'`` from the /proc table."""
    pid_str, _, rest = desc.partition(" ")
    pid = int(pid_str)
    if rest == "(self)":
        return pid, "S", True
    if rest == "(state S)":
        return pid, "S", False
    if rest == "(state Z)":
        return pid, "Z", False
    raise AssertionError(f"unexpected ancestor PID description: {desc!r}")


@pytest.mark.parametrize("row", table("Case"), ids=lambda r: r[0])
@pytest.mark.skipif(os.name == "nt", reason="checks the Linux /proc lineage model")
def test_proc_lineage_and_env_leak_table(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, row: list[str]
) -> None:
    case, anc_pid_desc, claimed_p, claimed_r, exp_leak, exp_role, exp_parent, exp_proj, exp_label = row
    anc_pid, anc_state, is_self = _parse_anc_pid_desc(anc_pid_desc)

    fake = FakeProc(tmp_path / "proc")
    fake.add(1, 0)
    fake.add(100, 1, comm="tmux", argv=("tmux",))
    monkeypatch.setattr(process, "_PROC", fake.root)

    store = store_for(repo)
    baton, _ = store.start_baton(
        name="portfolio",
        host="claude",
        start_dir=repo,
        session_id="front-door",
        status="active",
        now="2026-12-29T09:00:00Z",
    )
    baton_env = build_baton_env_vars(baton, state_root=store.roots.state_root)

    fake.add(anc_pid, 100, state=anc_state, comm="claude", argv=("claude",))
    fake.add(205, anc_pid, state="S", comm="sh", argv=("sh", "-c", "portula hook session-start"))
    fake.add(300, anc_pid, state="S", comm="codex", argv=("codex",))

    anc_parent = None if case == "Unmanaged PORTULA_BATON_NAME, parentless ancestor" else "baton:portfolio"
    store.upsert_org_node(
        node_id="claude:proj-billing",
        role="project-coordinator",
        source="hook",
        parent_node_id=anc_parent,
        baton="portfolio" if anc_parent is not None else None,
        project="billing-api",
        host="claude",
        session_id="proj-billing",
        pid=anc_pid,
        label="billing-api: ship usage billing",
        now="2026-12-29T09:01:00Z",
    )

    monkeypatch.setattr(os, "getppid", (lambda: 205) if is_self else (lambda: 300))

    if claimed_p == "none":
        child_host, child_sid = "codex", "child-unmanaged"
        env = {
            "PORTULA_STATE_DIR": str(store.roots.state_root),
            "PORTULA_BATON_NAME": "portfolio",
            "PORTULA_ROLE": claimed_r,
            "PORTULA_PROJECT": "billing-api",
            "PORTULA_LABEL": "billing-api: ship usage billing",
        }
    elif is_self:
        child_host, child_sid = "claude", "proj-billing-clear"
        env = {
            **baton_env,
            "PORTULA_ROLE": claimed_r,
            "PORTULA_PARENT_NODE": claimed_p,
            "PORTULA_PROJECT": "billing-api",
            "PORTULA_LABEL": "billing-api: ship usage billing",
        }
    else:
        child_host = "codex"
        child_sid = {
            "Passive env leak (inherited)": "child-1",
            "Passive env leak + distinct project": "child-2",
            "Explicit child naming ancestor": "child-3",
            "Zombie ancestor (state Z) skipped": "child-z",
        }[case]
        env = {
            **baton_env,
            "PORTULA_ROLE": claimed_r,
            "PORTULA_PARENT_NODE": claimed_p,
            "PORTULA_PROJECT": "sdk" if case == "Passive env leak + distinct project" else "billing-api",
            "PORTULA_LABEL": "Epic 1" if case == "Explicit child naming ancestor" else "billing-api: ship usage billing",
        }

    assert env.get("PORTULA_PARENT_NODE", "none") == claimed_p
    assert env["PORTULA_ROLE"] == claimed_r

    payload = {"thread_id": child_sid} if child_host == "codex" else {"session_id": child_sid}
    out = fire_hook("session-start", payload, cwd=repo, host=child_host, now="2026-12-29T09:02:00Z", **env)
    node_id = f"{child_host}:{child_sid}"
    node = store.get_org_node(node_id)
    assert node is not None
    ev = store.list_ledger_events(node_id=node_id)[-1]

    actual_leak = "yes" if ev["anomaly_code"] == "inherited_env_leak" else "no"
    assert actual_leak == exp_leak
    assert node["role"] == exp_role
    assert (node["parent_node_id"] or "none") == exp_parent
    assert (node["project"] or "none") == exp_proj
    assert (node["label"] or "none") == exp_label

    if exp_leak == "yes":
        ctx = str(out["hookSpecificOutput"]["additionalContext"])  # type: ignore[index]
        assert "inherited_env_leak=true" in ctx
        assert "proc_ancestor_node_id=claude:proj-billing" in ctx
        assert ev["conformance"] == "violation"
        assert ev["proc_ancestor_node_id"] == "claude:proj-billing"
        assert ev["env_claimed_parent_id"] == "baton:portfolio"
        assert ev["env_claimed_role"] == "project-coordinator"
    else:
        assert ev["conformance"] == "allowed"


# ---------------------------------------------------------------------------
# 4. (S x S) \ T conformance table (allowed edges + all 9 ANOMALY_CODES)
# ---------------------------------------------------------------------------


TRANSITION_KWARGS: dict[str, dict[str, object]] = {
    "0 -> 1 delegation": dict(
        event_type="fiber.fork", fiber_kind="delegated", source="cli",
        to_status="active", to_role="project-coordinator", to_parent_node_id="baton:portfolio",
        parent_exists=True, parent_status="active", parent_role="portfolio-coordinator", parent_fiber_kind="baton",
    ),
    "1 -> 2 delegation": dict(
        event_type="fiber.fork", fiber_kind="delegated", source="cli",
        to_status="active", to_role="epic-coordinator", to_parent_node_id="proj:billing",
        parent_exists=True, parent_status="active", parent_role="project-coordinator", parent_fiber_kind="delegated",
    ),
    "1 -> 3 delegation": dict(
        event_type="fiber.fork", fiber_kind="delegated", source="cli",
        to_status="active", to_role="leaf-worker", to_parent_node_id="proj:billing",
        parent_exists=True, parent_status="active", parent_role="project-coordinator", parent_fiber_kind="delegated",
    ),
    "2 -> 3 delegation": dict(
        event_type="fiber.fork", fiber_kind="delegated", source="cli",
        to_status="active", to_role="reviewer", to_parent_node_id="epic:invoicing",
        parent_exists=True, parent_status="active", parent_role="epic-coordinator", parent_fiber_kind="delegated",
    ),
    "Initial attach from None": dict(
        event_type="fiber.reparent", fiber_kind="delegated", source="cli",
        from_status="active", to_status="active", from_role="leaf-worker", to_role="leaf-worker",
        from_parent_node_id=None, to_parent_node_id="proj:billing",
        parent_exists=True, parent_status="active", parent_role="project-coordinator", parent_fiber_kind="delegated",
    ),
    "Restart released baton": dict(
        event_type="baton.start", fiber_kind="baton", source="baton",
        from_status="released", to_status="active", to_role="portfolio-coordinator",
        trigger="start",
    ),
    "Migration backfill": dict(
        event_type="genesis.backfill", fiber_kind="delegated", source="migration",
        to_status="done", to_role="leaf-worker", trigger="migration.genesis_backfill",
    ),
    "Portfolio forks leaf (0 -> 3)": dict(
        event_type="fiber.fork", fiber_kind="delegated", source="cli",
        to_status="active", to_role="leaf-worker", to_parent_node_id="baton:portfolio",
        parent_exists=True, parent_status="active", parent_role="portfolio-coordinator", parent_fiber_kind="baton",
    ),
    "Leaf forks worker (3 -> 3)": dict(
        event_type="fiber.fork", fiber_kind="delegated", source="cli",
        to_status="active", to_role="leaf-worker", to_parent_node_id="worker:1",
        parent_exists=True, parent_status="active", parent_role="leaf-worker", parent_fiber_kind="delegated",
    ),
    "Passive env leak via /proc": dict(
        event_type="fiber.fork", fiber_kind="delegated", source="hook",
        to_status="active", to_role="leaf-worker", to_parent_node_id="claude:proj-billing",
        parent_exists=True, parent_status="active", parent_role="project-coordinator", parent_fiber_kind="delegated",
        inherited_env_leak=True,
    ),
    "Done worker set active": dict(
        event_type="fiber.status", fiber_kind="delegated", source="cli",
        from_status="done", to_status="active", from_role="leaf-worker", to_role="leaf-worker",
    ),
    "CLI moves parent A -> B": dict(
        event_type="fiber.reparent", fiber_kind="delegated", source="cli",
        from_status="active", to_status="active", from_role="leaf-worker", to_role="leaf-worker",
        from_parent_node_id="proj:a", to_parent_node_id="proj:b",
        parent_exists=True, parent_status="active", parent_role="project-coordinator", parent_fiber_kind="delegated",
    ),
    "Force-new active baton": dict(
        event_type="baton.override", fiber_kind="baton", source="baton",
        from_status="active", to_status="pending_launch", to_role="portfolio-coordinator",
        trigger="attach-override",
    ),
    "Fork under missing/done parent": dict(
        event_type="fiber.fork", fiber_kind="delegated", source="cli",
        to_status="active", to_role="leaf-worker", to_parent_node_id="proj:done",
        parent_exists=True, parent_status="done", parent_role="project-coordinator", parent_fiber_kind="delegated",
    ),
    "Unknown native subagent type": dict(
        event_type="fiber.fork", fiber_kind="delegated", source="hook",
        to_status="active", to_role="leaf-worker", to_parent_node_id="proj:billing",
        parent_exists=True, parent_status="active", parent_role="project-coordinator", parent_fiber_kind="delegated",
        pending_native_role=True,
    ),
    "Hook lock timeout (>2.0s)": dict(
        event_type="fiber.reconcile", fiber_kind="delegated", source="hook",
        hook_lock_timeout=True,
    ),
}


def _expected_transition_edge(kwargs: dict[str, object]) -> str:
    """Derive the ``Parent -> child`` column value directly from ``grade_transition`` inputs."""
    if kwargs.get("hook_lock_timeout"):
        return "contended store"
    event_type = kwargs["event_type"]
    if event_type == "genesis.backfill":
        return "pre-upgrade row"
    if event_type in ("baton.start", "baton.override", "fiber.status"):
        return f"{kwargs['from_status']} -> {kwargs['to_status']}"
    if event_type == "fiber.reparent":
        from_parent = kwargs.get("from_parent_node_id")
        if from_parent is None:
            return f"none -> {kwargs['parent_role']}"
        return f"{from_parent} -> {kwargs['to_parent_node_id']}"
    if kwargs.get("parent_status") in ("done", "failed", "released"):
        return f"{kwargs['parent_status']} parent -> {kwargs['to_role']}"
    if kwargs.get("pending_native_role"):
        return f"{kwargs['parent_role']} -> general-purpose"
    if kwargs.get("inherited_env_leak"):
        return f"{kwargs['parent_role']} -> {kwargs['to_role']} (repaired)"
    return f"{kwargs['parent_role']} -> {kwargs['to_role']}"


def test_conformance_transition_table_covers_all_nine_anomalies() -> None:
    rows = table("Transition")
    assert [row[0] for row in rows] == list(TRANSITION_KWARGS)
    seen_anomalies: set[str] = set()
    for row in rows:
        label, event_type, source, edge, exp_conf, exp_code = row
        kwargs = TRANSITION_KWARGS[label]
        assert kwargs["event_type"] == event_type
        assert kwargs["source"] == source
        assert edge == _expected_transition_edge(kwargs), f"edge mismatch for {label!r}"
        grade = ledger.grade_transition(**kwargs)  # type: ignore[arg-type]
        assert grade.conformance == exp_conf
        assert (grade.anomaly_code or "—") == exp_code
        if grade.anomaly_code is not None:
            seen_anomalies.add(grade.anomaly_code)
            assert grade.residual_kind == "structure"
        else:
            assert grade.residual_kind is None
    assert seen_anomalies == set(ledger.ANOMALY_CODES)


# ---------------------------------------------------------------------------
# 5. grade_transition precedence table
# ---------------------------------------------------------------------------


PRECEDENCE_KWARGS: dict[str, dict[str, object]] = {
    "hook_lock_timeout + genesis.backfill": dict(
        event_type="genesis.backfill", fiber_kind="delegated", source="migration",
        hook_lock_timeout=True,
    ),
    "genesis.backfill + inherited_env_leak": dict(
        event_type="genesis.backfill", fiber_kind="delegated", source="migration",
        inherited_env_leak=True,
    ),
    "inherited_env_leak + layer_skip_fork": dict(
        event_type="fiber.fork", fiber_kind="delegated", source="hook",
        to_status="active", to_role="leaf-worker", to_parent_node_id="baton:portfolio",
        parent_exists=True, parent_status="active", parent_role="portfolio-coordinator", parent_fiber_kind="baton",
        inherited_env_leak=True,
    ),
    "baton.override + terminal_resurrection": dict(
        event_type="baton.override", fiber_kind="baton", source="baton",
        from_status="released", to_status="active", trigger="attach-override",
    ),
    "terminal_resurrection + out_of_band_reparent": dict(
        event_type="fiber.reparent", fiber_kind="delegated", source="cli",
        from_status="done", to_status="active", to_role="leaf-worker",
        from_parent_node_id="proj:a", to_parent_node_id="proj:b",
        parent_exists=True, parent_status="active", parent_role="project-coordinator", parent_fiber_kind="delegated",
    ),
    "orphan_or_retired_parent + recursive_leaf_delegation": dict(
        event_type="fiber.fork", fiber_kind="delegated", source="cli",
        to_status="active", to_role="leaf-worker", to_parent_node_id="worker:done",
        parent_exists=True, parent_status="done", parent_role="leaf-worker", parent_fiber_kind="delegated",
    ),
    "recursive_leaf_delegation + layer_skip_fork (3 -> 3)": dict(
        event_type="fiber.fork", fiber_kind="delegated", source="cli",
        to_status="active", to_role="leaf-worker", to_parent_node_id="worker:live",
        parent_exists=True, parent_status="active", parent_role="leaf-worker", parent_fiber_kind="delegated",
    ),
    "layer_skip_fork + out_of_band_reparent (CLI reparent to tier 0)": dict(
        event_type="fiber.reparent", fiber_kind="delegated", source="cli",
        from_status="active", to_status="active", to_role="leaf-worker",
        from_parent_node_id="proj:a", to_parent_node_id="baton:portfolio",
        parent_exists=True, parent_status="active", parent_role="portfolio-coordinator", parent_fiber_kind="baton",
    ),
    "out_of_band_reparent + pending_native_role": dict(
        event_type="fiber.reparent", fiber_kind="delegated", source="cli",
        from_status="active", to_status="active", to_role="leaf-worker",
        from_parent_node_id="proj:a", to_parent_node_id="proj:b",
        parent_exists=True, parent_status="active", parent_role="project-coordinator", parent_fiber_kind="delegated",
        pending_native_role=True,
    ),
}


def test_grade_transition_precedence_table() -> None:
    rows = table("Simultaneous conditions")
    assert [row[0] for row in rows] == list(PRECEDENCE_KWARGS)
    for cond, exp_conf, exp_code in rows:
        grade = ledger.grade_transition(**PRECEDENCE_KWARGS[cond])  # type: ignore[arg-type]
        assert grade.conformance == exp_conf
        assert (grade.anomaly_code or "—") == exp_code


# ---------------------------------------------------------------------------
# 6. Generation-scoped cost residuals & predecessor replay table
# ---------------------------------------------------------------------------


def test_cost_residuals_and_predecessor_replay_table(repo: Path) -> None:
    store = store_for(repo)

    # Baton ops across 3 generations:
    # gen 1: claude active 60s -> low-credit handoff to codex (gen 2)
    # gen 2: pending_launch 15s (excluded), codex active 45s -> manual handoff to agy (gen 3)
    # gen 3: pending_launch 10s (excluded), agy active 30s -> release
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

    # Separate worker in project billing-api: active 20s -> waiting 15s -> active 10s -> done
    store.upsert_org_node(
        node_id="worker:tax", role="leaf-worker", project="billing-api", host="codex",
        now="2026-12-29T10:10:00Z",
    )
    store.update_org_node("worker:tax", status="waiting", now="2026-12-29T10:10:20Z")
    store.update_org_node("worker:tax", status="active", now="2026-12-29T10:10:35Z")
    store.finish_org_node("worker:tax", now="2026-12-29T10:10:45Z")

    # Separate override baton ovr changing host/role/tier across gen 1 -> gen 2:
    # gen 1: claude portfolio-coordinator (tier 0) active 50s
    # gen 2: override to codex project-coordinator (tier 1) active 20s -> release
    store.start_baton(
        name="ovr", host="claude", role="portfolio-coordinator", start_dir=repo, status="active",
        now="2026-12-29T11:00:00Z",
    )
    store.start_baton(
        name="ovr", host="codex", role="project-coordinator", start_dir=repo, status="active",
        force_new=True, now="2026-12-29T11:00:50Z",
    )
    store.release_baton(name="ovr", now="2026-12-29T11:01:10Z")

    scope_args: dict[str, dict[str, object]] = {
        "baton ops (all generations)": dict(baton="ops"),
        "baton ops, --generation 1": dict(baton="ops", generation=1),
        "baton ops, --generation 2": dict(baton="ops", generation=2),
        "baton ops, --generation 3": dict(baton="ops", generation=3),
        "project billing-api (worker:tax)": dict(project="billing-api"),
        "baton ovr, --generation 2": dict(baton="ovr", generation=2),
    }

    rows = table("Scope")
    assert [row[0] for row in rows] == list(scope_args)

    for scope, exp_active, exp_waiting, exp_by_host, exp_lc, exp_rate in rows:
        audit = org.build_org_audit(store, **scope_args[scope])  # type: ignore[arg-type]
        cost = audit["cost_residuals"]
        assert isinstance(cost, dict)
        assert f"{float(cost['active_seconds']):.1f}" == exp_active
        assert f"{float(cost['waiting_seconds']):.1f}" == exp_waiting

        by_host = cost["by_host"]
        assert isinstance(by_host, dict)
        host_parts = [f"{h}: {float(v['active_seconds']):.1f}" for h, v in sorted(by_host.items())]
        actual_by_host = ", ".join(host_parts) if host_parts else "none"
        assert actual_by_host == exp_by_host

        handoffs = cost["handoffs"]
        assert isinstance(handoffs, dict)
        assert f"{handoffs['low_credit']} / {handoffs['total']}" == exp_lc
        assert f"{float(handoffs['low_credit_rate']):.4f}" == exp_rate

    # Also verify tier/role preservation on baton ovr --generation 2.
    ovr_g2 = org.build_org_audit(store, baton="ovr", generation=2)["cost_residuals"]
    assert isinstance(ovr_g2, dict)
    assert ovr_g2["by_tier"] == {
        "0": {"active_seconds": pytest.approx(50.0), "waiting_seconds": pytest.approx(0.0)},
        "1": {"active_seconds": pytest.approx(20.0), "waiting_seconds": pytest.approx(0.0)},
    }


# ---------------------------------------------------------------------------
# 7. Mechanical calibration scoring and generation-isolated aggregates
# ---------------------------------------------------------------------------


def test_calibration_per_claim_and_aggregate_tables(repo: Path) -> None:
    store = store_for(repo)

    # Per-claim table verification via score_claim_outcome.
    claim_rows = table("Claim")
    expected_claims = {
        "clm-done": (0.80, "done"),
        "clm-fail": (0.70, "failed"),
        "clm-edge": (0.50, "failed"),
        "clm-gen1": (0.80, "released"),
        "clm-gen2": (0.40, "released"),
        "clm-gen3": (0.90, "released"),
    }
    assert [r[0].split(" ")[0] for r in claim_rows] == list(expected_claims)
    for row in claim_rows:
        claim_desc, p_str, actual_status, exp_y, exp_r, exp_abs, exp_flip = row
        claim_id = claim_desc.split(" ")[0]
        exp_p, exp_actual = expected_claims[claim_id]
        assert float(p_str) == pytest.approx(exp_p)
        assert actual_status == exp_actual
        scored = ledger.score_claim_outcome(p_success=float(p_str), actual_status=actual_status)
        assert str(scored["actual_success"]) == exp_y
        assert f"{float(scored['residual']):+.2f}" == exp_r
        assert f"{float(scored['calibration_error']):.2f}" == exp_abs
        assert str(scored["flip"]) == exp_flip

    # End-to-end store + build_org_audit aggregate calibration verification.
    # Project billing-api (2 claims) and billing-edge (same 2 + 1 threshold edge).
    w_done = store.upsert_org_node(
        node_id="w:done", role="leaf-worker", project="billing-api", host="claude",
        now="2026-12-29T12:00:00Z",
    )
    w_fail = store.upsert_org_node(
        node_id="w:fail", role="leaf-worker", project="billing-api", host="codex",
        now="2026-12-29T12:00:00Z",
    )
    w_pending = store.upsert_org_node(
        node_id="w:pending", role="leaf-worker", project="sdk", host="codex",
        now="2026-12-29T12:00:00Z",
    )
    store.register_claim(claim_id="clm-done", node_id="w:done", p_success=0.80, now="2026-12-29T12:00:01Z")
    store.register_claim(claim_id="clm-fail", node_id="w:fail", p_success=0.70, now="2026-12-29T12:00:01Z")
    store.register_claim(claim_id="clm-pend", node_id="w:pending", p_success=0.60, now="2026-12-29T12:00:01Z")
    store.finish_org_node("w:done", now="2026-12-29T12:00:20Z")
    store.finish_org_node("w:fail", failed=True, now="2026-12-29T12:00:25Z")
    assert w_done["fiber_id"] != w_fail["fiber_id"] != w_pending["fiber_id"]

    # Separate store for the 3-claim edge aggregate (clm-done + clm-fail + clm-edge).
    edge_repo = _init_repo(repo.parent / "edge_repo")
    edge_store = store_for(edge_repo, state_dir=repo.parent / "edge_state")
    for nid, p, failed in (("w:done", 0.80, False), ("w:fail", 0.70, True), ("w:edge", 0.50, True)):
        edge_store.upsert_org_node(
            node_id=nid, role="leaf-worker", project="billing-api", host="claude",
            now="2026-12-29T12:00:00Z",
        )
        edge_store.register_claim(node_id=nid, p_success=p, now="2026-12-29T12:00:01Z")
        edge_store.finish_org_node(nid, failed=failed, now="2026-12-29T12:00:10Z")

    # Persistent baton ops with 3 generation-isolated claims across gen 1, 2, 3.
    store.start_baton(
        name="ops", host="claude", start_dir=repo, status="active", now="2026-12-29T12:10:00Z",
    )
    store.register_claim(
        claim_id="clm-gen1", node_id="baton:ops", expected_outcome="released", p_success=0.80,
        now="2026-12-29T12:10:05Z",
    )
    store.handoff_baton(name="ops", to_host="codex", trigger="low-credit", now="2026-12-29T12:11:00Z")
    store.activate_baton(name="ops", expected_generation=2, session_id="s-2", now="2026-12-29T12:11:05Z")
    store.register_claim(
        claim_id="clm-gen2", node_id="baton:ops", expected_outcome="released", p_success=0.40,
        now="2026-12-29T12:11:10Z",
    )
    store.handoff_baton(name="ops", to_host="agy", trigger="manual", now="2026-12-29T12:12:00Z")
    store.activate_baton(name="ops", expected_generation=3, session_id="s-3", now="2026-12-29T12:12:05Z")
    store.register_claim(
        claim_id="clm-gen3", node_id="baton:ops", expected_outcome="done", p_success=0.90,
        now="2026-12-29T12:12:10Z",
    )
    store.release_baton(name="ops", now="2026-12-29T12:13:00Z")

    cal_lookup: dict[str, dict[str, object]] = {
        "sdk (unscored pending claim)": org.build_org_audit(store, project="sdk")["calibration_residuals"],  # type: ignore[assignment]
        "billing-api (clm-done + clm-fail)": org.build_org_audit(store, project="billing-api")["calibration_residuals"],  # type: ignore[assignment]
        "billing-api + threshold edge (p = 0.50)": org.build_org_audit(edge_store, project="billing-api")["calibration_residuals"],  # type: ignore[assignment]
        "ops --generation 1": org.build_org_audit(store, baton="ops", generation=1)["calibration_residuals"],  # type: ignore[assignment]
        "ops --generation 2": org.build_org_audit(store, baton="ops", generation=2)["calibration_residuals"],  # type: ignore[assignment]
        "ops --generation 3": org.build_org_audit(store, baton="ops", generation=3)["calibration_residuals"],  # type: ignore[assignment]
        "ops (all 3 generations)": org.build_org_audit(store, baton="ops")["calibration_residuals"],  # type: ignore[assignment]
    }

    agg_rows = table("Calibration scope")
    assert [row[0] for row in agg_rows] == list(cal_lookup)
    for scope, exp_scored, exp_pend, exp_cal, exp_bias, exp_flips, exp_fr in agg_rows:
        cal = cal_lookup[scope]
        assert str(cal["scored_claims"]) == exp_scored
        assert str(cal["pending_claims"]) == exp_pend
        actual_cal = "—" if cal["cal"] is None else f"{float(cal['cal']):.4f}"
        actual_bias = "—" if cal["bias"] is None else f"{float(cal['bias']):+.4f}"
        assert actual_cal == exp_cal
        assert actual_bias == exp_bias
        assert str(cal["flips"]) == exp_flips
        assert f"{float(cal['flip_rate']):.4f}" == exp_fr


# ---------------------------------------------------------------------------
# 8. Worked scenarios table & invariants (all 8 end-to-end scenarios)
# ---------------------------------------------------------------------------


@pytest.mark.skipif(os.name == "nt", reason="the report scenarios include Linux /proc lineage or PID liveness")
def test_worked_scenarios_table(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    rows = table("Scenario")
    results: dict[str, tuple[int, int, int, int]] = {}

    # 1. Healthy 4-layer delegation
    r1 = _init_repo(tmp_path / "s1")
    s1 = store_for(r1, state_dir=tmp_path / "st1")
    s1.start_baton(name="portfolio", host="claude", start_dir=r1, status="active", now="2026-12-29T09:00:00Z")
    s1.upsert_org_node(
        node_id="proj:billing", role="project-coordinator", parent_node_id="baton:portfolio",
        project="billing-api", host="codex", now="2026-12-29T09:00:05Z",
    )
    s1.upsert_org_node(
        node_id="epic:invoicing", role="epic-coordinator", parent_node_id="proj:billing",
        host="claude", now="2026-12-29T09:00:10Z",
    )
    w_tax = s1.upsert_org_node(
        node_id="worker:tax", role="leaf-worker", parent_node_id="epic:invoicing",
        host="codex", now="2026-12-29T09:00:15Z",
    )
    r_tax = s1.upsert_org_node(
        node_id="rev:tax", role="reviewer", parent_node_id="epic:invoicing",
        host="claude", now="2026-12-29T09:00:20Z",
    )
    assert w_tax["project"] == "billing-api" and r_tax["project"] == "billing-api"
    v1_def = org.build_org_view(s1)
    v1_all = org.build_org_view(s1, include_all=True)
    a1 = org.build_org_audit(s1)["structure_residuals"]
    assert isinstance(a1, dict)
    results["Healthy 4-layer delegation"] = (
        len(v1_def["nodes"]), len(v1_all["nodes"]), int(a1["total_events"]), int(a1["violation_events"]),  # type: ignore[arg-type]
    )

    # 2. Passive env leak repaired
    r2 = _init_repo(tmp_path / "s2")
    s2 = store_for(r2, state_dir=tmp_path / "st2")
    fake2 = FakeProc(tmp_path / "proc2")
    fake2.add(1, 0)
    fake2.add(100, 1, comm="tmux", argv=("tmux",))
    fake2.add(200, 100, comm="claude", argv=("claude",))
    fake2.add(300, 200, comm="codex", argv=("codex",))
    monkeypatch.setattr(process, "_PROC", fake2.root)
    b2, _ = s2.start_baton(
        name="portfolio", host="claude", start_dir=r2, session_id="fd", status="active",
        now="2026-12-29T09:00:00Z",
    )
    b2_env = build_baton_env_vars(b2, state_root=s2.roots.state_root)
    deleg_env = {
        **b2_env,
        "PORTULA_ROLE": "project-coordinator",
        "PORTULA_PARENT_NODE": "baton:portfolio",
        "PORTULA_PROJECT": "billing-api",
        "PORTULA_LABEL": "billing-api: API",
    }
    monkeypatch.setattr(os, "getppid", lambda: 200)
    fire_hook("session-start", {"session_id": "proj-1"}, cwd=r2, host="claude", now="2026-12-29T09:00:05Z", **deleg_env)
    monkeypatch.setattr(os, "getppid", lambda: 300)
    fire_hook("session-start", {"thread_id": "leaked-1"}, cwd=r2, host="codex", now="2026-12-29T09:00:10Z", **deleg_env)
    leaked_node = s2.get_org_node("codex:leaked-1")
    assert leaked_node is not None
    assert leaked_node["role"] == "leaf-worker"
    assert leaked_node["parent_node_id"] == "claude:proj-1"
    assert leaked_node["label"] is None
    assert leaked_node["project"] == "billing-api"
    v2_def = org.build_org_view(s2)
    v2_all = org.build_org_view(s2, include_all=True)
    a2 = org.build_org_audit(s2)["structure_residuals"]
    assert isinstance(a2, dict)
    results["Passive env leak repaired"] = (
        len(v2_def["nodes"]), len(v2_all["nodes"]), int(a2["total_events"]), int(a2["violation_events"]),  # type: ignore[arg-type]
    )

    # 3. Hook-before-update CLI reconcile preserving pid
    r3 = _init_repo(tmp_path / "s3")
    st3 = tmp_path / "st3"
    s3 = store_for(r3, state_dir=st3)
    fake3 = FakeProc(tmp_path / "proc3")
    fake3.add(1, 0)
    fake3.add(320, 1, comm="codex", argv=("codex",))
    monkeypatch.setattr(process, "_PROC", fake3.root)
    monkeypatch.setattr(os, "getppid", lambda: 320)
    fire_hook(
        "session-start", {"thread_id": "w-320"}, cwd=r3, host="codex", now="2026-12-29T09:00:00Z",
        PORTULA_STATE_DIR=str(st3),
        PORTULA_ROLE="leaf-worker", PORTULA_PROJECT="billing-api", PORTULA_LABEL="initial",
    )
    before3 = s3.get_org_node("codex:w-320")
    assert before3 is not None and before3["pid"] == 320
    run_json(
        [
            "org", "register", "--state-dir", str(st3), "--id", "codex:w-320", "--role", "leaf-worker",
            "--label", "refined", "--now", "2026-12-29T09:00:10Z",
        ],
        cwd=r3,
    )
    after3 = s3.get_org_node("codex:w-320")
    assert after3 is not None
    assert after3["pid"] == 320
    assert after3["fiber_id"] == before3["fiber_id"]
    assert after3["label"] == "refined"
    v3_def = org.build_org_view(s3)
    v3_all = org.build_org_view(s3, include_all=True)
    a3 = org.build_org_audit(s3)["structure_residuals"]
    assert isinstance(a3, dict)
    results["Hook-before-update CLI reconcile"] = (
        len(v3_def["nodes"]), len(v3_all["nodes"]), int(a3["total_events"]), int(a3["violation_events"]),  # type: ignore[arg-type]
    )

    # 4. Stateless probe subagent vs unknown native subagent
    r4 = _init_repo(tmp_path / "s4")
    st4 = tmp_path / "st4"
    s4 = store_for(r4, state_dir=st4)
    s4.start_baton(name="portfolio", host="claude", start_dir=r4, status="active", now="2026-12-29T09:00:00Z")
    s4.upsert_org_node(
        node_id="proj:billing", role="project-coordinator", parent_node_id="baton:portfolio",
        project="billing-api", host="claude", session_id="s-proj", now="2026-12-29T09:00:05Z",
    )
    fire_hook(
        "session-start", {"session_id": "s-proj", "agent_id": "probe-1", "agent_type": "Explore"},
        cwd=r4, host="claude", now="2026-12-29T09:00:10Z", PORTULA_STATE_DIR=str(st4),
    )
    fire_hook(
        "session-start", {"session_id": "s-proj", "agent_id": "unk-1", "agent_type": "general-purpose"},
        cwd=r4, host="claude", now="2026-12-29T09:00:15Z", PORTULA_STATE_DIR=str(st4),
    )
    probe_node = s4.get_org_node("claude:s-proj:probe-1")
    unk_node = s4.get_org_node("claude:s-proj:unk-1")
    assert probe_node is not None and probe_node["fiber_kind"] == "probe"
    assert unk_node is not None and unk_node["fiber_kind"] == "delegated"
    assert s4.list_ledger_events(node_id="claude:s-proj:probe-1")[-1]["conformance"] == "allowed"
    assert s4.list_ledger_events(node_id="claude:s-proj:unk-1")[-1]["anomaly_code"] == "pending_native_role"
    v4_def = org.build_org_view(s4)
    v4_probes = org.build_org_view(s4, include_probes=True)
    a4 = org.build_org_audit(s4)["structure_residuals"]
    assert isinstance(a4, dict)
    results["Stateless probe vs unknown helper"] = (
        len(v4_def["nodes"]), len(v4_probes["nodes"]), int(a4["total_events"]), int(a4["violation_events"]),  # type: ignore[arg-type]
    )

    # 5. Recursive subtree retirement
    r5 = _init_repo(tmp_path / "s5")
    s5 = store_for(r5, state_dir=tmp_path / "st5")
    s5.start_baton(name="portfolio", host="claude", start_dir=r5, status="active", now="2026-12-29T09:00:00Z")
    s5.upsert_org_node(
        node_id="proj:billing", role="project-coordinator", parent_node_id="baton:portfolio",
        project="billing-api", host="codex", now="2026-12-29T09:00:05Z",
    )
    s5.upsert_org_node(
        node_id="epic:1", role="epic-coordinator", parent_node_id="proj:billing",
        host="claude", now="2026-12-29T09:00:10Z",
    )
    s5.upsert_org_node(
        node_id="w:wait", role="leaf-worker", parent_node_id="epic:1", status="waiting",
        host="codex", now="2026-12-29T09:00:15Z",
    )
    s5.upsert_org_node(
        node_id="w:failed", role="leaf-worker", parent_node_id="epic:1", status="active",
        host="codex", now="2026-12-29T09:00:20Z",
    )
    s5.finish_org_node("w:failed", failed=True, now="2026-12-29T09:00:25Z")
    s5.start_baton(
        name="sub", parent_name="portfolio", host="agy", start_dir=r5, status="active",
        now="2026-12-29T09:00:30Z",
    )
    # Reparent baton:sub isn't needed; put baton:sub as child of proj:billing? Wait: baton parent_name is another baton.
    # Keep baton:portfolio active (and test subtree under proj:billing).
    _, updated5 = s5.finish_org_node("proj:billing", recursive=True, now="2026-12-29T09:01:00Z")
    assert updated5 == ["proj:billing", "epic:1", "w:wait"]
    root_retire = [e for e in s5.list_ledger_events(node_id="proj:billing") if e["event_type"] == "fiber.retire"][0]
    cascades = [e for e in s5.list_ledger_events() if e["trigger"] == "cascade_done"]
    assert len(cascades) == 2
    assert all(e["cause_seq"] == root_retire["seq"] for e in cascades)
    v5_def = org.build_org_view(s5)
    v5_all = org.build_org_view(s5, include_all=True)
    a5 = org.build_org_audit(s5)["structure_residuals"]
    assert isinstance(a5, dict)
    results["Recursive subtree retirement"] = (
        len(v5_def["nodes"]), len(v5_all["nodes"]), int(a5["total_events"]), int(a5["violation_events"]),  # type: ignore[arg-type]
    )

    # 6. Cold start: missing store
    r6 = _init_repo(tmp_path / "s6")
    st6 = tmp_path / "st6"
    s6 = store_for(r6, state_dir=st6)
    assert not s6.roots.state_root.exists()
    ev6 = run_json(["org", "events", "--state-dir", str(st6)], cwd=r6)
    au6 = run_json(["org", "audit", "--state-dir", str(st6)], cwd=r6)
    assert ev6["head_seq"] == 0 and ev6["events"] == []
    assert not s6.roots.state_root.exists()
    v6_def = org.build_org_view(s6)
    v6_all = org.build_org_view(s6, include_all=True)
    assert not s6.roots.state_root.exists()
    results["Cold start: missing store"] = (
        len(v6_def["nodes"]), len(v6_all["nodes"]), int(au6["structure_residuals"]["total_events"]), int(au6["structure_residuals"]["violation_events"]),  # type: ignore[arg-type,index]
    )

    # 7. Cold start: pre-ledger WAL + first-write genesis.backfill
    st7 = tmp_path / "st7"
    r7, s7 = _pre_ledger_store(tmp_path / "s7", state_dir=st7)
    subprocess.run([sys.executable, "-c", _WAL_LEGACY_WRITER, str(s7.db_path)], check=True)
    before_wal = _snapshot_dir(s7.roots.state_root)
    assert before_wal is not None
    assert "portula.sqlite3-wal" in before_wal
    assert run_json(["org", "events", "--state-dir", str(st7)], cwd=r7)["head_seq"] == 0
    assert _snapshot_dir(s7.roots.state_root) == before_wal
    assert run_json(["org", "audit", "--state-dir", str(st7)], cwd=r7)["structure_residuals"]["total_events"] == 0  # type: ignore[index]
    assert _snapshot_dir(s7.roots.state_root) == before_wal
    # First write triggers deterministic genesis.backfill for the 3 legacy rows + 1 new fork.
    run_json(
        [
            "org", "register", "--state-dir", str(st7), "--id", "worker:2", "--role", "leaf-worker",
            "--parent", "proj:billing", "--now", "2026-12-29T10:10:00Z",
        ],
        cwd=r7,
    )
    events7 = s7.list_ledger_events()
    assert [e["event_type"] for e in events7] == [
        "genesis.backfill", "genesis.backfill", "genesis.backfill", "fiber.fork",
    ]
    v7_def = org.build_org_view(s7)
    v7_all = org.build_org_view(s7, include_all=True)
    a7 = org.build_org_audit(s7)["structure_residuals"]
    assert isinstance(a7, dict)
    results["Cold start: pre-ledger WAL backfill"] = (
        len(v7_def["nodes"]), len(v7_all["nodes"]), int(a7["total_events"]), int(a7["violation_events"]),  # type: ignore[arg-type]
    )

    # 8. Must not activate: untracked ordinary session
    r8 = _init_repo(tmp_path / "s8")
    st8 = tmp_path / "st8"
    s8 = store_for(r8, state_dir=st8)
    out8 = fire_hook(
        "session-start", {"session_id": "ordinary-1"}, cwd=r8, host="claude",
        now="2026-12-29T09:00:00Z", PORTULA_STATE_DIR=str(st8),
    )
    assert out8 == {}
    assert not s8.roots.state_root.exists()
    v8_def = org.build_org_view(s8)
    v8_all = org.build_org_view(s8, include_all=True)
    a8 = org.build_org_audit(s8)["structure_residuals"]
    assert isinstance(a8, dict)
    results["Must not activate: untracked session"] = (
        len(v8_def["nodes"]), len(v8_all["nodes"]), int(a8["total_events"]), int(a8["violation_events"]),  # type: ignore[arg-type]
    )

    assert [row[0] for row in rows] == list(results)
    for scen, exp_def, exp_all, exp_ev, exp_viol, inv in rows:
        got = results[scen]
        assert (str(got[0]), str(got[1]), str(got[2]), str(got[3])) == (
            exp_def, exp_all, exp_ev, exp_viol,
        ), f"mismatch for scenario {scen!r}"
        assert inv, f"missing key invariant for scenario {scen!r}"


# ---------------------------------------------------------------------------
# 9. Core invariants quoted in prose: immutability, policy_epochs, stale_dead_pid
# ---------------------------------------------------------------------------


@pytest.mark.skipif(os.name == "nt", reason="the report scenarios include Linux /proc lineage or PID liveness")
def test_prose_invariants_immutability_policy_epochs_and_dead_pid_audit(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Append-only SQLite triggers abort UPDATE and DELETE.
    store = store_for(repo)
    store.upsert_org_node(node_id="proj:billing", role="project-coordinator", now="2026-12-29T10:00:00Z")
    assert len(store.list_ledger_events()) == 1
    conn = sqlite3.connect(store.db_path)
    try:
        with pytest.raises(sqlite3.DatabaseError, match="ledger_events is append-only"):
            conn.execute("UPDATE ledger_events SET label = 'edited' WHERE seq = 1")
        with pytest.raises(sqlite3.DatabaseError, match="ledger_events is append-only"):
            conn.execute("DELETE FROM ledger_events WHERE seq = 1")
    finally:
        conn.close()
    assert len(store.list_ledger_events()) == 1

    # policy_epochs reuses epoch 1 for identical config and appends epoch 2 when config changes.
    assert len(store.list_policy_epochs()) == 1
    assert store.list_policy_epochs()[0]["epoch_id"] == 1
    assert len(str(store.list_policy_epochs()[0]["config_sha256"])) == 64
    store.upsert_org_node(node_id="proj:sdk", role="project-coordinator", now="2026-12-29T10:00:05Z")
    assert len(store.list_policy_epochs()) == 1
    changed_coord = CoordConfig(
        quota_cmd=(),
        host_priority=("agy", "claude", "codex"),
        low_headroom_pct=15.0,
        min_target_headroom_pct=25.0,
        cooldown_seconds=1800.0,
    )
    store2 = store_for(repo, coord=changed_coord)
    store2.upsert_org_node(node_id="proj:sdk2", role="project-coordinator", now="2026-12-29T10:00:10Z")
    epochs = store2.list_policy_epochs()
    assert [e["epoch_id"] for e in epochs] == [1, 2]
    assert epochs[0]["config_sha256"] != epochs[1]["config_sha256"]

    # Read-time stale_dead_pid detection leaves DB untouched and catches Z/X/missing PIDs.
    fake = FakeProc(tmp_path / "proc_dead")
    fake.add(501, 1, state="S", comm="claude")
    fake.add(502, 1, state="Z", comm="defunct")
    monkeypatch.setattr(process, "_PROC", fake.root)
    assert process.is_pid_alive(501) is True
    assert process.is_pid_alive(502) is False
    assert process.is_pid_alive(999999) is False

    store.upsert_org_node(
        node_id="w:live", role="leaf-worker", parent_node_id="proj:billing", pid=501,
        now="2026-12-29T10:00:15Z",
    )
    store.upsert_org_node(
        node_id="w:zombie", role="leaf-worker", parent_node_id="proj:billing", pid=502,
        now="2026-12-29T10:00:16Z",
    )
    before = _snapshot_dir(store.roots.state_root)
    audit = org.build_org_audit(store)
    assert _snapshot_dir(store.roots.state_root) == before
    stale = audit["structure_residuals"]["stale_dead_pid"]  # type: ignore[index]
    assert stale["count"] == 1
    assert stale["nodes"][0]["node_id"] == "w:zombie"
    assert hooks.HOOK_LOCK_TIMEOUT == 2.0

    # Negative wall-clock delta clamps to 0.0.
    assert ledger.compute_step_wall_seconds("2026-12-29T10:00:10Z", "2026-12-29T10:00:05Z") == 0.0

    # Legacy claim lacking detail_json["baton_generation"] tying handoff timestamp resolves to new gen.
    store.start_baton(name="tie", host="claude", start_dir=repo, status="active", now="2026-12-29T13:00:00Z")
    tie_node = store.get_org_node("baton:tie")
    assert tie_node is not None and tie_node["fiber_id"] is not None
    store.handoff_baton(name="tie", to_host="codex", trigger="manual", now="2026-12-29T13:01:00Z")
    with store.write_transaction() as conn:
        conn.execute(
            """
            INSERT INTO ledger_claims (
                claim_id, fiber_id, node_id, expected_outcome, p_success,
                source, detail_json, created_at
            ) VALUES ('tie-claim', ?, 'baton:tie', 'done', 0.6, 'cli', NULL, '2026-12-29T13:01:00Z')
            """,
            (str(tie_node["fiber_id"]),),
        )
    assert org.build_org_audit(store, baton="tie", generation=1)["calibration_residuals"]["total_claims"] == 0  # type: ignore[index]
    assert org.build_org_audit(store, baton="tie", generation=2)["calibration_residuals"]["total_claims"] == 1  # type: ignore[index]

    # Repeated native helper hook preserves CLI-reparented assignment inside the write transaction.
    store.upsert_org_node(
        node_id="proj:target", role="project-coordinator", project="sdk", host="claude",
        session_id="s-parent", now="2026-12-29T13:02:00Z",
    )
    fire_hook(
        "session-start",
        {"session_id": "s-parent", "agent_id": "helper-1", "agent_type": "reviewer"},
        cwd=repo, host="claude", now="2026-12-29T13:02:05Z",
    )
    store.update_org_node(
        "claude:s-parent:helper-1", role="epic-coordinator", label="CLI refined",
        now="2026-12-29T13:02:10Z",
    )
    fire_hook(
        "session-start",
        {"session_id": "s-parent", "agent_id": "helper-1", "agent_type": "reviewer"},
        cwd=repo, host="claude", now="2026-12-29T13:02:15Z",
    )
    helper_after = store.get_org_node("claude:s-parent:helper-1")
    assert helper_after is not None
    assert helper_after["role"] == "epic-coordinator"
    assert helper_after["label"] == "CLI refined"


def test_prose_first_use_worked_examples_and_structure(tmp_path: Path) -> None:
    """Bind prose numeric invariants, first-use worked examples, and first-principles ordering."""
    text = REPORT.read_text(encoding="utf-8")

    # 1. Objective/tradeoffs/assumptions must not claim O(1) and must precede all dollar math.
    assert "O(1)" not in text
    obj_section, _, rest = text.partition("\n## Vocabulary, storage model, and inline numbers")
    assert obj_section and rest
    assert "$" not in obj_section, "Objective/tradeoffs/assumptions must use plain language without math notation"

    # 2. 4 allowed edges out of 4 x 4 = 16 ordered pairs in E_allow, and probe tier = 3.
    assert len(ledger.ALLOWED_LAYER_EDGES) == 4
    assert len({0, 1, 2, 3}) ** 2 == 16
    assert hooks.PROBE_AGENT_TYPES == frozenset({"research", "explore", "plan"})
    assert ledger.role_tier("leaf-worker", fiber_kind="probe") == 3

    # 3. Concrete first-use worked examples in prose:
    # - 1 + k rows on recursive done (k = 2 -> 3 events), 2 rows on baton.release
    r_k = _init_repo(tmp_path / "r_k")
    s_k = store_for(r_k, state_dir=tmp_path / "st_k")
    s_k.start_baton(name="ops", host="claude", start_dir=r_k, status="active", now="2026-12-29T10:00:00Z")
    s_k.upsert_org_node(node_id="proj:a", role="project-coordinator", parent_node_id="baton:ops", now="2026-12-29T10:00:01Z")
    s_k.upsert_org_node(node_id="e:1", role="epic-coordinator", parent_node_id="proj:a", now="2026-12-29T10:00:02Z")
    s_k.upsert_org_node(node_id="w:1", role="leaf-worker", parent_node_id="e:1", now="2026-12-29T10:00:03Z")
    before_done = len(s_k.list_ledger_events())
    s_k.finish_org_node("proj:a", recursive=True, now="2026-12-29T10:00:04Z")
    assert len(s_k.list_ledger_events()) - before_done == 1 + 2
    before_rel = len(s_k.list_ledger_events())
    s_k.release_baton(name="ops", now="2026-12-29T10:00:05Z")
    rel_events = s_k.list_ledger_events()[before_rel:]
    assert [e["event_type"] for e in rel_events] == ["baton.release", "fiber.retire"]
    assert rel_events[1]["cause_seq"] == rel_events[0]["seq"]

    # - violation_rate first-use example: N_events = 4, N_violation = 1 -> 0.25 (and 0.0 when 0)
    r_v = _init_repo(tmp_path / "r_v")
    s_v = store_for(r_v, state_dir=tmp_path / "st_v")
    assert org.build_org_audit(s_v)["structure_residuals"]["violation_rate"] == 0.0  # type: ignore[index]
    s_v.start_baton(name="v", host="claude", start_dir=r_v, status="active", now="2026-12-29T10:00:00Z")
    s_v.upsert_org_node(node_id="p:1", role="project-coordinator", parent_node_id="baton:v", now="2026-12-29T10:00:01Z")
    s_v.upsert_org_node(node_id="e:1", role="epic-coordinator", parent_node_id="p:1", now="2026-12-29T10:00:02Z")
    s_v.upsert_org_node(node_id="pf:skip", role="portfolio-coordinator", parent_node_id="p:1", now="2026-12-29T10:00:03Z")
    sr_v = org.build_org_audit(s_v)["structure_residuals"]
    assert isinstance(sr_v, dict)
    assert sr_v["total_events"] == 4 and sr_v["violation_events"] == 1
    assert sr_v["violation_rate"] == pytest.approx(0.25)
    assert "0.25" in text

    # - Calibration first-use worked example (m = 2: clm-done p=0.80->done, clm-edge p=0.50->failed):
    #   cal = 0.3500, bias = -0.1500, flips = 1, flip_rate = 0.5000
    r_c = _init_repo(tmp_path / "r_c")
    s_c = store_for(r_c, state_dir=tmp_path / "st_c")
    for nid, p, failed in (("w:c1", 0.80, False), ("w:c2", 0.50, True)):
        s_c.upsert_org_node(node_id=nid, role="leaf-worker", project="demo", host="claude", now="2026-12-29T10:00:00Z")
        s_c.register_claim(node_id=nid, p_success=p, now="2026-12-29T10:00:01Z")
        s_c.finish_org_node(nid, failed=failed, now="2026-12-29T10:00:05Z")
    cal_c = org.build_org_audit(s_c, project="demo")["calibration_residuals"]
    assert isinstance(cal_c, dict)
    assert cal_c["scored_claims"] == 2
    assert float(cal_c["cal"]) == pytest.approx(0.3500)  # type: ignore[arg-type]
    assert float(cal_c["bias"]) == pytest.approx(-0.1500)  # type: ignore[arg-type]
    assert cal_c["flips"] == 1
    assert float(cal_c["flip_rate"]) == pytest.approx(0.5000)  # type: ignore[arg-type]
    for marker in ("0.3500", "-0.1500", "0.5000"):
        assert marker in text, f"calibration first-use worked example missing {marker!r} in report"


