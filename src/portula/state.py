"""Worktree-aware project capture roots and durable state store identity."""

from collections.abc import Callable, Iterator, Mapping
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
import fcntl
import json
import os
from pathlib import Path
import re
import secrets
import subprocess
from typing import TypeVar

from .files import atomic_write, refuse_symlink
from .validation import PortulaError

PROJECT_FORMAT = "portula-project-v1"
STORE_FORMAT = "portula-store-v1"
DATABASE_NAME = "portula.sqlite3"
COORD_START_LOCK_NAME = "coord-start.lock"
_HEX32_RE = re.compile(r"^[0-9a-f]{32}$")
_T = TypeVar("_T")

# Lock files may exist in an unclaimed store, but are not evidence that a directory is a store.
_LOCK_ENTRIES: frozenset[str] = frozenset(
    {"portula-project.lock", "store.lock", COORD_START_LOCK_NAME}
)

KNOWN_STORE_ENTRIES: frozenset[str] = frozenset(
    {
        DATABASE_NAME,
        f"{DATABASE_NAME}-wal",
        f"{DATABASE_NAME}-shm",
        f"{DATABASE_NAME}-journal",
        "store.json",
        "portula-project.json",
        *_LOCK_ENTRIES,
    }
)


@dataclass
class StateRoots:
    """Resolved project capture root, state root, and project identity files."""

    capture_root: Path
    state_root: Path
    identity_path: Path
    project_identity: str
    git_common_dir: Path | None

    @property
    def database_path(self) -> Path:
        return self.state_root / DATABASE_NAME


def _check_non_symlink_path(raw_path: Path, *, label: str = "state") -> Path:
    """Reject symlinks in lexical prefixes, including those traversed before `..`."""
    abs_path = raw_path if raw_path.is_absolute() else Path.cwd() / raw_path
    for component in (*reversed(abs_path.parents), abs_path):
        refuse_symlink(component, label=label)
    return abs_path.resolve()


def _git_environment(root: Path, env: Mapping[str, str] | None) -> dict[str, str]:
    git_env = dict(os.environ if env is None else env)
    # Anchor relative overrides before Git changes directory during discovery.
    for name in ("GIT_DIR", "GIT_COMMON_DIR"):
        if raw := git_env.get(name):
            git_env[name] = str(_check_non_symlink_path(root / raw))
    return git_env


def _git_pointer_target(path: Path, *, prefix: str = "") -> Path:
    try:
        line = os.fsdecode(path.read_bytes().rstrip(b"\r\n"))
    except OSError as exc:
        raise PortulaError(f"state: cannot read Git metadata at {path}: {exc}") from exc
    target = line.removeprefix(prefix)
    if not line.startswith(prefix) or not target or "\0" in target:
        raise PortulaError(f"state: invalid Git metadata pointer at {path}")
    return _check_non_symlink_path(path.parent / target)


def _check_git_indirections(base: Path, git_env: Mapping[str, str]) -> None:
    """Inspect the paths in Git's metadata files before rev-parse resolves them."""
    if raw_gitdir := git_env.get("GIT_DIR"):
        gitdir = Path(raw_gitdir)
    else:
        for ancestor in (base, *base.parents):
            gitdir = _check_non_symlink_path(ancestor / ".git")
            if gitdir.exists():
                break
        else:
            return

    if gitdir.is_file():
        gitdir = _git_pointer_target(gitdir, prefix="gitdir: ")
    commondir = _check_non_symlink_path(gitdir / "commondir")
    if commondir.is_file():
        _git_pointer_target(commondir)


def git_path(root: Path, option: str, *, env: Mapping[str, str] | None = None) -> Path | None:
    """Resolve a path returned by ``git rev-parse <option>`` or return ``None``."""
    try:
        result = subprocess.run(
            ["git", "--no-optional-locks", "-C", str(root), "rev-parse", option],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
            env=env,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if result.returncode != 0:
        return None
    output = result.stdout.strip()
    if not output:
        return None
    return _check_non_symlink_path(root / output)


def find_project_roots(
    start_dir: Path | str | None = None, *, env: Mapping[str, str] | None = None,
) -> tuple[Path, Path | None]:
    """Return ``(capture_root, git_common_dir)`` for *start_dir* (default cwd)."""
    base = _check_non_symlink_path(Path(start_dir) if start_dir is not None else Path.cwd())
    git_env = _git_environment(base, env)
    _check_git_indirections(base, git_env)
    common = git_path(base, "--git-common-dir", env=git_env)
    if common is not None:
        toplevel = git_path(base, "--show-toplevel", env=git_env)
        capture_root = toplevel if toplevel is not None else base
        refuse_symlink(capture_root / ".git", label="state")
        return capture_root, common
    return base, None




@contextmanager
def store_locked(raw_store: Path, capture_root: Path, *, write: bool = False) -> Iterator[Path]:
    """Lock the store before inspecting it; readers never create directories or locks.

    Writers take this lock before the project identity lock, including when distinct
    projects race to claim one override. Keep it until SQLite initialization commits.
    """
    store = _check_non_symlink_path(raw_store)
    if capture_root.resolve().is_relative_to(store):
        raise PortulaError("state: directory must not equal or contain the project capture root")
    if write:
        store.mkdir(parents=True, exist_ok=True)
    if store.exists() and not store.is_dir():
        raise PortulaError(f"state: expected a directory at {store}")
    lock_path = store / "store.lock"
    refuse_symlink(lock_path, label="state")
    if not write and not lock_path.exists():
        yield store
        return
    with lock_path.open("a+b" if write else "rb") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX if write else fcntl.LOCK_SH)
        try:
            yield store
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


