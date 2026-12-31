"""Session-start and pre-invocation hooks that tell a host session its role and baton state."""

from __future__ import annotations

from collections.abc import Mapping
import contextlib
import dataclasses
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import re
import shlex

from .config import load_config
from .files import atomic_write
from .process import ancestor_pids, is_pid_alive, launch_origin, process_argv
from .state import _check_non_symlink_path
from .store import BatonSnapshot, BatonStore, ConversationOfOtherBaton, ProjectCoordinatorLaunch
from .validation import (
    DELEGATED_ROLES,
    PROBE_AGENT_TYPES,
    ROLES,
    PortulaError,
    normalize_baton_name,
    normalize_generation,
    normalize_host,
    normalize_identifier,
    normalize_label,
    normalize_node_id,
    normalize_project,
    normalize_role,
)

HOOK_EVENTS: tuple[str, ...] = ("session-start", "pre-invocation")
# A hook must stay quick: a store busier than this is left alone, and the host's session goes on.
HOOK_LOCK_TIMEOUT = 2.0

_AGY_HOST_KEYS: tuple[str, ...] = (
    "conversationId",
    "toolCall",
    "invocationNum",
    "artifactDirectoryPath",
    "fullyIdle",
    "executionNum",
    "terminationReason",
)
_CODEX_HOST_KEYS: tuple[str, ...] = (
    "thread_id",
    "threadId",
    "turn_id",
    "turnId",
    "workspace_roots",
)
_CODEX_MODEL_PREFIXES: tuple[str, ...] = ("gpt-", "o1", "o3", "o4", "codex")
_CLAUDE_ENV_MARKERS: tuple[str, ...] = (
    "CLAUDE_PROJECT_DIR",
    "CLAUDE_ENV_FILE",
    "CLAUDE_PLUGIN_ROOT",
    "CLAUDECODE",
    "CLAUDE_CODE_ENTRYPOINT",
)
_SESSION_ID_KEYS: tuple[str, ...] = (
    "conversationId",
    "session_id",
    "sessionId",
    "thread_id",
    "threadId",
)
_SAFE_ENV_SESSION_RE = re.compile(r"^[A-Za-z0-9._:@/-]{1,256}$")
_HOOK_SHELLS: tuple[str, ...] = ("sh", "bash", "dash", "zsh")
_LAUNCH_ID_RE = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}")


@dataclass(frozen=True)
class DelegatedLineageResolution:
    """Resolved lineage and passive ``PORTULA_*`` env-leak provenance for a delegated session."""

    role: str
    parent_node_id: str | None
    baton: str | None
    project: str | None
    label: str | None
    proc_ancestor_node_id: str | None
    env_claimed_parent_id: str | None
    env_claimed_role: str
    inherited_env_leak: bool


def _path_has_dot_dir(raw_path: str, dirname: str) -> bool:
    norm = raw_path.replace("\\", "/")
    return f"/{dirname}/" in norm or norm.endswith(f"/{dirname}") or norm.startswith(f"{dirname}/")


def infer_host(
    host: str | None,
    payload: Mapping[str, object],
    *,
    env: Mapping[str, str] | None = None,
    store: BatonStore | None = None,
) -> str:
    """Resolve explicit ``--host`` or infer the host client from payload, store, and env signals."""
    if host is not None:
        return normalize_host(host)
    if any(key in payload for key in _AGY_HOST_KEYS):
        return "agy"
    if any(key in payload for key in _CODEX_HOST_KEYS):
        return "codex"

    has_transcript_key = "transcript_path" in payload
    raw_transcript = payload.get("transcript_path")
    if isinstance(raw_transcript, str) and raw_transcript.strip():
        if _path_has_dot_dir(raw_transcript.strip(), ".codex"):
            return "codex"
        if _path_has_dot_dir(raw_transcript.strip(), ".claude"):
            return "claude"

    raw_model = payload.get("model")
    model_lower = raw_model.strip().lower() if isinstance(raw_model, str) else ""
    if model_lower.startswith("claude"):
        return "claude"
    if model_lower.startswith(_CODEX_MODEL_PREFIXES):
        return "codex"
    if has_transcript_key and raw_transcript is None:
        return "codex"

    if store is not None and store.db_path.is_file():
        cand_id = extract_session_id(payload)
        if cand_id is not None:
            try:
                has_codex = store.get_session(host="codex", session_id=cand_id) is not None
                has_claude = store.get_session(host="claude", session_id=cand_id) is not None
            except PortulaError:
                has_codex = has_claude = False
            if has_codex and not has_claude:
                return "codex"
            if has_claude and not has_codex:
                return "claude"

    if env is not None:
        raw_env_host = (env.get("PORTULA_HOST") or "").strip()
        if raw_env_host:
            try:
                return normalize_host(raw_env_host)
            except PortulaError:
                pass
        sid = extract_session_id(payload)
        codex_tid = (env.get("CODEX_THREAD_ID") or "").strip()
        codex_sid = (env.get("CODEX_SESSION_ID") or "").strip()
        if sid is not None and sid in (codex_tid, codex_sid):
            return "codex"
        has_claude_env = any(bool((env.get(k) or "").strip()) for k in _CLAUDE_ENV_MARKERS)
        if not has_claude_env and (
            bool(codex_tid)
            or bool(codex_sid)
            or bool((env.get("PLUGIN_ROOT") or "").strip())
            or bool((env.get("PLUGIN_DATA") or "").strip())
        ):
            return "codex"

    return "claude"


def extract_session_id(payload: Mapping[str, object]) -> str | None:
    """Extract and validate a host session or conversation identifier from *payload*."""
    for key in _SESSION_ID_KEYS:
        raw = payload.get(key)
        if isinstance(raw, str) and raw.strip():
            try:
                return normalize_identifier(raw, field=key, max_len=256)
            except PortulaError:
                continue
    return None


