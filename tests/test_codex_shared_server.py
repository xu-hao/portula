"""Codex coordinators when Codex's terminals share one background server.

By default a Codex terminal starts a server in a process group of its own. The server runs the
sessions, hooks and tools of every later terminal too, with the environment of the one that started
it, and outlives that one. This stand-in does the same, and has the ``--no-daemon`` option.
"""

from collections.abc import Iterator
import json
import os
from pathlib import Path
import signal
import subprocess
import sys

import pytest

from coordinator_pane import Pane
from portula import process
from portula.process import launch_origin
from test_coord_handoff import fake_tmux_bin, init_git_repo, run_cli, tmux_calls  # noqa: F401 (fixture)

_CODEX = f"""#!{sys.executable}
import json, os, socket, subprocess, sys, threading, time
from pathlib import Path

here = Path(__file__).parent
args = sys.argv[1:]
OPTION = (here / "option").read_text()

def run(steps):
    results = []
    for step in steps:
        env = {{**os.environ, "CODEX_THREAD_ID": step["session"]}}
        proc = subprocess.run(step["argv"], input=step["stdin"], env=env, capture_output=True, text=True)
        results.append([proc.returncode, proc.stdout, proc.stderr])
    return results

if args == ["--help"]:
    print("Usage: codex [OPTIONS] [PROMPT]\\n" + OPTION)
elif args[:1] == ["app-server"]:
    server = socket.socket(socket.AF_UNIX)
    os.chdir(here)  # socket paths have a short limit
    server.bind("sock.new")
    server.listen()
    (here / "pid").write_text(str(os.getpid()))
    os.rename("sock.new", "sock")
    def serve(client):
        with client, client.makefile("rw") as stream:
            stream.write(json.dumps(run(json.loads(stream.readline()))) + "\\n")
    while True:
        threading.Thread(target=serve, args=(server.accept()[0],)).start()
else:
    with open(here / "launches.jsonl", "a") as log:
        log.write(json.dumps(args) + "\\n")
    plan = json.loads(os.environ.pop("STUB_PLAN", "") or sys.stdin.read())
    if "--no-daemon" in args:
        if not OPTION:
            sys.exit("error: unexpected argument '--no-daemon'")
        results = run(plan["steps"])
    else:
        if not (here / "sock").exists():
            subprocess.Popen(
                [sys.executable, __file__, "app-server", "--listen", "unix://"], start_new_session=True,
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
        while not (here / "sock").exists():
            time.sleep(0.02)
        cwd = os.getcwd()
        os.chdir(here)
        client = socket.socket(socket.AF_UNIX)
        client.connect("sock")
        os.chdir(cwd)
        with client.makefile("rw") as stream:
            stream.write(json.dumps(plan["steps"]) + "\\n")
            stream.flush()
            results = json.loads(stream.readline())
    Path(plan["out"]).write_text(json.dumps(results))
"""


