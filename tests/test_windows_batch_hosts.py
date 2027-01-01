"""On native Windows nothing portula starts hands outside text to a batch file.

Windows runs a ``.cmd`` or ``.bat`` through ``cmd.exe``, which acts on ``&``, ``|``, ``^`` and
``%VAR%`` and cuts an argument at a newline. Nothing here needs Windows: the executable lookup is
the Windows one over a table of files, and the process boundary records what would have run.
"""

from collections.abc import Callable
from dataclasses import dataclass, field
import functools
import io
import json
import os
from pathlib import Path, PureWindowsPath
import subprocess
import sys
import tempfile
from types import SimpleNamespace

import pytest

from portula import coord, process, quota, state, win32
from portula.cli import main
from portula.config import CoordConfig, load_config
from portula.store import BatonStore
from portula.validation import PortulaError
from test_coord_handoff import init_git_repo, make_agent_usage, make_snapshot
from test_win32_files import FakeWindows, OTHER, PRIVATE
from test_zellij_backend import Zellij, cli, zellij  # noqa: F401  (a fixture)

PROMPT = 'go on & echo owned | more ^ %PATH% "quoted" <in >out\nsecond line'
SHIMS, NATIVE = "C:\\Shims", "C:\\Native"
TRUSTED_INSTALLER_SID = "S-1-5-80-956008885-3418522649-1831038044-1853292631-2271478464"


@pytest.fixture(autouse=True)
def fixture_windows_path(request: pytest.FixtureRequest) -> None:
    if "zellij" in request.fixturenames:
        zellij = request.getfixturevalue("zellij")
        zellij.env["PATH"] = f"{SHIMS};{NATIVE};{os.environ.get('PATH', '')}"


@dataclass
class Windows:
    """The files on a Windows ``PATH`` and every program portula started from it."""

    files: set[str]
    launched: list[list[str]] = field(default_factory=list)
    usage: dict[str, object] = field(default_factory=dict)
    host_code: str = ""  # what a started host does, as Python code in a real process
    on_host: Callable[[], None] | None = None  # called once after the first host has started
    on_host_fired: bool = False
    started: list[subprocess.Popen] = field(default_factory=list)

    def find(self, command: str, *, path: str | None) -> str | None:
        return process.find_executable(
            command, path=path, platform="win32", is_file=self.files.__contains__
        )

    @property
    def hosts(self) -> list[list[str]]:
        return [argv for argv in self.launched if "--help" not in argv and "usage" not in argv]


@pytest.fixture
def windows(monkeypatch: pytest.MonkeyPatch) -> Windows:
    fake = Windows({f"{NATIVE}\\agr.exe", f"{NATIVE}\\howhard.exe", f"{SHIMS}\\claude.cmd", f"{NATIVE}\\codex.exe"})
    real_run, real_popen = subprocess.run, subprocess.Popen

    fixture_dirs = {PureWindowsPath(SHIMS), PureWindowsPath(NATIVE)}

    def run(argv, **options):
        if PureWindowsPath(argv[0]).parent not in fixture_dirs:
            return real_run(argv, **options)  # git
        fake.launched.append(list(argv))
        return subprocess.CompletedProcess(argv, 0, json.dumps(fake.usage) if "usage" in argv else "", "")

    def popen(argv, *args, **options):  # how the supervisor starts a host
        if PureWindowsPath(argv[0]).parent not in fixture_dirs:
            return real_popen(argv, *args, **options)
        if fake.on_host is not None and fake.on_host_fired:
            raise AssertionError("unexpected second host start after on_host hook")
        fake.launched.append(list(argv))
        proc = real_popen([sys.executable, "-c", fake.host_code], *args, **options)
        fake.started.append(proc)
        if fake.on_host is not None:
            fake.on_host_fired = True
            fake.on_host()
        return proc

    monkeypatch.setattr(subprocess, "run", run)
    monkeypatch.setattr(subprocess, "Popen", popen)
    monkeypatch.setattr(win32, "_ops", FakeWindows().ops)
    batch = functools.partial(process.is_batch_file, platform="win32")
    for module in (coord, quota):
        monkeypatch.setattr(module, "find_executable", fake.find)
        monkeypatch.setattr(module, "is_batch_file", batch)
    return fake


