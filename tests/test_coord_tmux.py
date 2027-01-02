"""End-to-end tests for `portula coord` inside a real, isolated `tmux -L portula-<hash>` server.

Every test runs tmux with a private ``TMUX_TMPDIR`` and ``HOME`` and kills the server it
created in ``finally``, so no personal tmux server, ``~/.tmux.conf``, or host config is touched.
"""

from collections.abc import Callable, Iterator
import contextlib
import hashlib
import io
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import signal
import stat
import struct
import subprocess
import sys
import tempfile
import threading
import time
import venv

import pytest

if sys.platform == "win32":
    pytest.skip("requires the POSIX tmux backend, file modes and pseudo-terminal APIs", allow_module_level=True)

import fcntl
import pty
import termios

from portula import coord as coord_module
from portula.cli import main as cli_main
from portula.config import load_config
from portula.coord import (
    resolve_tmux_target,
    tmux_conf_text,
    tmux_session_name,
    tmux_session_state,
    tmux_session_states,
    tmux_socket_name,
)
from portula.state import StateRoots, validate_store
from portula.store import BatonStore
from portula.validation import PortulaError

TMUX = shutil.which("tmux")
requires_tmux = pytest.mark.skipif(TMUX is None, reason="tmux is not installed")
requires_procfs = pytest.mark.skipif(
    not Path("/proc/self/cmdline").exists(), reason="reads process argv from Linux /proc"
)
SRC = Path(__file__).resolve().parents[1] / "src"
_STRIP_PREFIXES = ("PORTULA_", "TMUX", "CLAUDE_", "CODEX_", "AGY_", "ANTIGRAVITY_")
# Caller variables the fake hosts report back; nothing else from the environment is recorded.
_RECORDED_ENV = ("FAKE_API_KEY", "BIG_VAR", "SEMI_VAR", "FIRST_ONLY", "SECOND_ONLY", "SHARED")


def init_git_repo(path: Path) -> Path:
    path.mkdir(parents=True)
    git_env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "Test User",
        "GIT_AUTHOR_EMAIL": "test@example.com",
        "GIT_COMMITTER_NAME": "Test User",
        "GIT_COMMITTER_EMAIL": "test@example.com",
    }
    subprocess.run(["git", "init", "-q", "-b", "main", str(path)], check=True, env=git_env)
    subprocess.run(
        ["git", "-C", str(path), "commit", "-q", "--allow-empty", "-m", "init"],
        check=True,
        env=git_env,
    )
    return path


def write_executable(path: Path, body: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"#!{sys.executable}\n{body}", encoding="utf-8")
    path.chmod(0o755)


FAKE_HOST = """
import json, os, subprocess, sys, time
from pathlib import Path
HOST = Path(sys.argv[0]).name
if sys.argv[1:] == ["--help"]:
    sys.exit()
CTL = Path({ctl!r})
with open(CTL / "hosts.jsonl", "a", encoding="utf-8") as fh:
    fh.write(json.dumps({{
        "host": HOST,
        "argv": sys.argv[1:],
        "pid": os.getpid(),
        "ppid": os.getppid(),
        "cwd": os.getcwd(),
        "env": {{k: os.environ[k] for k in {recorded!r} if k in os.environ}},
        "pane": os.environ.get("TMUX_PANE"),
        "term": os.environ.get("TERM"),
        "managed": os.environ.get("PORTULA_COORD_MANAGED"),
        "generation": os.environ.get("PORTULA_BATON_GENERATION"),
        "name": os.environ.get("PORTULA_BATON_NAME"),
    }}) + "\\n")
print(f"FAKE-HOST {{HOST}} gen={{os.environ.get('PORTULA_BATON_GENERATION')}} ready", flush=True)
go = CTL / f"{{HOST}}.go"
while not go.exists():
    time.sleep(0.05)
command = json.loads(go.read_text(encoding="utf-8") or "{{}}")
go.unlink()
if command.get("handoff_to"):
    subprocess.run(
        [sys.executable, "-m", "portula", "handoff", "--to", command["handoff_to"],
         "--name", os.environ["PORTULA_BATON_NAME"], "--prompt", command["prompt"]],
        check=True,
    )
"""


class TmuxHarness:
    """Isolated tmux socket dir, fake hosts, and helpers for one test."""

    def __init__(self, tmp_path: Path, sock_dir: Path, repo_name: str = "portfolio") -> None:
        self.repo = init_git_repo(tmp_path / repo_name)
        self.ctl = tmp_path / "ctl"
        self.ctl.mkdir()
        bin_dir = tmp_path / "bin"
        for command in ("agr", "howhard"):
            write_executable(bin_dir / command, "")
        for host in ("agy", "claude", "codex"):
            write_executable(
                bin_dir / host, FAKE_HOST.format(ctl=str(self.ctl), recorded=_RECORDED_ENV)
            )
        home = tmp_path / "home"
        home.mkdir()
        self.env = {
            k: v for k, v in os.environ.items() if not k.startswith(_STRIP_PREFIXES)
        }
        self.env.update(
            {
                "PATH": f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}",
                "TMUX_TMPDIR": str(sock_dir),
                "HOME": str(home),
                "XDG_CONFIG_HOME": str(home / ".config"),
                "XDG_STATE_HOME": str(home / ".local" / "state"),
                "TERM": "xterm-256color",
                # The pane runs `python -P -m portula`; import this checkout, not an install.
                "PYTHONPATH": os.pathsep.join(
                    filter(None, (str(SRC), os.environ.get("PYTHONPATH")))
                ),
            }
        )
        self.state_root = home / ".local" / "state" / "portula"
        self.socket = tmux_socket_name(self.state_root)
        # Server pid -> process start time, so teardown can stop a server it can no longer reach.
        self.server_pids: dict[int, str] = {}

    def cli(self, *argv: str, cwd: Path | None = None) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        code = cli_main(list(argv), stdout=out, stderr=err, env=self.env, cwd=cwd or self.repo)
        if TMUX is not None:
            self.record_server_pid()
        return code, out.getvalue(), err.getvalue()

    def tmux(self, *args: str, timeout: float = 30.0) -> subprocess.CompletedProcess[str]:
        assert TMUX is not None
        return subprocess.run(
            [TMUX, "-L", self.socket, *args],
            env=self.env,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )

    def record_server_pid(self, *, timeout: float = 5.0) -> None:
        """Remember the pid of the server answering on this harness's socket, if any."""
        try:
            proc = self.tmux("display-message", "-p", "#{pid}", timeout=timeout)
        except subprocess.TimeoutExpired:
            return
        raw = proc.stdout.strip()
        if proc.returncode != 0 or not raw.isdigit():
            return
        started = _process_start_time(int(raw))
        if started is not None:
            self.server_pids[int(raw)] = started

    def surviving_server_pids(self) -> list[int]:
        # Matching the start time keeps a recycled pid from being mistaken for the server.
        return [p for p, started in self.server_pids.items() if _process_start_time(p) == started]

    def stop_server(self, *, timeout: float = 5.0) -> list[str]:
        """Stop this harness's tmux server and return a description of anything that leaked."""
        leaks: list[str] = []
        self.record_server_pid(timeout=timeout)
        try:
            self.tmux("kill-server", timeout=timeout)
        except subprocess.TimeoutExpired:
            leaks.append(f"tmux kill-server timed out on {self.socket}")

        def exited() -> bool:
            return not self.surviving_server_pids()

        if not _becomes_true(exited, timeout=timeout):
            for sig in (signal.SIGTERM, signal.SIGKILL):
                for pid in self.surviving_server_pids():
                    leaks.append(f"tmux server {pid} survived kill-server; sent {sig.name}")
                    try:
                        os.kill(pid, sig)
                    except ProcessLookupError:
                        pass
                if _becomes_true(exited, timeout=timeout):
                    break
            leaks.extend(
                f"tmux server {pid} is still running after SIGKILL"
                for pid in self.surviving_server_pids()
            )
        try:
            self.assert_server_cleaned_up()
        except (AssertionError, subprocess.TimeoutExpired) as exc:
            leaks.append(str(exc))
        return leaks

    def hosts(self) -> list[dict[str, object]]:
        log = self.ctl / "hosts.jsonl"
        if not log.exists():
            return []
        # A host may still be appending its record; only parse completed lines.
        complete = log.read_text(encoding="utf-8").split("\n")[:-1]
        return [json.loads(line) for line in complete]

    def launches(self, host: str) -> list[dict[str, object]]:
        return [record for record in self.hosts() if record["host"] == host]

    def wait_for_launch(self, host: str, *, timeout: float = 20.0) -> dict[str, object]:
        wait_for(lambda: self.launches(host), what=f"{host} launch in tmux", timeout=timeout)
        return self.launches(host)[0]

    def new_session(self, name: str) -> None:
        """Start a session as another `portula coord` for *name* would, with no host in it."""
        session = tmux_session_name(name)
        created = self.tmux(
            "new-session", "-d", "-s", session, "--", "sleep", "600", ";",
            "set-option", "-t", f"={session}:", "@portula-baton", name.encode().hex(),
        )
        assert created.returncode == 0, created.stderr

    def session_names(self) -> list[str]:
        return sorted(self.tmux("list-sessions", "-F", "#{session_name}").stdout.split())

    def release(self, host: str, **command: str) -> None:
        tmp = self.ctl / f".{host}.go.tmp"
        tmp.write_text(json.dumps(command), encoding="utf-8")
        tmp.replace(self.ctl / f"{host}.go")

    def server_running(self) -> bool:
        return self.tmux("list-sessions").returncode == 0

    @property
    def socket_path(self) -> Path:
        return Path(self.env["TMUX_TMPDIR"]) / f"tmux-{os.getuid()}" / self.socket

    def assert_server_cleaned_up(self) -> None:
        """Assert the server is dead, then remove its socket file and assert nothing is left.

        tmux leaves the socket file behind when its server exits. The liveness check must come
        first: once the file is unlinked, `list-sessions` fails even against a live server.
        """
        wait_for(lambda: not self.server_running(), what=f"tmux server {self.socket} to exit")
        self.socket_path.unlink(missing_ok=True)
        assert self.tmux("list-sessions").returncode != 0
        assert not os.path.lexists(self.socket_path)


def _process_start_time(pid: int) -> str | None:
    """Return the start time of running process *pid*, or ``None`` if it is gone or a zombie."""
    proc = subprocess.run(
        ["ps", "-o", "stat=", "-o", "lstart=", "-p", str(pid)],
        env={**os.environ, "LC_ALL": "C"},
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    fields = proc.stdout.split(maxsplit=1)
    if proc.returncode != 0 or len(fields) != 2 or fields[0].startswith("Z"):
        return None
    return fields[1].strip()


def _becomes_true(predicate: Callable[[], bool], *, timeout: float) -> bool:
    deadline = time.monotonic() + timeout
    while not predicate():
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.05)
    return True


def status_bar(text: str) -> re.Pattern[bytes]:
    """Match *text* as drawn in the status bar of an attached terminal.

    The coordinator loop also prints `[portula coord] <text>` into the pane; only the status bar
    has style changes between the badge and the text.
    """
    style = rb"(?:\x1b\(B|\x1b\[[0-9;]*m)+"
    return re.compile(rb"\[portula coord\] " + style + rb" *" + re.escape(text.encode()))


