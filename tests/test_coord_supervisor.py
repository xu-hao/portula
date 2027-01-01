"""Behavioral tests for the supervised coordinator loop: fake hosts on PATH, real processes and signals."""

from collections.abc import Iterator
import json
import os
from pathlib import Path
import select
import signal
import sqlite3
import subprocess
import sys
import time

import pytest

if sys.platform != "win32":
    import fcntl
    import termios

from coordinator_pane import SRC
from portula import coord, supervise
from portula.config import load_config
from portula.store import BatonStore
from portula.validation import PortulaError
from test_coord_handoff import (  # noqa: F401 (fake_tmux_bin is an autouse fixture)
    fake_tmux_bin,
    init_git_repo,
    run_cli,
    tmux_calls,
    user_config,
    write_executable,
)

# A host that never leaves by itself would otherwise outlive a failing test.
FOREVER = 60
_PRELUDE = """
import json, os, signal, subprocess, sys, termios, time, tty
from pathlib import Path
OUT = Path({out!r})
FOREVER = {forever!r}
def note(name, value=""):
    tmp = OUT / (name + ".tmp")
    tmp.write_text(json.dumps(value))
    tmp.rename(OUT / name)
def portula(*argv):
    subprocess.run(
        [sys.executable, "-m", "portula", *argv], env={{**os.environ, "PYTHONPATH": {src!r}}},
        check=True, capture_output=True, stdin=subprocess.DEVNULL,
    )
def spawn(name, code, **kwargs):
    child = subprocess.Popen(
        [sys.executable, "-c", code], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL, **kwargs,
    )
    note(name, child.pid)
    return child
SLEEPER = "import time; time.sleep(%r)" % FOREVER
DEAF_SLEEPER = "import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(%r)" % FOREVER
note(HOST + ".pid", os.getpid())
"""
HANDOFF = 'portula("handoff", "--to", "codex", "--prompt", "Take over.")\n'
RELEASE = 'portula("handoff", "--release", "--reason", "done")\n'
STAY = 'note(HOST + ".staying")\ntime.sleep(FOREVER)\n'


def process_state(pid: int) -> str:
    """Return the POSIX process state letter, or an empty string for a missing PID."""
    try:
        stat = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8")
    except OSError:
        # BSD and Linux ps both report zombies without reaping the child.
        result = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True, check=False)
        state = result.stdout.strip()
        if result.returncode == 0 and state:
            return state[:1]
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return ""
        except PermissionError:
            pass
        diagnostic = result.stderr.strip() or state or f"ps exited with status {result.returncode} without reporting a state"
        raise RuntimeError(f"ps could not determine the state of PID {pid}: {diagnostic}")
    return stat.rpartition(")")[2].lstrip()[:1]


def alive(pid: int) -> bool:
    """Whether *pid* is present and has not exited."""
    return process_state(pid) not in ("", "Z")


def wait_until(condition: object, *, timeout: float = 30.0) -> None:
    deadline = time.monotonic() + timeout
    while not condition():  # type: ignore[operator]
        assert time.monotonic() < deadline, "timed out"
        time.sleep(0.02)


@pytest.mark.skipif(sys.platform == "win32", reason="requires POSIX zombie processes and ps")
def test_liveness_distinguishes_running_and_zombie_children_without_procfs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    read_text = Path.read_text

    def without_procfs(path: Path, *args: object, **kwargs: object) -> str:
        if path.is_relative_to("/proc"):
            raise FileNotFoundError(path)
        return read_text(path, *args, **kwargs)

    with subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"]) as child:
        try:
            monkeypatch.setattr(Path, "read_text", without_procfs)
            assert alive(child.pid), "a running child must be visible without procfs"
            child.terminate()
            wait_until(lambda: process_state(child.pid) == "Z", timeout=5)
            assert not alive(child.pid)
            os.kill(child.pid, 0)  # The child still has a PID because it has not been reaped.
        finally:
            child.kill()


