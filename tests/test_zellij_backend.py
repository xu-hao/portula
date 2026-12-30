"""The native Windows multiplexer, exercised on any host through an in-memory Zellij.

Nothing here starts Zellij or needs Windows: the backend's platform, executable lookup,
command runner, and clock are injected, and Win32 locking goes through ``Win32Ops``.
"""

from dataclasses import dataclass, field
import io
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import sys

import pytest

from portula import coord, mux, tui, win32
from portula.cli import main
from portula.config import load_config
from portula.mux import MuxBackend, TmuxBackend, ZellijBackend, ZellijTarget, select_mux_backend
from portula.store import BatonStore
from portula.validation import BATON_LAUNCH_MODES, PortulaError
from test_coord_handoff import init_git_repo, write_executable

EXE = r"C:\Tools\zellij.exe"
PYTHON = r"C:\Python\python.exe"


@dataclass
class Call:
    argv: list[str]
    env: dict[str, str]
    capture: bool

    @property
    def command(self) -> list[str]:
        """The Zellij command without the executable and the options that select a session."""
        rest = self.argv[1:]
        while rest and rest[0] in ("--session", "--config-dir", "--config", "--layout"):
            rest = rest[2:]
        return rest

    def option(self, name: str) -> str | None:
        return self.argv[self.argv.index(name) + 1] if name in self.argv else None


@dataclass
class FakeZellij:
    """Zellij's sessions, panes, and tab names in memory, behind the backend's runner."""

    version: str = "zellij 0.44.0"
    sessions: dict[str, dict] = field(default_factory=dict)
    calls: list[Call] = field(default_factory=list)
    failing: set[str] = field(default_factory=set)
    raising: set[str] = field(default_factory=set)
    unready_polls: int = 0
    never_ready: bool = False
    kill_leaves_exited: bool = False
    kill_ignored: bool = False
    attach_status: int = 0
    portula_status: dict[str, int] = field(default_factory=lambda: {"tui": 0, "org": 0})
    now: float = 0.0
    sleeps: list[float] = field(default_factory=list)
    next_pane: int = 0

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds

    def add_pane(self, session: str, *, title: str, command: str, exited: bool = False) -> int:
        pane_id = self.next_pane
        self.next_pane += 1
        self.sessions[session]["panes"].append({
            "id": pane_id, "is_plugin": False, "is_focused": False, "is_floating": False,
            "title": title, "exited": exited, "exit_status": None, "terminal_command": command,
            "tab_id": 0, "tab_position": 0, "tab_name": self.sessions[session]["tab"],
        })
        return pane_id

    def commands(self, *prefix: str) -> list[Call]:
        return [call for call in self.calls if call.command[: len(prefix)] == list(prefix)]

    def __call__(self, argv, *, env, capture=True, timeout=30.0):
        call = Call(list(argv), dict(env), capture)
        self.calls.append(call)

        def done(status: int = 0, out: str = "", err: str = ""):
            return subprocess.CompletedProcess(list(argv), status, out if capture else None, err if capture else None)

        if "-m" in argv:  # the org pane running `python -P -m portula tui|org`
            return done(self.portula_status[argv[argv.index("portula") + 1]])
        command = call.command
        name = command[1] if command[0] == "action" else command[0]
        if name in self.raising:
            raise OSError(5, "Access is denied")
        if name in self.failing:
            return done(1, err=f"{name} refused")
        session = call.option("--session")
        if command == ["--version"]:
            return done(out=self.version + "\n")
        if command[0] == "list-sessions":
            if not self.sessions:
                return done(1, err="No active zellij sessions found.\n")
            return done(out="".join(
                f"{name} [Created 1s ago]{' (EXITED - attach to resurrect)' if row['exited'] else ''}\n"
                for name, row in self.sessions.items()
            ))
        if command[0] == "attach" and "--create-background" in command:
            layout = Path(call.option("--layout")).read_text(encoding="utf-8")
            config = Path(call.option("--config")).read_text(encoding="utf-8")
            pane = re.search(r'pane command="((?:[^"\\]|\\.)*)" name="([^"]*)"', layout)
            args = re.search(r"^\s*args (.*)$", layout, re.MULTILINE)
            self.sessions[command[-1]] = {
                "exited": False, "tab": "portula coord", "config": config, "layout": layout,
                "panes": [{"id": 0, "is_plugin": True, "plugin_url": "zellij:tab-bar", "tab_id": 0}],
            }
            self.add_pane(
                command[-1], title=pane[2], command=f"{pane[1]} {args[1] if args else ''}".strip()
            )
            return done()
        if command[0] == "attach":
            return done(self.attach_status)
        if command[0] == "kill-session":
            if command[1] not in self.sessions or self.sessions[command[1]]["exited"]:
                return done(1, err="no such session")
            if self.kill_leaves_exited:
                self.sessions[command[1]]["exited"] = True
            elif not self.kill_ignored:
                del self.sessions[command[1]]
            return done()
        if command[0] == "delete-session":
            return done(0 if self.sessions.pop(command[-1], None) is not None else 1)
        live = self.sessions.get(session or "")
        if live is None or live["exited"]:
            return done(1, err="session not found")
        action = command[1]
        if action == "list-panes":
            if self.never_ready:
                return done(out="[]")
            if self.unready_polls:
                self.unready_polls -= 1
                return done(out="[]")
            return done(out=json.dumps(live["panes"]))
        if action == "rename-tab":
            assert command[2:4] == ["--tab-id", "0"]
            live["tab"] = command[4]
        elif action == "close-pane":
            wanted = command[command.index("--pane-id") + 1]
            live["panes"] = [
                pane for pane in live["panes"] if pane["is_plugin"] or f"terminal_{pane['id']}" != wanted
            ]
        return done()


@dataclass
class Zellij:
    """One injected backend, its fake Zellij, and a state root.

    With ``keep_open`` the org chart stays on screen after ``press_org_key``, as while it is in use.
    """

    fake: FakeZellij
    backend: ZellijBackend
    state_root: Path
    env: dict[str, str]

    def target(self, name: str = "ops", action: str = "coord") -> ZellijTarget:
        return self.backend.resolve_target(state_root=self.state_root, name=name, env=self.env, action=action)

    def start(self, name: str = "ops") -> ZellijTarget:
        target = self.target(name)
        self.backend.start(
            target, command=[PYTHON, "-P", "-m", "portula", "_coord-run", "--mux-session", target.session],
            cwd=self.state_root, env=self.env,
        )
        return target

    def press_org_key(self, target: ZellijTarget, **status: int) -> tuple[int, str]:
        """Do what ``Ctrl+] o`` does: open the pane to the right, then run its command in it."""
        argv = mux.zellij_org_argv(target, python=PYTHON)
        pane_id = self.fake.add_pane(target.session, title=target.org_title, command=" ".join(argv))
        self.fake.portula_status.update(status)
        out = io.StringIO()
        code = self.backend.org_pane(
            state_root=self.state_root, session=target.session,
            env={**self.env, "ZELLIJ_PANE_ID": str(pane_id), "ZELLIJ_SESSION_NAME": target.session},
            stdin=io.StringIO("\n"), stdout=out,
        )
        session = self.fake.sessions.get(target.session)
        if session is not None and not self.keep_open:  # its command ended, and close_on_exit closes it
            session["panes"] = [pane for pane in session["panes"] if pane["is_plugin"] or pane["id"] != pane_id]
        return code, out.getvalue()

    keep_open: bool = False

    def org_panes(self, target: ZellijTarget) -> list[int]:
        return [
            pane["id"] for pane in self.fake.sessions[target.session]["panes"]
            if not pane["is_plugin"] and target.org_title in pane["title"]
        ]


