"""Opt-in single-baton coordinator: isolated tmux session, in-pane host loop, and handoff."""

from collections.abc import Iterator, Mapping, Sequence
import contextlib
import dataclasses
from dataclasses import dataclass
import errno
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
import time
from typing import TextIO
import urllib.error
import urllib.parse
import urllib.request
import uuid

from .config import Config, repository_state_dir
from .files import atomic_write, refuse_symlink
from .process import Origin, launch_origin, process_argv, runs_baton
from .quota import evaluate_handoff, fetch_usage_snapshot, select_initial_host
from .state import DATABASE_NAME, PROJECT_STORE_FORMAT, read_store_format
from .store import BatonStore, DamagedBatonError
from .validation import (
    COORDINATOR_ROLES,
    DEFAULT_BATON_NAME,
    SHORT_ROLES,
    PortulaError,
    has_control_chars,
    normalize_baton_name,
    normalize_generation,
    normalize_host,
    normalize_host_session_id,
    normalize_identifier,
    normalize_prompt,
    normalize_reason,
    normalize_role,
)

_HOST_SESSION_ENV_VARS: tuple[tuple[str, str], ...] = (
    ("CODEX_THREAD_ID", "codex"),
    ("CLAUDE_SESSION_ID", "claude"),
    ("AGY_CONVERSATION_ID", "agy"),
    ("ANTIGRAVITY_CONVERSATION_ID", "agy"),
)
_SESSION_ENV_KEYS_TO_STRIP: tuple[str, ...] = (
    "PORTULA_SESSION_ID",
    "CODEX_THREAD_ID",
    "CLAUDE_SESSION_ID",
    "AGY_CONVERSATION_ID",
    "ANTIGRAVITY_CONVERSATION_ID",
    # A parent node, label or project belongs to the session delegated with it, not to a
    # coordinator started from there, nor to what that coordinator starts in turn.
    "PORTULA_PARENT_NODE",
    "PORTULA_LABEL",
    "PORTULA_PROJECT",
    # 0.1.0 and 0.2.0 exported or read these.
    "PORTULA_BATON_WORKSTREAM",
    "PORTULA_WORKSTREAM",
)


def resolve_baton_name(name: str | None, *, env: Mapping[str, str]) -> str:
    """Return the named baton, else this coordinator's own, else the global default."""
    if name is not None:
        return normalize_baton_name(name, field="--name")
    if env.get("PORTULA_COORD_MANAGED") == "1" and env.get("PORTULA_BATON_NAME"):
        return normalize_baton_name(env["PORTULA_BATON_NAME"], field="PORTULA_BATON_NAME")
    return DEFAULT_BATON_NAME


def require_start_dir(baton: Mapping[str, object], *, action: str) -> Path:
    """Return the folder every holder of *baton* starts in, or raise if it cannot be used."""
    name = baton["name"]
    replace = (
        f"run `portula coord --name {shlex.quote(str(name))} --force-new` in the folder "
        "it should use from now on"
    )
    if baton["start_dir"] is None:
        raise PortulaError(
            f"{action}: baton {name!r} has no recorded start folder (portula 0.1.0 did "
            f"not record one); {replace}"
        )
    folder = Path(str(baton["start_dir"]))
    try:
        usable = folder.is_dir() and folder.resolve() == folder and os.access(folder, os.X_OK)
    except OSError:
        usable = False
    if not usable:
        raise PortulaError(
            f"{action}: the start folder of baton {name!r} no longer exists or cannot be "
            f"entered: {folder}; restore it, or {replace}"
        )
    return folder


def _quota_folder(baton: Mapping[str, object], cwd: Path) -> Path:
    """Run the quota command in the start folder, so the answer does not depend on the caller's."""
    folder = baton["start_dir"]
    return Path(str(folder)) if folder is not None and Path(str(folder)).is_dir() else cwd


def old_store_notices(config: Config, *, env: Mapping[str, str]) -> list[str]:
    """Report open batons that portula 0.1.0 left in this repository's own store."""
    roots = config.roots
    candidates = [
        roots.git_common_dir / "portula" if roots.git_common_dir else roots.capture_root / ".portula"
    ]
    configured = repository_state_dir(config, env)
    if configured is not None:
        candidates.append(configured)
    notices: list[str] = []
    for path in candidates:
        if not os.path.lexists(path) or path.resolve() == roots.state_root:
            continue
        with contextlib.suppress(OSError):  # an unreadable folder is reported below
            if not path.is_symlink() and {"store.json", DATABASE_NAME}.isdisjoint(os.listdir(path)):
                continue
        old_roots = dataclasses.replace(
            roots, state_root=path, is_default=False, lock_timeout=OLD_STORE_LOCK_TIMEOUT
        )
        try:
            snapshot = BatonStore(old_roots, untouched=True).snapshot()
            store_format = read_store_format(path)
        except (PortulaError, OSError) as exc:
            notices.append(
                f"cannot read the state that portula 0.1.0 left in {path}, so a coordinator may "
                f"still be active there: {exc}"
            )
            continue
        if store_format != PROJECT_STORE_FORMAT:
            continue
        names = [str(b["name"]) for b in snapshot.coordinator_batons if b["status"] != "released"]
        for name in names:
            command = shlex.join(
                ["portula", "handoff", "--release", "--name", name, "--state-dir", str(path)]
            )
            notices.append(
                f"portula 0.1.0 left an active baton {name!r} in {path}; it is not "
                f"imported. Release it with: {command}"
            )
        notices.extend(f"in {path}: {damage['error']}" for damage in snapshot.damaged_batons)
    return notices


def detect_caller_identity(
    env: Mapping[str, str],
    *,
    name: str,
) -> tuple[str | None, str | None, int | None]:
    """Detect caller host, session ID, and managed baton generation from *env*."""
    raw_host = env.get("PORTULA_HOST")
    caller_host: str | None = (
        normalize_host(raw_host, field="PORTULA_HOST") if raw_host and raw_host.strip() else None
    )
    raw_sid = env.get("PORTULA_SESSION_ID")
    caller_sid: str | None = (
        normalize_identifier(raw_sid, field="PORTULA_SESSION_ID")
        if raw_sid and raw_sid.strip()
        else None
    )

    for var, inferred_host in _HOST_SESSION_ENV_VARS:
        val = env.get(var)
        if not val or not val.strip():
            continue
        if caller_host is None:
            caller_host = inferred_host
            if caller_sid is None:
                caller_sid = normalize_identifier(val, field=var)
            break
        if caller_host == inferred_host and caller_sid is None:
            caller_sid = normalize_identifier(val, field=var)
            break

    managed_gen: int | None = None
    if (
        env.get("PORTULA_COORD_MANAGED") == "1"
        and env.get("PORTULA_BATON_NAME") == name
        and env.get("PORTULA_BATON_GENERATION")
    ):
        raw_gen = env["PORTULA_BATON_GENERATION"].strip()
        try:
            parsed_gen = int(raw_gen)
        except ValueError as exc:
            raise PortulaError(
                f"PORTULA_BATON_GENERATION: invalid integer {raw_gen!r}"
            ) from exc
        managed_gen = normalize_generation(parsed_gen, field="PORTULA_BATON_GENERATION")

    return caller_host, caller_sid, managed_gen


def _caller_origin(
    env: Mapping[str, str], *, name: str, baton_role: object, managed_generation: int | None
) -> Origin:
    """Return where a caller with the coordinator's environment runs, refusing any other session.

    ``unknown`` is not refused: a host may run its tools in a sandbox that hides other processes.
    """
    origin = launch_origin(name) if managed_generation is not None else "unknown"
    if detect_caller_role(env) not in (None, baton_role):
        return origin  # refused for its role
    if origin == "outside":
        raise PortulaError(
            f"handoff: this command has the environment of baton {name!r}'s coordinator "
            "but does not run in its pane, so it cannot move the baton; run it in that coordinator "
            "or in a terminal without PORTULA_* variables"
        )
    if origin == "nested":
        raise PortulaError(
            f"handoff: this agent session was started by the coordinator of baton {name!r} "
            "and does not hold its baton; run this command in that coordinator or in a plain terminal"
        )
    return origin


def build_baton_env_vars(
    baton: Mapping[str, object],
    *,
    state_root: Path,
) -> dict[str, str]:
    """Return the canonical ``PORTULA_*`` environment variables exported to coordinator TUIs."""
    exported = {
        "PORTULA_COORD_MANAGED": "1",
        "PORTULA_BATON_NAME": str(baton["name"]),
        "PORTULA_BATON_ROLE": str(baton["role"]),
        "PORTULA_BATON_GENERATION": str(baton["generation"]),
        "PORTULA_ROLE": str(baton["role"]),
        "PORTULA_STATE_DIR": str(state_root),
        "PORTULA_HOST": str(baton["host"]),
    }
    if baton.get("session_id"):
        exported["PORTULA_SESSION_ID"] = str(baton["session_id"])
    return exported


def build_child_env(
    baton: Mapping[str, object],
    *,
    state_root: Path,
    base_env: Mapping[str, str],
) -> dict[str, str]:
    """Build a sanitized child environment for spawning a coordinator host process."""
    child = {k: v for k, v in base_env.items() if k not in _SESSION_ENV_KEYS_TO_STRIP}
    child.update(build_baton_env_vars(baton, state_root=state_root))
    return child


def detect_caller_role(env: Mapping[str, str]) -> str | None:
    """Return normalized ``PORTULA_ROLE`` from *env*, or ``None`` if unset."""
    raw_role = env.get("PORTULA_ROLE")
    if raw_role and raw_role.strip():
        return normalize_role(raw_role, field="PORTULA_ROLE")
    return None


