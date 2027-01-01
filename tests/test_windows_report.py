"""Check the Windows process and backend report values against in-memory stand-ins."""

import ast
import functools
import importlib
import inspect
import os
from pathlib import Path
import subprocess
import sys

import pytest

from portula import mux, process, quota, state, supervise, win32
from portula.validation import PortulaError
from test_win32_files import OTHER, PRIVATE, SID, FakeWindows, windows  # noqa: F401 (windows is a fixture)
from test_win32_process import FakeProcessOps, NativeWin32Job
from test_zellij_backend import EXE, PYTHON, FakeZellij, Zellij

REPORT = Path(__file__).resolve().parents[1] / "docs" / "windows-and-mux-backend.md"
WIN32_REPORT = Path(__file__).resolve().parents[1] / "docs" / "win32-process.md"


def table(header: str, report: Path = REPORT) -> list[list[str]]:
    """The rows below the table header that starts with *header*, without code marks."""
    lines = iter(report.read_text(encoding="utf-8").splitlines())
    next(line for line in lines if line.startswith(f"| {header} |"))
    next(lines)
    rows = []
    for line in lines:
        if not line.startswith("|"):
            break
        rows.append([cell.strip().replace("`", "") for cell in line.strip("|").split("|")])
    return rows


def rows(header: str, report: Path = REPORT):
    return pytest.mark.parametrize("row", table(header, report), ids=lambda row: row[0])


@pytest.fixture
def zellij(tmp_path: Path) -> Zellij:
    fake = FakeZellij()
    backend = mux.ZellijBackend(
        platform="win32", runner=fake, resolver=lambda env: EXE,
        named_pipe_exists=fake.named_pipes.__contains__,
        python=PYTHON, monotonic=lambda: fake.now, sleep=fake.sleep,
    )
    return Zellij(fake, backend, tmp_path / "state", {})


@rows("Constant")
def test_constants(row: list[str]) -> None:
    module, name = row[0].split(".")
    assert getattr(importlib.import_module(f"portula.{module}"), name) == ast.literal_eval(row[1])


def tmux_calls(monkeypatch: pytest.MonkeyPatch, root: Path, names: list[str], tag: str | None) -> int:
    """How many tmux commands it takes to look at *names*, whose sessions carry *tag* if they exist."""
    calls = []

    def run(target, args, **_):
        calls.append(args[0])
        out = f"0 $1 1 {tag}" if args[0] == "display-message" else ""
        if args[0] == "list-sessions":
            out = "".join(f"{mux.tmux_session_name(name)} 0 {mux._session_tag(name)}\n" for name in names)
        return subprocess.CompletedProcess(args, 0 if tag else 1, out, "")

    monkeypatch.setattr(mux, "_run_tmux", run)
    monkeypatch.setattr(mux.shutil, "which", lambda *_, **__: "/bin/tmux")
    backend = mux.TmuxBackend()
    if len(names) == 1:
        state = backend.probe(backend.resolve_target(state_root=root, name=names[0], env={}, action="coord"), env={})
        assert state.state == {None: "absent", mux._session_tag(names[0]): "alive"}.get(tag, "unknown")
    else:
        assert all(probe.state == "alive" for probe in backend.list_states(root, names, env={}).values())
    return len(calls)


@rows("What is looked at")
def test_calls_per_look(zellij: Zellij, monkeypatch: pytest.MonkeyPatch, row: list[str]) -> None:
    looked_at, tmux, zellij_calls = row
    names = [f"b{index}" for index in range(int(looked_at.split()[0]))]
    absent, foreign = "without a session" in looked_at, "not its own" in looked_at
    targets = [zellij.target(name) if absent else zellij.start(name) for name in names]
    if foreign:
        targets[0].launch_path.unlink()
    zellij.fake.calls.clear()
    if len(names) == 1:
        zellij.backend.probe(targets[0], env={})
    else:
        zellij.backend.list_states(zellij.state_root, names, env={})
    assert len(zellij.fake.calls) == int(zellij_calls)
    tag = None if absent else mux._session_tag("other" if foreign else "b0")
    assert tmux_calls(monkeypatch, zellij.state_root, names, tag) == int(tmux)