def wait_for(predicate: Callable[[], object], *, what: str, timeout: float = 20.0) -> object:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = predicate()
        if value:
            return value
        time.sleep(0.05)
    raise AssertionError(f"timed out waiting for {what}")


@pytest.fixture
def make_harness(tmp_path: Path) -> Iterator[Callable[[str], TmuxHarness]]:
    # Unix socket paths are length-limited; keep the private TMUX_TMPDIR short.
    sock_dir = Path(tempfile.mkdtemp(prefix="agt-", dir="/tmp" if Path("/tmp").is_dir() else None))
    created: list[TmuxHarness] = []

    def factory(repo_name: str) -> TmuxHarness:
        created.append(TmuxHarness(tmp_path, sock_dir, repo_name))
        return created[-1]

    try:
        yield factory
    finally:
        leaks: list[str] = []
        for h in created:
            leaks.extend(h.stop_server())
        leaks.extend(f"untracked tmux socket: {path}" for path in sock_dir.glob("tmux-*/*"))
        shutil.rmtree(sock_dir, ignore_errors=True)
        assert leaks == []
        assert not sock_dir.exists()


@pytest.fixture
def harness(make_harness: Callable[[str], TmuxHarness]) -> TmuxHarness:
    return make_harness("demo")


class PtyClient:
    """Run `portula coord` or `portula attach` on a real pseudo-terminal so tmux can attach."""

    def __init__(self, h: TmuxHarness, *argv: str, cwd: Path | None = None) -> None:
        master, slave = pty.openpty()
        fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", 40, 140, 0, 0))

        def make_controlling_tty() -> None:
            os.setsid()
            fcntl.ioctl(0, termios.TIOCSCTTY, 0)

        self.master = master
        self.closed = False
        self.output = bytearray()
        self.proc = subprocess.Popen(
            [sys.executable, "-m", "portula", *argv],
            cwd=cwd or h.repo,
            # tmux only sends non-ASCII status text (`·`) to a client with a UTF-8 locale.
            env={**h.env, "LC_ALL": "C.UTF-8"},
            stdin=slave,
            stdout=slave,
            stderr=slave,
            preexec_fn=make_controlling_tty,
        )
        os.close(slave)
        self.reader = threading.Thread(target=self._drain, daemon=True)
        self.reader.start()

    def _drain(self) -> None:
        while True:
            try:
                chunk = os.read(self.master, 4096)
            except OSError:
                return
            if not chunk:
                return
            self.output.extend(chunk)

    def send(self, data: bytes) -> None:
        os.write(self.master, data)

    def wait_for_output(
        self, needle: bytes | re.Pattern[bytes], *, start: int = 0, timeout: float = 20.0
    ) -> None:
        pattern = needle if isinstance(needle, re.Pattern) else re.compile(re.escape(needle))
        deadline = time.monotonic() + timeout
        while not pattern.search(bytes(self.output[start:])):
            if time.monotonic() >= deadline:
                raise AssertionError(
                    f"terminal never showed {needle!r}; exit={self.proc.poll()}, "
                    f"output={bytes(self.output[start:])!r}"
                )
            time.sleep(0.05)

    def _close(self) -> None:
        if not self.closed:
            self.closed = True
            os.close(self.master)

    def wait(self, timeout: float = 20.0) -> int:
        try:
            return self.proc.wait(timeout=timeout)
        finally:
            self.reader.join(timeout=5)
            self._close()

    def kill(self) -> None:
        if self.proc.poll() is None:
            self.proc.kill()
            self.proc.wait()
        self.reader.join(timeout=5)
        self._close()


def test_missing_tmux_fails_closed_before_recording_a_baton(tmp_path: Path) -> None:
    repo = init_git_repo(tmp_path / "repo")
    bin_dir = tmp_path / "bin"
    for command in ("codex", "agr", "howhard"):
        write_executable(bin_dir / command, "")
    git = shutil.which("git")
    assert git is not None
    (bin_dir / "git").symlink_to(git)
    env = {"PATH": str(bin_dir), "HOME": str(tmp_path)}

    with pytest.raises(PortulaError, match="tmux is required but was not found on PATH"):
        resolve_tmux_target(state_root=tmp_path, name="demo", env=env, action="coord")

    for argv in (
        ["coord", "--host", "codex", "--no-attach"],
        ["coord", "--host", "codex"],
        ["attach"],
        ["attach", "--print-command"],
    ):
        out, err = io.StringIO(), io.StringIO()
        assert cli_main(argv, stdout=out, stderr=err, env=env, cwd=repo) == 1
        assert "tmux is required" in err.getvalue()
    status_out, status_err = io.StringIO(), io.StringIO()
    assert cli_main(["status", "--json"], stdout=status_out, stderr=status_err, env=env, cwd=repo) == 0
    assert json.loads(status_out.getvalue())["coordinator_batons"] == []


@requires_tmux
def test_tmux_conf_symlink_is_refused_without_touching_its_target(harness: TmuxHarness) -> None:
    # Let portula claim its state root first, then plant the symlink.
    claim_state_root(harness)
    victim = harness.repo.parent / "victim.conf"
    victim.write_text("keep me\n", encoding="utf-8")
    (harness.state_root / "tmux.conf").symlink_to(victim)
    code, _, err = harness.cli("coord", "--host", "codex", "--no-attach")
    assert code == 1
    assert "refusing symlink" in err
    assert victim.read_text(encoding="utf-8") == "keep me\n"
    assert not harness.server_running()


@requires_tmux
def test_canned_tmux_status_detach_reattach_handoff_switch_and_clean_exit(
    make_harness: Callable[[str], TmuxHarness],
) -> None:
    h = make_harness("demo#repo")
    ws = "e2e#1.x"
    session = tmux_session_name(ws)
    pane_target = f"={session}:"

    code, out, err = h.cli(
        "coord", "--name", ws, "--host", "codex", "--prompt", "Start work", "--no-attach", "--json"
    )
    assert code == 0, err
    started = json.loads(out)
    assert started["tmux"]["socket"] == h.socket
    assert started["tmux"]["session"] == session
    assert started["tmux"]["started"] is True
    conf = h.state_root / "tmux.conf"
    assert conf.is_file() and not conf.is_symlink()

    first = wait_for(lambda: h.hosts(), what="first host launch")
    assert isinstance(first, list)
    codex = first[0]
    assert (codex["host"], codex["argv"], codex["generation"]) == ("codex", ["Start work"], "1")
    assert codex["managed"] == "1" and codex["name"] == ws
    assert codex["term"] == "tmux-256color"

    # Isolated server options from the generated config.
    assert h.tmux("show-options", "-gv", "status-position").stdout.strip() == "top"
    assert h.tmux("show-options", "-gv", "prefix").stdout.strip() == "C-]"
    assert h.tmux("show-options", "-gv", "mouse").stdout.strip() == "on"
    assert h.tmux("show-options", "-sv", "extended-keys").stdout.strip() == "on"
    assert h.tmux("show-options", "-gv", "history-limit").stdout.strip() == "50000"
    assert "detach: Ctrl+] d" in h.tmux("show-options", "-gv", "status-right").stdout
    for option in ("window-status-format", "window-status-current-format"):
        shown = h.tmux("show-options", "-gv", option)
        assert (shown.returncode, shown.stdout.strip()) == (0, ""), option
    assert "C-] send-prefix" in h.tmux("list-keys", "-T", "prefix", "C-]").stdout
    assert "detach-client" in h.tmux("list-keys", "-T", "prefix", "d").stdout

    def status_left() -> str:
        return h.tmux("display-message", "-p", "-t", pane_target, "#{T:status-left}").stdout

    # '#' in repo/baton renders literally (escaped), never as a tmux format.
    wait_for(lambda: "baton:e2e#1.x · portfolio-coord · demo#repo · gen:1 · codex" in status_left(), what="gen 1 status")

    # Attach on a real pty from inside an outer tmux (TMUX set), then detach with Ctrl+] d.
    h.env["TMUX"] = "/tmp/outer-tmux-socket,1,0"
    h.env["TMUX_PANE"] = str(codex["pane"])
    client = PtyClient(h, "attach", "--name", ws)
    try:
        wait_for(lambda: h.tmux("list-clients").stdout.strip(), what="client attach")
        client.send(b"\x1d")
        time.sleep(0.2)
        client.send(b"d")
        assert client.wait() == 0
    finally:
        client.kill()
    assert b"tmux session running" in client.output
    assert h.tmux("list-clients").stdout.strip() == ""
    assert h.tmux("has-session", "-t", f"={session}").returncode == 0

    # Detached: codex hands off to agy and exits; the SAME pane launches agy with the prompt.
    h.release("codex", handoff_to="agy", prompt="Successor prompt")
    agy = wait_for(lambda: [x for x in h.hosts() if x["host"] == "agy"], what="agy launch")
    assert isinstance(agy, list)
    assert agy[0]["argv"] == ["-i=Successor prompt"]
    assert agy[0]["generation"] == "2"
    assert agy[0]["pane"] == codex["pane"]
    wait_for(lambda: "baton:e2e#1.x · portfolio-coord · demo#repo · gen:2 · agy" in status_left(), what="gen 2 status")

    # agy exits without a handoff (like /exit): the loop exits 0 and the session closes.
    h.release("agy")
    wait_for(lambda: h.tmux("has-session", "-t", f"={session}").returncode != 0, what="session end")
    wait_for(lambda: not h.server_running(), what="server exit")

    # `portula attach` recreates the session from the persisted active baton and resumes agy.
    client = PtyClient(h, "attach", "--name", ws)
    try:
        relaunch = wait_for(lambda: h.hosts()[2:], what="agy relaunch on attach")
        assert isinstance(relaunch, list)
        assert (relaunch[0]["host"], relaunch[0]["argv"], relaunch[0]["generation"]) == ("agy", [], "2")
        h.release("agy")
        assert client.wait() == 0
    finally:
        client.kill()
    assert b"tmux session stopped" in client.output
    h.assert_server_cleaned_up()


@requires_tmux
def test_force_new_kills_prior_session_and_release_closes_cleanly(harness: TmuxHarness) -> None:
    h = harness
    code, out, err = h.cli("coord", "--host", "codex", "--no-attach", "--json")
    assert code == 0, err
    first = wait_for(lambda: h.hosts(), what="codex launch")
    assert isinstance(first, list)
    old_pid = int(first[0]["pid"])

    code, out, err = h.cli("coord", "--host", "claude", "--force-new", "--no-attach", "--json")
    assert code == 0, err
    assert json.loads(out)["action"] == "override"
    claude = wait_for(lambda: [x for x in h.hosts() if x["host"] == "claude"], what="claude launch")
    assert isinstance(claude, list)
    argv = claude[0]["argv"]
    assert argv[0] == "--session-id" and argv[2:] == ["-n", "portula coord (portfolio · gen 2)"]
    wait_for(lambda: not _pid_alive(old_pid), what="old host killed")
    assert h.tmux("list-sessions", "-F", "#{session_name}").stdout.split() == ["portula-portfolio"]

    # Inside the pane, `portula handoff --release` then exit closes the session cleanly.
    code, _, err = h.cli("handoff", "--release")
    assert code == 0, err
    h.release("claude")
    h.assert_server_cleaned_up()


