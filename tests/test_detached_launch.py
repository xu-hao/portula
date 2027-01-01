"""The portfolio-coordinator skill's detached launch template, run against real processes.

The template is the fenced ``sh detached-launch`` block of the skill's reference. Tests run it the
way the skill says to: the block, then one call, in a shell that has the portfolio pane's
environment. Hosts are stand-ins. The tables of docs/detached-coordinators.md are recomputed here.
"""

from collections.abc import Callable, Iterator
import contextlib
import json
import os
from pathlib import Path
import shlex
import shutil
import signal
import stat
import subprocess
import sys
import time
from uuid import UUID

from markdown_it import MarkdownIt
import pytest

from portula import process
from portula.coord import build_baton_env_vars
from test_hooks import clean_env, hook, repo, run, start_baton, store_for  # noqa: F401 (repo is a fixture)

pytestmark = pytest.mark.skipif(
    sys.platform != "linux" or shutil.which("setsid") is None,
    reason="the template needs Linux process sessions and util-linux setsid",
)

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
REFERENCE = ROOT / "skills" / "portfolio-coordinator" / "references" / "project-charter-and-relay.md"
REPORT = ROOT / "docs" / "detached-coordinators.md"
SHELLS = ("bash", "sh")
PROJECT = "retry-headers"
GOAL = "Keep Retry-After on 429 retries"
# Set by hosts in the shells of their tools; the portfolio's must not reach another session.
HOST_SESSION_VARS = ("CLAUDE_SESSION_ID", "CODEX_THREAD_ID", "AGY_CONVERSATION_ID",
                     "ANTIGRAVITY_CONVERSATION_ID")

# A headless host: it says what it was started with, may run its session-start hook, then works on.
FAKE_HOST = f"""#!{sys.executable}
import json, os, subprocess, sys, time
mask = os.umask(0)
os.umask(mask)
record = {{
    "umask": mask, "argv": sys.argv[1:], "pid": os.getpid(), "ppid": os.getppid(), "pgid": os.getpgid(0),
    "sid": os.getsid(0), "stdin": os.readlink("/proc/self/fd/0"), "env": dict(os.environ),
}}
if os.environ.get("FAKE_HOOK"):
    hook = subprocess.run(
        [sys.executable, "-m", "portula", "hook", "session-start", "--host", "claude"],
        input=json.dumps({{
            "session_id": os.environ.get("FAKE_SESSION_ID", "child-1"), "cwd": os.getcwd(),
            "source": os.environ.get("FAKE_SOURCE", "startup"),
        }}),
        capture_output=True, text=True, check=True,
    )
    record["hook"] = json.loads(hook.stdout)
with open(os.environ["FAKE_RECORD"] + ".new", "w") as handle:
    json.dump(record, handle)
os.replace(os.environ["FAKE_RECORD"] + ".new", os.environ["FAKE_RECORD"])
print("worker started", flush=True)
time.sleep(120)
"""


def template() -> str:
    tokens = MarkdownIt().parse(REFERENCE.read_text(encoding="utf-8"))
    blocks = [t.content for t in tokens if t.type == "fence" and t.info.split() == ["sh", "detached-launch"]]
    assert len(blocks) == 1, "the reference has one detached launch template"
    return blocks[0]


def wait_for(condition: Callable[[], object], what: str, timeout: float = 20.0) -> object:
    deadline = time.monotonic() + timeout
    while not (value := condition()):
        assert time.monotonic() < deadline, f"timed out waiting for {what}"
        time.sleep(0.02)
    return value


def read_pid(path: Path) -> int:
    return int(wait_for(lambda: path.is_file() and path.read_text().strip(), f"a PID in {path}"))


def wait_gone(pid: int) -> None:
    """Wait until *pid* has exited, collecting it if pytest adopted it."""
    def gone() -> bool:
        with contextlib.suppress(ChildProcessError):
            os.waitpid(pid, os.WNOHANG)
        try:
            stat = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8")
        except (FileNotFoundError, ProcessLookupError):  # collected before the open, or before the read
            return True
        return stat.rpartition(")")[2].split()[0] == "Z"

    wait_for(gone, f"process {pid} to be gone")


@contextlib.contextmanager
def unreaped_child() -> Iterator[tuple[int, subprocess.Popen]]:
    """A child that has exited and stays a zombie until its parent, also yielded, reads end of input."""
    parent = subprocess.Popen(
        [sys.executable, "-c", "import subprocess, sys; "
         "child = subprocess.Popen([sys.executable, '-c', 'pass']); "
         "print(child.pid, flush=True); sys.stdin.read(); child.wait()"],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
    )
    try:
        assert parent.stdout is not None
        pid = int(parent.stdout.readline())
        stat_path = Path(f"/proc/{pid}/stat")
        wait_for(lambda: stat_path.read_text().rpartition(")")[2].split()[0] == "Z",
                 "child to become a zombie")
        yield pid, parent
    finally:
        assert parent.stdin is not None
        parent.stdin.close()
        parent.wait(timeout=10)
        if parent.stdout is not None:
            parent.stdout.close()


def test_wait_gone_accepts_an_unreaped_zombie() -> None:
    with unreaped_child() as (pid, _):
        print(f"child {pid} state Z (unreaped)")
        wait_gone(pid)


def test_wait_gone_accepts_a_child_reaped_while_it_is_read(monkeypatch: pytest.MonkeyPatch) -> None:
    open_path = Path.open
    with unreaped_child() as (pid, parent):
        def open_then_reap(path: Path, *args, **kwargs):
            handle = open_path(path, *args, **kwargs)
            if path == Path(f"/proc/{pid}/stat") and parent.returncode is None:
                assert parent.stdin is not None
                parent.stdin.close()
                parent.wait(timeout=10)  # collects the child between the open and the read
            return handle

        monkeypatch.setattr(Path, "open", open_then_reap)
        wait_gone(pid)
        assert parent.returncode == 0, "the child was not reaped during the read"