def test_time_limits_of_zellij_commands(zellij: Zellij) -> None:
    limits: dict[str, set[float | None]] = {}

    def run(argv, *, timeout=inspect.signature(mux._subprocess_runner).parameters["timeout"].default, **options):
        result = zellij.fake(argv, timeout=timeout, **options)
        if argv[0] != EXE:  # the org pane runs portula itself
            return result
        command = zellij.fake.calls[-1].command
        name = "the start command" if "--create-background" in command else command[command[0] == "action"]
        limits.setdefault(name, set()).add(timeout)
        return result

    zellij.backend._runner = run
    target = zellij.start()
    zellij.backend.update_status(target, text="ops", env={})
    zellij.keep_open = True
    zellij.press_org_key(target)
    zellij.press_org_key(target)
    zellij.backend.attach(target, env={}, action="attach")
    zellij.fake.kill_leaves_exited = True
    zellij.backend.stop(target, env={})
    version, other, attach = (
        None if limit == "no limit" else float(limit.split()[0]) for _, limit in table("Zellij command")
    )
    assert limits.pop("--version") == {version} and limits.pop("attach") == {attach}
    assert limits == dict.fromkeys(
        ("list-sessions", "list-panes", "the start command", "rename-tab", "resize", "move-focus",
         "close-pane", "kill-session", "delete-session"), {other},
    )


def test_operations_are_the_whole_contract() -> None:
    contract = [name for name, _ in inspect.getmembers(mux.MuxBackend, inspect.isfunction) if name[0] != "_"]
    assert sorted(row[0] for row in table("Operation")) == sorted(contract)


@rows("Reported version")
def test_version_gate(zellij: Zellij, row: list[str]) -> None:
    reported, compared, decision = row
    zellij.fake.version = reported
    match = mux._ZELLIJ_VERSION_RE.search(reported)
    assert (str(tuple(map(int, match.groups()))) if match else "—") == compared
    try:
        zellij.target()
        assert decision == "accepted"
    except PortulaError:
        assert decision == "refused"
    assert not zellij.state_root.exists()


@rows("Baton")
@pytest.mark.skipif(sys.platform == "win32", reason="the report hashes canonical POSIX paths in this table")
def test_session_names(row: list[str]) -> None:
    assert mux.zellij_session_name(Path(row[1]), row[0]) == row[2]


def test_the_collision_estimate() -> None:
    text = REPORT.read_text(encoding="utf-8")
    assert len(table("Baton")[0][2].rpartition("-")[2]) * 4 == 48
    assert f"{1000 * 999 / 2 / 2**48:.1e}".replace("e-0", "e-") in text


def test_every_probe_of_the_report_is_what_the_backend_answers(zellij: Zellij) -> None:
    backend, target = zellij.backend, zellij.target()

    def session(title: str | None = None) -> None:
        zellij.fake.sessions.clear()
        zellij.start()
        if title is not None:
            zellij.fake.sessions[target.session]["panes"] = []
            zellij.fake.add_pane(target.session, title=title, command="any")

    def longer_name() -> None:
        session()
        zellij.fake.sessions[f"{target.session}x"] = zellij.fake.sessions.pop(target.session)

    def no_record() -> None:
        session()
        target.launch_path.unlink()

    def no_listing() -> None:
        session()
        zellij.fake.failing.add("list-panes")

    prepare = {
        "No session": lambda: None,
        "Only a session with a longer name": longer_name,
        "The coordinator's pane": session,
        "Only the org chart's pane": lambda: session(target.org_title),
        "The coordinator's pane, but no launch record": no_record,
        "Only a pane titled vim": lambda: session("vim"),
        "Panes that cannot be listed": no_listing,
    }
    assert [row[0] for row in table("What the probe finds")] == list(prepare)
    for finding, expected, own in table("What the probe finds"):
        prepare[finding]()
        probe = backend.probe(target, env={})
        owned = "—" if probe.instance is None else "yes" if probe.instance.owned else "no"
        assert [probe.state, owned] == [expected, own], finding