class Codex:
    """The stand-in, its shared server, and the coordinators that portula starts with it."""

    def __init__(self, folder: Path, repo: Path) -> None:
        self.folder, self.repo, self.runs = folder, repo, 0
        folder.mkdir()
        (folder / "codex").write_text(_CODEX)
        (folder / "codex").chmod(0o755)
        self.has_option(True)
        self.path = f"{folder}{os.pathsep}{os.environ['PATH']}"

    def has_option(self, value: bool) -> None:
        (self.folder / "option").write_text("      --no-daemon  Run without the shared background server" if value else "")

    def server(self) -> int | None:
        pid = self.folder / "pid"
        return int(pid.read_text()) if pid.exists() else None

    def launches(self) -> list[list[str]]:
        return [json.loads(line) for line in (self.folder / "launches.jsonl").read_text().splitlines()]

    @staticmethod
    def session_start(session: str) -> dict[str, object]:
        return {**Pane.portula("hook", "session-start", stdin={"session_id": session}), "session": session}

    @staticmethod
    def portula(session: str, *argv: str) -> dict[str, object]:
        return {**Pane.portula(*argv), "session": session}

    def _plan(self, steps: tuple[dict[str, object], ...]) -> tuple[str, Path]:
        self.runs += 1
        out = self.folder / f"out-{self.runs}.json"
        return json.dumps({"steps": steps, "out": str(out)}), out

    def child(self, *steps: dict[str, object]) -> tuple[dict[str, object], Path]:
        """Return the step in which a coordinator starts another codex, without the option."""
        plan, out = self._plan(steps)
        return {"argv": [str(self.folder / "codex"), "exec"], "stdin": plan, "session": "unused"}, out

    def terminal(self, *steps: dict[str, object]) -> list[list]:
        """Run *steps* in an ordinary Codex session of a plain terminal."""
        plan, out = self._plan(steps)
        subprocess.run(
            ["codex"], cwd=self.repo, env={**os.environ, "PATH": self.path, "STUB_PLAN": plan},
            check=True, timeout=60,
        )
        return json.loads(out.read_text())

    def coordinator(self, workstream: str, *steps: dict[str, object]) -> list[list]:
        """Run *steps* in the Codex that the loop of *workstream*'s pane starts; the pane then ends."""
        plan, out = self._plan(steps)
        code, _, err = run_cli(
            ["_coord-run", "--no-loop", "--workstream", workstream], cwd=self.repo,
            env={"PATH": self.path, "STUB_PLAN": plan, "PYTHONPATH": str(Path(process.__file__).parents[1])},
        )
        assert code == 0, err
        return json.loads(out.read_text())

    def claim(self, workstream: str, *argv: str) -> dict:
        return self.ok("coord", "--workstream", workstream, "--host", "codex", "--no-attach", *argv)

    def ok(self, *argv: str) -> dict:
        code, out, err = run_cli([*argv, "--json"], cwd=self.repo, env={"PATH": self.path})
        assert code == 0, err
        return json.loads(out)

    def sessions(self) -> set[str]:
        return {s["session_id"] for s in self.ok("status")["active_sessions"]}


@pytest.fixture
def codex(tmp_path: Path) -> Iterator[Codex]:
    stand_in = Codex(tmp_path / "codex-bin", init_git_repo(tmp_path / "repo"))
    try:
        yield stand_in
    finally:
        if (pid := stand_in.server()) is not None:
            os.kill(pid, signal.SIGKILL)


def test_a_codex_coordinator_gets_its_role_although_codex_shares_a_server(codex: Codex) -> None:
    codex.claim("cdx")
    ((code, out, err),) = codex.coordinator("cdx", codex.session_start("own"))
    assert (code, err) == (0, "")
    assert "managed coordinator workstream=cdx generation=1 host=codex" in out
    assert codex.sessions() == {"own"}
    assert codex.server() is None


def test_codex_coordinators_keep_their_own_workstreams_beside_a_shared_server(codex: Codex) -> None:
    codex.claim("cdx")
    codex.claim("cdx2")
    # The first coordinator's child starts the server, which keeps that coordinator's environment.
    child, child_out = codex.child(codex.session_start("child"))
    first = codex.coordinator("cdx", codex.session_start("one"), child)
    assert json.loads(child_out.read_text()) == [[0, "{}\n", ""]]
    assert codex.server() is not None

    second, moved = codex.coordinator(
        "cdx2", codex.session_start("two"), codex.portula("two", "handoff", "--to", "claude")
    )
    assert "workstream=cdx2 " in second[1]
    assert moved[0] == 0, moved[2]
    batons = {b["workstream"]: b["generation"] for b in codex.ok("status")["coordinator_batons"]}
    assert batons == {"cdx": 1, "cdx2": 2}
    assert "workstream=cdx " in first[0][1]


def _in_child_pid_namespace() -> bool:
    try:
        return os.readlink("/proc/self/ns/pid") != process._INITIAL_PID_NAMESPACE
    except OSError:
        return True


@pytest.mark.skipif(
    _in_child_pid_namespace(),
    reason="cannot prove no coordinator pane exists after exit inside a child PID namespace",
)
@pytest.mark.parametrize("action", [["--to", "claude"], ["--release"]], ids=["to", "release"])
def test_an_ordinary_session_of_a_server_that_a_coordinator_started_cannot_act_as_it(
    codex: Codex, action: list[str]
) -> None:
    codex.claim("cdx")
    child, _ = codex.child(codex.session_start("child"))
    codex.coordinator("cdx", codex.session_start("own"), child)
    # The pane has ended, its baton is still open, and the server has outlived both.
    before = codex.ok("status")
    started, moved, named = codex.terminal(
        codex.session_start("plain"), codex.portula("plain", "handoff", *action),
        codex.portula("plain", "handoff", *action, "--workstream", "cdx"),
    )
    assert started == [0, "{}\n", ""]
    for code, _, err in (moved, named):
        assert code == 1
        assert "does not run in its pane, so it cannot move the baton" in err
    assert codex.ok("status") == before