def processes_mentioning(text: str) -> list[int]:
    found = []
    for entry in Path("/proc").iterdir():
        if entry.name.isdecimal() and int(entry.name) != os.getpid():
            if any(text in arg for arg in process.process_argv(int(entry.name))):
                found.append(int(entry.name))
    return found


@pytest.fixture(autouse=True)
def stop_everything(tmp_path: Path) -> Iterator[None]:
    """Detached processes outlive their launcher by design, so stop every one a test started."""
    yield
    for _ in range(50):
        left = processes_mentioning(str(tmp_path))
        if not left:
            return
        for pid in left:
            with_suppressed_exit(pid, signal.SIGKILL)
        time.sleep(0.05)
    pytest.fail(f"processes still running: {processes_mentioning(str(tmp_path))}")


def with_suppressed_exit(pid: int, sig: signal.Signals) -> None:
    try:
        os.kill(pid, sig)
    except ProcessLookupError:
        pass


class Portfolio:
    """A managed portfolio pane's shell, and stand-ins for the programs that it starts."""

    def __init__(self, folder: Path, repo: Path, shell: str = "bash") -> None:  # noqa: F811
        self.folder, self.repo, self.shell = folder, repo, shell
        self.bin = folder / "bin"
        self.bin.mkdir()
        for host in ("claude", "codex", "agy", "agr"):
            self.executable(host, FAKE_HOST)
        self.executable("portula", f'#!/bin/sh\nexec "{sys.executable}" -m portula "$@"\n')
        self.pane = start_baton(repo, host="agy", session_id="front-door")
        self.run_dir = folder / "state" / PROJECT
        self.record_path = folder / "record.json"

    def executable(self, name: str, text: str) -> None:
        (self.bin / name).write_text(text, encoding="utf-8")
        (self.bin / name).chmod(0o755)

    def env(self, **extra: str) -> dict[str, str]:
        hosts = {name: f"portfolio-{name.lower()}" for name in HOST_SESSION_VARS}
        stale = {
            "PORTULA_PARENT_NODE": "stale", "PORTULA_PROJECT": "stale", "PORTULA_LABEL": "stale",
            "PORTULA_PROJECT_LAUNCH_ID": "b119b6c1-5465-40f2-a91e-97756bf01d29",
        }
        return clean_env(
            **{**hosts, **stale, **self.pane,
               "PATH": f"{self.bin}{os.pathsep}{os.environ['PATH']}", "PYTHONPATH": str(SRC),
               "FAKE_RECORD": str(self.record_path), **extra},
        )

    def script(self, body: str) -> str:
        variables = f"registry='{self.folder}/portfolio.json'\nproject={PROJECT}\ngoal='{GOAL}'\ndir='{self.run_dir}'\n"
        return f"{template()}\n{variables}{body}\n"

    def run(self, body: str, **env: str) -> subprocess.CompletedProcess[str]:
        strict = [self.shell, "-eu", "-c", self.script(body)]
        return subprocess.run(strict, cwd=self.repo, env=self.env(**env), capture_output=True,
                              text=True, timeout=60, check=False)

    def start(self, body: str, **env: str) -> subprocess.Popen:
        """Start a shell that stands for the TUI: it leads its own session and process group."""
        return subprocess.Popen(
            [self.shell, "-c", self.script(body)], cwd=self.repo, env=self.env(**env),
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            start_new_session=True,
        )

    def launch(self, **env: str) -> dict:
        done = self.run("detach claude -p -- 'brief with spaces'", **env)
        assert done.returncode == 0, done.stderr
        wait_for(self.record_path.is_file, "the stand-in host")
        return json.loads(self.record_path.read_text(encoding="utf-8"))


@pytest.mark.parametrize("shell", SHELLS)
def test_a_detached_coordinator_leads_its_own_session(tmp_path: Path, repo: Path, shell: str) -> None:  # noqa: F811
    portfolio = Portfolio(tmp_path, repo, shell)
    record = portfolio.launch()
    pid = read_pid(portfolio.run_dir / "pid")
    assert (record["pid"], record["pgid"], record["sid"]) == (pid, pid, pid)
    assert record["stdin"] == "/dev/null"
    assert record["argv"] == ["-p", "--", "brief with spaces"]
    wait_for(lambda: "worker started" in (portfolio.run_dir / "launch.log").read_text(), "its output")


def test_the_run_folder_is_private_and_the_coordinator_keeps_the_umask(
    tmp_path: Path, repo: Path  # noqa: F811
) -> None:
    portfolio = Portfolio(tmp_path, repo)
    portfolio.run_dir.mkdir(parents=True)
    portfolio.run_dir.chmod(0o755)  # as an agent that wrote the brief there first may leave it
    (portfolio.run_dir / "brief.md").write_text("brief\n", encoding="utf-8")

    done = portfolio.run("umask 022\ndetach claude -p")
    assert done.returncode == 0, done.stderr
    wait_for(portfolio.record_path.is_file, "the stand-in host")

    assert stat.S_IMODE(portfolio.run_dir.stat().st_mode) == 0o700
    # The coordinator and its workers create files as the portfolio's shell would.
    assert json.loads(portfolio.record_path.read_text(encoding="utf-8"))["umask"] == 0o022


def test_detach_refuses_a_host_that_is_not_installed(tmp_path: Path, repo: Path) -> None:  # noqa: F811
    portfolio = Portfolio(tmp_path, repo)
    done = portfolio.run("detach no-such-host -p")
    assert done.returncode != 0
    assert "no-such-host" in done.stderr
    assert not (portfolio.run_dir / "pid").exists()