def choose_hook_start_dir(
    payload: Mapping[str, object],
    *,
    cwd: Path,
    config_path: Path | str | None = None,
    state_dir: Path | str | None = None,
) -> Path:
    """Choose the project directory from payload ``cwd`` / ``workspacePaths`` when unpinned."""
    if config_path is None and state_dir is None:
        candidates: list[str] = []
        raw_cwd = payload.get("cwd")
        if isinstance(raw_cwd, str) and raw_cwd.strip():
            candidates.append(raw_cwd.strip())
        for ws_key in ("workspacePaths", "workspace_roots"):
            ws = payload.get(ws_key)
            if isinstance(ws, list):
                for entry in ws:
                    if isinstance(entry, str) and entry.strip():
                        candidates.append(entry.strip())
        for raw in candidates:
            path = Path(raw)
            candidate = path if path.is_absolute() else (cwd / path)
            if candidate.is_symlink() or candidate.is_dir():
                return candidate
    return cwd


def format_role_summary(session: Mapping[str, object]) -> str:
    """Render the one-line role summary injected into a session's context."""
    return f"portula: role={session['role']}"


def managed_baton(store: BatonStore, env: Mapping[str, str]) -> dict[str, object] | None:
    """Return the open baton this process was launched for by ``portula coord``, if it still is."""
    if env.get("PORTULA_COORD_MANAGED") != "1":
        return None
    try:
        name = normalize_baton_name(env.get("PORTULA_BATON_NAME"))
        generation = normalize_generation(int(str(env.get("PORTULA_BATON_GENERATION", "")).strip()))
        baton_host = normalize_host(env.get("PORTULA_HOST"))
    except (PortulaError, ValueError):
        return None
    baton = store.get_baton(name)
    if baton is None or baton["status"] == "released":
        return None
    return baton if (baton["generation"], baton["host"]) == (generation, baton_host) else None


def _explicit_delegated_role(store: BatonStore, env: Mapping[str, str]) -> str | None:
    """Return the role that ``PORTULA_ROLE`` delegates to this session, if it does.

    Every process below a coordinator inherits the coordinator's own ``PORTULA_ROLE``, which may be
    one that is also delegated. It counts as delegated only if it differs from the baton's role, or
    if a parent node, label or project was given with it: the pane never exports those.
    """
    try:
        role = normalize_role(env.get("PORTULA_ROLE"), allowed=DELEGATED_ROLES)
    except PortulaError:
        return None
    if env.get("PORTULA_COORD_MANAGED") != "1" or any(
        (env.get(key) or "").strip()
        for key in ("PORTULA_PARENT_NODE", "PORTULA_LABEL", "PORTULA_PROJECT")
    ):
        return role
    baton_role: str | None = None
    if (env.get("PORTULA_BATON_ROLE") or "").strip():
        with contextlib.suppress(PortulaError):
            baton_role = normalize_role(env.get("PORTULA_BATON_ROLE"))
    if baton_role is None:
        managed = managed_baton(store, env)
        baton_role = str(managed["role"]) if managed is not None else None
    return None if role == baton_role else role


def _coordinated_baton(
    store: BatonStore,
    host: str,
    session_id: str,
    *,
    env: Mapping[str, str],
) -> tuple[dict[str, object] | None, dict[str, object] | None]:
    """Return the baton this session holds, and the managed baton it runs under.

    Only ``portula coord`` makes a coordinator: an open baton names the session, or the session
    runs in the very host process that was launched for an open baton. Its environment alone
    proves nothing, because every session the coordinator starts inherits it.
    """
    managed = managed_baton(store, env)
    if (
        managed is not None
        and managed["host"] == host
        and (
            managed["session_id"] == session_id
            or launch_origin(str(managed["name"])) == "launched"
        )
    ):
        return managed, managed
    for baton in store.list_batons():
        if (baton["host"], baton["session_id"]) == (host, session_id) and baton["status"] != "released":
            return baton, None
    return None, None


def _project_coordinator_launch(
    host: str, env: Mapping[str, str], delegated_role: str | None
) -> ProjectCoordinatorLaunch | None:
    if delegated_role != "project-coordinator" or env.get("PORTULA_COORD_MANAGED") == "1":
        return None
    launch_id = (env.get("PORTULA_PROJECT_LAUNCH_ID") or "").strip().lower()
    pid = _hook_caller_pid(host)
    try:
        return ProjectCoordinatorLaunch(
            parent_node_id=normalize_node_id(env.get("PORTULA_PARENT_NODE"), field="PORTULA_PARENT_NODE"),
            project=normalize_project(env.get("PORTULA_PROJECT"), field="PORTULA_PROJECT"),
            label=normalize_label(env.get("PORTULA_LABEL"), field="PORTULA_LABEL"),
            launch_id=launch_id if _LAUNCH_ID_RE.fullmatch(launch_id) else None,
            ancestors=() if pid is None else tuple(ancestor_pids(start_pid=pid)[1:]),
        )
    except PortulaError:
        return None


def _helper_payload(host: str, payload: Mapping[str, object]) -> bool:
    """Whether a hook runs in a helper agent inside the coordinator's own process.

    Claude Code gives hooks of a subagent agent_id. agent_type alone is also set by
    claude --agent for the main session, so it proves nothing. Antigravity gives a subagent
    parentConversationId and/or rootConversationId != conversationId. Codex runs a subagent's
    hooks with the parent session_id, which is the coordinator's own conversation, so nothing
    has to be told apart.
    """
    if host == "claude":
        return bool(str(payload.get("agent_id") or "").strip())
    if host == "agy":
        conv_id = payload.get("conversationId")
        parent = payload.get("parentConversationId")
        if isinstance(parent, str) and parent.strip() != "" and parent != conv_id:
            return True
        root = payload.get("rootConversationId")
        return isinstance(root, str) and root.strip() != "" and root != conv_id
    return False