@rows("Coordinator's pane appears")
def test_start_waits(zellij: Zellij, row: list[str]) -> None:
    zellij.fake.unready_polls = {"At the first listing": 0, "At the third listing": 2, "Never": 10**6}[row[0].split(",")[0]]
    if "takes 2 seconds" in row[0]:

        def slow(argv, **options):
            zellij.fake.now += 2 * ("list-panes" in argv)
            return zellij.fake(argv, **options)

        zellij.backend._runner = slow
    try:
        zellij.start()
        result = "started"
    except PortulaError as exc:
        assert "so it was stopped" in str(exc) and zellij.fake.sessions == {}
        result = "stopped"
    assert [str(len(zellij.fake.sleeps)), f"{zellij.fake.now:.1f}", result] == row[1:]


def test_org_key_presses(zellij: Zellij) -> None:
    zellij.keep_open = True
    target = zellij.start()
    for presses, charts in table("Presses of the key"):
        if presses != "0":
            before = zellij.org_panes(target)
            zellij.press_org_key(target)
            if before:  # the new pane closed the old chart and ended, which closes its own
                panes = zellij.fake.sessions[target.session]["panes"]
                panes[:] = [pane for pane in panes if pane.get("title") != target.org_title]
        assert len(zellij.org_panes(target)) == int(charts), presses
    config = mux.zellij_config_text(target)
    assert 'direction "Right"' in config and "floating" not in config.lower()
    assert "-l 45%" in mux.tmux_conf_text(zellij.state_root)


@rows("Attributes")
def test_reparse_points(windows: FakeWindows, tmp_path: Path, row: list[str]) -> None:  # noqa: F811
    attributes = int(row[0].split()[0], 16)
    assert hex(attributes & win32.FILE_ATTRIBUTE_REPARSE_POINT) == row[1]
    ops = win32.Win32Ops(**{**vars(windows.ops), "attributes": lambda path: attributes})
    assert ("refused" if win32.is_reparse_point(tmp_path, ops=ops) else "accepted") == row[2]


@rows("Grant to another SID")
def test_grants(row: list[str]) -> None:
    mask = int(row[1], 16)
    assert int(row[2], 16) == mask & win32.PRIVATE_ACCESS
    info = win32.SecurityInfo(SID, (*PRIVATE.dacl, win32.Ace(OTHER, mask)))
    try:
        win32.verify_security(info, SID, Path("state"))
        assert row[3] == "accepted"
    except PortulaError:
        assert row[3] == "refused"


@rows("Held by")
def test_lock_attempts(windows: FakeWindows, tmp_path: Path, row: list[str]) -> None:  # noqa: F811
    held, request, budget, attempts, sleeps, result = row
    path = tmp_path / "store.lock"
    path.touch()
    holder = None if held == "nobody" else win32.acquire_file_lock(path, exclusive=held == "writer")
    windows.lock_calls.clear()
    lock = None
    try:
        lock = win32.acquire_file_lock(path, exclusive=request == "writer", timeout=float(budget))
        assert result == "acquired"
    except PortulaError as exc:
        assert "timed out" in str(exc) and result == "timeout"
    finally:
        win32.release_file_lock(lock)
        win32.release_file_lock(holder)
    assert len(windows.lock_calls) == int(attempts)
    assert (", ".join(f"{sleep:.2f}" for sleep in windows.sleeps) or "—") == sleeps


