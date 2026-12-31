"""Native Windows checks for the installed wheel, state APIs and Zellij lifecycle."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import closing, contextmanager
import ctypes
from ctypes import wintypes
from dataclasses import replace
import json
import os
import secrets
import select
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import time
from typing import TYPE_CHECKING

import pytest

from portula import coord, mux, process, quota, supervise, win32
from portula.config import CoordConfig, load_config
from portula.store import BatonStore
from portula.validation import PortulaError
from coordinator_pane import write_windows_executable
from test_coord_handoff import init_git_repo

if TYPE_CHECKING:
    from winpty import PtyProcess

TEST_ROOT = os.environ.get("PORTULA_WINDOWS_TEST_ROOT")
pytestmark = [
    pytest.mark.skipif(sys.platform != "win32", reason="requires native Win32 APIs and Zellij"),
    pytest.mark.skipif(not TEST_ROOT, reason="requires the Windows test setup in scripts/setup-windows-tests.ps1"),
]
STANDIN = Path(__file__).with_name("windows_standin.py")
NAME = "win-ci"
PROMPT = 'Continue & preserve "these quotes" and %PATH% literally.'
CLI = Path(sys.executable).with_name("portula.exe")
ADMINISTRATORS_SID = "S-1-5-32-544"


class KnownWindowsFailure(AssertionError):
    """A test reached the specific failure reported in its issue."""


def wait_until(condition: Callable[[], object], description: str, *, timeout: float = 20) -> None:
    deadline = time.monotonic() + timeout
    while not condition():
        assert time.monotonic() < deadline, description
        time.sleep(0.1)


def standin(folder: Path, name: str) -> Path:
    folder.mkdir(exist_ok=True)
    script = folder / name
    script.write_bytes(b"#!python\n" + STANDIN.read_bytes())
    return write_windows_executable(script)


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
        "APPDATA", "COMSPEC", "COMPUTERNAME", "HOME", "LOCALAPPDATA", "OS", "PATHEXT",
        "PROCESSOR_ARCHITECTURE", "SYSTEMDRIVE", "SYSTEMROOT", "USERDOMAIN", "USERNAME",
        "USERPROFILE", "WINDIR",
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
    # Zellij resolves the Windows known folders before parsing even --version.
    # The shell API verifies these directories exist after expanding USERPROFILE.
    home = Path(env["USERPROFILE"])
    for name, relative in (("APPDATA", "AppData/Roaming"), ("LOCALAPPDATA", "AppData/Local")):
        folder = home / relative
        folder.mkdir(parents=True)
        env[name] = str(folder)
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


def drain_terminal(attach: PtyProcess) -> None:
    """Answer terminal status queries and keep the ConPTY output pipe moving."""
    if select.select([attach.fileobj], [], [], 0)[0]:
        try:
            output = attach.read(4096)
        except EOFError:
            return
        for query, answer in (("\x1b[5n", "\x1b[0n"), ("\x1b[6n", "\x1b[1;1R")):
            if query in output:
                attach.write(answer)


def test_zellij_reports_its_version_in_the_fixture_environment(native: dict) -> None:
    result = zellij(native, "--version")
    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout.strip() == "zellij 0.46.2"


def test_installed_coordinator_detaches_reattaches_hands_off_and_releases(native: dict) -> None:
    from winpty import PtyProcess

    session = mux.zellij_session_name(native["state"], NAME)
    try:
        created = json.loads(cli(native, "coord", "--name", NAME, "--host", "claude",
                                 "--no-attach", "--json").stdout)
        assert created["action"] == "created"
        assert created["mux"]["backend"] == "zellij"
        assert created["mux"]["session"] == session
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

            def attached() -> bool:
                drain_terminal(attach)
                return bool(clients(native, session))

            def detached() -> bool:
                drain_terminal(attach)
                return not attach.isalive()

            try:
                wait_until(attached, "no console client attached to Zellij")
                # A CLI action detaches its own client. Send the binding to the
                # interactive client that the test actually attached.
                attach.write("\x1dd")
                wait_until(detached, "attach command did not exit after Ctrl+] d")
                assert clients(native, session) == []
                assert process.is_pid_alive(first["exe_pid"])
            finally:
                attach.close(force=True)

        quota.fetch_usage_snapshot(CoordConfig(), cwd=native["repo"], env=native["env"])
        assert (native["out"] / "agr-used").is_file()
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
        assert not process.is_pid_alive(successor["child_pid"])
    finally:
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


@contextmanager
def impersonate(account: str, password: str) -> Iterator[None]:
    """Use an actual local user's token for only the filesystem calls under test."""
    api = ctypes.WinDLL("advapi32", use_last_error=True)
    api.LogonUserW.argtypes = [wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.LPCWSTR,
                               wintypes.DWORD, wintypes.DWORD, ctypes.POINTER(wintypes.HANDLE)]
    api.LogonUserW.restype = wintypes.BOOL
    api.ImpersonateLoggedOnUser.argtypes = [wintypes.HANDLE]
    api.ImpersonateLoggedOnUser.restype = wintypes.BOOL
    api.RevertToSelf.argtypes = []
    api.RevertToSelf.restype = wintypes.BOOL
    close = ctypes.WinDLL("kernel32", use_last_error=True).CloseHandle
    close.argtypes = [wintypes.HANDLE]
    close.restype = wintypes.BOOL
    token = wintypes.HANDLE()
    if not api.LogonUserW(account, ".", password, 3, 0, ctypes.byref(token)):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        if not api.ImpersonateLoggedOnUser(token):
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            yield
        finally:
            if not api.RevertToSelf():
                raise ctypes.WinError(ctypes.get_last_error())
    finally:
        close(token)