@contextmanager
def _consistent_read(
    lock_paths: tuple[Path, ...], read: Callable[[ExitStack], _T]
) -> Iterator[_T]:
    """Yield ``read(stack)`` from a pass that no first writer overlapped.

    Readers skip a lock file that does not exist yet. Writers create each lock file before
    changing anything it guards and never delete it, so a lockless pass is valid only if
    the files it found absent are still absent afterwards. Otherwise its result *or error*
    is discarded and the pass reruns, now waiting on the lock that appeared.

    Locks that *read* enters on *stack* stay held for the ``with`` body.
    """
    # Every retry finds at least one more lock file present than the pass before it.
    for _ in range(len(lock_paths) + 1):
        absent = [path for path in lock_paths if not os.path.lexists(path)]
        with ExitStack() as stack:
            try:
                result = read(stack)
            except (PortulaError, OSError):
                if not any(map(os.path.lexists, absent)):
                    raise
                continue
            if any(map(os.path.lexists, absent)):
                continue
            yield result
            return
    raise PortulaError("state: lock files kept changing during a read; retry the command")


def validate_store_dir(raw_store: Path, capture_root: Path, *, locked: bool = False) -> Path:
    """Validate *raw_store* as a safe portula state directory and return its resolved path."""
    if not locked:
        def read(stack: ExitStack) -> Path:
            store = stack.enter_context(store_locked(raw_store, capture_root))
            return validate_store_dir(store, capture_root, locked=True)

        lock_path = _check_non_symlink_path(raw_store) / "store.lock"
        with _consistent_read((lock_path,), read) as store:
            return store
    store = _check_non_symlink_path(raw_store, label="state")
    resolved_capture = capture_root.resolve()
    if resolved_capture.is_relative_to(store):
        raise PortulaError("state: directory must not equal or contain the project capture root")
    if not store.exists():
        return store
    if not store.is_dir():
        raise PortulaError(f"state: expected a directory at {store}")
    names = {entry.name for entry in store.iterdir()}
    temporary_names = {
        name for name in names if "store.lock" in names and re.fullmatch(
            r"\.(?:store|portula-project)\.json\.[^.]+\.tmp", name
        )
    }
    meaningful = names - _LOCK_ENTRIES - temporary_names
    if meaningful and not (meaningful & (KNOWN_STORE_ENTRIES - _LOCK_ENTRIES)):
        raise PortulaError(f"state: refusing unrelated existing directory {store}")
    if DATABASE_NAME in names and "store.json" not in names:
        raise PortulaError(f"state: refusing unclaimed store at {store} (missing store.json)")
    for entry_name in sorted(names & KNOWN_STORE_ENTRIES):
        refuse_symlink(store / entry_name, label="state")
    # Familiar filenames alone are insufficient evidence of a portula store.
    read_store_project(store)
    read_identity(store / "portula-project.json")
    return store


def read_identity(identity_path: Path) -> str:
    """Read the 32-hex project identity from *identity_path*, or return ``""`` if absent."""
    refuse_symlink(identity_path, label="state")
    if not identity_path.exists():
        return ""
    try:
        value = json.loads(identity_path.read_bytes())
    except (OSError, ValueError, UnicodeError) as exc:
        raise PortulaError(f"state: invalid project identity at {identity_path}") from exc
    if (
        not isinstance(value, dict)
        or set(value) != {"format", "id"}
        or value["format"] != PROJECT_FORMAT
        or not isinstance(value["id"], str)
        or not _HEX32_RE.fullmatch(value["id"])
    ):
        raise PortulaError(f"state: invalid project identity at {identity_path}")
    return value["id"]


def read_store_project(state_root: Path) -> str | None:
    """Read the claiming project ID from ``<state_root>/store.json`` if present."""
    store_json = state_root / "store.json"
    refuse_symlink(store_json, label="state")
    if not store_json.exists():
        return None
    try:
        value = json.loads(store_json.read_bytes())
    except (OSError, ValueError, UnicodeError) as exc:
        raise PortulaError(f"state: invalid store identity at {store_json}") from exc
    if (
        not isinstance(value, dict)
        or set(value) != {"format", "project"}
        or value["format"] != STORE_FORMAT
        or not isinstance(value["project"], str)
        or not _HEX32_RE.fullmatch(value["project"])
    ):
        raise PortulaError(f"state: invalid store identity at {store_json}")
    return value["project"]