@pytest.mark.parametrize("shell", SHELLS)
def test_a_detached_coordinator_gets_the_projects_identity_and_not_the_panes(
    tmp_path: Path, repo: Path, shell: str  # noqa: F811
) -> None:
    portfolio = Portfolio(tmp_path, repo, shell)
    env = portfolio.launch()["env"]
    registration = {key: env.get(key) for key in
                    ("PORTULA_ROLE", "PORTULA_PARENT_NODE", "PORTULA_PROJECT", "PORTULA_LABEL")}
    assert registration == {
        "PORTULA_ROLE": "project-coordinator", "PORTULA_PARENT_NODE": "baton:ops",
        "PORTULA_PROJECT": PROJECT, "PORTULA_LABEL": f"{PROJECT}: {GOAL}",
    }
    pane_identity = set(portfolio.pane) - {"PORTULA_ROLE", "PORTULA_STATE_DIR"}
    assert len(pane_identity) == 6  # managed, name, role, generation, host and session ID
    assert sorted((pane_identity | set(HOST_SESSION_VARS)) & set(env)) == []
    assert env["PORTULA_STATE_DIR"] == portfolio.pane["PORTULA_STATE_DIR"]


def test_the_session_start_hook_registers_the_detached_coordinator(tmp_path: Path, repo: Path) -> None:  # noqa: F811
    portfolio = Portfolio(tmp_path, repo)
    record = portfolio.launch(FAKE_HOOK="1")
    assert "role=project-coordinator" in json.dumps(record["hook"])
    node = store_for(repo).get_org_node("claude:child-1")
    assert node is not None
    assert {key: node[key] for key in ("role", "parent_node_id", "baton", "project", "label")} == {
        "role": "project-coordinator", "parent_node_id": "baton:ops", "baton": "ops",
        "project": PROJECT, "label": f"{PROJECT}: {GOAL}",
    }
    # The portfolio's own conversation is still the only holder of the baton.
    assert store_for(repo).get_baton("ops")["session_id"] == "front-door"


def test_a_detached_launch_can_resume_a_coordinator_or_start_a_successor(
    tmp_path: Path, repo: Path  # noqa: F811
) -> None:
    portfolio = Portfolio(tmp_path, repo)
    first = portfolio.launch(FAKE_HOOK="1")

    assert portfolio.run("stop_detached").returncode == 0
    wait_gone(first["pid"])
    portfolio.record_path.unlink()
    resumed = portfolio.launch(FAKE_HOOK="1", FAKE_SOURCE="resume")
    assert "role=project-coordinator" in json.dumps(resumed["hook"])
    for session, record in (("helper-first", first), ("helper-resume", resumed)):
        assert hook(
            "session-start", {"thread_id": session, "source": "startup"},
            cwd=repo, host="codex",
            **{k: v for k, v in record["env"].items() if k.startswith("PORTULA_")},
        ) == {}

    assert portfolio.run("stop_detached").returncode == 0
    wait_gone(resumed["pid"])
    portfolio.record_path.unlink()
    state = {"PORTULA_STATE_DIR": portfolio.pane["PORTULA_STATE_DIR"]}
    code, _, err = run(["org", "done", "claude:child-1", "--outcome", "completed"], cwd=repo, **state)
    assert code == 0, err
    successor = portfolio.launch(FAKE_HOOK="1", FAKE_SESSION_ID="child-2")
    assert "role=project-coordinator" in json.dumps(successor["hook"])
    assert len({record["env"]["PORTULA_PROJECT_LAUNCH_ID"] for record in (first, resumed, successor)}) == 3

    code, out, err = run(["org", "--all", "--json"], cwd=repo, **state)
    assert code == 0, err
    rows = [row for row in json.loads(out)["nodes"] if row["project"] == PROJECT]
    assert [(row["node_id"], row["role"], row["status"]) for row in rows] == [
        ("claude:child-1", "project-coordinator", "done"),
        ("claude:child-2", "project-coordinator", "active"),
    ]


def test_register_detached_adds_the_row_when_no_hook_did(tmp_path: Path, repo: Path) -> None:  # noqa: F811
    portfolio = Portfolio(tmp_path, repo)
    portfolio.launch()
    done = portfolio.run("register_detached codex")
    assert done.returncode == 0, done.stderr
    node = store_for(repo).get_org_node(f"project:{PROJECT}")
    assert node is not None
    keys = ("role", "parent_node_id", "project", "label", "host", "session_id", "pid")
    assert {key: node[key] for key in keys} == {
        "role": "project-coordinator", "parent_node_id": "baton:ops", "project": PROJECT,
        "label": f"{PROJECT}: {GOAL}", "host": "codex", "session_id": None,
        "pid": read_pid(portfolio.run_dir / "pid"),
    }


def test_detach_fails_loudly_when_nothing_can_start(tmp_path: Path, repo: Path) -> None:  # noqa: F811
    portfolio = Portfolio(tmp_path, repo)
    portfolio.executable("setsid", "#!/bin/sh\nexit 0\n")  # starts nothing, as a killing sandbox would
    slept = tmp_path / "slept"
    finished = subprocess.Popen(["true"])
    finished.wait(timeout=20)
    portfolio.run_dir.mkdir(parents=True)
    (portfolio.run_dir / "pid").write_text(f"{finished.pid}\n")  # left by an earlier run
    done = portfolio.run(f"sleep() {{ echo \"$1\" >>'{slept}'; }}\ndetach claude -p")
    assert done.returncode != 0
    assert "launch.log" in done.stderr
    assert slept.read_text().split() == ["0.1"] * 50  # the report's 5 seconds


def test_detach_starts_no_second_coordinator_while_one_runs(tmp_path: Path, repo: Path) -> None:  # noqa: F811
    portfolio = Portfolio(tmp_path, repo)
    portfolio.launch()
    first = read_pid(portfolio.run_dir / "pid")

    again = portfolio.run("detach claude -p")
    assert again.returncode != 0
    assert "already runs" in again.stderr
    assert read_pid(portfolio.run_dir / "pid") == first
    assert processes_mentioning(str(portfolio.bin / "claude")) == [first]

    # Once it has exited, the same run folder takes its successor or its resumed conversation.
    assert portfolio.run("stop_detached").returncode == 0
    wait_gone(first)
    portfolio.record_path.unlink()
    portfolio.launch()
    assert read_pid(portfolio.run_dir / "pid") != first