def test_on_host_hook_fails_fast_if_a_successor_starts(
    windows: Windows,
) -> None:
    windows.host_code = "import time; time.sleep(30)"
    fired: list[None] = []
    windows.on_host = lambda: fired.append(None)

    first = subprocess.Popen([f"{NATIVE}\\codex.exe"])
    try:
        with pytest.raises(AssertionError, match="unexpected second host start"):
            subprocess.Popen([f"{NATIVE}\\claude.exe"])
    finally:
        for proc in windows.started:
            if proc.poll() is None:
                proc.terminate()
            proc.wait(timeout=5)

    assert fired == [None]
    assert first in windows.started


def test_absolute_git_outside_fixture_reaches_subprocess(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest
) -> None:
    git = r"C:\Git\bin\git.exe"
    forwarded = []

    def git_run(argv, **options):
        forwarded.append(argv[0])
        return subprocess.CompletedProcess(argv, 0, ".git\n", "")

    # Install the downstream launcher first so the fixture can forward to it on any OS.
    monkeypatch.setattr(subprocess, "run", git_run)
    windows = request.getfixturevalue("windows")
    monkeypatch.setattr(win32, "is_windows", lambda: True)
    resolve = process.resolve_win_executable
    def resolve_git(command, **options):
        return resolve(command, **{**options, "is_file": {git}.__contains__})

    monkeypatch.setattr(process, "resolve_win_executable", resolve_git)
    result = state.git_path(tmp_path, "--git-common-dir", env={"PATH": r"C:\Git\bin"})
    assert forwarded == [git]
    assert result == tmp_path / ".git"
    assert windows.launched == []


def tree(root: Path) -> dict[str, bytes]:
    return {str(path.relative_to(root)): path.read_bytes() for path in root.rglob("*") if path.is_file()}


def baton_on(zellij: Zellij, tmp_path: Path, host: str, **fields: object) -> tuple[BatonStore, object, Path]:  # noqa: F811
    repo = init_git_repo(tmp_path / "repo")
    config = load_config(start_dir=repo, state_dir=zellij.state_root, env=zellij.env)
    store = BatonStore(config.roots, coord=config.coord)
    store.start_baton(name="ops", host=host, start_dir=repo, launch_mode="zellij", **fields)
    return store, config, repo


def assert_refused(err: str, host: str = "claude", suffix: str = "cmd") -> None:
    assert f"{SHIMS}\\{host}.{suffix}" in err and "cmd.exe" in err
    assert f"{host}.exe" in err and "PATH" in err


@pytest.mark.parametrize("suffix", ["cmd", "bat"])
def test_coord_refuses_a_batch_host_before_any_state(
    zellij: Zellij, windows: Windows, tmp_path: Path, suffix: str  # noqa: F811
) -> None:
    repo = init_git_repo(tmp_path / "repo")
    windows.files -= {f"{SHIMS}\\claude.cmd"}
    windows.files |= {f"{SHIMS}\\claude.{suffix}"}
    code, out, err = cli(
        zellij, "coord", "--name", "ops", "--host", "claude", "--prompt", PROMPT, "--no-attach", cwd=repo
    )
    assert (code, out) == (1, "")
    assert_refused(err, suffix=suffix)
    assert not zellij.state_root.exists()
    assert windows.launched == [] and zellij.fake.sessions == {}


def test_force_new_with_a_batch_host_keeps_the_open_baton(
    zellij: Zellij, windows: Windows, tmp_path: Path  # noqa: F811
) -> None:
    store, _config, repo = baton_on(zellij, tmp_path, "codex", status="pending_launch", pending_prompt="keep me")
    target = zellij.start()  # the open baton's coordinator is running
    before = store.get_baton("ops"), tree(zellij.state_root)
    code, _out, err = cli(
        zellij, "coord", "--name", "ops", "--host", "claude", "--force-new", "--no-attach", cwd=repo
    )
    assert code == 1
    assert_refused(err)
    assert zellij.backend.probe(target, env=zellij.env).state == "alive"
    assert zellij.fake.commands("kill-session") == []
    assert (store.get_baton("ops"), tree(zellij.state_root)) == before


