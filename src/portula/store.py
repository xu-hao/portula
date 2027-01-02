"""Durable SQLite baton store (``<state_root>/portula.sqlite3``)."""

from __future__ import annotations

from collections.abc import Collection, Iterator, Mapping, Sequence
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field
import hashlib
import json
import os
from pathlib import Path
import shlex
import shutil
import sqlite3
import tempfile
from typing import TYPE_CHECKING

from . import __version__
from .continuity import continuation_prompt
from .files import refuse_symlink
from .ledger import (
    TERMINAL_ORG_STATUSES,
    compute_fiber_durations,
    compute_policy_config_sha256,
    compute_step_wall_seconds,
    format_fiber_id,
    grade_transition,
    normalize_expected_outcome,
    normalize_p_success,
    normalize_predicted_seconds,
    role_tier,
    score_claim_outcome,
)
from .state import StateRoots, claim, read_locked, store_locked
from .validation import (
    BATON_STATUSES,
    COORDINATOR_ROLES,
    FIBER_KINDS,
    HOSTS,
    ORG_NODE_SOURCES,
    ORG_NODE_STATUSES,
    ROLES,
    TRANSFER_TRIGGERS,
    PortulaError,
    default_baton_role,
    later_timestamp,
    normalize_baton_name,
    normalize_fiber_kind,
    normalize_generation,
    normalize_handoff_trigger,
    normalize_host,
    normalize_host_session_id,
    normalize_identifier,
    normalize_label,
    normalize_launch_mode,
    normalize_node_id,
    normalize_org_outcome,
    normalize_org_source,
    normalize_org_status,
    normalize_pid,
    normalize_project,
    normalize_prompt,
    normalize_reason,
    normalize_role,
    utc_now,
)

if TYPE_CHECKING:
    from .config import CoordConfig

_DEFAULT_HOST_PRIORITY: tuple[str, ...] = ("agy", "claude", "codex")
_DEFAULT_LOW_HEADROOM_PCT = 10.0
_DEFAULT_MIN_TARGET_HEADROOM_PCT = 25.0
_DEFAULT_COOLDOWN_SECONDS = 1800.0

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS sessions (
    host TEXT NOT NULL CHECK (host IN ('codex', 'claude', 'agy')),
    session_id TEXT NOT NULL,
    role TEXT NOT NULL CHECK (role IN (
        'portfolio-coordinator', 'project-coordinator', 'epic-coordinator',
        'leaf-worker', 'reviewer'
    )),
    status TEXT NOT NULL CHECK (status IN ('active', 'released')),
    baton_holder INTEGER NOT NULL DEFAULT 0 CHECK (baton_holder IN (0, 1)),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    baton_released_at TEXT,
    PRIMARY KEY (host, session_id)
);

CREATE TABLE IF NOT EXISTS coordinator_baton (
    name TEXT PRIMARY KEY,
    role TEXT NOT NULL DEFAULT 'portfolio-coordinator' CHECK (role IN (
        'portfolio-coordinator', 'project-coordinator', 'epic-coordinator'
    )),
    generation INTEGER NOT NULL DEFAULT 1 CHECK (generation >= 1),
    host TEXT NOT NULL CHECK (host IN ('codex', 'claude', 'agy')),
    session_id TEXT,
    launch_mode TEXT NOT NULL DEFAULT 'tmux' CHECK (launch_mode IN ('tmux', 'zellij', 'agy-ls', 'codex-queue')),
    status TEXT NOT NULL CHECK (status IN ('pending_launch', 'active', 'released')),
    pending_prompt TEXT,
    reason TEXT,
    previous_host TEXT CHECK (previous_host IS NULL OR previous_host IN ('codex', 'claude', 'agy')),
    previous_session_id TEXT,
    last_handoff_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    start_dir TEXT,
    start_repository TEXT,
    parent_name TEXT
);