def _append_positional_prompt(argv: list[str], prompt: str | None) -> list[str]:
    """Append a positional prompt safely, inserting ``--`` if *prompt* starts with ``-``."""
    if not prompt:
        return argv
    if prompt.startswith("-"):
        return [*argv, "--", prompt]
    return [*argv, prompt]


def codex_runs_alone(env: Mapping[str, str]) -> bool:
    """Whether this ``codex`` has ``--no-daemon``, which every coordinator needs where it exists.

    Without it Codex hands the session to a background server that all its terminals share. That
    server runs the hooks and tools with the environment of the terminal that started it, which
    may be another baton's, and outside the coordinator's pane.
    """
    exe = _resolve_executable("codex", env, action="codex --help")
    try:
        proc = subprocess.run(
            [exe, "--help"], env=dict(env), stdin=subprocess.DEVNULL,
            capture_output=True, text=True, errors="replace", timeout=CODEX_HELP_TIMEOUT, check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise PortulaError(f"codex --help failed, so its options are not known: {exc}") from exc
    return re.search(r"(?<![\w-])--no-daemon(?![\w-])", proc.stdout) is not None


def build_codex_queue_argv(*, thread_id: str, prompt: str) -> list[str]:
    """Build the ``codex queue`` argv for waking an existing Codex coordinator thread."""
    if prompt.startswith("-"):
        return ["codex", "queue", "--thread", thread_id, f"--message={prompt}", "--resume"]
    return ["codex", "queue", "--thread", thread_id, "--message", prompt, "--resume"]


def _build_agy_argv(*, session_id: str | None, prompt: str | None) -> list[str]:
    """Build the ``agy`` interactive launch/attach argv using ``-i=<prompt>`` quoting."""
    argv = ["agy"]
    if session_id:
        argv.extend(["-r", session_id])
    if prompt:
        argv.append(f"-i={prompt}")
    return argv


def claude_session_title(name: str, generation: object) -> str:
    """Return the Claude Code session name (``-n``) identifying a managed coordinator."""
    return f"portula coord ({name} · gen {generation})"


def build_host_argv(
    baton: Mapping[str, object],
    *,
    claude_session_id: str | None = None,
    codex_alone: bool = False,
) -> list[str]:
    """Build the interactive host argv the coordinator tmux pane runs for *baton*."""
    host = str(baton["host"])
    session_id = baton["session_id"]
    prompt = str(baton["pending_prompt"]) if baton["pending_prompt"] is not None else None
    if host == "claude":
        title = claude_session_title(str(baton["name"]), baton["generation"])
        if session_id:
            argv = ["claude", "--resume", str(session_id), "-n", title]
        else:
            argv = ["claude", "--session-id", claude_session_id or "<session_uuid>", "-n", title]
        return _append_positional_prompt(argv, prompt)
    if host == "codex":
        base = ["codex", "resume"] if session_id else ["codex"]
        if codex_alone:
            base.append("--no-daemon")
        if session_id:
            base.append(str(session_id))
        return _append_positional_prompt(base, prompt)
    if host == "agy":
        return _build_agy_argv(session_id=str(session_id) if session_id else None, prompt=prompt)
    raise PortulaError(f"attach: unsupported host {host!r}")


def build_attach_plan(
    baton: Mapping[str, object],
    *,
    state_root: Path,
    env: Mapping[str, str],
) -> dict[str, object]:
    """Build the non-destructive host command plan the coordinator pane runs for *baton*."""
    codex_alone = False
    if baton["host"] == "codex":
        # A plan is only shown. If Codex cannot answer, starting the pane reports it.
        with contextlib.suppress(PortulaError):
            codex_alone = codex_runs_alone(env)
    argv = build_host_argv(baton, codex_alone=codex_alone)
    return {
        "argv": argv,
        "command": shlex.join(argv),
        "env": build_baton_env_vars(baton, state_root=state_root),
    }


def _resolve_executable(name: str, env: Mapping[str, str], *, action: str) -> str:
    resolved = shutil.which(name, path=env.get("PATH"))
    if resolved is None:
        raise PortulaError(f"{action}: host executable {name!r} was not found on PATH")
    return resolved


# ---------------------------------------------------------------------------
# Isolated ("canned") tmux session
# ---------------------------------------------------------------------------

TMUX_CONF_NAME = "tmux.conf"
TMUX_BATON_OPTION = "@portula-baton"
TMUX_ORG_PANE_OPTION = "@portula-org"
# How 0.1.0 and 0.2.0 tagged sessions, which may still run.
_LEGACY_TMUX_WORKSTREAM_OPTION = "@portula-workstream"
_TAG_FORMAT = (
    f"#{{?{TMUX_BATON_OPTION},#{{{TMUX_BATON_OPTION}}},#{{{_LEGACY_TMUX_WORKSTREAM_OPTION}}}}}"
)
STATUS_RIGHT = " org: Ctrl+] o · detach: Ctrl+] d "
_TMUX_CONF_TEMPLATE = """\
# Generated by `portula coord`; rewritten on every launch. Edits are overwritten.
# Applies only to the isolated `tmux -L portula-<hash>` server, never your own tmux.
set -g default-terminal "tmux-256color"
set -s terminal-features[100] "*:RGB"
set -s extended-keys on
set -sq extended-keys-format csi-u
set -g allow-passthrough on
set -g focus-events on
set -s set-clipboard on
set -g mouse on
set -s escape-time 10
set -g history-limit 50000
set -g update-environment[100] PYTHONPATH
unbind -T prefix -a
unbind -q -T root MouseDown3Status
unbind -q -T root MouseDown3StatusLeft
unbind -q -T root M-MouseDown3Status
unbind -q -T root M-MouseDown3StatusLeft
unbind -q -T root WheelUpStatus
unbind -q -T root WheelDownStatus
set -g prefix C-]
bind C-] send-prefix
bind d detach-client
bind Left select-pane -L
bind Right select-pane -R
bind \\; last-pane
bind o run-shell "@ORG_TOGGLE@"
set -g status on
set -g status-position top
set -g status-interval 0
set -g status-justify left
set -g status-style "bg=colour236,fg=colour252"
set -g window-status-format ""
set -g window-status-current-format ""
set -g status-left-length 200
set -g status-right-length 50
set -g status-left "#[bg=colour31,fg=colour231,bold] [portula coord] #[default] "
set -g status-right "#[fg=colour245]@STATUS_RIGHT@"
"""
_TMUX_STRIP_ENV: tuple[str, ...] = ("TMUX", "TMUX_PANE")
# Variables tmux itself sets for a pane; everything else comes from the caller's snapshot.
_PANE_OWNED_ENV: tuple[str, ...] = ("TMUX", "TMUX_PANE", "TERM", "TERM_PROGRAM", "TERM_PROGRAM_VERSION")
_PANE_ENV_EXCLUDE: frozenset[str] = frozenset({*_PANE_OWNED_ENV, *_SESSION_ENV_KEYS_TO_STRIP})
_ENV_SNAPSHOT_PREFIX = ".coord-env."
_ENV_SNAPSHOT_SUFFIX = ".json"
_SESSION_UNSAFE_RE = re.compile(r"[^A-Za-z0-9_-]")
SESSION_START_LOCK_TIMEOUT = 20.0
CODEX_HELP_TIMEOUT = 10.0
# A resume that fails within this many seconds found no saved conversation; a longer one ended with an error.
RESUME_FAILURE_SECONDS = 10.0
# Shown in the status bar while a replacement runs in place of a saved conversation that could not be reopened.
NOT_REOPENED_NOTE = "saved chat not reopened"
OLD_STORE_LOCK_TIMEOUT = 2.0
_SESSION_START_LOCK_POLL = 0.05


@dataclass(frozen=True)
class TmuxTarget:
    """Resolved isolated tmux server socket, config, and session for one baton."""

    executable: str
    socket: str
    config_path: Path
    session: str
    name: str

    def base_argv(self) -> list[str]:
        return [self.executable, "-L", self.socket, "-f", str(self.config_path)]

    @property
    def pane_target(self) -> str:
        return f"={self.session}:"

    def attach_argv(self) -> list[str]:
        """Return the user-facing attach command (bare ``tmux`` for display)."""
        return ["tmux", "-L", self.socket, "attach-session", "-t", f"={self.session}"]

    def to_dict(self, *, started: bool | None = None) -> dict[str, object]:
        info: dict[str, object] = {
            "socket": self.socket,
            "session": self.session,
            "config_path": str(self.config_path),
            "attach_argv": self.attach_argv(),
            "attach_command": shlex.join(self.attach_argv()),
        }
        if started is not None:
            info["started"] = started
        return info


def tmux_socket_name(state_root: Path) -> str:
    """Return the deterministic isolated tmux socket name for *state_root*."""
    digest = hashlib.sha256(str(Path(state_root).resolve()).encode("utf-8")).hexdigest()[:12]
    return f"portula-{digest}"


def tmux_session_name(name: str) -> str:
    """Return a deterministic tmux session name safe from ``.``/``:`` target parsing."""
    norm = normalize_baton_name(name)
    safe = _SESSION_UNSAFE_RE.sub("_", norm)
    if safe != norm:
        # No name is used as it is if it has a "+", so the two forms can never be equal.
        safe = f"{safe}+{hashlib.sha256(norm.encode('utf-8')).hexdigest()[:32]}"
    return f"portula-{safe}"


def _old_tmux_session_name(name: str) -> str:
    """Return the name 0.1.0 gave the session, which another baton's name can equal."""
    safe = _SESSION_UNSAFE_RE.sub("_", name)
    if safe != name:
        safe = f"{safe}-{hashlib.sha256(name.encode('utf-8')).hexdigest()[:8]}"
    return f"portula-{safe}"


def _session_tag(name: str) -> str:
    """Return the value of the session option that names its baton, safe in any locale."""
    return name.encode("utf-8").hex()


def tmux_env(env: Mapping[str, str]) -> dict[str, str]:
    """Return *env* without ``TMUX``/``TMUX_PANE`` so nested tmux clients attach seamlessly."""
    return {k: v for k, v in env.items() if k not in _TMUX_STRIP_ENV}


def resolve_tmux_target(
    *,
    state_root: Path,
    name: str,
    env: Mapping[str, str],
    action: str,
) -> TmuxTarget:
    """Resolve ``tmux`` on PATH (required, no fallback) and the isolated target names."""
    exe = shutil.which("tmux", path=env.get("PATH"))
    if exe is None:
        raise PortulaError(
            f"{action}: tmux is required but was not found on PATH; install tmux to run "
            "`portula coord` / `portula attach`"
        )
    norm = normalize_baton_name(name)
    target = TmuxTarget(
        executable=exe,
        socket=tmux_socket_name(state_root),
        config_path=Path(state_root) / TMUX_CONF_NAME,
        session=tmux_session_name(norm),
        name=norm,
    )
    # A coordinator that 0.1.0 started in a store still in use may run under the old name.
    old = dataclasses.replace(target, session=_old_tmux_session_name(norm))
    if old != target:
        found = _find_session(old, env=env)
        if found is not None and found.owned:
            return old
    return target


def tmux_conf_text(state_root: Path) -> str:
    """Return the isolated server's configuration, with a right-hand org-chart split toggle."""
    root = str(Path(state_root).resolve())

    def portula(command: str) -> str:
        return shlex.join([sys.executable, "-P", "-m", "portula", command, "--state-dir", root])

    # `portula tui` exits with 2 if Textual is not installed; the plain chart then stays until Enter.
    inner_script = (
        f"{portula('tui')}; if [ $? -eq 2 ]; then {portula('org')}; "
        "printf '\\nPress Enter to close...'; read -r _; fi"
    )
    # Toggle a single tagged right-hand split pane (~45% width), leaving focus on the left pane.
    toggle_script = (
        f'existing=$(tmux list-panes -t "$1" -F "#{{pane_id}} #{{{TMUX_ORG_PANE_OPTION}}}" | '
        'while read -r p tag; do [ "$tag" = 1 ] && printf "%s\\n" "$p"; done); '
        'if [ -n "$existing" ]; then '
        'for p in $existing; do tmux kill-pane -t "$p"; done; '
        'else '
        'p=$(tmux split-window -h -d -t "$1" -l 45% -P -F "#{pane_id}" -- /bin/sh -c "$2"); '
        f'if [ -n "$p" ]; then tmux set-option -p -t "$p" {TMUX_ORG_PANE_OPTION} 1; fi; '
        'fi'
    )
    # `run-shell` format-expands its argument before executing `/bin/sh`: double `#` in the
    # shell scripts and state path so only the explicit `#{window_id}` argument expands.
    command = (
        f"{shlex.join(['/bin/sh', '-c', toggle_script, 'portula-org']).replace('#', '##')} "
        "'#{window_id}' "
        f"{shlex.quote(inner_script).replace('#', '##')}"
    )
    for character in ("\\", '"', "$"):
        command = command.replace(character, f"\\{character}")
    return _TMUX_CONF_TEMPLATE.replace("@STATUS_RIGHT@", STATUS_RIGHT).replace("@ORG_TOGGLE@", command)


def write_tmux_conf(state_root: Path) -> Path:
    """Atomically write the minimal isolated ``<state-root>/tmux.conf`` (refusing symlinks)."""
    path = Path(state_root) / TMUX_CONF_NAME
    atomic_write(path, tmux_conf_text(state_root), label="tmux.conf")
    return path


def _tmux_arg(value: str) -> str:
    """Escape a trailing ``;``, which tmux otherwise parses as a command separator."""
    return f"{value[:-1]}\\;" if value.endswith(";") else value


def _run_tmux(
    target: TmuxTarget,
    args: list[str],
    *,
    env: Mapping[str, str],
    check: bool = True,
    then: list[str] | None = None,
) -> subprocess.CompletedProcess[str]:
    """Run one tmux command, and *then* another before the server does anything else."""
    second = [";", *map(_tmux_arg, then)] if then is not None else []
    try:
        proc = subprocess.run(
            [*target.base_argv(), *map(_tmux_arg, args), *second],
            env=tmux_env(env),
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise PortulaError(f"tmux {args[0]} failed: {exc}") from exc
    if check and proc.returncode != 0:
        detail = (proc.stderr or proc.stdout).strip() or f"exit {proc.returncode}"
        raise PortulaError(f"tmux {args[0]} failed (exit {proc.returncode}): {detail}")
    return proc


@dataclass(frozen=True)
class _Session:
    """What runs under a session name."""

    session_id: str
    dead: bool
    owned: bool  # it was started for the target's baton


def _find_session(target: TmuxTarget, *, env: Mapping[str, str]) -> _Session | None:
    # `display-message` exits 0 with empty output for a missing target while any other session
    # runs on the socket, so only `has-session` can tell whether this session exists.
    proc = _run_tmux(target, ["has-session", "-t", f"={target.session}"], env=env, check=False)
    if proc.returncode != 0:
        return None
    proc = _run_tmux(
        target,
        ["display-message", "-p", "-t", target.pane_target,
         "#{pane_dead} #{session_id} #{pane_pid} " + _TAG_FORMAT],
        env=env,
        check=False,
    )
    fields = proc.stdout.split()
    if proc.returncode != 0 or len(fields) < 3:
        return None  # the session ended between the two calls
    pane_dead, session_id, pane_pid, *tag = fields
    if tag:
        owned = tag == [_session_tag(target.name)]
    else:  # 0.1.0 did not tag its sessions, but their command names the baton
        owned = pane_pid.isdigit() and runs_baton(process_argv(int(pane_pid)), target.name)
    return _Session(session_id=session_id, dead=pane_dead == "1", owned=owned)


def _own_session(target: TmuxTarget, *, env: Mapping[str, str]) -> _Session | None:
    """Return the baton's session if it exists, refusing one that is not known to be its own."""
    found = _find_session(target, env=env)
    if found is not None and not found.owned:
        raise PortulaError(
            f"tmux: session {target.session!r} on server {target.socket!r} was not started for "
            f"baton {target.name!r}, so it was left alone; end it yourself if nothing "
            "needs it, then retry"
        )
    return found


def tmux_session_state(target: TmuxTarget, *, env: Mapping[str, str]) -> str:
    """Return ``absent``, ``alive``, or ``dead`` (pane kept after a failed exit)."""
    found = _own_session(target, env=env)
    if found is None:
        return "absent"
    return "dead" if found.dead else "alive"


def tmux_session_states(
    state_root: Path, batons: Sequence[str], *, env: Mapping[str, str]
) -> dict[str, str]:
    """Return ``absent``, ``alive``, ``dead``, or ``—`` (not known) for each of *batons*.

    One read-only tmux call answers for all of them. ``—`` stands for a baton whose session
    name belongs to something else, and for every baton when tmux cannot be asked.
    """
    names = list(dict.fromkeys(batons))
    exe = shutil.which("tmux", path=env.get("PATH"))
    if exe is None or not names:
        return dict.fromkeys(names, "—")
    server = TmuxTarget(
        executable=exe,
        socket=tmux_socket_name(state_root),
        config_path=Path(state_root) / TMUX_CONF_NAME,
        session="",
        name="",
    )
    try:
        proc = _run_tmux(
            server,
            ["list-sessions", "-F",
             "#{session_name} #{pane_dead} " + _TAG_FORMAT],
            env=env,
            check=False,
        )
    except PortulaError:
        return dict.fromkeys(names, "—")
    # Without a server there are no sessions, and tmux says so with a failure.
    sessions: dict[str, tuple[str, str]] = {}
    if proc.returncode == 0:
        for line in proc.stdout.splitlines():
            fields = line.split()
            if len(fields) >= 2:
                sessions[fields[0]] = (fields[1], fields[2] if len(fields) > 2 else "")
    states: dict[str, str] = {}
    for name in names:
        tag = _session_tag(name)
        state = "absent"
        for session in (tmux_session_name(name), _old_tmux_session_name(name)):
            found = sessions.get(session)
            if found is None:
                continue
            # A session that 0.1.0 started has no tag; one tagged for another baton is not ours.
            state = ("dead" if found[0] == "1" else "alive") if found[1] in ("", tag) else "—"
            break
        states[name] = state
    return states


def tmux_kill_session(target: TmuxTarget, *, env: Mapping[str, str]) -> bool:
    """Kill the baton's tmux session if present; return whether one was killed."""
    found = _own_session(target, env=env)
    if found is None:
        return False
    # The ID is never reused, so this cannot hit a session that took the name in the meantime.
    return _run_tmux(target, ["kill-session", "-t", found.session_id], env=env, check=False).returncode == 0


def _status_text(text: str) -> str:
    """Escape tmux format and strftime characters and drop control characters in status text."""
    printable = "".join(ch if ch.isprintable() else "?" for ch in text)
    return printable.replace("#", "##").replace("%", "%%")


def _status_body(
    *, repo: str, name: object, generation: object, host: object, role: object = None
) -> str:
    short_role = f"{SHORT_ROLES.get(str(role), role)} · " if role is not None else ""
    return f"baton:{name} · {short_role}{repo} · gen:{generation} · {host}"


def format_status_left(
    *,
    repo: str,
    name: str,
    generation: object,
    host: str,
    role: str | None = None,
    note: str | None = None,
) -> str:
    """Render the managed coordinator ``status-left`` (``#`` and ``%`` escaped by doubling)."""
    text = _status_body(repo=repo, name=name, generation=generation, host=host, role=role)
    if note is not None:
        text = f"{text} · {note}"
    body = _status_text(text)
    return f"#[bg=colour31,fg=colour231,bold] [portula coord] #[default] {body} "


def tmux_set_status(
    target: TmuxTarget,
    *,
    repo: str,
    baton: Mapping[str, object],
    env: Mapping[str, str],
    note: str | None = None,
) -> None:
    """Best-effort live update of the session ``status-left`` for *baton*."""
    _run_tmux(
        target,
        [
            "set-option",
            "-t",
            target.pane_target,
            "status-left",
            format_status_left(
                repo=repo,
                name=str(baton["name"]),
                generation=baton["generation"],
                host=str(baton["host"]),
                role=str(baton["role"]),
                note=note,
            ),
        ],
        env=env,
        check=False,
    )


def write_env_snapshot(state_root: Path, session: str, env: Mapping[str, str]) -> Path:
    """Write the caller's environment to a new private file for ``_coord-run`` to consume.

    Values must not go through tmux argv: the server keeps its first client's argv for its
    lifetime (readable by other users in ``/proc``), and tmux caps the length of a command.
    """
    snapshot = {k: v for k, v in env.items() if k not in _PANE_ENV_EXCLUDE}
    path: Path | None = None
    try:
        # mkstemp creates the file 0600 with O_EXCL, so it never follows or reuses a symlink.
        fd, name = tempfile.mkstemp(
            prefix=f"{_ENV_SNAPSHOT_PREFIX}{session}.", suffix=_ENV_SNAPSHOT_SUFFIX, dir=state_root
        )
        path = Path(name)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(snapshot, handle)
    except OSError as exc:
        if path is not None:
            path.unlink(missing_ok=True)
        raise PortulaError(f"env-file: cannot write environment snapshot in {state_root}: {exc}") from exc
    return path


def _sweep_env_snapshots(state_root: Path, session: str) -> None:
    """Remove snapshots left by *session* panes that were killed before ``_coord-run`` read them.

    Only call while holding ``_session_start_lock`` and with *session* absent. Session names never
    contain ``.``, so the prefix cannot match another baton's snapshots.
    """
    prefix = f"{_ENV_SNAPSHOT_PREFIX}{session}."
    for path in Path(state_root).iterdir():
        if not (path.name.startswith(prefix) and path.name.endswith(_ENV_SNAPSHOT_SUFFIX)):
            continue
        try:
            if stat.S_ISREG(path.lstat().st_mode):
                path.unlink()
        except FileNotFoundError:
            continue
        except OSError as exc:
            raise PortulaError(f"env-file: cannot remove stale environment snapshot {path}: {exc}") from exc


def _acquire_session_start_lock(path: Path, *, timeout: float) -> int:
    """Return an fd holding an exclusive lock on *path*, waiting at most *timeout* seconds."""
    refuse_symlink(path, label="coord")
    try:
        # O_NONBLOCK keeps the open itself from blocking if the path is not a regular file.
        fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise PortulaError(f"coord: refusing symlink at {path}") from exc
        raise PortulaError(f"coord: cannot open session-start lock {path}: {exc}") from exc
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise PortulaError(f"coord: session-start lock {path} is not a regular file")
        os.fchmod(fd, 0o600)
        deadline = time.monotonic() + timeout
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return fd
            except BlockingIOError:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise PortulaError(
                        f"coord: timed out after {timeout:g}s waiting for the session-start lock "
                        f"{path}; another `portula coord` or `portula attach` is starting a session "
                        "for this baton. Retry once it has finished"
                    ) from None
                time.sleep(min(_SESSION_START_LOCK_POLL, remaining))
    except OSError as exc:
        os.close(fd)
        raise PortulaError(f"coord: cannot acquire session-start lock {path}: {exc}") from exc
    except BaseException:
        os.close(fd)
        raise


@contextlib.contextmanager
def _session_start_lock(state_root: Path, name: str, *, timeout: float | None = None) -> Iterator[None]:
    """Serialize the starts of *name*'s tmux session; other batons never wait.

    It also keeps a sweep from deleting another caller's unstarted snapshot.

    The lock is a private file: ``flock`` needs only read access, so a lock on anything other
    users can open would let them block session starts. The file is never unlinked, since a
    waiter on the old inode and a later caller on a new one could then both hold the lock.
    """
    fd = _acquire_session_start_lock(
        Path(state_root) / f"coord-start.{tmux_session_name(name)}.lock",
        timeout=SESSION_START_LOCK_TIMEOUT if timeout is None else timeout,
    )
    try:
        yield
    finally:
        os.close(fd)


def load_env_snapshot(path: Path, pane_env: Mapping[str, str]) -> dict[str, str]:
    """Read and remove a ``write_env_snapshot`` file, returning the pane's environment.

    The result is the caller's environment plus the variables tmux set for this pane. Nothing
    else is taken from *pane_env*, which includes the environment of the tmux server's first caller.
    """
    if not (path.name.startswith(_ENV_SNAPSHOT_PREFIX) and path.name.endswith(_ENV_SNAPSHOT_SUFFIX)):
        raise PortulaError(f"_coord-run: {path} is not a portula environment snapshot")
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
        with os.fdopen(fd, "r", encoding="utf-8") as handle:
            snapshot = json.load(handle)
    except (OSError, ValueError) as exc:
        raise PortulaError(f"_coord-run: cannot read environment snapshot {path}: {exc}") from exc
    finally:
        with contextlib.suppress(OSError):
            path.unlink()
    if not isinstance(snapshot, dict) or not all(isinstance(v, str) for v in snapshot.values()):
        raise PortulaError(f"_coord-run: invalid environment snapshot {path}")
    return {**snapshot, **{k: pane_env[k] for k in _PANE_OWNED_ENV if k in pane_env}}


def build_coord_run_argv(
    *,
    config: Config,
    name: str,
    target: TmuxTarget,
    cwd: Path,
    env_file: Path,
    no_loop: bool = False,
) -> list[str]:
    """Build the internal ``portula _coord-run`` argv the tmux pane executes."""
    # -P keeps the pane's working directory (the repository) off sys.path, so a file such as
    # json.py in the repository is not imported and executed in place of a real module.
    argv = [sys.executable, "-P", "-m", "portula", "_coord-run"]
    if config.config_path is not None:
        argv.extend(["--config", str(config.config_path)])
    argv.extend(
        [
            "--state-dir",
            str(config.roots.state_root),
            "--name",
            name,
            "--tmux-socket",
            target.socket,
            "--tmux-session",
            target.session,
            "--cwd",
            str(cwd),
            "--env-file",
            str(env_file),
        ]
    )
    if no_loop:
        argv.append("--no-loop")
    return argv


def tmux_start_session(
    target: TmuxTarget,
    *,
    config: Config,
    name: str,
    cwd: Path,
    env: Mapping[str, str],
    no_loop: bool = False,
) -> None:
    """Create the detached isolated tmux session running the coordinator loop."""
    write_tmux_conf(config.roots.state_root)
    env_file = write_env_snapshot(config.roots.state_root, target.session, env)
    command = build_coord_run_argv(
        config=config, name=name, target=target, cwd=cwd, env_file=env_file, no_loop=no_loop
    )
    # tmux format-expands `-c`, including `#(...)` shell jobs, so `#` must be escaped. The escaping
    # does not round-trip `#[`, so `_coord-run` also enters the exact directory itself (`--cwd`).
    start_directory = str(cwd).replace("#", "##")
    try:
        _run_tmux(
            target,
            ["new-session", "-d", "-s", target.session, "-c", start_directory, "--", *command],
            env=env,
            then=[
                "set-option", "-t", target.pane_target,
                TMUX_BATON_OPTION, _session_tag(target.name),
            ],
        )
    except BaseException:
        env_file.unlink(missing_ok=True)
        raise


def ensure_tmux_session(
    target: TmuxTarget,
    *,
    baton: Mapping[str, object],
    config: Config,
    env: Mapping[str, str],
    action: str,
    no_loop: bool = False,
) -> bool:
    """Start the coordinator tmux session unless it is already running; return whether started."""
    # Attaching to a running session needs no lock, so it never waits for another caller's start.
    if tmux_session_state(target, env=env) == "alive":
        return False
    with _session_start_lock(config.roots.state_root, target.name):
        return _start_session_locked(
            target, baton=baton, config=config, env=env, action=action, no_loop=no_loop
        )


def _start_session_locked(
    target: TmuxTarget,
    *,
    baton: Mapping[str, object],
    config: Config,
    env: Mapping[str, str],
    action: str,
    no_loop: bool = False,
) -> bool:
    # Check again: another caller may have started this session while we waited.
    state = tmux_session_state(target, env=env)
    if state == "alive":
        return False
    cwd = require_start_dir(baton, action=action)
    if state == "dead":
        tmux_kill_session(target, env=env)
    _sweep_env_snapshots(config.roots.state_root, target.session)
    _resolve_executable(str(baton["host"]), env, action=action)
    tmux_start_session(
        target,
        config=config,
        name=str(baton["name"]),
        cwd=cwd,
        env=env,
        no_loop=no_loop,
    )
    return True


def _refuse_cyclic_tmux_attach(
    target: TmuxTarget, *, env: Mapping[str, str], action: str
) -> None:
    """Refuse an attach that would make the target display one of its own panes."""
    caller_ttys: set[str] = set()
    for fd in (0, 1, 2):
        with contextlib.suppress(OSError):
            caller_ttys.add(os.path.realpath(os.ttyname(fd)))
    caller_socket = env.get("TMUX", "").rsplit(",", 2)[0]
    caller_pane = env.get("TMUX_PANE")
    if not caller_ttys and not (caller_socket and caller_pane):
        return
    caller_socket = os.path.realpath(caller_socket) if caller_socket else ""

    description = f"{action}: cannot attach to baton {target.name!r} (tmux session {target.session!r})"
    panes = _run_tmux(
        target, ["list-panes", "-a", "-F", "#{socket_path}\t#{pane_id}\t#{pane_tty}\t#{session_name}"],
        env=env,
    )
    origins: set[str] = set()
    sessions_by_tty: dict[str, set[str]] = {}
    for line in panes.stdout.splitlines():
        fields = line.split("\t", 3)
        if len(fields) != 4:
            raise PortulaError(f"{description}: invalid tmux pane listing")
        socket_path, pane_id, pane_tty, session = fields
        tty = os.path.realpath(pane_tty) if pane_tty else ""
        if tty:
            sessions_by_tty.setdefault(tty, set()).add(session)
        inherited_pane = pane_id == caller_pane and os.path.realpath(socket_path) == caller_socket
        if tty in caller_ttys or inherited_pane:
            origins.add(session)

    if target.session in origins:
        raise PortulaError(f"{description} from inside that session")
    if not origins:
        return

    # A client whose tty belongs to a pane in A and whose session is B makes A display B.
    clients = _run_tmux(target, ["list-clients", "-F", "#{client_tty}\t#{session_name}"], env=env)
    displays: dict[str, set[str]] = {}
    for line in clients.stdout.splitlines():
        client_tty, separator, session = line.partition("\t")
        if not separator:
            raise PortulaError(f"{description}: invalid tmux client listing")
        for owner in sessions_by_tty.get(os.path.realpath(client_tty), ()):
            displays.setdefault(owner, set()).add(session)

    # Adding an edge from a caller session to the target closes a cycle if the target
    # already reaches that caller. Track visited sessions even if a cycle already exists.
    pending = [target.session]
    visited: set[str] = set()
    while pending:
        session = pending.pop()
        if session in origins:
            raise PortulaError(f"{description}: attaching from {session!r} would create a tmux session cycle")
        if session not in visited:
            visited.add(session)
            pending.extend(displays.get(session, ()))


def tmux_attach(target: TmuxTarget, *, env: Mapping[str, str], action: str) -> int:
    """Attach the current terminal to the isolated session (``TMUX`` unset for nesting)."""
    _refuse_cyclic_tmux_attach(target, env=env, action=action)
    # A server that an earlier release started gets this release's keys. A failure here must not
    # keep anyone from a running coordinator.
    if target.config_path.parent.is_dir():
        with contextlib.suppress(PortulaError):
            write_tmux_conf(target.config_path.parent)
            _run_tmux(target, ["source-file", str(target.config_path)], env=env, check=False)
    try:
        proc = subprocess.run(
            [*target.base_argv(), "attach-session", "-t", f"={target.session}"],
            env=tmux_env(env),
            check=False,
        )
    except OSError as exc:
        raise PortulaError(f"tmux attach-session failed to execute: {exc}") from exc
    return proc.returncode


def repo_label(config: Config) -> str:
    """Return the short repository label shown in the coordinator status bar."""
    return config.roots.capture_root.name or str(config.roots.capture_root)


def precreate_codex_queue(
    *,
    thread_id: str,
    prompt: str,
    cwd: Path,
    env: Mapping[str, str],
    timeout: float = 30.0,
) -> None:
    """Queue a handoff prompt onto an existing Codex thread and request daemon resume."""
    exe = _resolve_executable("codex", env, action="codex queue")
    argv = [exe, *build_codex_queue_argv(thread_id=thread_id, prompt=prompt)[1:]]
    try:
        proc = subprocess.run(
            argv,
            cwd=cwd,
            env=dict(env),
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise PortulaError(f"codex queue timed out after {timeout:g}s") from exc
    except OSError as exc:
        raise PortulaError(f"codex queue failed to execute: {exc}") from exc

    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout).strip() or f"exit {proc.returncode}"
        raise PortulaError(f"codex queue failed (exit {proc.returncode}): {detail}")


def _validate_ls_address(ls_address: str) -> str:
    addr = ls_address.strip()
    if (
        not addr
        or has_control_chars(addr)
        or any(ch.isspace() or ch in "/?#@\\" for ch in addr)
        or ":" not in addr
    ):
        raise PortulaError(
            f"agy pre-create: invalid ANTIGRAVITY_LS_ADDRESS {ls_address!r} (expected host:port)"
        )
    try:
        parsed = urllib.parse.urlsplit(f"http://{addr}")
        hostname = parsed.hostname
        port = parsed.port
    except ValueError as exc:
        raise PortulaError(
            f"agy pre-create: invalid ANTIGRAVITY_LS_ADDRESS {ls_address!r} (expected host:port)"
        ) from exc
    if (
        parsed.username is not None
        or parsed.password is not None
        or not hostname
        or port is None
        or not (1 <= port <= 65535)
        or parsed.path
        or parsed.query
        or parsed.fragment
    ):
        raise PortulaError(
            f"agy pre-create: invalid ANTIGRAVITY_LS_ADDRESS {ls_address!r} (expected host:port)"
        )
    return addr


def precreate_agy_conversation(
    *,
    ls_address: str,
    csrf_token: str,
    name: str,
    role: object,
    prompt: str | None,
    project_id: str | None = None,
    timeout: float = 15.0,
) -> str:
    """Create an Antigravity conversation via local ``ConversationService.CreateConversation``."""
    addr = _validate_ls_address(ls_address)
    token = csrf_token.strip()
    if not token or has_control_chars(token):
        raise PortulaError("agy pre-create: invalid ANTIGRAVITY_CSRF_TOKEN")

    body: dict[str, object] = {
        "title": f"portula coord ({name})",
        "tags": ["portula", str(role)],
    }
    if project_id and project_id.strip():
        body["projectId"] = project_id.strip()
    if prompt:
        body["prompt"] = [{"text": prompt}]

    url = f"http://{addr}/product.v1.ConversationService/CreateConversation"
    req = urllib.request.Request(
        url,
        data=json.dumps(body).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "Connect-Protocol-Version": "1",
            "x-antigravity-csrf-token": token,
        },
        method="POST",
    )
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(req, timeout=timeout) as resp:
            raw_bytes = resp.read()
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace").strip()
        raise PortulaError(
            f"agy pre-create: CreateConversation HTTP {exc.code}: {detail or exc.reason}"
        ) from exc
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise PortulaError(f"agy pre-create: CreateConversation request failed: {exc}") from exc

    try:
        payload = json.loads(raw_bytes.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise PortulaError(f"agy pre-create: invalid JSON from CreateConversation: {exc}") from exc

    conv = payload.get("conversation") if isinstance(payload, dict) else None
    conv_id = conv.get("id") if isinstance(conv, dict) else None
    if not isinstance(conv_id, str) or not conv_id.strip():
        raise PortulaError(
            "agy pre-create: CreateConversation response missing conversation.id"
        )
    return normalize_host_session_id(conv_id, field="conversation.id")



def _attach_hint(name: str) -> str:
    return f"portula attach --name {shlex.quote(name)}"


def _transition_instructions(
    *,
    name: str,
    from_host: str,
    baton: Mapping[str, object],
    managed: bool,
) -> str:
    hint = _attach_hint(name)
    target = str(baton["host"])
    gen = baton["generation"]
    if managed:
        return (
            f"Baton transferred to {target} (baton={name}, generation={gen}). "
            f"Exit this {from_host} TUI cleanly (/exit or Ctrl+D) so `portula coord` launches "
            f"{target} in the same tmux pane (or re-attach later with `{hint}`)."
        )
    return (
        f"Baton transferred to {target} (baton={name}, generation={gen}). "
        f"Attach in your terminal with `{hint}`."
    )


def _conversation_gone(host: str, returncode: int, seconds: float) -> bool:
    """Whether a resume that exited at once means the saved conversation is gone.

    Claude Code and Codex exit with status 1 within seconds when there is no such conversation. Antigravity
    starts a new conversation instead of failing, so its loss cannot be seen here.
    """
    return host in ("claude", "codex") and returncode == 1 and seconds < RESUME_FAILURE_SECONDS


def _still_open_at(store: BatonStore, name: str, generation: int) -> bool:
    """Whether the baton is still open under generation, so that a replacement still belongs to it."""
    current = store.get_baton(name)
    return current is not None and current["status"] != "released" and int(current["generation"]) == generation


def _run_host(run_argv: list[str], *, attach_name: str, cwd: Path, env: Mapping[str, str]) -> tuple[int, float]:
    """Run the host in the foreground; return its status and how long it ran."""
    started = time.monotonic()
    try:
        proc = subprocess.run(run_argv, cwd=cwd, env=dict(env), check=False)
    except OSError as exc:
        raise PortulaError(f"attach: failed to execute {attach_name!r}: {exc}") from exc
    return proc.returncode, time.monotonic() - started


def run_coord_loop(
    *,
    store: BatonStore,
    config: Config,
    name: str,
    env: Mapping[str, str],
    loop: bool = True,
    now: str | None = None,
    status_stream: TextIO | None = None,
    tmux_target: TmuxTarget | None = None,
    max_switches: int = 100,
) -> dict[str, object]:
    """Run the baton holder's TUI in this terminal (the tmux pane), switching on handoffs."""
    norm_name = normalize_baton_name(name)
    attachments: list[dict[str, object]] = []
    exited_reason = "exited"
    repo = repo_label(config)

    for _ in range(max_switches + 1):
        baton = store.get_baton(norm_name)
        if baton is None or baton["status"] == "released":
            if not attachments:
                raise PortulaError(
                    f"attach: no active or pending coordinator baton for {norm_name!r}; "
                    f"start one with `portula coord --name {shlex.quote(norm_name)}`"
                )
            exited_reason = "released"
            break

        attached_gen = int(baton["generation"])
        host = str(baton["host"])
        prompt_to_send = str(baton["pending_prompt"]) if baton["pending_prompt"] is not None else None
        child_env = build_child_env(baton, state_root=config.roots.state_root, base_env=env)

        if host not in ("claude", "codex", "agy"):
            raise PortulaError(f"attach: unsupported host {host!r}")
        # A successor starts where the baton did. Check before the prompt is consumed.
        cwd = require_start_dir(baton, action="attach")
        # Resolve executable BEFORE mutating baton status, clearing pending_prompt, or minting a UUID.
        exe = _resolve_executable(host, child_env, action="attach")
        # Asked at every launch, since Codex may have been updated while the pane was open.
        codex_alone = host == "codex" and codex_runs_alone(child_env)

        try:
            new_sid: str | None = None
            if host == "claude" and baton["session_id"] is None:
                new_sid = str(uuid.uuid4())
            # Resume the baton's conversation, unless a new one is minted for it here.
            resumed = new_sid is None and baton["session_id"] is not None
            if (
                new_sid is not None
                or baton["status"] == "pending_launch"
                or baton["pending_prompt"] is not None
            ):
                baton = store.activate_baton(
                    name=norm_name,
                    expected_generation=attached_gen,
                    session_id=new_sid,
                    clear_pending_prompt=True,
                    now=now,
                )
                child_env = build_child_env(
                    baton, state_root=config.roots.state_root, base_env=env
                )
        except PortulaError as exc:
            if loop and "generation conflict" in str(exc):
                latest = store.get_baton(norm_name)
                if (
                    latest is not None
                    and int(latest["generation"]) > attached_gen
                    and latest["status"] != "released"
                ):
                    continue
            raise

        launch_baton = {**baton, "pending_prompt": prompt_to_send}
        if new_sid is not None:
            launch_baton["session_id"] = None
        attach_argv = build_host_argv(
            launch_baton, claude_session_id=new_sid, codex_alone=codex_alone
        )

        if tmux_target is not None:
            # Best-effort: a tmux timeout must not strand the baton without a running host.
            try:
                tmux_set_status(tmux_target, repo=repo, baton=baton, env=env)
            except PortulaError as exc:
                if status_stream is not None:
                    status_stream.write(f"[portula coord] status bar not updated: {exc}\n")
        if status_stream is not None:
            status_stream.write(
                "[portula coord] "
                + _status_body(
                    repo=repo, name=norm_name, generation=attached_gen, host=host, role=baton["role"]
                )
                + "\n"
            )
            status_stream.flush()

        returncode, seconds = _run_host([exe, *attach_argv[1:]], attach_name=attach_argv[0], cwd=cwd, env=child_env)
        attachments.append(
            {
                "generation": attached_gen,
                "host": host,
                "session_id": baton["session_id"],
                "launch_mode": baton["launch_mode"],
                "argv": attach_argv,
                "returncode": returncode,
            }
        )
        # A handoff or release may have landed while the resume failed: then the loop follows the baton.
        if resumed and _conversation_gone(host, returncode, seconds) and _still_open_at(store, norm_name, attached_gen):
            # One replacement with the same prompt. The saved ID stays on the baton until the replacement
            # has really started (Claude Code), or until the hook of a Codex replacement records a new one.
            gone_sid = str(baton["session_id"])
            fresh_sid = str(uuid.uuid4()) if host == "claude" else None
            if status_stream is not None:
                status_stream.write(
                    f"[portula coord] saved conversation {gone_sid} could not be reopened; "
                    f"starting a new {host} conversation\n"
                )
                status_stream.flush()
            if tmux_target is not None:
                try:
                    tmux_set_status(tmux_target, repo=repo, baton=baton, env=env, note=NOT_REOPENED_NOTE)
                except PortulaError as exc:
                    if status_stream is not None:
                        status_stream.write(f"[portula coord] status bar not updated: {exc}\n")
            launch_baton = {**baton, "pending_prompt": prompt_to_send, "session_id": None}
            child_env = build_child_env(launch_baton, state_root=config.roots.state_root, base_env=env)
            attach_argv = build_host_argv(launch_baton, claude_session_id=fresh_sid, codex_alone=codex_alone)
            returncode, seconds = _run_host(
                [exe, *attach_argv[1:]], attach_name=attach_argv[0], cwd=cwd, env=child_env
            )
            attachments.append(
                {
                    "generation": attached_gen,
                    "host": host,
                    "session_id": fresh_sid,
                    "launch_mode": baton["launch_mode"],
                    "argv": attach_argv,
                    "returncode": returncode,
                }
            )
            if host == "claude" and not _conversation_gone(host, returncode, seconds):
                # It really started, and portula chose its ID: the new ID replaces the saved one, unless
                # the hook has recorded another one meanwhile, which then stays.
                store.replace_baton_session(
                    name=norm_name,
                    expected_generation=attached_gen,
                    expected_session_id=gone_sid,
                    session_id=fresh_sid,
                    now=now,
                )

        latest = store.get_baton(norm_name)
        if latest is None or latest["status"] == "released":
            exited_reason = "released"
            break
        if int(latest["generation"]) > attached_gen:
            if not loop:
                exited_reason = "handoff_pending_no_loop"
                break
            if status_stream is not None:
                status_stream.write(
                    f"[portula coord] switching baton {norm_name!r} "
                    f"(gen {attached_gen} -> {latest['generation']}): "
                    f"{host} -> {latest['host']}\n"
                )
                status_stream.flush()
            continue

        exited_reason = "exited"
        break
    else:
        raise PortulaError(
            f"attach: exceeded maximum consecutive handoff switches ({max_switches}) "
            f"for baton {norm_name!r}"
        )

    if tmux_target is not None and exited_reason in ("exited", "released"):
        # Close any sibling org-chart split pane with the session on permanent exit or release.
        with contextlib.suppress(PortulaError):
            tmux_kill_session(tmux_target, env=env)
    final_baton = store.get_baton(norm_name)
    attach_hint = (
        _attach_hint(norm_name)
        if final_baton is not None and final_baton["status"] != "released"
        else None
    )
    return {
        "name": norm_name,
        "attachments": attachments,
        "exited_reason": exited_reason,
        "baton": final_baton,
        "attach_hint": attach_hint,
    }


def _final_attach_result(
    store: BatonStore, name: str, target: TmuxTarget, *, env: Mapping[str, str]
) -> dict[str, object]:
    final_baton = store.get_baton(name)
    alive = tmux_session_state(target, env=env) != "absent"
    return {
        "baton": final_baton,
        "session_running": alive,
        "attach_hint": (
            _attach_hint(name)
            if final_baton is not None and final_baton["status"] != "released"
            else None
        ),
    }


def _check_reattach(
    baton: Mapping[str, object],
    *,
    host: str | None,
    has_prompt: bool,
    parent_name: str | None = None,
    role: str | None = None,
) -> None:
    """Refuse options that only apply to a new baton while this one is open."""
    holder = (
        f"coord: baton {baton['name']!r} is already active or pending on "
        f"{baton['host']} (generation {baton['generation']}); "
    )
    if host is not None and host != baton["host"]:
        raise PortulaError(
            f"{holder}omit --host to re-attach, pass --force-new to override, or run "
            f"`portula handoff --name {shlex.quote(str(baton['name']))} --to {host}`"
        )
    if has_prompt:
        raise PortulaError(
            f"{holder}omit --prompt to re-attach or pass --force-new to start a new baton"
        )
    if parent_name is not None and parent_name != baton.get("parent_name"):
        raise PortulaError(
            f"{holder}omit --parent to re-attach or pass --force-new to override"
        )
    if role is not None and role != baton["role"]:
        raise PortulaError(
            f"{holder}its role is {baton['role']}: omit --role to re-attach or pass --force-new "
            "to override"
        )


def coord_start(
    *,
    store: BatonStore,
    config: Config,
    name: str,
    host: str | None = None,
    role: str | None = None,
    parent: str | None = None,
    prompt: str | None = None,
    no_attach: bool = False,
    force_new: bool = False,
    cwd: Path,
    env: Mapping[str, str],
    now: str | None = None,
) -> dict[str, object]:
    """Start or re-attach a single-baton coordinator inside its isolated tmux session."""
    norm_name = normalize_baton_name(name)
    norm_role = (
        normalize_role(role, field="--role", allowed=COORDINATOR_ROLES) if role is not None else None
    )
    norm_host = normalize_host(host, field="--host") if host is not None else None
    norm_parent = normalize_baton_name(parent, field="--parent") if parent is not None else None
    if norm_parent == norm_name:
        raise PortulaError(f"coord: baton {norm_name!r} cannot be its own parent")
    norm_prompt = normalize_prompt(prompt, field="--prompt") if prompt is not None else None
    state_root = config.roots.state_root
    for command in ("agr", "howhard"):
        if shutil.which(command, path=env.get("PATH", "")) is None:
            raise PortulaError(
                f"coord: required executable {command!r} was not found on PATH; "
                "run gardenia host setup or install agroute and howhard on PATH"
            )
    target = resolve_tmux_target(state_root=state_root, name=norm_name, env=env, action="coord")

    def reattachable() -> dict[str, object] | None:
        try:
            found = store.get_baton(norm_name)
        except DamagedBatonError:
            if force_new:
                return None
            raise
        if found is None or found["status"] == "released" or force_new:
            return None
        _check_reattach(
            found,
            host=norm_host,
            has_prompt=norm_prompt is not None,
            parent_name=norm_parent,
            role=norm_role,
        )
        return found

    baton = reattachable()
    action = "reattach"
    quota_selection: dict[str, object] | None = None
    if baton is not None:
        started = ensure_tmux_session(target, baton=baton, config=config, env=env, action="coord")
    else:
        # A new baton belongs to this folder, so both must be known before anything is recorded.
        repository = config.roots.repository()
        if norm_host is not None:
            selected_host = norm_host
        else:
            config_dir = config.config_path.parent if config.config_path is not None else None
            snapshot = fetch_usage_snapshot(
                config.coord, config_dir=config_dir, cwd=cwd, env=env
            )
            selected_host, quota_selection = select_initial_host(snapshot, coord=config.coord)

        # Fail closed before mutating the baton when the host TUI cannot launch.
        _resolve_executable(selected_host, env, action="coord")
        store.create()
        with _session_start_lock(state_root, norm_name):
            # Another caller may have started this baton while we chose a host or waited.
            baton = reattachable()
            if baton is not None:
                quota_selection = None
            else:
                # A session left over from a replaced or released baton must not adopt the new one.
                # Its loop follows any newer generation it can see (and would consume the pending
                # prompt), so it is killed before the new generation is committed.
                tmux_kill_session(target, env=env)
                baton, audit = store.start_baton(
                    name=norm_name,
                    host=selected_host,
                    start_dir=cwd,
                    start_repository=repository,
                    parent_name=norm_parent,
                    role=norm_role,
                    launch_mode="tmux",
                    status="pending_launch",
                    pending_prompt=norm_prompt,
                    force_new=force_new,
                    now=now,
                )
                action = "override" if audit["trigger"] == "attach-override" else "created"
            started = _start_session_locked(
                target, baton=baton, config=config, env=env, action="coord"
            )
    result: dict[str, object] = {
        "format": "portula-coord-v1",
        "action": action,
        "attached": False,
        "name": norm_name,
        "baton": baton,
        "attach_plan": build_attach_plan(baton, state_root=state_root, env=env),
        "tmux": target.to_dict(started=started),
        "attach_hint": _attach_hint(norm_name),
        "quota_selection": quota_selection,
    }
    if no_attach:
        return result

    returncode = tmux_attach(target, env=env, action="coord")
    if returncode != 0:
        raise PortulaError(f"coord: tmux attach-session exited with status {returncode}")
    return {**result, "attached": True, **_final_attach_result(store, norm_name, target, env=env)}


def coord_attach(
    *,
    store: BatonStore,
    config: Config,
    name: str,
    no_loop: bool = False,
    print_only: bool = False,
    env: Mapping[str, str],
) -> dict[str, object]:
    """Attach to (or recreate from the persisted baton) the baton's tmux session."""
    norm_name = normalize_baton_name(name)
    target = resolve_tmux_target(
        state_root=config.roots.state_root, name=norm_name, env=env, action="attach"
    )
    baton = store.get_baton(norm_name)
    if baton is None or baton["status"] == "released":
        raise PortulaError(
            f"attach: no active or pending coordinator baton for {norm_name!r}; "
            f"start one with `portula coord --name {shlex.quote(norm_name)}`"
        )
    plan = build_attach_plan(baton, state_root=config.roots.state_root, env=env)
    result: dict[str, object] = {
        "format": "portula-attach-v1",
        "name": norm_name,
        "baton": baton,
        "argv": target.attach_argv(),
        "command": shlex.join(target.attach_argv()),
        "host_argv": plan["argv"],
        "host_command": plan["command"],
        "env": plan["env"],
        "tmux": target.to_dict(),
        "attached": False,
    }
    if print_only:
        return result

    started = ensure_tmux_session(
        target, baton=baton, config=config, env=env, action="attach", no_loop=no_loop
    )
    returncode = tmux_attach(target, env=env, action="attach")
    if returncode != 0:
        raise PortulaError(f"attach: tmux attach-session exited with status {returncode}")
    return {
        **result,
        "attached": True,
        "tmux": target.to_dict(started=started),
        **_final_attach_result(store, norm_name, target, env=env),
    }


def handoff_check(
    *,
    store: BatonStore,
    config: Config,
    name: str,
    expected_generation: int | None = None,
    force: bool = False,
    cwd: Path,
    env: Mapping[str, str],
    now: str | None = None,
) -> dict[str, object]:
    """Run a read-only quota, hysteresis, and cooldown evaluation for *name*."""
    norm_name = normalize_baton_name(name)
    norm_gen = (
        normalize_generation(expected_generation) if expected_generation is not None else None
    )
    baton = store.get_baton(norm_name)
    if baton is None or baton["status"] == "released":
        raise PortulaError(
            f"handoff --check: no active coordinator baton for {norm_name!r}"
        )
    _, _, managed_gen = detect_caller_identity(env, name=norm_name)
    effective_gen = norm_gen if norm_gen is not None else managed_gen
    if effective_gen is not None and int(baton["generation"]) != effective_gen:
        raise PortulaError(
            f"handoff --check: generation conflict for baton {norm_name!r}: "
            f"expected {effective_gen}, found {baton['generation']} (held by {baton['host']})"
        )

    config_dir = config.config_path.parent if config.config_path is not None else None
    snapshot = fetch_usage_snapshot(
        config.coord, config_dir=config_dir, cwd=_quota_folder(baton, cwd), env=env
    )
    evaluation = evaluate_handoff(
        snapshot,
        active_host=str(baton["host"]),
        coord=config.coord,
        last_handoff_at=(
            str(baton["last_handoff_at"]) if baton["last_handoff_at"] is not None else None
        ),
        now=now,
        force=force,
    )
    return {
        "format": "portula-handoff-check-v1",
        "name": norm_name,
        "generation": baton["generation"],
        "baton_status": baton["status"],
        **evaluation,
    }


def handoff_execute(
    *,
    store: BatonStore,
    config: Config,
    name: str,
    to_host: str | None = None,
    auto: bool = False,
    prompt: str | None = None,
    reason: str | None = None,
    expected_generation: int | None = None,
    resume_session_id: str | None = None,
    pre_create: bool = False,
    force: bool = False,
    cwd: Path,
    env: Mapping[str, str],
    now: str | None = None,
) -> dict[str, object]:
    """Transfer an active coordinator baton explicitly (``--to``) or automatically (``--auto``)."""
    norm_name = normalize_baton_name(name)
    if bool(to_host is not None) == bool(auto):
        raise PortulaError("handoff: specify exactly one of --to or --auto")
    norm_prompt = normalize_prompt(prompt, field="--prompt") if prompt is not None else None
    norm_reason = normalize_reason(reason, field="--reason") if reason is not None else None
    norm_resume = (
        normalize_host_session_id(resume_session_id, field="--resume-session-id")
        if resume_session_id is not None
        else None
    )
    norm_expected = (
        normalize_generation(expected_generation) if expected_generation is not None else None
    )

    baton = store.get_baton(norm_name)
    if baton is None or baton["status"] == "released":
        raise PortulaError(f"handoff: no active coordinator baton for {norm_name!r}")

    caller_host, caller_sid, managed_gen = detect_caller_identity(env, name=norm_name)
    caller_role = detect_caller_role(env)
    cas_generation = (
        norm_expected
        if norm_expected is not None
        else (managed_gen if managed_gen is not None else int(baton["generation"]))
    )

    if int(baton["generation"]) != cas_generation:
        raise PortulaError(
            f"handoff: generation conflict for baton {norm_name!r}: "
            f"expected {cas_generation}, found {baton['generation']} (held by {baton['host']})"
        )
    if caller_role is not None and caller_role != baton["role"]:
        raise PortulaError(
            f"handoff: caller role {caller_role!r} cannot transfer or release "
            f"coordinator baton for {norm_name!r}"
        )
    if caller_role is not None and managed_gen is None:
        raise PortulaError(
            f"handoff: this {caller_role} is not the coordinator that `portula coord` started "
            f"for baton {norm_name!r}; run this command in that coordinator or in a plain terminal"
        )
    if caller_host is not None and caller_host != baton["host"]:
        raise PortulaError(
            f"handoff: caller host {caller_host!r} does not hold "
            f"baton {norm_name!r} (held by {baton['host']!r})"
        )
    origin = _caller_origin(
        env, name=norm_name, baton_role=baton["role"], managed_generation=managed_gen
    )
    if (
        baton["session_id"] is not None
        and caller_sid is not None
        and caller_sid != baton["session_id"]
        and origin != "launched"  # it has another session ID after `/clear`
    ):
        caller_label = f"{caller_host}:{caller_sid}" if caller_host is not None else repr(caller_sid)
        raise PortulaError(
            f"handoff: caller session {caller_label} does not hold "
            f"baton {norm_name!r} (held by {baton['host']}:{baton['session_id']})"
        )
    if caller_sid is not None:
        same_host_session = store.get_session(host=str(baton["host"]), session_id=caller_sid)
        if same_host_session is not None and not same_host_session["baton_holder"]:
            raise PortulaError(
                f"handoff: caller session {baton['host']}:{caller_sid} has delegated role "
                f"{same_host_session['role']!r} and cannot transfer or release coordinator baton "
                f"for baton {norm_name!r}"
            )
        if baton["session_id"] is None and managed_gen is None:
            raise PortulaError(
                f"handoff: caller session {baton['host']}:{caller_sid} is not the coordinator that "
                f"`portula coord` started for baton {norm_name!r}; run this command in that "
                "coordinator or in a plain terminal"
            )
        if same_host_session is None and caller_host is None:
            snap = store.snapshot()
            for row in snap.sessions:
                if row["session_id"] == caller_sid and row["host"] != baton["host"]:
                    raise PortulaError(
                        f"handoff: caller session {row['host']}:{caller_sid} does not hold "
                        f"baton {norm_name!r} (held by {baton['host']!r})"
                    )

    check_result: dict[str, object] | None = None
    if auto:
        config_dir = config.config_path.parent if config.config_path is not None else None
        snapshot = fetch_usage_snapshot(
            config.coord, config_dir=config_dir, cwd=_quota_folder(baton, cwd), env=env
        )
        check_result = evaluate_handoff(
            snapshot,
            active_host=str(baton["host"]),
            coord=config.coord,
            last_handoff_at=(
                str(baton["last_handoff_at"]) if baton["last_handoff_at"] is not None else None
            ),
            now=now,
            force=force,
        )
        if not check_result["should_handoff"]:
            return {
                "format": "portula-handoff-v1",
                "handed_off": False,
                "status": check_result["decision"],
                "name": norm_name,
                "baton": baton,
                "check": check_result,
            }
        target_host = str(check_result["recommended_target"])
        trigger = "low-credit"
        if norm_reason is None:
            norm_reason = "; ".join(str(r) for r in check_result["active_reasons"])
    else:
        assert to_host is not None
        target_host = normalize_host(to_host, field="--to")
        trigger = "manual"

    # A successor that cannot start would strand the baton. 0.1.0 recorded no folder, and its
    # running pane starts the successor itself.
    successor_dir = cwd if baton["start_dir"] is None else require_start_dir(baton, action="handoff")
    from_host = str(baton["host"])
    next_gen = cas_generation + 1
    pre_baton_preview: dict[str, object] = {
        "name": norm_name,
        "role": baton["role"],
        "generation": next_gen,
        "host": target_host,
        "session_id": norm_resume,
    }
    pre_env = build_child_env(
        pre_baton_preview, state_root=config.roots.state_root, base_env=env
    )

    if norm_resume is not None:
        # Before any pre-create queues or creates anything; handoff_baton checks it again in its transaction.
        store.check_resume_conversation(name=norm_name, host=target_host, session_id=norm_resume)
    to_session_id: str | None = norm_resume
    pending_prompt: str | None = norm_prompt
    pre_created = False
    pre_create_skipped_reason: str | None = None

    if target_host == "claude":
        launch_mode = "tmux"
        if pre_create:
            pre_create_skipped_reason = (
                "claude successors launch directly in the portula coord tmux pane"
            )
    elif target_host == "codex":
        if pre_create:
            if codex_runs_alone(pre_env):
                launch_mode = "tmux"
                pre_create_skipped_reason = (
                    "codex queue needs Codex's shared background server, which coordinators do not "
                    "use; the pane delivers the prompt when it starts codex"
                )
            elif norm_resume is not None and norm_prompt is not None:
                precreate_codex_queue(
                    thread_id=norm_resume,
                    prompt=norm_prompt,
                    cwd=successor_dir,
                    env=pre_env,
                )
                launch_mode = "codex-queue"
                to_session_id = norm_resume
                pending_prompt = None
                pre_created = True
            else:
                launch_mode = "tmux"
                pre_create_skipped_reason = (
                    "codex pre-create requires both --resume-session-id and a prompt"
                )
        else:
            launch_mode = "tmux"
    elif target_host == "agy":
        if pre_create:
            if norm_resume is not None:
                launch_mode = "tmux"
                pre_create_skipped_reason = (
                    "--resume-session-id was specified; preserving existing conversation for "
                    "`agy -r` instead of creating a new conversation"
                )
            else:
                ls_addr = env.get("ANTIGRAVITY_LS_ADDRESS", "").strip()
                csrf = env.get("ANTIGRAVITY_CSRF_TOKEN", "").strip()
                if ls_addr and csrf:
                    to_session_id = precreate_agy_conversation(
                        ls_address=ls_addr,
                        csrf_token=csrf,
                        name=norm_name,
                        role=baton["role"],
                        prompt=norm_prompt,
                        project_id=env.get("ANTIGRAVITY_PROJECT_ID"),
                    )
                    launch_mode = "agy-ls"
                    pending_prompt = None
                    pre_created = True
                else:
                    launch_mode = "tmux"
                    pre_create_skipped_reason = (
                        "ANTIGRAVITY_LS_ADDRESS and ANTIGRAVITY_CSRF_TOKEN are not set; "
                        "successor launches via agy -i on attach"
                    )
        else:
            launch_mode = "tmux"
    else:
        raise PortulaError(f"handoff: unsupported target host {target_host!r}")

    new_baton, audit_row, released_sessions = store.handoff_baton(
        name=norm_name,
        to_host=target_host,
        to_session_id=to_session_id,
        launch_mode=launch_mode,
        pending_prompt=pending_prompt,
        trigger=trigger,
        reason=norm_reason,
        expected_generation=cas_generation,
        caller_host=caller_host,
        caller_session_id=caller_sid,
        caller_role=caller_role,
        caller_managed=managed_gen is not None,
        caller_launched=origin == "launched",
        now=now,
    )

    plan = build_attach_plan(new_baton, state_root=config.roots.state_root, env=env)
    managed = (
        env.get("PORTULA_COORD_MANAGED") == "1"
        and env.get("PORTULA_BATON_NAME") == norm_name
    )
    instructions = _transition_instructions(
        name=norm_name,
        from_host=from_host,
        baton=new_baton,
        managed=managed,
    )

    return {
        "format": "portula-handoff-v1",
        "handed_off": True,
        "status": "handed_off",
        "name": norm_name,
        "trigger": trigger,
        "pre_created": pre_created,
        "pre_create_skipped_reason": pre_create_skipped_reason,
        "baton": new_baton,
        "handoff": audit_row,
        "released_sessions": released_sessions,
        "attach_plan": plan,
        "attach_hint": _attach_hint(norm_name),
        "instructions": instructions,
        "check": check_result,
    }


def handoff_release(
    *,
    store: BatonStore,
    name: str,
    expected_generation: int | None = None,
    reason: str | None = None,
    env: Mapping[str, str],
    now: str | None = None,
) -> dict[str, object]:
    """Release an active coordinator baton cleanly when its work is finished."""
    norm_name = normalize_baton_name(name)
    caller_host, caller_sid, managed_gen = detect_caller_identity(env, name=norm_name)
    caller_role = detect_caller_role(env)
    current = store.get_baton(norm_name)
    origin = _caller_origin(
        env,
        name=norm_name,
        baton_role=current["role"] if current is not None else None,
        managed_generation=managed_gen,
    )
    cas_generation = expected_generation if expected_generation is not None else managed_gen
    baton, released_sessions = store.release_baton(
        name=norm_name,
        expected_generation=cas_generation,
        caller_host=caller_host,
        caller_session_id=caller_sid,
        caller_role=caller_role,
        caller_managed=managed_gen is not None,
        caller_launched=origin == "launched",
        reason=reason,
        now=now,
    )
    return {
        "format": "portula-handoff-release-v1",
        "released": True,
        "name": norm_name,
        "baton": baton,
        "released_sessions": released_sessions,
    }


__all__ = [
    "STATUS_RIGHT",
    "TmuxTarget",
    "build_attach_plan",
    "build_baton_env_vars",
    "build_child_env",
    "build_codex_queue_argv",
    "build_coord_run_argv",
    "build_host_argv",
    "claude_session_title",
    "codex_runs_alone",
    "coord_attach",
    "coord_start",
    "detect_caller_identity",
    "detect_caller_role",
    "ensure_tmux_session",
    "format_status_left",
    "handoff_check",
    "handoff_execute",
    "handoff_release",
    "load_env_snapshot",
    "old_store_notices",
    "precreate_agy_conversation",
    "precreate_codex_queue",
    "require_start_dir",
    "resolve_tmux_target",
    "resolve_baton_name",
    "run_coord_loop",
    "tmux_attach",
    "tmux_conf_text",
    "tmux_env",
    "tmux_kill_session",
    "tmux_session_name",
    "tmux_session_state",
    "tmux_session_states",
    "tmux_set_status",
    "tmux_socket_name",
    "write_env_snapshot",
    "write_tmux_conf",
]