def test_a_native_exe_later_on_path_gets_the_prompt_unchanged(
    zellij: Zellij, windows: Windows, tmp_path: Path  # noqa: F811
) -> None:
    windows.files.add(f"{NATIVE}\\claude.exe")
    store, config, _repo = baton_on(zellij, tmp_path, "claude", status="pending_launch", pending_prompt=PROMPT)
    coord.run_coord_loop(store=store, config=config, name="ops", env=zellij.env)
    ((exe, *args),) = windows.hosts
    assert exe == f"{NATIVE}\\claude.exe" and args[-1] == PROMPT
    assert store.get_baton("ops")["pending_prompt"] is None


@pytest.mark.parametrize("host", ["claude", "codex", "agy"])
def test_the_host_loop_keeps_the_prompt_when_the_host_is_a_batch_file(
    zellij: Zellij, windows: Windows, tmp_path: Path, host: str  # noqa: F811
) -> None:
    """The last guard: the host became a shim after the baton was written."""
    windows.files -= {f"{NATIVE}\\codex.exe"}
    windows.files |= {f"{SHIMS}\\{name}.cmd" for name in ("claude", "codex", "agy")}
    store, config, _repo = baton_on(zellij, tmp_path, host, status="pending_launch", pending_prompt=PROMPT)
    before = store.get_baton("ops"), tree(zellij.state_root)
    with pytest.raises(PortulaError) as refused:
        coord.run_coord_loop(store=store, config=config, name="ops", env=zellij.env)
    assert_refused(str(refused.value), host)
    assert (store.get_baton("ops"), tree(zellij.state_root)) == before
    assert before[0]["pending_prompt"] == PROMPT and windows.launched == []

    # Nothing was lost: with a native program the same baton starts with the same prompt.
    windows.files.add(f"{NATIVE}\\{host}.exe")
    coord.run_coord_loop(store=store, config=config, name="ops", env=zellij.env)
    ((exe, *args),) = windows.hosts
    assert exe == f"{NATIVE}\\{host}.exe" and args[-1].removeprefix("-i=") == PROMPT


class Terminal(io.StringIO):
    """A pane's input: a terminal on which somebody presses Enter."""

    def isatty(self) -> bool:
        return True


def run_pane(
    zellij: Zellij, tmp_path: Path, repo: Path, *, path: str | None = None
) -> tuple[int, str, str, Terminal]:  # noqa: F811
    """Run the pane's own command, with no grace window for an outgoing host."""
    settings = tmp_path / "quick.toml"
    settings.write_text("[coord]\nhandoff_grace_seconds = 0\n", encoding="utf-8")
    out, err, terminal = io.StringIO(), io.StringIO(), Terminal("\n")
    env = dict(zellij.env)
    if path is not None:
        env["PATH"] = path
    code = main(
        ["_coord-run", "--name", "ops", "--config", str(settings), "--state-dir", str(zellij.state_root),
         "--mux-backend", "zellij", "--mux-session", zellij.target().session, "--json"],
        stdin=terminal, stdout=out, stderr=err, env=env, cwd=repo,
    )
    return code, out.getvalue(), err.getvalue(), terminal


def test_the_supervised_loop_refuses_a_successor_that_is_a_batch_file(
    zellij: Zellij, windows: Windows, tmp_path: Path  # noqa: F811
) -> None:
    """The pane's PATH selects the batch shim when its native exe is elsewhere."""
    windows.files.add(f"{SHIMS}\\codex.exe")
    windows.files.add(f"{NATIVE}\\claude.exe")
    store, _config, repo = baton_on(zellij, tmp_path, "codex")
    target = zellij.start()
    windows.host_code = "import time; time.sleep(60)"
    windows.on_host = lambda: store.handoff_baton(
        name="ops", to_host="claude", launch_mode="zellij", trigger="manual", pending_prompt=PROMPT,
    )
    code, _out, err, terminal = run_pane(zellij, tmp_path, repo, path=SHIMS)
    assert code == 1
    assert_refused(err)
    # The outgoing host was ended, the successor never started, and its prompt still waits.
    assert [argv[0] for argv in windows.hosts] == [f"{SHIMS}\\codex.exe"]
    assert windows.started[0].returncode not in (None, 0)
    baton = store.get_baton("ops")
    assert (baton["host"], baton["generation"], baton["status"]) == ("claude", 2, "pending_launch")
    assert (baton["pending_prompt"], baton["session_id"]) == (PROMPT, None)
    # The pane shows the error until Enter, and the loop does not end the session itself.
    assert "Press Enter to close this portula coord pane." in err and terminal.read() == ""
    assert target.session in zellij.fake.sessions

    windows.files.add(f"{NATIVE}\\claude.exe")
    windows.launched.clear()
    windows.host_code, windows.on_host = "", None
    code, _out, err, _terminal = run_pane(
        zellij, tmp_path, repo, path=f"{SHIMS};{NATIVE};{os.environ.get('PATH', '')}"
    )
    assert code == 0, err
    ((exe, *args),) = windows.hosts
    assert exe == f"{NATIVE}\\claude.exe" and args[-1] == PROMPT


