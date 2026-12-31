"""The user's durable state store, and the repository a command runs from."""

from collections.abc import Callable, Iterator, Mapping
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
import json
import ntpath
import os
from pathlib import Path
import re
import stat
import subprocess
import time
from typing import TypeVar

from . import win32
from .files import atomic_write, refuse_symlink
from .process import find_executable
from .validation import PortulaError

if not win32.is_windows():
    import fcntl

STORE_FORMAT = "portula-store-v2"
# portula 0.1.0 kept one store per project and recorded the project's identity in it.
PROJECT_STORE_FORMAT = "portula-store-v1"
DATABASE_NAME = "portula.sqlite3"
LOCK_TIMEOUT = 30.0
_LOCK_POLL = 0.05
_HEX32_RE = re.compile(r"^[0-9a-f]{32}$")
_T = TypeVar("_T")

# Lock files may exist in an unclaimed store, but are not evidence that a directory is a store.
_LOCK_NAME_RE = re.compile(r"portula-project\.lock|store\.lock|coord-start(?:\.portula-[A-Za-z0-9_+-]+)?\.lock")
_STORE_ENTRIES: frozenset[str] = frozenset(
    {
        DATABASE_NAME,
        f"{DATABASE_NAME}-wal",
        f"{DATABASE_NAME}-shm",
        f"{DATABASE_NAME}-journal",
        "store.json",
        "portula-project.json",
    }
)


@dataclass
class StateRoots:
    """The state root, and the project folder and repository the command runs from."""

    capture_root: Path
    state_root: Path
    git_common_dir: Path | None
    # The default root is always portula's own; any other may be a 0.1.0 store (see _check_private).
    is_default: bool = False
    # Why the repository could not be determined; raised only by what needs to know it.
    project_error: PortulaError | None = None
    lock_timeout: float = LOCK_TIMEOUT

    @property
    def database_path(self) -> Path:
        return self.state_root / DATABASE_NAME

    def repository(self) -> Path | None:
        """Return the Git common directory, ``None`` outside a repository, or raise why it is unknown."""
        if self.project_error is not None:
            raise self.project_error
        return self.git_common_dir


def _check_non_symlink_path(raw_path: Path, *, label: str = "state") -> Path:
    """Reject symlinks in lexical prefixes, including those traversed before `..`."""
    abs_path = raw_path if raw_path.is_absolute() else Path.cwd() / raw_path
    if win32.is_windows():
        refuse_symlink(abs_path, label=label)
        return abs_path.resolve()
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


def _check_git_indirections(base: Path, git_env: Mapping[str, str]) -> bool:
    """Inspect the paths in Git's metadata before rev-parse resolves them; return if there is any."""
    if raw_gitdir := git_env.get("GIT_DIR"):
        gitdir = Path(raw_gitdir)
    else:
        for ancestor in (base, *base.parents):
            gitdir = _check_non_symlink_path(ancestor / ".git")
            if gitdir.exists():
                break
        else:
            return False

    if gitdir.is_file():
        gitdir = _git_pointer_target(gitdir, prefix="gitdir: ")
    commondir = _check_non_symlink_path(gitdir / "commondir")
    if commondir.is_file():
        _git_pointer_target(commondir)
    return True