@rows("Lock file before")
def test_first_writer_passes(windows: FakeWindows, tmp_path: Path, row: list[str]) -> None:  # noqa: F811
    before, after, passes, used = row
    roots = state.StateRoots(tmp_path, tmp_path / "state", None)

    def write() -> None:
        with state.store_locked(roots, write=True):
            state.claim(roots)

    if before == "present":
        write()
    seen = []

    def read() -> str:
        seen.append(None)
        if len(seen) == 1 and before != after:
            write()
        return ["first", "second"][len(seen) - 1]

    with state.read_locked(roots, read) as result:
        assert result == used
    assert len(seen) == int(passes)
    assert roots.state_root.exists() == (after == "present")  # a reader alone creates nothing


@rows("Prompt")
def test_what_cmd_exe_would_act_on(row: list[str]) -> None:
    prompt, line, acts = row
    assert process.quote_win_cmdline(["claude.cmd", prompt]) == line
    # The report's rule: every quote switches, `&` acts outside quotes and `%` everywhere.
    outside = any(char == "&" and line[:at].count('"') % 2 == 0 for at, char in enumerate(line))
    assert ("yes" if outside or "%" in line else "no") == acts


@rows("Files on `PATH`, in order")
def test_batch_hosts(row: list[str]) -> None:
    files, found, starts = row
    executable = process.find_executable(
        "claude", path=r"C:\Shims;C:\Native", platform="win32", is_file=files.split(", ").__contains__
    )
    assert (executable or "—") == found
    startable = executable is not None and not process.is_batch_file(executable, platform="win32")
    assert ("yes" if startable else "no") == starts


@rows("System")
def test_batch_quota_commands(monkeypatch: pytest.MonkeyPatch, row: list[str]) -> None:
    system, command, decision = row
    platform = {"Windows": "win32", "Linux": "linux"}[system]
    monkeypatch.setattr(quota, "is_batch_file", functools.partial(process.is_batch_file, platform=platform))
    try:
        assert quota._refuse_altered_arguments(command.split()) == command.split()
        assert decision == "allowed"
    except PortulaError:
        assert decision == "refused"


def test_fixed_quota_arguments_and_the_characters_cmd_exe_acts_on() -> None:
    fixed = [row[1].split()[1:] for row in table("System")[:2]]
    assert fixed == [list(quota.DEFAULT_QUOTA_CMD[1:]), list(quota.DEFAULT_PROBE_CMD[1:])]
    (line,) = [line for line in REPORT.read_text(encoding="utf-8").splitlines() if line.startswith("`&` ")]
    acting = {char for char in map(chr, range(32, 127)) if process.cmd_exe_would_alter([char])}
    assert {word.strip("`") for word in line.split()} == acting
    assert all(process.cmd_exe_would_alter([chr(code)]) for code in range(32))


@rows("Chain, as PID:creation time")
def test_recycled_parents(row: list[str]) -> None:
    ops = FakeProcessOps()
    links = [tuple(map(int, link.split(":"))) for link in row[0].split(" → ") if ":" in link]
    pids = [pid for pid, _ in links]
    ops.times = dict(links)
    ops.parents = dict(zip(pids, [*pids[1:], int(row[0].split(" → ")[-1])]))
    assert ", ".join(map(str, process.ancestor_pids(pids[0], win32_ops=ops))) == row[1]


@rows("Arguments")
def test_command_line_sizes(row: list[str]) -> None:
    argv = row[0].split(", ")
    line = process.quote_win_cmdline(argv)
    linux = b"".join(arg.encode() + b"\0" for arg in argv)
    assert [line, str(len(linux)), str(len(line.encode("utf-16-le")))] == row[1:]


@pytest.mark.skipif(not Path("/proc/self/cmdline").exists(), reason="needs /proc")
def test_only_linux_drops_a_trailing_empty_argument() -> None:
    code = "import sys; print(flush=True); sys.stdin.read()"
    with subprocess.Popen(
        [sys.executable, "-c", code, "x", ""], stdin=subprocess.PIPE, stdout=subprocess.PIPE
    ) as child:
        child.stdout.readline()
        argv = process.process_argv(child.pid)
        child.stdin.close()
    assert argv[-2:] == [code, "x"]
    ops = FakeProcessOps()
    ops.argv[300] = ["codex.exe", ""]
    assert process.process_argv(300, win32_ops=ops) == ["codex.exe", ""]
    assert process._MAX_WIN_CMDLINE_BYTES == 65534