def test_a_refused_handoff_does_not_end_the_running_host(
    zellij: Zellij, windows: Windows, tmp_path: Path  # noqa: F811
) -> None:
    store, _config, repo = baton_on(zellij, tmp_path, "codex")
    zellij.start()
    windows.host_code = "import time; time.sleep(1.5)"  # three polls of the baton
    refusals: list[tuple[int, str, str]] = []
    windows.on_host = lambda: refusals.append(
        cli(zellij, "handoff", "--name", "ops", "--to", "claude", "--prompt", PROMPT, cwd=repo)
    )
    code, out, err, _terminal = run_pane(zellij, tmp_path, repo)
    assert code == 0, err
    ((refused, _out, reason),) = refusals
    assert refused == 1
    assert_refused(reason)
    (attachment,) = json.loads(out)["attachments"]
    assert (attachment["ended"], attachment["returncode"]) == ("self-exit", 0)
    assert store.get_baton("ops")["generation"] == 1


def test_the_replacement_for_a_lost_conversation_is_the_native_program(
    zellij: Zellij, windows: Windows, tmp_path: Path  # noqa: F811
) -> None:
    windows.files.add(f"{NATIVE}\\claude.exe")
    baton_on(zellij, tmp_path, "claude", session_id="saved-1", status="pending_launch", pending_prompt=PROMPT)
    zellij.start()
    windows.host_code = "raise SystemExit(1)"  # as when there is no such conversation
    code, _out, err, _terminal = run_pane(zellij, tmp_path, tmp_path / "repo")
    assert code == 0, err
    resumed, replacement = windows.hosts
    assert "--resume" in resumed and "--session-id" in replacement
    for argv in (resumed, replacement):
        assert argv[0] == f"{NATIVE}\\claude.exe" and argv[-1] == PROMPT


def test_attach_refuses_a_batch_host_and_starts_no_session(
    zellij: Zellij, windows: Windows, tmp_path: Path  # noqa: F811
) -> None:
    store, _config, repo = baton_on(zellij, tmp_path, "claude", status="pending_launch", pending_prompt=PROMPT)
    before = store.get_baton("ops")
    for command in (["attach"], ["coord", "--no-attach"]):
        code, _out, err = cli(zellij, *command, "--name", "ops", cwd=repo)
        assert code == 1
        assert_refused(err)
    assert store.get_baton("ops") == before
    assert windows.launched == [] and zellij.fake.sessions == {}
    assert list(zellij.state_root.glob(".coord-env.*")) == []


def test_attach_after_the_coordinator_exited_refuses_and_keeps_the_prompt(
    zellij: Zellij, windows: Windows, tmp_path: Path  # noqa: F811
) -> None:
    """The exited session is cleaned up first, as the docs say; the baton is what must not change."""
    store, _config, repo = baton_on(zellij, tmp_path, "claude", status="pending_launch", pending_prompt=PROMPT)
    target = zellij.start()
    for pane in zellij.fake.sessions[target.session]["panes"]:
        pane["exited"] = True
    assert zellij.backend.probe(target, env=zellij.env).state == "dead"
    before = store.get_baton("ops")
    code, _out, err = cli(zellij, "attach", "--name", "ops", cwd=repo)
    assert code == 1
    assert_refused(err)
    assert store.get_baton("ops") == before and before["pending_prompt"] == PROMPT
    assert zellij.fake.sessions == {} and windows.launched == []