def test_private_state_dacl_denies_a_second_local_account(native: dict, tmp_path: Path) -> None:
    root = native["state"]
    win32.make_private_directory(root)
    data = root / "state-data"
    data.write_text("private", encoding="utf-8")
    ops = win32.get_ops()
    for path in (root, data):
        info = ops.security(path)
        assert info.owner == ops.current_user_sid()
        assert info.dacl is not None and len(info.dacl) == 1
        assert info.dacl[0].kind == 0 and info.dacl[0].sid == info.owner

    account = f"portula-{secrets.token_hex(6)}"
    password = secrets.token_urlsafe(24) + "#aA1"
    powershell = Path(os.environ["SYSTEMROOT"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
    create = ("$p = [System.Security.SecureString]::new(); "
              "foreach ($c in [Console]::ReadLine().ToCharArray()) { $p.AppendChar($c) }; "
              f"(New-LocalUser -Name '{account}' -Password $p -ErrorAction Stop).SID.Value")
    try:
        result = subprocess.run(
            [str(powershell), "-NoProfile", "-NonInteractive", "-Command", create],
            input=password + "\n", capture_output=True, text=True, timeout=30,
        )
        assert result.returncode == 0, f"could not create a disposable local user: {result.stderr}"
        sid = result.stdout.strip()
        control = tmp_path / "control"
        control.write_text("allowed", encoding="utf-8")
        icacls = Path(os.environ["SYSTEMROOT"]) / "System32/icacls.exe"
        subprocess.run([str(icacls), str(control), "/grant", f"*{sid}:(R)"],
                       capture_output=True, check=True, timeout=10)
        with impersonate(account, password):
            assert control.read_text(encoding="utf-8") == "allowed"
            with pytest.raises(PermissionError):
                list(root.iterdir())
            with pytest.raises(PermissionError):
                data.read_text(encoding="utf-8")
    finally:
        subprocess.run(
            [str(powershell), "-NoProfile", "-NonInteractive", "-Command",
             f"Get-LocalUser -ErrorAction Stop | Where-Object Name -eq '{account}' | "
             "Remove-LocalUser -ErrorAction Stop"],
            capture_output=True, check=True, timeout=20,
        )


def test_batch_host_refuses_the_prompt_before_state_changes(native: dict) -> None:
    (native["bin"] / "claude.exe").unlink()
    (native["bin"] / "claude.cmd").write_text("@exit /b 23\n", encoding="ascii")
    result = cli(native, "coord", "--name", NAME, "--host", "claude", "--no-attach",
                 "--prompt", PROMPT, check=False)
    assert result.returncode == 1 and "cmd.exe" in result.stderr, result.stderr
    assert not native["state"].exists()
    assert not (native["out"] / "claude").exists()


@pytest.mark.xfail(strict=True, raises=KnownWindowsFailure,
                   reason="portula #88: repository-local git.exe was started")
def test_repository_local_git_is_never_executed(native: dict) -> None:
    standin(native["repo"], "git")
    result = cli(native, "status", "--json", check=False)
    if (native["out"] / "unexpected-git").exists():
        raise KnownWindowsFailure("the repository-local git.exe wrote its sentinel")
    assert result.returncode == 0, result.stderr
    assert Path(json.loads(result.stdout)["capture_root"]) == native["repo"]


@pytest.mark.xfail(strict=True, raises=KnownWindowsFailure,
                   reason="portula #88: agr.cmd started a program from the repo")
def test_batch_agr_does_not_start_programs_from_the_repo(native: dict) -> None:
    (native["bin"] / "agr.exe").unlink()
    (native["bin"] / "agr.cmd").write_text("@win-ci-tool.exe\n", encoding="ascii")
    standin(native["repo"], "win-ci-tool")
    benign = native["bin"] / "win-ci-tool"
    benign.write_text(
        'print(\'{"format":"agroute-usage-snapshot-v1","agents":{}}\')\n', encoding="ascii",
    )
    write_windows_executable(benign)
    try:
        snapshot = quota.fetch_usage_snapshot(CoordConfig(), cwd=native["repo"], env=native["env"])
    except PortulaError as exc:
        if (native["out"] / "unexpected-win-ci-tool").exists():
            raise KnownWindowsFailure("the repository-local batch helper wrote its sentinel") from exc
        raise
    if (native["out"] / "unexpected-win-ci-tool").exists():
        raise KnownWindowsFailure("the repository-local batch helper wrote its sentinel")
    assert snapshot["format"] == "agroute-usage-snapshot-v1"


@pytest.mark.xfail(strict=True, raises=KnownWindowsFailure,
                   reason="portula #92: detached worker died with the outgoing host tree")
def test_supervisor_spares_a_detached_worker_while_its_launcher_is_alive(native: dict) -> None:
    marker = native["out"] / "claude"
    run = supervise.run_host(
        [str(native["bin"] / "claude.exe")], cwd=native["repo"],
        env={**native["env"], "WINDOWS_TEST_DETACHED": "1"},
        should_stop=marker.exists, grace_seconds=0, terminate_seconds=1, poll_seconds=0.1,
    )
    host = observed_host(native, "claude")
    worker = host["detached_pid"]
    try:
        assert run.ended == supervise.ENDED_SUPERVISOR
        assert not process.is_pid_alive(host["exe_pid"])
        assert not process.is_pid_alive(host["child_pid"])
        if not process.is_pid_alive(worker):
            raise KnownWindowsFailure("the detached worker died")
    finally:
        if process.is_pid_alive(worker):
            process.terminate_win32_tree(worker)


def live_sessions(native: dict) -> set[str]:
    listing = zellij(native, "list-sessions", "--no-formatting")
    if listing.returncode != 0:
        assert listing.stderr.strip() == "No active zellij sessions found.", listing.stderr
    return {line.split()[0] for line in listing.stdout.splitlines() if line.strip()}


@pytest.mark.xfail(strict=True, raises=KnownWindowsFailure,
                   reason="portula #85: host-exit stop ignored the start lock")
def test_host_exit_holds_the_same_start_lock_as_a_replacement(native: dict) -> None:
    session = mux.zellij_session_name(native["state"], NAME)
    try:
        cli(native, "coord", "--name", NAME, "--host", "claude", "--no-attach")
        host = observed_host(native, "claude")
        with coord._session_start_lock(native["state"], NAME):
            (native["out"] / "exit-host").touch()
            wait_until(lambda: not process.is_pid_alive(host["exe_pid"]), "host did not exit")
            # Hold the lock past two 0.5 second supervisor polls.
            time.sleep(1.2)
            if session not in live_sessions(native):
                raise KnownWindowsFailure("the session stopped while the start lock was held")
        wait_until(lambda: session not in live_sessions(native), "host-exit stop did not run after unlock")
    finally:
        zellij(native, "kill-session", session)
        zellij(native, "delete-session", "--force", session)


@pytest.mark.xfail(strict=True, raises=KnownWindowsFailure,
                   reason="portula #85: stop removed the launch record after a failed listing")
def test_failed_stop_listing_leaves_the_live_session_launch_record(native: dict) -> None:
    session = mux.zellij_session_name(native["state"], NAME)
    kill_requested = False

    def run(argv: list[str], **kwargs: object) -> subprocess.CompletedProcess:
        nonlocal kill_requested
        if argv[1] == "kill-session":
            kill_requested = True
        if kill_requested and argv[1] in ("kill-session", "list-sessions"):
            # Ask the real CLI to fail without changing the live session.
            return zellij(native, argv[1], "--portula-test-invalid-option")
        return mux._subprocess_runner(argv, **kwargs)

    backend = mux.ZellijBackend(platform="win32", runner=run)
    target = backend.resolve_target(state_root=native["state"], name=NAME,
                                    env=native["env"], action="test")
    try:
        cli(native, "coord", "--name", NAME, "--host", "claude", "--no-attach")
        observed_host(native, "claude")
        try:
            backend.stop(target, env=native["env"])
        except PortulaError as exc:
            assert "list-sessions failed" in str(exc)
        else:
            if kill_requested and not target.launch_path.exists() and session in live_sessions(native):
                raise KnownWindowsFailure("the live session lost its launch record")
            pytest.fail("stop succeeded after a failed listing")
        assert kill_requested
        assert target.launch_path.is_file()
        assert session in live_sessions(native)
    finally:
        zellij(native, "kill-session", session)
        zellij(native, "delete-session", "--force", session)


def test_windows_starts_with_a_socket_path_longer_than_the_unix_limit(native: dict) -> None:
    state = native["state"].with_name("long-state-" + "w" * 75)
    native["state"] = state
    native["env"]["PORTULA_STATE_DIR"] = str(state)
    native["mux_env"]["ZELLIJ_SOCKET_DIR"] = str(state / "zellij" / "sock")
    session = mux.zellij_session_name(state, NAME)
    assert len(str(Path(native["mux_env"]["ZELLIJ_SOCKET_DIR"]) / "contract_version_1" / session)) > 107
    try:
        cli(native, "coord", "--name", NAME, "--host", "claude", "--no-attach")
        assert session in live_sessions(native)
        observed_host(native, "claude")
        cli(native, "handoff", "--name", NAME, "--release")
        wait_until(lambda: session not in live_sessions(native), "long-path session did not stop")
    finally:
        zellij(native, "kill-session", session)
        zellij(native, "delete-session", "--force", session)


class UnexpectedStateOwner(AssertionError):
    """The elevated token assigned a fresh SQLite file to a group."""


@pytest.mark.xfail(strict=True, raises=UnexpectedStateOwner,
                   reason="portula #105: SQLite file gets the elevated token's group owner")
def test_state_write_with_inherited_token_owner(native: dict, tmp_path: Path) -> None:
    probe = tmp_path / "owner-probe.sqlite3"
    sqlite3.connect(probe).close()
    ops = win32.get_ops()
    assert ops.security(probe).owner == ADMINISTRATORS_SID, "SQLite probe must be owned by Administrators"

    result = cli(native, "org", "register", "--role", "leaf-worker", "--id", "worker:owner",
                 "--label", "Windows state owner", "--json", check=False)
    database = native["state"] / "portula.sqlite3"

    def check_owner_failure(command: subprocess.CompletedProcess) -> None:
        if command.returncode == 1 and f"{database} belongs to another user" in command.stderr:
            assert ops.security(database).owner == ADMINISTRATORS_SID
            raise UnexpectedStateOwner(command.stderr)

    check_owner_failure(result)
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout)["node"]["node_id"] == "worker:owner"
    # A first write can succeed before the next command checks the database's owner.
    status = cli(native, "status", "--json", check=False)
    check_owner_failure(status)
    assert status.returncode == 0, status.stderr


@pytest.mark.xfail(strict=True, raises=KnownWindowsFailure,
                   reason="portula #107: WAL vanished while checking its Windows ACL")
def test_store_read_survives_a_disappearing_wal(native: dict, monkeypatch: pytest.MonkeyPatch) -> None:
    node = "worker:wal"
    cli(native, "org", "register", "--role", "leaf-worker", "--id", node, "--label", "WAL test")
    config = load_config(start_dir=native["repo"], env=native["env"])
    store = BatonStore(config.roots)
    wal = store.db_path.with_name(store.db_path.name + "-wal")
    ops = win32.get_ops()
    disappeared = False

    with closing(sqlite3.connect(store.db_path, isolation_level=None)) as writer:
        writer.execute("CREATE TABLE wal_probe (id INTEGER)")
        assert wal.is_file()

        def security(path: Path) -> win32.SecurityInfo:
            nonlocal disappeared
            if path == wal and not disappeared:
                # Finish the last SQLite connection between enumeration and the ACL read.
                writer.close()
                assert not wal.exists()
                disappeared = True
            return ops.security(path)

        monkeypatch.setattr(win32, "_ops", replace(ops, security=security))
        try:
            result = store.get_org_node(node)
        except PortulaError as exc:
            if disappeared and isinstance(exc.__cause__, OSError) and exc.__cause__.winerror == 2:
                raise KnownWindowsFailure(str(exc)) from exc
            raise
        assert disappeared
        assert result is not None and result["node_id"] == node


def test_refused_batch_agr_reports_a_batch_refusal(native: dict, tmp_path: Path) -> None:
    (native["bin"] / "agr.exe").unlink()
    batch_dir = tmp_path / "shims & tools"
    batch_dir.mkdir()
    (batch_dir / "agr.cmd").write_text("@exit /b 23\n", encoding="ascii")
    env = {**native["env"], "PATH": str(batch_dir) + os.pathsep + native["env"]["PATH"]}
    report = quota.refresh_usage_snapshot(CoordConfig(), cwd=native["repo"], env=env)
    assert "batch file" in report["refresh"]["detail"]
    assert (report["refresh"]["outcome"], report["refresh"]["reason"]) == ("skipped", "agr_refused")