def _may_record_session(host: str, payload: Mapping[str, object]) -> bool:
    """Whether this session's own ID may be recorded on the baton as the coordinator's conversation.

    Antigravity sends rootConversationId (CLI 1.5.22 and later), equal to conversationId in a
    top-level conversation. An Antigravity before 1.5.22 sends none, so a helper cannot be told
    apart from the coordinator: its ID is not recorded on the baton, which keeps the one it had.
    Such a session still gets the role, and its session row is registered as a coordinator row.
    """
    if host == "agy":
        if _helper_payload(host, payload):
            return False
        root = payload.get("rootConversationId")
        return isinstance(root, str) and root == payload.get("conversationId")
    return True


def _managed_summary(baton: Mapping[str, object]) -> str:
    return (
        f"portula coord: managed coordinator baton={baton['name']} "
        f"generation={baton['generation']} host={baton['host']}"
    )


def _managed_guidance(baton: Mapping[str, object]) -> str | None:
    if baton.get("role") != "portfolio-coordinator":
        return None
    baton_node = f"baton:{baton['name']}"
    return (
        "act as the owner's conversational front-door portfolio-coordinator across projects "
        "(even outside a repository): follow the portfolio-coordinator skill to clarify or lock "
        "a compact Project Charter, launch at most one background project-coordinator per project "
        f"(PORTULA_ROLE=project-coordinator PORTULA_PARENT_NODE={baton_node} "
        'PORTULA_LABEL="<project>: <goal>") and end your turn immediately so chat stays '
        "responsive, relay owner questions/approvals via `portula org update` (waiting/active), "
        "close completed, stopped, or paused project subtrees via `portula org done <node_id> "
        "--recursive --outcome <completed|stopped|paused>`, "
        "and follow coordinator-handoff (`portula handoff --check`) at clean turn boundaries."
    )


def _safe_non_symlink_path(raw: str | Path) -> Path | None:
    try:
        return _check_non_symlink_path(Path(raw), label="hook")
    except PortulaError:
        return None


def _resolve_hook_path(raw: str | Path, *, base_dir: Path) -> Path | None:
    cand = Path(raw).expanduser()
    if not cand.is_absolute():
        cand = base_dir / cand
    return _safe_non_symlink_path(cand)


def _read_json_dict(path: Path) -> dict[str, object] | None:
    if _safe_non_symlink_path(path) is None:
        return None
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, UnicodeError):
        return None
    return value if isinstance(value, dict) else None


def _leak_provenance_guidance(resolution: DelegatedLineageResolution) -> str:
    claimed_parent = (
        resolution.env_claimed_parent_id if resolution.env_claimed_parent_id is not None else "none"
    )
    return (
        "portula env-leak repair: "
        "inherited_env_leak=true "
        f"proc_ancestor_node_id={resolution.proc_ancestor_node_id} "
        f"env_claimed_parent_id={claimed_parent} "
        f"env_claimed_role={resolution.env_claimed_role}"
    )


def _append_claude_env(
    env_map: Mapping[str, str],
    session_id: str,
    role: str | None,
    *,
    base_dir: Path,
    parent_node_id: str | None = None,
    unset_label: bool = False,
    project: str | None = None,
    unset_project: bool = False,
) -> None:
    env_file = env_map.get("CLAUDE_ENV_FILE")
    if not env_file or not env_file.strip() or role not in (None, *ROLES):
        return
    if not _SAFE_ENV_SESSION_RE.fullmatch(session_id):
        return
    target = _resolve_hook_path(env_file.strip(), base_dir=base_dir)
    if target is None:
        return
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        with target.open("a", encoding="utf-8") as handle:
            handle.write(f"export PORTULA_SESSION_ID={session_id}\n")
            if role is not None:
                handle.write(f"export PORTULA_ROLE={role}\n")
            if parent_node_id is not None:
                handle.write(f"export PORTULA_PARENT_NODE={shlex.quote(parent_node_id)}\n")
            if unset_label:
                handle.write("unset PORTULA_LABEL\n")
            if project is not None:
                handle.write(f"export PORTULA_PROJECT={shlex.quote(project)}\n")
            elif unset_project:
                handle.write("unset PORTULA_PROJECT\n")
    except OSError:
        return


def _refusal_output(host: str, message: str) -> dict[str, object]:
    """A message the user sees, with no role: the same channel as the managed summary."""
    if host == "agy":
        return {"injectSteps": [{"systemMessage": {"systemMessage": message}}]}
    return {"systemMessage": message}


def _context_output(
    host: str,
    event_name: str,
    summary: str,
    *,
    managed: str | None,
    guidance: str | None = None,
) -> dict[str, object]:
    if managed is not None:
        summary = f"{summary}; {managed}"
    if guidance is not None:
        summary = f"{summary}; {guidance}"
    if host == "agy":
        return {"injectSteps": [{"systemMessage": {"systemMessage": summary}}]}
    output: dict[str, object] = {
        "hookSpecificOutput": {
            "hookEventName": event_name,
            "additionalContext": summary,
        }
    }
    if host == "claude" and managed is not None:
        output["systemMessage"] = managed
    return output


def _match_live_parent_node(
    snap: BatonSnapshot,
    *,
    host: str,
    session_id: str,
    child_node_id: str,
    require_null_agent: bool,
) -> tuple[str, str | None] | None:
    candidates = [
        node
        for node in snap.org_nodes
        if node["host"] == host
        and node["session_id"] == session_id
        and node["node_id"] != child_node_id
        and node["status"] in ("active", "waiting")
        and (not require_null_agent or node.get("agent_id") is None)
    ]
    if candidates:
        candidates.sort(
            key=lambda n: (
                0 if n["source"] == "baton" else 1,
                str(n["updated_at"]).rstrip("Z"),
                str(n["node_id"]),
            )
        )
        # Prefer source='baton', and among non-baton rows pick the most recently updated.
        baton_matches = [n for n in candidates if n["source"] == "baton"]
        best = baton_matches[0] if baton_matches else candidates[-1]
        name = str(best["baton"]) if best.get("baton") is not None else None
        return str(best["node_id"]), name

    for baton in snap.coordinator_batons:
        if baton["host"] == host and baton["session_id"] == session_id and baton["status"] != "released":
            return f"baton:{baton['name']}", str(baton["name"])
    return None