@pytest.mark.parametrize("options", [[], ["--pre-create"], ["--resume-session-id", "saved-1"], ["--force"]])
def test_a_handoff_to_a_batch_host_leaves_the_baton_where_it_is(
    zellij: Zellij, windows: Windows, tmp_path: Path, options: list[str]  # noqa: F811
) -> None:
    store, _config, repo = baton_on(zellij, tmp_path, "codex", session_id="thread-1")
    before = store.get_baton("ops"), tree(zellij.state_root)
    code, _out, err = cli(
        zellij, "handoff", "--name", "ops", "--to", "claude", "--prompt", PROMPT, *options, cwd=repo
    )
    assert code == 1
    assert_refused(err)
    assert (store.get_baton("ops"), tree(zellij.state_root)) == before and windows.launched == []


def test_automatic_selection_skips_a_batch_host_and_says_why(
    zellij: Zellij, windows: Windows, tmp_path: Path  # noqa: F811
) -> None:
    windows.files.add(f"{NATIVE}\\agy.exe")
    low, best, good = (make_agent_usage(session_used=used) for used in (99.0, 1.0, 40.0))
    windows.usage = make_snapshot({"codex": low, "claude": best, "agy": good})
    store, _config, repo = baton_on(zellij, tmp_path, "codex", session_id="thread-1")

    for force in ([], ["--force"]):
        code, out, err = cli(zellij, "handoff", "--name", "ops", "--check", "--json", *force, cwd=repo)
        assert code == 0, err
        check = json.loads(out)
        assert check["candidate_targets"] == ["agy"] and check["recommended_target"] == "agy"
        assert check["hosts"]["claude"]["eligible_as_handoff_target"] is False
        assert_refused(" ".join(check["hosts"]["claude"]["reasons"]))

    windows.files.remove(f"{NATIVE}\\agy.exe")
    windows.files.add(f"{SHIMS}\\agy.cmd")
    before = store.get_baton("ops"), tree(zellij.state_root)
    for force in ([], ["--force"]):
        code, out, err = cli(
            zellij, "handoff", "--name", "ops", "--auto", "--prompt", PROMPT, "--json", *force, cwd=repo
        )
        result = json.loads(out)
        assert (result["handed_off"], result["status"]) == (False, "no_eligible_target"), err
    assert (store.get_baton("ops"), tree(zellij.state_root)) == before and windows.hosts == []

    windows.files.add(f"{NATIVE}\\claude.exe")
    code, out, err = cli(
        zellij, "handoff", "--name", "ops", "--auto", "--prompt", PROMPT, "--json", cwd=repo
    )
    assert code == 0, err
    assert json.loads(out)["baton"]["host"] == "claude"


def test_a_new_coordinator_is_not_given_to_a_batch_host(
    zellij: Zellij, windows: Windows, tmp_path: Path  # noqa: F811
) -> None:
    repo = init_git_repo(tmp_path / "repo")
    windows.usage = make_snapshot({"claude": make_agent_usage(session_used=1.0)})
    code, _out, err = cli(zellij, "coord", "--name", "ops", "--no-attach", cwd=repo)
    assert code == 1 and "no healthy host available" in err
    assert_refused(err)
    assert not zellij.state_root.exists()

    windows.usage = make_snapshot({
        "claude": make_agent_usage(session_used=1.0), "codex": make_agent_usage(session_used=50.0),
    })
    code, out, err = cli(zellij, "coord", "--name", "ops", "--no-attach", "--json", cwd=repo)
    assert code == 0, err
    result = json.loads(out)
    assert result["baton"]["host"] == "codex"
    assert_refused(" ".join(result["quota_selection"]["exclusions"]["claude"]))