@pytest.mark.parametrize("shell", SHELLS)
def test_two_detaches_at_once_start_one_coordinator(
    tmp_path: Path, repo: Path, shell: str  # noqa: F811
) -> None:
    portfolio = Portfolio(tmp_path, repo, shell)
    # Slow to start, so that the second call arrives before the first has written its PID.
    real = shutil.which("setsid")
    portfolio.executable("setsid", f'#!/bin/sh\nsleep 1\nexec "{real}" "$@"\n')
    calls = [
        subprocess.Popen(
            [shell, "-eu", "-c", portfolio.script("detach claude -p")], cwd=repo, env=portfolio.env(),
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        for _ in range(2)
    ]
    errors = [call.communicate(timeout=60)[1] for call in calls]
    assert sorted(call.returncode == 0 for call in calls) == [False, True], errors
    assert "detach:" in "".join(errors)
    wait_for(portfolio.record_path.is_file, "the stand-in host")
    pid = read_pid(portfolio.run_dir / "pid")
    assert processes_mentioning(str(portfolio.bin / "claude")) == [pid]
    # The lock belongs to the launch: the coordinator does not keep it.
    held = {os.readlink(fd) for fd in Path(f"/proc/{pid}/fd").iterdir()}
    assert str((portfolio.run_dir / "lock").resolve()) not in held


@pytest.mark.parametrize("missing", ["setsid", "flock"])
def test_detach_names_the_util_linux_tool_that_is_missing(
    tmp_path: Path, repo: Path, missing: str  # noqa: F811
) -> None:
    portfolio = Portfolio(tmp_path, repo)
    tools = tmp_path / "tools"
    tools.mkdir()
    for name in {"bash", "setsid", "flock"} - {missing}:
        (tools / name).symlink_to(shutil.which(name))
    done = portfolio.run("detach claude -p", PATH=f"{portfolio.bin}{os.pathsep}{tools}")
    assert done.returncode != 0
    assert f"no {missing} on PATH" in done.stderr
    assert not (portfolio.run_dir / "pid").exists()


PLAN_ARGV = {
    "agr": ["exec", "--output-file", "{dir}/worker.jsonl", "--stderr-file", "{dir}/worker.err",
            "route-0123456789ab"],
    "claude": ["-p", "--verbose", "--output-format", "stream-json", "--", "{brief}"],
    "codex": ["exec", "--json", "--", "{brief}"],
    "agy": ["--output-format", "stream-json", "-p", "{brief}"],
}


@pytest.mark.parametrize("program", PLAN_ARGV)
def test_detach_passes_resolved_plan_argv_to_its_program(
    tmp_path: Path, repo: Path, program: str  # noqa: F811
) -> None:
    portfolio = Portfolio(tmp_path, repo)
    brief = 'Role: project-coordinator\nGoal: keep "Retry-After"; leave $HOME alone'
    portfolio.run_dir.mkdir(parents=True)
    (portfolio.run_dir / "brief.md").write_text(brief + "\n", encoding="utf-8")
    plan_argv = [program, *(part.format(dir=portfolio.run_dir, brief=brief) for part in PLAN_ARGV[program])]

    if program == "agr":
        portfolio, _ = routed(tmp_path, repo, auto=True, arguments=shlex.join(plan_argv), instance=portfolio)
    else:
        done = portfolio.run(f"detach {shlex.join(plan_argv)}")
        assert done.returncode == 0, done.stderr
    wait_for(portfolio.record_path.is_file, "the stand-in host")
    argv = json.loads(portfolio.record_path.read_text(encoding="utf-8"))["argv"]
    assert argv == plan_argv[1:]
    if program == "agr":
        assert portfolio.run("portula recover stop claude:child-1").returncode == 0


@pytest.mark.parametrize("shell", SHELLS)
def test_the_watcher_fails_without_a_pid_to_watch(
    tmp_path: Path, repo: Path, shell: str  # noqa: F811
) -> None:
    """Returning would wake the chat as though the coordinator had exited."""
    portfolio = Portfolio(tmp_path, repo, shell)
    fresh = subprocess.run(  # the block pasted into a new shell, with nothing set
        [shell, "-c", f"{template()}\nwatch_detached\n"], cwd=repo, env=portfolio.env(),
        capture_output=True, text=True, timeout=60, check=False,
    )
    assert fresh.returncode != 0
    assert "run folder" in fresh.stderr
    empty = portfolio.run("watch_detached")
    assert empty.returncode != 0
    assert "no PID" in empty.stderr


@pytest.mark.parametrize("shell", SHELLS)
def test_stop_leaves_a_process_that_only_has_the_recorded_number(
    tmp_path: Path, repo: Path, shell: str  # noqa: F811
) -> None:
    portfolio = Portfolio(tmp_path, repo, shell)
    stranger = subprocess.Popen(["sleep", "60"], start_new_session=True)  # leads a group of its own
    try:
        portfolio.run_dir.mkdir(parents=True)
        pid_file = portfolio.run_dir / "pid"
        pid_file.write_text(f"{stranger.pid}\n")
        an_hour_ago = time.time() - 3600
        os.utime(pid_file, (an_hour_ago, an_hour_ago))  # written long before this process started

        done = portfolio.run("stop_detached")
        assert done.returncode != 0
        assert "another process" in done.stderr
        assert stranger.poll() is None

        pid_file.touch()  # as after `agr send` resumed a worker: written once the process runs
        assert portfolio.run("stop_detached").returncode == 0
        assert stranger.wait(timeout=20) == -signal.SIGTERM
    finally:
        if stranger.poll() is None:
            stranger.kill()
            stranger.wait()


@pytest.mark.parametrize("shell", SHELLS)
def test_the_coordinator_outlives_its_tui_and_stops_on_request(
    tmp_path: Path, repo: Path, shell: str  # noqa: F811
) -> None:
    portfolio = Portfolio(tmp_path, repo, shell)
    control = tmp_path / "control.pid"
    tui = portfolio.start(
        f"detach claude -p\nsleep 120 &\necho $! >'{control}'\nsleep 120"
    )
    wait_for(portfolio.record_path.is_file, "the stand-in host")
    pid = read_pid(portfolio.run_dir / "pid")
    plain_child = read_pid(control)
    # The coordinator is no descendant of the living TUI, so killing those does not reach it.
    assert plain_child in descendants(tui.pid) and pid not in descendants(tui.pid)

    os.killpg(tui.pid, signal.SIGKILL)  # the TUI is terminated with its process group
    tui.wait(timeout=20)
    wait_for(lambda: not process.is_pid_alive(plain_child), "the TUI's own child to die")
    assert process.is_pid_alive(pid)

    slept = tmp_path / "slept"
    watcher = portfolio.start(f"sleep() {{ echo \"$1\" >>'{slept}'; command sleep 0.05; }}\nwatch_detached")
    wait_for(slept.is_file, "the watcher to poll")
    assert watcher.poll() is None
    assert slept.read_text().splitlines()[0] == "30"

    done = portfolio.run("stop_detached")
    assert done.returncode == 0, done.stderr
    wait_gone(pid)
    assert watcher.wait(timeout=20) == 0


def table(header: str) -> list[list[str]]:
    """The rows below the report's table whose header starts with *header*, without code marks."""
    lines = iter(REPORT.read_text(encoding="utf-8").splitlines())
    next(line for line in lines if line.startswith(f"| {header} |"))
    next(lines)
    rows = []
    for line in lines:
        if not line.startswith("|"):
            break
        rows.append([cell.strip().replace("`", "") for cell in line.strip("|").split("|")])
    return rows


LAUNCHES = {
    "cmd &": "sh -c \"$WORKER\" &",
    "nohup cmd &": "nohup sh -c \"$WORKER\" >/dev/null 2>&1 &",
    "setsid cmd &": "setsid sh -c \"$WORKER\" &",
    "setsid -f cmd": "setsid -f sh -c \"$WORKER\"",
}


def descendants(root: int) -> list[int]:
    children: dict[int, list[int]] = {}
    for entry in Path("/proc").iterdir():
        if entry.name.isdecimal():
            try:
                fields = (entry / "stat").read_bytes().rpartition(b")")[2].split()
                children.setdefault(int(fields[1]), []).append(int(entry.name))
            except (OSError, ValueError, IndexError):
                continue
    found, stack = [], [root]
    while stack:
        for child in children.get(stack.pop(), []):
            found.append(child)
            stack.append(child)
    return found


def terminate(tui: int, how: str) -> None:
    if how == "SIGHUP to the TUI's group":
        os.killpg(tui, signal.SIGHUP)
    elif how == "SIGKILL to the TUI's group":
        os.killpg(tui, signal.SIGKILL)
    else:
        assert how == "SIGKILL to every TUI descendant"
        for pid in (*descendants(tui), tui):
            with_suppressed_exit(pid, signal.SIGKILL)


@pytest.mark.parametrize("launch", LAUNCHES)
def test_report_which_launches_survive_a_tui(tmp_path: Path, launch: str) -> None:
    header = [cell.strip() for cell in next(
        line for line in REPORT.read_text(encoding="utf-8").splitlines() if line.startswith("| Launch |")
    ).strip("|").split("|")]
    (row,) = [row for row in table("Launch") if row[0] == launch]
    assert [row[0] for row in table("Launch")] == list(LAUNCHES)
    for column, how in enumerate(header[1:], start=1):
        pid_file = tmp_path / f"{column}.pid"
        script = f"{LAUNCHES[launch]}\nsleep 120"
        tui = subprocess.Popen(
            ["bash", "-c", script], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL, start_new_session=True, cwd=tmp_path,
            env=clean_env(WORKER=f"echo $$ >'{pid_file}'; exec sleep 120"),
        )
        pid = read_pid(pid_file)
        wait_for(lambda: process.process_argv(pid)[:1] == ["sleep"], "the worker")
        terminate(tui.pid, how)
        tui.wait(timeout=20)
        deadline = time.monotonic() + 0.5
        while process.is_pid_alive(pid) and time.monotonic() < deadline:
            time.sleep(0.02)
        assert ("survives" if process.is_pid_alive(pid) else "dies") == row[column], f"{launch}: {how}"
        with_suppressed_exit(pid, signal.SIGKILL)


def test_report_what_each_variable_of_the_pane_becomes(tmp_path: Path, repo: Path) -> None:  # noqa: F811
    portfolio = Portfolio(tmp_path, repo)
    pane = build_baton_env_vars(store_for(repo).get_baton("ops"),
                                state_root=store_for(repo).roots.state_root)
    env = portfolio.launch()["env"]
    rows = table("Variable")
    assert [row[0] for row in rows][: len(pane)] == list(pane)
    for name, exported, outcome, _why in rows:
        assert exported == ("yes" if name in pane else "no"), name
        if outcome == "removed":
            assert name not in env, name
        elif outcome == "kept":
            assert env[name] == pane[name], name
        elif name == "PORTULA_PROJECT_LAUNCH_ID":
            assert UUID(env[name]).version == 4
            assert env[name] != portfolio.env()[name]
        else:
            assert outcome == f"set to {env[name]}", name


@pytest.mark.parametrize("kept", [True, False], ids=["kept", "removed"])
def test_report_what_a_shared_session_id_costs(tmp_path: Path, repo: Path, kept: bool) -> None:  # noqa: F811
    portfolio = Portfolio(tmp_path, repo)
    label = "inherits the pane's host and session ID" if kept else "has them removed"
    (row,) = [row for row in table("Registering worker") if row[0] == label]
    store_for(repo).upsert_org_node(
        node_id="project:billing", role="project-coordinator", parent_node_id="baton:ops",
    )
    register = [f"portula org register --role leaf-worker --parent project:billing --label {name}"
                for name in ("one", "two")]
    body = "\n".join(register if kept else [f"as_project {line}" for line in register])
    done = portfolio.run(body)
    assert done.returncode == 0, done.stderr
    workers = [node for node in store_for(repo).snapshot().org_nodes if node["role"] == "leaf-worker"]
    assert [row[1], row[2]] == ["2", str(len(workers))]


def routed(tmp_path: Path, repo: Path, *, auto: bool = False, arguments: str = "agr exec route-one", instance: Portfolio | None = None) -> tuple[Portfolio, dict]:
    portfolio = instance or Portfolio(tmp_path, repo)
    portfolio.registry = tmp_path / "portfolio.json"
    portfolio.registry.write_text(json.dumps({
        "baton": portfolio.pane["PORTULA_BATON_NAME"],
        "projects": {PROJECT: {
            "status": "active", "org_node_id": "claude:child-1", "pending_question": None,
            "tasks": {"issue-1": {"pending_question": None}, "issue-2": {"pending_question": None}},
        }},
    }))
    if not auto:
        record = portfolio.launch(FAKE_HOOK="1")
        (repo / "launch").write_text(str(record["pid"]))

    portfolio.executable("agr", f"""#!{sys.executable}
import json, os, subprocess, sys
from pathlib import Path
if sys.argv[1] == 'exec':
    if sys.argv[-1] == 'route-two':
        Path("worker").write_text(str(os.getpid()))
        subprocess.run(["portula", "org", "register", "--id", "codex:ticket", "--role", os.environ["PORTULA_ROLE"],
                        "--parent", os.environ["PORTULA_PARENT_NODE"], "--host", "codex",
                        "--session-id", "ticket", "--pid", str(os.getpid()), "--label", os.environ["PORTULA_LABEL"]],
                       check=True)
        os.execvp("sleep", ["sleep", "120"])
    Path("launch").write_text(str(os.getpid()))
    os.execvp("claude", ["claude", *sys.argv[1:]])
elif sys.argv[1] == 'show':
    route = sys.argv[2]
    pid = int(Path("launch").read_text()) if route != "route-two" else int(Path("worker").read_text())
    alive = Path(f"/proc/{{pid}}/stat").exists()
    if alive:
        alive = Path(f"/proc/{{pid}}/stat").read_bytes().rpartition(b")")[2].split()[0] != b"Z"
    print(json.dumps(dict(route_id=route, target_agent="claude" if route != "route-two" else "codex",
                          route_status="routed", run_state="running" if alive else "ended",
                          worker_process=dict(pid=1 if Path("changed").exists() else pid), worker_alive=alive, needs_review=Path("review").exists(),
                          price_request="fresh quote" if Path("price_request").exists() else None,
                          approval_required=Path("approval_required").exists(),
                          cap_met=not Path("cap_exceeded").exists(),
                          model_mismatch=Path("model_mismatch").exists())))
elif sys.argv[1] == 'usage':
    agent = dict(enabled=True, rate_limited=Path("exhausted").exists(), eligible_as_host_native=True,
                 session_5h=dict(used_pct=20), weekly_7d=dict(used_pct=20))
    print(json.dumps(dict(format='agroute-usage-snapshot-v1', agents=dict(claude=agent))))
elif sys.argv[1] == 'send':
    with open('messages', 'a') as log:
        print(json.dumps(sys.argv[2:]), file=log)
    if Path("uncertain").exists():
        sys.exit(1)
    if not Path("/proc/" + Path("launch").read_text()).exists() or Path("away").exists():
        proc = subprocess.Popen(['claude', 'resume', 'child-1'], start_new_session=True,
                                stdin=-3, stdout=-3, stderr=-3)
        Path("launch").write_text(str(proc.pid))
        print(json.dumps(dict(route_id=sys.argv[2], mode='resumed', exec_pid=proc.pid, session_id='child-1')))
    else:
        print(json.dumps(dict(route_id=sys.argv[2], mode='live')))
""")
    if auto:
        result = portfolio.run("task=issue-1; checkpoint='pending check-7'; detach " + arguments, FAKE_HOOK="1")
        assert result.returncode == 0, result.stderr
        wait_for(portfolio.record_path.exists, "routed project")
        return portfolio, json.loads(portfolio.record_path.read_text())
    tracked = portfolio.run('portula recover track claude:child-1 --route route-one --registry "$registry" '
                            '--pid "$(cat "$dir/pid")" --task issue-1 --checkpoint "pending check-7"')
    assert tracked.returncode == 0, tracked.stderr
    return portfolio, record


def crash(repo: Path, record: dict) -> None:
    (repo / "away").touch()
    os.kill(record["pid"], signal.SIGKILL)
    wait_gone(record["pid"])


def test_reconcile_after_portfolio_was_away(tmp_path: Path, repo: Path) -> None:  # noqa: F811
    portfolio, record = routed(tmp_path, repo)
    crash(repo, record)
    assert store_for(repo).get_org_node("claude:child-1")["status"] == "active"
    wakeups = [portfolio.start("portula recover scan") for _ in range(2)]
    for wake in wakeups:
        assert wake.wait(timeout=20) == 0
    for _ in range(2):
        assert portfolio.run("portula recover scan").returncode == 0
    (message,) = (repo / "messages").read_text().splitlines()
    assert "pending check-7" in message
    assert json.loads(message)[0] == "route-one"
    status = json.loads(portfolio.run("portula recover status").stdout)["claude:child-1"]
    assert status["state"] == "resumed" and status["deliveries"] == 1
    assert process.is_pid_alive(status["pid"])
    first_row = store_for(repo).get_org_node("claude:child-1")
    for _ in range(2):
        hook("session-start", {"session_id": "child-1", "source": "resume"}, cwd=repo, host="claude",
             **{k: v for k, v in record["env"].items() if k.startswith("PORTULA_")})
    resumed = store_for(repo).get_org_node("claude:child-1")
    assert (resumed["parent_node_id"], resumed["session_id"]) == (
        first_row["parent_node_id"], first_row["session_id"]
    )
    assert portfolio.run("portula recover scan").stdout == ""
    assert (repo / "messages").read_text().splitlines() == [message]


def test_living_coordinator_gets_its_worker_back(tmp_path: Path, repo: Path) -> None:  # noqa: F811
    portfolio, record = routed(tmp_path, repo)
    registered = portfolio.run(
        "dir=$dir/worker; child_role=leaf-worker; owner_node=claude:child-1; child_label=issue-2; "
        "task=issue-2; checkpoint='PR pending gate-4'; detach agr exec route-two"
    )
    assert registered.returncode == 0, registered.stderr
    assert json.loads(portfolio.run("portula recover status").stdout)["codex:ticket"]["state"] == "watching"
    child = int((repo / "worker").read_text())
    try:
        os.kill(child, signal.SIGKILL)
    finally:
        wait_gone(child)
    wait_for(lambda: (repo / "messages").exists(), "live supervisor automatically received the worker")
    event = json.loads(portfolio.run("portula recover wait").stdout)
    assert event["state"] == "handed-back"
    assert portfolio.run("portula recover scan").stdout == ""
    (message,) = (repo / "messages").read_text().splitlines()
    assert json.loads(message)[0] == "route-one"
    assert "gate-4" in message and "issue-2" in message
    assert process.is_pid_alive(record["pid"])
    assert portfolio.run("portula recover stop claude:child-1").returncode == 0


def test_worker_exit_with_a_living_supervisor_and_an_unreaped_pid(
    tmp_path: Path, repo: Path  # noqa: F811
) -> None:
    portfolio, record = routed(tmp_path, repo)
    worker = subprocess.Popen(["sleep", "120"])
    try:
        (repo / "worker").write_text(str(worker.pid))
        added = portfolio.run("as_project portula org register --id codex:ticket --role leaf-worker "
                              f"--parent claude:child-1 --host codex --session-id ticket --pid {worker.pid} --label issue-2")
        assert added.returncode == 0, added.stderr
        tracked = portfolio.run(f'portula recover track codex:ticket --route route-two --registry "$registry" --pid {worker.pid} '
                                "--task issue-2 --checkpoint 'PR pending gate-4'")
        assert tracked.returncode == 0, tracked.stderr
        assert portfolio.run("portula recover scan").stdout == ""
        worker.kill()
        # Leave the child unreaped. PID existence alone says it is still running.
        wait_for(lambda: Path(f"/proc/{worker.pid}/stat").read_text().rpartition(")")[2].split()[0] == "Z",
                 "zombie worker")
        result = portfolio.run("portula recover scan")
        assert json.loads(result.stdout)["state"] == "handed-back", result.stderr
        assert portfolio.run("portula recover scan").stdout == ""
        (message,) = (repo / "messages").read_text().splitlines()
        assert json.loads(message)[0] == "route-one"
        assert "gate-4" in message and "issue-2" in message
        assert process.is_pid_alive(record["pid"])
    finally:
        worker.kill()
        worker.wait(timeout=10)


@pytest.mark.parametrize("reason", [
    "exhausted", "review", "price_request", "approval_required", "cap_exceeded", "model_mismatch", "uncertain",
])
def test_blocked_exit_is_reported_once(tmp_path: Path, repo: Path, reason: str) -> None:  # noqa: F811
    portfolio, record = routed(tmp_path, repo)
    (repo / reason).touch()
    crash(repo, record)
    first = portfolio.run("portula recover watch")
    event = json.loads(first.stdout)
    assert event["state"] == "blocked" and event["reason"] and event["next"]
    assert portfolio.run("portula recover scan").stdout == ""
    assert portfolio.run("portula recover watch").stdout == ""
    log = repo / "messages"
    if reason == "uncertain":
        assert len(log.read_text().splitlines()) == 1
    else:
        assert not log.exists()


@pytest.mark.parametrize("action", ["stop", "waiting", "completed", "paused", "stopped"])
def test_deliberate_exit(tmp_path: Path, repo: Path, action: str) -> None:  # noqa: F811
    portfolio, record = routed(tmp_path, repo)
    command = {
        "stop": "recover stop claude:child-1",
        "waiting": "org update claude:child-1 --status waiting",
    }.get(action, f"org done claude:child-1 --outcome {action}")
    done = portfolio.run("portula " + command)
    assert done.returncode == 0, done.stderr
    crash(repo, record)
    for _ in range(2):
        assert portfolio.run("portula recover scan").returncode == 0
    assert not (repo / "messages").exists()


def test_detached_watch_needs_no_portfolio_turn(tmp_path: Path, repo: Path) -> None:  # noqa: F811
    portfolio, record = routed(tmp_path, repo)
    armed = portfolio.run("portula recover arm")
    assert armed.returncode == 0, armed.stderr
    assert portfolio.run("portula recover arm").returncode == 0
    crash(repo, record)
    wait_for(lambda: (repo / "messages").exists(), "automatic resume with portfolio away")
    (line,) = (repo / "messages").read_text().splitlines()
    assert json.loads(line)[0] == "route-one"
    event = portfolio.run("portula recover wait")
    assert json.loads(event.stdout)["state"] == "resumed"
    assert portfolio.run("portula recover stop claude:child-1").returncode == 0
    assert portfolio.run("portula recover wait").stdout == ""
    assert portfolio.run("portula recover scan").stdout == ""


def test_refuse_wrong_launch_and_route_transfer(tmp_path: Path, repo: Path) -> None:  # noqa: F811
    portfolio, record = routed(tmp_path, repo)
    # A live PID with another identity is insufficient to change an existing assignment.
    wrong = portfolio.run(f"portula recover track claude:child-1 --route route-one --pid {os.getpid()} "
                          "--task issue-1 --checkpoint stale")
    assert wrong.returncode != 0
    crash(repo, record)
    # Another worker generation on the recorded route invalidates the binding.
    (repo / "changed").touch()
    assert json.loads(portfolio.run("portula recover scan").stdout)["state"] == "blocked"
    assert not (repo / "messages").exists()


def test_managed_startup_reconciles_an_already_dead_child(tmp_path: Path, repo: Path) -> None:  # noqa: F811
    portfolio, record = routed(tmp_path, repo)
    crash(repo, record)
    portfolio.executable("agy", "#!/bin/sh\nexit 0\n")
    for _ in range(2):
        result = portfolio.run("portula _coord-run --name ops --no-loop")
        assert result.returncode == 0, result.stderr
        wait_for(lambda: (repo / "messages").is_file(), "startup recovery")
    assert len((repo / "messages").read_text().splitlines()) == 1
    assert portfolio.run("portula recover scan").stdout == ""
    assert portfolio.run("portula recover stop claude:child-1").returncode == 0


def test_recovery_interval_and_empty_start(tmp_path: Path, repo: Path) -> None:  # noqa: F811
    from portula.recovery import POLL_SECONDS
    assert divmod(3600, POLL_SECONDS) == (720, 0)
    portfolio = Portfolio(tmp_path, repo)
    assert portfolio.run("portula recover scan").stdout == ""
    assert portfolio.run("portula recover wait").stdout == ""
    assert json.loads(portfolio.run("portula recover status").stdout) == {}


def test_normal_route_enrolls_and_handles_two_exits(tmp_path: Path, repo: Path) -> None:  # noqa: F811
    portfolio, record = routed(tmp_path, repo, auto=True)
    for count in (1, 2):
        crash(repo, record)
        wait_for(lambda: (repo / "messages").exists() and len((repo / "messages").read_text().splitlines()) == count,
                 "automatic armed recovery")
        record = json.loads(portfolio.run("portula recover status").stdout)["claude:child-1"]
        assert record["deliveries"] == count
        assert process.is_pid_alive(record["pid"])
        assert len((repo / "messages").read_text().splitlines()) == count
    assert portfolio.run("portula recover stop claude:child-1").returncode == 0


@pytest.mark.parametrize("hold", [
    '--checkpoint "waiting for owner approval"',
    '--checkpoint "pending question: Is the new scope approved?"',
    '--checkpoint "pending_question: May the auditor proceed?"',
    '--checkpoint "gate retained" --pending-question "May we incur this charge?"',
])
def test_active_row_with_an_unanswered_question_stays_parked(tmp_path: Path, repo: Path, hold: str) -> None:  # noqa: F811
    portfolio, record = routed(tmp_path, repo)
    updated = portfolio.run('portula recover track claude:child-1 --route route-one '
                            '--pid "$(cat "$dir/pid")" --task issue-1 ' + hold)
    assert updated.returncode == 0, updated.stderr
    if "--pending-question" in hold:
        # Updating a retained gate is not an owner answer.
        checkpoint = portfolio.run('portula recover track claude:child-1 --route route-one '
                                   '--pid "$(cat "$dir/pid")" --task issue-1 --checkpoint "gate retained"')
        assert checkpoint.returncode == 0, checkpoint.stderr
    assert store_for(repo).get_org_node("claude:child-1")["status"] == "active"
    crash(repo, record)
    assert portfolio.run("portula recover scan").returncode == 0
    assert portfolio.run("portula recover scan").stdout == ""
    assert not (repo / "messages").exists()

@pytest.mark.parametrize("scope", ["project", "charter", "ticket"])
def test_registry_hold_arriving_after_launch_prevents_dispatch(
    tmp_path: Path, repo: Path, scope: str  # noqa: F811
) -> None:
    portfolio, record = routed(tmp_path, repo)
    question = portfolio.registry
    project = {"status": "active", "org_node_id": "claude:child-1", "pending_question": None, "charter": {}}
    snapshot = {"baton": portfolio.pane["PORTULA_BATON_NAME"], "projects": {PROJECT: project}}
    project["tasks"] = {"issue-1": {"pending_question": None}}
    question.write_text(json.dumps(snapshot))
    update = portfolio.run('portula recover track claude:child-1 --route route-one '
                           '--pid "$(cat "$dir/pid")" --task issue-1 --checkpoint "retained gate-7" '
                           f'--registry "{question}"')
    assert update.returncode == 0, update.stderr
    source = {"project": project, "charter": project["charter"], "ticket": project["tasks"]["issue-1"]}[scope]
    source["pending_question"] = "Which billing option?"
    question.write_text(json.dumps(snapshot))
    crash(repo, record)
    for _ in range(2):
        assert portfolio.run("portula recover scan").returncode == 0
    assert not (repo / "messages").exists()
    assert json.loads(portfolio.run("portula recover status").stdout)["claude:child-1"]["state"] == "parked"

def test_routed_detach_without_charter_evidence_never_starts(tmp_path: Path, repo: Path) -> None:  # noqa: F811
    portfolio = Portfolio(tmp_path, repo)
    attempt = portfolio.run("unset registry pending_question; task=release; checkpoint='gate retained'; "
                            "detach agr exec route-unverified")
    assert attempt.returncode != 0
    assert not (portfolio.run_dir / "pid").exists()
    assert not portfolio.record_path.exists()


@pytest.mark.parametrize("evidence", [
    "unknown", "question", "removed", "missing-ticket", "missing-ticket-question", "ticket-question",
])
def test_default_detach_requires_explicit_approval_state_on_exit(
    tmp_path: Path, repo: Path, evidence: str  # noqa: F811
) -> None:
    portfolio, record = routed(tmp_path, repo, auto=True)
    roster = json.loads(portfolio.registry.read_text())
    entry = roster["projects"][PROJECT]
    if evidence == "missing-ticket":
        del entry["tasks"]["issue-1"]
    elif evidence == "missing-ticket-question":
        del entry["tasks"]["issue-1"]["pending_question"]
    elif evidence == "ticket-question":
        entry["tasks"]["issue-1"]["pending_question"] = "Which delivery gate?"
    elif evidence == "unknown":
        del entry["pending_question"]
    else:
        entry["pending_question"] = "Which release date?"
    portfolio.registry.write_text(json.dumps(roster))
    if evidence == "removed":
        portfolio.registry.unlink()
    crash(repo, record)
    wait_for(lambda: json.loads(portfolio.run("portula recover status").stdout)["claude:child-1"]["state"]
             in ("parked", "blocked"), "automatic owner hold")
    assert not (repo / "messages").exists()
