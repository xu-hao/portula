"""Keep every test away from the real user's host, configuration, and state folders."""

from collections.abc import Callable
from dataclasses import replace
import os
from pathlib import Path
import sys
import tempfile
from urllib.parse import urlsplit
from urllib.request import url2pathname

import pytest

from portula import win32
from portula.process import find_executable

ROOT = Path(__file__).resolve().parents[1]
_REAL_HOMES = {Path.home()}
if os.environ.get("HOME"):
    _REAL_HOMES.add(Path(os.environ["HOME"]).absolute())
if sys.platform != "win32":
    import pwd

    _REAL_HOMES.add(Path(pwd.getpwuid(os.getuid()).pw_dir))
_FORBIDDEN = tuple(
    home / name for home in _REAL_HOMES for name in (".codex", ".claude", ".gemini", ".config", ".local/state")
)
# Python itself may be installed here, so only writes are refused.
_FORBIDDEN_WRITES = tuple(home / ".local" for home in _REAL_HOMES)
_ALLOWED = (ROOT, Path(sys.prefix))
_STRIP_PREFIXES = ("PORTULA_", "CLAUDE", "CODEX_", "AGY_", "ANTIGRAVITY_", "TMUX", "GIT_")
_HOSTS = ("claude", "codex", "agy")
# Optional companions that this machine may have installed. A coordinator's supervisor runs `agr`
# when it finds one, so a real one would join every test of the loop; tests put a fake on PATH.
_COMPANIONS = ("agr", "howhard")
_PATH_EVENTS = {
    "open", "sqlite3.connect", "os.mkdir", "os.rename", "os.remove", "os.rmdir", "os.symlink",
    "os.link", "os.chmod", "os.listdir", "os.scandir",
}
_READ_EVENTS = {"os.listdir", "os.scandir"}

_active_tmp: Path | None = None
_violations: list[str] = []


def _within(path: Path, parents: tuple[Path, ...]) -> bool:
    return any(path.is_relative_to(parent) for parent in parents)


def _is_test_path(path: Path) -> bool:
    """Whether *path* is in pytest's own folder, which a job runner may keep under the real home.

    Links and ``..`` are resolved first, so that they cannot lead out of that folder.
    """
    return _active_tmp is not None and Path(os.path.realpath(path)).is_relative_to(os.path.realpath(_active_tmp))


def real_path_violation(event: str, args: tuple[object, ...]) -> str | None:
    """Describe an access to a real user folder, or return ``None``."""
    writes = event not in _READ_EVENTS
    if event == "open":
        flags = args[2] if len(args) > 2 and isinstance(args[2], int) else 0
        writes = bool(flags & (os.O_WRONLY | os.O_RDWR | os.O_CREAT))
    for raw in args[:2]:
        if not isinstance(raw, (str, bytes, os.PathLike)):
            continue
        text = os.fsdecode(raw)
        if event == "sqlite3.connect" and text.startswith("file:"):
            text = url2pathname(urlsplit(text).path)
        path = Path(os.path.abspath(text))
        if _within(path, _ALLOWED) or _is_test_path(path):
            continue
        if _within(path, _FORBIDDEN) or (writes and _within(path, _FORBIDDEN_WRITES)):
            return f"{event} on the real {path}"
        if event == "open":
            break
    return None


def subprocess_violation(argv: object, env: object, tmp: Path) -> str | None:
    """Describe a subprocess that would use the real home or a real host, or return ``None``."""
    seen = {
        os.fsdecode(k): os.fsdecode(v) for k, v in (env if env is not None else os.environ).items()
    }
    home = seen.get("HOME")
    if not home or Path(home) in _REAL_HOMES:
        return f"subprocess {argv!r} runs with HOME={home!r}"
    for name in ("XDG_STATE_HOME", "XDG_CONFIG_HOME"):
        if seen.get(name) and _within(Path(seen[name]), _FORBIDDEN) and not _is_test_path(Path(seen[name])):
            return f"subprocess {argv!r} runs with {name}={seen[name]!r}"
    first = os.fsdecode(argv[0]) if isinstance(argv, (list, tuple)) and argv else str(argv)
    name = Path(first).stem.lower() if sys.platform == "win32" else Path(first).name
    if name in _HOSTS:
        found = find_executable(first, path=seen.get("PATH"))
        if found is not None and not Path(found).is_relative_to(tmp):
            return f"subprocess {argv!r} runs a real host"
    return None


def _audit(event: str, args: tuple[object, ...]) -> None:
    if _active_tmp is None:
        return
    if event in _PATH_EVENTS:
        violation = real_path_violation(event, args)
    elif event == "subprocess.Popen":
        violation = subprocess_violation(args[1], args[3], _active_tmp)
    else:
        return
    if violation is not None:
        _violations.append(violation)  # the code under test may swallow the exception
        raise RuntimeError(f"test isolation: {violation}")


sys.addaudithook(_audit)


def _holds(folder: str, name: str) -> bool:
    """Whether *folder* has program *name* as this platform would run it (`agr.exe` on Windows)."""
    return find_executable(name, path=folder) is not None


def path_without_companions(
    path: str, *, holds: Callable[[str, str], bool] = _holds, sep: str = os.pathsep
) -> str:
    """*path* without the folders that hold an installed companion.

    A folder that also holds `git` is kept: the tests cannot do without that one.
    """
    return sep.join(
        folder
        for folder in path.split(sep)
        if holds(folder, "git") or not any(holds(folder, name) for name in _COMPANIONS)
    )


@pytest.fixture
def tmp_path(tmp_path: Path) -> Path:
    """Make fixture files inherit a private DACL when the store checks them on Windows."""
    if sys.platform == "win32":
        tmp_path.rmdir()
        win32.make_private_directory(tmp_path)
    return tmp_path


@pytest.fixture(autouse=True)
def private_home(
    tmp_path: Path, tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch
) -> Path:
    """Give every test its own HOME, XDG, and temporary folders, and fail it if it reaches for the real HOME."""
    global _active_tmp
    for name in list(os.environ):
        if name.startswith(_STRIP_PREFIXES):
            monkeypatch.delenv(name)
    monkeypatch.setenv("PATH", path_without_companions(os.environ.get("PATH", "")))
    home = tmp_path / "_home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    for name, sub in (
        ("XDG_CONFIG_HOME", ".config"),
        ("XDG_DATA_HOME", ".local/share"),
        ("XDG_STATE_HOME", ".local/state"),
        ("XDG_CACHE_HOME", ".cache"),
    ):
        monkeypatch.setenv(name, str(home / sub))
    if sys.platform == "win32":
        monkeypatch.setenv("USERPROFILE", str(home))
        monkeypatch.setenv("LOCALAPPDATA", os.environ["XDG_STATE_HOME"])
        monkeypatch.setenv("APPDATA", os.environ["XDG_CONFIG_HOME"])
        appdata = {name: os.environ[name] for name in ("LOCALAPPDATA", "APPDATA")}
        monkeypatch.setattr(win32, "_ops", replace(win32.get_ops(), known_folder=appdata.get))
    temporary = tmp_path / "_tmp"
    temporary.mkdir()
    monkeypatch.setenv("TMPDIR", str(temporary))
    if sys.platform == "win32":
        monkeypatch.setenv("TEMP", str(temporary))
        monkeypatch.setenv("TMP", str(temporary))
    monkeypatch.setattr(tempfile, "tempdir", None)  # gettempdir() caches its first answer
    _violations.clear()
    _active_tmp = tmp_path_factory.getbasetemp()
    try:
        yield home
    finally:
        _active_tmp = None
    assert _violations == []