@pytest.mark.parametrize("has_option", [True, False], ids=["with-option", "older-codex"])
def test_every_codex_launch_uses_the_option_if_that_codex_has_it(codex: Codex, has_option: bool) -> None:
    codex.has_option(has_option)
    option = ["--no-daemon"] if has_option else []
    plan = codex.claim("cdx", "--prompt", "- Go")["attach_plan"]
    assert plan["argv"] == ["codex", *option, "--", "- Go"]
    codex.coordinator("cdx")
    assert codex.ok("attach", "--workstream", "cdx")["host_argv"] == ["codex", *option]
    codex.coordinator("cdx")  # the pane is started again
    moved = codex.ok("handoff", "--to", "codex", "--workstream", "cdx", "--resume-session-id", "t-1", "--prompt", "Next")
    assert moved["attach_plan"]["argv"] == ["codex", "resume", *option, "t-1", "Next"]
    codex.coordinator("cdx")
    codex.coordinator("cdx")
    assert codex.launches() == [
        [*option, "--", "- Go"], option, ["resume", *option, "t-1", "Next"], ["resume", *option, "t-1"]
    ]


def test_pre_create_leaves_the_prompt_to_the_pane_when_coordinators_run_without_the_server(codex: Codex) -> None:
    codex.claim("cdx")
    moved = codex.ok(
        "handoff", "--to", "codex", "--workstream", "cdx", "--resume-session-id", "t-1", "--prompt", "Next",
        "--pre-create",
    )
    assert moved["pre_created"] is False
    assert "shared background server" in moved["pre_create_skipped_reason"]
    assert (moved["baton"]["launch_mode"], moved["baton"]["pending_prompt"]) == ("tmux", "Next")
    codex.coordinator("cdx")
    assert codex.launches() == [["resume", "--no-daemon", "t-1", "Next"]]


def test_a_codex_that_cannot_be_asked_is_not_launched_and_keeps_the_prompt(codex: Codex) -> None:
    codex.claim("cdx", "--prompt", "Go")
    (codex.folder / "codex").write_text("#!/nonexistent/interpreter\n")
    code, _, err = run_cli(
        ["_coord-run", "--workstream", "cdx"], cwd=codex.repo, env={"PATH": codex.path}
    )
    assert code == 1 and "codex --help failed" in err
    (baton,) = codex.ok("status")["coordinator_batons"]
    assert (baton["status"], baton["pending_prompt"]) == ("pending_launch", "Go")


@pytest.mark.parametrize(
    ("case", "expected"),
    [("system", "outside"), ("container", "outside"), ("sandbox", "unknown"), ("unreadable", "unknown")],
)
def test_no_pane_above_is_certain_only_if_nothing_is_hidden(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str, expected: str
) -> None:
    proc = tmp_path / "proc"

    def add(pid: int, parent: int, *argv: str) -> None:
        (proc / str(pid)).mkdir(parents=True)
        (proc / str(pid) / "cmdline").write_bytes(b"\0".join(a.encode() for a in argv) + b"\0")
        (proc / str(pid) / "stat").write_text(f"{pid} (a) b) S {parent} {pid} {pid} 0\n")

    add(1, 0, "bwrap" if case == "sandbox" else "init")
    monkeypatch.setattr(process.os, "getppid", lambda: 200)
    if case != "unreadable":
        add(os.getppid(), 1, "codex", "app-server")
    if case == "container":  # the coordinator's pane can be seen, and is not above this process
        add(99999999, 1, "python", "-m", "portula", "_coord-run", "--workstream", "ops")
    (proc / "self" / "ns").mkdir(parents=True)
    (proc / "self" / "ns" / "pid").symlink_to("pid:[4026531836]" if case == "system" else "pid:[4026532000]")
    monkeypatch.setattr(process, "_PROC", proc)
    assert launch_origin("ops") == expected