def git_path(root: Path, option: str, *, env: Mapping[str, str] | None = None) -> Path | None:
    """Resolve a path returned by ``git rev-parse <option>``, or return ``None`` if there is none.

    Raise ``PortulaError`` if Git cannot be run or refuses the repository.
    """
    git_env = {**(os.environ if env is None else env), "LC_ALL": "C"}
    git = "git"
    if win32.is_windows():
        found = find_executable("git.exe", path=git_env.get("PATH", ""), platform="win32")
        if found is None:
            raise PortulaError("state: git.exe was not found on PATH")
        git = ntpath.abspath(found)
    try:
        result = subprocess.run(
            [git, "--no-optional-locks", "-C", str(root), "rev-parse", option],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
            env=git_env,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise PortulaError(f"state: cannot run git in {root}: {exc}") from exc
    if result.returncode != 0:
        if "not a git repository" in result.stderr or "must be run in a work tree" in result.stderr:
            return None
        raise PortulaError(f"state: git cannot read the repository at {root}: {result.stderr.strip()}")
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
    has_metadata = _check_git_indirections(base, git_env)
    try:
        common = git_path(base, "--git-common-dir", env=git_env)
    except PortulaError:
        if has_metadata:
            raise
        common = None
    if common is not None:
        toplevel = git_path(base, "--show-toplevel", env=git_env)
        capture_root = toplevel if toplevel is not None else base
        refuse_symlink(capture_root / ".git", label="state")
        return capture_root, common
    return base, None


def expand_home(raw: str, env: Mapping[str, str]) -> Path:
    """Expand a leading ``~`` from *env*, so a caller's HOME always decides where its state is."""
    if raw == "~" or raw.startswith("~/") or (win32.is_windows() and raw.startswith("~\\")):
        return _home(env) / raw[2:]
    return Path(raw).expanduser()


def _home(env: Mapping[str, str]) -> Path:
    home = Path(env.get("HOME") or (env.get("USERPROFILE") if win32.is_windows() else "") or "")
    if not home.is_absolute():
        raise PortulaError("state: HOME is not set to an absolute path; set it or pass --state-dir PATH")
    return home


def user_directory(env: Mapping[str, str], variable: str, fallback: str) -> Path:
    """Return ``$variable/portula``, ignoring an empty or relative value as the XDG rules require."""
    if win32.is_windows():
        return win32.default_directory(env, config=variable == "XDG_CONFIG_HOME")
    base = Path(env.get(variable) or "")
    return (base if base.is_absolute() else _home(env) / fallback) / "portula"


def _make_private_directory(path: Path) -> None:
    """Create *path* and its missing parents as 0700, whatever the umask allows others."""
    if win32.is_windows():
        win32.make_private_directory(path)
        return
    for component in (*reversed(path.parents), path):
        if not component.exists():
            component.mkdir(mode=0o700, exist_ok=True)


def _flock(fd: int, operation: int, path: Path, timeout: float) -> None:
    """Take a lock, giving up after *timeout* so one stuck process cannot hang every command."""
    deadline = time.monotonic() + timeout
    while True:
        try:
            fcntl.flock(fd, operation | fcntl.LOCK_NB)
            return
        except BlockingIOError:
            if time.monotonic() >= deadline:
                raise PortulaError(
                    f"state: timed out after {timeout:g}s waiting for another portula process on {path}"
                ) from None
            time.sleep(_LOCK_POLL)


@contextmanager
def store_locked(roots: StateRoots, *, write: bool = False) -> Iterator[None]:
    """Lock the store before inspecting it; readers never create directories or locks.

    Writers keep the lock until SQLite commits.
    """
    store = _check_non_symlink_path(roots.state_root)
    if not roots.is_default and roots.capture_root.resolve().is_relative_to(store):
        raise PortulaError("state: directory must not equal or contain the project capture root")
    lock_path = store / "store.lock"
    try:
        if write:
            _make_private_directory(store)
        if store.exists() and not store.is_dir():
            raise PortulaError(f"state: expected a directory at {store}")
        refuse_symlink(lock_path, label="state")
        if win32.is_windows():
            lock = win32.acquire_file_lock(lock_path, exclusive=write, timeout=roots.lock_timeout)
            fd = None
        elif not write and not lock_path.exists():
            fd = None
        else:
            flags = os.O_RDWR | os.O_CREAT if write else os.O_RDONLY
            fd = os.open(lock_path, flags | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, 0o600)
    except OSError as exc:
        raise PortulaError(f"state: cannot open the store at {store}: {exc}") from exc
    if win32.is_windows():
        try:
            yield
        finally:
            win32.release_file_lock(lock)
        return
    if fd is None:
        yield
        return
    try:
        _flock(fd, fcntl.LOCK_EX if write else fcntl.LOCK_SH, lock_path, roots.lock_timeout)
        yield
    finally:
        os.close(fd)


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


def _check_private(store: Path, *, is_project_store: bool) -> None:
    """Refuse a store that another user owns or could change."""
    if win32.is_windows():
        win32.check_private(store)
        return
    info = store.stat()
    if info.st_uid != os.geteuid():
        raise PortulaError(f"state: {store} belongs to another user")
    # 0.1.0 created its stores with the umask's mode, often group-writable, and they must stay
    # usable so that their batons can be released.
    unsafe = stat.S_IWOTH if is_project_store else stat.S_IWOTH | stat.S_IWGRP
    if info.st_mode & unsafe:
        raise PortulaError(
            f"state: other users can write to {store}; if its contents are yours, run `chmod 700` on it"
        )


def validate_store(roots: StateRoots) -> None:
    """Check, under ``store_locked``, that the state root is absent, empty, or a safe portula store."""
    store = _check_non_symlink_path(roots.state_root)
    if not store.exists():
        return
    if not store.is_dir():
        raise PortulaError(f"state: expected a directory at {store}")
    try:
        names = {entry.name for entry in store.iterdir()}
    except OSError as exc:
        raise PortulaError(f"state: cannot read {store}: {exc}") from exc
    locks = {name for name in names if _LOCK_NAME_RE.fullmatch(name)}
    temporary_names = {
        name for name in names if "store.lock" in names and re.fullmatch(
            r"\.(?:store|portula-project)\.json\.[^.]+\.tmp", name
        )
    }
    meaningful = names - locks - temporary_names
    if meaningful and not (meaningful & _STORE_ENTRIES):
        raise PortulaError(f"state: refusing unrelated existing directory {store}")
    if DATABASE_NAME in names and "store.json" not in names:
        raise PortulaError(f"state: refusing unclaimed store at {store} (missing store.json)")
    for entry_name in sorted(names & _STORE_ENTRIES | locks):
        refuse_symlink(store / entry_name, label="state")
        if win32.is_windows():
            win32.check_private(store / entry_name)
    # Familiar filenames alone are insufficient evidence of a portula store.
    store_format = read_store_format(store)
    _check_private(
        store, is_project_store=store_format == PROJECT_STORE_FORMAT and not roots.is_default
    )


def read_store_format(state_root: Path) -> str | None:
    """Return the format recorded in ``<state_root>/store.json``, or ``None`` if it is absent."""
    store_json = state_root / "store.json"
    refuse_symlink(store_json, label="state")
    if not store_json.exists():
        return None
    try:
        value = json.loads(store_json.read_bytes())
    except (OSError, ValueError, UnicodeError) as exc:
        raise PortulaError(f"state: invalid store identity at {store_json}") from exc
    if value == {"format": STORE_FORMAT}:
        return STORE_FORMAT
    if (
        isinstance(value, dict)
        and set(value) == {"format", "project"}
        and value["format"] == PROJECT_STORE_FORMAT
        and isinstance(value["project"], str)
        and _HEX32_RE.fullmatch(value["project"])
    ):
        return PROJECT_STORE_FORMAT
    raise PortulaError(f"state: invalid store identity at {store_json}")


@contextmanager
def read_locked(roots: StateRoots, inspect: Callable[[], _T]) -> Iterator[_T]:
    """Validate *roots* for reading and yield ``inspect()`` from the same consistent pass.

    Creates nothing on disk. The store lock, if the store has one, is held through the body.
    """

    def read(stack: ExitStack) -> _T:
        stack.enter_context(store_locked(roots))
        validate_store(roots)
        return inspect()

    with _consistent_read((roots.state_root / "store.lock",), read) as result:
        yield result


def resolve_roots(
    start_dir: Path | str | None = None,
    *,
    state_dir: Path | str | None = None,
    config_state_dir: Path | None = None,
    env: Mapping[str, str] | None = None,
    lock_timeout: float = LOCK_TIMEOUT,
) -> StateRoots:
    """Resolve and validate ``StateRoots`` without creating files on disk."""
    env_map = os.environ if env is None else env
    start = Path(start_dir) if start_dir is not None else Path.cwd()
    project_error: PortulaError | None = None
    try:
        capture_root, common = find_project_roots(start, env=env_map)
    except PortulaError as exc:
        # A command that finds a baton does not depend on the folder the command runs from.
        capture_root, common, project_error = start.resolve(), None, exc

    explicit = state_dir if state_dir is not None else (env_map.get("PORTULA_STATE_DIR") or None)
    if explicit is not None:
        text = str(explicit).strip()
        if not text:
            source = "--state-dir" if state_dir is not None else "PORTULA_STATE_DIR"
            raise PortulaError(f"state: {source} must be a non-empty path")
        raw_store = start.resolve() / expand_home(text, env_map)
    elif config_state_dir is not None:
        raw_store = config_state_dir
    else:
        raw_store = user_directory(env_map, "XDG_STATE_HOME", ".local/state")

    try:
        state_root = _check_non_symlink_path(raw_store)
    except PortulaError as exc:
        raise PortulaError(
            f"{exc}; portula keeps no state behind a symlink, so name a folder without one with "
            f"--state-dir PATH or PORTULA_STATE_DIR (this one is really {os.path.realpath(raw_store)})"
        ) from None
    try:
        default_root = user_directory(env_map, "XDG_STATE_HOME", ".local/state").resolve()
    except PortulaError:
        default_root = None
    roots = StateRoots(
        capture_root=capture_root,
        state_root=state_root,
        git_common_dir=common,
        is_default=state_root == default_root,
        project_error=project_error,
        lock_timeout=lock_timeout,
    )
    with read_locked(roots, lambda: None):
        return roots


def claim(roots: StateRoots) -> None:
    """Mark the state root as a portula store, under ``store_locked(write=True)``."""
    validate_store(roots)
    store_json = roots.state_root / "store.json"
    if not store_json.exists():
        atomic_write(store_json, json.dumps({"format": STORE_FORMAT}) + "\n", label="state")