# ---------------------------------------------------------------------------
# Sessions sharing one server
# ---------------------------------------------------------------------------


@requires_tmux
def test_second_baton_starts_while_another_runs_in_the_same_repository(
    harness: TmuxHarness,
) -> None:
    h = harness
    code, _, err = h.cli("coord", "--name", "a", "--host", "codex", "--no-attach")
    assert code == 0, err
    h.wait_for_launch("codex")

    code, out, err = h.cli("coord", "--name", "b", "--host", "agy", "--no-attach", "--json")
    assert code == 0, err
    assert json.loads(out)["tmux"]["started"] is True
    assert h.session_names() == ["portula-a", "portula-b"]
    assert h.wait_for_launch("agy", timeout=10)["name"] == "b"


@requires_tmux
def test_one_tmux_call_tells_which_batons_have_a_session(harness: TmuxHarness) -> None:
    h = harness
    names = ["a", "b", "never-started"]
    # Before any server runs, and without changing that.
    assert tmux_session_states(h.state_root, names, env=h.env) == dict.fromkeys(names, "absent")
    assert h.tmux("list-sessions").returncode != 0

    for name, host in (("a", "codex"), ("b", "agy")):
        code, _, err = h.cli("coord", "--name", name, "--host", host, "--no-attach")
        assert code == 0, err
        h.wait_for_launch(host)
    assert tmux_session_states(h.state_root, names, env=h.env) == {
        "a": "alive", "b": "alive", "never-started": "absent",
    }
    for name in ("a", "b"):
        assert tmux_session_states(h.state_root, [name], env=h.env)[name] == tmux_session_state(
            resolve_tmux_target(state_root=h.state_root, name=name, env=h.env, action="test"),
            env=h.env,
        )

    # Without tmux there is nothing to ask.
    assert tmux_session_states(h.state_root, names, env={**h.env, "PATH": str(h.repo)}) == dict.fromkeys(names, "—")
    assert tmux_session_states(h.state_root, [], env=h.env) == {}


@requires_tmux
def test_session_running_is_false_once_this_baton_ends_even_if_another_runs(
    harness: TmuxHarness,
) -> None:
    h = harness
    code, _, err = h.cli("coord", "--name", "a", "--host", "codex", "--no-attach")
    assert code == 0, err
    h.wait_for_launch("codex")
    BatonStore(load_config(start_dir=h.repo, env=h.env).roots).start_baton(
        start_dir=h.repo, name="b", host="agy"
    )
    h.new_session("b")

    client = PtyClient(h, "attach", "--name", "b")
    try:
        wait_for(
            lambda: h.tmux("list-clients", "-F", "#{session_name}").stdout.split() == ["portula-b"],
            what="client attached to portula-b",
        )
        assert h.tmux("kill-session", "-t", "=portula-b").returncode == 0
        assert client.wait() == 0
    finally:
        client.kill()
    assert h.session_names() == ["portula-a"]
    assert b"tmux session stopped" in client.output
    assert b"tmux session running" not in client.output


@requires_tmux
def test_one_baton_spans_two_repositories_and_a_folder_outside_both(
    harness: TmuxHarness, tmp_path: Path
) -> None:
    h = harness
    other = init_git_repo(tmp_path / "other")
    outside = tmp_path / "outside"
    outside.mkdir()
    name = ("--name", "billing")
    code, _, err = h.cli("coord", *name, "--host", "codex", "--no-attach")
    assert code == 0, err
    code, _, err = h.cli("coord", "--name", "docs", "--host", "claude", "--no-attach", cwd=other)
    assert code == 0, err
    docs = h.wait_for_launch("claude")
    assert h.wait_for_launch("codex")["cwd"] == str(h.repo)
    assert docs["cwd"] == str(other)
    assert h.session_names() == ["portula-billing", "portula-docs"]

    # The second repository re-attaches to the running coordinator instead of starting one.
    code, out, err = h.cli("coord", *name, "--no-attach", "--json", cwd=other)
    assert code == 0, err
    assert (json.loads(out)["action"], json.loads(out)["tmux"]["started"]) == ("reattach", False)
    code, out, err = h.cli("status", "--json", cwd=outside)
    assert code == 0, err
    assert [b["name"] for b in json.loads(out)["coordinator_batons"]] == ["billing", "docs"]

    # A handoff from outside both: the successor runs in the same pane and the same folder.
    code, _, err = h.cli("handoff", "--to", "agy", "--prompt", "Next", *name, cwd=outside)
    assert code == 0, err
    h.release("codex")
    agy = h.wait_for_launch("agy")
    assert (agy["cwd"], agy["argv"], agy["generation"]) == (str(h.repo), ["-i=Next"], "2")
    left = h.tmux("display-message", "-p", "-t", "=portula-billing:", "#{T:status-left}").stdout
    assert "baton:billing · portfolio-coord · demo · gen:2 · agy" in left

    # Recreated by `attach` from the other repository, it still starts in the first.
    h.release("agy")
    wait_for(lambda: h.session_names() == ["portula-docs"], what="billing session end")
    client = PtyClient(h, "attach", *name, cwd=other)
    try:
        wait_for(lambda: len(h.launches("agy")) == 2, what="agy relaunch")
        assert h.launches("agy")[1]["cwd"] == str(h.repo)
        assert h.launches("claude") == [docs], "the other baton was touched"
        h.release("agy")
        assert client.wait() == 0
    finally:
        client.kill()
    h.release("claude")


@requires_tmux
def test_a_start_folder_deleted_while_running_keeps_the_successor_prompt(
    harness: TmuxHarness, tmp_path: Path
) -> None:
    h = harness
    start = tmp_path / "start"
    start.mkdir()
    name = ("--name", "billing")
    code, _, err = h.cli("coord", *name, "--host", "codex", "--no-attach", cwd=start)
    assert code == 0, err
    h.wait_for_launch("codex")
    code, _, err = h.cli("handoff", "--to", "agy", "--prompt", "Next", *name)
    assert code == 0, err
    start.rmdir()
    h.release("codex")
    pane = "=portula-billing:"
    wait_for(
        lambda: "Press Enter to close" in h.tmux("capture-pane", "-p", "-t", pane).stdout,
        what="the pane to report the missing folder",
    )
    assert h.launches("agy") == []
    baton = BatonStore(load_config(start_dir=h.repo, env=h.env).roots).get_baton("billing")
    assert baton is not None
    assert (baton["status"], baton["pending_prompt"]) == ("pending_launch", "Next")


# ---------------------------------------------------------------------------
# The caller's environment reaches the host without passing through tmux argv
# ---------------------------------------------------------------------------


@requires_tmux
@requires_procfs
def test_caller_secrets_reach_the_host_but_not_the_tmux_server_argv_or_state_dir(
    harness: TmuxHarness,
) -> None:
    h = harness
    canary = "sk-review-canary"
    h.env["FAKE_API_KEY"] = canary

    code, _, err = h.cli("coord", "--host", "codex", "--no-attach")
    assert code == 0, err
    assert h.wait_for_launch("codex")["env"]["FAKE_API_KEY"] == canary

    def argv_contains(pid: str, needle: str) -> bool:
        # Returns a bool so a failure never prints argv, which could hold real caller secrets.
        return needle.encode() in Path(f"/proc/{pid}/cmdline").read_bytes()

    server_pid = h.tmux("display-message", "-p", "#{pid}").stdout.strip()
    # The server forked from the `new-session` client and keeps that argv for its lifetime.
    assert argv_contains(server_pid, "new-session")
    assert not argv_contains(server_pid, canary), "secret value is in the tmux server's argv"
    pane_pid = h.tmux("display-message", "-p", "-t", "=portula-portfolio:", "#{pane_pid}").stdout.strip()
    assert not argv_contains(pane_pid, canary), "secret value is in the pane process's argv"

    assert list(h.state_root.glob(".coord-env*")) == []
    holding_secret = [
        path for path in h.state_root.rglob("*") if path.is_file() and canary.encode() in path.read_bytes()
    ]
    assert holding_secret == []


@requires_tmux
@pytest.mark.parametrize(
    ("name", "value"),
    [("BIG_VAR", "x" * 20480), ("SEMI_VAR", "abc;")],
    ids=["20KB", "trailing-semicolon"],
)
def test_environment_values_that_tmux_argv_cannot_carry_reach_the_host_intact(
    harness: TmuxHarness, name: str, value: str
) -> None:
    h = harness
    h.env[name] = value
    code, _, err = h.cli("coord", "--host", "codex", "--no-attach")
    assert code == 0, err
    assert h.wait_for_launch("codex", timeout=10)["env"] == {name: value}


@requires_tmux
def test_second_baton_gets_its_own_callers_environment_not_the_servers(
    harness: TmuxHarness,
) -> None:
    h = harness
    h.env.update({"FIRST_ONLY": "from-a", "SHARED": "a"})
    code, _, err = h.cli("coord", "--name", "a", "--host", "codex", "--no-attach")
    assert code == 0, err
    assert h.wait_for_launch("codex")["env"] == {"FIRST_ONLY": "from-a", "SHARED": "a"}

    del h.env["FIRST_ONLY"]
    h.env.update({"SECOND_ONLY": "from-b", "SHARED": "b"})
    code, _, err = h.cli("coord", "--name", "b", "--host", "agy", "--no-attach")
    assert code == 0, err
    assert h.wait_for_launch("agy", timeout=10)["env"] == {"SECOND_ONLY": "from-b", "SHARED": "b"}


