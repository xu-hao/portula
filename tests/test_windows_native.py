"""Native Windows checks for the installed wheel, state APIs and Zellij lifecycle."""

from collections.abc import Callable, Iterator
from contextlib import contextmanager
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time

import pytest

from portula import process, win32
from portula.validation import PortulaError
from test_coord_handoff import init_git_repo

TEST_ROOT = os.environ.get("PORTULA_WINDOWS_TEST_ROOT")
pytestmark = [
    pytest.mark.skipif(sys.platform != "win32", reason="requires native Win32 APIs and Zellij"),
    pytest.mark.skipif(not TEST_ROOT, reason="requires the Windows test setup in scripts/setup-windows-tests.ps1"),
]
STANDIN = Path(__file__).with_name("windows_standin.py")
NAME = "win-ci"
PROMPT = 'Continue & preserve "these quotes" and %PATH% literally.'
CLI = Path(sys.executable).with_name("portula.exe")


def wait_until(condition: Callable[[], object], description: str, *, timeout: float = 20) -> None:
    deadline = time.monotonic() + timeout
    while not condition():
        assert time.monotonic() < deadline, description
        time.sleep(0.1)


def standin(folder: Path, name: str) -> Path:
    # The same native console launcher used by a wheel's Windows entry points.
    from distlib.scripts import ScriptMaker

    folder.mkdir(exist_ok=True)
    script = folder / f"{name}.py"
    script.write_bytes(b"#!python\n" + STANDIN.read_bytes())
    maker = ScriptMaker(str(folder), str(folder))
    maker.executable = sys.executable
    maker.make(script.name)
    script.unlink()
    return folder / (name + ".exe")


@contextmanager
def child_process(argv: list[str], **kwargs: object) -> Iterator[subprocess.Popen]:
    child = subprocess.Popen(argv, **kwargs)
    try:
        yield child
    finally:
        if child.poll() is None:
            child.kill()
        child.wait(timeout=10)


@pytest.fixture
def native(tmp_path: Path) -> dict:
    # Test paths and a few OS settings suffice to start the venv, Git and Zellij.
    # Do not pass the runner's API credentials into the pane's environment snapshot.
    env = {key: os.environ[key] for key in (
        "APPDATA", "COMSPEC", "HOME", "LOCALAPPDATA", "PATHEXT", "SYSTEMROOT", "TEMP",
        "TMP", "USERPROFILE", "WINDIR",
    ) if key in os.environ}
    bin_dir = tmp_path / "bin"
    out = tmp_path / "out"
    out.mkdir()
    for name in ("claude", "codex", "agr", "howhard"):
        standin(bin_dir, name)
    zellij = Path(TEST_ROOT) / "zellij" / "zellij.exe"
    git = Path(shutil.which("git.exe") or "")
    assert zellij.is_file() and git.is_file() and CLI.is_file()
    for key in ("TEMP", "TMP"):
        env[key] = str(tmp_path / "_tmp")
    env.update(
        PATH=os.pathsep.join(map(str, (bin_dir, zellij.parent, git.parent, Path(sys.executable).parent,
                                      Path(os.environ["SYSTEMROOT"]) / "System32"))),
        PORTULA_STATE_DIR=str(tmp_path / "s"),
        WINDOWS_TEST_OUTPUT=str(out),
        WINDOWS_TEST_MARKER="native-pane-marker",
        PYTHONUTF8="1",
    )
    repo = init_git_repo(tmp_path / "repo")
    mux_env = {**env, "ZELLIJ_SOCKET_DIR": str(tmp_path / "s" / "zellij" / "sock")}
    return {"env": env, "repo": repo, "out": out, "bin": bin_dir,
            "state": tmp_path / "s", "mux_env": mux_env, "zellij": zellij}


def cli(native: dict, *argv: str, check: bool = True) -> subprocess.CompletedProcess:
    result = subprocess.run(
        [str(CLI), *argv], env=native["env"], cwd=native["repo"],
        capture_output=True, encoding="utf-8", errors="replace", timeout=75,
    )
    # Do not dump full CLI invocations or output from an environment snapshot.
    if check:
        assert result.returncode == 0, result.stderr
    return result


def zellij(native: dict, *argv: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [str(native["zellij"]), *argv], env=native["mux_env"], cwd=native["repo"],
        capture_output=True, encoding="utf-8", errors="replace", timeout=15,
    )


