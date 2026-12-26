"""Durable SQLite baton store (``<state_root>/portula.sqlite3``)."""

from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
import os
from pathlib import Path
import shlex
import shutil
import sqlite3
import tempfile

from .files import refuse_symlink
from .state import StateRoots, claim, read_locked, store_locked
from .validation import (
    BATON_STATUSES,
    HOSTS,
    ORG_NODE_SOURCES,
    ORG_NODE_STATUSES,
    ROLES,
    PortulaError,
    later_timestamp,
    normalize_generation,
    normalize_handoff_trigger,
    normalize_host,
    normalize_host_session_id,
    normalize_identifier,
    normalize_label,
    normalize_launch_mode,
    normalize_node_id,
    normalize_org_source,
    normalize_org_status,
    normalize_pid,
    normalize_prompt,
    normalize_reason,
    normalize_role,
    normalize_workstream,
    utc_now,
)

_SCHEMA_SQL = """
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


class DamagedBatonError(PortulaError):
    """One workstream's record cannot be used; the others still can."""


@dataclass(frozen=True)
class BatonSnapshot:
    """In-memory snapshot of the session, baton, handoff, and org-hierarchy rows."""

    sessions: list[dict[str, object]]
    coordinator_batons: list[dict[str, object]] = field(default_factory=list)
    handoffs: list[dict[str, object]] = field(default_factory=list)
    damaged_workstreams: list[dict[str, str]] = field(default_factory=list)
    org_nodes: list[dict[str, object]] = field(default_factory=list)

    def session(self, host: str, session_id: str) -> dict[str, object] | None:
        for row in self.sessions:
            if row["host"] == host and row["session_id"] == session_id:
                return row
        return None


def _migrate_session_columns(conn: sqlite3.Connection) -> None:
    """Add ``sessions.baton_released_at`` to a database that an older release created.

    Only a baton leaving a coordinator session ever released its row, so an already released
    coordinator row was left by its baton, and its last update is when.
    """
    present = {str(row["name"]) for row in conn.execute("PRAGMA table_info(sessions)")}
    if "baton_released_at" in present:
        return
    conn.execute("ALTER TABLE sessions ADD COLUMN baton_released_at TEXT")
    conn.execute(
        """
        UPDATE sessions SET baton_released_at = updated_at
        WHERE role = 'workstream-coordinator' AND status = 'released'
        """
    )


def _migrate_session_roles(conn: sqlite3.Connection) -> None:
    """Rebuild ``sessions`` in place if an older SQLite ``CHECK`` lacks multi-layer roles."""
    master = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'sessions'"
    ).fetchone()
    if master is None:
        return
    raw_sql = str(master["sql"] or "")
    if "'portfolio-coordinator'" in raw_sql:
        return
    conn.execute(
        """
        CREATE TABLE sessions_v3_new (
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
        )
        """
    )
    conn.execute(
        """
        INSERT INTO sessions_v3_new (
            host, session_id, role, status, created_at, updated_at, baton_released_at
        )
        SELECT host, session_id, role, status, created_at, updated_at, baton_released_at
        FROM sessions
        """
    )
    conn.execute("DROP TABLE sessions")
    conn.execute("ALTER TABLE sessions_v3_new RENAME TO sessions")


def _migrate_baton_columns(conn: sqlite3.Connection) -> None:
    """Add newer nullable columns to databases created by 0.1.0 or 0.2.0."""
    present = {str(row["name"]) for row in conn.execute("PRAGMA table_info(coordinator_baton)")}
    for column in ("start_dir", "start_repository", "parent_workstream"):
        if column not in present:
            conn.execute(f"ALTER TABLE coordinator_baton ADD COLUMN {column} TEXT")


def _check_workstream_parent_cycle_in_tx(
    conn: sqlite3.Connection,
    *,
    workstream: str,
    parent_workstream: str | None,
) -> None:
    """Refuse self-parenting or cycles across ``coordinator_baton.parent_workstream`` chains."""
    if parent_workstream is None:
        return
    if parent_workstream == workstream:
        raise PortulaError(f"coord: workstream {workstream!r} cannot be its own parent")
    seen = {workstream}
    cursor: str | None = parent_workstream
    while cursor is not None:
        if cursor in seen:
            raise PortulaError(
                f"coord: --parent {parent_workstream!r} would create a workstream parent cycle "
                f"involving {workstream!r}"
            )
        seen.add(cursor)
        row = conn.execute(
            "SELECT parent_workstream FROM coordinator_baton WHERE workstream = ?",
            (cursor,),
        ).fetchone()
        cursor = (
            str(row["parent_workstream"])
            if row is not None and row["parent_workstream"] is not None
            else None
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


def _sync_baton_org_node_in_tx(
    conn: sqlite3.Connection,
    baton: Mapping[str, object],
    *,
    timestamp: str,
    overwrite_parent: bool = False,
) -> None:
    """Synchronize the ``ws:<workstream>`` row in ``org_nodes`` with *baton*."""
    workstream = str(baton["workstream"])
    node_id = f"ws:{workstream}"
    parent_ws = baton.get("parent_workstream")
    default_parent = f"ws:{parent_ws}" if parent_ws is not None else None
    is_released = baton["status"] == "released"
    node_status = "released" if is_released else "active"

    existing = conn.execute(
        "SELECT parent_node_id, label, finished_at FROM org_nodes WHERE node_id = ?",
        (node_id,),
    ).fetchone()
    if existing is None:
        parent_node_id = default_parent
        _check_org_parent_cycle_in_tx(conn, node_id=node_id, parent_node_id=parent_node_id)
        conn.execute(
            """
            INSERT INTO org_nodes (
                node_id, parent_node_id, workstream, role, host, session_id,
                agent_id, pid, label, status, source, created_at, updated_at, finished_at
            ) VALUES (?, ?, ?, 'workstream-coordinator', ?, ?, NULL, NULL, NULL, ?, 'baton', ?, ?, ?)
            """,
            (
                node_id,
                parent_node_id,
                workstream,
                baton["host"],
                baton["session_id"],
                node_status,
                str(baton["created_at"]),
                timestamp,
                timestamp if is_released else None,
            ),
        )
        return

    parent_node_id = default_parent if overwrite_parent else existing["parent_node_id"]
    _check_org_parent_cycle_in_tx(conn, node_id=node_id, parent_node_id=parent_node_id)
    next_label = None if overwrite_parent else existing["label"]
    next_finished = timestamp if is_released else None
    conn.execute(
        """
        UPDATE org_nodes
        SET parent_node_id = ?,
            workstream = ?,
            role = 'workstream-coordinator',
            host = ?,
            session_id = ?,
            label = ?,
            status = ?,
            source = 'baton',
            updated_at = later_timestamp(updated_at, ?),
            finished_at = ?
        WHERE node_id = ?
        """,
        (
            parent_node_id,
            workstream,
            baton["host"],
            baton["session_id"],
            next_label,
            node_status,
            timestamp,
            next_finished,
            node_id,
        ),
    )


def _backfill_baton_org_nodes(conn: sqlite3.Connection) -> None:
    """Populate missing ``ws:<workstream>`` rows on first write to an upgraded 0.1.0/0.2.0 store."""
    for row in conn.execute("SELECT * FROM coordinator_baton ORDER BY workstream ASC").fetchall():
        try:
            baton = _baton_dict(row)
        except PortulaError:
            continue
        node_id = f"ws:{baton['workstream']}"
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
            )