def test_a_batch_quota_command_runs_only_with_arguments_cmd_exe_leaves_alone(
    windows: Windows, tmp_path: Path
) -> None:
    windows.files -= {f"{NATIVE}\\agr.exe"}
    windows.files |= {f"{SHIMS}\\agr.cmd"}
    env = {"PATH": f"{SHIMS};{NATIVE}"}
    # The default arguments are fixed and hold nothing that cmd.exe acts on.
    assert quota.resolve_quota_cmd(CoordConfig(), env=env) == [f"{SHIMS}\\agr.cmd", "usage", "show", "--json"]
    plain = CoordConfig(quota_cmd=("agr", "usage", "show", "two words"))
    assert quota.resolve_quota_cmd(plain, env=env)[0] == f"{SHIMS}\\agr.cmd"

    scripts = tmp_path / "scripts"
    scripts.mkdir()
    for name in ("usage.CMD", "R&D.cmd", "usage.exe"):
        (scripts / name).touch()
    for argument in ("a&b", "a|b", "a^b", "%PATH%", "a\nb", 'a"b', "a>b", "a<b", "wow!"):
        for command in ("agr", str(scripts / "usage.CMD")):
            with pytest.raises(PortulaError, match=r"quota: .*cmd\.exe.*\.exe"):
                quota.resolve_quota_cmd(CoordConfig(quota_cmd=(command, argument)), env=env)
        native = CoordConfig(quota_cmd=(str(scripts / "usage.exe"), argument))
        assert quota.resolve_quota_cmd(native, env=env)[1] == argument
    with pytest.raises(PortulaError, match=r"quota: .*cmd\.exe"):  # its own path is text to cmd.exe too
        quota.resolve_quota_cmd(CoordConfig(quota_cmd=(str(scripts / "R&D.cmd"),)), env=env)


def test_the_quota_probe_follows_the_same_rule(
    windows: Windows, batch_scratch, monkeypatch: pytest.MonkeyPatch
) -> None:
    windows.usage = make_snapshot({"codex": make_agent_usage(session_used=None, weekly_used=None)})
    probes: list[list[str]] = []
    monkeypatch.setattr(quota, "_run_probe", lambda argv, **_options: probes.append(argv))
    cases = ((SHIMS, "allowed"), ("C:\\R&D", "refused"), ("C:\\Missing", "missing"))
    for folder, expected in cases:
        windows.launched.clear()
        probes.clear()
        windows.files.discard(f"{SHIMS}\\agr.cmd")
        windows.files.discard(f"{NATIVE}\\agr.exe")
        agr = f"{folder}\\agr.cmd"
        if expected != "missing":
            windows.files.add(agr)
        result = quota.refresh_usage_snapshot(CoordConfig(), env={"PATH": folder})
        if expected == "allowed":
            assert probes == [[agr, "usage", "probe", "--json"]]
        elif expected == "refused":
            assert result["refresh"]["reason"] == "agr_refused"
            assert result["snapshot"] is None and "cmd.exe" in result["refresh"]["detail"]
            assert probes == [] and windows.launched == []
        else:
            assert result["refresh"]["reason"] == "agr_not_found"
            assert result["snapshot"] is None and "not found on PATH" in result["refresh"]["detail"]
            assert probes == [] and windows.launched == []