def observed_host(native: dict, name: str) -> dict:
    path = native["out"] / name
    wait_until(path.is_file, f"{name} did not start in the coordinator pane")
    return json.loads(path.read_text(encoding="utf-8"))


def clients(native: dict, session: str) -> list[str]:
    report = zellij(native, "--session", session, "action", "list-clients")
    assert report.returncode == 0, report.stderr
    return [line for line in report.stdout.splitlines() if line.split() and line.split()[0].isdigit()]


def test_installed_coordinator_detaches_reattaches_hands_off_and_releases(native: dict) -> None:
    from winpty import PtyProcess

    session = None
    try:
        created = json.loads(cli(native, "coord", "--name", NAME, "--host", "claude",
                                 "--no-attach", "--json").stdout)
        assert created["action"] == "created"
        assert created["mux"]["backend"] == "zellij"
        session = created["mux"]["session"]
        first = observed_host(native, "claude")
        assert first["marker"] == "native-pane-marker"
        assert first["origin"] == "launched"
        assert first["console"]
        assert process.win32_process_executable(first["exe_pid"]).lower().endswith("\\claude.exe")
        assert process.process_argv(first["exe_pid"])
        assert clients(native, session) == []

        for _ in range(2):
            attach = PtyProcess.spawn([str(CLI), "attach", "--name", NAME],
                                      cwd=str(native["repo"]), env=native["env"])
            try:
                wait_until(lambda: clients(native, session), "no console client attached to Zellij")
                assert zellij(native, "--session", session, "action", "detach").returncode == 0
                wait_until(lambda: not attach.isalive(), "attach command did not exit after detach")
                assert clients(native, session) == []
                assert process.is_pid_alive(first["exe_pid"])
            finally:
                attach.close()

        moved = json.loads(cli(native, "handoff", "--name", NAME, "--to", "codex",
                               "--prompt", PROMPT, "--json").stdout)
        assert (moved["baton"]["host"], moved["baton"]["generation"]) == ("codex", 2)
        successor = observed_host(native, "codex")
        assert successor["argv"][-1] == PROMPT
        assert successor["origin"] == "launched"
        assert successor["console"]
        assert not process.is_pid_alive(first["exe_pid"])
        assert not process.is_pid_alive(first["child_pid"])
        assert session in zellij(native, "list-sessions", "--no-formatting").stdout

        released = json.loads(cli(native, "handoff", "--name", NAME, "--release", "--json").stdout)
        assert released["baton"]["status"] == "released"
        wait_until(lambda: not process.is_pid_alive(successor["exe_pid"]),
                   "released host still runs")
        wait_until(lambda: session not in zellij(native, "list-sessions", "--no-formatting").stdout,
                   "released session still runs")
        assert not Path(created["mux"]["config_dir"]).exists()
    finally:
        if session:
            zellij(native, "kill-session", session)
            zellij(native, "delete-session", "--force", session)


def test_real_junction_is_refused_by_installed_cli(native: dict, tmp_path: Path) -> None:
    target = tmp_path / "real"
    target.mkdir()
    junction = tmp_path / "junction"
    cmd = Path(os.environ["SYSTEMROOT"]) / "System32" / "cmd.exe"
    subprocess.run([str(cmd), "/d", "/c", "mklink", "/J", str(junction), str(target)],
                   capture_output=True, text=True, check=True, timeout=10)
    try:
        result = cli(native, "--state-dir", str(junction / "child"), "status", "--json", check=False)
        assert result.returncode == 1 and "reparse point" in result.stderr, result.stderr
        assert list(target.iterdir()) == []
    finally:
        junction.rmdir()


def test_native_file_lock_excludes_another_process_and_recovers_after_kill(native: dict) -> None:
    root = native["state"]
    win32.make_private_directory(root)
    lockpath = root / "store.lock"
    code = """
from pathlib import Path
import sys, time
from portula import win32
lock = win32.acquire_file_lock(Path(sys.argv[1]), exclusive=True)
Path(sys.argv[2]).touch()
time.sleep(90)
"""
    ready = root.parent / "locked"
    with child_process([sys.executable, "-I", "-c", code, str(lockpath), str(ready)],
                       env=native["env"]):
        wait_until(ready.is_file, "lock holder did not start")
        with pytest.raises(PortulaError, match="timed out"):
            win32.acquire_file_lock(lockpath, exclusive=True, timeout=0.25)
    lock = win32.acquire_file_lock(lockpath, exclusive=True, timeout=2)
    win32.release_file_lock(lock)