CREATE TABLE IF NOT EXISTS coordinator_handoffs (
    handoff_id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    generation INTEGER NOT NULL CHECK (generation >= 1),
    from_host TEXT CHECK (from_host IS NULL OR from_host IN ('codex', 'claude', 'agy')),
    from_session_id TEXT,
    to_host TEXT NOT NULL CHECK (to_host IN ('codex', 'claude', 'agy')),
    to_session_id TEXT,
    trigger TEXT NOT NULL CHECK (trigger IN ('start', 'manual', 'low-credit', 'attach-override', 'quota-exhausted')),
    reason TEXT,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_coordinator_handoffs_name
    ON coordinator_handoffs (name, generation);

CREATE TABLE IF NOT EXISTS org_nodes (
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
    finished_at TEXT,
    fiber_id TEXT,
    fiber_kind TEXT NOT NULL DEFAULT 'delegated' CHECK (fiber_kind IN ('baton', 'delegated', 'probe'))
);

CREATE INDEX IF NOT EXISTS idx_org_nodes_baton
    ON org_nodes (baton);

CREATE INDEX IF NOT EXISTS idx_org_nodes_parent
    ON org_nodes (parent_node_id);

CREATE INDEX IF NOT EXISTS idx_org_nodes_project
    ON org_nodes (project);

CREATE INDEX IF NOT EXISTS idx_org_nodes_fiber_id
    ON org_nodes (fiber_id);

CREATE TABLE IF NOT EXISTS project_coordinator_launches (
    launch_key TEXT PRIMARY KEY,
    launch_id TEXT,
    node_id TEXT NOT NULL,
    held INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS org_outcomes (
    node_id     TEXT PRIMARY KEY,
    outcome     TEXT NOT NULL CHECK (outcome IN ('completed', 'stopped', 'paused', 'handed-over')),
    finished_at TEXT NOT NULL,
    recorded_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS policy_epochs (
    epoch_id                INTEGER PRIMARY KEY AUTOINCREMENT,
    config_sha256           TEXT NOT NULL,
    portula_version         TEXT NOT NULL,
    host_priority_json      TEXT NOT NULL,
    low_headroom_pct        REAL NOT NULL,
    min_target_headroom_pct REAL NOT NULL,
    cooldown_seconds        REAL NOT NULL,
    created_at              TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS fiber_counter (
    id       INTEGER PRIMARY KEY CHECK (id = 1),
    next_seq INTEGER NOT NULL DEFAULT 1 CHECK (next_seq >= 1)
);

CREATE TABLE IF NOT EXISTS ledger_events (
    seq                     INTEGER PRIMARY KEY AUTOINCREMENT,
    recorded_at             TEXT NOT NULL,
    policy_epoch_id         INTEGER NOT NULL REFERENCES policy_epochs(epoch_id),
    baton                   TEXT,
    baton_generation        INTEGER,
    tier                    INTEGER CHECK (tier IS NULL OR tier IN (0, 1, 2, 3)),
    fiber_id                TEXT NOT NULL,
    node_id                 TEXT,
    fiber_kind              TEXT NOT NULL CHECK (fiber_kind IN ('baton', 'delegated', 'probe')),
    event_type              TEXT NOT NULL CHECK (event_type IN (
        'genesis.backfill',
        'baton.start', 'baton.activate', 'baton.adopt_session',
        'baton.handoff', 'baton.override', 'baton.release',
        'fiber.fork', 'fiber.reconcile', 'fiber.status', 'fiber.reparent', 'fiber.retire'
    )),
    trigger                 TEXT NOT NULL,
    cause_seq               INTEGER REFERENCES ledger_events(seq),
    from_status             TEXT,
    to_status               TEXT,
    from_role               TEXT,
    to_role                 TEXT,
    from_parent_node_id     TEXT,
    to_parent_node_id       TEXT,
    parent_fiber_id         TEXT,
    source                  TEXT NOT NULL CHECK (source IN ('baton', 'hook', 'cli', 'migration')),
    host                    TEXT CHECK (host IS NULL OR host IN ('codex', 'claude', 'agy')),
    session_id              TEXT,
    agent_id                TEXT,
    raw_agent_type          TEXT,
    pid                     INTEGER,
    ppid                    INTEGER,
    proc_ancestor_node_id   TEXT,
    env_claimed_parent_id   TEXT,
    env_claimed_role        TEXT,
    actor_host              TEXT CHECK (actor_host IS NULL OR actor_host IN ('codex', 'claude', 'agy')),
    actor_session_id        TEXT,
    launch_origin           TEXT,
    label                   TEXT,
    conformance             TEXT NOT NULL CHECK (conformance IN ('allowed', 'violation')),
    residual_kind           TEXT CHECK (residual_kind IS NULL OR residual_kind IN ('structure', 'cost', 'calibration')),
    anomaly_code            TEXT,
    step_wall_seconds       REAL CHECK (step_wall_seconds IS NULL OR step_wall_seconds >= 0.0),
    detail_json             TEXT
);

CREATE INDEX IF NOT EXISTS idx_ledger_events_fiber
    ON ledger_events (fiber_id, seq);

CREATE INDEX IF NOT EXISTS idx_ledger_events_node
    ON ledger_events (node_id, seq);

CREATE INDEX IF NOT EXISTS idx_ledger_events_baton
    ON ledger_events (baton, seq);

CREATE INDEX IF NOT EXISTS idx_ledger_events_conform
    ON ledger_events (conformance, anomaly_code, seq);

CREATE TABLE IF NOT EXISTS ledger_claims (
    claim_id                 TEXT PRIMARY KEY,
    fiber_id                 TEXT NOT NULL,
    node_id                  TEXT,
    project                  TEXT,
    role                     TEXT,
    host                     TEXT,
    expected_outcome         TEXT NOT NULL CHECK (expected_outcome IN ('done', 'failed', 'released')),
    p_success                REAL NOT NULL CHECK (p_success >= 0.0 AND p_success <= 1.0),
    predicted_active_seconds REAL,
    predicted_total_seconds  REAL,
    source                   TEXT NOT NULL,
    detail_json              TEXT,
    created_at               TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_ledger_claims_fiber
    ON ledger_claims (fiber_id);

CREATE TABLE IF NOT EXISTS ledger_outcomes (
    claim_id              TEXT PRIMARY KEY REFERENCES ledger_claims(claim_id),
    fiber_id              TEXT NOT NULL,
    node_id               TEXT,
    actual_status         TEXT NOT NULL,
    actual_success        INTEGER NOT NULL CHECK (actual_success IN (0, 1)),
    calibration_error     REAL NOT NULL,
    residual              REAL NOT NULL,
    flip                  INTEGER NOT NULL CHECK (flip IN (0, 1)),
    actual_active_seconds REAL,
    actual_total_seconds  REAL,
    retired_at            TEXT NOT NULL,
    seq                   INTEGER REFERENCES ledger_events(seq)
);

CREATE INDEX IF NOT EXISTS idx_ledger_outcomes_fiber
    ON ledger_outcomes (fiber_id);
"""

_SCHEMA_TRIGGERS: tuple[str, ...] = (
    """
    CREATE TRIGGER IF NOT EXISTS trg_ledger_events_no_update
    BEFORE UPDATE ON ledger_events
    BEGIN
        SELECT RAISE(ABORT, 'ledger_events is append-only');
    END
    """,
    """
    CREATE TRIGGER IF NOT EXISTS trg_ledger_events_no_delete
    BEFORE DELETE ON ledger_events
    BEGIN
        SELECT RAISE(ABORT, 'ledger_events is append-only');
    END
    """,
)


class DamagedBatonError(PortulaError):
    """One baton's record cannot be used; the others still can."""


@dataclass(frozen=True)
class BatonSnapshot:
    """In-memory snapshot of the session, baton, handoff, and org-hierarchy rows."""

    sessions: list[dict[str, object]]
    coordinator_batons: list[dict[str, object]] = field(default_factory=list)
    handoffs: list[dict[str, object]] = field(default_factory=list)
    damaged_batons: list[dict[str, str]] = field(default_factory=list)
    org_nodes: list[dict[str, object]] = field(default_factory=list)
    # Nodes that ended completed, stopped, or paused once, and were started again since.
    lapsed_outcomes: frozenset[str] = frozenset()

    def session(self, host: str, session_id: str) -> dict[str, object] | None:
        for row in self.sessions:
            if row["host"] == host and row["session_id"] == session_id:
                return row
        return None


@dataclass(frozen=True)
class ProjectCoordinatorLaunch:
    """The assignment passed to one detached launch, including its ID when available."""

    parent_node_id: str
    project: str
    label: str
    launch_id: str | None
    ancestors: tuple[int, ...] = ()
    """PIDs strictly above the host process that runs the hook."""

    @property
    def key(self) -> str:
        return json.dumps([self.launch_id, self.parent_node_id, self.project, self.label])


def _is_running(row: sqlite3.Row | None) -> bool:
    return row is not None and row["status"] not in TERMINAL_ORG_STATUSES


def _coordinator_row(
    conn: sqlite3.Connection, launch: ProjectCoordinatorLaunch, node_id: str
) -> str | None:
    """A recorded coordinator of this assignment that keeps a new session from being one.

    It was added by ``org register``, or, without a launch ID, by any session. It counts while it
    is running, and afterwards for the processes below it.
    """
    rows = conn.execute(
        """
        SELECT node_id, status, pid FROM org_nodes
        WHERE project = ? AND parent_node_id = ? AND role = 'project-coordinator'
            AND agent_id IS NULL AND node_id != ?
            AND (source = 'cli' OR (? AND session_id IS NOT NULL))
            AND (label = ? OR (label IS NULL AND source = 'cli') OR EXISTS (
                SELECT 1 FROM ledger_events
                WHERE ledger_events.node_id = org_nodes.node_id AND ledger_events.label = ?
            ))
        ORDER BY created_at, node_id
        """,
        (
            launch.project, launch.parent_node_id, node_id, launch.launch_id is None,
            launch.label, launch.label,
        ),
    )
    for row in rows:
        if _is_running(row) or row["pid"] in launch.ancestors:
            return str(row["node_id"])
    return None


def _set_launch_claim(
    conn: sqlite3.Connection, launch: ProjectCoordinatorLaunch, node_id: str, *, held: bool = False
) -> None:
    conn.execute(
        "INSERT OR REPLACE INTO project_coordinator_launches (launch_key, launch_id, node_id, held) "
        "VALUES (?, ?, ?, ?)",
        (launch.key, launch.launch_id, node_id, held),
    )


def _ordinary_project_launch_delegation(
    conn: sqlite3.Connection, launch: ProjectCoordinatorLaunch
) -> bool:
    """Whether the launch values describe an explicit assignment below a tracked coordinator."""
    if launch.parent_node_id.startswith("baton:"):
        return False
    parent = conn.execute(
        "SELECT role FROM org_nodes WHERE node_id = ?", (launch.parent_node_id,)
    ).fetchone()
    return parent is not None and parent["role"] != "portfolio-coordinator"


def _claim_project_launch_in_tx(
    conn: sqlite3.Connection, launch: ProjectCoordinatorLaunch, node_id: str, *, is_coordinator: bool = True
) -> bool:
    """Whether *node_id* may be recorded: the first session with a launch's values counts."""
    # No launch puts a coordinator below a worker or another project's coordinator: the caller
    # named this parent itself, so this is an ordinary delegation.
    if _ordinary_project_launch_delegation(conn, launch):
        return True
    claimed = conn.execute(
        "SELECT node_id, held FROM project_coordinator_launches WHERE launch_key = ?", (launch.key,)
    ).fetchone()
    if claimed is not None:
        if claimed["node_id"] == node_id:
            return True
        owner = conn.execute(
            "SELECT status, pid FROM org_nodes WHERE node_id = ?", (claimed["node_id"],)
        ).fetchone()
        # Closing a helper and explicitly registering the correct conversation transfers its
        # launch ID when that conversation starts. Match the recorded assignment and session.
        if (
            launch.launch_id is not None
            and is_coordinator
            and owner is not None
            and not _is_running(owner)
            and conn.execute(
                """
                SELECT 1 FROM org_nodes
                WHERE node_id = ? AND source = 'cli' AND role = 'project-coordinator'
                    AND status IN ('active', 'waiting') AND agent_id IS NULL
                    AND node_id = host || ':' || session_id
                    AND parent_node_id = ? AND project = ? AND label = ?
                """,
                (node_id, launch.parent_node_id, launch.project, launch.label),
            ).fetchone() is not None
        ):
            _set_launch_claim(conn, launch, node_id)
            return True
        # A UUID claim otherwise stays with its owner. A successor can reuse legacy values
        # once the coordinator is finished and has released any hold from a resume.
        if (
            launch.launch_id is not None
            or claimed["held"]
            or _is_running(owner)
            or (owner is not None and owner["pid"] in launch.ancestors)
        ):
            return False
    elif launch.launch_id is not None and conn.execute(
        "SELECT 1 FROM project_coordinator_launches WHERE launch_id = ?", (launch.launch_id,)
    ).fetchone():
        return True  # Same launch, different values: the caller changed them itself.

    previous = _coordinator_row(conn, launch, node_id)
    if previous is not None:
        _set_launch_claim(conn, launch, previous)
        return False
    if is_coordinator:  # Process lineage may have classified this session as a worker.
        _set_launch_claim(conn, launch, node_id)
    return True


def _columns(conn: sqlite3.Connection, table: str) -> set[str]:
    """The columns of *table*, or an empty set if it does not exist."""
    return {str(row["name"]) for row in conn.execute(f"PRAGMA table_info({table})")}


# 0.1.0 and 0.2.0 named a baton by its workstream, and had one coordinator role for all of them.
_LEGACY_ROLE = "workstream-coordinator"


def _legacy_baton_role(parent_name: object) -> str:
    return "portfolio-coordinator" if parent_name is None else "project-coordinator"


def _baton_roles(conn: sqlite3.Connection) -> dict[str, str]:
    """The role of every baton by name, whichever release wrote the table."""
    roles: dict[str, str] = {}
    for row in conn.execute("SELECT * FROM coordinator_baton"):
        columns = row.keys()
        if "role" in columns:
            role = str(row["role"])
        else:
            role = _legacy_baton_role(
                row["parent_workstream"] if "parent_workstream" in columns else None
            )
        roles[str(row["name" if "name" in columns else "workstream"])] = role
    return roles


def _legacy_child_sessions(conn: sqlite3.Connection) -> set[tuple[str, str]]:
    """The sessions that hold or held a baton with a parent, if an earlier release wrote the tables."""
    if "parent_workstream" not in _columns(conn, "coordinator_baton"):
        return set()
    rows = conn.execute(
        """
        SELECT host, session_id FROM coordinator_baton WHERE parent_workstream IS NOT NULL
        UNION SELECT h.to_host, h.to_session_id FROM coordinator_handoffs AS h
        JOIN coordinator_baton AS b USING (workstream) WHERE b.parent_workstream IS NOT NULL
        UNION SELECT h.from_host, h.from_session_id FROM coordinator_handoffs AS h
        JOIN coordinator_baton AS b USING (workstream) WHERE b.parent_workstream IS NOT NULL
        """
    )
    return {(row["host"], row["session_id"]) for row in rows}


def _org_rows(conn: sqlite3.Connection) -> list[dict[str, object]]:
    """The rows of ``org_nodes`` as this release names them, whichever release wrote the table."""
    columns = _columns(conn, "org_nodes")
    if not columns:
        return []
    rows = [
        dict(row)
        for row in conn.execute("SELECT * FROM org_nodes ORDER BY rtrim(created_at, 'Z'), node_id ASC")
    ]
    if "baton" in columns:
        return rows
    roles = _baton_roles(conn)
    taken = {str(row["node_id"]) for row in rows}

    def renamed(node_id: object) -> object:
        if not isinstance(node_id, str):
            return node_id
        if node_id.startswith("ws:"):
            return f"baton:{node_id[len('ws:'):]}"
        if node_id.startswith("baton:"):
            # The prefix was free then: a node that used it must not pass for a baton's own node.
            node_id = f"node:{node_id}"
            while node_id in taken:
                node_id = f"node:{node_id}"
        return node_id

    for row in rows:
        baton = row.pop("workstream")
        row["node_id"] = renamed(row["node_id"])
        row["parent_node_id"] = renamed(row["parent_node_id"])
        row["baton"] = baton
        if row["source"] == "baton":
            row["role"] = roles.get(str(baton), "portfolio-coordinator")
        elif row["role"] == _LEGACY_ROLE:
            row["role"] = "portfolio-coordinator"
    return rows


def _create_schema(conn: sqlite3.Connection) -> None:
    for statement in _SCHEMA_SQL.strip().split(";"):
        if statement.strip():
            conn.execute(statement)
    for trigger_sql in _SCHEMA_TRIGGERS:
        conn.execute(trigger_sql)


def _widen_launch_modes(conn: sqlite3.Connection) -> None:
    """Rebuild a baton table whose CHECK predates the ``zellij`` launch mode, keeping every row.

    SQLite cannot alter a CHECK constraint, so the rows move to a table with the current one.
    """
    table = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'coordinator_baton'"
    ).fetchone()
    if table is None or "'zellij'" in str(table[0]):
        return
    conn.execute("ALTER TABLE coordinator_baton RENAME TO coordinator_baton_modes")
    _create_schema(conn)
    columns = ", ".join(sorted(_columns(conn, "coordinator_baton") & _columns(conn, "coordinator_baton_modes")))
    # A damaged row stays as damaged as it was, instead of failing every write to the store.
    conn.execute("PRAGMA ignore_check_constraints = ON")
    try:
        conn.execute(
            f"INSERT INTO coordinator_baton ({columns}) SELECT {columns} FROM coordinator_baton_modes"
        )
    finally:
        conn.execute("PRAGMA ignore_check_constraints = OFF")
    conn.execute("DROP TABLE coordinator_baton_modes")


def _widen_handoff_triggers(conn: sqlite3.Connection) -> None:
    """Rebuild a handoff log whose CHECK predates the ``quota-exhausted`` trigger, keeping every row."""
    table = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'coordinator_handoffs'"
    ).fetchone()
    if table is None or "'quota-exhausted'" in str(table[0]):
        return
    # An index keeps its name when its table is renamed, which would hide the new one.
    conn.execute("DROP INDEX IF EXISTS idx_coordinator_handoffs_name")
    conn.execute("ALTER TABLE coordinator_handoffs RENAME TO coordinator_handoffs_triggers")
    _create_schema(conn)
    columns = ", ".join(
        sorted(_columns(conn, "coordinator_handoffs") & _columns(conn, "coordinator_handoffs_triggers"))
    )
    # The IDs are copied, so the log goes on after its last row. A damaged row stays as it was.
    conn.execute("PRAGMA ignore_check_constraints = ON")
    try:
        conn.execute(
            f"INSERT INTO coordinator_handoffs ({columns}) "
            f"SELECT {columns} FROM coordinator_handoffs_triggers ORDER BY handoff_id"
        )
    finally:
        conn.execute("PRAGMA ignore_check_constraints = OFF")
    conn.execute("DROP TABLE coordinator_handoffs_triggers")


def _prepare_schema(conn: sqlite3.Connection) -> None:
    """Upgrade tables in this write transaction, keeping every existing row."""
    _upgrade_tables(conn)
    _widen_launch_modes(conn)
    _widen_handoff_triggers(conn)


def _upgrade_tables(conn: sqlite3.Connection) -> None:
    org_columns = _columns(conn, "org_nodes")
    if "baton" in org_columns:
        # Add missing columns before _create_schema attempts to index them. Older
        # workstream-named tables receive them when they are rebuilt below.
        if "project" not in org_columns:
            conn.execute("ALTER TABLE org_nodes ADD COLUMN project TEXT")
        if "fiber_id" not in org_columns:
            conn.execute("ALTER TABLE org_nodes ADD COLUMN fiber_id TEXT")
        if "fiber_kind" not in org_columns:
            conn.execute(
                "ALTER TABLE org_nodes ADD COLUMN fiber_kind TEXT NOT NULL DEFAULT 'delegated' "
                "CHECK (fiber_kind IN ('baton', 'delegated', 'probe'))"
            )
    legacy: list[str] = []
    for table, added in (
        ("sessions", "baton_holder"),
        ("coordinator_baton", "name"),
        ("coordinator_handoffs", "name"),
        ("org_nodes", "baton"),
    ):
        columns = _columns(conn, table)
        if columns and added not in columns:
            legacy.append(table)
    if not legacy:
        _create_schema(conn)
        return

    # Read under the old names, before the tables are replaced.
    org_rows = _org_rows(conn) if "org_nodes" in legacy else []
    child_sessions = _legacy_child_sessions(conn)
    # An index keeps its name when its table is renamed, which would hide the new one.
    for index in (
        "idx_coordinator_handoffs_workstream", "idx_org_nodes_workstream", "idx_org_nodes_parent",
        "idx_org_nodes_project", "idx_org_nodes_fiber_id",
    ):
        conn.execute(f"DROP INDEX IF EXISTS {index}")
    for table in legacy:
        conn.execute(f"ALTER TABLE {table} RENAME TO {table}_legacy")
    _create_schema(conn)
    # A damaged row stays as damaged as it was, instead of failing every write to the store.
    conn.execute("PRAGMA ignore_check_constraints = ON")
    try:
        for table in legacy:
            old = _columns(conn, f"{table}_legacy")
            if table == "org_nodes":
                for row in org_rows:
                    conn.execute(
                        f"INSERT INTO org_nodes ({', '.join(row)}) "
                        f"VALUES ({', '.join('?' * len(row))})",
                        tuple(row.values()),
                    )
            else:
                values = {column: column for column in _columns(conn, table) & old}
                if table == "sessions":
                    holder = f"role = '{_LEGACY_ROLE}'"
                    values["role"] = f"CASE WHEN {holder} THEN 'portfolio-coordinator' ELSE role END"
                    values["baton_holder"] = f"CASE WHEN {holder} THEN 1 ELSE 0 END"
                    if "baton_released_at" not in old:
                        # Only a baton leaving a coordinator session ever released its row, so an
                        # already released one was left by its baton, and its last update is when.
                        values["baton_released_at"] = (
                            f"CASE WHEN {holder} AND status = 'released' THEN updated_at END"
                        )
                else:
                    values["name"] = "workstream"
                if table == "coordinator_baton":
                    parent = "parent_workstream" if "parent_workstream" in old else "NULL"
                    values["parent_name"] = parent
                    values["role"] = (
                        f"CASE WHEN {parent} IS NULL THEN 'portfolio-coordinator' "
                        "ELSE 'project-coordinator' END"
                    )
                conn.execute(
                    f"INSERT INTO {table} ({', '.join(values)}) "
                    f"SELECT {', '.join(values.values())} FROM {table}_legacy"
                )
            conn.execute(f"DROP TABLE {table}_legacy")
        conn.executemany(
            "UPDATE sessions SET role = 'project-coordinator' "
            "WHERE baton_holder = 1 AND host = ? AND session_id = ?",
            child_sessions,
        )
    finally:
        conn.execute("PRAGMA ignore_check_constraints = OFF")


def _check_baton_parent_cycle_in_tx(
    conn: sqlite3.Connection,
    *,
    name: str,
    parent_name: str | None,
) -> None:
    """Refuse self-parenting or cycles across ``coordinator_baton.parent_name`` chains."""
    if parent_name is None:
        return
    if parent_name == name:
        raise PortulaError(f"coord: baton {name!r} cannot be its own parent")
    seen = {name}
    cursor: str | None = parent_name
    while cursor is not None:
        if cursor in seen:
            raise PortulaError(
                f"coord: --parent {parent_name!r} would create a baton parent cycle "
                f"involving {name!r}"
            )
        seen.add(cursor)
        row = conn.execute(
            "SELECT parent_name FROM coordinator_baton WHERE name = ?",
            (cursor,),
        ).fetchone()
        cursor = (
            str(row["parent_name"])
            if row is not None and row["parent_name"] is not None
            else None
        )


def _default_role_in_tx(conn: sqlite3.Connection, *, parent_name: str | None) -> str:
    """The role of a new baton under *parent_name*, whose own record may be missing or damaged."""
    parent: dict[str, object] | None = None
    if parent_name is not None:
        with suppress(DamagedBatonError):
            parent = _fetch_baton(conn, parent_name)
    return default_baton_role(
        parent_role=str(parent["role"]) if parent is not None else None,
        has_parent=parent_name is not None,
    )


def _check_org_parent_cycle_in_tx(
    conn: sqlite3.Connection,
    *,
    node_id: str,
    parent_node_id: str | None,
) -> None:
    """Refuse self-parenting or ancestor cycles in ``org_nodes.parent_node_id``."""
    if parent_node_id is None:
        return
    if parent_node_id == node_id:
        raise PortulaError(f"org: node {node_id!r} cannot be its own parent")
    seen = {node_id}
    cursor: str | None = parent_node_id
    while cursor is not None:
        if cursor in seen:
            raise PortulaError(
                f"org: parent {parent_node_id!r} would create a hierarchy cycle involving {node_id!r}"
            )
        seen.add(cursor)
        row = conn.execute(
            "SELECT parent_node_id FROM org_nodes WHERE node_id = ?",
            (cursor,),
        ).fetchone()
        cursor = (
            str(row["parent_node_id"])
            if row is not None and row["parent_node_id"] is not None
            else None
        )


def _next_fiber_counter_in_tx(conn: sqlite3.Connection) -> int:
    conn.execute("INSERT OR IGNORE INTO fiber_counter (id, next_seq) VALUES (1, 1)")
    row = conn.execute("SELECT next_seq FROM fiber_counter WHERE id = 1").fetchone()
    assert row is not None
    counter = int(row["next_seq"])
    conn.execute("UPDATE fiber_counter SET next_seq = ? WHERE id = 1", (counter + 1,))
    return counter


def _allocate_fiber_id_in_tx(conn: sqlite3.Connection, *, deterministic_key: str | None = None) -> str:
    counter = _next_fiber_counter_in_tx(conn)
    entropy = (
        hashlib.sha256(f"{deterministic_key}:{counter}".encode("utf-8")).hexdigest()[:8]
        if deterministic_key is not None
        else None
    )
    return format_fiber_id(counter, entropy)


def _current_epoch_id_in_tx(conn: sqlite3.Connection) -> int:
    row = conn.execute("SELECT epoch_id FROM policy_epochs ORDER BY epoch_id DESC LIMIT 1").fetchone()
    assert row is not None
    return int(row["epoch_id"])


def _ensure_policy_epoch_in_tx(
    conn: sqlite3.Connection,
    *,
    host_priority: tuple[str, ...],
    low_headroom_pct: float,
    min_target_headroom_pct: float,
    cooldown_seconds: float,
    created_at: str,
) -> int:
    host_priority_json = json.dumps(list(host_priority), separators=(",", ":"))
    config_sha256 = compute_policy_config_sha256(
        portula_version=__version__,
        host_priority=host_priority,
        low_headroom_pct=low_headroom_pct,
        min_target_headroom_pct=min_target_headroom_pct,
        cooldown_seconds=cooldown_seconds,
    )
    latest = conn.execute(
        "SELECT * FROM policy_epochs ORDER BY epoch_id DESC LIMIT 1"
    ).fetchone()
    if latest is not None and (
        latest["config_sha256"] == config_sha256
        and latest["portula_version"] == __version__
        and latest["host_priority_json"] == host_priority_json
        and float(latest["low_headroom_pct"]) == float(low_headroom_pct)
        and float(latest["min_target_headroom_pct"]) == float(min_target_headroom_pct)
        and float(latest["cooldown_seconds"]) == float(cooldown_seconds)
    ):
        return int(latest["epoch_id"])

    cur = conn.execute(
        """
        INSERT INTO policy_epochs (
            config_sha256, portula_version, host_priority_json,
            low_headroom_pct, min_target_headroom_pct, cooldown_seconds, created_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        (
            config_sha256,
            __version__,
            host_priority_json,
            float(low_headroom_pct),
            float(min_target_headroom_pct),
            float(cooldown_seconds),
            created_at,
        ),
    )
    assert cur.lastrowid is not None
    return int(cur.lastrowid)


def _lookup_org_parent_info_in_tx(
    conn: sqlite3.Connection, parent_node_id: str | None
) -> tuple[bool, str | None, str | None, str | None, str | None]:
    """Return ``(exists, status, role, fiber_kind, fiber_id)`` for *parent_node_id*."""
    if parent_node_id is None:
        return True, None, None, None, None
    row = conn.execute(
        "SELECT status, role, fiber_kind, fiber_id FROM org_nodes WHERE node_id = ?",
        (parent_node_id,),
    ).fetchone()
    if row is None:
        return False, None, None, None, None
    return (
        True,
        str(row["status"]),
        str(row["role"]),
        str(row["fiber_kind"]) if row["fiber_kind"] is not None else "delegated",
        str(row["fiber_id"]) if row["fiber_id"] is not None else None,
    )


def _reject_portfolio_non_project_parent_in_tx(
    conn: sqlite3.Connection, *, role: str, parent_node_id: str | None
) -> None:
    """Keep active portfolio rows from owning anything but project coordinators."""
    if parent_node_id is None or role == "project-coordinator":
        return
    parent = conn.execute(
        "SELECT role, status FROM org_nodes WHERE node_id = ?", (parent_node_id,)
    ).fetchone()
    if (
        parent is not None
        and parent["role"] == "portfolio-coordinator"
        and parent["status"] in ("active", "waiting")
    ):
        raise PortulaError(
            "org: portfolio coordinator may dispatch only to project-coordinator; "
            f"cannot assign {role} directly to {parent_node_id!r} ({parent['status']})"
        )


def _append_ledger_event_in_tx(
    conn: sqlite3.Connection,
    *,
    recorded_at: str,
    baton: str | None,
    baton_generation: int | None,
    fiber_id: str,
    node_id: str | None,
    fiber_kind: str,
    event_type: str,
    trigger: str,
    source: str,
    conformance: str,
    residual_kind: str | None = None,
    anomaly_code: str | None = None,
    cause_seq: int | None = None,
    from_status: str | None = None,
    to_status: str | None = None,
    from_role: str | None = None,
    to_role: str | None = None,
    from_parent_node_id: str | None = None,
    to_parent_node_id: str | None = None,
    parent_fiber_id: str | None = None,
    host: str | None = None,
    session_id: str | None = None,
    agent_id: str | None = None,
    raw_agent_type: str | None = None,
    pid: int | None = None,
    ppid: int | None = None,
    proc_ancestor_node_id: str | None = None,
    env_claimed_parent_id: str | None = None,
    env_claimed_role: str | None = None,
    actor_host: str | None = None,
    actor_session_id: str | None = None,
    launch_origin: str | None = None,
    label: str | None = None,
    detail: Mapping[str, object] | None = None,
    compute_wall: bool = True,
) -> int:
    epoch_id = _current_epoch_id_in_tx(conn)
    tier = role_tier(to_role or from_role, fiber_kind=fiber_kind)
    step_wall_seconds: float | None = None
    if compute_wall:
        prev = conn.execute(
            "SELECT recorded_at FROM ledger_events WHERE fiber_id = ? ORDER BY seq DESC LIMIT 1",
            (fiber_id,),
        ).fetchone()
        if prev is not None:
            step_wall_seconds = compute_step_wall_seconds(str(prev["recorded_at"]), recorded_at)

    if parent_fiber_id is None and to_parent_node_id is not None:
        prow = conn.execute(
            "SELECT fiber_id FROM org_nodes WHERE node_id = ?",
            (to_parent_node_id,),
        ).fetchone()
        if prow is not None and prow["fiber_id"] is not None:
            parent_fiber_id = str(prow["fiber_id"])

    detail_json = json.dumps(dict(detail), sort_keys=True) if detail is not None else None
    cur = conn.execute(
        """
        INSERT INTO ledger_events (
            recorded_at, policy_epoch_id, baton, baton_generation, tier,
            fiber_id, node_id, fiber_kind, event_type, trigger, cause_seq,
            from_status, to_status, from_role, to_role,
            from_parent_node_id, to_parent_node_id, parent_fiber_id,
            source, host, session_id, agent_id, raw_agent_type, pid, ppid,
            proc_ancestor_node_id, env_claimed_parent_id, env_claimed_role,
            actor_host, actor_session_id, launch_origin, label,
            conformance, residual_kind, anomaly_code, step_wall_seconds, detail_json
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            recorded_at,
            epoch_id,
            baton,
            baton_generation,
            tier,
            fiber_id,
            node_id,
            fiber_kind,
            event_type,
            trigger,
            cause_seq,
            from_status,
            to_status,
            from_role,
            to_role,
            from_parent_node_id,
            to_parent_node_id,
            parent_fiber_id,
            source,
            host,
            session_id,
            agent_id,
            raw_agent_type,
            pid,
            ppid,
            proc_ancestor_node_id,
            env_claimed_parent_id,
            env_claimed_role,
            actor_host,
            actor_session_id,
            launch_origin,
            label,
            conformance,
            residual_kind,
            anomaly_code,
            step_wall_seconds,
            detail_json,
        ),
    )
    assert cur.lastrowid is not None
    return int(cur.lastrowid)


def _grade_and_append_org_event_in_tx(
    conn: sqlite3.Connection,
    *,
    recorded_at: str,
    baton: str | None,
    fiber_id: str,
    node_id: str,
    fiber_kind: str,
    event_type: str,
    trigger: str,
    source: str,
    from_status: str | None,
    to_status: str,
    from_role: str | None,
    to_role: str,
    from_parent_node_id: str | None,
    to_parent_node_id: str | None,
    parent_exists: bool,
    parent_status: str | None,
    parent_role: str | None,
    parent_fiber_kind: str | None,
    parent_fiber_id: str | None,
    host: str | None,
    session_id: str | None,
    agent_id: str | None,
    raw_agent_type: str | None = None,
    pid: int | None = None,
    ppid: int | None = None,
    proc_ancestor_node_id: str | None = None,
    env_claimed_parent_id: str | None = None,
    env_claimed_role: str | None = None,
    actor_host: str | None = None,
    actor_session_id: str | None = None,
    launch_origin: str | None = None,
    label: str | None = None,
    cause_seq: int | None = None,
    inherited_env_leak: bool = False,
    pending_native_role: bool = False,
    detail: Mapping[str, object] | None = None,
) -> int:
    """Grade an org transition against ``(S x S) \\ T`` and append it to ``ledger_events``."""
    grade = grade_transition(
        event_type=event_type,
        fiber_kind=fiber_kind,
        source=source,
        from_status=from_status,
        to_status=to_status,
        from_role=from_role,
        to_role=to_role,
        from_parent_node_id=from_parent_node_id,
        to_parent_node_id=to_parent_node_id,
        parent_exists=parent_exists,
        parent_status=parent_status,
        parent_role=parent_role,
        parent_fiber_kind=parent_fiber_kind,
        trigger=trigger,
        inherited_env_leak=inherited_env_leak,
        pending_native_role=pending_native_role,
    )
    return _append_ledger_event_in_tx(
        conn,
        recorded_at=recorded_at,
        baton=baton,
        baton_generation=None,
        fiber_id=fiber_id,
        node_id=node_id,
        fiber_kind=fiber_kind,
        event_type=event_type,
        trigger=trigger,
        cause_seq=cause_seq,
        source=source,
        conformance=grade.conformance,
        residual_kind=grade.residual_kind,
        anomaly_code=grade.anomaly_code,
        from_status=from_status,
        to_status=to_status,
        from_role=from_role,
        to_role=to_role,
        from_parent_node_id=from_parent_node_id,
        to_parent_node_id=to_parent_node_id,
        parent_fiber_id=parent_fiber_id,
        host=host,
        session_id=session_id,
        agent_id=agent_id,
        raw_agent_type=raw_agent_type,
        pid=pid,
        ppid=ppid,
        proc_ancestor_node_id=proc_ancestor_node_id,
        env_claimed_parent_id=env_claimed_parent_id,
        env_claimed_role=env_claimed_role,
        actor_host=actor_host,
        actor_session_id=actor_session_id,
        launch_origin=launch_origin,
        label=label,
        detail=detail,
    )


def _record_org_mutation_events_in_tx(
    conn: sqlite3.Connection,
    *,
    existing: sqlite3.Row,
    updated_row: sqlite3.Row,
    fiber_id: str,
    fiber_kind: str,
    source: str,
    trigger: str,
    timestamp: str,
    raw_agent_type: str | None = None,
    ppid: int | None = None,
    proc_ancestor_node_id: str | None = None,
    env_claimed_parent_id: str | None = None,
    env_claimed_role: str | None = None,
    inherited_env_leak: bool = False,
    pending_native_role: bool = False,
    actor_host: str | None = None,
    actor_session_id: str | None = None,
    launch_origin: str | None = None,
) -> None:
    """Append ``fiber.reparent`` / ``fiber.status`` / ``fiber.retire`` / ``fiber.reconcile`` for an update."""
    norm_id = str(updated_row["node_id"])
    from_status = str(existing["status"])
    to_status = str(updated_row["status"])
    from_role = str(existing["role"])
    to_role = str(updated_row["role"])
    from_parent = str(existing["parent_node_id"]) if existing["parent_node_id"] is not None else None
    to_parent = str(updated_row["parent_node_id"]) if updated_row["parent_node_id"] is not None else None
    parent_changed = from_parent != to_parent
    status_changed = from_status != to_status
    entering_terminal = to_status in TERMINAL_ORG_STATUSES and from_status not in TERMINAL_ORG_STATUSES

    p_exists, p_status, p_role, p_kind, p_fiber_id = _lookup_org_parent_info_in_tx(conn, to_parent)
    common = dict(
        recorded_at=timestamp,
        baton=str(updated_row["baton"]) if updated_row["baton"] is not None else None,
        fiber_id=fiber_id,
        node_id=norm_id,
        fiber_kind=fiber_kind,
        trigger=trigger,
        source=source,
        from_role=from_role,
        to_role=to_role,
        from_parent_node_id=from_parent,
        to_parent_node_id=to_parent,
        parent_exists=p_exists,
        parent_status=p_status,
        parent_role=p_role,
        parent_fiber_kind=p_kind,
        parent_fiber_id=p_fiber_id,
        host=str(updated_row["host"]) if updated_row["host"] is not None else None,
        session_id=str(updated_row["session_id"]) if updated_row["session_id"] is not None else None,
        agent_id=str(updated_row["agent_id"]) if updated_row["agent_id"] is not None else None,
        raw_agent_type=raw_agent_type,
        pid=int(updated_row["pid"]) if type(updated_row["pid"]) is int and updated_row["pid"] >= 1 else None,
        ppid=ppid,
        proc_ancestor_node_id=proc_ancestor_node_id,
        env_claimed_parent_id=env_claimed_parent_id,
        env_claimed_role=env_claimed_role,
        actor_host=actor_host,
        actor_session_id=actor_session_id,
        launch_origin=launch_origin,
        label=str(updated_row["label"]) if updated_row["label"] is not None else None,
        inherited_env_leak=inherited_env_leak,
    )

    cause_seq: int | None = None
    if parent_changed:
        cause_seq = _grade_and_append_org_event_in_tx(
            conn,
            event_type="fiber.reparent",
            from_status=from_status,
            to_status=from_status if status_changed else to_status,
            **common,
        )

    if status_changed:
        ev_type = "fiber.retire" if entering_terminal else "fiber.status"
        status_seq = _grade_and_append_org_event_in_tx(
            conn,
            event_type=ev_type,
            cause_seq=cause_seq,
            from_status=from_status,
            to_status=to_status,
            **common,
        )
        if entering_terminal:
            _score_claims_on_retire_in_tx(
                conn,
                fiber_id=fiber_id,
                node_id=norm_id,
                actual_status=to_status,
                retired_at=timestamp,
                retire_seq=status_seq,
            )

    if not parent_changed and not status_changed:
        _grade_and_append_org_event_in_tx(
            conn,
            event_type="fiber.reconcile",
            from_status=from_status,
            to_status=to_status,
            pending_native_role=pending_native_role,
            **common,
        )


def _score_claims_on_retire_in_tx(
    conn: sqlite3.Connection,
    *,
    fiber_id: str,
    node_id: str | None,
    actual_status: str,
    retired_at: str,
    retire_seq: int,
) -> None:
    """Score any unscored ``ledger_claims`` rows for *fiber_id* into ``ledger_outcomes``."""
    open_claims = conn.execute(
        """
        SELECT c.* FROM ledger_claims AS c
        LEFT JOIN ledger_outcomes AS o ON o.claim_id = c.claim_id
        WHERE c.fiber_id = ? AND o.claim_id IS NULL
        ORDER BY c.created_at ASC, c.claim_id ASC
        """,
        (fiber_id,),
    ).fetchall()
    if not open_claims:
        return
    fiber_events = conn.execute(
        "SELECT recorded_at, from_status, to_status, step_wall_seconds FROM ledger_events WHERE fiber_id = ? ORDER BY seq ASC",
        (fiber_id,),
    ).fetchall()
    active_secs, total_secs = compute_fiber_durations(fiber_events)
    for claim_row in open_claims:
        scored = score_claim_outcome(
            p_success=float(claim_row["p_success"]),
            actual_status=actual_status,
            actual_active_seconds=active_secs,
            actual_total_seconds=total_secs,
        )
        conn.execute(
            """
            INSERT INTO ledger_outcomes (
                claim_id, fiber_id, node_id, actual_status, actual_success,
                calibration_error, residual, flip, actual_active_seconds,
                actual_total_seconds, retired_at, seq
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                claim_row["claim_id"],
                fiber_id,
                claim_row["node_id"] if claim_row["node_id"] is not None else node_id,
                scored["actual_status"],
                scored["actual_success"],
                scored["calibration_error"],
                scored["residual"],
                scored["flip"],
                scored["actual_active_seconds"],
                scored["actual_total_seconds"],
                retired_at,
                retire_seq,
            ),
        )


def _sync_baton_org_node_in_tx(
    conn: sqlite3.Connection,
    baton: Mapping[str, object],
    *,
    timestamp: str,
    overwrite_parent: bool = False,
    fiber_id: str | None = None,
    allocate_fiber: bool = True,
) -> sqlite3.Row:
    """Synchronize the ``baton:<name>`` row in ``org_nodes`` with *baton*."""
    name = str(baton["name"])
    node_id = f"baton:{name}"
    parent_name = baton.get("parent_name")
    default_parent = f"baton:{parent_name}" if parent_name is not None else None
    is_released = baton["status"] == "released"
    node_status = "released" if is_released else "active"

    existing = conn.execute(
        "SELECT parent_node_id, label, finished_at, fiber_id FROM org_nodes WHERE node_id = ?",
        (node_id,),
    ).fetchone()
    if existing is None:
        parent_node_id = default_parent
        _check_org_parent_cycle_in_tx(conn, node_id=node_id, parent_node_id=parent_node_id)
        eff_fiber_id = (
            fiber_id
            if fiber_id is not None
            else (_allocate_fiber_id_in_tx(conn) if allocate_fiber else None)
        )
        conn.execute(
            """
            INSERT INTO org_nodes (
                node_id, parent_node_id, baton, role, host, session_id,
                agent_id, pid, label, status, source, created_at, updated_at, finished_at,
                fiber_id, fiber_kind
            ) VALUES (?, ?, ?, ?, ?, ?, NULL, NULL, NULL, ?, 'baton', ?, ?, ?, ?, 'baton')
            """,
            (
                node_id,
                parent_node_id,
                name,
                baton["role"],
                baton["host"],
                baton["session_id"],
                node_status,
                str(baton["created_at"]),
                timestamp,
                timestamp if is_released else None,
                eff_fiber_id,
            ),
        )
        row = conn.execute("SELECT * FROM org_nodes WHERE node_id = ?", (node_id,)).fetchone()
        assert row is not None
        return row

    parent_node_id = default_parent if overwrite_parent else existing["parent_node_id"]
    _check_org_parent_cycle_in_tx(conn, node_id=node_id, parent_node_id=parent_node_id)
    next_label = None if overwrite_parent else existing["label"]
    next_finished = timestamp if is_released else None
    eff_fiber_id = (
        fiber_id
        if fiber_id is not None
        else (
            str(existing["fiber_id"])
            if existing["fiber_id"] is not None
            else (_allocate_fiber_id_in_tx(conn) if allocate_fiber else None)
        )
    )
    conn.execute(
        """
        UPDATE org_nodes
        SET parent_node_id = ?,
            baton = ?,
            role = ?,
            host = ?,
            session_id = ?,
            label = ?,
            status = ?,
            source = 'baton',
            updated_at = later_timestamp(updated_at, ?),
            finished_at = ?,
            fiber_id = ?,
            fiber_kind = 'baton'
        WHERE node_id = ?
        """,
        (
            parent_node_id,
            name,
            baton["role"],
            baton["host"],
            baton["session_id"],
            next_label,
            node_status,
            timestamp,
            next_finished,
            eff_fiber_id,
            node_id,
        ),
    )
    row = conn.execute("SELECT * FROM org_nodes WHERE node_id = ?", (node_id,)).fetchone()
    assert row is not None
    return row


def _backfill_baton_org_nodes(conn: sqlite3.Connection) -> None:
    """Populate missing ``baton:<name>`` rows on first write to an upgraded 0.1.0/0.2.0 store."""
    for row in conn.execute("SELECT * FROM coordinator_baton ORDER BY name ASC").fetchall():
        try:
            baton = _baton_dict(row)
        except PortulaError:
            continue
        node_id = f"baton:{baton['name']}"
        present = conn.execute(
            "SELECT 1 FROM org_nodes WHERE node_id = ?",
            (node_id,),
        ).fetchone()
        if present is None:
            _sync_baton_org_node_in_tx(
                conn,
                baton,
                timestamp=str(baton["updated_at"]),
                overwrite_parent=False,
                allocate_fiber=False,
            )


def _backfill_ledger_events_in_tx(conn: sqlite3.Connection) -> None:
    """Assign fresh fibers and emit ``genesis.backfill`` events for pre-upgrade ``org_nodes`` rows."""
    pending_rows = conn.execute(
        "SELECT * FROM org_nodes WHERE fiber_id IS NULL ORDER BY rtrim(created_at, 'Z'), node_id ASC"
    ).fetchall()
    if not pending_rows:
        return

    assigned_fibers: dict[str, str] = {
        str(r["node_id"]): str(r["fiber_id"])
        for r in conn.execute("SELECT node_id, fiber_id FROM org_nodes WHERE fiber_id IS NOT NULL").fetchall()
    }
    baton_gens: dict[str, int] = {}
    for brow in conn.execute("SELECT name, generation FROM coordinator_baton").fetchall():
        if type(brow["generation"]) is int and brow["generation"] >= 1:
            baton_gens[str(brow["name"])] = int(brow["generation"])

    pending_by_id = {str(r["node_id"]): r for r in pending_rows}

    def order_group(candidates: list[sqlite3.Row]) -> list[sqlite3.Row]:
        ordered: list[sqlite3.Row] = []
        remaining = {str(r["node_id"]): r for r in candidates}
        while remaining:
            ready = [
                r
                for nid, r in remaining.items()
                if r["parent_node_id"] is None or str(r["parent_node_id"]) not in remaining
            ]
            if not ready:
                # Break any unexpected cycle deterministically.
                ready = [min(remaining.values(), key=lambda r: (str(r["created_at"]).rstrip("Z"), str(r["node_id"])))]
            else:
                ready.sort(key=lambda r: (str(r["created_at"]).rstrip("Z"), str(r["node_id"])))
            for row in ready:
                ordered.append(row)
                del remaining[str(row["node_id"])]
        return ordered

    baton_pending = [r for r in pending_rows if r["source"] == "baton"]
    other_pending = [r for r in pending_rows if r["source"] != "baton"]
    ordered_rows = [*order_group(baton_pending), *order_group(other_pending)]

    for row in ordered_rows:
        nid = str(row["node_id"])
        raw_kind = row["fiber_kind"] if "fiber_kind" in row.keys() else None
        fiber_kind = "baton" if row["source"] == "baton" else (str(raw_kind) if raw_kind in FIBER_KINDS else "delegated")
        fiber_id = _allocate_fiber_id_in_tx(conn, deterministic_key=f"genesis.backfill:{nid}")
        conn.execute(
            "UPDATE org_nodes SET fiber_id = ?, fiber_kind = ? WHERE node_id = ?",
            (fiber_id, fiber_kind, nid),
        )
        assigned_fibers[nid] = fiber_id

        parent_id = str(row["parent_node_id"]) if row["parent_node_id"] is not None else None
        parent_fiber_id = assigned_fibers.get(parent_id) if parent_id is not None else None
        if parent_fiber_id is None and parent_id in pending_by_id:
            parent_fiber_id = assigned_fibers.get(parent_id)
        raw_host = row["host"] if row["host"] in HOSTS else None
        baton_name = str(row["baton"]) if row["baton"] is not None else None
        raw_pid = row["pid"]
        pid = int(raw_pid) if type(raw_pid) is int and raw_pid >= 1 else None
        recorded_at = str(row["updated_at"] or row["created_at"] or utc_now())
        _append_ledger_event_in_tx(
            conn,
            recorded_at=recorded_at,
            baton=baton_name,
            baton_generation=baton_gens.get(baton_name) if (row["source"] == "baton" and baton_name) else None,
            fiber_id=fiber_id,
            node_id=nid,
            fiber_kind=fiber_kind,
            event_type="genesis.backfill",
            trigger="migration.genesis_backfill",
            source="migration",
            conformance="allowed",
            from_status=None,
            to_status=str(row["status"]),
            from_role=None,
            to_role=str(row["role"]),
            from_parent_node_id=None,
            to_parent_node_id=parent_id,
            parent_fiber_id=parent_fiber_id,
            host=str(raw_host) if raw_host is not None else None,
            session_id=str(row["session_id"]) if row["session_id"] is not None else None,
            agent_id=str(row["agent_id"]) if row["agent_id"] is not None else None,
            pid=pid,
            label=str(row["label"]) if row["label"] is not None else None,
            detail={
                "original_source": row["source"],
                "project": row["project"] if "project" in row.keys() else None,
                "created_at": row["created_at"],
                "updated_at": row["updated_at"],
                "finished_at": row["finished_at"],
            },
            compute_wall=False,
        )


def _baton_left_session_in_tx(conn: sqlite3.Connection, *, host: str, session_id: str) -> bool:
    """Whether a baton left this coordinator session and it holds no open baton now.

    Handing the baton on, releasing it, and overriding it each mark the outgoing session row
    (``baton_released_at``), so coordinators that later reuse the baton cannot erase the
    fact. A session handed the baton back holds it again and is not superseded.
    """
    holder = conn.execute(
        """
        SELECT 1 FROM coordinator_baton
        WHERE status != 'released' AND host = ? AND session_id = ?
        LIMIT 1
        """,
        (host, session_id),
    ).fetchone()
    if holder is not None:
        return False
    marked = conn.execute(
        "SELECT 1 FROM sessions WHERE host = ? AND session_id = ? AND baton_released_at IS NOT NULL",
        (host, session_id),
    ).fetchone()
    return marked is not None


class ConversationOfOtherBaton(PortulaError):
    """A conversation that another open baton holds, or holds in its history."""

    def __init__(self, *, holder: str, session_id: str) -> None:
        self.holder = holder
        self.session_id = session_id
        super().__init__(
            f"handoff: conversation {session_id} belongs to baton {holder!r}; choose another "
            "conversation with --resume-session-id, or leave the option out to start a new one"
        )


def _other_baton_holding_in_tx(
    conn: sqlite3.Connection, *, name: str, host: str, session_id: str
) -> str | None:
    """The other baton that holds this conversation now, or None.

    Another open baton holds its conversation, and its handoff log keeps the
    conversations it held in earlier generations. Both count only while that baton is open:
    once it is released, its conversations are free to adopt again.
    """
    row = conn.execute(
        """
        SELECT b.name FROM coordinator_baton AS b
        WHERE b.name != ? AND b.status != 'released'
          AND (
            (b.host = ? AND b.session_id = ?)
            OR EXISTS (
                SELECT 1 FROM coordinator_handoffs AS h
                WHERE h.name = b.name
                  AND ((h.from_host = ? AND h.from_session_id = ?) OR (h.to_host = ? AND h.to_session_id = ?))
            )
          )
        LIMIT 1
        """,
        (name, host, session_id, host, session_id, host, session_id),
    ).fetchone()
    return str(row["name"]) if row is not None else None


def _refuse_conversation_of_other_baton_in_tx(
    conn: sqlite3.Connection, *, name: str, host: str, session_id: str
) -> None:
    holder = _other_baton_holding_in_tx(conn, name=name, host=host, session_id=session_id)
    if holder is not None:
        raise ConversationOfOtherBaton(holder=holder, session_id=session_id)


def _check_db_symlinks(db_path: Path) -> None:
    """Refuse links, including Windows reparse points, in the DB and every sidecar."""
    for suffix in ("", "-wal", "-shm", "-journal"):
        refuse_symlink(db_path.parent / f"{db_path.name}{suffix}", label="store")


def _session_dict(
    row: sqlite3.Row, *, child_sessions: Collection[tuple[str, str]] = ()
) -> dict[str, object]:
    """Return the session in *row*; *child_sessions* tells the roles of an earlier release's rows."""
    legacy = row["role"] == _LEGACY_ROLE
    holder = bool(row["baton_holder"]) if "baton_holder" in row.keys() else legacy
    role = row["role"]
    if legacy:
        child = (row["host"], row["session_id"]) in child_sessions
        role = "project-coordinator" if child else "portfolio-coordinator"
    return {
        "host": row["host"],
        "session_id": row["session_id"],
        "role": role,
        "status": row["status"],
        "baton_holder": holder,
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def _is_valid_parent_name(name: object, parent: object) -> bool:
    if parent is None:
        return True
    if not isinstance(parent, str) or parent == name:
        return False
    try:
        return normalize_baton_name(parent) == parent
    except PortulaError:
        return False


def _baton_dict(row: sqlite3.Row) -> dict[str, object]:
    """Return the baton in *row*, or raise ``DamagedBatonError`` naming it."""
    columns = row.keys()
    own_name = row["name" if "name" in columns else "workstream"]
    start_dir = row["start_dir"] if "start_dir" in columns else None
    parent_column = "parent_name" if "parent_name" in columns else "parent_workstream"
    parent_name = row[parent_column] if parent_column in columns else None
    role = row["role"] if "role" in columns else _legacy_baton_role(parent_name)
    for column, value, valid in (
        ("role", role, role in COORDINATOR_ROLES),
        ("generation", row["generation"], type(row["generation"]) is int and row["generation"] >= 1),
        ("host", row["host"], row["host"] in HOSTS),
        ("status", row["status"], row["status"] in BATON_STATUSES),
        ("start_dir", start_dir, start_dir is None or os.path.isabs(str(start_dir))),
        ("parent_name", parent_name, _is_valid_parent_name(own_name, parent_name)),
    ):
        if not valid:
            raise DamagedBatonError(
                f"store: the record of baton {own_name!r} is damaged ({column}={value!r}); "
                f"replace it by running `portula coord --name {shlex.quote(str(own_name))} --force-new` "
                "in the folder it should use from now on"
            )
    return {
        "name": own_name,
        "role": role,
        "generation": row["generation"],
        "host": row["host"],
        "session_id": row["session_id"],
        "launch_mode": row["launch_mode"],
        "status": row["status"],
        "pending_prompt": row["pending_prompt"],
        "reason": row["reason"],
        "previous_host": row["previous_host"],
        "previous_session_id": row["previous_session_id"],
        "last_handoff_at": row["last_handoff_at"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
        "start_dir": start_dir,
        "start_repository": row["start_repository"] if "start_repository" in columns else None,
        "parent_name": parent_name,
    }


def _name_column(conn: sqlite3.Connection, table: str) -> str:
    """The column of *table* that names the baton: ``workstream`` until a first write migrates it."""
    return "name" if "name" in _columns(conn, table) else "workstream"


def _fetch_baton(conn: sqlite3.Connection, name: str) -> dict[str, object] | None:
    column = _name_column(conn, "coordinator_baton")
    row = conn.execute(
        f"SELECT * FROM coordinator_baton WHERE {column} = ?", (name,)
    ).fetchone()
    return _baton_dict(row) if row is not None else None


def _decode_text(raw: bytes) -> str:
    """Decode text without failing the whole query on one damaged value."""
    return raw.decode("utf-8", errors="replace")


def _handoff_dict(row: sqlite3.Row) -> dict[str, object]:
    return {
        "handoff_id": int(row["handoff_id"]),
        "name": row["name" if "name" in row.keys() else "workstream"],
        "generation": row["generation"],
        "from_host": row["from_host"],
        "from_session_id": row["from_session_id"],
        "to_host": row["to_host"],
        "to_session_id": row["to_session_id"],
        "trigger": row["trigger"],
        "reason": row["reason"],
        "created_at": row["created_at"],
    }


def _org_outcomes(conn: sqlite3.Connection) -> dict[str, sqlite3.Row]:
    """The outcome records by node ID; a store that only earlier releases wrote has none."""
    if not _has_table(conn, "org_outcomes"):
        return {}
    return {str(row["node_id"]): row for row in conn.execute("SELECT * FROM org_outcomes")}


def _current_outcome(
    row: Mapping[str, object], record: Mapping[str, object] | None
) -> str | None:
    """The recorded outcome of an ``org_nodes`` row, if it belongs to the row's present finish.

    Earlier releases restart and finish rows without knowing the record, so it names its finish.
    """
    if (
        record is None
        or row["status"] not in ("done", "released")
        or row["finished_at"] != record["finished_at"]
    ):
        return None
    return str(record["outcome"])


def _record_outcome_in_tx(
    conn: sqlite3.Connection, row: Mapping[str, object], outcome: str, *, timestamp: str
) -> None:
    conn.execute(
        """
        INSERT INTO org_outcomes (node_id, outcome, finished_at, recorded_at) VALUES (?, ?, ?, ?)
        ON CONFLICT (node_id) DO UPDATE SET
            outcome = excluded.outcome,
            finished_at = excluded.finished_at,
            recorded_at = excluded.recorded_at
        """,
        (row["node_id"], outcome, row["finished_at"], timestamp),
    )


def _written_org_node(conn: sqlite3.Connection, row: sqlite3.Row) -> dict[str, object]:
    """The node that a write returns, with its current outcome."""
    record = conn.execute(
        "SELECT * FROM org_outcomes WHERE node_id = ?", (row["node_id"],)
    ).fetchone()
    return _org_node_dict(row, outcome=_current_outcome(row, record))


def _org_node_dict(
    row: Mapping[str, object], *, outcome: str | None = None
) -> dict[str, object]:
    keys = row.keys()
    raw_pid = row["pid"]
    pid = int(raw_pid) if type(raw_pid) is int and raw_pid >= 1 else None
    raw_kind = row["fiber_kind"] if "fiber_kind" in keys else None
    default_kind = "baton" if row["source"] == "baton" else "delegated"
    fiber_kind = raw_kind if raw_kind in FIBER_KINDS else default_kind
    return {
        "node_id": row["node_id"],
        "parent_node_id": row["parent_node_id"],
        "baton": row["baton"],
        "project": row["project"] if "project" in keys else None,
        "role": row["role"],
        "host": row["host"],
        "session_id": row["session_id"],
        "agent_id": row["agent_id"],
        "pid": pid,
        "label": row["label"],
        "status": row["status"],
        "source": row["source"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
        "finished_at": row["finished_at"],
        "outcome": outcome,
        "fiber_id": row["fiber_id"] if "fiber_id" in keys else None,
        "fiber_kind": fiber_kind,
    }


def _virtual_baton_org_node(baton: Mapping[str, object]) -> dict[str, object]:
    """Synthesize a ``baton:<name>`` org node view when reading a pre-migration database."""
    is_released = baton["status"] == "released"
    parent_name = baton.get("parent_name")
    return {
        "node_id": f"baton:{baton['name']}",
        "parent_node_id": f"baton:{parent_name}" if parent_name is not None else None,
        "baton": baton["name"],
        "project": None,
        "role": baton["role"],
        "host": baton["host"],
        "session_id": baton["session_id"],
        "agent_id": None,
        "pid": None,
        "label": None,
        "status": "released" if is_released else "active",
        "source": "baton",
        "created_at": baton["created_at"],
        "updated_at": baton["updated_at"],
        "finished_at": baton["updated_at"] if is_released else None,
        "outcome": None,
        "fiber_id": None,
        "fiber_kind": "baton",
    }


def _policy_epoch_dict(row: sqlite3.Row) -> dict[str, object]:
    return {
        "epoch_id": int(row["epoch_id"]),
        "config_sha256": row["config_sha256"],
        "portula_version": row["portula_version"],
        "host_priority": json.loads(row["host_priority_json"]),
        "low_headroom_pct": float(row["low_headroom_pct"]),
        "min_target_headroom_pct": float(row["min_target_headroom_pct"]),
        "cooldown_seconds": float(row["cooldown_seconds"]),
        "created_at": row["created_at"],
    }


def _ledger_event_dict(row: sqlite3.Row) -> dict[str, object]:
    return {
        "seq": int(row["seq"]),
        "recorded_at": row["recorded_at"],
        "policy_epoch_id": int(row["policy_epoch_id"]),
        "baton": row["baton"],
        "baton_generation": row["baton_generation"],
        "tier": row["tier"],
        "fiber_id": row["fiber_id"],
        "node_id": row["node_id"],
        "fiber_kind": row["fiber_kind"],
        "event_type": row["event_type"],
        "trigger": row["trigger"],
        "cause_seq": row["cause_seq"],
        "from_status": row["from_status"],
        "to_status": row["to_status"],
        "from_role": row["from_role"],
        "to_role": row["to_role"],
        "from_parent_node_id": row["from_parent_node_id"],
        "to_parent_node_id": row["to_parent_node_id"],
        "parent_fiber_id": row["parent_fiber_id"],
        "source": row["source"],
        "host": row["host"],
        "session_id": row["session_id"],
        "agent_id": row["agent_id"],
        "raw_agent_type": row["raw_agent_type"],
        "pid": row["pid"],
        "ppid": row["ppid"],
        "proc_ancestor_node_id": row["proc_ancestor_node_id"],
        "env_claimed_parent_id": row["env_claimed_parent_id"],
        "env_claimed_role": row["env_claimed_role"],
        "actor_host": row["actor_host"],
        "actor_session_id": row["actor_session_id"],
        "launch_origin": row["launch_origin"],
        "label": row["label"],
        "conformance": row["conformance"],
        "residual_kind": row["residual_kind"],
        "anomaly_code": row["anomaly_code"],
        "step_wall_seconds": row["step_wall_seconds"],
        "detail_json": row["detail_json"],
    }


def _ledger_claim_dict(row: sqlite3.Row) -> dict[str, object]:
    return {
        "claim_id": row["claim_id"],
        "fiber_id": row["fiber_id"],
        "node_id": row["node_id"],
        "project": row["project"],
        "role": row["role"],
        "host": row["host"],
        "expected_outcome": row["expected_outcome"],
        "p_success": float(row["p_success"]),
        "predicted_active_seconds": row["predicted_active_seconds"],
        "predicted_total_seconds": row["predicted_total_seconds"],
        "source": row["source"],
        "detail_json": row["detail_json"],
        "created_at": row["created_at"],
    }


def _ledger_outcome_dict(row: sqlite3.Row) -> dict[str, object]:
    return {
        "claim_id": row["claim_id"],
        "fiber_id": row["fiber_id"],
        "node_id": row["node_id"],
        "actual_status": row["actual_status"],
        "actual_success": int(row["actual_success"]),
        "calibration_error": float(row["calibration_error"]),
        "residual": float(row["residual"]),
        "flip": int(row["flip"]),
        "actual_active_seconds": row["actual_active_seconds"],
        "actual_total_seconds": row["actual_total_seconds"],
        "retired_at": row["retired_at"],
        "seq": row["seq"],
    }


def _has_table(conn: sqlite3.Connection, table: str) -> bool:
    return (
        conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
            (table,),
        ).fetchone()
        is not None
    )


def _detail_project(detail_json: object) -> str | None:
    if not isinstance(detail_json, str) or not detail_json:
        return None
    try:
        parsed = json.loads(detail_json)
    except ValueError:
        return None
    if isinstance(parsed, Mapping):
        proj = parsed.get("project")
        if isinstance(proj, str) and proj:
            return proj
    return None


def _project_scope_from_org_nodes(
    org_nodes: Sequence[Mapping[str, object]], norm_project: str
) -> tuple[set[str], set[str]]:
    """Return ``(node_ids, fiber_ids)`` directly assigned to *norm_project*."""
    node_ids: set[str] = set()
    fiber_ids: set[str] = set()
    for node in org_nodes:
        if node.get("project") == norm_project:
            node_ids.add(str(node["node_id"]))
            if node.get("fiber_id") is not None:
                fiber_ids.add(str(node["fiber_id"]))
    return node_ids, fiber_ids


def _query_ledger_events_from_conn(
    conn: sqlite3.Connection,
    *,
    fiber_id: str | None = None,
    node_id: str | None = None,
    baton: str | None = None,
    project: str | None = None,
    conformance: str | None = None,
    anomaly_code: str | None = None,
    since_seq: int | None = None,
    limit: int | None = None,
) -> tuple[int, list[dict[str, object]]]:
    """Read ``(head_seq, events)`` from *conn* without mutating the database."""
    if not _has_table(conn, "ledger_events"):
        return 0, []
    head_row = conn.execute("SELECT COALESCE(MAX(seq), 0) AS head_seq FROM ledger_events").fetchone()
    head_seq = int(head_row["head_seq"]) if head_row is not None else 0

    clauses: list[str] = []
    params: list[object] = []
    if fiber_id is not None:
        clauses.append("fiber_id = ?")
        params.append(fiber_id)
    if node_id is not None:
        clauses.append("node_id = ?")
        params.append(node_id)
    if baton is not None:
        clauses.append("baton = ?")
        params.append(baton)
    if conformance is not None:
        clauses.append("conformance = ?")
        params.append(conformance)
    if anomaly_code is not None:
        clauses.append("anomaly_code = ?")
        params.append(anomaly_code)
    if since_seq is not None:
        clauses.append("seq > ?")
        params.append(since_seq)
    where = f"WHERE {' AND '.join(clauses)} " if clauses else ""
    limit_sql = ""
    if limit is not None and project is None:
        limit_sql = " LIMIT ?"
        params.append(limit)
    rows = conn.execute(
        f"SELECT * FROM ledger_events {where}ORDER BY seq ASC{limit_sql}",
        tuple(params),
    ).fetchall()
    events = [_ledger_event_dict(row) for row in rows]
    if project is not None:
        proj_nodes, proj_fibers = _project_scope_from_org_nodes(_org_rows(conn), project)
        events = [
            ev
            for ev in events
            if (ev.get("node_id") is not None and str(ev["node_id"]) in proj_nodes)
            or str(ev["fiber_id"]) in proj_fibers
            or _detail_project(ev.get("detail_json")) == project
        ]
        if limit is not None:
            events = events[:limit]
    return head_seq, events


def read_snapshot_from_conn(conn: sqlite3.Connection | None) -> BatonSnapshot:
    """Load all sessions, coordinator batons, handoff-log rows, and org nodes from *conn*."""
    if conn is None:
        return BatonSnapshot(sessions=[], coordinator_batons=[], handoffs=[], org_nodes=[])
    # A whole second sorts before its fractional part once the common UTC suffix is removed.
    child_sessions = _legacy_child_sessions(conn)
    sessions = [
        _session_dict(row, child_sessions=child_sessions)
        for row in conn.execute(
            "SELECT * FROM sessions ORDER BY rtrim(created_at, 'Z'), host, session_id"
        ).fetchall()
    ]
    batons: list[dict[str, object]] = []
    damaged: list[dict[str, str]] = []
    name_column = _name_column(conn, "coordinator_baton")
    for row in conn.execute(f"SELECT * FROM coordinator_baton ORDER BY {name_column} ASC").fetchall():
        try:
            batons.append(_baton_dict(row))
        except PortulaError as exc:
            damaged.append({"name": str(row[name_column]), "error": str(exc)})
    handoffs = [
        _handoff_dict(row)
        for row in conn.execute("SELECT * FROM coordinator_handoffs ORDER BY handoff_id ASC").fetchall()
    ]
    outcomes = _org_outcomes(conn)
    org_nodes = [
        _org_node_dict(row, outcome=_current_outcome(row, outcomes.get(str(row["node_id"]))))
        for row in _org_rows(conn)
        if row["role"] in ROLES
        and row["status"] in ORG_NODE_STATUSES
        and row["source"] in ORG_NODE_SOURCES
        and (row["host"] is None or row["host"] in HOSTS)
    ]
    seen_node_ids = {str(n["node_id"]) for n in org_nodes}
    for baton in batons:
        baton_node_id = f"baton:{baton['name']}"
        if baton_node_id not in seen_node_ids:
            org_nodes.append(_virtual_baton_org_node(baton))
            seen_node_ids.add(baton_node_id)
    org_nodes.sort(key=lambda n: (str(n["created_at"]).rstrip("Z"), str(n["node_id"])))
    return BatonSnapshot(
        sessions=sessions,
        coordinator_batons=batons,
        handoffs=handoffs,
        damaged_batons=damaged,
        org_nodes=org_nodes,
        lapsed_outcomes=frozenset(
            node_id
            for node in org_nodes
            if node["outcome"] is None
            and (node_id := str(node["node_id"])) in outcomes
            and outcomes[node_id]["outcome"] != "handed-over"
        ),
    )


def _copy_database(db_path: Path, folder: Path) -> Path:
    """Copy a database and its journals to *folder*, all from one moment.

    Opening the original, even read-only, would create or change files beside it. Reading it as
    immutable would not, but would miss what is still only in its write-ahead log.
    """
    sources = [db_path.with_name(db_path.name + suffix) for suffix in ("", "-wal", "-journal")]

    def versions() -> list[tuple[int, int, int] | None]:
        found: list[tuple[int, int, int] | None] = []
        for source in sources:
            try:
                info = source.stat()
            except FileNotFoundError:
                found.append(None)
            else:
                found.append((info.st_ino, info.st_size, info.st_mtime_ns))
        return found

    # portula changes a store only under its lock, which the caller holds. Other programs do not.
    for _ in range(5):
        before = versions()
        try:
            for source, version in zip(sources, before):
                copy = folder / source.name
                copy.unlink(missing_ok=True)
                if version is not None:
                    shutil.copyfile(source, copy, follow_symlinks=False)
        except FileNotFoundError:
            continue
        if versions() == before:
            return folder / db_path.name
    raise PortulaError(f"store: {db_path} kept changing while it was read")


class BatonStore:
    """SQLite-backed coordinator session, baton, and handoff-log store.

    With *untouched*, reads leave the store's folder exactly as it is.
    """

    def __init__(
        self,
        roots: StateRoots,
        *,
        untouched: bool = False,
        coord: CoordConfig | None = None,
    ) -> None:
        self.roots = roots
        self._untouched = untouched
        self._coord = coord

    @property
    def db_path(self) -> Path:
        return self.roots.database_path

    @contextmanager
    def _connect_readonly(
        self, *, untouched: bool | None = None
    ) -> Iterator[sqlite3.Connection | None]:
        def has_database() -> bool:
            _check_db_symlinks(self.db_path)
            if not self.db_path.exists():
                return False
            if not self.db_path.is_file():
                raise PortulaError(f"store: expected a regular database file at {self.db_path}")
            return True

        use_untouched = self._untouched if untouched is None else untouched
        with read_locked(self.roots, has_database) as database_exists:
            if not database_exists:
                yield None
                return
            if use_untouched:
                try:
                    with tempfile.TemporaryDirectory(prefix="portula-") as folder:
                        with self._open_readonly(
                            _copy_database(self.db_path, Path(folder)), mode="rw"
                        ) as copied:
                            yield copied
                except OSError as exc:
                    raise PortulaError(f"store: cannot copy {self.db_path}: {exc}") from exc
                return
            with self._open_readonly(self.db_path, mode="ro") as conn:
                yield conn

    @contextmanager
    def _open_readonly(self, path: Path, *, mode: str) -> Iterator[sqlite3.Connection | None]:
        conn: sqlite3.Connection | None = None
        try:
            conn = sqlite3.connect(
                f"{path.as_uri()}?mode={mode}", uri=True, timeout=self.roots.lock_timeout, isolation_level=None,
            )
            conn.row_factory = sqlite3.Row
            conn.text_factory = _decode_text
            conn.execute(f"PRAGMA busy_timeout = {int(self.roots.lock_timeout * 1000)}")
            conn.execute("PRAGMA query_only = ON")
            # A first write that failed leaves a database without tables: nothing is recorded.
            has_tables = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE name = 'coordinator_baton'"
            ).fetchone()
            yield conn if has_tables else None
        except sqlite3.Error as exc:
            raise PortulaError(f"store: {self.db_path}: {exc}") from exc
        finally:
            if conn is not None:
                conn.close()

    @contextmanager
    def write_transaction(self) -> Iterator[sqlite3.Connection]:
        """Serialize store claiming and schema creation before a WAL write transaction."""
        with store_locked(self.roots, write=True):
            claim(self.roots)
            _check_db_symlinks(self.db_path)
            if self.db_path.exists() and not self.db_path.is_file():
                raise PortulaError(f"store: expected a regular database file at {self.db_path}")
            try:
                # SQLite would create it with the umask's mode; its journals inherit this one.
                # Windows has no O_NOFOLLOW; _check_db_symlinks has refused links there.
                os.close(os.open(self.db_path, os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600))
            except OSError as exc:
                raise PortulaError(f"store: cannot open {self.db_path}: {exc}") from exc
            conn: sqlite3.Connection | None = None
            try:
                conn = sqlite3.connect(str(self.db_path), timeout=self.roots.lock_timeout, isolation_level=None)
                conn.row_factory = sqlite3.Row
                conn.text_factory = _decode_text
                conn.create_function("later_timestamp", 2, later_timestamp, deterministic=True)
                conn.execute(f"PRAGMA busy_timeout = {int(self.roots.lock_timeout * 1000)}")
                conn.execute("PRAGMA journal_mode = WAL")
                conn.execute("PRAGMA foreign_keys = ON")
                conn.execute("BEGIN IMMEDIATE")
                _prepare_schema(conn)
                if self._coord is not None:
                    host_priority = self._coord.host_priority
                    low_headroom_pct = float(self._coord.low_headroom_pct)
                    min_target_headroom_pct = float(self._coord.min_target_headroom_pct)
                    cooldown_seconds = float(self._coord.cooldown_seconds)
                else:
                    host_priority = _DEFAULT_HOST_PRIORITY
                    low_headroom_pct = _DEFAULT_LOW_HEADROOM_PCT
                    min_target_headroom_pct = _DEFAULT_MIN_TARGET_HEADROOM_PCT
                    cooldown_seconds = _DEFAULT_COOLDOWN_SECONDS
                _ensure_policy_epoch_in_tx(
                    conn,
                    host_priority=host_priority,
                    low_headroom_pct=low_headroom_pct,
                    min_target_headroom_pct=min_target_headroom_pct,
                    cooldown_seconds=cooldown_seconds,
                    created_at=utc_now(),
                )
                _backfill_baton_org_nodes(conn)
                _backfill_ledger_events_in_tx(conn)
                yield conn
                conn.commit()
            except sqlite3.Error as exc:
                if conn is not None:
                    conn.rollback()
                raise PortulaError(f"store: {self.db_path}: {exc}") from exc
            except BaseException:
                if conn is not None:
                    conn.rollback()
                raise
            finally:
                if conn is not None:
                    conn.close()

    def create(self) -> None:
        """Create the store if it does not exist yet."""
        with self.write_transaction():
            pass

    def snapshot(self) -> BatonSnapshot:
        """Read all tables in one explicit, consistent SQLite transaction."""
        with self._connect_readonly() as conn:
            if conn is None:
                return read_snapshot_from_conn(None)
            conn.execute("BEGIN")
            try:
                result = read_snapshot_from_conn(conn)
                conn.commit()
                return result
            except BaseException:
                conn.rollback()
                raise

    def _register_session_in_tx(
        self,
        conn: sqlite3.Connection,
        *,
        host: str,
        session_id: str,
        role: str,
        baton_holder: bool,
        unless_baton_superseded: bool,
        name: str | None,
        timestamp: str,
    ) -> dict[str, object] | None:
        if name is not None:
            _refuse_conversation_of_other_baton_in_tx(
                conn, name=normalize_baton_name(name), host=host, session_id=session_id
            )
        current = conn.execute(
            "SELECT * FROM sessions WHERE host = ? AND session_id = ?",
            (host, session_id),
        ).fetchone()
        if baton_holder and current is not None and not current["baton_holder"]:
            return None
        if (
            unless_baton_superseded
            and current is not None
            and _baton_left_session_in_tx(conn, host=host, session_id=session_id)
        ):
            return _session_dict(current)
        conn.execute(
            """
            INSERT INTO sessions (
                host, session_id, role, status, baton_holder, created_at, updated_at
            )
            VALUES (?, ?, ?, 'active', ?, ?, ?)
            ON CONFLICT(host, session_id) DO UPDATE SET
                role = excluded.role,
                baton_holder = excluded.baton_holder,
                status = 'active',
                updated_at = excluded.updated_at
            """,
            (host, session_id, role, int(baton_holder), timestamp, timestamp),
        )
        row = conn.execute(
            "SELECT * FROM sessions WHERE host = ? AND session_id = ?",
            (host, session_id),
        ).fetchone()
        assert row is not None
        return _session_dict(row)

    def register_session(
        self,
        *,
        host: str,
        session_id: str,
        role: str,
        baton_holder: bool = False,
        unless_baton_superseded: bool = False,
        name: str | None = None,
        now: str | None = None,
    ) -> dict[str, object] | None:
        """Record a host session with *role* as active, keeping its first ``created_at``.

        *baton_holder* tells a coordinator that holds a baton from a delegated session, which
        may have the same role but never holds, transfers, or releases one. A session recorded as
        delegated stays so: registering it as a holder changes nothing and returns None.

        With *unless_baton_superseded*, an existing coordinator row that a baton has left, and
        that holds no open baton, is returned unchanged. With *name*, a conversation that
        another baton keeps raises ConversationOfOtherBaton and records nothing. The checks share the
        write transaction, so a concurrent handoff cannot slip between them and the update.
        """
        norm_host = normalize_host(host)
        norm_sid = normalize_identifier(session_id, field="session_id")
        norm_role = normalize_role(role)
        timestamp = utc_now(now)

        with self.write_transaction() as conn:
            return self._register_session_in_tx(
                conn,
                host=norm_host,
                session_id=norm_sid,
                role=norm_role,
                baton_holder=baton_holder,
                unless_baton_superseded=unless_baton_superseded,
                name=name,
                timestamp=timestamp,
            )

    def owns_project_launch(self, *, launch_id: str, node_id: str) -> bool:
        """Read the original detached session claim without claiming a new conversation."""
        with self._connect_readonly() as conn:
            if conn is None:
                return False
            rows = conn.execute(
                "SELECT node_id FROM project_coordinator_launches WHERE launch_id = ?",
                (launch_id,),
            ).fetchall()
            return len(rows) == 1 and rows[0]["node_id"] == node_id

    def claim_resumed_project_launch(self, launch: ProjectCoordinatorLaunch, *, node_id: str) -> bool:
        """Bind the launch values of a resumed coordinator without altering its org row.

        A finished coordinator that resumes holds legacy values until explicitly closed again.
        Return whether this conversation owns the claim after the transaction.
        """
        with self.write_transaction() as conn:
            if _ordinary_project_launch_delegation(conn, launch):
                return True
            row = conn.execute("SELECT status FROM org_nodes WHERE node_id = ?", (node_id,)).fetchone()
            if not _claim_project_launch_in_tx(conn, launch, node_id):
                return False
            _set_launch_claim(conn, launch, node_id, held=row is not None and not _is_running(row))
            return True

    def register_delegated_session(
        self,
        *,
        host: str,
        session_id: str,
        node_id: str,
        role: str,
        parent_node_id: str | None = None,
        inherit_parent_baton: bool = True,
        baton: str | None = None,
        project: str | None = None,
        inherit_parent_project: bool = True,
        replace_project_from_parent: bool = False,
        pid: int | None = None,
        ppid: int | None = None,
        label: str | None = None,
        clear_label: bool = False,
        status: str = "active",
        fiber_kind: str = "delegated",
        raw_agent_type: str | None = None,
        proc_ancestor_node_id: str | None = None,
        env_claimed_parent_id: str | None = None,
        env_claimed_role: str | None = None,
        inherited_env_leak: bool = False,
        pending_native_role: bool = False,
        actor_host: str | None = None,
        actor_session_id: str | None = None,
        launch_origin: str | None = None,
        project_launch: ProjectCoordinatorLaunch | None = None,
        now: str | None = None,
    ) -> tuple[dict[str, object], dict[str, object]] | None:
        """Record the session and org row together, unless another session claimed the launch."""
        if clear_label and label is not None:
            raise PortulaError("org: cannot combine label and clear_label")
        norm_host = normalize_host(host)
        norm_sid = normalize_identifier(session_id, field="session_id")
        norm_id = normalize_node_id(node_id, field="node_id")
        if norm_id.startswith("baton:"):
            raise PortulaError(
                f"org: node ID {norm_id!r} starts with 'baton:', which is reserved for coordinator batons"
            )
        norm_role = normalize_role(role)
        norm_parent = (
            normalize_node_id(parent_node_id, field="parent_node_id")
            if parent_node_id is not None
            else None
        )
        norm_baton = normalize_baton_name(baton) if baton is not None else None
        norm_project = normalize_project(project) if project is not None else None
        norm_pid = normalize_pid(pid) if pid is not None else None
        norm_ppid = normalize_pid(ppid, field="ppid") if ppid is not None else None
        norm_label = normalize_label(label) if label is not None else None
        norm_status = normalize_org_status(status)
        norm_fiber_kind = normalize_fiber_kind(fiber_kind, allowed=("delegated", "probe"))
        norm_actor_host = normalize_host(actor_host, field="actor_host") if actor_host is not None else None
        timestamp = utc_now(now)

        with self.write_transaction() as conn:
            if project_launch is not None and not _claim_project_launch_in_tx(
                conn, project_launch, norm_id, is_coordinator=norm_role == "project-coordinator"
            ):
                return None
            session = self._register_session_in_tx(
                conn,
                host=norm_host,
                session_id=norm_sid,
                role=norm_role,
                baton_holder=False,
                unless_baton_superseded=False,
                name=None,
                timestamp=timestamp,
            )
            assert session is not None
            org_node = self._upsert_org_node_in_tx(
                conn,
                norm_id=norm_id,
                norm_role=norm_role,
                norm_source="hook",
                norm_parent=norm_parent,
                inherit_parent_baton=inherit_parent_baton,
                norm_baton=norm_baton,
                norm_project=norm_project,
                inherit_parent_project=inherit_parent_project,
                replace_project_from_parent=replace_project_from_parent,
                norm_host=norm_host,
                norm_sid=norm_sid,
                norm_agent_id=None,
                norm_pid=norm_pid,
                norm_label=norm_label,
                clear_label=clear_label,
                norm_status=norm_status,
                keep_existing_role=False,
                keep_existing_assignment=False,
                timestamp=timestamp,
                norm_fiber_kind=norm_fiber_kind,
                raw_agent_type=raw_agent_type,
                ppid=norm_ppid,
                proc_ancestor_node_id=proc_ancestor_node_id,
                env_claimed_parent_id=env_claimed_parent_id,
                env_claimed_role=env_claimed_role,
                inherited_env_leak=inherited_env_leak,
                pending_native_role=pending_native_role,
                actor_host=norm_actor_host,
                actor_session_id=actor_session_id,
                launch_origin=launch_origin,
                trigger="hook.session_start",
            )
            return session, org_node

    def get_session(self, *, host: str, session_id: str) -> dict[str, object] | None:
        """Fetch one session row by ``(host, session_id)``, or ``None`` if absent."""
        norm_host = normalize_host(host)
        norm_sid = normalize_identifier(session_id, field="session_id")
        with self._connect_readonly() as conn:
            if conn is None:
                return None
            row = conn.execute(
                "SELECT * FROM sessions WHERE host = ? AND session_id = ?",
                (norm_host, norm_sid),
            ).fetchone()
            if row is None:
                return None
            return _session_dict(row, child_sessions=_legacy_child_sessions(conn))

    def get_baton(self, name: str) -> dict[str, object] | None:
        """Fetch the single coordinator baton for *name*, or ``None`` if absent."""
        norm_name = normalize_baton_name(name)
        with self._connect_readonly() as conn:
            return _fetch_baton(conn, norm_name) if conn is not None else None

    def list_batons(self) -> list[dict[str, object]]:
        """List all coordinator batons sorted by name."""
        return list(self.snapshot().coordinator_batons)

    def list_handoffs(self, name: str | None = None) -> list[dict[str, object]]:
        """Read the append-only coordinator handoff log."""
        norm_name = normalize_baton_name(name) if name is not None else None
        with self._connect_readonly() as conn:
            if conn is None:
                return []
            if norm_name is not None:
                rows = conn.execute(
                    "SELECT * FROM coordinator_handoffs "
                    f"WHERE {_name_column(conn, 'coordinator_handoffs')} = ? ORDER BY handoff_id ASC",
                    (norm_name,),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM coordinator_handoffs ORDER BY handoff_id ASC"
                ).fetchall()
            return [_handoff_dict(row) for row in rows]

    @staticmethod
    def _validate_baton_caller(
        conn: sqlite3.Connection,
        existing: Mapping[str, object],
        *,
        name: str,
        action: str,
        expected_generation: int | None,
        caller_host: str | None,
        caller_session_id: str | None,
        caller_role: str | None,
        caller_managed: bool,
        caller_launched: bool,
    ) -> None:
        if expected_generation is not None and int(existing["generation"]) != expected_generation:
            raise PortulaError(
                f"{action}: generation conflict for baton {name!r}: "
                f"expected {expected_generation}, found {existing['generation']} "
                f"(held by {existing['host']})"
            )
        if caller_role is not None and caller_role != existing["role"]:
            raise PortulaError(
                f"{action}: caller role {caller_role!r} cannot transfer or release "
                f"coordinator baton for {name!r}"
            )
        if caller_role is not None and not caller_managed:
            # An epic helper has the role of an epic baton, but not that baton.
            raise PortulaError(
                f"{action}: this {caller_role} is not the coordinator that `portula coord` started "
                f"for baton {name!r}; run this command in that coordinator or in a plain terminal"
            )
        if caller_host is not None and caller_host != existing["host"]:
            raise PortulaError(
                f"{action}: caller host {caller_host!r} does not hold "
                f"baton {name!r} (held by {existing['host']!r})"
            )
        if (
            existing["session_id"] is not None
            and caller_session_id is not None
            and caller_session_id != existing["session_id"]
            # The launched host has another session ID after `/clear`.
            and not caller_launched
        ):
            caller_label = (
                f"{caller_host}:{caller_session_id}"
                if caller_host is not None
                else repr(caller_session_id)
            )
            raise PortulaError(
                f"{action}: caller session {caller_label} does not hold "
                f"baton {name!r} "
                f"(held by {existing['host']}:{existing['session_id']})"
            )
        if caller_session_id is not None:
            same_host_row = conn.execute(
                "SELECT role, baton_holder FROM sessions WHERE host = ? AND session_id = ?",
                (existing["host"], caller_session_id),
            ).fetchone()
            if same_host_row is not None and not same_host_row["baton_holder"]:
                raise PortulaError(
                    f"{action}: caller session {existing['host']}:{caller_session_id} has "
                    f"delegated role {same_host_row['role']!r} and cannot transfer or release "
                    f"coordinator baton for {name!r}"
                )
            if same_host_row is None and caller_host is None:
                other_host_row = conn.execute(
                    "SELECT host, role FROM sessions WHERE session_id = ? LIMIT 1",
                    (caller_session_id,),
                ).fetchone()
                if other_host_row is not None:
                    raise PortulaError(
                        f"{action}: caller session {other_host_row['host']}:{caller_session_id} "
                        f"does not hold baton {name!r} "
                        f"(held by {existing['host']!r})"
                    )
            if existing["session_id"] is None and not caller_managed:
                raise PortulaError(
                    f"{action}: caller session {existing['host']}:{caller_session_id} is not the "
                    f"coordinator that `portula coord` started for baton {name!r}; run "
                    "this command in that coordinator or in a plain terminal"
                )

    @staticmethod
    def _release_outgoing_sessions_in_tx(
        conn: sqlite3.Connection,
        *,
        host: str,
        session_ids: tuple[str | None, ...],
        timestamp: str,
    ) -> list[str]:
        released: list[str] = []
        seen: set[str] = set()
        for sid in session_ids:
            if sid is None or sid in seen:
                continue
            seen.add(sid)
            held = conn.execute(
                "SELECT 1 FROM coordinator_baton WHERE status != 'released' AND host = ? AND session_id = ?",
                (host, sid),
            ).fetchone()
            if held is not None:
                continue  # an open baton holds it: this release does not change its row
            conn.execute(
                """
                UPDATE sessions SET baton_released_at = ?
                WHERE host = ? AND session_id = ? AND baton_holder = 1
                """,
                (timestamp, host, sid),
            )
            cur = conn.execute(
                """
                UPDATE sessions SET status = 'released', updated_at = later_timestamp(updated_at, ?)
                WHERE host = ? AND session_id = ? AND status = 'active'
                  AND baton_holder = 1
                """,
                (timestamp, host, sid),
            )
            if cur.rowcount == 1:
                released.append(f"{host}:{sid}")
        return released

    def _discard_damaged_baton_in_tx(
        self, conn: sqlite3.Connection, *, name: str, timestamp: str
    ) -> int:
        """Delete a baton's damaged record and return the last generation it can have had.

        Generations must not be reused: an earlier coordinator may still run with its own.
        """
        row = conn.execute(
            "SELECT * FROM coordinator_baton WHERE name = ?", (name,)
        ).fetchone()
        logged = conn.execute(
            "SELECT generation FROM coordinator_handoffs WHERE name = ?", (name,)
        ).fetchall()
        generations = [
            value
            for value in (row["generation"], *(entry["generation"] for entry in logged))
            if type(value) is int and 1 <= value < 2**62
        ]
        self._release_outgoing_sessions_in_tx(
            conn, host=row["host"], session_ids=(row["session_id"],), timestamp=timestamp
        )
        conn.execute("DELETE FROM coordinator_baton WHERE name = ?", (name,))
        conn.execute(
            "DELETE FROM org_nodes WHERE node_id = ? AND source = 'baton'",
            (f"baton:{name}",),
        )
        return max(generations, default=1)

    def start_baton(
        self,
        *,
        name: str,
        host: str,
        start_dir: Path,
        start_repository: Path | None = None,
        parent_name: str | None = None,
        role: str | None = None,
        session_id: str | None = None,
        launch_mode: str = "tmux",
        status: str = "pending_launch",
        pending_prompt: str | None = None,
        reason: str | None = None,
        force_new: bool = False,
        now: str | None = None,
    ) -> tuple[dict[str, object], dict[str, object]]:
        """Create or override a single-baton coordinator record and append a handoff-log row.

        Every host that holds the baton starts in *start_dir*, which belongs to the repository
        whose Git common directory is *start_repository* (``None`` outside a repository).
        Without *role*, the baton is one layer below its parent, or at the top without one.
        """
        norm_name = normalize_baton_name(name)
        norm_parent = (
            normalize_baton_name(parent_name, field="parent_name")
            if parent_name is not None
            else None
        )
        if norm_parent == norm_name:
            raise PortulaError(f"coord: baton {norm_name!r} cannot be its own parent")
        norm_role = normalize_role(role, allowed=COORDINATOR_ROLES) if role is not None else None
        norm_host = normalize_host(host)
        norm_sid = (
            normalize_host_session_id(session_id, field="session_id")
            if session_id is not None
            else None
        )
        norm_mode = normalize_launch_mode(launch_mode)
        if status not in ("pending_launch", "active"):
            raise PortulaError(
                f"status: invalid initial baton status {status!r} (expected 'pending_launch' or 'active')"
            )
        norm_prompt = normalize_prompt(pending_prompt, field="pending_prompt") if pending_prompt is not None else None
        norm_reason = normalize_reason(reason) if reason is not None else None
        folder = str(start_dir.resolve())
        repository = str(start_repository) if start_repository is not None else None
        timestamp = utc_now(now)

        with self.write_transaction() as conn:
            lost_generation = 0
            try:
                existing = _fetch_baton(conn, norm_name)
            except DamagedBatonError:
                if not force_new:
                    raise
                existing = None
                lost_generation = self._discard_damaged_baton_in_tx(
                    conn, name=norm_name, timestamp=timestamp
                )
            if existing is not None and existing["status"] != "released" and not force_new:
                raise PortulaError(
                    f"coord: baton {norm_name!r} is already active or pending on "
                    f"{existing['host']} (generation {existing['generation']}); "
                    "re-attach with `portula attach` or pass `--force-new` to override"
                )
            _check_baton_parent_cycle_in_tx(
                conn, name=norm_name, parent_name=norm_parent
            )
            if norm_role is None:
                norm_role = _default_role_in_tx(conn, parent_name=norm_parent)

            if existing is None:
                new_gen = lost_generation + 1
                prev_host: str | None = None
                prev_sid: str | None = None
                last_handoff_at: str | None = None
                trigger = "attach-override" if lost_generation else "start"
                conn.execute(
                    """
                    INSERT INTO coordinator_baton (
                        name, role, generation, host, session_id, launch_mode,
                        status, pending_prompt, reason, previous_host, previous_session_id,
                        last_handoff_at, created_at, updated_at, start_dir, start_repository,
                        parent_name
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        norm_name,
                        norm_role,
                        new_gen,
                        norm_host,
                        norm_sid,
                        norm_mode,
                        status,
                        norm_prompt,
                        norm_reason,
                        prev_host,
                        prev_sid,
                        last_handoff_at,
                        timestamp,
                        timestamp,
                        folder,
                        repository,
                        norm_parent,
                    ),
                )
            else:
                old_gen = int(existing["generation"])
                new_gen = old_gen + 1
                prev_host = str(existing["host"])
                prev_sid = existing["session_id"]
                was_active = existing["status"] != "released"
                trigger = "attach-override" if was_active else "start"
                last_handoff_at = timestamp if was_active else None
                cur = conn.execute(
                    """
                    UPDATE coordinator_baton
                    SET role = ?, generation = ?, host = ?, session_id = ?,
                        launch_mode = ?, status = ?, pending_prompt = ?, reason = ?,
                        previous_host = ?, previous_session_id = ?, last_handoff_at = ?,
                        updated_at = ?, start_dir = ?, start_repository = ?,
                        parent_name = ?
                    WHERE name = ? AND generation = ?
                    """,
                    (
                        norm_role,
                        new_gen,
                        norm_host,
                        norm_sid,
                        norm_mode,
                        status,
                        norm_prompt,
                        norm_reason,
                        prev_host,
                        prev_sid,
                        last_handoff_at,
                        timestamp,
                        folder,
                        repository,
                        norm_parent,
                        norm_name,
                        old_gen,
                    ),
                )
                if cur.rowcount != 1:
                    raise PortulaError(
                        f"coord: concurrent baton modification detected for baton {norm_name!r}"
                    )
                if was_active:
                    self._release_outgoing_sessions_in_tx(
                        conn,
                        host=prev_host,
                        session_ids=(prev_sid,),
                        timestamp=timestamp,
                    )

            prev_org_row = conn.execute(
                "SELECT parent_node_id, role, status, fiber_id FROM org_nodes WHERE node_id = ?",
                (f"baton:{norm_name}",),
            ).fetchone()
            allocate_fresh_fiber = existing is None or existing["status"] == "released"
            fresh_fiber_id = _allocate_fiber_id_in_tx(conn) if allocate_fresh_fiber else None

            audit_cur = conn.execute(
                """
                INSERT INTO coordinator_handoffs (
                    name, generation, from_host, from_session_id,
                    to_host, to_session_id, trigger, reason, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    norm_name,
                    new_gen,
                    prev_host if trigger == "attach-override" else None,
                    prev_sid if trigger == "attach-override" else None,
                    norm_host,
                    norm_sid,
                    trigger,
                    norm_reason,
                    timestamp,
                ),
            )
            updated = _fetch_baton(conn, norm_name)
            audit_row = conn.execute(
                "SELECT * FROM coordinator_handoffs WHERE handoff_id = ?",
                (audit_cur.lastrowid,),
            ).fetchone()
            assert updated is not None and audit_row is not None
            org_row = _sync_baton_org_node_in_tx(
                conn,
                updated,
                timestamp=timestamp,
                overwrite_parent=True,
                fiber_id=fresh_fiber_id,
            )
            to_parent_node_id = (
                str(org_row["parent_node_id"]) if org_row["parent_node_id"] is not None else None
            )
            p_exists, p_status, p_role, p_kind, p_fiber_id = _lookup_org_parent_info_in_tx(
                conn, to_parent_node_id
            )
            event_type = "baton.override" if trigger == "attach-override" else "baton.start"
            grade = grade_transition(
                event_type=event_type,
                fiber_kind="baton",
                source="baton",
                from_status=str(existing["status"]) if existing is not None else None,
                to_status=str(updated["status"]),
                from_role=str(existing["role"]) if existing is not None else None,
                to_role=str(updated["role"]),
                from_parent_node_id=(
                    str(prev_org_row["parent_node_id"])
                    if prev_org_row is not None and prev_org_row["parent_node_id"] is not None
                    else None
                ),
                to_parent_node_id=to_parent_node_id,
                parent_exists=p_exists,
                parent_status=p_status,
                parent_role=p_role,
                parent_fiber_kind=p_kind,
                trigger=trigger,
            )
            _append_ledger_event_in_tx(
                conn,
                recorded_at=timestamp,
                baton=norm_name,
                baton_generation=new_gen,
                fiber_id=str(org_row["fiber_id"]),
                node_id=str(org_row["node_id"]),
                fiber_kind="baton",
                event_type=event_type,
                trigger=trigger,
                source="baton",
                conformance=grade.conformance,
                residual_kind=grade.residual_kind,
                anomaly_code=grade.anomaly_code,
                from_status=str(existing["status"]) if existing is not None else None,
                to_status=str(updated["status"]),
                from_role=str(existing["role"]) if existing is not None else None,
                to_role=str(updated["role"]),
                from_parent_node_id=(
                    str(prev_org_row["parent_node_id"])
                    if prev_org_row is not None and prev_org_row["parent_node_id"] is not None
                    else None
                ),
                to_parent_node_id=to_parent_node_id,
                parent_fiber_id=p_fiber_id,
                host=norm_host,
                session_id=norm_sid,
                detail=(
                    {
                        "previous_host": prev_host,
                        "previous_session_id": prev_sid,
                        "reason": norm_reason,
                    }
                    if trigger == "attach-override"
                    else ({"reason": norm_reason} if norm_reason is not None else None)
                ),
            )
            return updated, _handoff_dict(audit_row)

    def activate_baton(
        self,
        *,
        name: str,
        expected_generation: int,
        session_id: str | None = None,
        launch_mode: str | None = None,
        clear_pending_prompt: bool = True,
        now: str | None = None,
    ) -> dict[str, object]:
        """Atomically transition a baton to ``active`` (CAS on *expected_generation*)."""
        norm_name = normalize_baton_name(name)
        norm_gen = normalize_generation(expected_generation)
        norm_sid = (
            normalize_host_session_id(session_id, field="session_id")
            if session_id is not None
            else None
        )
        norm_mode = normalize_launch_mode(launch_mode) if launch_mode is not None else None
        timestamp = utc_now(now)

        with self.write_transaction() as conn:
            existing = _fetch_baton(conn, norm_name)
            if existing is None or existing["status"] == "released":
                raise PortulaError(f"attach: no active or pending baton for {norm_name!r}")
            if int(existing["generation"]) != norm_gen:
                raise PortulaError(
                    f"attach: generation conflict for baton {norm_name!r}: "
                    f"expected {norm_gen}, found {existing['generation']} (held by {existing['host']})"
                )

            next_sid = norm_sid if norm_sid is not None else existing["session_id"]
            next_mode = norm_mode if norm_mode is not None else existing["launch_mode"]
            next_prompt = None if clear_pending_prompt else existing["pending_prompt"]

            cur = conn.execute(
                """
                UPDATE coordinator_baton
                SET status = 'active',
                    session_id = ?,
                    launch_mode = ?,
                    pending_prompt = ?,
                    updated_at = ?
                WHERE name = ? AND generation = ? AND status != 'released'
                """,
                (next_sid, next_mode, next_prompt, timestamp, norm_name, norm_gen),
            )
            if cur.rowcount != 1:
                raise PortulaError(
                    f"attach: generation conflict for baton {norm_name!r} (expected {norm_gen})"
                )
            updated = _fetch_baton(conn, norm_name)
            assert updated is not None
            org_row = _sync_baton_org_node_in_tx(
                conn, updated, timestamp=timestamp, overwrite_parent=False
            )
            _append_ledger_event_in_tx(
                conn,
                recorded_at=timestamp,
                baton=norm_name,
                baton_generation=norm_gen,
                fiber_id=str(org_row["fiber_id"]),
                node_id=str(org_row["node_id"]),
                fiber_kind="baton",
                event_type="baton.activate",
                trigger="activate",
                source="baton",
                conformance="allowed",
                from_status=str(existing["status"]),
                to_status="active",
                from_role=str(existing["role"]),
                to_role=str(updated["role"]),
                to_parent_node_id=(
                    str(org_row["parent_node_id"]) if org_row["parent_node_id"] is not None else None
                ),
                host=str(updated["host"]),
                session_id=str(updated["session_id"]) if updated["session_id"] is not None else None,
            )
            return updated

    def adopt_coordinator_session(
        self,
        *,
        name: str,
        generation: int,
        host: str,
        session_id: str,
        ppid: int | None = None,
        launch_origin: str | None = None,
        now: str | None = None,
    ) -> dict[str, object] | None:
        """Record session_id as the baton's conversation, if the same generation and host still hold it.

        One write transaction. It applies only while the baton is open with generation and host;
        the conversation it held before is released, and session_id becomes the active coordinator
        session (also when an earlier conversation of the same coordinator comes back). The generation
        does not change. Returns the session row, or None when the baton moved on. A conversation that another
        baton keeps raises ConversationOfOtherBaton and records nothing.
        """
        norm_name = normalize_baton_name(name)
        norm_host = normalize_host(host)
        norm_sid = normalize_identifier(session_id, field="session_id")
        norm_gen = normalize_generation(generation)
        norm_ppid = normalize_pid(ppid, field="ppid") if ppid is not None else None
        timestamp = utc_now(now)

        with self.write_transaction() as conn:
            existing = _fetch_baton(conn, norm_name)
            if (
                existing is None
                or existing["status"] == "released"
                or int(existing["generation"]) != norm_gen
                or existing["host"] != norm_host
            ):
                return None
            _refuse_conversation_of_other_baton_in_tx(
                conn, name=norm_name, host=norm_host, session_id=norm_sid
            )
            current = conn.execute(
                "SELECT baton_holder FROM sessions WHERE host = ? AND session_id = ?", (norm_host, norm_sid)
            ).fetchone()
            if current is not None and not current["baton_holder"]:
                return None
            if existing["session_id"] != norm_sid:
                cur = conn.execute(
                    """
                    UPDATE coordinator_baton SET session_id = ?, updated_at = ?
                    WHERE name = ? AND generation = ? AND host = ? AND status != 'released'
                    """,
                    (norm_sid, timestamp, norm_name, norm_gen, norm_host),
                )
                if cur.rowcount != 1:
                    return None
                self._release_outgoing_sessions_in_tx(
                    conn, host=norm_host, session_ids=(existing["session_id"],), timestamp=timestamp
                )
            conn.execute(
                """
                INSERT INTO sessions (
                    host, session_id, role, status, baton_holder, created_at, updated_at
                )
                VALUES (?, ?, ?, 'active', 1, ?, ?)
                ON CONFLICT(host, session_id) DO UPDATE SET
                    role = excluded.role,
                    status = 'active',
                    updated_at = excluded.updated_at,
                    baton_released_at = NULL
                """,
                (norm_host, norm_sid, existing["role"], timestamp, timestamp),
            )
            row = conn.execute(
                "SELECT * FROM sessions WHERE host = ? AND session_id = ?", (norm_host, norm_sid)
            ).fetchone()
            updated_baton = _fetch_baton(conn, norm_name)
            assert row is not None and updated_baton is not None
            org_row = _sync_baton_org_node_in_tx(
                conn, updated_baton, timestamp=timestamp, overwrite_parent=False
            )
            _append_ledger_event_in_tx(
                conn,
                recorded_at=timestamp,
                baton=norm_name,
                baton_generation=norm_gen,
                fiber_id=str(org_row["fiber_id"]),
                node_id=str(org_row["node_id"]),
                fiber_kind="baton",
                event_type="baton.adopt_session",
                trigger="hook.adopt_session",
                source="hook",
                conformance="allowed",
                from_status=str(existing["status"]),
                to_status=str(updated_baton["status"]),
                to_role=str(updated_baton["role"]),
                to_parent_node_id=(
                    str(org_row["parent_node_id"]) if org_row["parent_node_id"] is not None else None
                ),
                host=norm_host,
                session_id=norm_sid,
                ppid=norm_ppid,
                launch_origin=launch_origin,
                detail=(
                    {"previous_session_id": existing["session_id"]}
                    if existing["session_id"] != norm_sid
                    else None
                ),
            )
            return _session_dict(row)

    def replace_baton_session(
        self,
        *,
        name: str,
        expected_generation: int,
        expected_session_id: str,
        session_id: str | None,
        now: str | None = None,
    ) -> dict[str, object] | None:
        """Give the open baton a new conversation (or none), if it still holds expected_session_id.

        A compare-and-swap: it applies only while the baton is open under expected_generation and still
        names expected_session_id, so a conversation that the hook recorded meanwhile is never overwritten.
        The conversation it replaces is released. Returns the baton, or None when nothing changed.
        """
        norm_name = normalize_baton_name(name)
        norm_gen = normalize_generation(expected_generation)
        norm_expected = normalize_identifier(expected_session_id, field="expected_session_id")
        norm_sid = normalize_host_session_id(session_id, field="session_id") if session_id is not None else None
        timestamp = utc_now(now)

        with self.write_transaction() as conn:
            existing = _fetch_baton(conn, norm_name)
            if (
                existing is None
                or existing["status"] == "released"
                or int(existing["generation"]) != norm_gen
                or existing["session_id"] != norm_expected
            ):
                return None
            cur = conn.execute(
                """
                UPDATE coordinator_baton SET session_id = ?, updated_at = ?
                WHERE name = ? AND generation = ? AND status != 'released' AND session_id = ?
                """,
                (norm_sid, timestamp, norm_name, norm_gen, norm_expected),
            )
            if cur.rowcount != 1:
                return None
            self._release_outgoing_sessions_in_tx(
                conn, host=str(existing["host"]), session_ids=(norm_expected,), timestamp=timestamp
            )
            updated_baton = _fetch_baton(conn, norm_name)
            assert updated_baton is not None
            org_row = _sync_baton_org_node_in_tx(
                conn, updated_baton, timestamp=timestamp, overwrite_parent=False
            )
            grade = grade_transition(
                event_type="baton.override",
                fiber_kind="baton",
                source="baton",
                from_status=str(existing["status"]),
                to_status=str(updated_baton["status"]),
                trigger="replace_session",
            )
            _append_ledger_event_in_tx(
                conn,
                recorded_at=timestamp,
                baton=norm_name,
                baton_generation=norm_gen,
                fiber_id=str(org_row["fiber_id"]),
                node_id=str(org_row["node_id"]),
                fiber_kind="baton",
                event_type="baton.override",
                trigger="replace_session",
                source="baton",
                conformance=grade.conformance,
                residual_kind=grade.residual_kind,
                anomaly_code=grade.anomaly_code,
                from_status=str(existing["status"]),
                to_status=str(updated_baton["status"]),
                to_role=str(updated_baton["role"]),
                to_parent_node_id=(
                    str(org_row["parent_node_id"]) if org_row["parent_node_id"] is not None else None
                ),
                host=str(updated_baton["host"]),
                session_id=norm_sid,
                detail={"replaced_session_id": norm_expected, "new_session_id": norm_sid},
            )
            return updated_baton

    def check_resume_conversation(self, *, name: str, host: str, session_id: str) -> None:
        """Refuse a conversation that another baton holds or held, before anything is launched or queued."""
        norm_name = normalize_baton_name(name)
        norm_host = normalize_host(host, field="to_host")
        norm_sid = normalize_host_session_id(session_id, field="--resume-session-id")
        with self.write_transaction() as conn:
            _refuse_conversation_of_other_baton_in_tx(
                conn, name=norm_name, host=norm_host, session_id=norm_sid
            )

    def handoff_baton(
        self,
        *,
        name: str,
        to_host: str,
        to_session_id: str | None = None,
        launch_mode: str = "tmux",
        pending_prompt: str | None = None,
        continue_without_prompt: bool = False,
        trigger: str = "manual",
        reason: str | None = None,
        expected_generation: int | None = None,
        caller_host: str | None = None,
        caller_session_id: str | None = None,
        caller_role: str | None = None,
        caller_managed: bool = False,
        caller_launched: bool = False,
        now: str | None = None,
    ) -> tuple[dict[str, object], dict[str, object], list[str]]:
        """Atomically transfer a coordinator baton using CAS and append a handoff-log row."""
        norm_name = normalize_baton_name(name)
        norm_to_host = normalize_host(to_host, field="to_host")
        norm_to_sid = (
            normalize_host_session_id(to_session_id, field="to_session_id")
            if to_session_id is not None
            else None
        )
        norm_mode = normalize_launch_mode(launch_mode)
        norm_prompt = (
            normalize_prompt(pending_prompt, field="pending_prompt")
            if pending_prompt is not None
            else None
        )
        norm_trigger = normalize_handoff_trigger(trigger)
        if norm_trigger not in TRANSFER_TRIGGERS:
            raise PortulaError(
                f"trigger: handoff requires one of {', '.join(TRANSFER_TRIGGERS)}, got {trigger!r}"
            )
        norm_reason = normalize_reason(reason) if reason is not None else None
        norm_expected_gen = (
            normalize_generation(expected_generation) if expected_generation is not None else None
        )
        norm_caller_host = (
            normalize_host(caller_host, field="caller_host") if caller_host is not None else None
        )
        norm_caller_sid = (
            normalize_identifier(caller_session_id, field="caller_session_id")
            if caller_session_id is not None
            else None
        )
        norm_caller_role = (
            normalize_role(caller_role, field="caller_role") if caller_role is not None else None
        )
        timestamp = utc_now(now)

        with self.write_transaction() as conn:
            existing = _fetch_baton(conn, norm_name)
            if existing is None or existing["status"] == "released":
                raise PortulaError(f"handoff: no active coordinator baton for {norm_name!r}")

            self._validate_baton_caller(
                conn,
                existing,
                name=norm_name,
                action="handoff",
                expected_generation=norm_expected_gen,
                caller_host=norm_caller_host,
                caller_session_id=norm_caller_sid,
                caller_role=norm_caller_role,
                caller_managed=caller_managed,
                caller_launched=caller_launched,
            )
            if norm_to_sid is not None:
                _refuse_conversation_of_other_baton_in_tx(
                    conn, name=norm_name, host=norm_to_host, session_id=norm_to_sid
                )

            old_gen = int(existing["generation"])
            new_gen = old_gen + 1
            from_host = str(existing["host"])
            caller_is_free = norm_caller_sid is not None and _other_baton_holding_in_tx(
                conn, name=norm_name, host=from_host, session_id=norm_caller_sid
            ) is None
            caller_source = (
                norm_caller_sid if norm_caller_host in (None, from_host) and caller_is_free else None
            )
            # The launched holder can have started a new conversation after /clear before its hook
            # updates the baton. Its caller ID is then newer than the saved one.
            from_sid = (
                caller_source if caller_launched and caller_source is not None
                else existing["session_id"] or caller_source
            )
            if continue_without_prompt and norm_prompt is None:
                norm_prompt = continuation_prompt(from_host, str(from_sid) if from_sid else None)

            cur = conn.execute(
                """
                UPDATE coordinator_baton
                SET generation = ?,
                    host = ?,
                    session_id = ?,
                    launch_mode = ?,
                    status = 'pending_launch',
                    pending_prompt = ?,
                    reason = ?,
                    previous_host = ?,
                    previous_session_id = ?,
                    last_handoff_at = ?,
                    updated_at = ?
                WHERE name = ? AND generation = ? AND status != 'released'
                """,
                (
                    new_gen,
                    norm_to_host,
                    norm_to_sid,
                    norm_mode,
                    norm_prompt,
                    norm_reason,
                    from_host,
                    from_sid,
                    timestamp,
                    timestamp,
                    norm_name,
                    old_gen,
                ),
            )
            if cur.rowcount != 1:
                raise PortulaError(
                    f"handoff: generation conflict for baton {norm_name!r} (expected {old_gen})"
                )

            audit_cur = conn.execute(
                """
                INSERT INTO coordinator_handoffs (
                    name, generation, from_host, from_session_id,
                    to_host, to_session_id, trigger, reason, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    norm_name,
                    new_gen,
                    from_host,
                    from_sid,
                    norm_to_host,
                    norm_to_sid,
                    norm_trigger,
                    norm_reason,
                    timestamp,
                ),
            )

            released_sessions = self._release_outgoing_sessions_in_tx(
                conn,
                host=from_host,
                session_ids=(existing["session_id"], norm_caller_sid),
                timestamp=timestamp,
            )

            updated = _fetch_baton(conn, norm_name)
            audit_row = conn.execute(
                "SELECT * FROM coordinator_handoffs WHERE handoff_id = ?",
                (audit_cur.lastrowid,),
            ).fetchone()
            assert updated is not None and audit_row is not None
            org_row = _sync_baton_org_node_in_tx(
                conn, updated, timestamp=timestamp, overwrite_parent=False
            )
            _append_ledger_event_in_tx(
                conn,
                recorded_at=timestamp,
                baton=norm_name,
                baton_generation=new_gen,
                fiber_id=str(org_row["fiber_id"]),
                node_id=str(org_row["node_id"]),
                fiber_kind="baton",
                event_type="baton.handoff",
                trigger=norm_trigger,
                source="baton",
                conformance="allowed",
                from_status=str(existing["status"]),
                to_status="pending_launch",
                from_role=str(existing["role"]),
                to_role=str(updated["role"]),
                to_parent_node_id=(
                    str(org_row["parent_node_id"]) if org_row["parent_node_id"] is not None else None
                ),
                host=norm_to_host,
                session_id=norm_to_sid,
                actor_host=norm_caller_host,
                actor_session_id=norm_caller_sid,
                launch_origin="launched" if caller_launched else None,
                detail={
                    "from_host": from_host,
                    "from_session_id": from_sid,
                    "to_host": norm_to_host,
                    "to_session_id": norm_to_sid,
                    "from_generation": old_gen,
                    "to_generation": new_gen,
                    "reason": norm_reason,
                },
            )
            return updated, _handoff_dict(audit_row), released_sessions

    def release_baton(
        self,
        *,
        name: str,
        expected_generation: int | None = None,
        caller_host: str | None = None,
        caller_session_id: str | None = None,
        caller_role: str | None = None,
        caller_managed: bool = False,
        caller_launched: bool = False,
        reason: str | None = None,
        now: str | None = None,
    ) -> tuple[dict[str, object], list[str]]:
        """Release an active or pending coordinator baton and any matching coordinator session."""
        norm_name = normalize_baton_name(name)
        norm_expected_gen = (
            normalize_generation(expected_generation) if expected_generation is not None else None
        )
        norm_caller_host = (
            normalize_host(caller_host, field="caller_host") if caller_host is not None else None
        )
        norm_caller_sid = (
            normalize_identifier(caller_session_id, field="caller_session_id")
            if caller_session_id is not None
            else None
        )
        norm_caller_role = (
            normalize_role(caller_role, field="caller_role") if caller_role is not None else None
        )
        norm_reason = normalize_reason(reason) if reason is not None else None
        timestamp = utc_now(now)

        with self.write_transaction() as conn:
            existing = _fetch_baton(conn, norm_name)
            if existing is None or existing["status"] == "released":
                raise PortulaError(f"handoff: no active coordinator baton for {norm_name!r}")

            self._validate_baton_caller(
                conn,
                existing,
                name=norm_name,
                action="handoff",
                expected_generation=norm_expected_gen,
                caller_host=norm_caller_host,
                caller_session_id=norm_caller_sid,
                caller_role=norm_caller_role,
                caller_managed=caller_managed,
                caller_launched=caller_launched,
            )

            old_gen = int(existing["generation"])
            cur = conn.execute(
                """
                UPDATE coordinator_baton
                SET status = 'released',
                    pending_prompt = NULL,
                    reason = COALESCE(?, reason),
                    updated_at = ?
                WHERE name = ? AND generation = ? AND status != 'released'
                """,
                (norm_reason, timestamp, norm_name, old_gen),
            )
            if cur.rowcount != 1:
                raise PortulaError(
                    f"handoff: generation conflict for baton {norm_name!r} (expected {old_gen})"
                )

            released_sessions = self._release_outgoing_sessions_in_tx(
                conn,
                host=str(existing["host"]),
                session_ids=(existing["session_id"], norm_caller_sid),
                timestamp=timestamp,
            )

            updated = _fetch_baton(conn, norm_name)
            assert updated is not None
            org_row = _sync_baton_org_node_in_tx(
                conn, updated, timestamp=timestamp, overwrite_parent=False
            )
            parent_id = (
                str(org_row["parent_node_id"]) if org_row["parent_node_id"] is not None else None
            )
            rel_seq = _append_ledger_event_in_tx(
                conn,
                recorded_at=timestamp,
                baton=norm_name,
                baton_generation=old_gen,
                fiber_id=str(org_row["fiber_id"]),
                node_id=str(org_row["node_id"]),
                fiber_kind="baton",
                event_type="baton.release",
                trigger="release",
                source="baton",
                conformance="allowed",
                from_status=str(existing["status"]),
                to_status="released",
                from_role=str(existing["role"]),
                to_role=str(updated["role"]),
                to_parent_node_id=parent_id,
                host=str(updated["host"]),
                session_id=str(updated["session_id"]) if updated["session_id"] is not None else None,
                actor_host=norm_caller_host,
                actor_session_id=norm_caller_sid,
                launch_origin="launched" if caller_launched else None,
                detail={"reason": norm_reason} if norm_reason is not None else None,
            )
            retire_seq = _append_ledger_event_in_tx(
                conn,
                recorded_at=timestamp,
                baton=norm_name,
                baton_generation=old_gen,
                fiber_id=str(org_row["fiber_id"]),
                node_id=str(org_row["node_id"]),
                fiber_kind="baton",
                event_type="fiber.retire",
                trigger="baton.release",
                cause_seq=rel_seq,
                source="baton",
                conformance="allowed",
                from_status="active",
                to_status="released",
                from_role=str(updated["role"]),
                to_role=str(updated["role"]),
                to_parent_node_id=parent_id,
                host=str(updated["host"]),
                session_id=str(updated["session_id"]) if updated["session_id"] is not None else None,
            )
            _score_claims_on_retire_in_tx(
                conn,
                fiber_id=str(org_row["fiber_id"]),
                node_id=str(org_row["node_id"]),
                actual_status="released",
                retired_at=timestamp,
                retire_seq=retire_seq,
            )
            return updated, released_sessions

    def get_org_node(self, node_id: str) -> dict[str, object] | None:
        """Fetch one org-hierarchy node by *node_id* without creating a missing store."""
        norm_id = normalize_node_id(node_id)
        for node in self.snapshot().org_nodes:
            if node["node_id"] == norm_id:
                return node
        return None

    def list_org_nodes(self) -> list[dict[str, object]]:
        """List all org-hierarchy nodes without creating a missing store."""
        return list(self.snapshot().org_nodes)

    def _upsert_org_node_in_tx(
        self,
        conn: sqlite3.Connection,
        *,
        norm_id: str,
        norm_role: str,
        norm_source: str,
        norm_parent: str | None,
        inherit_parent_baton: bool,
        norm_baton: str | None,
        norm_project: str | None,
        inherit_parent_project: bool,
        replace_project_from_parent: bool = False,
        norm_host: str | None,
        norm_sid: str | None,
        norm_agent_id: str | None,
        norm_pid: int | None,
        norm_label: str | None,
        clear_label: bool,
        norm_status: str,
        keep_existing_role: bool,
        keep_existing_assignment: bool,
        keep_existing_project_label: bool = False,
        timestamp: str,
        norm_fiber_kind: str | None = None,
        raw_agent_type: str | None = None,
        ppid: int | None = None,
        proc_ancestor_node_id: str | None = None,
        env_claimed_parent_id: str | None = None,
        env_claimed_role: str | None = None,
        inherited_env_leak: bool = False,
        pending_native_role: bool = False,
        actor_host: str | None = None,
        actor_session_id: str | None = None,
        launch_origin: str | None = None,
        trigger: str | None = None,
    ) -> dict[str, object]:
        existing = conn.execute(
            "SELECT * FROM org_nodes WHERE node_id = ?",
            (norm_id,),
        ).fetchone()
        if existing is not None and existing["source"] == "baton" and norm_source != "baton":
            raise PortulaError(
                f"org: cannot overwrite coordinator baton node {norm_id!r} via {norm_source!r}"
            )

        # Read refinements in this transaction, even if org update ran after
        # the hook took its parent-resolution snapshot.
        if keep_existing_assignment and existing is not None:
            norm_parent = existing["parent_node_id"]
            norm_baton = None
            inherit_parent_baton = True
            replace_project_from_parent = False
            keep_existing_role = True
            norm_label = None
            clear_label = False
            norm_fiber_kind = str(existing["fiber_kind"])
            pending_native_role = False

        eff_parent = (
            norm_parent
            if (norm_source != "hook" or norm_parent is not None or existing is None)
            else existing["parent_node_id"]
        )
        _check_org_parent_cycle_in_tx(conn, node_id=norm_id, parent_node_id=eff_parent)

        eff_baton = norm_baton
        if eff_baton is None and inherit_parent_baton and eff_parent is not None:
            prow = conn.execute(
                "SELECT baton FROM org_nodes WHERE node_id = ?",
                (eff_parent,),
            ).fetchone()
            if prow is not None and prow["baton"] is not None:
                eff_baton = str(prow["baton"])
            elif eff_parent.startswith("baton:"):
                try:
                    eff_baton = normalize_baton_name(eff_parent[len("baton:"):])
                except PortulaError:
                    eff_baton = None
        if eff_baton is None and existing is not None:
            eff_baton = existing["baton"]

        eff_project = norm_project
        if eff_project is None:
            need_parent = (
                inherit_parent_project
                and eff_parent is not None
                and (replace_project_from_parent or existing is None or existing["project"] is None)
            )
            parent = (
                conn.execute(
                    "SELECT project FROM org_nodes WHERE node_id = ?", (eff_parent,),
                ).fetchone()
                if need_parent
                else None
            )
            if replace_project_from_parent and parent is not None:
                eff_project = parent["project"]
            elif existing is not None and existing["project"] is not None:
                eff_project = existing["project"]
            elif parent is not None:
                eff_project = parent["project"]

        if keep_existing_role and existing is not None:
            norm_role = str(existing["role"])

        # A host agent type can seed a project label but cannot replace an assignment.
        if (
            keep_existing_project_label
            and existing is not None
            and existing["role"] == norm_role == "project-coordinator"
            and existing["label"] is not None
        ):
            norm_label = None

        _reject_portfolio_non_project_parent_in_tx(
            conn, role=norm_role, parent_node_id=eff_parent
        )

        if existing is None:
            eff_fiber_kind = norm_fiber_kind or ("baton" if norm_source == "baton" else "delegated")
            fiber_id = _allocate_fiber_id_in_tx(conn)
        else:
            eff_fiber_kind = (
                norm_fiber_kind
                if norm_fiber_kind is not None
                else (
                    str(existing["fiber_kind"])
                    if existing["fiber_kind"] in FIBER_KINDS
                    else ("baton" if existing["source"] == "baton" else "delegated")
                )
            )
            fiber_id = (
                str(existing["fiber_id"])
                if existing["fiber_id"] is not None
                else _allocate_fiber_id_in_tx(conn)
            )

        is_terminal = norm_status in TERMINAL_ORG_STATUSES
        finished_at = timestamp if is_terminal else None

        if existing is None:
            conn.execute(
                """
                INSERT INTO org_nodes (
                    node_id, parent_node_id, baton, project, role, host, session_id,
                    agent_id, pid, label, status, source, created_at, updated_at, finished_at,
                    fiber_id, fiber_kind
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    norm_id,
                    eff_parent,
                    eff_baton,
                    eff_project,
                    norm_role,
                    norm_host,
                    norm_sid,
                    norm_agent_id,
                    norm_pid,
                    norm_label,
                    norm_status,
                    norm_source,
                    timestamp,
                    timestamp,
                    finished_at,
                    fiber_id,
                    eff_fiber_kind,
                ),
            )
        else:
            conn.execute(
                """
                UPDATE org_nodes
                SET parent_node_id = ?,
                    baton = ?,
                    project = ?,
                    role = ?,
                    host = COALESCE(?, host),
                    session_id = COALESCE(?, session_id),
                    agent_id = COALESCE(?, agent_id),
                    pid = COALESCE(?, pid),
                    label = CASE WHEN ? THEN NULL ELSE COALESCE(?, label) END,
                    status = ?,
                    source = ?,
                    updated_at = later_timestamp(updated_at, ?),
                    finished_at = ?,
                    fiber_id = ?,
                    fiber_kind = ?
                WHERE node_id = ?
                """,
                (
                    eff_parent,
                    eff_baton,
                    eff_project,
                    norm_role,
                    norm_host,
                    norm_sid,
                    norm_agent_id,
                    norm_pid,
                    int(clear_label),
                    norm_label,
                    norm_status,
                    norm_source,
                    timestamp,
                    finished_at,
                    fiber_id,
                    eff_fiber_kind,
                    norm_id,
                ),
            )
        row = conn.execute(
            "SELECT * FROM org_nodes WHERE node_id = ?",
            (norm_id,),
        ).fetchone()
        assert row is not None

        eff_trigger = trigger or (
            "hook.session_start"
            if norm_source == "hook"
            else ("cli.org_register" if norm_source == "cli" else "baton.sync")
        )
        if existing is None:
            p_exists, p_status, p_role, p_kind, p_fiber_id = _lookup_org_parent_info_in_tx(
                conn, eff_parent
            )
            node_host = str(row["host"]) if row["host"] is not None else None
            node_sid = str(row["session_id"]) if row["session_id"] is not None else None
            node_agent = str(row["agent_id"]) if row["agent_id"] is not None else None
            node_pid = int(row["pid"]) if type(row["pid"]) is int and row["pid"] >= 1 else None
            node_label = str(row["label"]) if row["label"] is not None else None
            fork_seq = _grade_and_append_org_event_in_tx(
                conn,
                recorded_at=timestamp,
                baton=eff_baton,
                fiber_id=fiber_id,
                node_id=norm_id,
                fiber_kind=eff_fiber_kind,
                event_type="fiber.fork",
                trigger=eff_trigger,
                source=norm_source,
                from_status=None,
                to_status=norm_status,
                from_role=None,
                to_role=norm_role,
                from_parent_node_id=None,
                to_parent_node_id=eff_parent,
                parent_exists=p_exists,
                parent_status=p_status,
                parent_role=p_role,
                parent_fiber_kind=p_kind,
                parent_fiber_id=p_fiber_id,
                host=node_host,
                session_id=node_sid,
                agent_id=node_agent,
                raw_agent_type=raw_agent_type,
                pid=node_pid,
                ppid=ppid,
                proc_ancestor_node_id=proc_ancestor_node_id,
                env_claimed_parent_id=env_claimed_parent_id,
                env_claimed_role=env_claimed_role,
                actor_host=actor_host,
                actor_session_id=actor_session_id,
                launch_origin=launch_origin,
                label=node_label,
                inherited_env_leak=inherited_env_leak,
                pending_native_role=pending_native_role,
                detail={"project": eff_project} if eff_project is not None else None,
            )
            if is_terminal:
                retire_seq = _append_ledger_event_in_tx(
                    conn,
                    recorded_at=timestamp,
                    baton=eff_baton,
                    baton_generation=None,
                    fiber_id=fiber_id,
                    node_id=norm_id,
                    fiber_kind=eff_fiber_kind,
                    event_type="fiber.retire",
                    trigger=eff_trigger,
                    cause_seq=fork_seq,
                    source=norm_source,
                    conformance="allowed",
                    from_status=norm_status,
                    to_status=norm_status,
                    from_role=norm_role,
                    to_role=norm_role,
                    to_parent_node_id=eff_parent,
                    parent_fiber_id=p_fiber_id,
                    host=node_host,
                    session_id=node_sid,
                    agent_id=node_agent,
                    pid=node_pid,
                    ppid=ppid,
                    label=node_label,
                )
                _score_claims_on_retire_in_tx(
                    conn,
                    fiber_id=fiber_id,
                    node_id=norm_id,
                    actual_status=norm_status,
                    retired_at=timestamp,
                    retire_seq=retire_seq,
                )
        else:
            _record_org_mutation_events_in_tx(
                conn,
                existing=existing,
                updated_row=row,
                fiber_id=fiber_id,
                fiber_kind=eff_fiber_kind,
                source=norm_source,
                trigger=eff_trigger,
                timestamp=timestamp,
                raw_agent_type=raw_agent_type,
                ppid=ppid,
                proc_ancestor_node_id=proc_ancestor_node_id,
                env_claimed_parent_id=env_claimed_parent_id,
                env_claimed_role=env_claimed_role,
                inherited_env_leak=inherited_env_leak,
                pending_native_role=pending_native_role,
                actor_host=actor_host,
                actor_session_id=actor_session_id,
                launch_origin=launch_origin,
            )

        return _written_org_node(conn, row)

    def upsert_org_node(
        self,
        *,
        node_id: str,
        role: str,
        source: str = "cli",
        parent_node_id: str | None = None,
        inherit_parent_baton: bool = True,
        baton: str | None = None,
        project: str | None = None,
        inherit_parent_project: bool = True,
        replace_project_from_parent: bool = False,
        host: str | None = None,
        session_id: str | None = None,
        agent_id: str | None = None,
        pid: int | None = None,
        ppid: int | None = None,
        label: str | None = None,
        clear_label: bool = False,
        status: str = "active",
        keep_existing_role: bool = False,
        keep_existing_assignment: bool = False,
        keep_existing_project_label: bool = False,
        fiber_kind: str | None = None,
        raw_agent_type: str | None = None,
        proc_ancestor_node_id: str | None = None,
        env_claimed_parent_id: str | None = None,
        env_claimed_role: str | None = None,
        inherited_env_leak: bool = False,
        pending_native_role: bool = False,
        actor_host: str | None = None,
        actor_session_id: str | None = None,
        launch_origin: str | None = None,
        now: str | None = None,
    ) -> dict[str, object]:
        """Create or update an ``org_nodes`` row with cycle checking.

        With *keep_existing_role*, *role* applies only to a new row: a row already
        recorded keeps the role it has. With *keep_existing_assignment*, a
        helper keeps its parent, role and label and follows the parent's baton.
        With *keep_existing_project_label*, a fallback label only fills a missing
        label on a returning project coordinator.
        With *clear_label*, an existing row's label is cleared to ``NULL``.
        An omitted project keeps a recorded project, otherwise inheriting from
        the effective parent in this transaction unless inheritance is disabled;
        with *replace_project_from_parent* (and *inherit_parent_project*), an
        omitted project reads the effective parent's current project (including
        ``NULL``) before falling back to any recorded project.
        """
        if clear_label and label is not None:
            raise PortulaError("org: cannot combine label and clear_label")
        norm_id = normalize_node_id(node_id, field="node_id")
        norm_source = normalize_org_source(source)
        if norm_source != "baton" and norm_id.startswith("baton:"):
            raise PortulaError(
                f"org: node ID {norm_id!r} starts with 'baton:', which is reserved for coordinator batons"
            )
        norm_role = normalize_role(role)
        norm_parent = (
            normalize_node_id(parent_node_id, field="parent_node_id")
            if parent_node_id is not None
            else None
        )
        norm_baton = normalize_baton_name(baton) if baton is not None else None
        norm_project = normalize_project(project) if project is not None else None
        norm_host = normalize_host(host) if host is not None else None
        norm_sid = (
            normalize_identifier(session_id, field="session_id", max_len=256)
            if session_id is not None
            else None
        )
        norm_agent_id = (
            normalize_identifier(agent_id, field="agent_id", max_len=256)
            if agent_id is not None
            else None
        )
        norm_pid = normalize_pid(pid) if pid is not None else None
        norm_ppid = normalize_pid(ppid, field="ppid") if ppid is not None else None
        norm_label = normalize_label(label) if label is not None else None
        norm_status = normalize_org_status(status)
        allowed_kinds = FIBER_KINDS if norm_source == "baton" else ("delegated", "probe")
        norm_fiber_kind = (
            normalize_fiber_kind(fiber_kind, allowed=allowed_kinds)
            if fiber_kind is not None
            else None
        )
        norm_actor_host = normalize_host(actor_host, field="actor_host") if actor_host is not None else None
        timestamp = utc_now(now)

        with self.write_transaction() as conn:
            return self._upsert_org_node_in_tx(
                conn,
                norm_id=norm_id,
                norm_role=norm_role,
                norm_source=norm_source,
                norm_parent=norm_parent,
                inherit_parent_baton=inherit_parent_baton,
                norm_baton=norm_baton,
                norm_project=norm_project,
                inherit_parent_project=inherit_parent_project,
                replace_project_from_parent=replace_project_from_parent,
                norm_host=norm_host,
                norm_sid=norm_sid,
                norm_agent_id=norm_agent_id,
                norm_pid=norm_pid,
                norm_label=norm_label,
                clear_label=clear_label,
                norm_status=norm_status,
                keep_existing_role=keep_existing_role,
                keep_existing_assignment=keep_existing_assignment,
                keep_existing_project_label=keep_existing_project_label,
                timestamp=timestamp,
                norm_fiber_kind=norm_fiber_kind,
                raw_agent_type=raw_agent_type,
                ppid=norm_ppid,
                proc_ancestor_node_id=proc_ancestor_node_id,
                env_claimed_parent_id=env_claimed_parent_id,
                env_claimed_role=env_claimed_role,
                inherited_env_leak=inherited_env_leak,
                pending_native_role=pending_native_role,
                actor_host=norm_actor_host,
                actor_session_id=actor_session_id,
                launch_origin=launch_origin,
            )

    def update_org_node(
        self,
        node_id: str,
        *,
        status: str | None = None,
        label: str | None = None,
        parent_node_id: str | None = None,
        clear_parent: bool = False,
        role: str | None = None,
        baton: str | None = None,
        project: str | None = None,
        clear_project: bool = False,
        pid: int | None = None,
        outcome: str | None = None,
        now: str | None = None,
    ) -> dict[str, object]:
        """Update attributes of an existing ``org_nodes`` row.

        *outcome* says how the work of a finished row ended, and leaves its ``finished_at`` alone.
        """
        if clear_parent and parent_node_id is not None:
            raise PortulaError("org update: cannot combine --parent and --clear-parent")
        if clear_project and project is not None:
            raise PortulaError("org update: cannot combine --project and --clear-project")
        if (
            status is None
            and label is None
            and parent_node_id is None
            and not clear_parent
            and role is None
            and baton is None
            and project is None
            and not clear_project
            and pid is None
            and outcome is None
        ):
            raise PortulaError(
                "org update: specify at least one of --status, --label, --parent, "
                "--clear-parent, --role, --baton, --project, --clear-project, or --outcome"
            )

        norm_id = normalize_node_id(node_id, field="node_id")
        norm_status = normalize_org_status(status, field="--status") if status is not None else None
        norm_label = normalize_label(label, field="--label") if label is not None else None
        norm_parent = (
            normalize_node_id(parent_node_id, field="--parent")
            if parent_node_id is not None
            else None
        )
        norm_role = (
            normalize_role(role, field="--role")
            if role is not None
            else None
        )
        norm_baton = (
            normalize_baton_name(baton, field="--baton")
            if baton is not None
            else None
        )
        norm_project = normalize_project(project, field="--project") if project is not None else None
        norm_pid = normalize_pid(pid, field="--pid") if pid is not None else None
        norm_outcome = normalize_org_outcome(outcome) if outcome is not None else None
        timestamp = utc_now(now)

        with self.write_transaction() as conn:
            existing = conn.execute(
                "SELECT * FROM org_nodes WHERE node_id = ?",
                (norm_id,),
            ).fetchone()
            if existing is None:
                raise PortulaError(f"org update: unknown org node {norm_id!r}")

            if existing["source"] == "baton":
                if norm_status is not None:
                    raise PortulaError(
                        f"org update: status of coordinator baton node {norm_id!r} is managed by "
                        "its baton; release it with `portula handoff --release`"
                    )
                if norm_role is not None and norm_role != existing["role"]:
                    raise PortulaError(
                        f"org update: cannot change role of coordinator baton node {norm_id!r}"
                    )
                if norm_baton is not None and norm_baton != existing["baton"]:
                    raise PortulaError(
                        f"org update: cannot change --baton of coordinator baton node {norm_id!r}"
                    )
                if norm_pid is not None:
                    raise PortulaError(
                        f"org update: cannot change --pid of coordinator baton node {norm_id!r}"
                    )

            if clear_parent:
                next_parent: str | None = None
            elif norm_parent is not None:
                next_parent = norm_parent
            else:
                next_parent = existing["parent_node_id"]
            _check_org_parent_cycle_in_tx(conn, node_id=norm_id, parent_node_id=next_parent)

            if existing["source"] == "baton" and (clear_parent or norm_parent is not None):
                own_name = str(existing["baton"])
                next_parent_name: str | None = None
                if next_parent is not None and next_parent.startswith("baton:"):
                    next_parent_name = normalize_baton_name(next_parent[len("baton:"):], field="--parent")
                _check_baton_parent_cycle_in_tx(
                    conn, name=own_name, parent_name=next_parent_name
                )
                conn.execute(
                    "UPDATE coordinator_baton SET parent_name = ?, updated_at = later_timestamp(updated_at, ?) "
                    "WHERE name = ?",
                    (next_parent_name, timestamp, own_name),
                )

            next_status = norm_status if norm_status is not None else str(existing["status"])
            if norm_outcome is not None and next_status not in ("done", "released"):
                raise PortulaError(
                    f"org update: {norm_id!r} is {next_status}, and only a done or released node "
                    "has an --outcome"
                )
            if norm_status is None:
                next_finished = existing["finished_at"]
            elif norm_status in TERMINAL_ORG_STATUSES:
                next_finished = timestamp
            else:
                next_finished = None
            if norm_outcome is not None and next_finished is None:
                raise PortulaError(
                    f"org update: {norm_id!r} has no finish time, which an --outcome belongs to; "
                    "a delegated node gets one with --status done"
                )

            next_label = norm_label if norm_label is not None else existing["label"]
            next_role = norm_role if norm_role is not None else str(existing["role"])
            if next_parent != existing["parent_node_id"] or next_role != existing["role"]:
                _reject_portfolio_non_project_parent_in_tx(
                    conn, role=next_role, parent_node_id=next_parent
                )
            next_baton = norm_baton if norm_baton is not None else existing["baton"]
            next_project = norm_project if norm_project is not None else existing["project"]
            if clear_project:
                next_project = None
            elif next_project is None and norm_parent is not None:
                parent = conn.execute(
                    "SELECT project FROM org_nodes WHERE node_id = ?", (next_parent,),
                ).fetchone()
                if parent is not None:
                    next_project = parent["project"]

            fiber_id = (
                str(existing["fiber_id"])
                if existing["fiber_id"] is not None
                else _allocate_fiber_id_in_tx(conn)
            )
            eff_fiber_kind = (
                str(existing["fiber_kind"])
                if existing["fiber_kind"] in FIBER_KINDS
                else ("baton" if existing["source"] == "baton" else "delegated")
            )

            conn.execute(
                """
                UPDATE org_nodes
                SET parent_node_id = ?,
                    baton = ?,
                    project = ?,
                    role = ?,
                    pid = COALESCE(?, pid),
                    label = ?,
                    status = ?,
                    updated_at = later_timestamp(updated_at, ?),
                    finished_at = ?,
                    fiber_id = ?
                WHERE node_id = ?
                """,
                (
                    next_parent,
                    next_baton,
                    next_project,
                    next_role,
                    norm_pid,
                    next_label,
                    next_status,
                    timestamp,
                    next_finished,
                    fiber_id,
                    norm_id,
                ),
            )
            row = conn.execute(
                "SELECT * FROM org_nodes WHERE node_id = ?",
                (norm_id,),
            ).fetchone()
            assert row is not None
            _record_org_mutation_events_in_tx(
                conn,
                existing=existing,
                updated_row=row,
                fiber_id=fiber_id,
                fiber_kind=eff_fiber_kind,
                source="cli",
                trigger="cli.org_update",
                timestamp=timestamp,
            )
            if norm_outcome is not None:
                _record_outcome_in_tx(conn, row, norm_outcome, timestamp=timestamp)
            return _written_org_node(conn, row)

    def finish_org_node(
        self,
        node_id: str,
        *,
        failed: bool = False,
        label: str | None = None,
        recursive: bool = False,
        outcome: str | None = None,
        now: str | None = None,
    ) -> tuple[dict[str, object], list[str]]:
        """Mark an existing non-baton ``org_nodes`` row (and optional active/waiting subtree) ``done`` or ``failed``.

        *outcome* says how the work of *node_id* itself ended; descendants get none.
        """
        if failed and outcome is not None:
            raise PortulaError("org done: cannot combine --failed and --outcome")
        norm_outcome = normalize_org_outcome(outcome) if outcome is not None else None
        norm_id = normalize_node_id(node_id, field="node_id")
        norm_label = normalize_label(label, field="--label") if label is not None else None
        target_status = "failed" if failed else "done"
        timestamp = utc_now(now)

        with self.write_transaction() as conn:
            existing = conn.execute(
                "SELECT * FROM org_nodes WHERE node_id = ?",
                (norm_id,),
            ).fetchone()
            if existing is None:
                raise PortulaError(f"org done: unknown org node {norm_id!r}")
            if existing["source"] == "baton":
                raise PortulaError(
                    f"org done: coordinator baton node {norm_id!r} is managed by its baton; "
                    "release it with `portula handoff --release`"
                )
            root_fiber_id = (
                str(existing["fiber_id"])
                if existing["fiber_id"] is not None
                else _allocate_fiber_id_in_tx(conn)
            )
            root_fiber_kind = (
                str(existing["fiber_kind"])
                if existing["fiber_kind"] in FIBER_KINDS
                else "delegated"
            )
            conn.execute(
                """
                UPDATE org_nodes
                SET status = ?,
                    label = COALESCE(?, label),
                    updated_at = later_timestamp(updated_at, ?),
                    finished_at = ?,
                    fiber_id = ?
                WHERE node_id = ?
                """,
                (target_status, norm_label, timestamp, timestamp, root_fiber_id, norm_id),
            )
            updated_ids: list[str] = [norm_id]

            root_row = conn.execute(
                "SELECT * FROM org_nodes WHERE node_id = ?",
                (norm_id,),
            ).fetchone()
            assert root_row is not None
            if norm_outcome is not None:
                _record_outcome_in_tx(conn, root_row, norm_outcome, timestamp=timestamp)
            root_trigger = "cli.org_done_failed" if failed else "cli.org_done"
            root_retire_seq = _append_ledger_event_in_tx(
                conn,
                recorded_at=timestamp,
                baton=str(root_row["baton"]) if root_row["baton"] is not None else None,
                baton_generation=None,
                fiber_id=root_fiber_id,
                node_id=norm_id,
                fiber_kind=root_fiber_kind,
                event_type="fiber.retire",
                trigger=root_trigger,
                source="cli",
                conformance="allowed",
                from_status=str(existing["status"]),
                to_status=target_status,
                from_role=str(existing["role"]),
                to_role=str(root_row["role"]),
                to_parent_node_id=(
                    str(root_row["parent_node_id"]) if root_row["parent_node_id"] is not None else None
                ),
                host=str(root_row["host"]) if root_row["host"] is not None else None,
                session_id=str(root_row["session_id"]) if root_row["session_id"] is not None else None,
                agent_id=str(root_row["agent_id"]) if root_row["agent_id"] is not None else None,
                pid=int(root_row["pid"]) if type(root_row["pid"]) is int and root_row["pid"] >= 1 else None,
                label=str(root_row["label"]) if root_row["label"] is not None else None,
            )
            _score_claims_on_retire_in_tx(
                conn,
                fiber_id=root_fiber_id,
                node_id=norm_id,
                actual_status=target_status,
                retired_at=timestamp,
                retire_seq=root_retire_seq,
            )

            if recursive:
                children_by_parent: dict[str, list[sqlite3.Row]] = {}
                for child_row in conn.execute(
                    "SELECT * FROM org_nodes ORDER BY rtrim(created_at, 'Z'), node_id ASC"
                ).fetchall():
                    raw_parent = child_row["parent_node_id"]
                    if raw_parent is not None:
                        children_by_parent.setdefault(str(raw_parent), []).append(child_row)

                visited: set[str] = {norm_id}
                descendants_to_finish: list[sqlite3.Row] = []
                stack = list(reversed(children_by_parent.get(norm_id, ())))
                while stack:
                    child = stack.pop()
                    cid = str(child["node_id"])
                    if cid in visited:
                        continue
                    visited.add(cid)
                    if child["source"] == "baton":
                        continue
                    if child["status"] in ("active", "waiting"):
                        descendants_to_finish.append(child)
                    stack.extend(reversed(children_by_parent.get(cid, ())))

                for desc in descendants_to_finish:
                    cid = str(desc["node_id"])
                    desc_fiber_id = (
                        str(desc["fiber_id"])
                        if desc["fiber_id"] is not None
                        else _allocate_fiber_id_in_tx(conn)
                    )
                    desc_fiber_kind = (
                        str(desc["fiber_kind"])
                        if desc["fiber_kind"] in FIBER_KINDS
                        else "delegated"
                    )
                    conn.execute(
                        """
                        UPDATE org_nodes
                        SET status = ?,
                            updated_at = later_timestamp(updated_at, ?),
                            finished_at = ?,
                            fiber_id = ?
                        WHERE node_id = ?
                        """,
                        (target_status, timestamp, timestamp, desc_fiber_id, cid),
                    )
                    desc_retire_seq = _append_ledger_event_in_tx(
                        conn,
                        recorded_at=timestamp,
                        baton=str(desc["baton"]) if desc["baton"] is not None else None,
                        baton_generation=None,
                        fiber_id=desc_fiber_id,
                        node_id=cid,
                        fiber_kind=desc_fiber_kind,
                        event_type="fiber.retire",
                        trigger="cascade_done",
                        cause_seq=root_retire_seq,
                        source="cli",
                        conformance="allowed",
                        from_status=str(desc["status"]),
                        to_status=target_status,
                        from_role=str(desc["role"]),
                        to_role=str(desc["role"]),
                        to_parent_node_id=(
                            str(desc["parent_node_id"]) if desc["parent_node_id"] is not None else None
                        ),
                        host=str(desc["host"]) if desc["host"] is not None else None,
                        session_id=str(desc["session_id"]) if desc["session_id"] is not None else None,
                        agent_id=str(desc["agent_id"]) if desc["agent_id"] is not None else None,
                        pid=int(desc["pid"]) if type(desc["pid"]) is int and desc["pid"] >= 1 else None,
                        label=str(desc["label"]) if desc["label"] is not None else None,
                    )
                    _score_claims_on_retire_in_tx(
                        conn,
                        fiber_id=desc_fiber_id,
                        node_id=cid,
                        actual_status=target_status,
                        retired_at=timestamp,
                        retire_seq=desc_retire_seq,
                    )
                    updated_ids.append(cid)

            conn.executemany(
                "UPDATE project_coordinator_launches SET held = 0 "
                "WHERE node_id = ? AND launch_id IS NULL AND held = 1",
                ((finished_id,) for finished_id in updated_ids),
            )
            return _written_org_node(conn, root_row), updated_ids

    def list_ledger_events(
        self,
        *,
        fiber_id: str | None = None,
        node_id: str | None = None,
        baton: str | None = None,
        project: str | None = None,
        conformance: str | None = None,
        anomaly_code: str | None = None,
        since_seq: int | None = None,
        limit: int | None = None,
    ) -> list[dict[str, object]]:
        """Read ``ledger_events`` rows strictly read-only (returning ``[]`` on missing/legacy stores)."""
        _head_seq, events = self.read_ledger_events_snapshot(
            fiber_id=fiber_id,
            node_id=node_id,
            baton=baton,
            project=project,
            conformance=conformance,
            anomaly_code=anomaly_code,
            since_seq=since_seq,
            limit=limit,
        )
        return events

    def read_ledger_events_snapshot(
        self,
        *,
        fiber_id: str | None = None,
        node_id: str | None = None,
        baton: str | None = None,
        project: str | None = None,
        conformance: str | None = None,
        anomaly_code: str | None = None,
        since_seq: int | None = None,
        limit: int | None = None,
    ) -> tuple[int, list[dict[str, object]]]:
        """Read ``(head_seq, events)`` in one consistent strictly read-only transaction."""
        norm_baton = normalize_baton_name(baton) if baton is not None else None
        norm_project = normalize_project(project) if project is not None else None
        if since_seq is not None and (
            isinstance(since_seq, bool) or not isinstance(since_seq, int) or since_seq < 0
        ):
            raise PortulaError("ledger: since_seq must be an integer >= 0")
        if limit is not None and (
            isinstance(limit, bool) or not isinstance(limit, int) or limit < 1
        ):
            raise PortulaError("ledger: limit must be an integer >= 1")
        with self._connect_readonly(untouched=True) as conn:
            if conn is None:
                return 0, []
            conn.execute("BEGIN")
            try:
                result = _query_ledger_events_from_conn(
                    conn,
                    fiber_id=fiber_id,
                    node_id=node_id,
                    baton=norm_baton,
                    project=norm_project,
                    conformance=conformance,
                    anomaly_code=anomaly_code,
                    since_seq=since_seq,
                    limit=limit,
                )
                conn.commit()
                return result
            except BaseException:
                conn.rollback()
                raise

    def read_snapshot_with_events(self) -> tuple[BatonSnapshot, list[dict[str, object]]]:
        """Read the store snapshot and ``ledger_events`` from one consistent read-only transaction."""
        with self._connect_readonly(untouched=True) as conn:
            if conn is None:
                return read_snapshot_from_conn(None), []
            conn.execute("BEGIN")
            try:
                snap = read_snapshot_from_conn(conn)
                _head_seq, events = _query_ledger_events_from_conn(conn)
                conn.commit()
                return snap, events
            except BaseException:
                conn.rollback()
                raise

    def read_audit_snapshot(self) -> dict[str, object]:
        """Read snapshot, ledger events, claims, and outcomes in one consistent read-only transaction."""
        with self._connect_readonly(untouched=True) as conn:
            if conn is None:
                return {
                    "snapshot": read_snapshot_from_conn(None),
                    "head_seq": 0,
                    "events": [],
                    "claims": [],
                    "outcomes": [],
                }
            conn.execute("BEGIN")
            try:
                snap = read_snapshot_from_conn(conn)
                head_seq, events = _query_ledger_events_from_conn(conn)
                claims = (
                    [
                        _ledger_claim_dict(row)
                        for row in conn.execute(
                            "SELECT * FROM ledger_claims ORDER BY created_at ASC, claim_id ASC"
                        ).fetchall()
                    ]
                    if _has_table(conn, "ledger_claims")
                    else []
                )
                outcomes = (
                    [
                        _ledger_outcome_dict(row)
                        for row in conn.execute(
                            "SELECT * FROM ledger_outcomes ORDER BY retired_at ASC, claim_id ASC"
                        ).fetchall()
                    ]
                    if _has_table(conn, "ledger_outcomes")
                    else []
                )
                conn.commit()
                return {
                    "snapshot": snap,
                    "head_seq": head_seq,
                    "events": events,
                    "claims": claims,
                    "outcomes": outcomes,
                }
            except BaseException:
                conn.rollback()
                raise

    def list_policy_epochs(self) -> list[dict[str, object]]:
        """Read ``policy_epochs`` rows strictly read-only (returning ``[]`` on missing/legacy stores)."""
        with self._connect_readonly(untouched=True) as conn:
            if conn is None:
                return []
            has_table = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'policy_epochs'"
            ).fetchone()
            if has_table is None:
                return []
            rows = conn.execute("SELECT * FROM policy_epochs ORDER BY epoch_id ASC").fetchall()
            return [_policy_epoch_dict(row) for row in rows]

    def list_ledger_claims(
        self,
        *,
        fiber_id: str | None = None,
        node_id: str | None = None,
    ) -> list[dict[str, object]]:
        """Read ``ledger_claims`` rows strictly read-only (returning ``[]`` on missing/legacy stores)."""
        with self._connect_readonly(untouched=True) as conn:
            if conn is None:
                return []
            has_table = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'ledger_claims'"
            ).fetchone()
            if has_table is None:
                return []
            clauses: list[str] = []
            params: list[object] = []
            if fiber_id is not None:
                clauses.append("fiber_id = ?")
                params.append(fiber_id)
            if node_id is not None:
                clauses.append("node_id = ?")
                params.append(node_id)
            where = f"WHERE {' AND '.join(clauses)} " if clauses else ""
            rows = conn.execute(
                f"SELECT * FROM ledger_claims {where}ORDER BY created_at ASC, claim_id ASC",
                tuple(params),
            ).fetchall()
            return [_ledger_claim_dict(row) for row in rows]

    def list_ledger_outcomes(
        self,
        *,
        fiber_id: str | None = None,
        node_id: str | None = None,
    ) -> list[dict[str, object]]:
        """Read ``ledger_outcomes`` rows strictly read-only (returning ``[]`` on missing/legacy stores)."""
        with self._connect_readonly(untouched=True) as conn:
            if conn is None:
                return []
            has_table = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'ledger_outcomes'"
            ).fetchone()
            if has_table is None:
                return []
            clauses: list[str] = []
            params: list[object] = []
            if fiber_id is not None:
                clauses.append("fiber_id = ?")
                params.append(fiber_id)
            if node_id is not None:
                clauses.append("node_id = ?")
                params.append(node_id)
            where = f"WHERE {' AND '.join(clauses)} " if clauses else ""
            rows = conn.execute(
                f"SELECT * FROM ledger_outcomes {where}ORDER BY retired_at ASC, claim_id ASC",
                tuple(params),
            ).fetchall()
            return [_ledger_outcome_dict(row) for row in rows]

    def register_claim(
        self,
        *,
        fiber_id: str | None = None,
        node_id: str | None = None,
        claim_id: str | None = None,
        expected_outcome: str = "done",
        p_success: float = 0.5,
        predicted_active_seconds: float | None = None,
        predicted_total_seconds: float | None = None,
        source: str = "cli",
        project: str | None = None,
        role: str | None = None,
        host: str | None = None,
        detail: Mapping[str, object] | None = None,
        now: str | None = None,
    ) -> dict[str, object]:
        """Register a calibration claim in ``ledger_claims`` for a fiber or org node."""
        if fiber_id is None and node_id is None:
            raise PortulaError("claim: specify at least one of fiber_id or node_id")
        norm_expected = normalize_expected_outcome(expected_outcome)
        norm_p = normalize_p_success(p_success)
        norm_pred_active = (
            normalize_predicted_seconds(predicted_active_seconds, field="predicted_active_seconds")
            if predicted_active_seconds is not None
            else None
        )
        norm_pred_total = (
            normalize_predicted_seconds(predicted_total_seconds, field="predicted_total_seconds")
            if predicted_total_seconds is not None
            else None
        )
        norm_source = normalize_identifier(source, field="source", max_len=64)
        norm_node_id = normalize_node_id(node_id) if node_id is not None else None
        norm_project = normalize_project(project) if project is not None else None
        norm_role = normalize_role(role) if role is not None else None
        norm_host = normalize_host(host) if host is not None else None
        eff_claim_id = (
            normalize_identifier(claim_id, field="claim_id", max_len=128)
            if claim_id is not None
            else f"clm-{hashlib.sha256(os.urandom(16)).hexdigest()[:12]}"
        )
        timestamp = utc_now(now)
        raw_detail = dict(detail) if detail is not None else None
        if raw_detail is not None:
            json.dumps(raw_detail)

        with self.write_transaction() as conn:
            eff_fiber_id = fiber_id
            row = None
            if norm_node_id is not None:
                row = conn.execute(
                    "SELECT * FROM org_nodes WHERE node_id = ?",
                    (norm_node_id,),
                ).fetchone()
                if row is None:
                    raise PortulaError(f"claim: unknown org node {norm_node_id!r}")
                if eff_fiber_id is None:
                    if row["fiber_id"] is None:
                        raise PortulaError(f"claim: org node {norm_node_id!r} has no fiber_id")
                    eff_fiber_id = str(row["fiber_id"])
            elif eff_fiber_id is not None:
                row = conn.execute(
                    "SELECT * FROM org_nodes WHERE fiber_id = ? LIMIT 1",
                    (eff_fiber_id,),
                ).fetchone()
                if row is not None and norm_node_id is None:
                    norm_node_id = str(row["node_id"])

            assert eff_fiber_id is not None
            if row is not None:
                if norm_project is None and row["project"] is not None:
                    norm_project = str(row["project"])
                if norm_role is None and row["role"] is not None:
                    norm_role = str(row["role"])
                if norm_host is None and row["host"] is not None:
                    norm_host = str(row["host"])
                if (
                    row["source"] == "baton"
                    and row["baton"] is not None
                    and (raw_detail is None or "baton_generation" not in raw_detail)
                ):
                    baton_row = conn.execute(
                        "SELECT generation, status FROM coordinator_baton WHERE name = ?",
                        (str(row["baton"]),),
                    ).fetchone()
                    if baton_row is not None and baton_row["status"] != "released":
                        if raw_detail is None:
                            raw_detail = {}
                        raw_detail["baton_generation"] = int(baton_row["generation"])

            detail_json = json.dumps(raw_detail, sort_keys=True) if raw_detail is not None else None

            conn.execute(
                """
                INSERT INTO ledger_claims (
                    claim_id, fiber_id, node_id, project, role, host,
                    expected_outcome, p_success, predicted_active_seconds,
                    predicted_total_seconds, source, detail_json, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    eff_claim_id,
                    eff_fiber_id,
                    norm_node_id,
                    norm_project,
                    norm_role,
                    norm_host,
                    norm_expected,
                    norm_p,
                    norm_pred_active,
                    norm_pred_total,
                    norm_source,
                    detail_json,
                    timestamp,
                ),
            )
            inserted = conn.execute(
                "SELECT * FROM ledger_claims WHERE claim_id = ?",
                (eff_claim_id,),
            ).fetchone()
            assert inserted is not None
            return _ledger_claim_dict(inserted)

    def record_hook_lock_timeout(
        self,
        *,
        host: str | None = None,
        session_id: str | None = None,
        agent_id: str | None = None,
        raw_agent_type: str | None = None,
        node_id: str | None = None,
        baton: str | None = None,
        pid: int | None = None,
        ppid: int | None = None,
        launch_origin: str | None = None,
        trigger: str = "hook.lock_timeout",
        detail: Mapping[str, object] | None = None,
        now: str | None = None,
    ) -> dict[str, object]:
        """Record a ``missed_hook_lock_timeout`` ledger anomaly without losing caller provenance."""
        norm_host = normalize_host(host) if host is not None else None
        norm_sid = (
            normalize_identifier(session_id, field="session_id", max_len=256)
            if session_id is not None
            else None
        )
        norm_agent_id = (
            normalize_identifier(agent_id, field="agent_id", max_len=256)
            if agent_id is not None
            else None
        )
        norm_node_id = normalize_node_id(node_id) if node_id is not None else None
        norm_baton = normalize_baton_name(baton) if baton is not None else None
        norm_pid = normalize_pid(pid, field="pid") if pid is not None else None
        norm_ppid = normalize_pid(ppid, field="ppid") if ppid is not None else None
        norm_trigger = normalize_identifier(trigger, field="trigger", max_len=128)
        timestamp = utc_now(now)

        with self.write_transaction() as conn:
            fiber_id: str | None = None
            fiber_kind = "delegated"
            existing_role: str | None = None
            existing_status: str | None = None
            existing_parent: str | None = None
            if norm_node_id is not None:
                existing = conn.execute(
                    "SELECT * FROM org_nodes WHERE node_id = ?",
                    (norm_node_id,),
                ).fetchone()
                if existing is not None:
                    fiber_id = str(existing["fiber_id"]) if existing["fiber_id"] is not None else None
                    if existing["fiber_kind"] in FIBER_KINDS:
                        fiber_kind = str(existing["fiber_kind"])
                    existing_role = str(existing["role"])
                    existing_status = str(existing["status"])
                    existing_parent = (
                        str(existing["parent_node_id"])
                        if existing["parent_node_id"] is not None
                        else None
                    )
            if fiber_id is None:
                fiber_id = _allocate_fiber_id_in_tx(conn)
            grade = grade_transition(
                event_type="fiber.reconcile",
                fiber_kind=fiber_kind,
                source="hook",
                hook_lock_timeout=True,
            )
            seq = _append_ledger_event_in_tx(
                conn,
                recorded_at=timestamp,
                baton=norm_baton,
                baton_generation=None,
                fiber_id=fiber_id,
                node_id=norm_node_id,
                fiber_kind=fiber_kind,
                event_type="fiber.reconcile",
                trigger=norm_trigger,
                source="hook",
                conformance=grade.conformance,
                residual_kind=grade.residual_kind,
                anomaly_code=grade.anomaly_code,
                from_status=existing_status,
                to_status=existing_status,
                from_role=existing_role,
                to_role=existing_role,
                from_parent_node_id=existing_parent,
                to_parent_node_id=existing_parent,
                host=norm_host,
                session_id=norm_sid,
                agent_id=norm_agent_id,
                raw_agent_type=raw_agent_type,
                pid=norm_pid,
                ppid=norm_ppid,
                launch_origin=launch_origin,
                detail=detail,
            )
            row = conn.execute(
                "SELECT * FROM ledger_events WHERE seq = ?",
                (seq,),
            ).fetchone()
            assert row is not None
            return _ledger_event_dict(row)

    def status(self) -> dict[str, object]:
        """Return the ``portula-status-v1`` summary of sessions, batons, handoffs, and org nodes."""
        snap = self.snapshot()
        return {
            "format": "portula-status-v1",
            "capture_root": str(self.roots.capture_root),
            "state_root": str(self.roots.state_root),
            "active_sessions": [s for s in snap.sessions if s["status"] == "active"],
            "historical_sessions": [s for s in snap.sessions if s["status"] != "active"],
            "coordinator_batons": list(snap.coordinator_batons),
            "handoffs": list(snap.handoffs),
            "damaged_batons": list(snap.damaged_batons),
            "org_nodes": list(snap.org_nodes),
        }


__all__ = [
    "BatonSnapshot",
    "BatonStore",
    "DamagedBatonError",
    "read_snapshot_from_conn",
]
