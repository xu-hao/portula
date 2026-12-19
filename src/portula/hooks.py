"""Session-start and pre-invocation hooks that tell a host session its role and baton state."""

from __future__ import annotations

from collections.abc import Mapping
import hashlib
import json
import os
from pathlib import Path
import re

from .config import load_config
from .files import atomic_write
from .process import launch_origin
from .state import _check_non_symlink_path
from .store import BatonStore, ConversationOfOtherWorkstream
from .validation import (
    DELEGATED_ROLES,
    ROLES,
    PortulaError,
    normalize_generation,
    normalize_host,
    normalize_identifier,
    normalize_role,
    normalize_workstream,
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
        workstream = normalize_workstream(env.get("PORTULA_BATON_WORKSTREAM"))
        generation = normalize_generation(int(str(env.get("PORTULA_BATON_GENERATION", "")).strip()))
        baton_host = normalize_host(env.get("PORTULA_HOST"))
    except (PortulaError, ValueError):
        return None
    baton = store.get_baton(workstream)
    if baton is None or baton["status"] == "released":
        return None
    return baton if (baton["generation"], baton["host"]) == (generation, baton_host) else None


def _coordinated_baton(
    store: BatonStore,
    host: str,
    session_id: str,
    *,
    env: Mapping[str, str],
) -> tuple[bool, dict[str, object] | None]:
    """Return whether this session is a coordinator, and the managed baton it runs under.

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
            or launch_origin(str(managed["workstream"])) == "launched"
        )
    ):
        return True, managed
    named = any(
        (b["host"], b["session_id"]) == (host, session_id) and b["status"] != "released"
        for b in store.list_batons()
    )
    return named, None


def _helper_payload(host: str, payload: Mapping[str, object]) -> bool:
    """Whether a hook runs in a helper agent inside the coordinator's own process.

    Claude Code gives hooks of a subagent agent_id. agent_type alone is also set by
    claude --agent for the main session, so it proves nothing. Antigravity gives a subagent
    the ID of its top-level conversation as rootConversationId. Codex runs a subagent's hooks
    with the parent session_id, which is the coordinator's own conversation, so nothing has to
    be told apart.
    """
    if host == "claude":
        return bool(str(payload.get("agent_id") or "").strip())
    if host == "agy":
        root = payload.get("rootConversationId")
        return isinstance(root, str) and root.strip() != "" and root != payload.get("conversationId")
    return False


def _may_record_session(host: str, payload: Mapping[str, object]) -> bool:
    """Whether this session's own ID may be recorded on the baton as the coordinator's conversation.

    Antigravity sends rootConversationId (CLI 1.5.22 and later), equal to conversationId in a
    top-level conversation. An Antigravity before 1.5.22 sends none, so a helper cannot be told
    apart from the coordinator: its ID is not recorded on the baton, which keeps the one it had.
    Such a session still gets the role, and its session row is registered as a coordinator row.
    """
    if host == "agy":
        root = payload.get("rootConversationId")
        return isinstance(root, str) and root == payload.get("conversationId")
    return True


def _managed_summary(baton: Mapping[str, object]) -> str:
    return (
        f"portula coord: managed coordinator workstream={baton['workstream']} "
        f"generation={baton['generation']} host={baton['host']}"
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


def _append_claude_env(
    env_map: Mapping[str, str],
    session_id: str,
    role: str | None,
    *,
    base_dir: Path,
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
    except OSError:
        return


def _refusal_output(host: str, message: str) -> dict[str, object]:
    """A message the user sees, with no role: the same channel as the managed summary."""
    if host == "agy":
        return {"injectSteps": [{"systemMessage": {"systemMessage": message}}]}
    return {"systemMessage": message}


def _context_output(host: str, event_name: str, summary: str, *, managed: str | None) -> dict[str, object]:
    if managed is not None:
        summary = f"{summary}; {managed}"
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


def _handle_session_start(
    store: BatonStore,
    host: str,
    payload: Mapping[str, object],
    *,
    base_dir: Path,
    env: Mapping[str, str],
    now: str | None,
) -> dict[str, object]:
    sid = extract_session_id(payload)
    if sid is None or _helper_payload(host, payload):
        return {}

    raw_role = (env.get("PORTULA_ROLE") or "").strip()
    env_role = normalize_role(raw_role, field="PORTULA_ROLE") if raw_role else None
    session = store.get_session(host=host, session_id=sid)
    managed: dict[str, object] | None = None
    if session is not None and session["role"] != "workstream-coordinator":
        pass  # Delegated roles are never promoted or reactivated on resume.
    elif session is None and env_role in DELEGATED_ROLES:
        session = store.register_session(host=host, session_id=sid, role=str(env_role), now=now)
    else:
        coordinates, managed = _coordinated_baton(store, host, sid, env=env)
        try:
            if managed is not None and _may_record_session(host, payload):
                # The launched coordinator's own conversation, now or after /new, /clear or a resume.
                # None when the baton moved on.
                session = store.adopt_coordinator_session(
                    workstream=str(managed["workstream"]),
                    generation=int(str(managed["generation"])),
                    host=host,
                    session_id=sid,
                    now=now,
                )
            elif coordinates:
                # A coordinator whose baton left it stays released unless it was handed the baton again.
                # A helper's ID that is not recorded is still registered.
                session = store.register_session(
                    host=host,
                    session_id=sid,
                    role="workstream-coordinator",
                    unless_baton_superseded=True,
                    workstream=None if managed is None else str(managed["workstream"]),
                    now=now,
                )
        except ConversationOfOtherWorkstream as exc:
            # Another workstream keeps this conversation: say so, and export nothing for it.
            return _refusal_output(
                host,
                f"portula: this conversation belongs to workstream {exc.holder!r}, so workstream "
                f"{str(managed['workstream'])!r} keeps its own.",
            )
        if not coordinates or session is None or session["status"] != "active":
            # An ordinary session has no role. Its ID still lets `portula handoff` refuse it.
            if host in ("claude", "codex"):
                _append_claude_env(env, sid, None, base_dir=base_dir)
            return {}

    if host in ("claude", "codex"):
        _append_claude_env(env, sid, str(session["role"]), base_dir=base_dir)
    return _context_output(
        host,
        "SessionStart",
        format_role_summary(session),
        managed=_managed_summary(managed) if managed is not None else None,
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
    managed: str | None = None
    if session["role"] == "workstream-coordinator":
        coordinates, baton = _coordinated_baton(store, host, sid, env=env)
        if not coordinates or session["status"] != "active":
            return {}
        managed = _managed_summary(baton) if baton is not None else None
    digest_input = json.dumps(
        [sid, session["role"], session["status"], managed],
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
    try:
        if raw_stdin and raw_stdin.strip():
            payload = json.loads(raw_stdin)
            if not isinstance(payload, dict):
                return {}
        else:
            payload = {}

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
        store = BatonStore(config.roots)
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
    except Exception:
        return {}


__all__ = [
    "HOOK_EVENTS",
    "choose_hook_start_dir",
    "extract_session_id",
    "format_role_summary",
    "infer_host",
    "managed_baton",
    "run_hook",
]
