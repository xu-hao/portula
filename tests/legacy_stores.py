"""Stores as portula 0.1.0 and 0.2.0, and the unreleased version after 0.2.0, wrote them."""

from collections.abc import Iterable, Mapping
import json
import os
from pathlib import Path
import sqlite3

# The schemas are copied from those versions, CHECK constraints included.
V010 = """
CREATE TABLE IF NOT EXISTS sessions (
    host TEXT NOT NULL CHECK (host IN ('codex', 'claude', 'agy')),
    session_id TEXT NOT NULL,
    role TEXT NOT NULL CHECK (role IN ('workstream-coordinator', 'epic-coordinator', 'leaf-worker', 'reviewer')),
    status TEXT NOT NULL CHECK (status IN ('active', 'released')),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    baton_released_at TEXT,
    PRIMARY KEY (host, session_id)
);

CREATE TABLE IF NOT EXISTS coordinator_baton (
    workstream TEXT PRIMARY KEY DEFAULT 'default',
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
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS coordinator_handoffs (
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

CREATE INDEX IF NOT EXISTS idx_coordinator_handoffs_workstream
    ON coordinator_handoffs (workstream, generation);
"""

V020 = """
CREATE TABLE IF NOT EXISTS sessions (
    host TEXT NOT NULL CHECK (host IN ('codex', 'claude', 'agy')),
    session_id TEXT NOT NULL,
    role TEXT NOT NULL CHECK (role IN ('workstream-coordinator', 'epic-coordinator', 'leaf-worker', 'reviewer')),
    status TEXT NOT NULL CHECK (status IN ('active', 'released')),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    baton_released_at TEXT,
    PRIMARY KEY (host, session_id)
);

CREATE TABLE IF NOT EXISTS coordinator_baton (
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

CREATE TABLE IF NOT EXISTS coordinator_handoffs (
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

CREATE INDEX IF NOT EXISTS idx_coordinator_handoffs_workstream
    ON coordinator_handoffs (workstream, generation);
"""

# After 0.2.0: child batons and the org chart, still named by workstream.
UNRELEASED = """
CREATE TABLE IF NOT EXISTS sessions (
    host TEXT NOT NULL CHECK (host IN ('codex', 'claude', 'agy')),
    session_id TEXT NOT NULL,
    role TEXT NOT NULL CHECK (role IN (
        'portfolio-coordinator', 'project-coordinator', 'workstream-coordinator',
        'epic-coordinator', 'leaf-worker', 'reviewer'
    )),
    status TEXT NOT NULL CHECK (status IN ('active', 'released')),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    baton_released_at TEXT,
    PRIMARY KEY (host, session_id)
);

CREATE TABLE IF NOT EXISTS coordinator_baton (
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
    start_repository TEXT,
    parent_workstream TEXT
);

CREATE TABLE IF NOT EXISTS coordinator_handoffs (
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

CREATE INDEX IF NOT EXISTS idx_coordinator_handoffs_workstream
    ON coordinator_handoffs (workstream, generation);

CREATE TABLE IF NOT EXISTS org_nodes (
    node_id TEXT PRIMARY KEY,
    parent_node_id TEXT,
    workstream TEXT,
    role TEXT NOT NULL CHECK (role IN (
        'portfolio-coordinator', 'project-coordinator', 'workstream-coordinator',
        'epic-coordinator', 'leaf-worker', 'reviewer'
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

CREATE INDEX IF NOT EXISTS idx_org_nodes_workstream
    ON org_nodes (workstream);

CREATE INDEX IF NOT EXISTS idx_org_nodes_parent
    ON org_nodes (parent_node_id);
"""

SCHEMAS = {"0.1.0": V010, "0.2.0": V020, "unreleased": UNRELEASED}
# The tables in which this release stores the same rows, and the names it gave their columns.
_OLD_COLUMNS = {
    "sessions": {},
    "coordinator_baton": {"name": "workstream", "parent_name": "parent_workstream"},
    "coordinator_handoffs": {"name": "workstream"},
    "org_nodes": {"baton": "workstream"},
}


def write_store(state_root: Path, version: str, rows: Mapping[str, Iterable[Mapping[str, object]]]) -> Path:
    """Create *state_root* as *version* did, holding *rows* by table name; return its database."""
    # Inherit the private test DACL on Windows. Python 3.13's mkdir(0o700)
    # grants Administrators access, which the Windows store refuses.
    state_root.mkdir(parents=True, mode=0o777 if os.name == "nt" else 0o700, exist_ok=True)
    marker = (
        {"format": "portula-store-v1", "project": "a" * 32} if version == "0.1.0"
        else {"format": "portula-store-v2"}
    )
    (state_root / "store.json").write_text(json.dumps(marker) + "\n", encoding="utf-8")
    (state_root / "store.json").chmod(0o600)
    database = state_root / "portula.sqlite3"
    os.close(os.open(database, os.O_RDWR | os.O_CREAT, 0o600))
    conn = sqlite3.connect(database)
    try:
        conn.execute("PRAGMA journal_mode = WAL")
        conn.executescript(SCHEMAS[version])
        for table, records in rows.items():
            for record in records:
                conn.execute(
                    f"INSERT INTO {table} ({', '.join(record)}) VALUES ({', '.join('?' * len(record))})",
                    tuple(record.values()),
                )
        conn.commit()
    finally:
        conn.close()
    return database


def downgrade(database: Path, version: str) -> None:
    """Rewrite a store of this release as *version* would have written the same history."""
    conn = sqlite3.connect(database)
    conn.row_factory = sqlite3.Row
    try:
        found = {t: [dict(r) for r in conn.execute(f"SELECT * FROM {t}")] for t in _OLD_COLUMNS}
        for table in _OLD_COLUMNS:
            conn.execute(f"DROP TABLE {table}")
        conn.executescript(SCHEMAS[version])
        for table, names in _OLD_COLUMNS.items():
            columns = {str(r["name"]) for r in conn.execute(f"PRAGMA table_info({table})")}
            for row in found[table] if columns else ():
                if table == "sessions" and row["baton_holder"]:
                    row["role"] = "workstream-coordinator"
                if table == "org_nodes":
                    if row["source"] == "baton":
                        row["role"] = "workstream-coordinator"
                    for key in ("node_id", "parent_node_id"):
                        if row[key] is not None and row[key].startswith("baton:"):
                            row[key] = "ws:" + row[key].removeprefix("baton:")
                old = {names.get(c, c): v for c, v in row.items() if names.get(c, c) in columns}
                conn.execute(
                    f"INSERT INTO {table} ({', '.join(old)}) VALUES ({', '.join('?' * len(old))})",
                    tuple(old.values()),
                )
        conn.commit()
    finally:
        conn.close()