def _is_strict_descendant(
    rows: Mapping[str, Mapping[str, object]], node_id: str, ancestor_id: str
) -> bool:
    """Follow parent links, stopping at missing rows or a cycle."""
    seen: set[str] = set()
    while node_id not in seen:
        if node_id == ancestor_id:
            return bool(seen)
        seen.add(node_id)
        row = rows.get(node_id)
        if row is None:
            return False
        parent = row["parent_node_id"]
        if not isinstance(parent, str):
            return False
        node_id = parent
    return False


def _hook_caller_pid(host: str) -> int | None:
    """Return the host process PID above this hook invocation, or ``None`` if unavailable."""
    ppid = os.getppid()
    if ppid <= 1:
        return None
    argv = process_argv(ppid)
    if argv and os.path.basename(argv[0]) in _HOOK_SHELLS:
        ancs = ancestor_pids(start_pid=ppid, max_depth=2)
        if len(ancs) >= 2:
            parent_pid = ancs[1]
            parent_argv = process_argv(parent_pid)
            if any(os.path.basename(arg) == host for arg in parent_argv[:2]):
                return parent_pid
    return ppid


def _nearest_live_proc_ancestors(
    snap: BatonSnapshot,
    *,
    child_node_id: str | None,
    current_cli_pid: int | None = None,
) -> list[dict[str, object]]:
    """Return live non-baton ``org_nodes`` rows matching the nearest live ``/proc`` ancestor PID."""
    by_pid: dict[int, list[dict[str, object]]] = {}
    for node in snap.org_nodes:
        raw_pid = node.get("pid")
        if (
            node["source"] == "baton"
            or node["status"] not in ("active", "waiting")
            or not (type(raw_pid) is int and raw_pid >= 1)
            or (child_node_id is not None and node["node_id"] == child_node_id)
        ):
            continue
        by_pid.setdefault(raw_pid, []).append(node)
    if not by_pid:
        return []
    ancs = (
        ancestor_pids(start_pid=current_cli_pid)[1:]
        if current_cli_pid is not None
        else ancestor_pids()
    )
    for anc_pid in ancs:
        group = by_pid.get(anc_pid)
        if group and is_pid_alive(anc_pid):
            return group
    return []


def _proc_ancestor_rank(node: Mapping[str, object]) -> tuple[int, str, str]:
    return (
        1 if node.get("agent_id") is None else 0,
        str(node["updated_at"]).rstrip("Z"),
        str(node["node_id"]),
    )


def _select_proc_ancestor(
    group: list[dict[str, object]],
    *,
    env_claimed_parent: str | None,
    delegated_role: str,
) -> dict[str, object] | None:
    if not group:
        return None
    if env_claimed_parent is not None:
        exact = [n for n in group if n["node_id"] == env_claimed_parent]
        if exact:
            return max(exact, key=_proc_ancestor_rank)
        leaked = [
            n
            for n in group
            if env_claimed_parent != n["node_id"]
            and env_claimed_parent == n["parent_node_id"]
            and delegated_role == n["role"]
        ]
        if leaked:
            return max(leaked, key=_proc_ancestor_rank)
    return max(group, key=_proc_ancestor_rank)


def _resolve_env_claimed_parent(
    store: BatonStore,
    snap: BatonSnapshot,
    env: Mapping[str, str],
    *,
    own_node_id: str | None,
) -> tuple[str | None, str | None, str | None]:
    """Return ``(leak_claimed_parent, reg_parent, reg_baton)``.

    Only ``PORTULA_PARENT_NODE`` or a baton verified by :func:`managed_baton`
    (``PORTULA_COORD_MANAGED=1``, matching generation, and matching host) may
    trigger passive env-leak demotion; an unmanaged open ``PORTULA_BATON_NAME``
    still links initial non-leak ``org_nodes`` registration to ``baton:<name>``.
    """
    raw_parent = (env.get("PORTULA_PARENT_NODE") or "").strip()
    if raw_parent:
        with contextlib.suppress(PortulaError):
            cand = normalize_node_id(raw_parent, field="PORTULA_PARENT_NODE")
            if cand != own_node_id:
                return cand, cand, None
    managed = managed_baton(store, env)
    if managed is not None:
        cand_name = str(managed["name"])
        baton_node = f"baton:{cand_name}"
        if baton_node != own_node_id:
            return baton_node, baton_node, cand_name
    with contextlib.suppress(PortulaError):
        cand_name = normalize_baton_name(env.get("PORTULA_BATON_NAME"))
        for baton in snap.coordinator_batons:
            if baton["name"] == cand_name and baton["status"] != "released":
                baton_node = f"baton:{cand_name}"
                if baton_node != own_node_id:
                    return None, baton_node, cand_name
                break
    return None, None, None