@pytest.mark.skipif(sys.platform == "win32", reason="requires POSIX process states and ps")
@pytest.mark.parametrize(
    ("child_state", "returncode", "stdout", "stderr"),
    [
        ("running", 2, "", "ps: failed diagnostic"),
        ("running", 0, "", ""),
        ("zombie", 2, "", "ps: failed diagnostic"),
        ("zombie", 0, "", ""),
    ],
    ids=["running-ps-error", "running-ps-empty", "zombie-ps-error", "zombie-ps-empty"],
)
def test_process_state_does_not_report_an_existing_pid_missing_after_bad_ps_lookup(
    monkeypatch: pytest.MonkeyPatch, child_state: str, returncode: int, stdout: str, stderr: str
) -> None:
    real_run = subprocess.run
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    try:
        if child_state == "zombie":
            child.terminate()
            wait_until(
                lambda: real_run(["ps", "-o", "stat=", "-p", str(child.pid)], capture_output=True, text=True)
                .stdout.strip().startswith("Z"),
                timeout=5,
            )

        read_text = Path.read_text

        def without_procfs(path: Path, *args: object, **kwargs: object) -> str:
            if path.is_relative_to("/proc"):
                raise FileNotFoundError(path)
            return read_text(path, *args, **kwargs)

        def failed_ps(args: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
            return subprocess.CompletedProcess(args, returncode, stdout, stderr)

        monkeypatch.setattr(Path, "read_text", without_procfs)
        monkeypatch.setattr(subprocess, "run", failed_ps)
        if child_state == "running":
            assert child.poll() is None
        else:
            os.kill(child.pid, 0)  # The zombie still has a PID because its parent has not reaped it.
        with pytest.raises(RuntimeError) as error:
            process_state(child.pid)
        if stderr:
            assert stderr in str(error.value)
    finally:
        if child.poll() is None:
            child.kill()
        child.wait()


@pytest.mark.skipif(sys.platform == "win32", reason="requires POSIX process states and ps")
@pytest.mark.parametrize("returncode", [0, 2], ids=["empty-ps", "failed-ps"])
def test_process_state_reports_missing_only_after_a_failed_ps_lookup_confirms_the_pid_is_gone(
    monkeypatch: pytest.MonkeyPatch, returncode: int
) -> None:
    with subprocess.Popen([sys.executable, "-c", "pass"]) as child:
        child.wait()
        pid = child.pid

    read_text = Path.read_text

    def without_procfs(path: Path, *args: object, **kwargs: object) -> str:
        if path.is_relative_to("/proc"):
            raise FileNotFoundError(path)
        return read_text(path, *args, **kwargs)

    def missing_ps(args: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(args, returncode, "", "ps: no such process")

    monkeypatch.setattr(Path, "read_text", without_procfs)
    monkeypatch.setattr(subprocess, "run", missing_ps)
    assert process_state(pid) == ""


class Hosts:
    """Fake host executables in a folder first on PATH, and the notes that they leave."""

    def __init__(self, tmp_path: Path) -> None:
        self.bin = tmp_path / "bin"
        self.out = tmp_path / "out"
        self.out.mkdir()
        self.repo = init_git_repo(tmp_path / "repo")
        self.env = {"PATH": f"{self.bin}{os.pathsep}{os.environ['PATH']}"}
        self.spawned: list[str] = []

    def write(self, host: str, body: str = "", *, startup_delay: float = 0) -> None:
        prelude = _PRELUDE.format(out=str(self.out), forever=FOREVER, src=str(SRC))
        if startup_delay:
            marker = 'note(HOST + ".pid", os.getpid())'
            assert marker in prelude
            prelude = prelude.replace(marker, f"time.sleep({startup_delay!r})\n{marker}", 1)
        write_executable(self.bin / host, f"HOST = {host!r}\n{prelude}{body}")

    def note(self, name: str) -> object:
        return json.loads((self.out / name).read_text(encoding="utf-8"))

    def has(self, name: str) -> bool:
        return (self.out / name).exists()

    def start(self, host: str = "agy") -> None:
        code, _, err = run_cli(["coord", "--host", host, "--no-attach"], cwd=self.repo, env=self.env)
        assert code == 0, err

    def run(self, *argv: str) -> dict[str, object]:
        """Run the pane's loop to its end, as tmux does, and return what it reports."""
        code, out, err = run_cli(["_coord-run", "--json", *argv], cwd=self.repo, env=self.env)
        assert code == 0, err
        return json.loads(out[out.index("{"):])

    def stop_all(self) -> None:
        for path in self.out.glob("*pid"):
            pid = json.loads(path.read_text(encoding="utf-8"))
            if alive(pid):
                os.kill(pid, signal.SIGKILL)


@pytest.fixture
def hosts(tmp_path: Path) -> Iterator[Hosts]:
    if sys.platform == "win32":
        pytest.skip("requires POSIX host scripts, signals and process groups in a tmux pane")
    found = Hosts(tmp_path)
    user_config().write_text(
        "[coord]\nhandoff_grace_seconds = 0.2\nhandoff_terminate_seconds = 1\n", encoding="utf-8"
    )
    try:
        yield found
    finally:
        found.stop_all()


def ends(result: dict[str, object]) -> list[tuple[str, str]]:
    return [(a["host"], a["ended"]) for a in result["attachments"]]  # type: ignore[index,union-attr]


def test_a_handoff_ends_the_running_host_and_starts_the_next_one_without_a_keystroke(
    hosts: Hosts, fake_tmux_bin: Path
) -> None:
    hosts.write(
        "agy",
        "signal.signal(signal.SIGTERM, lambda *_: (note('agy.sigterm'), sys.exit(0)))\n" + HANDOFF + STAY,
    )
    hosts.write("codex", "note('codex.argv', sys.argv[1:])\n")
    code, out, err = run_cli(["coord", "--host", "agy", "--no-attach", "--json"], cwd=hosts.repo, env=hosts.env)
    assert code == 0, err
    tmux = json.loads(out)["tmux"]

    started = time.monotonic()
    result = hosts.run("--tmux-socket", tmux["socket"], "--tmux-session", tmux["session"])

    assert time.monotonic() - started < FOREVER / 2
    assert ends(result) == [("agy", "supervisor-terminated"), ("codex", "self-exit")]
    assert result["exited_reason"] == "exited"
    assert hosts.has("agy.sigterm"), "the host was not asked to leave before it was killed"
    assert not alive(hosts.note("agy.pid"))
    assert hosts.note("codex.argv") == ["Take over."]
    assert result["baton"]["generation"] == 2 and result["baton"]["host"] == "codex"
    status = [c[-1].split("#[default] ")[1].strip() for c in tmux_calls(fake_tmux_bin) if "status-left" in c]
    assert [s.split(" · ", 3)[3] for s in status] == ["gen:1 · agy", "gen:2 · codex"]


def test_a_host_that_ignores_sigterm_is_killed_after_the_bound_with_its_children(hosts: Hosts) -> None:
    hosts.write(
        "agy",
        "signal.signal(signal.SIGTERM, signal.SIG_IGN)\nspawn('child.pid', DEAF_SLEEPER)\n" + HANDOFF + STAY,
    )
    hosts.write("codex")
    hosts.start()

    result = hosts.run()

    assert ends(result) == [("agy", "supervisor-terminated"), ("codex", "self-exit")]
    assert result["attachments"][0]["returncode"] == -signal.SIGKILL
    assert not alive(hosts.note("agy.pid"))
    wait_until(lambda: not alive(hosts.note("child.pid")), timeout=5)


def test_a_release_ends_the_running_host_and_the_loop(hosts: Hosts) -> None:
    hosts.write("agy", RELEASE + STAY)
    hosts.start()

    result = hosts.run()

    assert ends(result) == [("agy", "supervisor-terminated")]
    assert result["exited_reason"] == "released"
    assert result["attach_hint"] is None
    assert not alive(hosts.note("agy.pid"))


def test_an_unchanged_baton_never_ends_the_host(hosts: Hosts) -> None:
    # Longer than several polls of the baton and than both bounds together.
    hosts.write("agy", "time.sleep(2.5)\nnote('agy.finished')\nsys.exit(7)\n")
    hosts.start()

    result = hosts.run()

    assert ends(result) == [("agy", "self-exit")]
    assert result["attachments"][0]["returncode"] == 7
    assert result["exited_reason"] == "exited"
    assert hosts.has("agy.finished")


def test_a_host_that_leaves_by_itself_after_its_handoff_is_not_terminated(hosts: Hosts) -> None:
    user_config().write_text("[coord]\nhandoff_grace_seconds = 30\n", encoding="utf-8")
    hosts.write("agy", HANDOFF + "time.sleep(1.5)\nnote('agy.finished')\nsys.exit(3)\n")
    hosts.write("codex")
    hosts.start()

    result = hosts.run()

    assert ends(result) == [("agy", "self-exit"), ("codex", "self-exit")]
    assert result["attachments"][0]["returncode"] == 3
    assert hosts.has("agy.finished"), "the grace window was cut short"


def test_a_single_attachment_is_not_terminated_and_reports_the_pending_handoff(hosts: Hosts) -> None:
    hosts.write("agy", HANDOFF + "time.sleep(2.5)\nnote('agy.finished')\n")
    hosts.write("codex", "note('codex.started')\n")
    hosts.start()

    result = hosts.run("--no-loop")

    assert ends(result) == [("agy", "self-exit")]
    assert result["exited_reason"] == "handoff_pending_no_loop"
    assert hosts.has("agy.finished") and not hosts.has("codex.started")


def test_a_worker_in_its_own_session_survives_the_switch(hosts: Hosts) -> None:
    hosts.write(
        "agy",
        "spawn('worker.pid', SLEEPER, start_new_session=True)\nspawn('child.pid', SLEEPER)\n" + HANDOFF + STAY,
    )
    hosts.write("codex")
    hosts.start()

    result = hosts.run()

    assert ends(result) == [("agy", "supervisor-terminated"), ("codex", "self-exit")]
    wait_until(lambda: not alive(hosts.note("child.pid")), timeout=5)
    assert alive(hosts.note("worker.pid")), "a detached worker was terminated with the host"


def test_a_failed_read_of_the_baton_is_retried_and_never_ends_the_host(hosts: Hosts) -> None:
    hosts.write("agy", "note('agy.running')\ntime.sleep(2)\nPath(OUT / 'agy.running').unlink()\n")
    hosts.start()
    config = load_config(start_dir=hosts.repo)
    failures: list[str] = []

    class Flaky(BatonStore):
        def get_baton(self, name: str) -> dict[str, object] | None:
            if hosts.has("agy.running"):
                error = (sqlite3.OperationalError("database is locked"), PortulaError("store: timed out"))
                failures.append(name)
                raise error[len(failures) % 2]
            return super().get_baton(name)

    result = coord.run_coord_loop(
        store=Flaky(config.roots), config=config, name="portfolio", env={**os.environ, **hosts.env}
    )

    assert len(failures) >= 2
    assert ends(result) == [("agy", "self-exit")]
    assert result["attachments"][0]["returncode"] == 0
    assert result["exited_reason"] == "exited"


def _start_loop(hosts: Hosts, *argv: str, reset_signal: int | None = None, **kwargs: object) -> subprocess.Popen[str]:
    command = ["-P", "-m", "portula", "_coord-run", "--name", "portfolio", "--json", *argv]
    if reset_signal is not None:
        # Ignored signals survive exec. Set the disposition in the launcher, after it has
        # left pytest and before it replaces itself with the coordinator.
        launcher = (
            "import os, signal, sys; signal.signal(int(sys.argv[1]), signal.SIG_DFL); "
            "os.execv(sys.executable, [sys.executable, *sys.argv[2:]])"
        )
        command = ["-P", "-c", launcher, str(reset_signal), *command]
    return subprocess.Popen(
        [sys.executable, *command],
        cwd=hosts.repo, env={**os.environ, **hosts.env, "PYTHONPATH": str(SRC), "PWD": str(hosts.repo)},
        text=True, **kwargs,  # type: ignore[call-overload]
    )


@pytest.mark.parametrize("signum", [signal.SIGTERM, getattr(signal, "SIGHUP", None)])
def test_a_signal_that_stops_the_loop_stops_the_host_and_its_children_too(hosts: Hosts, signum: int) -> None:
    hosts.write("agy", "spawn('child.pid', SLEEPER)\n" + STAY)
    hosts.start()
    # No pipes: a host that outlives the loop would keep them open, and hide that it did.
    loop = _start_loop(
        hosts, reset_signal=signum, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
    )
    try:
        wait_until(lambda: hosts.has("agy.staying"))
        loop.send_signal(signum)
        assert loop.wait(timeout=30) == -signum
    finally:
        loop.kill()
        loop.wait()

    wait_until(lambda: not alive(hosts.note("agy.pid")) and not alive(hosts.note("child.pid")), timeout=5)
    baton = BatonStore(load_config(start_dir=hosts.repo).roots).get_baton("portfolio")
    assert baton is not None and baton["status"] == "active" and baton["generation"] == 1


def test_an_interrupt_sent_to_the_loop_reaches_the_host_and_the_loop_goes_on(hosts: Hosts) -> None:
    hosts.write(
        "agy",
        "signal.signal(signal.SIGINT, lambda *_: note('agy.sigint'))\nnote('agy.staying')\n"
        "while not (OUT / 'agy.sigint').exists():\n    time.sleep(0.05)\ntime.sleep(1)\nsys.exit(5)\n",
    )
    hosts.start()
    loop = _start_loop(hosts, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    try:
        wait_until(lambda: hosts.has("agy.staying"))
        loop.send_signal(signal.SIGINT)
        out, err = loop.communicate(timeout=30)
    finally:
        loop.kill()
    assert loop.returncode == 0, err
    result = json.loads(out)
    assert ends(result) == [("agy", "self-exit")]
    assert result["attachments"][0]["returncode"] == 5


def test_a_host_that_suspends_itself_is_resumed_since_the_pane_has_no_shell(hosts: Hosts) -> None:
    hosts.write("agy", "os.kill(os.getpid(), signal.SIGTSTP)\nnote('agy.resumed')\nsys.exit(4)\n")
    hosts.start()

    result = hosts.run()

    assert hosts.has("agy.resumed")
    assert ends(result) == [("agy", "self-exit")]
    assert result["attachments"][0]["returncode"] == 4


def _take_terminal() -> None:
    os.setsid()
    fcntl.ioctl(0, termios.TIOCSCTTY, 0)


def test_each_host_owns_the_keyboard_of_the_pane_and_the_terminal_is_restored_between_them(hosts: Hosts) -> None:
    terminal = (
        "def terminal():\n"
        "    flags = termios.tcgetattr(0)[3]\n"
        "    return {'foreground': os.tcgetpgrp(0) == os.getpgrp(),\n"
        "            'cooked': bool(flags & termios.ICANON and flags & termios.ECHO and flags & termios.ISIG)}\n"
    )
    hosts.write(
        "agy",
        terminal
        + "signal.signal(signal.SIGINT, lambda *_: note('agy.sigint'))\n"
        "note('agy.terminal', terminal())\n"
        "note('agy.line', sys.stdin.readline())\n"
        "while not (OUT / 'agy.sigint').exists():\n    time.sleep(0.05)\n"
        "tty.setraw(0)\nsys.stdout.write('\\x1b[?1049h\\x1b[?25l')\nsys.stdout.flush()\n" + HANDOFF + STAY,
    )
    hosts.write(
        "codex",
        terminal + "note('codex.terminal', terminal())\nnote('codex.line', sys.stdin.readline())\n",
    )
    hosts.start()
    master, slave = os.openpty()
    seen = b""

    def drained(condition: object) -> None:
        nonlocal seen
        deadline = time.monotonic() + 30
        while not condition():  # type: ignore[operator]
            assert time.monotonic() < deadline, seen
            if select.select([master], [], [], 0.05)[0]:
                try:
                    seen += os.read(master, 65536)
                except OSError:  # the pane closed
                    time.sleep(0.05)

    loop = _start_loop(hosts, stdin=slave, stdout=slave, stderr=slave, preexec_fn=_take_terminal)
    os.close(slave)
    try:
        drained(lambda: hosts.has("agy.terminal"))
        os.write(master, b"first\n")
        drained(lambda: hosts.has("agy.line"))
        os.write(master, b"\x03")  # Ctrl+C goes to the host; the loop above it lives on
        drained(lambda: hosts.has("codex.terminal"))
        os.write(master, b"second\n")
        drained(lambda: loop.poll() is not None)
    finally:
        loop.kill()
        loop.wait()
        os.close(master)

    assert loop.returncode == 0, seen
    assert hosts.note("agy.terminal") == {"foreground": True, "cooked": True}
    assert hosts.note("agy.line") == "first\n"
    assert hosts.has("agy.sigint")
    assert hosts.note("codex.terminal") == {"foreground": True, "cooked": True}
    assert hosts.note("codex.line") == "second\n"
    # The killed host's full-screen mode is left and the cursor is shown again, before the next host.
    left = seen.index(b"\x1b[?1049l", seen.index(b"\x1b[?1049h"))
    assert b"\x1b[?25h" in seen[left - 64:left + 64]
    assert not alive(hosts.note("agy.pid"))


def test_the_bounds_are_validated_coord_settings(tmp_path: Path) -> None:
    repo = init_git_repo(tmp_path / "repo")
    code, out, err = run_cli(["config", "show", "--json"], cwd=repo)
    assert code == 0, err
    defaults = json.loads(out)["coord"]
    assert (defaults["handoff_grace_seconds"], defaults["handoff_terminate_seconds"]) == (5.0, 5.0)

    user_config().write_text(
        "[coord]\nhandoff_grace_seconds = 0\nhandoff_terminate_seconds = 60\n", encoding="utf-8"
    )
    code, out, err = run_cli(["config", "show", "--json"], cwd=repo)
    assert code == 0, err
    loaded = json.loads(out)["coord"]
    assert (loaded["handoff_grace_seconds"], loaded["handoff_terminate_seconds"]) == (0.0, 60.0)

    bad = tmp_path / "bad.toml"
    for content in (
        "handoff_grace_seconds = -1", "handoff_grace_seconds = 60.5", "handoff_grace_seconds = true",
        'handoff_grace_seconds = "5"', "handoff_grace_seconds = inf", "handoff_terminate_seconds = 0",
        "handoff_terminate_seconds = 61", "handoff_terminate_seconds = nan",
    ):
        bad.write_text(f"[coord]\n{content}\n", encoding="utf-8")
        with pytest.raises(PortulaError, match=r"must be a number of seconds"):
            load_config(start_dir=repo, config_path=bad)


@pytest.mark.skipif(sys.platform == "win32", reason="requires POSIX SIGTTIN and SIGCONT")
def test_a_host_stopped_for_reading_a_keyboard_it_does_not_own_is_not_resumed_in_a_loop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sent: list[int] = []
    signal_group = supervise._signal_group

    def record(group: int, signum: int) -> None:
        sent.append(signum)
        signal_group(group, signum)

    monkeypatch.setattr(supervise, "_foreground_terminal", lambda: None)
    monkeypatch.setattr(supervise, "_signal_group", record)
    started = time.monotonic()

    run = supervise.run_host(
        [sys.executable, "-c", "import os, signal, time; os.kill(os.getpid(), signal.SIGTTIN); time.sleep(60)"],
        cwd=tmp_path, env=dict(os.environ), should_stop=lambda: time.monotonic() - started > 1.5,
        grace_seconds=0, terminate_seconds=5, poll_seconds=0.1,
    )

    # Stopped the whole time: resumed once, by the supervisor that ended it, so that SIGTERM acts.
    assert sent == [signal.SIGTERM, signal.SIGCONT]
    assert (run.ended, run.returncode) == ("supervisor-terminated", -signal.SIGTERM)


def test_on_windows_an_interrupt_from_the_console_never_ends_the_loop_after_the_host(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The console sends Ctrl+C to the loop as well as to the host. There, a signal that a process
    # sends to itself ends it at once, so one that is left over when the host exits is dropped.
    killed: list[tuple[int, int]] = []
    monkeypatch.setattr(supervise, "_WINDOWS", True)
    monkeypatch.setattr(os, "kill", lambda pid, signum: killed.append((pid, signum)))
    interrupted: list[bool] = []
    real_popen = subprocess.Popen

    class Job:
        def assign_process(self, pid: int) -> None:
            pass

        def resume_process(self, pid: int) -> None:
            pass

        def terminate(self, exit_code: int = 1) -> None:
            raise AssertionError("the self-exiting host must not end its job")

        def close(self) -> None:
            pass

    def launch(argv: list[str], **kwargs: object) -> subprocess.Popen[bytes]:
        kwargs.pop("creationflags", None)  # This test runs on POSIX with the Windows loop branch.
        return real_popen(argv, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(supervise.process, "Win32JobObject", Job)
    monkeypatch.setattr(supervise.subprocess, "Popen", launch)

    def interrupt_while_the_host_exits() -> bool:
        if not interrupted:
            interrupted.append(True)
            signal.raise_signal(signal.SIGINT)
            time.sleep(1.5)  # the host is gone before the loop looks at its signals again
        return False

    run = supervise.run_host(
        [sys.executable, "-c", "import time; time.sleep(0.3)"], cwd=tmp_path, env=dict(os.environ),
        should_stop=interrupt_while_the_host_exits, grace_seconds=0, terminate_seconds=1, poll_seconds=0,
    )

    assert interrupted and killed == []
    assert (run.ended, run.returncode) == ("self-exit", 0)


def test_windows_supervisor_assigns_a_suspended_host_to_a_job_and_ends_the_job(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    events: list[object] = []

    class Child:
        pid = 456
        returncode: int | None = None

        def poll(self) -> int | None:
            return self.returncode

        def wait(self, timeout: float | None = None) -> int:
            if self.returncode is None:
                raise subprocess.TimeoutExpired(["host"], timeout)
            return self.returncode

        def kill(self) -> None:
            events.append("kill-host")
            self.returncode = -9

    child = Child()

    class Job:
        def assign_process(self, pid: int) -> None:
            events.append(("assign", pid))

        def resume_process(self, pid: int) -> None:
            events.append(("resume", pid))

        def terminate(self, exit_code: int = 1) -> None:
            events.append(("terminate-job", exit_code))
            child.returncode = -1

        def close(self) -> None:
            events.append("close-job")

    job = Job()
    legacy_tree_ends: list[int] = []
    creation: dict[str, object] = {}

    def launch(argv: list[str], **kwargs: object) -> Child:
        creation.update(kwargs)
        events.append("create-host")
        return child

    monkeypatch.setattr(supervise, "_WINDOWS", True)
    monkeypatch.setattr(supervise.process, "Win32JobObject", lambda: job, raising=False)
    monkeypatch.setattr(supervise.process, "terminate_win32_tree", legacy_tree_ends.append)
    monkeypatch.setattr(supervise.subprocess, "Popen", launch)

    result = supervise.run_host(
        ["host"], cwd=tmp_path, env={}, should_stop=lambda: True,
        grace_seconds=0, terminate_seconds=1, poll_seconds=0,
    )

    assert creation.get("creationflags") == supervise.process.WIN32_CREATE_SUSPENDED
    assert events == [
        "create-host", ("assign", child.pid), ("resume", child.pid), ("terminate-job", 1), "close-job",
    ]
    assert legacy_tree_ends == []
    assert (result.ended, result.returncode) == ("supervisor-terminated", -1)


def test_windows_supervisor_ends_job_when_should_stop_raises(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    events: list[object] = []

    class Child:
        pid = 457
        returncode: int | None = None

        def poll(self) -> int | None:
            return self.returncode

        def wait(self, timeout: float | None = None) -> int:
            if self.returncode is None:
                raise subprocess.TimeoutExpired(["host"], timeout)
            return self.returncode

        def kill(self) -> None:
            events.append("kill-host")
            self.returncode = -9

    child = Child()

    class Job:
        def assign_process(self, pid: int) -> None:
            events.append(("assign", pid))

        def resume_process(self, pid: int) -> None:
            events.append(("resume", pid))

        def terminate(self, exit_code: int = 1) -> None:
            events.append(("terminate-job", exit_code))
            child.returncode = -1

        def close(self) -> None:
            events.append("close-job")

    job = Job()

    def launch(argv: list[str], **kwargs: object) -> Child:
        return child

    def should_stop() -> bool:
        raise ValueError("injected supervisor failure")

    monkeypatch.setattr(supervise, "_WINDOWS", True)
    monkeypatch.setattr(supervise.process, "Win32JobObject", lambda: job, raising=False)
    monkeypatch.setattr(supervise.subprocess, "Popen", launch)

    with pytest.raises(ValueError, match="injected supervisor failure"):
        supervise.run_host(
            ["host"], cwd=tmp_path, env={}, should_stop=should_stop,
            grace_seconds=0, terminate_seconds=1, poll_seconds=0,
        )

    assert events == [
        ("assign", child.pid), ("resume", child.pid), ("terminate-job", 1), "close-job",
    ]


def test_windows_startup_reports_failed_cleanup_when_assignment_and_termination_fail(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    events: list[str] = []

    class Child:
        pid = 458
        returncode: int | None = None

        def poll(self) -> int | None:
            return self.returncode

        def wait(self, timeout: float | None = None) -> int:
            events.append("wait-host")
            raise subprocess.TimeoutExpired(["host"], timeout)

        def kill(self) -> None:
            events.append("kill-host")
            raise OSError("injected proc.kill failure")

    child = Child()

    class Job:
        def assign_process(self, pid: int) -> None:
            events.append("assign-host")
            raise OSError("injected assignment failure")

        def resume_process(self, pid: int) -> None:
            raise AssertionError("failed assignment must not resume the host")

        def terminate(self, exit_code: int = 1) -> None:
            events.append("terminate-job")
            raise OSError("injected TerminateJobObject failure")

        def close(self) -> None:
            events.append("close-job")

    job = Job()

    def launch(argv: list[str], **kwargs: object) -> Child:
        events.append("create-suspended-host")
        return child

    def should_stop() -> bool:
        raise AssertionError(
            "startup cleanup defect: failed job assignment must not reach the running loop"
        )

    monkeypatch.setattr(supervise, "_WINDOWS", True)
    monkeypatch.setattr(supervise.process, "Win32JobObject", lambda: job, raising=False)
    monkeypatch.setattr(supervise.subprocess, "Popen", launch)

    with pytest.raises(BaseExceptionGroup, match="startup cleanup") as raised:
        supervise.run_host(
            ["host"], cwd=tmp_path, env={}, should_stop=should_stop,
            grace_seconds=0, terminate_seconds=1, poll_seconds=0,
        )

    errors = "\n".join(str(error) for error in raised.value.exceptions)
    assert "injected assignment failure" in errors
    assert "injected TerminateJobObject failure" in errors
    assert "injected proc.kill failure" in errors
    assert "could not be confirmed" in errors
    assert events == [
        "create-suspended-host", "assign-host", "terminate-job", "kill-host", "wait-host", "close-job",
    ]