@pytest.fixture
def zellij(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Zellij:
    fake = FakeZellij()
    backend = ZellijBackend(
        platform="win32", runner=fake, resolver=lambda env: EXE,
        python=PYTHON, monotonic=lambda: fake.now, sleep=fake.sleep,
    )
    bin_dir = tmp_path / "zellij-bin"
    for command in ("agr", "howhard", "codex", "claude", "agy"):
        write_executable(bin_dir / command, "")
    env = {
        "HOME": os.environ["HOME"],
        "XDG_CONFIG_HOME": os.environ["XDG_CONFIG_HOME"],
        "XDG_STATE_HOME": os.environ["XDG_STATE_HOME"],
        "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",  # git, and no zellij.exe anywhere
        "ZELLIJ": "0", "ZELLIJ_SESSION_NAME": "someone-elses", "ZELLIJ_PANE_ID": "7",
        "ZELLIJ_SOCKET_DIR": "/elsewhere", "ZELLIJ_CONFIG_DIR": "/their/config",
    }
    # Every coordinator and CLI path in this test now runs as it does on native Windows.
    monkeypatch.setattr(mux, "ZELLIJ_BACKEND", backend)
    monkeypatch.setattr(mux, "select_mux_backend", lambda platform=None: backend)
    monkeypatch.setattr(coord, "select_mux_backend", lambda platform=None: backend)
    monkeypatch.setattr(tui, "select_mux_backend", lambda platform=None: backend)
    return Zellij(fake, backend, tmp_path / "state", env)


def cli(zellij: Zellij, *argv: str, cwd: Path, stdin: str = "") -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    code = main(
        [*argv, "--state-dir", str(zellij.state_root)],
        stdin=io.StringIO(stdin), stdout=out, stderr=err, env=zellij.env, cwd=cwd,
    )
    return code, out.getvalue(), err.getvalue()


# ---------------------------------------------------------------------------
# Selection and the version gate
# ---------------------------------------------------------------------------


def test_native_windows_selects_zellij_and_every_other_platform_tmux() -> None:
    assert isinstance(select_mux_backend("win32"), ZellijBackend)
    for platform in ("linux", "darwin", "cygwin", "msys"):
        assert isinstance(select_mux_backend(platform), TmuxBackend)
    assert isinstance(select_mux_backend(), TmuxBackend)  # these tests run on POSIX
    backend: MuxBackend[ZellijTarget] = ZellijBackend()
    assert (backend.name, TmuxBackend().name) == ("zellij", "tmux")
    assert TmuxBackend.list is TmuxBackend.list_states


def test_windows_never_falls_back_to_a_tmux_or_a_script_on_path(tmp_path: Path) -> None:
    """A real PATH lookup: tmux, a .cmd shim, and a POSIX script are not ``zellij.exe``."""
    bin_dir = tmp_path / "bin"
    for name in ("tmux", "zellij", "zellij.cmd"):
        write_executable(bin_dir / name, "")
    backend = ZellijBackend(platform="win32", runner=FakeZellij())
    with pytest.raises(PortulaError, match=r"coord: zellij\.exe >= 0\.44\.0 is required but was not found on PATH"):
        backend.resolve_target(
            state_root=tmp_path / "state", name="ops", env={"PATH": str(bin_dir)}, action="coord"
        )
    assert not (tmp_path / "state").exists()
    states = backend.list_states(tmp_path / "state", ["ops"], env={"PATH": str(bin_dir)})
    assert states["ops"].state == "unknown"


@pytest.mark.parametrize(
    ("version", "problem"),
    [
        ("zellij 0.43.1", r"zellij\.exe >= 0\.44\.0 is required, but .* on PATH is 0\.43\.1"),
        ("zellij 0.9.12", r"on PATH is 0\.9\.12"),
        ("something else", r"zellij\.exe >= 0\.44\.0 is required, but .* did not report a version"),
    ],
)
def test_an_outdated_zellij_fails_closed_before_any_state_or_baton(
    zellij: Zellij, tmp_path: Path, version: str, problem: str
) -> None:
    repo = init_git_repo(tmp_path / "repo")
    zellij.fake.version = version
    code, out, err = cli(zellij, "coord", "--name", "ops", "--host", "codex", "--no-attach", cwd=repo)
    assert (code, out) == (1, "")
    assert re.search(problem, err) and "PATH" in err and "0.44.0 or newer" in err
    assert not zellij.state_root.exists()
    assert [call.command for call in zellij.fake.calls] == [["--version"]]


def test_a_missing_zellij_fails_closed_before_any_state_or_baton(zellij: Zellij, tmp_path: Path) -> None:
    repo = init_git_repo(tmp_path / "repo")
    zellij.backend._resolver = lambda env: None
    for argv in (["coord", "--name", "ops", "--host", "codex", "--no-attach"], ["attach", "--name", "ops"]):
        code, out, err = cli(zellij, *argv, cwd=repo)
        assert (code, out) == (1, "")
        assert "zellij.exe >= 0.44.0 is required but was not found on PATH" in err
        assert "no tmux, WSL, or foreground fallback" in err
    assert not zellij.state_root.exists() and zellij.fake.calls == []


def test_a_zellij_that_cannot_run_is_reported_with_the_requirement(zellij: Zellij) -> None:
    zellij.fake.raising.add("--version")
    with pytest.raises(PortulaError, match=r"zellij\.exe >= 0\.44\.0 is required, but .* could not report"):
        zellij.target()
    zellij.fake.raising.clear()
    for version in ("zellij 0.44.0", "zellij 0.44.3", "zellij 1.0.0", "zellij 0.100.0-rc1"):
        zellij.fake.version = version
        assert zellij.target().executable == EXE


# ---------------------------------------------------------------------------
# Names and private files
# ---------------------------------------------------------------------------


def test_session_names_are_exact_deterministic_and_bound_to_the_state_root(tmp_path: Path) -> None:
    name = mux.zellij_session_name(tmp_path / "a", "ops")
    assert name == mux.zellij_session_name(tmp_path / "a", "ops")
    assert re.fullmatch(r"portula-ops-[0-9a-f]{12}", name)
    others = {
        mux.zellij_session_name(tmp_path / "b", "ops"),
        mux.zellij_session_name(tmp_path / "a", "ops-api"),
        mux.zellij_session_name(tmp_path / "a", "release.ops"),
        mux.zellij_session_name(tmp_path / "a", "release_ops"),
        mux.zellij_session_name(tmp_path / "a", "o" * 80),
    }
    assert len(others | {name}) == 6
    assert all(re.fullmatch(r"portula-[A-Za-z0-9_-]{1,24}-[0-9a-f]{12}", other) for other in others)


def test_config_has_no_saved_sessions_and_only_portulas_keys(zellij: Zellij) -> None:
    target = zellij.start()
    config = target.config_path.read_text(encoding="utf-8")
    assert config == zellij.fake.sessions[target.session]["config"]
    assert "session_serialization false" in config
    assert 'default_mode "locked"' in config
    assert "keybinds clear-defaults=true {" in config
    binds = dict(re.findall(r'bind "([^"]+)" \{ ([^\n]*) \}\n', config))
    assert binds == {
        "Ctrl ]": 'Write 29; SwitchToMode "locked";',  # the last one: Ctrl+] twice reaches the pane
        "Esc": 'SwitchToMode "locked";',
        "d": 'SwitchToMode "locked"; Detach;',
        "Left": 'MoveFocus "Left"; SwitchToMode "locked";',
        "Right": 'MoveFocus "Right"; SwitchToMode "locked";',
        ";": 'FocusPreviousPane; SwitchToMode "locked";',
    }
    assert 'locked {\n        bind "Ctrl ]" { SwitchToMode "tmux"; }\n    }' in config
    # Ctrl+o is not bound, so it reaches Claude Code and Antigravity; `o` works after the prefix.
    assert "Ctrl o" not in config
    org = re.search(r'bind "o" \{\n(.*?)\n        \}\n', config, re.DOTALL)[1]
    assert f'Run "C:\\\\Python\\\\python.exe" "-P" "-m" "portula" "_org-pane" "--state-dir"' in org
    assert f'"--mux-session" "{target.session}"' in org
    assert 'direction "Right"' in org and "close_on_exit true" in org
    # The org chart is a tiled pane on the right. Nothing in the file floats, quits, or kills.
    for word in ("floating", "Floating", "Quit", "CloseFocus", "CloseTab", "kill"):
        assert word not in config


def test_layout_runs_the_coordinator_under_a_tab_bar_with_windows_paths_escaped(zellij: Zellij) -> None:
    target = zellij.target()
    layout = mux.zellij_layout_text(
        target, command=[PYTHON, "-m", "portula", 'say "hi"', r"C:\Users\A B\repo"], cwd=Path("/work dir")
    )
    assert 'plugin location="zellij:tab-bar"' in layout
    assert (
        f'pane command="C:\\\\Python\\\\python.exe" name="portula-coord:{target.session}" '
        'cwd="/work dir" focus=true close_on_exit=true {'
    ) in layout
    assert 'args "-m" "portula" "say \\"hi\\"" "C:\\\\Users\\\\A B\\\\repo"' in layout
    assert "floating" not in layout
    assert "args" not in mux.zellij_layout_text(target, command=["host"], cwd=Path("/w"))
    with pytest.raises(PortulaError, match="needs a command"):
        mux.zellij_layout_text(target, command=[], cwd=Path("/w"))
    assert mux._kdl("a\tb\x07") == '"a\\tb\\u{7}"'


def test_start_writes_private_files_atomically_and_refuses_links(zellij: Zellij, tmp_path: Path) -> None:
    target = zellij.target()
    target.config_dir.mkdir(parents=True)
    victim = tmp_path / "victim.kdl"
    victim.write_text("theirs", encoding="utf-8")
    for linked in (target.config_path, target.layout_path, target.launch_path):
        linked.symlink_to(victim)
        with pytest.raises(PortulaError, match="refusing symlink"):
            zellij.start()
        linked.unlink()
    assert victim.read_text(encoding="utf-8") == "theirs"
    assert zellij.fake.commands("attach") == [] and zellij.fake.sessions == {}

    zellij.start()
    assert sorted(path.name for path in target.config_dir.iterdir()) == ["config.kdl", "launch.json", "layout.kdl"]
    record = json.loads(target.launch_path.read_text(encoding="utf-8"))
    assert record == target.launch_record()
    assert record["baton"] == "ops".encode().hex() and record["session"] == target.session
    assert target.socket_dir == zellij.state_root / "zellij" / "sock" and target.socket_dir.is_dir()


# ---------------------------------------------------------------------------
# Lifecycle
# ---------------------------------------------------------------------------


def test_detached_start_uses_the_isolated_config_and_waits_for_the_coordinator_pane(zellij: Zellij) -> None:
    zellij.fake.unready_polls = 3
    target = zellij.start()
    (start,) = zellij.fake.commands("attach")
    assert start.argv == [
        EXE, "--config-dir", str(target.config_dir), "--config", str(target.config_path),
        "--layout", str(target.layout_path), "attach", "--create-background", target.session,
    ]
    assert start.capture
    # Every command goes to the private socket folder, whatever Zellij the caller sits in.
    for call in zellij.fake.calls[1:]:
        assert call.env["ZELLIJ_SOCKET_DIR"] == str(target.socket_dir)
        assert not {"ZELLIJ", "ZELLIJ_SESSION_NAME", "ZELLIJ_PANE_ID", "ZELLIJ_CONFIG_DIR"} & set(call.env)
    polls = zellij.fake.commands("action", "list-panes")
    assert len(polls) == 4 and zellij.fake.sleeps == [0.1] * 3
    assert polls[0].argv == [
        EXE, "--session", target.session, "action", "list-panes", "--json", "--state", "--command",
    ]
    assert zellij.backend.probe(target, env=zellij.env).state == "alive"


def test_a_session_that_never_shows_its_coordinator_is_stopped_and_its_files_removed(zellij: Zellij) -> None:
    zellij.fake.never_ready = True
    with pytest.raises(PortulaError, match="had no coordinator pane within 15s"):
        zellij.start()
    target = zellij.target()
    assert zellij.fake.now == pytest.approx(15.0, abs=0.2)
    assert zellij.fake.commands("kill-session")[0].command == ["kill-session", target.session]
    assert zellij.fake.sessions == {} and not target.config_dir.exists()


def test_a_start_that_zellij_refuses_is_an_error(zellij: Zellij) -> None:
    zellij.fake.failing.add("attach")
    with pytest.raises(PortulaError, match=r"zellij attach failed \(exit 1\): attach refused"):
        zellij.start()


def test_probe_tells_absent_alive_dead_and_sessions_that_are_not_its_own(zellij: Zellij) -> None:
    backend, env = zellij.backend, zellij.env
    target = zellij.target()
    assert backend.probe(target, env=env) == mux.MuxProbe("absent")
    zellij.start()
    alive = backend.probe(target, env=env)
    assert (alive.state, alive.instance) == ("alive", mux.MuxInstance(target.session, False, True))

    # The coordinator's pane closed, and an open org chart keeps the session: dead, still owned.
    session = zellij.fake.sessions[target.session]
    session["panes"] = [pane for pane in session["panes"] if pane["is_plugin"]]
    zellij.fake.add_pane(target.session, title=target.org_title, command="python -m portula _org-pane")
    dead = backend.probe(target, env=env)
    assert (dead.state, dead.instance.owned, dead.error) == ("dead", True, None)
    session["exited"] = True  # only a saved entry is left
    assert backend.probe(target, env=env).state == "dead"
    session["exited"] = False

    # A session whose name merely starts with, or contains, this one is another session.
    zellij.fake.sessions = {f"{target.session}x": session, f"x{target.session}": session}
    assert backend.probe(target, env=env).state == "absent"

    # The exact name without this state root's launch record, or with someone else's panes.
    zellij.start()
    target.launch_path.write_text(json.dumps({**target.launch_record(), "binding": "0" * 64}))
    foreign = backend.probe(target, env=env)
    assert (foreign.state, foreign.instance.owned) == ("unknown", False)
    assert "was not started for baton 'ops'" in foreign.error
    target.launch_path.write_text(json.dumps(target.launch_record()))
    for pane in zellij.fake.sessions[target.session]["panes"]:
        pane.update(title="vim", terminal_command="vim notes.txt")
    assert backend.probe(target, env=env).state == "unknown"


def test_a_session_whose_panes_cannot_be_listed_is_unknown_and_never_restarted(
    zellij: Zellij, tmp_path: Path
) -> None:
    target = zellij.start()
    zellij.fake.failing.add("list-panes")
    probe = zellij.backend.probe(target, env=zellij.env)
    assert (probe.state, probe.instance.owned) == ("unknown", True)
    with pytest.raises(PortulaError, match="cannot inspect the panes"):
        coord.tmux_session_state(target, env=zellij.env)
    zellij.fake.raising.add("list-sessions")
    probe = zellij.backend.probe(target, env=zellij.env)
    assert (probe.state, probe.instance) == ("unknown", None) and "Access is denied" in probe.error


def test_batch_states_degrade_to_unknown_and_never_raise(zellij: Zellij) -> None:
    backend, env, root = zellij.backend, zellij.env, zellij.state_root
    assert backend.list_states(root, [], env=env) == {}
    assert zellij.fake.calls == []  # an empty view asks Zellij nothing

    live, dead, foreign = zellij.start("live"), zellij.start("dead"), zellij.start("foreign")
    zellij.fake.sessions[dead.session]["panes"] = []
    foreign.launch_path.unlink()
    before = len(zellij.fake.calls)
    states = backend.list_states(root, ["live", "dead", "foreign", "absent", "live"], env=env)
    assert {name: probe.state for name, probe in states.items()} == {
        "live": "alive", "dead": "dead", "foreign": "unknown", "absent": "absent",
    }
    assert all(probe.instance is None for probe in states.values())
    # One listing, and one pane query for each session this state root owns.
    asked = [call.command[:2] for call in zellij.fake.calls[before:]]
    assert asked == [["list-sessions", "--no-formatting"], ["action", "list-panes"], ["action", "list-panes"]]

    unknown = {"live": "unknown", "absent": "unknown"}
    zellij.fake.raising.add("list-sessions")  # zellij.exe cannot be run
    assert {n: p.state for n, p in backend.list_states(root, ["live", "absent"], env=env).items()} == unknown
    zellij.fake.raising.clear()
    backend._resolver = lambda env: None  # zellij.exe is not installed
    assert {n: p.state for n, p in backend.list_states(root, ["live", "absent"], env=env).items()} == unknown
    assert coord.tmux_session_states(root, ["live"], env=env) == {"live": "—"}


def test_attach_checks_ownership_and_hands_the_terminal_to_zellij(zellij: Zellij) -> None:
    target = zellij.target(action="attach")
    with pytest.raises(PortulaError, match="the session is not running"):
        zellij.backend.attach(target, env=zellij.env, action="attach")
    zellij.start()
    target.config_path.write_text("// from an earlier release", encoding="utf-8")
    zellij.fake.attach_status = 3
    assert zellij.backend.attach(target, env=zellij.env, action="attach") == 3
    (attach,) = [call for call in zellij.fake.commands("attach") if "--create-background" not in call.argv]
    assert attach.argv == [
        EXE, "--config-dir", str(target.config_dir), "--config", str(target.config_path),
        "attach", target.session,
    ]
    assert not attach.capture  # the terminal's own input and output
    assert attach.env["ZELLIJ_SOCKET_DIR"] == str(target.socket_dir)
    assert not {"ZELLIJ", "ZELLIJ_SESSION_NAME", "ZELLIJ_PANE_ID", "ZELLIJ_CONFIG_DIR"} & set(attach.env)
    assert "session_serialization false" in target.config_path.read_text(encoding="utf-8")  # this release's keys

    with pytest.raises(PortulaError, match="from inside that session"):
        zellij.backend.attach(target, env={**zellij.env, "ZELLIJ_SESSION_NAME": target.session}, action="attach")
    target.launch_path.unlink()
    with pytest.raises(PortulaError, match="was not started for baton 'ops'"):
        zellij.backend.attach(target, env=zellij.env, action="attach")
    assert len([c for c in zellij.fake.commands("attach") if "--create-background" not in c.argv]) == 1


def test_the_printed_attach_command_is_one_powershell_line(zellij: Zellij) -> None:
    target = ZellijTarget(
        name="ops", executable=r"C:\Program Files\It's\zellij.exe",
        state_root=Path(r"C:\Users\a b\portula"), session="portula-ops-0123456789ab",
    )
    command = zellij.backend.attach_command(target)
    assert command == (
        "$env:ZELLIJ = $null; $env:ZELLIJ_SESSION_NAME = $null; $env:ZELLIJ_PANE_ID = $null; "
        "$env:ZELLIJ_CONFIG_DIR = $null; $env:ZELLIJ_CONFIG_FILE = $null; "
        f"$env:ZELLIJ_SOCKET_DIR = '{target.socket_dir}'; "
        r"& 'C:\Program Files\It''s\zellij.exe' "
        f"'--config-dir' '{target.config_dir}' '--config' '{target.config_path}' "
        "'attach' 'portula-ops-0123456789ab'"
    )
    assert target.to_dict()["attach_command"] == command
    assert zellij.backend.attach_plan(target) == target.attach_argv()


def test_status_renames_the_coordinator_tab(zellij: Zellij) -> None:
    target = zellij.start()
    baton = {"name": "ops", "generation": 3, "host": "claude", "role": "portfolio-coordinator"}
    coord.tmux_set_status(target, repo="repo", baton=baton, env=zellij.env)
    (rename,) = zellij.fake.commands("action", "rename-tab")
    assert rename.argv[:6] == [EXE, "--session", target.session, "action", "rename-tab", "--tab-id"]
    assert zellij.fake.sessions[target.session]["tab"] == (
        "[portula coord] baton:ops · portfolio-coord · repo · gen:3 · claude · org: Ctrl+] o · detach: Ctrl+] d"
    )
    coord.tmux_set_status(target, repo="re\x1bpo #{x}", baton=baton, env=zellij.env, note=coord.NOT_REOPENED_NOTE)
    assert zellij.fake.sessions[target.session]["tab"] == (
        "[portula coord] baton:ops · portfolio-coord · re?po #{x} · gen:3 · claude · saved chat not reopened"
        " · org: Ctrl+] o · detach: Ctrl+] d"
    )
    zellij.fake.failing.add("rename-tab")
    with pytest.raises(PortulaError, match="zellij action rename-tab failed"):
        coord.tmux_set_status(target, repo="repo", baton=baton, env=zellij.env)
    zellij.fake.sessions[target.session]["panes"] = []
    with pytest.raises(PortulaError, match="no coordinator tab to rename"):
        coord.tmux_set_status(target, repo="repo", baton=baton, env=zellij.env)


def test_stop_kills_exactly_its_own_session_and_removes_only_its_files(zellij: Zellij) -> None:
    backend, env = zellij.backend, zellij.env
    target, other = zellij.start(), zellij.start("other")
    snapshot = zellij.state_root / ".coord-env.keep.json"
    snapshot.write_text("{}", encoding="utf-8")
    assert backend.stop(zellij.target("absent"), env=env) is False
    assert backend.stop(target, env=env) is True
    (kill,) = zellij.fake.commands("kill-session")
    assert kill.command == ["kill-session", target.session]
    assert list(zellij.fake.sessions) == [other.session]
    assert not target.config_dir.exists()
    assert other.launch_path.is_file() and snapshot.is_file() and target.socket_dir.is_dir()
    assert backend.stop(target, env=env) is False

    # A session under this name that this state root did not start is left alone.
    other.launch_path.unlink()
    with pytest.raises(PortulaError, match="was not started for baton 'other'"):
        backend.stop(other, env=env)
    assert len(zellij.fake.commands("kill-session")) == 1 and other.session in zellij.fake.sessions


def test_stop_confirms_the_exit_and_deletes_a_saved_entry(zellij: Zellij) -> None:
    target = zellij.start()
    zellij.fake.kill_leaves_exited = True
    assert zellij.backend.stop(target, env=zellij.env) is True
    assert zellij.fake.commands("delete-session")[0].command == ["delete-session", "--force", target.session]
    assert zellij.fake.sessions == {}

    target = zellij.start()
    zellij.fake.kill_leaves_exited, zellij.fake.kill_ignored = False, True
    started = zellij.fake.now
    with pytest.raises(PortulaError, match="was still running 10s after it was told to stop"):
        zellij.backend.stop(target, env=zellij.env)
    assert zellij.fake.now - started == pytest.approx(10.0, abs=0.2)
    assert target.launch_path.is_file()  # still its session: the files stay


# ---------------------------------------------------------------------------
# The right-hand org-chart pane
# ---------------------------------------------------------------------------


def test_the_org_key_opens_one_right_hand_pane_and_keeps_focus_on_the_coordinator(zellij: Zellij) -> None:
    target = zellij.start()
    zellij.keep_open = True
    code, out = zellij.press_org_key(target)
    assert (code, out) == (0, "")
    (pane,) = zellij.org_panes(target)
    actions = [call.command for call in zellij.fake.calls if call.command[:1] == ["action"]][-3:]
    assert actions == [
        ["action", "list-panes", "--json", "--state", "--command"],
        ["action", "resize", "--pane-id", f"terminal_{pane}", "decrease", "left"],  # 50% -> about 45%
        ["action", "move-focus", "left"],
    ]
    chart = zellij.fake.calls[-1]
    assert chart.argv == [PYTHON, "-P", "-m", "portula", "tui", "--state-dir", str(zellij.state_root.resolve())]
    assert not chart.capture
    assert not any("floating" in arg.lower() for call in zellij.fake.calls for arg in call.argv)
    assert zellij.backend.probe(target, env=zellij.env).state == "alive"


def test_the_org_key_toggles_and_never_stacks_a_second_pane(zellij: Zellij) -> None:
    target = zellij.start()
    zellij.keep_open = True
    zellij.press_org_key(target)
    (first,) = zellij.org_panes(target)
    charts = len([call for call in zellij.fake.calls if "tui" in call.argv])

    zellij.keep_open = False  # the second pane exits at once, and close_on_exit closes it
    code, _ = zellij.press_org_key(target)
    assert code == 0
    assert zellij.fake.commands("action", "close-pane")[0].command == [
        "action", "close-pane", "--pane-id", f"terminal_{first}",
    ]
    assert zellij.org_panes(target) == []
    assert len([call for call in zellij.fake.calls if "tui" in call.argv]) == charts  # no second chart
    assert zellij.backend.probe(target, env=zellij.env).state == "alive"  # the coordinator is untouched

    zellij.keep_open = True
    zellij.press_org_key(target)  # and the next press opens it again
    assert len(zellij.org_panes(target)) == 1


def test_q_closes_the_chart_and_without_textual_the_plain_chart_waits_for_enter(zellij: Zellij) -> None:
    target = zellij.start()
    code, out = zellij.press_org_key(target, tui=0)  # `q` ends `portula tui` with 0
    assert (code, out) == (0, "") and zellij.org_panes(target) == []

    code, out = zellij.press_org_key(target, tui=2, org=0)
    assert (code, out) == (0, "\nPress Enter to close...")
    ran = [call.argv[4] for call in zellij.fake.calls if "-m" in call.argv][-2:]
    assert ran == ["tui", "org"]
    assert zellij.fake.calls[-1].argv == [
        PYTHON, "-P", "-m", "portula", "org", "--state-dir", str(zellij.state_root.resolve()),
    ]


def test_the_org_pane_command_refuses_other_sessions_and_unreadable_ones(zellij: Zellij, tmp_path: Path) -> None:
    _, _, target = coordinator(zellij, tmp_path)
    code, out, err = cli(zellij, "_org-pane", "--mux-session", "portula-other-0123456789ab", cwd=tmp_path)
    assert code == 1 and "is not a portula coord session of this state directory" in out, err
    code, out, err = cli(zellij, "_org-pane", "--mux-session", f"{target.session}x", cwd=tmp_path)
    assert code == 1
    zellij.fake.failing.add("list-panes")
    code, out, err = cli(zellij, "_org-pane", "--mux-session", target.session, cwd=tmp_path)
    assert code == 1 and "no org chart was opened" in out
    assert not any("-m" in call.argv for call in zellij.fake.calls)
    zellij.fake.failing.clear()
    code, out, err = cli(zellij, "_org-pane", "--mux-session", target.session, cwd=tmp_path)
    assert (code, out, err) == (0, "", "") and zellij.fake.calls[-1].argv[4] == "tui"


# ---------------------------------------------------------------------------
# Coordinator and CLI wiring
# ---------------------------------------------------------------------------


def test_coord_starts_a_zellij_baton_and_reports_it_without_a_tmux_object(zellij: Zellij, tmp_path: Path) -> None:
    repo = init_git_repo(tmp_path / "repo")
    code, out, err = cli(zellij, "coord", "--name", "ops", "--host", "codex", "--no-attach", "--json", cwd=repo)
    assert code == 0, err
    result = json.loads(out)
    target = zellij.target()
    assert "tmux" not in result
    assert result["mux"] == {**target.to_dict(started=True), "attach_argv": target.attach_argv()}
    assert result["mux"]["backend"] == "zellij" and result["mux"]["session"] == target.session
    assert (result["action"], result["baton"]["launch_mode"], result["attached"]) == ("created", "zellij", False)

    layout = zellij.fake.sessions[target.session]["layout"]
    assert '"_coord-run"' in layout and f'"--mux-backend" "zellij" "--mux-session" "{target.session}"' in layout
    assert "--tmux-socket" not in layout and not (zellij.state_root / "tmux.conf").exists()
    # The caller's Zellij is not the pane's: none of its selectors are in the snapshot.
    (snapshot,) = zellij.state_root.glob(".coord-env.*.json")
    saved = json.loads(snapshot.read_text(encoding="utf-8"))
    assert saved["PATH"] == zellij.env["PATH"] and not [key for key in saved if key.startswith("ZELLIJ")]
    pane = coord.load_env_snapshot(
        snapshot, {"ZELLIJ_SESSION_NAME": target.session, "ZELLIJ_PANE_ID": "1", "SECRET": "server"},
        owned=coord.pane_owned_env("zellij"),
    )
    assert (pane["ZELLIJ_SESSION_NAME"], pane["ZELLIJ_PANE_ID"]) == (target.session, "1")
    assert "SECRET" not in pane and not snapshot.exists()

    code, text, err = cli(zellij, "coord", "--name", "ops", "--no-attach", cwd=repo)
    assert code == 0, err
    assert f"zellij_session: {target.session} (socket folder {target.socket_dir}, already running)" in text
    assert f"attach_command: {zellij.backend.attach_command(target)}" in text
    assert len([c for c in zellij.fake.commands("attach") if "--create-background" in c.argv]) == 1


def test_coord_attaches_and_reports_the_session_after_a_detach(zellij: Zellij, tmp_path: Path) -> None:
    repo = init_git_repo(tmp_path / "repo")
    code, text, err = cli(zellij, "coord", "--name", "ops", "--host", "codex", cwd=repo)
    assert code == 0, err
    assert "remains pending_launch on codex (gen=1; zellij session running)" in text
    zellij.fake.attach_status = 1
    code, text, err = cli(zellij, "attach", "--name", "ops", cwd=repo)
    assert code == 1 and "attach: zellij attach exited with status 1" in err


def test_attach_print_command_plans_without_starting_or_attaching(zellij: Zellij, tmp_path: Path) -> None:
    repo = init_git_repo(tmp_path / "repo")
    store = BatonStore(load_config(start_dir=repo, state_dir=zellij.state_root, env=zellij.env).roots)
    store.start_baton(name="ops", host="codex", start_dir=repo, launch_mode="zellij")
    target = zellij.target()
    code, out, err = cli(zellij, "attach", "--name", "ops", "--print-command", "--json", cwd=repo)
    assert code == 0, err
    result = json.loads(out)
    assert (result["format"], result["attached"]) == ("portula-attach-v1", False)
    assert result["argv"] == target.attach_argv() and result["mux"] == json.loads(json.dumps(target.to_dict()))
    assert result["command"] == zellij.backend.attach_command(target) and "tmux" not in result
    code, out, err = cli(zellij, "attach", "--name", "ops", "--print-command", cwd=repo)
    assert out == zellij.backend.attach_command(target) + "\n" and out.startswith("$env:ZELLIJ = $null; ")
    assert [call.command for call in zellij.fake.calls if call.command != ["--version"]] == []
    assert not (zellij.state_root / "zellij").exists()


def coordinator(zellij: Zellij, tmp_path: Path) -> tuple[BatonStore, object, ZellijTarget]:
    repo = init_git_repo(tmp_path / "repo")
    config = load_config(start_dir=repo, state_dir=zellij.state_root, env=zellij.env)
    store = BatonStore(config.roots, coord=config.coord)
    store.start_baton(
        name="ops", host="codex", start_dir=repo, launch_mode="zellij", status="pending_launch",
    )
    return store, config, zellij.start()


def test_the_org_pane_survives_handoffs_and_a_permanent_exit_ends_the_session(
    zellij: Zellij, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store, config, target = coordinator(zellij, tmp_path)
    zellij.keep_open = True
    zellij.press_org_key(target)
    hosts: list[tuple[str, list[int], str]] = []

    def run_host(run_argv, *, attach_name, cwd, env):
        baton = store.get_baton("ops")
        hosts.append((attach_name, zellij.org_panes(target), zellij.fake.sessions[target.session]["tab"]))
        if baton["generation"] < 3:  # hand off twice, then `/exit` without a handoff
            store.handoff_baton(
                name="ops", to_host="claude" if baton["host"] == "codex" else "codex",
                launch_mode="zellij", trigger="manual", expected_generation=baton["generation"],
            )
        return 0, 60.0

    monkeypatch.setattr(coord, "_run_host", run_host)
    status = io.StringIO()
    result = coord.run_coord_loop(
        store=store, config=config, name="ops", env=zellij.env, status_stream=status, tmux_target=target,
    )
    assert result["exited_reason"] == "exited"
    assert [host for host, _, _ in hosts] == ["codex", "claude", "codex"]
    # The same org pane was open under every generation, and nothing closed or killed it between.
    assert len({tuple(panes) for _, panes, _ in hosts}) == 1 and len(hosts[0][1]) == 1
    assert [re.search(r"gen:(\d) · (\w+)", tab).groups() for _, _, tab in hosts] == [
        ("1", "codex"), ("2", "claude"), ("3", "codex"),
    ]
    assert zellij.fake.commands("action", "close-pane") == []
    # The permanent exit took the session, and the org pane with it, in one exact kill.
    (kill,) = zellij.fake.commands("kill-session")
    assert kill.command == ["kill-session", target.session]
    assert zellij.fake.sessions == {} and not target.config_dir.exists()
    assert [row["launch_mode"] for row in result["attachments"]] == ["zellij"] * 3


def test_a_released_baton_ends_the_session_but_a_no_loop_handoff_keeps_it(
    zellij: Zellij, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store, config, target = coordinator(zellij, tmp_path)
    zellij.keep_open = True
    zellij.press_org_key(target)

    def hand_off(run_argv, *, attach_name, cwd, env):
        store.handoff_baton(name="ops", to_host="claude", launch_mode="zellij", trigger="manual")
        return 0, 60.0

    monkeypatch.setattr(coord, "_run_host", hand_off)
    result = coord.run_coord_loop(
        store=store, config=config, name="ops", env=zellij.env, loop=False, tmux_target=target,
    )
    assert result["exited_reason"] == "handoff_pending_no_loop"
    assert zellij.fake.commands("kill-session") == [] and len(zellij.org_panes(target)) == 1

    def release(run_argv, *, attach_name, cwd, env):
        store.release_baton(name="ops")
        return 0, 60.0

    monkeypatch.setattr(coord, "_run_host", release)
    result = coord.run_coord_loop(store=store, config=config, name="ops", env=zellij.env, tmux_target=target)
    assert result["exited_reason"] == "released"
    assert len(zellij.fake.commands("kill-session")) == 1 and zellij.fake.sessions == {}


def test_coord_run_takes_the_zellij_identity_and_keeps_the_tmux_flags(zellij: Zellij, tmp_path: Path) -> None:
    store, config, target = coordinator(zellij, tmp_path)
    repo = tmp_path / "repo"
    code, out, err = cli(
        zellij, "_coord-run", "--name", "ops", "--mux-backend", "zellij", "--mux-session", "portula-ops-wrong",
        cwd=repo,
    )
    assert code == 1 and "_coord-run: zellij session does not match the state root" in err
    code, out, err = cli(zellij, "_coord-run", "--name", "ops", "--mux-backend", "zellij", cwd=repo)
    assert code == 1 and "--mux-backend zellij needs --mux-session" in err
    assert zellij.fake.commands("kill-session") == []

    argv = coord.build_coord_run_argv(
        config=config, name="ops", target=target, cwd=repo, env_file=zellij.state_root / ".coord-env.x.json",
    )
    assert argv[argv.index("--name") + 2:argv.index("--cwd")] == ["--mux-backend", "zellij", "--mux-session", target.session]
    code, out, err = cli(zellij, *argv[4:argv.index("--cwd")], "--json", cwd=repo)
    assert code == 0, err
    assert json.loads(out)["exited_reason"] == "exited" and zellij.fake.sessions == {}
    assert main(["_coord-run", "--mux-backend", "screen"], stderr=io.StringIO()) == 2


def test_a_handoff_on_windows_records_the_zellij_pane(zellij: Zellij, tmp_path: Path) -> None:
    store, config, target = coordinator(zellij, tmp_path)
    result = coord.handoff_execute(
        store=store, config=config, name="ops", to_host="claude", prompt="continue", force=True,
        pre_create=True, cwd=tmp_path / "repo", env=zellij.env,
    )
    assert result["baton"]["launch_mode"] == "zellij"
    assert result["pre_create_skipped_reason"] == (
        "claude successors launch directly in the portula coord zellij pane"
    )


# ---------------------------------------------------------------------------
# The session-start lock on Windows
# ---------------------------------------------------------------------------


class FakeLocks:
    """``LockFileEx`` over real files: one exclusive holder per path, on an injected clock."""

    def __init__(self) -> None:
        self.now = 0.0
        self.handles: dict[int, Path] = {}
        self.held: set[Path] = set()
        self.events: list[tuple] = []
        sid = "S-1-5-21-1-2-3-1001"
        self.ops = win32.Win32Ops(
            known_folder=lambda name: None, attributes=lambda path: 0, current_user_sid=lambda: sid,
            security=lambda path: win32.SecurityInfo(sid, (win32.Ace(sid, 0x1F01FF),)),
            mkdir=lambda path: path.mkdir(), create_file=lambda path: path.open("x+b"),
            open_lock=self.open_lock, close=self.close, lock=self.lock, unlock=self.unlock,
            monotonic=lambda: self.now, sleep=self.sleep,
        )

    def open_lock(self, path: Path, write: bool) -> int:
        handle = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
        self.handles[handle] = path
        self.events.append(("open", path.name, write))
        return handle

    def close(self, handle: int) -> None:
        self.events.append(("close", self.handles.pop(handle).name))
        os.close(handle)

    def lock(self, handle: int, flags: int, offset: int, length: int) -> None:
        self.events.append(("lock", flags, offset, length))
        if self.handles[handle] in self.held:
            error = OSError("locked")
            error.winerror = win32.ERROR_LOCK_VIOLATION
            raise error
        self.held.add(self.handles[handle])

    def unlock(self, handle: int, offset: int, length: int) -> None:
        self.events.append(("unlock", offset, length))
        self.held.remove(self.handles[handle])

    def sleep(self, seconds: float) -> None:
        self.now += seconds


def test_the_session_start_lock_is_an_exclusive_lockfileex_on_windows(tmp_path: Path) -> None:
    locks = FakeLocks()
    name = "coord-start.portula-ops.lock"
    exclusive = win32.LOCKFILE_EXCLUSIVE_LOCK | win32.LOCKFILE_FAIL_IMMEDIATELY
    with coord._session_start_lock(tmp_path, "ops", platform="win32", win32_ops=locks.ops):
        assert locks.events == [("open", name, True), ("lock", exclusive, 0, 1)]
        assert locks.held == {tmp_path / name}
        # Another baton never waits; the same one gives up after its timeout.
        with coord._session_start_lock(tmp_path, "api", platform="win32", win32_ops=locks.ops):
            assert len(locks.held) == 2
        with pytest.raises(PortulaError, match=r"coord: timed out after 0\.2s waiting for the session-start lock"):
            with coord._session_start_lock(tmp_path, "ops", timeout=0.2, platform="win32", win32_ops=locks.ops):
                raise AssertionError("the lock was held twice")
        assert locks.now == pytest.approx(0.2)
    assert locks.events[-2:] == [("unlock", 0, 1), ("close", name)]
    assert locks.held == set() and locks.handles == {}
    assert (tmp_path / name).is_file()  # never unlinked

    with pytest.raises(RuntimeError):  # released when the start fails
        with coord._session_start_lock(tmp_path, "ops", platform="win32", win32_ops=locks.ops):
            raise RuntimeError("start failed")
    assert locks.held == set() and locks.handles == {}

    reparse = win32.Win32Ops(**{
        **{f: getattr(FakeLocks().ops, f) for f in win32.Win32Ops.__dataclass_fields__},
        "attributes": lambda path: win32.FILE_ATTRIBUTE_REPARSE_POINT if path.name == name else 0,
    })
    with pytest.raises(PortulaError, match="coord: .*reparse"):
        with coord._session_start_lock(tmp_path, "ops", platform="win32", win32_ops=reparse):
            raise AssertionError("a junction was locked")


def test_the_session_start_lock_stays_flock_on_posix(tmp_path: Path) -> None:
    with coord._session_start_lock(tmp_path, "ops"):
        with pytest.raises(PortulaError, match="timed out after 0.1s waiting for the session-start lock"):
            with coord._session_start_lock(tmp_path, "ops", timeout=0.1, platform="linux"):
                raise AssertionError("the lock was held twice")


# ---------------------------------------------------------------------------
# The launch mode in the store
# ---------------------------------------------------------------------------


def test_a_store_from_before_zellij_gains_the_launch_mode_without_losing_a_row(tmp_path: Path) -> None:
    repo = init_git_repo(tmp_path / "repo")
    store = BatonStore(load_config(start_dir=repo, state_dir=tmp_path / "state").roots)
    store.start_baton(name="ops", host="codex", start_dir=repo, now="2026-12-20T12:00:00Z")
    store.start_baton(name="api", host="agy", start_dir=repo, parent_name="ops", role="project-coordinator")
    store.handoff_baton(name="ops", to_host="claude", launch_mode="tmux", trigger="manual", pending_prompt="go")
    old_check = "CHECK (launch_mode IN ('tmux', 'agy-ls', 'codex-queue'))"

    def tables(conn: sqlite3.Connection) -> dict[str, list[tuple]]:
        names = [row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table' ORDER BY name")]
        return {
            name: conn.execute(f"SELECT * FROM {name} ORDER BY 1, 2").fetchall()
            for name in names if not name.startswith("sqlite_")
        }

    def baton_sql(conn: sqlite3.Connection) -> str:
        return conn.execute("SELECT sql FROM sqlite_master WHERE name = 'coordinator_baton'").fetchone()[0]

    # Put the table back as the release before this one created it, with a damaged row in it.
    with sqlite3.connect(store.db_path) as conn:
        current = baton_sql(conn)
        assert "'tmux', 'zellij', 'agy-ls', 'codex-queue'" in current
        conn.execute("ALTER TABLE coordinator_baton RENAME TO moved")
        conn.execute(current.replace("'tmux', 'zellij', ", "'tmux', "))
        conn.execute("INSERT INTO coordinator_baton SELECT * FROM moved")
        conn.execute("DROP TABLE moved")
        conn.execute("PRAGMA ignore_check_constraints = ON")
        conn.execute(
            "INSERT INTO coordinator_baton (name, generation, host, status, created_at, updated_at) "
            "VALUES ('damaged', 0, 'agy', 'active', 'then', 'then')"
        )
        conn.commit()
        conn.execute("PRAGMA ignore_check_constraints = OFF")
        assert old_check in baton_sql(conn)
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("UPDATE coordinator_baton SET launch_mode = 'zellij' WHERE name = 'ops'")
        conn.rollback()
        before = tables(conn)
    assert len(before["coordinator_baton"]) == 3 and before["coordinator_handoffs"] and before["ledger_events"]

    # Reading changes nothing; the first write widens the constraint and keeps every row.
    assert store.get_baton("ops")["launch_mode"] == "tmux"
    with sqlite3.connect(store.db_path) as conn:
        assert old_check in baton_sql(conn) and tables(conn) == before
    store.start_baton(name="win", host="codex", start_dir=repo, launch_mode="zellij")
    with sqlite3.connect(store.db_path) as conn:
        assert baton_sql(conn) == current
        after = tables(conn)
        assert "moved" not in after and "coordinator_baton_modes" not in after
    for name, rows in before.items():
        if name != "fiber_counter":  # the one row that counts, which the new baton advanced
            assert set(rows) <= set(after[name]), name
    assert [row for row in after["coordinator_baton"] if row not in before["coordinator_baton"]][0][0] == "win"
    assert store.get_baton("win")["launch_mode"] == "zellij"
    assert store.get_baton("api")["parent_name"] == "ops"
    assert [row["name"] for row in store.snapshot().damaged_batons] == ["damaged"]
    store.handoff_baton(name="ops", to_host="codex", launch_mode="zellij", trigger="manual")
    assert store.get_baton("ops")["launch_mode"] == "zellij"
    assert BATON_LAUNCH_MODES == ("tmux", "zellij", "agy-ls", "codex-queue")
    with pytest.raises(PortulaError, match="invalid launch mode 'screen'"):
        store.start_baton(name="bad", host="codex", start_dir=repo, launch_mode="screen")


def test_a_failed_first_write_leaves_the_older_table_as_it_was(tmp_path: Path) -> None:
    repo = init_git_repo(tmp_path / "repo")
    store = BatonStore(load_config(start_dir=repo, state_dir=tmp_path / "state").roots)
    store.start_baton(name="ops", host="codex", start_dir=repo)
    with sqlite3.connect(store.db_path) as conn:
        current = conn.execute("SELECT sql FROM sqlite_master WHERE name = 'coordinator_baton'").fetchone()[0]
        conn.execute("ALTER TABLE coordinator_baton RENAME TO moved")
        conn.execute(current.replace("'tmux', 'zellij', ", "'tmux', "))
        conn.execute("INSERT INTO coordinator_baton SELECT * FROM moved")
        conn.execute("DROP TABLE moved")
        conn.commit()
        before = conn.execute("SELECT * FROM sqlite_master ORDER BY name").fetchall()
    with pytest.raises(PortulaError):
        store.start_baton(name="bad", host="codex", start_dir=repo, launch_mode="screen")
    with pytest.raises(PortulaError):
        store.handoff_baton(name="none", to_host="codex", launch_mode="zellij", trigger="manual")
    with sqlite3.connect(store.db_path) as conn:
        assert conn.execute("SELECT * FROM sqlite_master ORDER BY name").fetchall() == before


# ---------------------------------------------------------------------------
# The interactive view
# ---------------------------------------------------------------------------


def test_the_snapshot_reads_zellij_states_and_unknown_when_zellij_is_unavailable(
    zellij: Zellij, tmp_path: Path
) -> None:
    repo = init_git_repo(tmp_path / "repo")
    store = BatonStore(load_config(start_dir=repo, state_dir=zellij.state_root, env=zellij.env).roots)
    for name in ("live", "dead", "foreign", "idle"):
        store.start_baton(name=name, host="codex", start_dir=repo, launch_mode="zellij")
    store.start_baton(name="gone", host="codex", start_dir=repo, launch_mode="zellij")
    store.release_baton(name="gone")
    zellij.start("live")
    zellij.fake.sessions[zellij.start("dead").session]["panes"] = []
    zellij.start("foreign").launch_path.unlink()

    snapshot = tui.read_snapshot(store, env=zellij.env)
    assert snapshot["mux_backend"] == "zellij"
    assert snapshot["tmux"] == {"live": "alive", "dead": "dead", "foreign": "—", "idle": "absent"}
    assert snapshot["tmux_socket"] == str(zellij.state_root / "zellij" / "sock")
    row = {**store.get_baton("live"), "tmux": "alive", "state": "active", "handoffs": []}
    detail = tui.baton_detail(row, snapshot)
    session = mux.zellij_session_name(zellij.state_root, "live")
    assert f"zellij alive · socket {snapshot['tmux_socket']} · session {session}" in detail
    assert "mode zellij" in detail and "tmux alive" not in detail
    assert [label for label, _, _ in tui._baton_columns()][6] == "ZELLIJ"

    zellij.backend._resolver = lambda env: None  # a refresh without zellij.exe still succeeds
    calls = len(zellij.fake.calls)
    snapshot = tui.read_snapshot(store, env=zellij.env)
    assert snapshot["tmux"] == dict.fromkeys(("live", "dead", "foreign", "idle"), "—")
    assert len(zellij.fake.calls) == calls


@pytest.mark.asyncio
async def test_the_batons_table_shows_zellij_sessions(zellij: Zellij, tmp_path: Path) -> None:
    import test_tui

    repo = init_git_repo(tmp_path / "repo")
    store = BatonStore(load_config(start_dir=repo, state_dir=zellij.state_root, env=zellij.env).roots)
    for name in ("live", "idle", "foreign"):
        store.start_baton(name=name, host="codex", start_dir=repo, launch_mode="zellij")
    zellij.start("live")
    zellij.start("foreign").launch_path.unlink()
    app = tui.build_app(store, env=zellij.env, refresh_interval=3600.0, now=test_tui.NOW)
    async with app.run_test(size=(120, 40)) as pilot:
        await test_tui.loaded(pilot)
        await pilot.press("v")
        await pilot.pause()
        assert test_tui.keys(app, "batons") == ["foreign", "idle", "live"]
        assert test_tui.column(app, "batons", "ZELLIJ") == ["—", "absent", "alive"]
        zellij.backend._resolver = lambda env: None
        await test_tui.refresh(pilot)
        assert test_tui.column(app, "batons", "ZELLIJ") == ["—", "—", "—"]


def test_posix_views_and_results_keep_their_tmux_names() -> None:
    assert [label for label, _, _ in tui._baton_columns()][6] == "TMUX"
    assert tui._baton_columns() is tui._BATON_COLUMNS
    assert coord.pane_owned_env("tmux") == coord.pane_owned_env(None) == coord._PANE_OWNED_ENV
    assert sys.platform != "win32" and select_mux_backend().name == "tmux"