def resolve_delegated_lineage(
    store: BatonStore,
    *,
    host: str,
    session_id: str,
    delegated_role: str,
    env: Mapping[str, str],
    snapshot: BatonSnapshot | None = None,
) -> DelegatedLineageResolution:
    """Resolve parent, effective role, and passive ``PORTULA_*`` env-leak provenance via ``/proc``."""
    own_node_id = None if any(ch.isspace() for ch in session_id) else f"{host}:{session_id}"
    snap = (
        snapshot
        if snapshot is not None
        else (
            store.snapshot()
            if store.db_path.is_file()
            else BatonSnapshot(sessions=[], coordinator_batons=[], handoffs=[], org_nodes=[])
        )
    )
    env_claimed_parent, reg_parent, baton_name = _resolve_env_claimed_parent(
        store, snap, env, own_node_id=own_node_id
    )
    current_cli_pid = _hook_caller_pid(host)
    group = _nearest_live_proc_ancestors(
        snap,
        child_node_id=own_node_id,
        current_cli_pid=current_cli_pid,
    )
    ancestor = _select_proc_ancestor(
        group,
        env_claimed_parent=env_claimed_parent,
        delegated_role=delegated_role,
    )
    proc_ancestor_id = str(ancestor["node_id"]) if ancestor is not None else None

    cand_project: str | None = None
    if env.get("PORTULA_PROJECT") is not None:
        with contextlib.suppress(PortulaError):
            cand_project = normalize_project(env["PORTULA_PROJECT"], field="PORTULA_PROJECT")

    is_leak = (
        ancestor is not None
        and ancestor["source"] != "baton"
        and env_claimed_parent is not None
        and env_claimed_parent != ancestor["node_id"]
        and env_claimed_parent == ancestor["parent_node_id"]
        and delegated_role == ancestor["role"]
    )
    if is_leak:
        assert ancestor is not None
        anc_baton = str(ancestor["baton"]) if ancestor.get("baton") is not None else None
        project = (
            cand_project
            if cand_project is not None and cand_project != ancestor.get("project")
            else None
        )
        return DelegatedLineageResolution(
            role="leaf-worker",
            parent_node_id=str(ancestor["node_id"]),
            baton=anc_baton,
            project=project,
            label=None,
            proc_ancestor_node_id=proc_ancestor_id,
            env_claimed_parent_id=env_claimed_parent,
            env_claimed_role=delegated_role,
            inherited_env_leak=True,
        )

    label: str | None = None
    raw_label = (env.get("PORTULA_LABEL") or "").strip()
    if raw_label:
        with contextlib.suppress(PortulaError):
            label = normalize_label(raw_label, field="PORTULA_LABEL")

    return DelegatedLineageResolution(
        role=delegated_role,
        parent_node_id=reg_parent,
        baton=baton_name,
        project=cand_project,
        label=label,
        proc_ancestor_node_id=proc_ancestor_id,
        env_claimed_parent_id=env_claimed_parent,
        env_claimed_role=delegated_role,
        inherited_env_leak=False,
    )