def _baton_left_session_in_tx(conn: sqlite3.Connection, *, host: str, session_id: str) -> bool:
    """Whether a baton left this coordinator session and it holds no open baton now.

    Handing the baton on, releasing it, and overriding it each mark the outgoing session row
    (``baton_released_at``), so coordinators that later reuse the workstream cannot erase the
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


class ConversationOfOtherWorkstream(PortulaError):
    """A conversation that an open baton of another workstream holds, or holds in its history."""

    def __init__(self, *, holder: str, session_id: str) -> None:
        self.holder = holder
        self.session_id = session_id
        super().__init__(
            f"handoff: conversation {session_id} belongs to workstream {holder!r}; choose another "
            "conversation with --resume-session-id, or leave the option out to start a new one"
        )


def _other_workstream_holding_in_tx(
    conn: sqlite3.Connection, *, workstream: str, host: str, session_id: str
) -> str | None:
    """The other workstream that holds this conversation now, or None.

    An open baton of another workstream holds its conversation, and its handoff log keeps the
    conversations it held in earlier generations. Both count only while that workstream is open:
    once it is released, its conversations are free to adopt again.
    """
    row = conn.execute(
        """
        SELECT b.workstream FROM coordinator_baton AS b
        WHERE b.workstream != ? AND b.status != 'released'
          AND (
            (b.host = ? AND b.session_id = ?)
            OR EXISTS (
                SELECT 1 FROM coordinator_handoffs AS h
                WHERE h.workstream = b.workstream
                  AND ((h.from_host = ? AND h.from_session_id = ?) OR (h.to_host = ? AND h.to_session_id = ?))
            )
          )
        LIMIT 1
        """,
        (workstream, host, session_id, host, session_id, host, session_id),
    ).fetchone()
    return str(row["workstream"]) if row is not None else None


def _refuse_conversation_of_other_workstream_in_tx(
    conn: sqlite3.Connection, *, workstream: str, host: str, session_id: str
) -> None:
    holder = _other_workstream_holding_in_tx(conn, workstream=workstream, host=host, session_id=session_id)
    if holder is not None:
        raise ConversationOfOtherWorkstream(holder=holder, session_id=session_id)


def _check_db_symlinks(db_path: Path) -> None:
    for suffix in ("", "-wal", "-shm", "-journal"):
        refuse_symlink(db_path.parent / f"{db_path.name}{suffix}", label="store")


def _session_dict(row: sqlite3.Row) -> dict[str, object]:
    return {
        "host": row["host"],
        "session_id": row["session_id"],
        "role": row["role"],
        "status": row["status"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def _is_valid_parent_workstream(workstream: object, parent: object) -> bool:
    if parent is None:
        return True
    if not isinstance(parent, str) or parent == workstream:
        return False
    try:
        return normalize_workstream(parent) == parent
    except PortulaError:
        return False


def _baton_dict(row: sqlite3.Row) -> dict[str, object]:
    """Return the baton in *row*, or raise ``DamagedBatonError`` naming the workstream."""
    columns = row.keys()
    start_dir = row["start_dir"] if "start_dir" in columns else None
    parent_ws = row["parent_workstream"] if "parent_workstream" in columns else None
    for name, value, valid in (
        ("generation", row["generation"], type(row["generation"]) is int and row["generation"] >= 1),
        ("host", row["host"], row["host"] in HOSTS),
        ("status", row["status"], row["status"] in BATON_STATUSES),
        ("start_dir", start_dir, start_dir is None or os.path.isabs(str(start_dir))),
        ("parent_workstream", parent_ws, _is_valid_parent_workstream(row["workstream"], parent_ws)),
    ):
        if not valid:
            name_argument = shlex.quote(str(row["workstream"]))
            raise DamagedBatonError(
                f"store: the record of workstream {row['workstream']!r} is damaged ({name}={value!r}); "
                f"replace it by running `portula coord --workstream {name_argument} --force-new` in "
                "the folder it should use from now on"
            )
    return {
        "workstream": row["workstream"],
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
        "parent_workstream": parent_ws,
    }


def _fetch_baton(conn: sqlite3.Connection, workstream: str) -> dict[str, object] | None:
    row = conn.execute(
        "SELECT * FROM coordinator_baton WHERE workstream = ?", (workstream,)
    ).fetchone()
    return _baton_dict(row) if row is not None else None


def _decode_text(raw: bytes) -> str:
    """Decode text without failing the whole query on one damaged value."""
    return raw.decode("utf-8", errors="replace")


def _handoff_dict(row: sqlite3.Row) -> dict[str, object]:
    return {
        "handoff_id": int(row["handoff_id"]),
        "workstream": row["workstream"],
        "generation": row["generation"],
        "from_host": row["from_host"],
        "from_session_id": row["from_session_id"],
        "to_host": row["to_host"],
        "to_session_id": row["to_session_id"],
        "trigger": row["trigger"],
        "reason": row["reason"],
        "created_at": row["created_at"],
    }


def _org_node_dict(row: sqlite3.Row) -> dict[str, object]:
    raw_pid = row["pid"]
    pid = int(raw_pid) if type(raw_pid) is int and raw_pid >= 1 else None
    return {
        "node_id": row["node_id"],
        "parent_node_id": row["parent_node_id"],
        "workstream": row["workstream"],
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
    }


def _virtual_baton_org_node(baton: Mapping[str, object]) -> dict[str, object]:
    """Synthesize a ``ws:<workstream>`` org node view when reading a pre-migration database."""
    is_released = baton["status"] == "released"
    parent_ws = baton.get("parent_workstream")
    return {
        "node_id": f"ws:{baton['workstream']}",
        "parent_node_id": f"ws:{parent_ws}" if parent_ws is not None else None,
        "workstream": baton["workstream"],
        "role": "workstream-coordinator",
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
    }


def read_snapshot_from_conn(conn: sqlite3.Connection | None) -> BatonSnapshot:
    """Load all sessions, coordinator batons, handoff-log rows, and org nodes from *conn*."""
    if conn is None:
        return BatonSnapshot(sessions=[], coordinator_batons=[], handoffs=[], org_nodes=[])
    # A whole second sorts before its fractional part once the common UTC suffix is removed.
    sessions = [
        _session_dict(row)
        for row in conn.execute(
            "SELECT * FROM sessions ORDER BY rtrim(created_at, 'Z'), host, session_id"
        ).fetchall()
    ]
    batons: list[dict[str, object]] = []
    damaged: list[dict[str, str]] = []
    for row in conn.execute("SELECT * FROM coordinator_baton ORDER BY workstream ASC").fetchall():
        try:
            batons.append(_baton_dict(row))
        except PortulaError as exc:
            damaged.append({"workstream": str(row["workstream"]), "error": str(exc)})
    handoffs = [
        _handoff_dict(row)
        for row in conn.execute("SELECT * FROM coordinator_handoffs ORDER BY handoff_id ASC").fetchall()
    ]
    has_org_table = (
        conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'org_nodes'"
        ).fetchone()
        is not None
    )
    org_nodes: list[dict[str, object]] = []
    if has_org_table:
        for row in conn.execute(
            "SELECT * FROM org_nodes ORDER BY rtrim(created_at, 'Z'), node_id ASC"
        ).fetchall():
            if (
                row["role"] in ROLES
                and row["status"] in ORG_NODE_STATUSES
                and row["source"] in ORG_NODE_SOURCES
                and (row["host"] is None or row["host"] in HOSTS)
            ):
                org_nodes.append(_org_node_dict(row))
    seen_node_ids = {str(n["node_id"]) for n in org_nodes}
    for baton in batons:
        ws_node_id = f"ws:{baton['workstream']}"
        if ws_node_id not in seen_node_ids:
            org_nodes.append(_virtual_baton_org_node(baton))
            seen_node_ids.add(ws_node_id)
    org_nodes.sort(key=lambda n: (str(n["created_at"]).rstrip("Z"), str(n["node_id"])))
    return BatonSnapshot(
        sessions=sessions,
        coordinator_batons=batons,
        handoffs=handoffs,
        damaged_workstreams=damaged,
        org_nodes=org_nodes,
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

    def __init__(self, roots: StateRoots, *, untouched: bool = False) -> None:
        self.roots = roots
        self._untouched = untouched

    @property
    def db_path(self) -> Path:
        return self.roots.database_path

    @contextmanager
    def _connect_readonly(self) -> Iterator[sqlite3.Connection | None]:
        def has_database() -> bool:
            _check_db_symlinks(self.db_path)
            if not self.db_path.exists():
                return False
            if not self.db_path.is_file():
                raise PortulaError(f"store: expected a regular database file at {self.db_path}")
            return True

        with read_locked(self.roots, has_database) as database_exists:
            if not database_exists:
                yield None
                return
            if self._untouched:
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
                os.close(os.open(self.db_path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600))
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
                for statement in _SCHEMA_SQL.strip().split(";"):
                    if statement.strip():
                        conn.execute(statement)
                _migrate_session_columns(conn)
                _migrate_session_roles(conn)
                _migrate_baton_columns(conn)
                _backfill_baton_org_nodes(conn)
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

    def register_session(
        self,
        *,
        host: str,
        session_id: str,
        role: str,
        unless_baton_superseded: bool = False,
        workstream: str | None = None,
        now: str | None = None,
    ) -> dict[str, object] | None:
        """Record a host session with *role* as active, keeping its first ``created_at``.

        With *unless_baton_superseded*, an existing coordinator row that a baton has left, and
        that holds no open baton, is returned unchanged. With *workstream*, a conversation that
        another workstream keeps raises ConversationOfOtherWorkstream and records nothing. The checks share the
        write transaction, so a concurrent handoff cannot slip between them and the update.
        """
        norm_host = normalize_host(host)
        norm_sid = normalize_identifier(session_id, field="session_id")
        norm_role = normalize_role(role)
        timestamp = utc_now(now)

        with self.write_transaction() as conn:
            if workstream is not None:
                _refuse_conversation_of_other_workstream_in_tx(
                    conn, workstream=normalize_workstream(workstream), host=norm_host, session_id=norm_sid
                )
            if unless_baton_superseded:
                current = conn.execute(
                    "SELECT * FROM sessions WHERE host = ? AND session_id = ?",
                    (norm_host, norm_sid),
                ).fetchone()
                if current is not None and _baton_left_session_in_tx(
                    conn, host=norm_host, session_id=norm_sid
                ):
                    return _session_dict(current)
            conn.execute(
                """
                INSERT INTO sessions (host, session_id, role, status, created_at, updated_at)
                VALUES (?, ?, ?, 'active', ?, ?)
                ON CONFLICT(host, session_id) DO UPDATE SET
                    role = excluded.role,
                    status = 'active',
                    updated_at = excluded.updated_at
                """,
                (norm_host, norm_sid, norm_role, timestamp, timestamp),
            )
            row = conn.execute(
                "SELECT * FROM sessions WHERE host = ? AND session_id = ?",
                (norm_host, norm_sid),
            ).fetchone()
            assert row is not None
            return _session_dict(row)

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
            return _session_dict(row) if row is not None else None

    def get_baton(self, workstream: str) -> dict[str, object] | None:
        """Fetch the single coordinator baton for *workstream*, or ``None`` if absent."""
        norm_ws = normalize_workstream(workstream)
        with self._connect_readonly() as conn:
            return _fetch_baton(conn, norm_ws) if conn is not None else None

    def list_batons(self) -> list[dict[str, object]]:
        """List all coordinator batons sorted by workstream."""
        return list(self.snapshot().coordinator_batons)

    def list_handoffs(self, workstream: str | None = None) -> list[dict[str, object]]:
        """Read the append-only coordinator handoff log."""
        norm_ws = normalize_workstream(workstream) if workstream is not None else None
        with self._connect_readonly() as conn:
            if conn is None:
                return []
            if norm_ws is not None:
                rows = conn.execute(
                    "SELECT * FROM coordinator_handoffs WHERE workstream = ? ORDER BY handoff_id ASC",
                    (norm_ws,),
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
        workstream: str,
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
                f"{action}: generation conflict for workstream {workstream!r}: "
                f"expected {expected_generation}, found {existing['generation']} "
                f"(held by {existing['host']})"
            )
        if caller_role is not None and caller_role != "workstream-coordinator":
            raise PortulaError(
                f"{action}: caller role {caller_role!r} cannot transfer or release "
                f"coordinator baton for workstream {workstream!r}"
            )
        if caller_host is not None and caller_host != existing["host"]:
            raise PortulaError(
                f"{action}: caller host {caller_host!r} does not hold the baton for "
                f"workstream {workstream!r} (held by {existing['host']!r})"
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
                f"the baton for workstream {workstream!r} "
                f"(held by {existing['host']}:{existing['session_id']})"
            )
        if caller_session_id is not None:
            same_host_row = conn.execute(
                "SELECT role FROM sessions WHERE host = ? AND session_id = ?",
                (existing["host"], caller_session_id),
            ).fetchone()
            if same_host_row is not None and same_host_row["role"] != "workstream-coordinator":
                raise PortulaError(
                    f"{action}: caller session {existing['host']}:{caller_session_id} has "
                    f"delegated role {same_host_row['role']!r} and cannot transfer or release "
                    f"coordinator baton for workstream {workstream!r}"
                )
            if same_host_row is None and caller_host is None:
                other_host_row = conn.execute(
                    "SELECT host, role FROM sessions WHERE session_id = ? LIMIT 1",
                    (caller_session_id,),
                ).fetchone()
                if other_host_row is not None:
                    raise PortulaError(
                        f"{action}: caller session {other_host_row['host']}:{caller_session_id} "
                        f"does not hold the baton for workstream {workstream!r} "
                        f"(held by {existing['host']!r})"
                    )
            if existing["session_id"] is None and not caller_managed:
                raise PortulaError(
                    f"{action}: caller session {existing['host']}:{caller_session_id} is not the "
                    f"coordinator that `portula coord` started for workstream {workstream!r}; run "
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
                continue  # an open baton, of any workstream, holds it: this release does not change its row
            conn.execute(
                """
                UPDATE sessions SET baton_released_at = ?
                WHERE host = ? AND session_id = ? AND role = 'workstream-coordinator'
                """,
                (timestamp, host, sid),
            )
            cur = conn.execute(
                """
                UPDATE sessions SET status = 'released', updated_at = later_timestamp(updated_at, ?)
                WHERE host = ? AND session_id = ? AND status = 'active'
                  AND role = 'workstream-coordinator'
                """,
                (timestamp, host, sid),
            )
            if cur.rowcount == 1:
                released.append(f"{host}:{sid}")
        return released

    def _discard_damaged_baton_in_tx(
        self, conn: sqlite3.Connection, *, workstream: str, timestamp: str
    ) -> int:
        """Delete a workstream's damaged record and return the last generation it can have had.

        Generations must not be reused: an earlier coordinator may still run with its own.
        """
        row = conn.execute(
            "SELECT * FROM coordinator_baton WHERE workstream = ?", (workstream,)
        ).fetchone()
        logged = conn.execute(
            "SELECT generation FROM coordinator_handoffs WHERE workstream = ?", (workstream,)
        ).fetchall()
        generations = [
            value
            for value in (row["generation"], *(entry["generation"] for entry in logged))
            if type(value) is int and 1 <= value < 2**62
        ]
        self._release_outgoing_sessions_in_tx(
            conn, host=row["host"], session_ids=(row["session_id"],), timestamp=timestamp
        )
        conn.execute("DELETE FROM coordinator_baton WHERE workstream = ?", (workstream,))
        conn.execute(
            "DELETE FROM org_nodes WHERE node_id = ? AND source = 'baton'",
            (f"ws:{workstream}",),
        )
        return max(generations, default=1)

    def start_baton(
        self,
        *,
        workstream: str,
        host: str,
        start_dir: Path,
        start_repository: Path | None = None,
        parent_workstream: str | None = None,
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
        """
        norm_ws = normalize_workstream(workstream)
        norm_parent = (
            normalize_workstream(parent_workstream, field="parent_workstream")
            if parent_workstream is not None
            else None
        )
        if norm_parent == norm_ws:
            raise PortulaError(f"coord: workstream {norm_ws!r} cannot be its own parent")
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
                existing = _fetch_baton(conn, norm_ws)
            except DamagedBatonError:
                if not force_new:
                    raise
                existing = None
                lost_generation = self._discard_damaged_baton_in_tx(
                    conn, workstream=norm_ws, timestamp=timestamp
                )
            if existing is not None and existing["status"] != "released" and not force_new:
                raise PortulaError(
                    f"coord: workstream {norm_ws!r} already has an active/pending baton on "
                    f"{existing['host']} (generation {existing['generation']}); "
                    "re-attach with `portula attach` or pass `--force-new` to override"
                )
            _check_workstream_parent_cycle_in_tx(
                conn, workstream=norm_ws, parent_workstream=norm_parent
            )

            if existing is None:
                new_gen = lost_generation + 1
                prev_host: str | None = None
                prev_sid: str | None = None
                last_handoff_at: str | None = None
                trigger = "attach-override" if lost_generation else "start"
                conn.execute(
                    """
                    INSERT INTO coordinator_baton (
                        workstream, generation, host, session_id, launch_mode,
                        status, pending_prompt, reason, previous_host, previous_session_id,
                        last_handoff_at, created_at, updated_at, start_dir, start_repository,
                        parent_workstream
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        norm_ws,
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
                    SET generation = ?, host = ?, session_id = ?,
                        launch_mode = ?, status = ?, pending_prompt = ?, reason = ?,
                        previous_host = ?, previous_session_id = ?, last_handoff_at = ?,
                        updated_at = ?, start_dir = ?, start_repository = ?,
                        parent_workstream = ?
                    WHERE workstream = ? AND generation = ?
                    """,
                    (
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
                        norm_ws,
                        old_gen,
                    ),
                )
                if cur.rowcount != 1:
                    raise PortulaError(
                        f"coord: concurrent baton modification detected for workstream {norm_ws!r}"
                    )
                if was_active:
                    self._release_outgoing_sessions_in_tx(
                        conn,
                        host=prev_host,
                        session_ids=(prev_sid,),
                        timestamp=timestamp,
                    )

            audit_cur = conn.execute(
                """
                INSERT INTO coordinator_handoffs (
                    workstream, generation, from_host, from_session_id,
                    to_host, to_session_id, trigger, reason, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    norm_ws,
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
            updated = _fetch_baton(conn, norm_ws)
            audit_row = conn.execute(
                "SELECT * FROM coordinator_handoffs WHERE handoff_id = ?",
                (audit_cur.lastrowid,),
            ).fetchone()
            assert updated is not None and audit_row is not None
            _sync_baton_org_node_in_tx(conn, updated, timestamp=timestamp, overwrite_parent=True)
            return updated, _handoff_dict(audit_row)

    def activate_baton(
        self,
        *,
        workstream: str,
        expected_generation: int,
        session_id: str | None = None,
        launch_mode: str | None = None,
        clear_pending_prompt: bool = True,
        now: str | None = None,
    ) -> dict[str, object]:
        """Atomically transition a baton to ``active`` (CAS on *expected_generation*)."""
        norm_ws = normalize_workstream(workstream)
        norm_gen = normalize_generation(expected_generation)
        norm_sid = (
            normalize_host_session_id(session_id, field="session_id")
            if session_id is not None
            else None
        )
        norm_mode = normalize_launch_mode(launch_mode) if launch_mode is not None else None
        timestamp = utc_now(now)

        with self.write_transaction() as conn:
            existing = _fetch_baton(conn, norm_ws)
            if existing is None or existing["status"] == "released":
                raise PortulaError(f"attach: no active or pending baton for workstream {norm_ws!r}")
            if int(existing["generation"]) != norm_gen:
                raise PortulaError(
                    f"attach: generation conflict for workstream {norm_ws!r}: "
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
                WHERE workstream = ? AND generation = ? AND status != 'released'
                """,
                (next_sid, next_mode, next_prompt, timestamp, norm_ws, norm_gen),
            )
            if cur.rowcount != 1:
                raise PortulaError(
                    f"attach: generation conflict for workstream {norm_ws!r} (expected {norm_gen})"
                )
            updated = _fetch_baton(conn, norm_ws)
            assert updated is not None
            _sync_baton_org_node_in_tx(conn, updated, timestamp=timestamp, overwrite_parent=False)
            return updated

    def adopt_coordinator_session(
        self,
        *,
        workstream: str,
        generation: int,
        host: str,
        session_id: str,
        now: str | None = None,
    ) -> dict[str, object] | None:
        """Record session_id as the baton's conversation, if the same generation and host still hold it.

        One write transaction. It applies only while the baton is open with generation and host;
        the conversation it held before is released, and session_id becomes the active coordinator
        session (also when an earlier conversation of the same coordinator comes back). The generation
        does not change. Returns the session row, or None when the baton moved on. A conversation that another
        workstream keeps raises ConversationOfOtherWorkstream and records nothing.
        """
        norm_ws = normalize_workstream(workstream)
        norm_host = normalize_host(host)
        norm_sid = normalize_identifier(session_id, field="session_id")
        norm_gen = normalize_generation(generation)
        timestamp = utc_now(now)

        with self.write_transaction() as conn:
            existing = _fetch_baton(conn, norm_ws)
            if (
                existing is None
                or existing["status"] == "released"
                or int(existing["generation"]) != norm_gen
                or existing["host"] != norm_host
            ):
                return None
            _refuse_conversation_of_other_workstream_in_tx(
                conn, workstream=norm_ws, host=norm_host, session_id=norm_sid
            )
            current = conn.execute(
                "SELECT role FROM sessions WHERE host = ? AND session_id = ?", (norm_host, norm_sid)
            ).fetchone()
            if current is not None and current["role"] != "workstream-coordinator":
                return None
            if existing["session_id"] != norm_sid:
                cur = conn.execute(
                    """
                    UPDATE coordinator_baton SET session_id = ?, updated_at = ?
                    WHERE workstream = ? AND generation = ? AND host = ? AND status != 'released'
                    """,
                    (norm_sid, timestamp, norm_ws, norm_gen, norm_host),
                )
                if cur.rowcount != 1:
                    return None
                self._release_outgoing_sessions_in_tx(
                    conn, host=norm_host, session_ids=(existing["session_id"],), timestamp=timestamp
                )
            conn.execute(
                """
                INSERT INTO sessions (host, session_id, role, status, created_at, updated_at)
                VALUES (?, ?, 'workstream-coordinator', 'active', ?, ?)
                ON CONFLICT(host, session_id) DO UPDATE SET
                    status = 'active',
                    updated_at = excluded.updated_at,
                    baton_released_at = NULL
                """,
                (norm_host, norm_sid, timestamp, timestamp),
            )
            row = conn.execute(
                "SELECT * FROM sessions WHERE host = ? AND session_id = ?", (norm_host, norm_sid)
            ).fetchone()
            updated_baton = _fetch_baton(conn, norm_ws)
            assert row is not None and updated_baton is not None
            _sync_baton_org_node_in_tx(
                conn, updated_baton, timestamp=timestamp, overwrite_parent=False
            )
            return _session_dict(row)

    def replace_baton_session(
        self,
        *,
        workstream: str,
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
        norm_ws = normalize_workstream(workstream)
        norm_gen = normalize_generation(expected_generation)
        norm_expected = normalize_identifier(expected_session_id, field="expected_session_id")
        norm_sid = normalize_host_session_id(session_id, field="session_id") if session_id is not None else None
        timestamp = utc_now(now)

        with self.write_transaction() as conn:
            existing = _fetch_baton(conn, norm_ws)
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
                WHERE workstream = ? AND generation = ? AND status != 'released' AND session_id = ?
                """,
                (norm_sid, timestamp, norm_ws, norm_gen, norm_expected),
            )
            if cur.rowcount != 1:
                return None
            self._release_outgoing_sessions_in_tx(
                conn, host=str(existing["host"]), session_ids=(norm_expected,), timestamp=timestamp
            )
            updated_baton = _fetch_baton(conn, norm_ws)
            assert updated_baton is not None
            _sync_baton_org_node_in_tx(
                conn, updated_baton, timestamp=timestamp, overwrite_parent=False
            )
            return updated_baton

    def check_resume_conversation(self, *, workstream: str, host: str, session_id: str) -> None:
        """Refuse a conversation that another workstream holds or held, before anything is launched or queued."""
        norm_ws = normalize_workstream(workstream)
        norm_host = normalize_host(host, field="to_host")
        norm_sid = normalize_host_session_id(session_id, field="--resume-session-id")
        with self.write_transaction() as conn:
            _refuse_conversation_of_other_workstream_in_tx(
                conn, workstream=norm_ws, host=norm_host, session_id=norm_sid
            )

    def handoff_baton(
        self,
        *,
        workstream: str,
        to_host: str,
        to_session_id: str | None = None,
        launch_mode: str = "tmux",
        pending_prompt: str | None = None,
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
        norm_ws = normalize_workstream(workstream)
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
        if norm_trigger not in ("manual", "low-credit"):
            raise PortulaError(
                f"trigger: handoff requires 'manual' or 'low-credit', got {trigger!r}"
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
            existing = _fetch_baton(conn, norm_ws)
            if existing is None or existing["status"] == "released":
                raise PortulaError(f"handoff: no active coordinator baton for workstream {norm_ws!r}")

            self._validate_baton_caller(
                conn,
                existing,
                workstream=norm_ws,
                action="handoff",
                expected_generation=norm_expected_gen,
                caller_host=norm_caller_host,
                caller_session_id=norm_caller_sid,
                caller_role=norm_caller_role,
                caller_managed=caller_managed,
                caller_launched=caller_launched,
            )
            if norm_to_sid is not None:
                _refuse_conversation_of_other_workstream_in_tx(
                    conn, workstream=norm_ws, host=norm_to_host, session_id=norm_to_sid
                )

            old_gen = int(existing["generation"])
            new_gen = old_gen + 1
            from_host = str(existing["host"])
            caller_is_free = norm_caller_sid is not None and _other_workstream_holding_in_tx(
                conn, workstream=norm_ws, host=from_host, session_id=norm_caller_sid
            ) is None
            from_sid = existing["session_id"] or (
                norm_caller_sid if norm_caller_host in (None, from_host) and caller_is_free else None
            )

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
                WHERE workstream = ? AND generation = ? AND status != 'released'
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
                    norm_ws,
                    old_gen,
                ),
            )
            if cur.rowcount != 1:
                raise PortulaError(
                    f"handoff: generation conflict for workstream {norm_ws!r} (expected {old_gen})"
                )

            audit_cur = conn.execute(
                """
                INSERT INTO coordinator_handoffs (
                    workstream, generation, from_host, from_session_id,
                    to_host, to_session_id, trigger, reason, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    norm_ws,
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

            updated = _fetch_baton(conn, norm_ws)
            audit_row = conn.execute(
                "SELECT * FROM coordinator_handoffs WHERE handoff_id = ?",
                (audit_cur.lastrowid,),
            ).fetchone()
            assert updated is not None and audit_row is not None
            _sync_baton_org_node_in_tx(conn, updated, timestamp=timestamp, overwrite_parent=False)
            return updated, _handoff_dict(audit_row), released_sessions

    def release_baton(
        self,
        *,
        workstream: str,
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
        norm_ws = normalize_workstream(workstream)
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
            existing = _fetch_baton(conn, norm_ws)
            if existing is None or existing["status"] == "released":
                raise PortulaError(f"handoff: no active coordinator baton for workstream {norm_ws!r}")

            self._validate_baton_caller(
                conn,
                existing,
                workstream=norm_ws,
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
                WHERE workstream = ? AND generation = ? AND status != 'released'
                """,
                (norm_reason, timestamp, norm_ws, old_gen),
            )
            if cur.rowcount != 1:
                raise PortulaError(
                    f"handoff: generation conflict for workstream {norm_ws!r} (expected {old_gen})"
                )

            released_sessions = self._release_outgoing_sessions_in_tx(
                conn,
                host=str(existing["host"]),
                session_ids=(existing["session_id"], norm_caller_sid),
                timestamp=timestamp,
            )

            updated = _fetch_baton(conn, norm_ws)
            assert updated is not None
            _sync_baton_org_node_in_tx(conn, updated, timestamp=timestamp, overwrite_parent=False)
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

    def upsert_org_node(
        self,
        *,
        node_id: str,
        role: str,
        source: str = "cli",
        parent_node_id: str | None = None,
        inherit_parent_workstream: bool = True,
        workstream: str | None = None,
        host: str | None = None,
        session_id: str | None = None,
        agent_id: str | None = None,
        pid: int | None = None,
        label: str | None = None,
        status: str = "active",
        keep_existing_role: bool = False,
        now: str | None = None,
    ) -> dict[str, object]:
        """Create or update an ``org_nodes`` row with cycle checking.

        With *keep_existing_role*, *role* applies only to a new row: a row already
        recorded keeps the role it has.
        """
        norm_id = normalize_node_id(node_id, field="node_id")
        norm_source = normalize_org_source(source)
        if norm_source != "baton" and norm_id.startswith("ws:"):
            raise PortulaError(
                f"org: node ID {norm_id!r} starts with 'ws:', which is reserved for workstream batons"
            )
        norm_role = normalize_role(role, allow_workstream=True)
        norm_parent = (
            normalize_node_id(parent_node_id, field="parent_node_id")
            if parent_node_id is not None
            else None
        )
        norm_ws = normalize_workstream(workstream) if workstream is not None else None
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
        norm_label = normalize_label(label) if label is not None else None
        norm_status = normalize_org_status(status)
        timestamp = utc_now(now)

        with self.write_transaction() as conn:
            existing = conn.execute(
                "SELECT * FROM org_nodes WHERE node_id = ?",
                (norm_id,),
            ).fetchone()
            if existing is not None and existing["source"] == "baton" and norm_source != "baton":
                raise PortulaError(
                    f"org: cannot overwrite workstream baton node {norm_id!r} via {norm_source!r}"
                )

            eff_parent = (
                norm_parent
                if (norm_source != "hook" or norm_parent is not None or existing is None)
                else existing["parent_node_id"]
            )
            _check_org_parent_cycle_in_tx(conn, node_id=norm_id, parent_node_id=eff_parent)

            eff_ws = norm_ws
            if eff_ws is None and inherit_parent_workstream and eff_parent is not None:
                prow = conn.execute(
                    "SELECT workstream FROM org_nodes WHERE node_id = ?",
                    (eff_parent,),
                ).fetchone()
                if prow is not None and prow["workstream"] is not None:
                    eff_ws = str(prow["workstream"])
                elif eff_parent.startswith("ws:"):
                    try:
                        eff_ws = normalize_workstream(eff_parent[3:])
                    except PortulaError:
                        eff_ws = None
            if eff_ws is None and existing is not None:
                eff_ws = existing["workstream"]

            if keep_existing_role and existing is not None:
                norm_role = str(existing["role"])

            is_terminal = norm_status in ("done", "failed", "released")
            finished_at = timestamp if is_terminal else None

            if existing is None:
                conn.execute(
                    """
                    INSERT INTO org_nodes (
                        node_id, parent_node_id, workstream, role, host, session_id,
                        agent_id, pid, label, status, source, created_at, updated_at, finished_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        norm_id,
                        eff_parent,
                        eff_ws,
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
                    ),
                )
            else:
                conn.execute(
                    """
                    UPDATE org_nodes
                    SET parent_node_id = ?,
                        workstream = ?,
                        role = ?,
                        host = COALESCE(?, host),
                        session_id = COALESCE(?, session_id),
                        agent_id = COALESCE(?, agent_id),
                        pid = COALESCE(?, pid),
                        label = COALESCE(?, label),
                        status = ?,
                        source = ?,
                        updated_at = later_timestamp(updated_at, ?),
                        finished_at = ?
                    WHERE node_id = ?
                    """,
                    (
                        eff_parent,
                        eff_ws,
                        norm_role,
                        norm_host,
                        norm_sid,
                        norm_agent_id,
                        norm_pid,
                        norm_label,
                        norm_status,
                        norm_source,
                        timestamp,
                        finished_at,
                        norm_id,
                    ),
                )
            row = conn.execute(
                "SELECT * FROM org_nodes WHERE node_id = ?",
                (norm_id,),
            ).fetchone()
            assert row is not None
            return _org_node_dict(row)

    def update_org_node(
        self,
        node_id: str,
        *,
        status: str | None = None,
        label: str | None = None,
        parent_node_id: str | None = None,
        clear_parent: bool = False,
        role: str | None = None,
        workstream: str | None = None,
        now: str | None = None,
    ) -> dict[str, object]:
        """Update attributes of an existing ``org_nodes`` row."""
        if clear_parent and parent_node_id is not None:
            raise PortulaError("org update: cannot combine --parent and --clear-parent")
        if (
            status is None
            and label is None
            and parent_node_id is None
            and not clear_parent
            and role is None
            and workstream is None
        ):
            raise PortulaError(
                "org update: specify at least one of --status, --label, --parent, "
                "--clear-parent, --role, or --workstream"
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
            normalize_role(role, allow_workstream=True, field="--role")
            if role is not None
            else None
        )
        norm_ws = (
            normalize_workstream(workstream, field="--workstream")
            if workstream is not None
            else None
        )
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
                        f"org update: status of workstream baton node {norm_id!r} is managed by "
                        "its baton; release it with `portula handoff --release`"
                    )
                if norm_role is not None and norm_role != "workstream-coordinator":
                    raise PortulaError(
                        f"org update: cannot change role of workstream baton node {norm_id!r}"
                    )
                if norm_ws is not None and norm_ws != existing["workstream"]:
                    raise PortulaError(
                        f"org update: cannot change workstream of workstream baton node {norm_id!r}"
                    )

            if clear_parent:
                next_parent: str | None = None
            elif norm_parent is not None:
                next_parent = norm_parent
            else:
                next_parent = existing["parent_node_id"]
            _check_org_parent_cycle_in_tx(conn, node_id=norm_id, parent_node_id=next_parent)

            if existing["source"] == "baton" and (clear_parent or norm_parent is not None):
                baton_ws = str(existing["workstream"])
                next_parent_ws: str | None = None
                if next_parent is not None and next_parent.startswith("ws:"):
                    next_parent_ws = normalize_workstream(next_parent[3:], field="--parent")
                _check_workstream_parent_cycle_in_tx(
                    conn, workstream=baton_ws, parent_workstream=next_parent_ws
                )
                conn.execute(
                    "UPDATE coordinator_baton SET parent_workstream = ?, updated_at = later_timestamp(updated_at, ?) "
                    "WHERE workstream = ?",
                    (next_parent_ws, timestamp, baton_ws),
                )

            next_status = norm_status if norm_status is not None else str(existing["status"])
            if norm_status is None:
                next_finished = existing["finished_at"]
            elif norm_status in ("done", "failed", "released"):
                next_finished = timestamp
            else:
                next_finished = None

            next_label = norm_label if norm_label is not None else existing["label"]
            next_role = norm_role if norm_role is not None else str(existing["role"])
            next_ws = norm_ws if norm_ws is not None else existing["workstream"]

            conn.execute(
                """
                UPDATE org_nodes
                SET parent_node_id = ?,
                    workstream = ?,
                    role = ?,
                    label = ?,
                    status = ?,
                    updated_at = later_timestamp(updated_at, ?),
                    finished_at = ?
                WHERE node_id = ?
                """,
                (
                    next_parent,
                    next_ws,
                    next_role,
                    next_label,
                    next_status,
                    timestamp,
                    next_finished,
                    norm_id,
                ),
            )
            row = conn.execute(
                "SELECT * FROM org_nodes WHERE node_id = ?",
                (norm_id,),
            ).fetchone()
            assert row is not None
            return _org_node_dict(row)

    def finish_org_node(
        self,
        node_id: str,
        *,
        failed: bool = False,
        label: str | None = None,
        now: str | None = None,
    ) -> dict[str, object]:
        """Mark an existing non-baton ``org_nodes`` row as ``done`` or ``failed``."""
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
                    f"org done: workstream baton node {norm_id!r} is managed by its baton; "
                    "release it with `portula handoff --release`"
                )
            conn.execute(
                """
                UPDATE org_nodes
                SET status = ?,
                    label = COALESCE(?, label),
                    updated_at = later_timestamp(updated_at, ?),
                    finished_at = ?
                WHERE node_id = ?
                """,
                (target_status, norm_label, timestamp, timestamp, norm_id),
            )
            row = conn.execute(
                "SELECT * FROM org_nodes WHERE node_id = ?",
                (norm_id,),
            ).fetchone()
            assert row is not None
            return _org_node_dict(row)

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
            "damaged_workstreams": list(snap.damaged_workstreams),
            "org_nodes": list(snap.org_nodes),
        }


__all__ = [
    "BatonSnapshot",
    "BatonStore",
    "DamagedBatonError",
    "read_snapshot_from_conn",
]