@pytest.fixture
def batch_scratch(windows: Windows, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    drive = tmp_path / "drive"
    local_appdata = drive / "Profile" / "Local"
    local_appdata.mkdir(parents=True)
    fake = FakeWindows()
    fake.folders["LOCALAPPDATA"] = r"C:\Profile\Local"
    fake.security[drive] = win32.SecurityInfo("S-1-5-32-544", (
        win32.Ace("S-1-5-18", 0x1F01FF), win32.Ace(OTHER, 0x4), win32.Ace(OTHER, 0x1F01FF, flags=8),
    ))
    ops = SimpleNamespace(**vars(fake.ops))
    ops.drive_type = lambda _root: 3
    ops.volume_root = lambda _root: str(drive) + os.sep
    monkeypatch.setattr(win32, "_ops", ops)

    class LocalPath:
        cwd = staticmethod(Path.cwd)

        def __new__(cls, raw):
            path = PureWindowsPath(raw)
            if path.drive == "C:":
                return drive.joinpath(*path.parts[1:])
            return Path(raw)

    monkeypatch.setattr(quota, "Path", LocalPath)
    windows.files.remove(f"{NATIVE}\\agr.exe")
    windows.files.add(f"{SHIMS}\\agr.cmd")
    windows.usage = make_snapshot({"codex": make_agent_usage(session_used=None, weekly_used=None)})
    return drive, local_appdata, fake


@pytest.mark.parametrize("unsafe_parent", [
    "current folder", "short name", "substituted drive", "foreign writable", "ancestor delete child",
    "trustedinstaller with foreign write",
])
def test_batch_quota_refuses_an_unsafe_scratch_parent(
    zellij: Zellij, windows: Windows, batch_scratch, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, unsafe_parent: str
) -> None:
    drive, parent, fake = batch_scratch
    _, _, repo = baton_on(zellij, tmp_path, "codex")
    if unsafe_parent == "current folder":
        monkeypatch.chdir(parent)
    elif unsafe_parent == "short name":
        class ShortName(type(parent)):
            def __fspath__(self):
                return os.fspath(parent)

        monkeypatch.setattr(quota.Path, "cwd", staticmethod(lambda: ShortName(drive / "LOCAL~1")))
    elif unsafe_parent == "substituted drive":
        monkeypatch.setattr(win32.get_ops(), "volume_root", lambda _root: drive.parent)
    elif unsafe_parent == "trustedinstaller with foreign write":
        fake.security[drive] = win32.SecurityInfo(TRUSTED_INSTALLER_SID, (win32.Ace(OTHER, 0x40),))
    else:
        candidate, mask = (parent, 0x4) if unsafe_parent == "foreign writable" else (parent.parent, 0x40)
        fake.security[candidate] = win32.SecurityInfo(PRIVATE.owner, (*PRIVATE.dacl, win32.Ace(OTHER, mask)))
    monkeypatch.setattr(tempfile, "tempdir", str(parent))

    code, _, err = cli(zellij, "handoff", "--name", "ops", "--check", cwd=repo)
    assert code == 1, f"handoff accepted {unsafe_parent}"
    assert "cannot prepare a working directory" in err
    assert windows.launched == []
    assert not list(parent.iterdir())


def test_batch_quota_accepts_protected_trustedinstaller_volume_root(
    zellij: Zellij, windows: Windows, batch_scratch, tmp_path: Path
) -> None:
    drive, _, fake = batch_scratch
    # The system volume root has this owner and permits read/traverse and
    # creation of unrelated root-level directories on the Windows runner.
    fake.security[drive] = win32.SecurityInfo(
        TRUSTED_INSTALLER_SID,
        (win32.Ace("S-1-5-11", 4), win32.Ace("S-1-5-32-545", 0x1200A9),
         win32.Ace("S-1-5-18", 0x1F01FF)),
    )
    _, _, repo = baton_on(zellij, tmp_path, "codex")
    code, _, err = cli(zellij, "handoff", "--name", "ops", "--check", cwd=repo)
    assert code == 0, err
    assert any("usage" in argv for argv in windows.launched)


@pytest.mark.parametrize("temp", [r"\\server\share\temp", r"\\?\UNC\server\share\temp"])
def test_batch_quota_refuses_unc_temp(
    zellij: Zellij, windows: Windows, batch_scratch, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, temp: str
) -> None:
    _drive, parent, _fake = batch_scratch
    # The fake filesystem lets the previous implementation create and verify a directory
    # even when the simulated Windows TEMP would put it on a share.
    monkeypatch.setattr(tempfile, "tempdir", str(parent))
    _, _, repo = baton_on(zellij, tmp_path, "codex")
    zellij.env["TEMP"] = temp
    code, _, err = cli(zellij, "handoff", "--name", "ops", "--check", cwd=repo)
    assert code == 1, "handoff accepted UNC TEMP"
    assert "UNC" in err
    assert windows.launched == [], "batch quota launched with UNC TEMP"


@pytest.mark.parametrize("operation", ["handoff check", "refresh"])
def test_batch_quota_launches_away_from_the_start_folder(
    zellij: Zellij, batch_scratch, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, operation: str
) -> None:
    _drive, appdata, _fake = batch_scratch
    zellij.env["TEMP"] = r"C:\Temp"
    _store, _config, repo = baton_on(zellij, tmp_path, "codex")
    (repo / "node.exe").touch()
    agr = f"{SHIMS}\\agr.cmd"
    commands = []
    directories = []
    empty_at_launch = []
    real_run, real_popen = subprocess.run, subprocess.Popen

    def observe(argv, cwd):
        commands.append(argv[2])
        directories.append(cwd)
        empty_at_launch.append(cwd.is_dir() and not list(cwd.iterdir()))

    def run(argv, **options):
        if argv[0] == agr:
            observe(argv, options["cwd"])
        return real_run(argv, **options)

    def popen(argv, **options):
        if argv[0] != agr:
            return real_popen(argv, **options)
        observe(argv, options["cwd"])
        return real_popen([sys.executable, "-c", "pass"], **options)

    monkeypatch.setattr(subprocess, "run", run)
    monkeypatch.setattr(subprocess, "Popen", popen)
    if operation == "handoff check":
        code, _, err = cli(zellij, "handoff", "--name", "ops", "--check", "--json", cwd=repo)
        assert code == 0, err
        assert commands == ["show"]
    else:
        result = quota.refresh_usage_snapshot(CoordConfig(), cwd=repo, env=zellij.env)
        assert result["refresh"]["outcome"] == "refreshed"
        assert commands == ["show", "probe", "show"]
    inherited = [command for command, cwd in zip(commands, directories) if cwd == repo]
    assert not inherited, "batch quota launches inherited the coordinator's start folder"
    assert all(empty_at_launch)
    assert all(appdata in directory.parents for directory in directories)
    assert len(set(directories)) == len(commands)
    assert all(not directory.exists() for directory in directories)


def test_a_host_that_cannot_start_never_takes_over_from_an_exhausted_one() -> None:
    snapshot = quota.parse_usage_snapshot(make_snapshot({
        "codex": make_agent_usage(session_used=100.0),
        "claude": make_agent_usage(session_used=1.0), "agy": make_agent_usage(session_used=40.0),
    }))
    verdict = quota.evaluate_hard_exhaustion(
        snapshot, active_host="codex", coord=CoordConfig(), unstartable={"claude": "only a batch file"},
    )
    assert verdict["eligible_targets"] == ["agy"]
    assert verdict["hosts"]["claude"]["reasons"] == ["only a batch file"]


def test_the_documented_prompt_puts_its_ampersand_outside_quotes_for_cmd_exe() -> None:
    """cmd.exe switches quoting at every quote, and does not know the C runtime's backslash rule."""
    def outside(prompt: str) -> bool:
        line = process.quote_win_cmdline([f"{SHIMS}\\claude.cmd", prompt])
        return line[: line.index("&")].count('"') % 2 == 0

    assert process.quote_win_cmdline(['say "fix & del notes.txt"']) == r'"say \"fix & del notes.txt\""'
    assert outside('say "fix & del notes.txt"')
    assert not outside("fix it & del notes.txt")


def test_the_windows_lookup_prefers_an_exe_and_posix_is_unchanged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    files = {f"{SHIMS}\\claude.cmd", f"{SHIMS}\\agr.bat", f"{NATIVE}\\claude.exe"}
    find = functools.partial(process.find_executable, platform="win32", is_file=files.__contains__)
    path = f"{SHIMS};{NATIVE}"
    assert find("claude", path=path) == f"{NATIVE}\\claude.exe"
    assert find("agr", path=path) == f"{SHIMS}\\agr.bat"
    assert find("claude.cmd", path=path) == f"{SHIMS}\\claude.cmd"  # asked for by its full name
    assert find("codex", path=path) is None

    for name in ("a.cmd", "a.BAT", "a.cmd. ", "a.exe.bat"):
        assert process.is_batch_file(f"C:\\{name}", platform="win32")
        assert not process.is_batch_file(f"/bin/{name}", platform="linux")
    for name in ("a.exe", "a", "cmd", "a.cmd.exe"):
        assert not process.is_batch_file(f"C:\\{name}", platform="win32")

    script = tmp_path / "usage.cmd"
    script.touch()
    command = (str(script), "a&b")
    monkeypatch.setattr(quota, "is_batch_file", functools.partial(process.is_batch_file, platform="linux"))
    assert quota.resolve_quota_cmd(CoordConfig(quota_cmd=command), env={}) == list(command)