def _record_helper_org_node(
    store: BatonStore,
    host: str,
    payload: Mapping[str, object],
    *,
    env: Mapping[str, str],
    now: str | None,
) -> None:
    """Record a tracked helper/subagent in ``org_nodes`` without touching batons or missing stores."""
    if not store.db_path.is_file():
        return

    parent_sid = extract_session_id(payload)
    agent_id: str | None = None
    if host == "claude":
        raw_agent = payload.get("agent_id")
        agent_id = normalize_node_id(raw_agent, field="agent_id", max_len=256)
        if parent_sid is not None and not any(ch.isspace() for ch in parent_sid):
            node_id = f"claude:{parent_sid}:{agent_id}"
            child_sid: str | None = parent_sid
        else:
            node_id = f"claude:agent:{agent_id}"
            child_sid = None
    elif host == "agy":
        if parent_sid is None or any(ch.isspace() for ch in parent_sid):
            return
        node_id = f"agy:{parent_sid}"
        child_sid = parent_sid
    else:
        return

    snap = store.snapshot()
    resolved_parent: tuple[str, str | None] | None = None

    # Identify the session that spawned this helper before interpreting its environment.
    if host == "agy":
        for key in ("parentConversationId", "rootConversationId"):
            raw_conv = payload.get(key)
            if not (isinstance(raw_conv, str) and raw_conv.strip()):
                continue
            cand_conv = raw_conv.strip()
            if cand_conv == child_sid:
                continue
            resolved_parent = _match_live_parent_node(
                snap,
                host="agy",
                session_id=cand_conv,
                child_node_id=node_id,
                require_null_agent=False,
            )
            if resolved_parent is not None:
                break
    elif host == "claude" and child_sid is not None:
        resolved_parent = _match_live_parent_node(
            snap,
            host="claude",
            session_id=child_sid,
            child_node_id=node_id,
            require_null_agent=True,
        )

    rows = {str(node["node_id"]): node for node in snap.org_nodes}
    parent_row = rows.get(resolved_parent[0]) if resolved_parent else None
    env_parent = None
    if raw_parent := (env.get("PORTULA_PARENT_NODE") or "").strip():
        with contextlib.suppress(PortulaError):
            env_parent = normalize_node_id(raw_parent, field="PORTULA_PARENT_NODE")

    explicit_role = _explicit_delegated_role(store, env)
    raw_label = (env.get("PORTULA_LABEL") or "").strip()
    project: str | None = None
    if env.get("PORTULA_PROJECT") is not None:
        with contextlib.suppress(PortulaError):
            project = normalize_project(env["PORTULA_PROJECT"], field="PORTULA_PROJECT")
    # A delegated CLI keeps its launch environment even after org update moves
    # it. Only a deeper node in its current subtree can be a worker override.
    if resolved_parent is None and (
        env_parent is not None or managed_baton(store, env) is not None
    ):
        proc_group = _nearest_live_proc_ancestors(snap, child_node_id=node_id)
        if proc_group:
            best_proc = max(proc_group, key=_proc_ancestor_rank)
            proc_baton = str(best_proc["baton"]) if best_proc.get("baton") is not None else None
            resolved_parent = (str(best_proc["node_id"]), proc_baton)
            parent_row = best_proc

    keep_assignment = False
    if parent_row is not None and parent_row["source"] != "baton":
        if env_parent == parent_row["node_id"]:
            # The worker confirms the payload parent and supplies its own assignment.
            env_parent = None
        elif env_parent is not None and not _is_strict_descendant(
            rows, env_parent, str(parent_row["node_id"])
        ):
            env_parent = None
            explicit_role, raw_label, project = None, "", None
        elif (
            explicit_role == parent_row["role"]
            and raw_label in ("", parent_row["label"])
            # Without a parent marker these are the parent's launch values, and org update may
            # have changed its project since.
            and (env_parent is None or project in (None, parent_row["project"]))
        ):
            explicit_role, raw_label, project = None, "", None

        # A repeated agent_type is an initial default, not a new assignment.
        keep_assignment = explicit_role is None and not raw_label and project is None

    elif parent_row is not None:
        # Claude reports the root session (and Antigravity may fall back to rootConversationId)
        # without naming an intermediate non-baton parent. A previously assigned non-baton
        # parent is more specific than that session's baton, and an inherited ancestor
        # PORTULA_PARENT_NODE matching that assigned parent's own parent_node_id must not
        # reparent the helper back up to the baton.
        existing = rows.get(node_id)
        assigned_id = existing["parent_node_id"] if existing is not None else None
        assigned = rows.get(assigned_id) if isinstance(assigned_id, str) else None
        if assigned is not None and assigned["source"] != "baton":
            if env_parent == assigned["node_id"]:
                env_parent = None
            elif (
                env_parent is not None
                and env_parent == assigned["parent_node_id"]
                and explicit_role in (None, assigned["role"])
                and raw_label in ("", assigned["label"] or "")
                and project in (None, assigned["project"])
            ):
                env_parent = None
                explicit_role, raw_label, project = None, "", None
            if env_parent is None and host in ("claude", "agy"):
                keep_assignment = explicit_role is None and not raw_label and project is None

    if env_parent and env_parent != node_id and env_parent in rows:
        keep_assignment = False
        baton = rows[env_parent]["baton"]
        resolved_parent = (env_parent, str(baton) if baton is not None else None)

    # Fall back to the managed baton when neither source identifies a parent.
    if resolved_parent is None:
        managed = managed_baton(store, env)
        if managed is not None:
            resolved_parent = (f"baton:{managed['name']}", str(managed["name"]))

    if resolved_parent is None:
        return

    parent_id, parent_baton = resolved_parent

    # An explicit delegated PORTULA_ROLE wins, then a probe or delegated agent_type.
    # With neither, a new node is a provisional leaf-worker (pending_native_role)
    # and a node already recorded keeps its role.
    raw_agent_type: str | None = None
    for key in ("agent_type", "typeName", "subagent_type"):
        cand = payload.get(key)
        if isinstance(cand, str) and cand.strip():
            with contextlib.suppress(PortulaError):
                raw_agent_type = normalize_label(cand, field=key)
            break

    fiber_kind = "delegated"
    pending_native_role = False
    if explicit_role is None:
        if raw_agent_type is not None and raw_agent_type.lower() in PROBE_AGENT_TYPES:
            fiber_kind = "probe"
        elif raw_agent_type is not None:
            with contextlib.suppress(PortulaError):
                explicit_role = normalize_role(
                    raw_agent_type, allowed=DELEGATED_ROLES, field="agent_type"
                )
            if explicit_role is None:
                pending_native_role = True
        else:
            pending_native_role = True

    label: str | None = None
    if raw_label:
        with contextlib.suppress(PortulaError):
            label = normalize_label(raw_label, field="PORTULA_LABEL")
    if label is None and raw_agent_type is not None:
        label = raw_agent_type

    raw_ppid = os.getppid()
    ppid = raw_ppid if raw_ppid > 1 else None
    actor_host: str | None = None
    with contextlib.suppress(PortulaError):
        if (env.get("PORTULA_HOST") or "").strip():
            actor_host = normalize_host(env.get("PORTULA_HOST"), field="PORTULA_HOST")
    actor_sid: str | None = None
    with contextlib.suppress(PortulaError):
        if (env.get("PORTULA_SESSION_ID") or "").strip():
            actor_sid = normalize_identifier(
                env.get("PORTULA_SESSION_ID"), field="PORTULA_SESSION_ID", max_len=256
            )

    with contextlib.suppress(PortulaError):
        store.upsert_org_node(
            node_id=node_id,
            role=explicit_role or "leaf-worker",
            keep_existing_role=explicit_role is None,
            keep_existing_assignment=keep_assignment,
            source="hook",
            parent_node_id=parent_id,
            inherit_parent_baton=True,
            baton=parent_baton,
            project=project,
            inherit_parent_project=True,
            host=host,
            session_id=child_sid,
            agent_id=agent_id,
            pid=ppid,
            ppid=ppid,
            label=label,
            status="active",
            fiber_kind=fiber_kind,
            raw_agent_type=raw_agent_type,
            pending_native_role=pending_native_role,
            actor_host=actor_host,
            actor_session_id=actor_sid,
            now=now,
        )