@requires_tmux
def test_second_baton_can_import_portula_from_its_own_callers_pythonpath(
    harness: TmuxHarness, tmp_path: Path
) -> None:
    h = harness
    # Start the server with the generated config and no PYTHONPATH, as another baton would.
    h.env.pop("PYTHONPATH", None)
    conf = tmp_path / "server.conf"
    conf.write_text(tmux_conf_text(h.state_root), encoding="utf-8")
    started = h.tmux("-f", str(conf), "new-session", "-d", "-s", "portula-a", "--", "sleep", "600")
    assert started.returncode == 0, started.stderr

    # An interpreter with no portula installed: the pane can only import it through PYTHONPATH,
    # which the already-running server does not have.
    bare = tmp_path / "bare-venv"
    venv.EnvBuilder(with_pip=False, symlinks=True).create(bare)
    proc = subprocess.run(
        [str(bare / "bin" / "python"), "-m", "portula", "coord",
         "--name", "b", "--host", "agy", "--no-attach"],
        cwd=h.repo,
        env={**h.env, "PYTHONPATH": str(SRC)},
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert h.wait_for_launch("agy", timeout=10)["name"] == "b"


# ---------------------------------------------------------------------------
# Repository paths, names, and contents are data
# ---------------------------------------------------------------------------


@requires_tmux
@pytest.mark.parametrize(
    "repo_name",
    ["r5#(touch${IFS}pwned)", "r#[bold]x", "r#{session_name}x", "trailing-semi;", "trailing-semi\\;"],
    ids=["format-job", "style", "format-variable", "trailing-semicolon", "trailing-backslash-semicolon"],
)
def test_host_runs_in_the_exact_repository_directory_whatever_its_name(
    make_harness: Callable[[str], TmuxHarness],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    repo_name: str,
) -> None:
    # A `#(...)` job runs in the tmux client's cwd; keep anything it creates inside tmp_path.
    monkeypatch.chdir(tmp_path)
    h = make_harness(repo_name)

    code, _, err = h.cli("coord", "--host", "codex", "--no-attach")
    assert code == 0, err
    if "pwned" in repo_name:
        time.sleep(1.5)  # tmux runs `#(...)` jobs asynchronously
        assert list(tmp_path.rglob("pwned")) == [], "the directory name ran as a shell command"
    assert h.wait_for_launch("codex", timeout=10)["cwd"] == str(h.repo)


@requires_tmux
def test_baton_name_ending_in_a_semicolon_is_not_a_tmux_command_separator(
    harness: TmuxHarness,
) -> None:
    h = harness
    code, _, err = h.cli("coord", "--name", "docs;", "--host", "codex", "--no-attach")
    assert code == 0, err
    assert h.wait_for_launch("codex", timeout=10)["name"] == "docs;"


@requires_tmux
def test_python_modules_in_the_repository_are_not_imported_by_the_pane(
    harness: TmuxHarness, tmp_path: Path
) -> None:
    h = harness
    marker = tmp_path / "imported-from-repo"
    (h.repo / "json.py").write_text(
        f"open({str(marker)!r}, 'a').write('json.py ran\\n')\nraise ImportError('planted')\n",
        encoding="utf-8",
    )
    code, _, err = h.cli("coord", "--host", "codex", "--no-attach")
    assert code == 0, err
    wait_for(lambda: marker.exists() or h.launches("codex"), what="host launch or planted import")
    assert not marker.exists(), "json.py from the repository was executed by the coordinator pane"
    h.wait_for_launch("codex")


# ---------------------------------------------------------------------------
# Attached terminals
# ---------------------------------------------------------------------------


@requires_tmux
def test_coord_without_no_attach_attaches_this_terminal_to_the_live_host_tui(
    harness: TmuxHarness,
) -> None:
    h = harness
    client = PtyClient(h, "coord", "--host", "codex")
    try:
        client.wait_for_output(b"FAKE-HOST codex gen=1 ready")
        assert h.tmux("list-clients", "-F", "#{session_name}").stdout.split() == ["portula-portfolio"]
        assert client.proc.poll() is None
        h.release("codex")
        assert client.wait() == 0
    finally:
        client.kill()
    assert b"tmux session stopped" in client.output


@requires_tmux
def test_attached_terminal_follows_a_handoff_to_the_successor_without_detaching(
    harness: TmuxHarness,
) -> None:
    h = harness
    client = PtyClient(h, "coord", "--host", "codex")
    try:
        client.wait_for_output(b"FAKE-HOST codex gen=1 ready")
        client.wait_for_output(status_bar("baton:portfolio · portfolio-coord · demo · gen:1 · codex"))
        before = h.tmux("list-clients", "-F", "#{client_pid} #{client_tty} #{client_created}").stdout
        assert len(before.splitlines()) == 1
        assert "gen:2".encode() not in client.output
        mark = len(client.output)

        h.release("codex", handoff_to="agy", prompt="Successor prompt")

        client.wait_for_output(b"FAKE-HOST agy gen=2 ready", start=mark)
        client.wait_for_output(status_bar("baton:portfolio · portfolio-coord · demo · gen:2 · agy"), start=mark)
        assert h.wait_for_launch("agy")["argv"] == ["-i=Successor prompt"]
        assert client.proc.poll() is None
        after = h.tmux("list-clients", "-F", "#{client_pid} #{client_tty} #{client_created}").stdout
        assert after == before

        h.release("agy")
        assert client.wait() == 0
    finally:
        client.kill()


@requires_tmux
def test_attach_from_a_pane_of_the_same_server_strips_tmux_from_the_attach_client(
    harness: TmuxHarness, tmp_path: Path
) -> None:
    """tmux refuses `attach-session` when TMUX is set and the client's tty is one of its panes."""
    assert TMUX is not None
    h = harness
    code, _, err = h.cli("coord", "--host", "codex", "--no-attach")
    assert code == 0, err
    h.wait_for_launch("codex")

    # A `tmux` that records what the attach-session child receives, then runs the real one.
    shim_dir = tmp_path / "shim"
    child_env = tmp_path / "attach-child-env.json"
    write_executable(
        shim_dir / "tmux",
        f"""
import json, os, sys
if "attach-session" in sys.argv:
    with open({str(child_env)!r}, "a", encoding="utf-8") as fh:
        seen = {{k: k in os.environ for k in ("TMUX", "TMUX_PANE")}}
        fh.write(json.dumps(seen) + "\\n")
os.execv({TMUX!r}, ["tmux", *sys.argv[1:]])
""",
    )
    result = tmp_path / "attach-result.json"
    runner = tmp_path / "run-attach"
    write_executable(
        runner,
        f"""
import json, os, subprocess, sys
env = {h.env!r}
env["PATH"] = {str(shim_dir)!r} + os.pathsep + env["PATH"]
env["TMUX"], env["TMUX_PANE"] = os.environ["TMUX"], os.environ["TMUX_PANE"]
proc = subprocess.run(
    [sys.executable, "-m", "portula", "attach"],
    cwd={str(h.repo)!r}, env=env, stderr=subprocess.PIPE, text=True,
)
tmp = {str(result) + ".tmp"!r}
with open(tmp, "w", encoding="utf-8") as fh:
    json.dump({{"code": proc.returncode, "stderr": proc.stderr,
               "tmux": env["TMUX"], "pane": env["TMUX_PANE"]}}, fh)
os.replace(tmp, {str(result)!r})
""",
    )
    created = h.tmux(
        "new-session", "-d", "-s", "outer", "-P", "-F", "#{pane_id}", "--",
        sys.executable, str(runner),
    )
    assert created.returncode == 0, created.stderr
    pane_id = created.stdout.strip()

    def attached() -> bool:
        clients = h.tmux("list-clients", "-F", "#{session_name}").stdout.split()
        return clients == ["portula-portfolio"]

    wait_for(lambda: attached() or result.exists(), what="nested attach or its failure")
    assert not result.exists(), result.read_text(encoding="utf-8")
    assert h.tmux("detach-client", "-s", "=portula-portfolio").returncode == 0
    wait_for(result.exists, what="portula attach to return after detach")

    outcome = json.loads(result.read_text(encoding="utf-8"))
    assert outcome["code"] == 0, outcome["stderr"]
    # `portula attach` itself ran with the live server's socket and a real pane of it.
    assert outcome["tmux"].split(",")[0] == str(h.socket_path)
    assert outcome["pane"] == pane_id
    seen = [json.loads(line) for line in child_env.read_text(encoding="utf-8").splitlines()]
    assert seen == [{"TMUX": False, "TMUX_PANE": False}]


def run_pane_command(
    h: TmuxHarness, tmp_path: Path, session: str, argv: list[str], *, terminal: str
) -> tuple[int, str]:
    """Run a CLI command in a real pane and catch any attempt to start an attach client."""
    assert TMUX is not None
    attempt = tmp_path / "attach-attempt"
    shim = tmp_path / "shim"
    write_executable(
        shim / "tmux",
        f"""
import os, sys
from pathlib import Path
if "attach-session" in sys.argv:
    Path({str(attempt)!r}).touch()
    sys.exit(86)
os.execv({TMUX!r}, ["tmux", *sys.argv[1:]])
""",
    )
    ready = tmp_path / "start-command"
    result = tmp_path / "pane-result.json"
    runner = tmp_path / "pane-command"
    write_executable(
        runner,
        f"""
import json, os, pty, subprocess, sys, time
from pathlib import Path
env = os.environ.copy()
env["PATH"] = {str(shim)!r} + os.pathsep + env["PATH"]
assert env["TMUX"] and env["TMUX_PANE"]
terminal = {terminal!r}
stdin = None
stdout = subprocess.PIPE
if terminal == "tty":
    assert os.isatty(0)
    env.pop("TMUX")
    env.pop("TMUX_PANE")
else:
    stdin = subprocess.PIPE
    if terminal == "subpty":
        master, slave = pty.openpty()
        stdout = slave
        socket_path, pid, session_id = env["TMUX"].rsplit(",", 2)
        alias = Path({str(tmp_path / "socket-alias")!r})
        alias.symlink_to(socket_path)
        env["TMUX"] = f"{{alias}},{{pid}},{{session_id}}"
while not Path({str(ready)!r}).exists():
    time.sleep(0.02)
try:
    proc = subprocess.run(
        [sys.executable, "-m", "portula", *{argv!r}],
        env=env, stdin=stdin, stdout=stdout, stderr=subprocess.PIPE, text=True, timeout=10,
    )
finally:
    if terminal == "subpty":
        os.close(slave)
        os.close(master)
tmp = Path({str(result.with_suffix(".tmp"))!r})
tmp.write_text(json.dumps([proc.returncode, proc.stderr]), encoding="utf-8")
tmp.replace({str(result)!r})
""",
    )
    created = h.tmux(
        "split-window", "-d", "-t", f"={session}:", "-c", str(h.repo), "--", str(runner)
    )
    assert created.returncode == 0, created.stderr

    def geometry() -> str:
        proc = h.tmux(
            "list-windows", "-t", f"={session}", "-F", "#{window_id} #{window_height}"
        )
        assert proc.returncode == 0 and proc.stdout.strip(), proc.stderr
        return proc.stdout

    clients = h.tmux("list-clients", "-F", "#{client_tty} #{session_name}")
    assert clients.returncode == 0, clients.stderr
    before = geometry()
    ready.touch()
    wait_for(result.exists, what=f"{argv[0]} to finish inside {session}")
    code, error = json.loads(result.read_text(encoding="utf-8"))
    assert not attempt.exists(), f"{argv[0]} attempted attach-session: {error}"
    assert h.tmux("list-clients", "-F", "#{client_tty} #{session_name}").stdout == clients.stdout
    assert geometry() == before
    return code, error


@requires_tmux
@pytest.mark.parametrize("terminal", ["tty", "pipes", "subpty"])
@pytest.mark.parametrize("action", ["coord", "attach"])
def test_refuses_attaching_a_session_to_itself(
    harness: TmuxHarness, tmp_path: Path, action: str, terminal: str
) -> None:
    h = harness
    code, _, err = h.cli("coord", "--host", "codex", "--no-attach")
    assert code == 0, err
    h.wait_for_launch("codex")

    code, err = run_pane_command(h, tmp_path, "portula-portfolio", [action], terminal=terminal)
    assert code == 1, err
    assert f"{action}: " in err and "baton 'portfolio'" in err and "'portula-portfolio'" in err


@requires_tmux
@pytest.mark.parametrize("argv", [["coord", "--no-attach"], ["attach", "--print-command"]])
def test_can_request_an_attach_plan_inside_its_session(
    harness: TmuxHarness, tmp_path: Path, argv: list[str]
) -> None:
    h = harness
    code, _, err = h.cli("coord", "--host", "codex", "--no-attach")
    assert code == 0, err
    h.wait_for_launch("codex")

    code, err = run_pane_command(h, tmp_path, "portula-portfolio", argv, terminal="pipes")
    assert code == 0, err


@requires_tmux
@pytest.mark.parametrize("chain", [("b",), ("b", "c")])
def test_refuses_attachment_that_would_close_a_session_cycle(
    harness: TmuxHarness, tmp_path: Path, chain: tuple[str, ...]
) -> None:
    h = harness
    for name, host in zip(("a", *chain), ("codex", "agy", "claude"), strict=False):
        code, _, err = h.cli("coord", "--name", name, "--host", host, "--no-attach")
        assert code == 0, err
        h.wait_for_launch(host)

    origin = "a"
    for name in chain:
        created = h.tmux(
            "split-window", "-d", "-t", f"=portula-{origin}:", "-c", str(h.repo),
            "-P", "-F", "#{pane_tty}", "--",
            sys.executable, "-m", "portula", "attach", "--name", name,
        )
        assert created.returncode == 0, created.stderr
        tty = created.stdout.strip()
        wait_for(
            lambda: f"{tty}\tportula-{name}" in h.tmux(
                "list-clients", "-F", "#{client_tty}\t#{session_name}"
            ).stdout.splitlines(),
            what=f"a pane in portula-{origin} to attach to portula-{name}",
        )
        origin = name

    code, err = run_pane_command(
        h, tmp_path, f"portula-{origin}", ["attach", "--name", "a"], terminal="pipes"
    )
    assert code == 1, err
    assert "attach: " in err and "baton 'a'" in err and "'portula-a'" in err and "cycle" in err


@requires_tmux
def test_stale_env_snapshots_of_an_absent_session_are_swept_on_the_next_start(
    harness: TmuxHarness, tmp_path: Path
) -> None:
    h = harness
    code, _, err = h.cli("coord", "--name", "a", "--host", "codex", "--no-attach")
    assert code == 0, err
    h.wait_for_launch("codex")

    # Left behind by a pane that was killed before `_coord-run` read its snapshot.
    stale = h.state_root / ".coord-env.portula-b.killed01.json"
    stale.write_text('{"FAKE_API_KEY": "sk-stale"}', encoding="utf-8")
    other = h.state_root / ".coord-env.portula-b-2.pending1.json"
    other.write_text("{}", encoding="utf-8")
    victim = tmp_path / "victim.json"
    victim.write_text("{}", encoding="utf-8")
    link = h.state_root / ".coord-env.portula-b.planted1.json"
    link.symlink_to(victim)

    code, _, err = h.cli("coord", "--name", "a", "--no-attach")
    assert code == 0, err
    assert stale.exists(), "re-attaching another baton must not sweep this one"

    code, _, err = h.cli("coord", "--name", "b", "--host", "agy", "--no-attach")
    assert code == 0, err
    h.wait_for_launch("agy")
    assert not stale.exists()
    assert other.exists(), "a snapshot belonging to another session was swept"
    assert link.is_symlink() and victim.read_text(encoding="utf-8") == "{}"


# ---------------------------------------------------------------------------
# Generated config, status text, and targets
# ---------------------------------------------------------------------------


@requires_tmux
def test_generated_config_options_are_in_effect_on_the_isolated_server(
    harness: TmuxHarness,
) -> None:
    h = harness
    code, _, err = h.cli("coord", "--host", "codex", "--no-attach")
    assert code == 0, err
    h.wait_for_launch("codex")

    def option(scope: str, name: str) -> str:
        proc = h.tmux("show-options", scope, name)
        assert proc.returncode == 0, proc.stderr
        return proc.stdout.strip()

    assert "*:RGB" in option("-sv", "terminal-features").splitlines()
    assert option("-sv", "focus-events") == "on"
    assert option("-sv", "set-clipboard") == "on"
    assert option("-sv", "escape-time") == "10"
    assert option("-gwv", "allow-passthrough") == "on"
    assert option("-gv", "prefix") == "C-]"

    # `extended-keys-format` was added in tmux 3.5; 3.4 skips it through `-q`, so there only the
    # generated file can show it. A tmux that knows the option must also report it live.
    conf_lines = (h.state_root / "tmux.conf").read_text(encoding="utf-8").splitlines()
    assert "set -sq extended-keys-format csi-u" in conf_lines
    live = h.tmux("show-options", "-sv", "extended-keys-format")
    if live.returncode == 0 and live.stdout.strip():
        assert live.stdout.strip() == "csi-u"


@requires_tmux
def test_only_documented_prefix_keys_are_bound(harness: TmuxHarness) -> None:
    h = harness
    code, _, err = h.cli("coord", "--host", "codex", "--no-attach")
    assert code == 0, err
    expected = {
        "C-]": "send-prefix",
        "d": "detach-client",
        "o": "run-shell",
        "Space": "run-shell",
        "Left": "select-pane",
        "Right": "select-pane",
        ";": "last-pane",
    }

    bindings = h.tmux("list-keys", "-T", "prefix")
    assert bindings.returncode == 0, bindings.stderr
    keys = {}
    for line in bindings.stdout.splitlines():
        words = shlex.split(line)
        key, command = words[words.index("prefix") + 1:][:2]
        keys[key] = command
    assert keys == expected


@requires_tmux
def test_prefix_c_cannot_open_a_window_in_an_attached_client(harness: TmuxHarness) -> None:
    h = harness
    client = PtyClient(h, "coord", "--host", "codex")
    try:
        client.wait_for_output(b"FAKE-HOST codex gen=1 ready")
        before = h.tmux("list-windows", "-t", "=portula-portfolio", "-F", "#{window_id}")
        assert before.returncode == 0 and len(before.stdout.splitlines()) == 1, before.stderr
        client.send(b"\x1d")
        wait_for(
            lambda: h.tmux("list-clients", "-F", "#{client_key_table}").stdout.strip() == "prefix",
            what="the attached client to enter the prefix table",
        )
        client.send(b"c")
        wait_for(
            lambda: h.tmux("list-clients", "-F", "#{client_key_table}").stdout.strip() == "root",
            what="the attached client to process the prefix binding",
        )
        after = h.tmux("list-windows", "-t", "=portula-portfolio", "-F", "#{window_id}")
        assert (after.returncode, after.stdout) == (0, before.stdout)
        assert h.tmux("detach-client", "-s", "=portula-portfolio").returncode == 0
        assert client.wait() == 0
    finally:
        client.kill()


@requires_tmux
def test_status_bar_mouse_bindings_leave_pane_mouse_support_intact(harness: TmuxHarness) -> None:
    h = harness
    code, _, err = h.cli("coord", "--host", "codex", "--no-attach")
    assert code == 0, err
    assert h.tmux("show-options", "-gv", "mouse").stdout.strip() == "on"
    for key in ("WheelUpPane", "MouseDown1Pane"):
        assert h.tmux("list-keys", "-T", "root", key).returncode == 0, key
    bindings = h.tmux("list-keys", "-T", "root")
    assert bindings.returncode == 0, bindings.stderr
    keys = {line.split(" root ", 1)[1].split()[0] for line in bindings.stdout.splitlines()}
    assert keys.isdisjoint({
        "MouseDown3Status", "MouseDown3StatusLeft", "M-MouseDown3Status",
        "M-MouseDown3StatusLeft", "WheelUpStatus", "WheelDownStatus",
    })


def use_state_folder(h: TmuxHarness, name: str) -> None:
    """Keep the harness's store in a folder called *name*."""
    parent = Path(h.env["HOME"]) / name
    h.env["XDG_STATE_HOME"] = str(parent)
    h.state_root = parent / "portula"
    h.socket = tmux_socket_name(h.state_root)


def list_window_panes(h: TmuxHarness, session: str) -> list[dict[str, str]]:
    """Return pane metadata (id, active, left, top, width, height, org tag) for *session*."""
    proc = h.tmux(
        "list-panes", "-t", f"={session}:",
        "-F",
        "#{pane_id}\t#{pane_active}\t#{pane_left}\t#{pane_top}\t#{pane_width}\t#{pane_height}\t#{@portula-org}",
    )
    if proc.returncode != 0:
        return []
    panes: list[dict[str, str]] = []
    for line in proc.stdout.splitlines():
        parts = line.split("\t")
        if len(parts) == 7:
            panes.append({
                "id": parts[0],
                "active": parts[1],
                "left": parts[2],
                "top": parts[3],
                "width": parts[4],
                "height": parts[5],
                "org": parts[6],
            })
    return panes


def wait_for_org_pane(h: TmuxHarness, session: str, *, timeout: float = 20.0) -> dict[str, str]:
    def find() -> dict[str, str] | None:
        return next((p for p in list_window_panes(h, session) if p["org"] == "1"), None)

    pane = wait_for(find, what=f"@portula-org split pane in {session}", timeout=timeout)
    assert isinstance(pane, dict)
    return pane


def wait_for_no_org_pane(h: TmuxHarness, session: str, *, timeout: float = 20.0) -> None:
    wait_for(
        lambda: all(p["org"] != "1" for p in list_window_panes(h, session)),
        what=f"@portula-org split pane to close in {session}",
        timeout=timeout,
    )


@requires_tmux
@pytest.mark.parametrize("folder", ["state", "my state", "a#b", "a;b", "a'b\"c", "$HOME", "#{pane_id}", "%1\\n"])
def test_the_org_chart_opens_in_a_right_split_pane_and_toggles_cleanly(
    harness: TmuxHarness, folder: str
) -> None:
    h = harness
    use_state_folder(h, folder)
    session = tmux_session_name("billing")
    client = PtyClient(h, "coord", "--name", "billing", "--host", "codex")
    try:
        client.wait_for_output(b"FAKE-HOST codex gen=1 ready")
        h.record_server_pid()
        bound = h.tmux("list-keys", "-T", "prefix", "o").stdout
        assert "run-shell" in bound and "display-popup" not in bound
        assert "org: Ctrl+] o" in h.tmux("show-options", "-gv", "status-right").stdout
        client.wait_for_output("org: Ctrl+] o · layout: Ctrl+] Space · detach: Ctrl+] d".encode())

        initial = list_window_panes(h, session)
        assert len(initial) == 1
        coord_pane_id = initial[0]["id"]

        # Open right-hand split pane; coordinator pane stays focused on the left.
        client.send(b"\x1do")
        org_pane = wait_for_org_pane(h, session)
        panes = list_window_panes(h, session)
        assert len(panes) == 2
        coord_pane = next(p for p in panes if p["id"] == coord_pane_id)
        assert int(org_pane["left"]) > int(coord_pane["left"])
        assert coord_pane["active"] == "1" and org_pane["active"] == "0"

        # Wait until the TUI renders this store's content in the right pane.
        wait_for(
            lambda: "baton:billing" in h.tmux("capture-pane", "-p", "-t", org_pane["id"]).stdout,
            what="portula tui to show baton:billing in split pane",
        )
        assert "PORTULA" in h.tmux("capture-pane", "-p", "-t", org_pane["id"]).stdout

        # Focus navigation: Right -> org pane, Left -> coord pane, ';' -> last pane (org).
        client.send(b"\x1d\x1b[C")
        wait_for(
            lambda: any(p["id"] == org_pane["id"] and p["active"] == "1" for p in list_window_panes(h, session)),
            what="Ctrl+] Right to focus org pane",
        )
        client.send(b"\x1d\x1b[D")
        wait_for(
            lambda: any(p["id"] == coord_pane_id and p["active"] == "1" for p in list_window_panes(h, session)),
            what="Ctrl+] Left to focus coordinator pane",
        )
        client.send(b"\x1d;")
        wait_for(
            lambda: any(p["id"] == org_pane["id"] and p["active"] == "1" for p in list_window_panes(h, session)),
            what="Ctrl+] ; to toggle back to org pane",
        )

        # Pressing Ctrl+] o again closes the existing org pane instead of duplicating it.
        client.send(b"\x1do")
        wait_for_no_org_pane(h, session)
        assert len(list_window_panes(h, session)) == 1

        # Re-open, focus it, and quit cleanly with 'q'.
        client.send(b"\x1do")
        org_pane2 = wait_for_org_pane(h, session)
        wait_for(
            lambda: "PORTULA" in h.tmux("capture-pane", "-p", "-t", org_pane2["id"]).stdout,
            what="portula tui to re-open",
        )
        client.send(b"\x1d\x1b[C")
        wait_for(
            lambda: any(p["id"] == org_pane2["id"] and p["active"] == "1" for p in list_window_panes(h, session)),
            what="Ctrl+] Right to focus reopened org pane",
        )
        client.send(b"q")
        wait_for_no_org_pane(h, session)
        assert len(list_window_panes(h, session)) == 1
        h.release("codex")
        assert client.wait() == 0
    finally:
        client.kill()


@requires_tmux
def test_without_textual_the_split_pane_shows_the_plain_chart_until_enter(
    harness: TmuxHarness, tmp_path: Path
) -> None:
    h = harness
    missing = tmp_path / "no-textual" / "textual"
    missing.mkdir(parents=True)
    (missing / "__init__.py").write_text("raise ImportError('not installed')\n", encoding="utf-8")
    h.env["PYTHONPATH"] = f"{missing.parent}{os.pathsep}{h.env['PYTHONPATH']}"
    session = tmux_session_name("billing")
    client = PtyClient(h, "coord", "--name", "billing", "--host", "codex")
    try:
        client.wait_for_output(b"FAKE-HOST codex gen=1 ready")
        h.record_server_pid()
        client.send(b"\x1do")
        org_pane = wait_for_org_pane(h, session)
        wait_for(
            lambda: "Press Enter to close" in h.tmux("capture-pane", "-p", "-t", org_pane["id"]).stdout,
            what="plain org chart fallback in split pane",
        )
        assert "baton:billing" in h.tmux("capture-pane", "-p", "-t", org_pane["id"]).stdout
        client.send(b"\x1d\x1b[C")
        wait_for(
            lambda: any(p["id"] == org_pane["id"] and p["active"] == "1" for p in list_window_panes(h, session)),
            what="focus plain org pane",
        )
        client.send(b"\r")
        wait_for_no_org_pane(h, session)
        client.send(b"\x1dd")
        assert client.wait() == 0
    finally:
        client.kill()


@requires_tmux
def test_org_split_pane_survives_handoff_and_closes_on_permanent_exit(harness: TmuxHarness) -> None:
    h = harness
    session = tmux_session_name("portfolio")
    client = PtyClient(h, "coord", "--host", "codex")
    try:
        client.wait_for_output(b"FAKE-HOST codex gen=1 ready")
        h.record_server_pid()
        client.send(b"\x1do")
        org_pane = wait_for_org_pane(h, session)
        wait_for(
            lambda: "PORTULA" in h.tmux("capture-pane", "-p", "-t", org_pane["id"]).stdout,
            what="org split pane ready",
        )
        # Hand off to agy: the right-hand org pane stays open and keeps the same pane id.
        h.release("codex", handoff_to="agy", prompt="Next gen")
        client.wait_for_output(b"FAKE-HOST agy gen=2 ready")
        panes_after = list_window_panes(h, session)
        assert len(panes_after) == 2
        assert any(p["id"] == org_pane["id"] and p["org"] == "1" for p in panes_after)

        # Permanent exit (/exit without handoff) closes the entire session cleanly.
        h.release("agy")
        assert client.wait() == 0
    finally:
        client.kill()
    h.assert_server_cleaned_up()


@requires_tmux
def test_org_split_pane_closes_on_release_exit(harness: TmuxHarness) -> None:
    h = harness
    session = tmux_session_name("portfolio")
    client = PtyClient(h, "coord", "--host", "codex")
    try:
        client.wait_for_output(b"FAKE-HOST codex gen=1 ready")
        h.record_server_pid()
        client.send(b"\x1do")
        org_pane = wait_for_org_pane(h, session)
        wait_for(
            lambda: "PORTULA" in h.tmux("capture-pane", "-p", "-t", org_pane["id"]).stdout,
            what="org split pane ready",
        )
        code, _, err = h.cli("handoff", "--release")
        assert code == 0, err
        h.release("codex")
        assert client.wait() == 0
    finally:
        client.kill()
    h.assert_server_cleaned_up()


@requires_tmux
def test_org_split_toggles_between_side_by_side_and_top_bottom_with_prefix_space(
    harness: TmuxHarness,
) -> None:
    h = harness
    session = tmux_session_name("billing")
    client = PtyClient(h, "coord", "--name", "billing", "--host", "codex")
    try:
        client.wait_for_output(b"FAKE-HOST codex gen=1 ready")
        h.record_server_pid()
        assert "run-shell" in h.tmux("list-keys", "-T", "prefix", "Space").stdout
        status_right = h.tmux("show-options", "-gv", "status-right").stdout.strip()
        assert "layout: Ctrl+] Space" in status_right
        right_len = int(h.tmux("show-options", "-gv", "status-right-length").stdout.strip())
        assert right_len >= len(" org: Ctrl+] o · layout: Ctrl+] Space · detach: Ctrl+] d ")
        client.wait_for_output("org: Ctrl+] o · layout: Ctrl+] Space · detach: Ctrl+] d".encode())

        # Single-pane case: Ctrl+] Space is a safe no-op.
        initial = list_window_panes(h, session)
        assert len(initial) == 1
        coord_pane_id = initial[0]["id"]
        full_width = int(initial[0]["width"])
        full_height = int(initial[0]["height"])

        client.send(b"\x1d ")
        wait_for(
            lambda: h.tmux("list-clients", "-F", "#{client_key_table}").stdout.strip() == "root",
            what="single-pane Ctrl+] Space to return to root key table",
        )
        time.sleep(0.25)
        assert list_window_panes(h, session) == initial

        # Multi-pane window without a tagged @portula-org pane: Ctrl+] Space is a safe no-op.
        extra = h.tmux(
            "split-window", "-h", "-d", "-t", f"={session}:", "-P", "-F", "#{pane_id}", "--", "sleep", "600"
        )
        assert extra.returncode == 0, extra.stderr
        extra_id = extra.stdout.strip()
        non_org_before = list_window_panes(h, session)
        assert len(non_org_before) == 2 and all(p["org"] != "1" for p in non_org_before)
        client.send(b"\x1d ")
        wait_for(
            lambda: h.tmux("list-clients", "-F", "#{client_key_table}").stdout.strip() == "root",
            what="non-org Ctrl+] Space to return to root key table",
        )
        time.sleep(0.25)
        assert list_window_panes(h, session) == non_org_before
        assert h.tmux("kill-pane", "-t", extra_id).returncode == 0
        wait_for(lambda: len(list_window_panes(h, session)) == 1, what="extra pane to close")

        # Ctrl+] o opens the org pane side-by-side by default with focus in the coordinator pane.
        client.send(b"\x1do")
        org_pane = wait_for_org_pane(h, session)
        panes = list_window_panes(h, session)
        assert len(panes) == 2
        coord_pane = next(p for p in panes if p["id"] == coord_pane_id)
        assert int(coord_pane["left"]) == 0 and int(org_pane["left"]) > 0
        assert int(coord_pane["top"]) == 0 and int(org_pane["top"]) == 0
        assert int(org_pane["width"]) < full_width
        assert coord_pane["active"] == "1" and org_pane["active"] == "0"

        def pane_pair() -> tuple[dict[str, str], dict[str, str]]:
            current = list_window_panes(h, session)
            assert len(current) == 2
            return (
                next(p for p in current if p["id"] == coord_pane_id),
                next(p for p in current if p["id"] == org_pane["id"]),
            )

        # Ctrl+] Space flips side-by-side -> top/bottom without moving focus off the coordinator pane.
        client.send(b"\x1d ")
        wait_for(
            lambda: int(pane_pair()[1]["top"]) > int(pane_pair()[0]["top"]),
            what="Ctrl+] Space to flip side-by-side to top/bottom",
        )
        coord_pane, org_pane = pane_pair()
        assert int(coord_pane["left"]) == 0 and int(org_pane["left"]) == 0
        assert int(coord_pane["top"]) == 0 and int(org_pane["top"]) > 0
        assert int(coord_pane["width"]) == full_width and int(org_pane["width"]) == full_width
        assert int(coord_pane["height"]) < full_height and int(org_pane["height"]) < full_height
        assert coord_pane["active"] == "1" and org_pane["active"] == "0"

        # Focus the org pane, then flip top/bottom -> side-by-side; focus stays on the org pane.
        client.send(b"\x1d;")
        wait_for(lambda: pane_pair()[1]["active"] == "1", what="Ctrl+] ; to focus org pane")
        client.send(b"\x1d ")
        wait_for(
            lambda: int(pane_pair()[1]["left"]) > int(pane_pair()[0]["left"]),
            what="Ctrl+] Space to flip top/bottom back to side-by-side",
        )
        coord_pane, org_pane = pane_pair()
        assert int(coord_pane["left"]) == 0 and int(org_pane["left"]) > 0
        assert int(coord_pane["top"]) == 0 and int(org_pane["top"]) == 0
        assert int(coord_pane["height"]) == full_height and int(org_pane["height"]) == full_height
        assert int(coord_pane["width"]) < full_width and int(org_pane["width"]) < full_width
        assert coord_pane["active"] == "0" and org_pane["active"] == "1"

        # Flip to top/bottom again, close with Ctrl+] o, and reopen: Ctrl+] o still opens side-by-side.
        client.send(b"\x1d ")
        wait_for(
            lambda: int(pane_pair()[1]["top"]) > int(pane_pair()[0]["top"]),
            what="second Ctrl+] Space flip to top/bottom",
        )
        client.send(b"\x1do")
        wait_for_no_org_pane(h, session)
        client.send(b"\x1do")
        reopened = wait_for_org_pane(h, session)
        reopened_panes = list_window_panes(h, session)
        coord_pane = next(p for p in reopened_panes if p["id"] == coord_pane_id)
        assert int(reopened["left"]) > int(coord_pane["left"])
        assert int(reopened["top"]) == int(coord_pane["top"]) == 0
        assert coord_pane["active"] == "1" and reopened["active"] == "0"

        h.release("codex")
        assert client.wait() == 0
    finally:
        client.kill()


@requires_tmux
def test_attaching_gives_a_server_that_already_runs_the_org_key(harness: TmuxHarness) -> None:
    h = harness
    session = tmux_session_name("billing")
    code, _, err = h.cli("coord", "--name", "billing", "--host", "codex", "--no-attach")
    assert code == 0, err
    h.wait_for_launch("codex")
    # As an older release configured it.
    h.tmux("unbind-key", "-T", "prefix", "o")
    h.tmux("unbind-key", "-T", "prefix", "Space")
    h.tmux("unbind-key", "-T", "prefix", "Left")
    h.tmux("unbind-key", "-T", "prefix", "Right")
    h.tmux("unbind-key", "-T", "prefix", ";")
    h.tmux("set-option", "-g", "status-right-length", "50")
    h.tmux("set-option", "-g", "status-right", " detach: Ctrl+] d ")
    added = h.tmux("bind-key", "-T", "prefix", "c", "new-window")
    assert added.returncode == 0, added.stderr
    features = h.tmux("show-options", "-s", "terminal-features").stdout
    client = PtyClient(h, "attach", "--name", "billing")
    try:
        client.wait_for_output("org: Ctrl+] o · layout: Ctrl+] Space · detach: Ctrl+] d".encode())
        bound_o = h.tmux("list-keys", "-T", "prefix", "o").stdout
        assert "run-shell" in bound_o and "display-popup" not in bound_o
        assert "run-shell" in h.tmux("list-keys", "-T", "prefix", "Space").stdout
        assert "select-pane" in h.tmux("list-keys", "-T", "prefix", "Left").stdout
        assert "select-pane" in h.tmux("list-keys", "-T", "prefix", "Right").stdout
        assert "last-pane" in h.tmux("list-keys", "-T", "prefix", ";").stdout
        assert h.tmux("list-keys", "-T", "prefix", "c").stdout == ""
        assert h.tmux("show-options", "-s", "terminal-features").stdout == features

        # The refreshed Space binding works live on the already-running server.
        client.send(b"\x1do")
        org_pane = wait_for_org_pane(h, session)
        assert int(org_pane["left"]) > 0 and int(org_pane["top"]) == 0
        client.send(b"\x1d ")
        wait_for(
            lambda: any(
                p["id"] == org_pane["id"] and int(p["top"]) > 0 and int(p["left"]) == 0
                for p in list_window_panes(h, session)
            ),
            what="refreshed Ctrl+] Space binding to toggle layout live",
        )
        client.send(b"\x1do")
        wait_for_no_org_pane(h, session)
        client.send(b"\x1dd")
        assert client.wait() == 0
    finally:
        client.kill()


@requires_tmux
def test_percent_in_repository_and_baton_names_renders_literally_in_status_bar(
    make_harness: Callable[[str], TmuxHarness],
) -> None:
    h = make_harness("app-100%done")
    ws = "ship-%d"
    code, _, err = h.cli("coord", "--name", ws, "--host", "codex", "--no-attach")
    assert code == 0, err
    h.wait_for_launch("codex")
    rendered = h.tmux(
        "display-message", "-p", "-t", f"={tmux_session_name(ws)}:", "#{T:status-left}"
    ).stdout
    assert "baton:ship-%d · portfolio-coord · app-100%done · gen:1 · codex" in rendered


@requires_tmux
def test_printed_attach_command_cannot_prefix_match_another_baton(
    harness: TmuxHarness,
) -> None:
    h = harness
    code, out, err = h.cli("coord", "--name", "release-ops", "--host", "codex", "--no-attach", "--json")
    assert code == 0, err
    h.wait_for_launch("codex")
    assert json.loads(out)["tmux"]["attach_argv"][-2:] == ["-t", "=portula-release-ops"]
    # A baton with a baton but no running session, whose name prefixes the running one.
    BatonStore(load_config(start_dir=h.repo, env=h.env).roots).start_baton(
        start_dir=h.repo, name="release", host="agy"
    )

    code, out, err = h.cli("attach", "--name", "release", "--print-command", "--json")
    assert code == 0, err
    info = json.loads(out)
    code, text, err = h.cli("attach", "--name", "release", "--print-command")
    assert code == 0, err
    for argv in (info["argv"], info["tmux"]["attach_argv"], shlex.split(info["command"]), shlex.split(text)):
        assert argv == ["tmux", "-L", h.socket, "attach-session", "-t", "=portula-release"]
        # What the printed target selects on the live server: nothing, rather than release-ops.
        assert h.tmux("has-session", "-t", argv[-1]).returncode != 0


COLLIDING = ("a.b", "a_b-" + hashlib.sha256(b"a.b").hexdigest()[:8])


@requires_tmux
@pytest.mark.parametrize("names", [COLLIDING, COLLIDING[::-1]], ids=["dotted-first", "dotted-second"])
def test_batons_whose_names_look_alike_never_touch_each_other(
    harness: TmuxHarness, names: tuple[str, str]
) -> None:
    h = harness
    first, second = names
    start = ("coord", "--host", "codex", "--no-attach", "--json", "--name")
    code, _, err = h.cli(*start, first)
    assert code == 0, err
    pid = h.wait_for_launch("codex")["pid"]
    for argv in ((*start, second), (*start, second, "--force-new"), ("handoff", "--release", "--name", second)):
        code, out, err = h.cli(*argv)
        assert code == 0, err
        assert _process_start_time(pid) is not None
    assert h.session_names() == sorted(map(tmux_session_name, names))
    batons = [x["name"] for x in h.hosts()]
    assert batons.count(first) == 1


@requires_tmux
@pytest.mark.parametrize("tag", [None, "other"], ids=["untagged", "other-baton"])
def test_a_session_of_unknown_origin_is_neither_killed_nor_attached(harness: TmuxHarness, tag: str | None) -> None:
    h = harness
    created = h.tmux("new-session", "-d", "-s", "portula-portfolio", "-P", "-F", "#{pane_pid}", "--", "sleep", "600")
    assert created.returncode == 0, created.stderr
    if tag is not None:
        h.tmux("set-option", "-t", "=portula-portfolio:", "@portula-baton", tag.encode().hex())
    h.record_server_pid()
    pid = int(created.stdout)
    for argv in (["coord", "--host", "codex", "--no-attach"], ["coord", "--host", "codex", "--force-new", "--no-attach"]):
        code, _, err = h.cli(*argv)
        assert code == 1
        assert "session 'portula-portfolio'" in err and "was not started for baton 'portfolio'" in err
    store = BatonStore(load_config(start_dir=h.repo, env=h.env).roots)
    assert store.list_batons() == []
    store.start_baton(name="portfolio", host="codex", start_dir=h.repo)
    code, _, err = h.cli("attach", "--name", "portfolio")
    assert code == 1 and "was left alone" in err
    assert _process_start_time(pid) is not None
    assert h.hosts() == []


@requires_tmux
@pytest.mark.parametrize("tagged", [True, False], ids=["tag", "command"])
def test_a_session_that_an_earlier_release_started_is_recognised(harness: TmuxHarness, tagged: bool) -> None:
    """0.2.0 tagged a session with `@portula-workstream`; its loop names `--workstream`."""
    h = harness
    claim_state_root(h)
    store = BatonStore(load_config(start_dir=h.repo, env=h.env).roots)
    for name, named in (("own", "own"), ("taken", "own")):
        store.start_baton(name=name, host="codex", start_dir=h.repo)
        command = ["sleep", "600"] if tagged else [
            sys.executable, "-c", "import time; time.sleep(600)", "_coord-run", "--workstream", named,
        ]
        created = h.tmux("new-session", "-d", "-s", f"portula-{name}", "--", *command)
        assert created.returncode == 0, created.stderr
        if tagged:
            h.tmux("set-option", "-t", f"=portula-{name}:", "@portula-workstream", named.encode().hex())
    code, out, err = h.cli("coord", "--name", "own", "--no-attach", "--json")
    assert code == 0, err
    assert json.loads(out)["tmux"]["started"] is False
    code, _, err = h.cli("coord", "--name", "taken", "--no-attach")
    assert code == 1 and "was not started for baton 'taken'" in err

    code, out, err = h.cli("coord", "--name", "own", "--host", "agy", "--force-new", "--no-attach", "--json")
    assert code == 0, err
    assert json.loads(out)["tmux"]["started"] is True
    assert h.wait_for_launch("agy")["name"] == "own"


@requires_tmux
@requires_procfs
def test_a_session_that_0_1_0_started_is_reused_and_replaced_under_its_old_name(harness: TmuxHarness) -> None:
    h = harness
    claim_state_root(h)
    store = BatonStore(load_config(start_dir=h.repo, env=h.env).roots)
    name, old_session = COLLIDING[0], f"portula-{COLLIDING[1]}"
    store.start_baton(name=name, host="codex", start_dir=h.repo)
    # 0.1.0 did not tag its sessions; the loop in the pane names the baton.
    created = h.tmux(
        "new-session", "-d", "-s", old_session, "--",
        sys.executable, "-c", "import time; time.sleep(600)", "_coord-run", "--name", name,
    )
    assert created.returncode == 0, created.stderr
    code, out, err = h.cli("coord", "--name", name, "--no-attach", "--json")
    assert code == 0, err
    tmux = json.loads(out)["tmux"]
    assert (tmux["session"], tmux["started"]) == (old_session, False)
    assert h.hosts() == []
    # A baton that now has that name is refused rather than mixed up with it.
    code, _, err = h.cli("coord", "--name", COLLIDING[1], "--host", "codex", "--no-attach")
    assert code == 1 and "was left alone" in err

    code, out, err = h.cli("coord", "--name", name, "--host", "codex", "--force-new", "--no-attach", "--json")
    assert code == 0, err
    assert h.wait_for_launch("codex")["name"] == name
    assert len(h.session_names()) == 1


# ---------------------------------------------------------------------------
# --force-new
# ---------------------------------------------------------------------------


@requires_tmux
def test_force_new_stops_the_old_loop_before_the_new_baton_is_visible(
    harness: TmuxHarness, monkeypatch: pytest.MonkeyPatch
) -> None:
    h = harness
    code, _, err = h.cli("coord", "--host", "codex", "--no-attach")
    assert code == 0, err
    h.wait_for_launch("codex")

    observed: dict[str, bool] = {}
    real_start_baton = BatonStore.start_baton

    def start_baton_then_let_the_old_host_exit(self: BatonStore, **kwargs: object) -> object:
        result = real_start_baton(self, **kwargs)
        # Generation 2 is now committed and visible to any loop that is still running.
        alive = h.tmux("has-session", "-t", "=portula-portfolio").returncode == 0
        observed["old_session_alive_after_commit"] = alive
        if alive:
            # Widen the race deterministically: the old host exits right now, so a surviving
            # loop gets the time it needs to adopt generation 2 and consume its prompt.
            h.release("codex")
            wait_for(lambda: h.launches("agy"), what="old loop adopting the new baton")
        return result

    monkeypatch.setattr(BatonStore, "start_baton", start_baton_then_let_the_old_host_exit)
    code, _, err = h.cli("coord", "--host", "agy", "--force-new", "--prompt", "New work", "--no-attach")
    assert code == 0, err

    def launch_in_the_surviving_session() -> dict[str, object] | None:
        pane_pid = h.tmux("display-message", "-p", "-t", "=portula-portfolio:", "#{pane_pid}").stdout.strip()
        return next((x for x in h.launches("agy") if str(x["ppid"]) == pane_pid), None)

    survivor = wait_for(launch_in_the_surviving_session, what="successor in the surviving session")
    assert isinstance(survivor, dict)
    assert survivor["argv"] == ["-i=New work"], "the pending prompt was consumed by the old loop"
    assert [x["argv"] for x in h.launches("agy")] == [["-i=New work"]]
    assert observed == {"old_session_alive_after_commit": False}


# ---------------------------------------------------------------------------
# The session-start lock
# ---------------------------------------------------------------------------


@contextlib.contextmanager
def hold_session_start_lock(state_root: Path, name: str = "portfolio") -> Iterator[Callable[[], None]]:
    """Hold the session-start lock on an independent fd; yield an idempotent release."""
    fd = os.open(state_root / f"coord-start.portula-{name}.lock", os.O_CREAT | os.O_RDWR, 0o600)
    held = True

    def release() -> None:
        nonlocal held
        if held:
            held = False
            os.close(fd)

    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield release
    finally:
        release()


class CliThread:
    """Run one in-process CLI call in a thread, so a caller stuck on a lock cannot hang the test."""

    def __init__(self, h: TmuxHarness, *argv: str) -> None:
        self.result: tuple[int, str, str] | None = None

        def run() -> None:
            self.result = h.cli(*argv)

        self.thread = threading.Thread(target=run, daemon=True)
        self.thread.start()

    def finish(self, timeout: float = 20.0) -> tuple[int, str, str]:
        self.thread.join(timeout)
        assert not self.thread.is_alive(), "the portula call did not return"
        assert self.result is not None, "the portula call raised"
        return self.result


def claim_state_root(h: TmuxHarness) -> None:
    """Make portula claim the state root by recording a worker through the session-start hook."""
    out_buf = io.StringIO()
    code = cli_main(
        ["hook", "session-start", "--host", "codex"],
        stdin=io.StringIO(json.dumps({"session_id": "s-1", "cwd": str(h.repo)})),
        stdout=out_buf,
        stderr=io.StringIO(),
        env={**h.env, "PORTULA_ROLE": "leaf-worker"},
        cwd=h.repo,
    )
    assert code == 0 and json.loads(out_buf.getvalue()), "session-start hook failed open"
    assert (h.state_root / "store.json").is_file()


@requires_tmux
@pytest.mark.parametrize("started_by_holder", [False, True], ids=["holder-idle", "holder-started-session"])
def test_session_start_waits_for_the_lock_before_sweeping_or_starting(
    harness: TmuxHarness, monkeypatch: pytest.MonkeyPatch, started_by_holder: bool
) -> None:
    h = harness
    claim_state_root(h)
    snapshot = h.state_root / ".coord-env.portula-b.pending1.json"
    snapshot.write_text("{}", encoding="utf-8")

    contended = threading.Event()
    real_flock = fcntl.flock

    def observing_flock(fd: int, operation: int) -> None:
        try:
            real_flock(fd, operation)
        except BlockingIOError:
            contended.set()
            raise

    with hold_session_start_lock(h.state_root, "b") as release:
        monkeypatch.setattr(fcntl, "flock", observing_flock)
        call = CliThread(h, "coord", "--name", "b", "--host", "agy", "--no-attach", "--json")
        try:
            wait_for(
                lambda: contended.is_set() or not call.thread.is_alive(),
                what="portula coord to reach the held lock",
            )
            assert contended.is_set(), f"portula coord did not wait for the lock: {call.result}"
            time.sleep(0.5)
            assert call.thread.is_alive()
            assert snapshot.exists(), "swept while another caller held the lock"
            assert h.session_names() == [], "started while another caller held the lock"
            assert h.hosts() == []
            if started_by_holder:
                BatonStore(load_config(start_dir=h.repo, env=h.env).roots).start_baton(
                    name="b", start_dir=h.repo, host="agy"
                )
                h.new_session("b")
        finally:
            release()
            code, out, err = call.finish()

    assert code == 0, err
    assert json.loads(out)["tmux"]["started"] is (not started_by_holder)
    assert h.session_names() == ["portula-b"]
    if started_by_holder:
        assert snapshot.exists(), "swept the snapshot of a session started while waiting"
        assert h.hosts() == []
    else:
        assert not snapshot.exists()
        h.wait_for_launch("agy")


@requires_tmux
def test_session_start_fails_with_a_clear_error_when_the_lock_stays_held(
    harness: TmuxHarness, monkeypatch: pytest.MonkeyPatch
) -> None:
    h = harness
    claim_state_root(h)
    snapshot = h.state_root / ".coord-env.portula-portfolio.pending1.json"
    snapshot.write_text("{}", encoding="utf-8")
    monkeypatch.setattr(coord_module, "SESSION_START_LOCK_TIMEOUT", 0.3, raising=False)

    with hold_session_start_lock(h.state_root) as release:
        call = CliThread(h, "coord", "--host", "codex", "--no-attach")
        try:
            code, _, err = call.finish(timeout=10)
        finally:
            release()
            call.thread.join(20)
        assert code == 1
        assert "timed out after 0.3s waiting for the session-start lock" in err
        assert str(h.state_root / "coord-start.portula-portfolio.lock") in err
        assert snapshot.exists()
        assert not h.server_running()
        assert h.hosts() == []

    # The same command succeeds once the other caller is done.
    code, _, err = h.cli("coord", "--host", "codex", "--no-attach")
    assert code == 0, err
    h.wait_for_launch("codex")


@requires_tmux
def test_attach_to_a_running_session_does_not_wait_for_the_session_start_lock(
    harness: TmuxHarness,
) -> None:
    h = harness
    code, _, err = h.cli("coord", "--host", "codex", "--no-attach")
    assert code == 0, err
    h.wait_for_launch("codex")

    with hold_session_start_lock(h.state_root) as release:
        printed = CliThread(h, "attach", "--print-command")
        reattach = CliThread(h, "coord", "--no-attach", "--json")
        try:
            code, out, err = printed.finish(timeout=10)
            assert code == 0, err
            assert "attach-session -t =portula-portfolio" in out
            code, out, err = reattach.finish(timeout=10)
            assert code == 0, err
            assert json.loads(out)["tmux"]["started"] is False
        except BaseException:
            release()
            raise

        client = PtyClient(h, "attach")
        try:
            # Well under the lock timeout, so a client that waits for the lock cannot pass.
            wait_for(
                lambda: h.tmux("list-clients", "-F", "#{session_name}").stdout.split() == ["portula-portfolio"],
                what="portula attach to reach the running session while the lock is held",
                timeout=10,
            )
            h.release("codex")
            assert client.wait() == 0
        finally:
            client.kill()


def test_session_start_lock_file_is_private_and_persists(tmp_path: Path) -> None:
    lock = tmp_path / "coord-start.portula-a.lock"
    old_umask = os.umask(0)
    try:
        with coord_module._session_start_lock(tmp_path, "a"):
            assert stat.S_IMODE(lock.lstat().st_mode) == 0o600
    finally:
        os.umask(old_umask)
    inode = lock.lstat().st_ino

    lock.chmod(0o644)
    with coord_module._session_start_lock(tmp_path, "a"):
        assert stat.S_IMODE(lock.lstat().st_mode) == 0o600
    # Unlinking would let a waiter on the old inode and a newcomer on a new one both hold it.
    assert lock.lstat().st_ino == inode


def test_session_start_lock_is_not_taken_on_the_state_directory(tmp_path: Path) -> None:
    fd = os.open(tmp_path, os.O_RDONLY | os.O_DIRECTORY)
    entered = threading.Event()

    def take() -> None:
        with coord_module._session_start_lock(tmp_path, "a"):
            entered.set()

    thread = threading.Thread(target=take, daemon=True)
    try:
        fcntl.flock(fd, fcntl.LOCK_SH)
        thread.start()
        assert entered.wait(5), "a read-only lock on the state directory blocked session starts"
    finally:
        os.close(fd)
        thread.join(5)


@pytest.mark.parametrize("refusal", ["lstat", "O_NOFOLLOW"])
@pytest.mark.parametrize("dangling", [False, True], ids=["existing-target", "dangling"])
def test_session_start_lock_refuses_a_symlink(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, refusal: str, dangling: bool
) -> None:
    victim = tmp_path / "victim"
    if not dangling:
        victim.write_text("keep me\n", encoding="utf-8")
        victim.chmod(0o644)
    state_root = tmp_path / "state"
    state_root.mkdir()
    (state_root / "coord-start.portula-a.lock").symlink_to(victim)
    if refusal == "O_NOFOLLOW":
        # A link planted after the lstat check must still be refused by the open itself.
        monkeypatch.setattr(coord_module, "refuse_symlink", lambda *a, **k: None, raising=False)

    with pytest.raises(PortulaError, match="refusing symlink"):
        with coord_module._session_start_lock(state_root, "a"):
            pass
    if dangling:
        assert not os.path.lexists(victim)
    else:
        assert victim.read_text(encoding="utf-8") == "keep me\n"
        assert stat.S_IMODE(victim.stat().st_mode) == 0o644


def test_session_start_lock_file_is_a_known_lock_not_evidence_of_a_store(tmp_path: Path) -> None:
    capture = tmp_path / "project"
    capture.mkdir()
    store = tmp_path / "state"
    store.mkdir(mode=0o700)
    roots = StateRoots(capture_root=capture, state_root=store, git_common_dir=None)
    lock = store / "coord-start.portula-a.lock"
    lock.touch(mode=0o600)
    validate_store(roots)

    unrelated = store / "notes.txt"
    unrelated.write_text("not portula state\n", encoding="utf-8")
    with pytest.raises(PortulaError, match="refusing unrelated existing directory"):
        validate_store(roots)

    unrelated.unlink()
    lock.unlink()
    lock.symlink_to(tmp_path / "elsewhere")
    with pytest.raises(PortulaError, match="refusing symlink"):
        validate_store(roots)


# ---------------------------------------------------------------------------
# Fixture teardown
# ---------------------------------------------------------------------------


@requires_tmux
@pytest.mark.parametrize(
    ("survivor", "signals"),
    [("unreachable", ["SIGTERM"]), ("wedged", ["SIGTERM", "SIGKILL"])],
)
def test_teardown_stops_a_recorded_server_that_survives_kill_server(
    harness: TmuxHarness, survivor: str, signals: list[str]
) -> None:
    h = harness
    created = h.tmux("new-session", "-d", "-s", "survivor", "--", "sleep", "600")
    assert created.returncode == 0, created.stderr
    h.record_server_pid()
    (pid,) = h.server_pids
    hidden = h.socket_path.with_name("hidden")
    try:
        if survivor == "unreachable":
            h.socket_path.rename(hidden)  # kill-server can no longer connect
        else:
            os.kill(pid, signal.SIGSTOP)  # kill-server hangs, and SIGTERM stays pending
        leaks = h.stop_server(timeout=1.0)
        assert _process_start_time(pid) is None, "the tmux server is still running"
        sent = [f"tmux server {pid} survived kill-server; sent {name}" for name in signals]
        assert [leak for leak in leaks if "survived kill-server" in leak] == sent
        assert not any("still running" in leak for leak in leaks)
    finally:
        if h.surviving_server_pids():
            os.kill(pid, signal.SIGKILL)
        hidden.unlink(missing_ok=True)


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    # In a container where pytest is PID 1, orphaned grandchildren stay zombies until exit.
    return _process_start_time(pid) is not None