def check_identity(roots: StateRoots) -> None:
    """Verify that *roots.state_root* belongs to *roots.capture_root* (or is unclaimed)."""
    # Read in the reverse of claim()'s write order, so seeing its store.json
    # guarantees seeing the identity it wrote first.
    store_project = read_store_project(roots.state_root)
    identity = read_identity(roots.identity_path)
    if roots.project_identity and roots.project_identity != identity:
        raise PortulaError("state: this project's identity changed or is missing")
    roots.project_identity = identity
    if store_project is not None and store_project != identity:
        raise PortulaError(
            "state: store belongs to another project or lacks this project's "
            f"identity: {roots.state_root}"
        )


@contextmanager
def read_locked(roots: StateRoots, inspect: Callable[[], _T]) -> Iterator[_T]:
    """Validate *roots* for reading and yield ``inspect()`` from the same consistent pass.

    Creates nothing on disk. The identity lock is released before the ``with`` body; the
    store lock, if the store has one, is held through it.
    """
    known_identity = roots.project_identity

    def read(stack: ExitStack) -> _T:
        roots.project_identity = known_identity  # Forget what a discarded pass observed.
        stack.enter_context(store_locked(roots.state_root, roots.capture_root))
        with identity_locked(roots, write=False):
            validate_store_dir(roots.state_root, roots.capture_root, locked=True)
            check_identity(roots)
        return inspect()

    lock_paths = (roots.state_root / "store.lock", roots.identity_path.with_suffix(".lock"))
    with _consistent_read(lock_paths, read) as result:
        yield result


def resolve_roots(
    start_dir: Path | str | None = None,
    *,
    state_dir: Path | str | None = None,
    config_state_dir: Path | None = None,
    caller_cwd: Path | None = None,
    env: Mapping[str, str] | None = None,
) -> StateRoots:
    """Resolve and validate ``StateRoots`` without creating files on disk."""
    env_map = os.environ if env is None else env
    start = Path(start_dir) if start_dir is not None else Path.cwd()
    capture_root, common = find_project_roots(start, env=env_map)
    base_cwd = (caller_cwd if caller_cwd is not None else start).resolve()
    if common is not None:
        identity_path = common / "portula-project.json"
        default_store = common / "portula"
    else:
        default_store = capture_root / ".portula"
        identity_path = default_store / "portula-project.json"

    env_state = env_map.get("PORTULA_STATE_DIR")
    if state_dir is not None:
        text = str(state_dir).strip()
        if not text:
            raise PortulaError("state: --state-dir must be a non-empty path")
        candidate = Path(text).expanduser()
        raw_store = candidate if candidate.is_absolute() else (base_cwd / candidate)
    elif env_state is not None and env_state != "":
        text = env_state.strip()
        if not text:
            raise PortulaError("state: PORTULA_STATE_DIR must be a non-empty path")
        candidate = Path(text).expanduser()
        raw_store = candidate if candidate.is_absolute() else (base_cwd / candidate)
    elif config_state_dir is not None:
        raw_store = config_state_dir
    else:
        raw_store = default_store

    if common is None:
        refuse_symlink(capture_root / ".portula", label="state")

    roots = StateRoots(
        capture_root=capture_root,
        state_root=_check_non_symlink_path(raw_store),
        identity_path=identity_path,
        project_identity="",
        git_common_dir=common,
    )
    with read_locked(roots, lambda: None):
        return roots


@contextmanager
def identity_locked(roots: StateRoots, *, write: bool = True) -> Iterator[None]:
    """Lock project identity after the store lock, shared for read-only discovery."""
    lock_path = roots.identity_path.with_suffix(".lock")
    _check_non_symlink_path(lock_path)
    if not write and not lock_path.exists():
        yield
        return
    if write:
        lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("a+b" if write else "rb") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX if write else fcntl.LOCK_SH)
        try:
            yield
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


def claim(roots: StateRoots) -> None:
    """Claim *roots.state_root* for *roots.capture_root* under ``identity_locked``."""
    validate_store_dir(roots.state_root, roots.capture_root, locked=True)
    check_identity(roots)
    if not roots.project_identity:
        roots.project_identity = secrets.token_hex(16)
        atomic_write(
            roots.identity_path,
            json.dumps({"format": PROJECT_FORMAT, "id": roots.project_identity}, sort_keys=True)
            + "\n",
            label="state",
        )
    refuse_symlink(roots.state_root, label="state")
    roots.state_root.mkdir(parents=True, exist_ok=True)
    store_json = roots.state_root / "store.json"
    if not store_json.exists():
        atomic_write(
            store_json,
            json.dumps({"format": STORE_FORMAT, "project": roots.project_identity}, sort_keys=True)
            + "\n",
            label="state",
        )