def _handle_session_start(
    store: BatonStore,
    host: str,
    payload: Mapping[str, object],
    *,
    base_dir: Path,
    env: Mapping[str, str],
    now: str | None,
) -> dict[str, object]:
    if _helper_payload(host, payload):
        _record_helper_org_node(store, host, payload, env=env, now=now)
        return {}
    sid = extract_session_id(payload)
    if sid is None:
        return {}

    delegated_role = _explicit_delegated_role(store, env)
    session = store.get_session(host=host, session_id=sid)
    node_id = f"{host}:{sid}"
    project_launch = _project_coordinator_launch(host, env, delegated_role)
    holder: dict[str, object] | None = None
    managed: dict[str, object] | None = None
    resolution: DelegatedLineageResolution | None = None
    delegated_org_node: dict[str, object] | None = None
    if session is not None and not session["baton_holder"]:
        # A launch can resume a known conversation. Bind its values to the
        # existing row without reactivating or reassigning the session.
        if project_launch is not None and session["role"] == "project-coordinator":
            if not store.claim_resumed_project_launch(project_launch, node_id=node_id):
                # A different conversation owns this launch. The known row can
                # be stale after a correction, so do not export or report its role.
                return {}
    elif session is None and delegated_role is not None:
        snap = (
            store.snapshot()
            if store.db_path.is_file()
            else BatonSnapshot(sessions=[], coordinator_batons=[], handoffs=[], org_nodes=[])
        )
        reconcile_cli_worker = project_launch is not None and any(
            node["node_id"] == node_id and node["source"] == "cli" for node in snap.org_nodes
        )
        resolution = resolve_delegated_lineage(
            store,
            host=host,
            session_id=sid,
            delegated_role=delegated_role,
            env=env,
            snapshot=snap,
        )
        if reconcile_cli_worker and resolution.inherited_env_leak:
            # Reconcile an explicitly registered worker even if its host inherited the launch.
            project_launch = None
        pid = _hook_caller_pid(host)
        raw_ppid = os.getppid()
        ppid = raw_ppid if raw_ppid > 1 else None
        raw_agent_type: str | None = None
        for key in ("agent_type", "typeName", "subagent_type"):
            cand = payload.get(key)
            if isinstance(cand, str) and cand.strip():
                with contextlib.suppress(PortulaError):
                    raw_agent_type = normalize_label(cand, field=key)
                break
        actor_host: str | None = None
        with contextlib.suppress(PortulaError):
            if (env.get("PORTULA_HOST") or "").strip():
                actor_host = normalize_host(env.get("PORTULA_HOST"), field="PORTULA_HOST")
        actor_sid: str | None = None
        with contextlib.suppress(PortulaError):
            if (env.get("PORTULA_SESSION_ID") or "").strip():
                actor_sid = normalize_identifier(
                    env.get("PORTULA_SESSION_ID"), field="PORTULA_SESSION_ID", max_len=256
                )
        registered = store.register_delegated_session(
            host=host,
            session_id=sid,
            node_id=node_id,
            role=resolution.role,
            parent_node_id=resolution.parent_node_id,
            inherit_parent_baton=True,
            baton=resolution.baton,
            project=resolution.project,
            inherit_parent_project=True,
            replace_project_from_parent=resolution.inherited_env_leak,
            pid=pid,
            ppid=ppid,
            label=resolution.label,
            clear_label=resolution.inherited_env_leak,
            status="active",
            raw_agent_type=raw_agent_type,
            proc_ancestor_node_id=resolution.proc_ancestor_node_id,
            env_claimed_parent_id=resolution.env_claimed_parent_id,
            env_claimed_role=resolution.env_claimed_role,
            inherited_env_leak=resolution.inherited_env_leak,
            actor_host=actor_host,
            actor_session_id=actor_sid,
            project_launch=project_launch,
            now=now,
        )
        if registered is None:
            if host in ("claude", "codex"):
                _append_claude_env(env, sid, None, base_dir=base_dir)
            return {}
        session, delegated_org_node = registered
    else:
        holder, managed = _coordinated_baton(store, host, sid, env=env)
        try:
            if managed is not None and _may_record_session(host, payload):
                # The launched coordinator's own conversation, now or after /new, /clear or a resume.
                # None when the baton moved on.
                raw_ppid = os.getppid()
                session = store.adopt_coordinator_session(
                    name=str(managed["name"]),
                    generation=int(str(managed["generation"])),
                    host=host,
                    session_id=sid,
                    ppid=raw_ppid if raw_ppid > 1 else None,
                    launch_origin=launch_origin(str(managed["name"])),
                    now=now,
                )
            elif holder is not None:
                # A coordinator whose baton left it stays released unless it was handed the baton again.
                # A helper's ID that is not recorded is still registered.
                session = store.register_session(
                    host=host,
                    session_id=sid,
                    role=str(holder["role"]),
                    baton_holder=True,
                    unless_baton_superseded=True,
                    name=None if managed is None else str(managed["name"]),
                    now=now,
                )
        except ConversationOfOtherBaton as exc:
            # Another baton keeps this conversation: say so, and export nothing for it.
            return _refusal_output(
                host,
                f"portula: this conversation belongs to baton {exc.holder!r}, so baton "
                f"{str(managed['name'])!r} keeps its own.",
            )
        if holder is None or session is None or session["status"] != "active":
            # An ordinary session has no role. Its ID still lets `portula handoff` refuse it.
            if host in ("claude", "codex"):
                _append_claude_env(env, sid, None, base_dir=base_dir)
            return {}

    repaired_leak = resolution is not None and resolution.inherited_env_leak
    if host in ("claude", "codex"):
        # A holder outside its pane gets no role: what it starts would take it for a delegated one.
        role = str(session["role"]) if managed is not None or not session["baton_holder"] else None
        if repaired_leak:
            assert resolution is not None and delegated_org_node is not None
            raw_project = delegated_org_node.get("project")
            eff_project = str(raw_project) if raw_project is not None else None
            _append_claude_env(
                env,
                sid,
                role,
                base_dir=base_dir,
                parent_node_id=resolution.parent_node_id,
                unset_label=True,
                project=(
                    eff_project
                    if eff_project is not None and env.get("PORTULA_PROJECT") != eff_project
                    else None
                ),
                unset_project=(
                    eff_project is None and env.get("PORTULA_PROJECT") is not None
                ),
            )
        else:
            _append_claude_env(env, sid, role, base_dir=base_dir)
    guidance = (
        _leak_provenance_guidance(resolution)
        if repaired_leak and resolution is not None
        else (_managed_guidance(managed) if managed is not None else None)
    )
    return _context_output(
        host,
        "SessionStart",
        format_role_summary(session),
        managed=_managed_summary(managed) if managed is not None else None,
        guidance=guidance,
    )