@rows("Host after the baton has left")
def test_windows_supervisor_uses_job_action_from_the_report(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, row: list[str]
) -> None:
    host, recorded, job_action = row
    real_popen = subprocess.Popen
    launched: dict[str, subprocess.Popen[bytes]] = {}
    terminated_jobs: list[int] = []

    class Job:
        def assign_process(self, pid: int) -> None:
            pass

        def resume_process(self, pid: int) -> None:
            pass

        def terminate(self, exit_code: int = 1) -> None:
            terminated_jobs.append(exit_code)
            child = launched["process"]
            if child.poll() is None:
                child.kill()
            child.wait(timeout=5)

        def close(self) -> None:
            pass

    def launch(argv: list[str], **kwargs: object) -> subprocess.Popen[bytes]:
        kwargs.pop("creationflags", None)  # The fake Windows branch runs on POSIX.
        child = real_popen(argv, **kwargs)  # type: ignore[arg-type]
        launched["process"] = child
        return child

    monkeypatch.setattr(supervise, "_WINDOWS", True)
    monkeypatch.setattr(process, "Win32JobObject", Job)
    monkeypatch.setattr(supervise.subprocess, "Popen", launch)
    monkeypatch.setattr(process, "terminate_win32_tree", lambda _: pytest.fail("PID tree cleanup used"))
    leaves = host.startswith("leaves")
    # The host's program waits for a file, so it is running when the baton leaves it.
    left = tmp_path / "left"
    code = "import pathlib, time\nwhile not pathlib.Path('left').exists(): time.sleep(0.01)"

    def baton_left() -> bool:
        if leaves:
            left.touch()
        return True

    run = supervise.run_host(
        [sys.executable, "-c", code], cwd=tmp_path, env=dict(os.environ), should_stop=baton_left,
        grace_seconds=30 if leaves else 0, terminate_seconds=5, poll_seconds=0,
    )
    assert run.ended == recorded
    assert len(terminated_jobs) == {"no job termination": 0, "terminate job": 1}[job_action]


@rows("Process | Creation | Job member | Result when the host's job ends", report=WIN32_REPORT)
def test_win32_job_report_membership_matches_the_injected_boundary(row: list[str]) -> None:
    name, _creation, member, result = row
    pid = int(name.rsplit(" ", 1)[1])
    native = NativeWin32Job()
    job = native.ops()
    if name.startswith("Host"):
        job.assign_process(pid)
    else:
        flags = 0 if member == "Yes" else process.WIN32_CREATE_BREAKAWAY_FROM_JOB
        native.spawn_child(pid, creation_flags=flags)

    job.terminate()

    assert (pid in native.terminated_members) == (result == "Ended")
    assert (pid in native.breakaways) == (member == "No")


@rows("Processes above the caller")
def test_origins(monkeypatch: pytest.MonkeyPatch, row: list[str]) -> None:
    *names, top = row[0].split(" → ")
    ops = FakeProcessOps()
    monkeypatch.setattr(process.os, "getpid", lambda: 900)
    chain = [900, *(100 * (len(names) - index) for index in range(len(names)))]
    ops.parents = dict(zip(chain, [*chain[1:], {"0": 0, "gone": 50}[top]]))
    ops.times = {pid: pid for pid in chain}
    for pid, name in zip(chain[1:], names):
        words = name.split()
        if words[0] == "loop":
            words = ["python.exe", "-m", "portula", "_coord-run", "--name", words[1]]
        ops.argv[pid], ops.images[pid] = words, rf"C:\bin\{words[0]}"
    assert process.launch_origin("ops", win32_ops=ops) == row[1]