def _handle_pre_invocation(
    store: BatonStore,
    host: str,
    payload: Mapping[str, object],
    *,
    base_dir: Path,
    env: Mapping[str, str],
) -> dict[str, object]:
    if host != "agy":
        return {}
    inv_num = payload.get("invocationNum", 0)
    if type(inv_num) is not int or inv_num != 0:
        return {}
    sid = extract_session_id(payload)
    if sid is None:
        return {}
    session = store.get_session(host="agy", session_id=sid)
    if session is None:
        return {}
    if session["role"] == "project-coordinator":
        project_launch = _project_coordinator_launch(host, env, "project-coordinator")
        if project_launch is not None and not store.claim_resumed_project_launch(
            project_launch, node_id=f"{host}:{sid}"
        ):
            return {}
    managed: str | None = None
    guidance: str | None = None
    if session["baton_holder"]:
        holder, baton = _coordinated_baton(store, host, sid, env=env)
        if holder is None or session["status"] != "active":
            return {}
        if baton is not None:
            managed = _managed_summary(baton)
            guidance = _managed_guidance(baton)
    digest_input = json.dumps(
        [sid, session["role"], session["status"], managed, guidance],
        separators=(",", ":"),
    ).encode("utf-8")
    digest = hashlib.sha256(digest_input).hexdigest()

    raw_steps = payload.get("initialNumSteps")
    initial_steps = raw_steps if type(raw_steps) is int and raw_steps >= 0 else None

    raw_art = payload.get("artifactDirectoryPath")
    if isinstance(raw_art, str) and raw_art.strip():
        art_dir = _resolve_hook_path(raw_art.strip(), base_dir=base_dir)
        if art_dir is None:
            return {}
        state_path = art_dir / "scratch" / ".portula_hook_state.json"
        if _safe_non_symlink_path(state_path) is None:
            return {}
        prior = _read_json_dict(state_path)
        last_steps = (
            prior.get("last_initial_num_steps")
            if isinstance(prior, dict) and type(prior.get("last_initial_num_steps")) is int
            else None
        )
        should_inject = (
            prior is None
            or prior.get("session_id") != sid
            or prior.get("digest") != digest
            or (
                initial_steps is not None
                and last_steps is not None
                and ((initial_steps <= 2 and last_steps > 2) or initial_steps < last_steps)
            )
        )
        persisted_steps = initial_steps if initial_steps is not None else last_steps
        new_state = {
            "session_id": sid,
            "digest": digest,
            "last_initial_num_steps": persisted_steps,
        }
        if prior != new_state:
            try:
                atomic_write(state_path, json.dumps(new_state, indent=2, sort_keys=True) + "\n", label="hook")
            except (PortulaError, OSError):
                return {}
        if not should_inject:
            return {}

    summary = format_role_summary(session)
    if managed is not None:
        summary = f"{summary}; {managed}"
    if guidance is not None:
        summary = f"{summary}; {guidance}"
    return {
        "injectSteps": [{"systemMessage": {"systemMessage": summary}}],
        "terminationBehavior": "",
    }


def run_hook(
    event: str,
    raw_stdin: str,
    *,
    host: str | None = None,
    config_path: Path | str | None = None,
    state_dir: Path | str | None = None,
    now: str | None = None,
    cwd: Path | None = None,
    env: Mapping[str, str] | None = None,
) -> dict[str, object]:
    """Process one host lifecycle hook event; fail open (``{}``) on any error."""
    if event not in HOOK_EVENTS:
        return {}
    env_map = os.environ if env is None else env
    caller_cwd = cwd if cwd is not None else Path.cwd()
    payload: dict[str, object] = {}
    store: BatonStore | None = None
    eff_host: str | None = None
    try:
        if raw_stdin and raw_stdin.strip():
            parsed = json.loads(raw_stdin)
            if not isinstance(parsed, dict):
                return {}
            payload = parsed

        start_dir = choose_hook_start_dir(
            payload, cwd=caller_cwd, config_path=config_path, state_dir=state_dir
        )
        config = load_config(
            start_dir=start_dir,
            config_path=config_path,
            state_dir=state_dir,
            env=env_map,
            lock_timeout=HOOK_LOCK_TIMEOUT,
        )
        store = BatonStore(config.roots, coord=config.coord)
        eff_host = infer_host(host, payload, env=env_map, store=store)

        if event == "session-start":
            return _handle_session_start(
                store,
                eff_host,
                payload,
                base_dir=start_dir,
                env=env_map,
                now=now,
            )
        return _handle_pre_invocation(store, eff_host, payload, base_dir=start_dir, env=env_map)
    except PortulaError as exc:
        msg = str(exc).lower()
        if (
            event == "session-start"
            and store is not None
            and store.db_path.is_file()
            and ("timed out" in msg or "locked" in msg or "busy" in msg)
        ):
            with contextlib.suppress(Exception):
                sid = extract_session_id(payload)
                raw_ppid = os.getppid()
                quick_roots = dataclasses.replace(store.roots, lock_timeout=0.05)
                quick_store = BatonStore(quick_roots, coord=store._coord)
                quick_store.record_hook_lock_timeout(
                    host=eff_host,
                    session_id=sid,
                    node_id=(f"{eff_host}:{sid}" if eff_host and sid else None),
                    ppid=raw_ppid if raw_ppid > 1 else None,
                    detail={"error": str(exc)},
                    now=now,
                )
        return {}
    except Exception:
        return {}


__all__ = [
    "DelegatedLineageResolution",
    "HOOK_EVENTS",
    "choose_hook_start_dir",
    "extract_session_id",
    "format_role_summary",
    "infer_host",
    "managed_baton",
    "resolve_delegated_lineage",
    "run_hook",
]
