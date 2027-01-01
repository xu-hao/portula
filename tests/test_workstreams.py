"""The state matrix of batons that are shared by every folder of one user.

Rows: where a command runs, which baton it names, what state the baton and its start folder
are in, what 0.1.0 left behind, and where the state directory is. tmux and the hosts are stubs;
``test_coord_tmux.py`` runs the same flows on a real isolated server.
"""

from concurrent.futures import ThreadPoolExecutor
import contextlib
import json
import os
from pathlib import Path
import shlex
import shutil
import sqlite3
import stat
import subprocess
import sys

import pytest

if sys.platform != "win32":
    import fcntl

import conftest
from coordinator_pane import Pane
from portula import coord, state
from portula.config import load_config
from portula.store import BatonStore
from test_coord_handoff import (  # noqa: F401 (fake_tmux_bin is an autouse fixture)
    LIVE_TMUX,
    fake_tmux_bin,
    init_git_repo,
    make_agent_usage,
    make_snapshot,
    requires_posix_tmux,
    run_cli,
    tmux_calls,
    user_config,
    write_executable,
    write_quota_stub,
)
from test_zellij_backend import windows_mux, zellij  # noqa: F401 (fixtures)

SRC = Path(__file__).resolve().parents[1] / "src"
FOLDERS = ("start-repository", "subfolder", "linked-worktree", "other-repository", "same-name", "outside")


class World:
    """Two repositories called ``app``, one called ``lib``, a worktree, and a plain folder."""

    def __init__(self, root: Path) -> None:
        self.app = init_git_repo(root / "one" / "app")
        self.twin = init_git_repo(root / "two" / "app")
        self.lib = init_git_repo(root / "lib")
        self.worktree = root / "app-feature"
        subprocess.run(
            ["git", "-C", str(self.app), "worktree", "add", "-q", "-b", "feature", str(self.worktree)],
            check=True, capture_output=True,
        )
        self.outside = root / "plain"
        self.outside.mkdir()
        sub = self.app / "src"
        sub.mkdir()
        self.folders = {
            "start-repository": self.app,
            "subfolder": sub,
            "linked-worktree": self.worktree,
            "other-repository": self.lib,
            "same-name": self.twin,
            "outside": self.outside,
        }

    def ok(self, folder: Path, *argv: str, env: dict[str, str] | None = None) -> dict:
        code, out, err = run_cli([*argv, "--json"], cwd=folder, env=env)
        assert code == 0, err
        return json.loads(out)

    def fail(self, folder: Path, *argv: str, env: dict[str, str] | None = None) -> str:
        code, out, err = run_cli(list(argv), cwd=folder, env=env)
        assert (code, out) == (1, ""), (out, err)
        return err

    def start(self, folder: Path, *argv: str, host: str = "codex") -> dict:
        return self.ok(folder, "coord", "--host", host, "--no-attach", *argv)

    def batons(self) -> dict[str, dict]:
        status = self.ok(self.outside, "status")
        return {b["name"]: b for b in status["coordinator_batons"]}


@pytest.fixture
def world(tmp_path: Path) -> World:
    return World(tmp_path)


@pytest.fixture
def default_root() -> Path:
    return Path(os.environ["XDG_STATE_HOME"]) / "portula"


def pane_folders(bin_dir: Path) -> list[str]:
    """Return the folder of every tmux session that was started, in order."""
    return [c[c.index("--cwd") + 1] for c in tmux_calls(bin_dir) if "new-session" in c]


def quota_env(tmp_path: Path) -> dict[str, str]:
    """Return an environment whose quota command reports codex as low and agy as healthy."""
    payload = tmp_path / "quota.json"
    payload.write_text(
        json.dumps(
            make_snapshot(
                {
                    "codex": make_agent_usage(session_used=95.0),
                    "agy": make_agent_usage(session_used=5.0),
                    "claude": make_agent_usage(session_used=50.0),
                }
            )
        ),
        encoding="utf-8",
    )
    bin_dir = tmp_path / "quota-bin"
    write_quota_stub(bin_dir, payload)
    return {"PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}"}


# --- folder x command -------------------------------------------------------------------------


@pytest.mark.parametrize("folder", FOLDERS)
@requires_posix_tmux
def test_a_named_baton_is_the_same_from_every_folder(
    world: World, tmp_path: Path, fake_tmux_bin: Path, folder: str  # noqa: F811
) -> None:
    cwd = world.folders[folder]
    quota = quota_env(tmp_path)
    started = world.start(world.app, "--name", "billing", "--prompt", "Go")
    assert started["baton"]["start_dir"] == str(world.app)
    name = ("--name", "billing")

    again = world.ok(cwd, "coord", *name, "--no-attach")
    assert (again["action"], again["baton"]) == ("reattach", started["baton"])
    assert again["tmux"]["socket"] == started["tmux"]["socket"]
    assert again["attach_hint"] == "portula attach --name billing"
    assert world.ok(cwd, "attach", *name)["argv"] == started["tmux"]["attach_argv"]
    assert [b["name"] for b in world.ok(cwd, "status")["coordinator_batons"]] == ["billing"]

    check = world.ok(cwd, "handoff", "--check", *name, env=quota)
    assert (check["active_host"], check["recommended_target"]) == ("codex", "agy")
    moved = world.ok(cwd, "handoff", "--auto", *name, "--prompt", "Next", env=quota)
    assert (moved["baton"]["generation"], moved["baton"]["host"]) == (2, "agy")
    moved = world.ok(cwd, "handoff", "--to", "claude", *name)
    assert (moved["baton"]["generation"], moved["baton"]["host"]) == (3, "claude")
    code, _, err = run_cli(["attach", *name], cwd=cwd)
    assert code == 0, err

    # Every session, including the successors', starts where the baton did.
    assert set(pane_folders(fake_tmux_bin)) == {str(world.app)}
    assert world.batons()["billing"]["start_dir"] == str(world.app)
    world.ok(cwd, "handoff", "--release", *name)
    assert world.batons()["billing"]["status"] == "released"


@pytest.mark.parametrize("folder", FOLDERS)
def test_hooks_find_the_coordinator_from_every_folder(world: World, tmp_path: Path, folder: str) -> None:
    cwd = world.folders[folder]
    baton = world.start(world.app, "--name", "billing", host="agy")
    env = baton["attach_plan"]["env"]
    for event, steps in (("session-start", 1), ("pre-invocation", 1)):
        payload = {"conversationId": "a-1", "invocationNum": 0, "cwd": str(cwd)}
        ((code, out, err),) = Pane(tmp_path).run(
            env, Pane.portula("hook", event, "--host", "agy", stdin=payload), cwd=cwd
        )
        assert (code, err) == (0, "")
        assert len(json.loads(out)["injectSteps"]) == steps
        assert "baton=billing" in out
    assert [s["session_id"] for s in world.ok(cwd, "status")["active_sessions"]] == ["a-1"]


@requires_posix_tmux
def test_attach_works_from_a_symlinked_folder_but_a_new_baton_is_refused_there(world: World) -> None:
    link = world.outside / "link"
    link.symlink_to(world.app)
    world.start(world.app, "--name", "billing")
    assert world.ok(link, "attach", "--name", "billing")["name"] == "billing"
    for name in ((), ("--name", "new")):
        assert "refusing symlink" in world.fail(link, "coord", *name, "--host", "codex")


@pytest.mark.skipif(sys.platform == "win32", reason="requires unlinking a directory while a POSIX shell is in it")
def test_a_deleted_current_folder_is_a_clear_error(world: World, tmp_path: Path) -> None:
    gone = tmp_path / "gone"
    gone.mkdir()
    proc = subprocess.run(
        ["sh", "-c", 'cd "$1" && rmdir "$1" && exec "$2" -m portula status', "sh", str(gone), sys.executable],
        env={**os.environ, "PYTHONPATH": str(SRC)}, capture_output=True, text=True, check=False,
    )
    assert proc.returncode == 1
    assert proc.stderr.startswith("portula: the current folder no longer exists")


def test_a_command_that_fails_before_anything_is_recorded_leaves_a_readable_store(world: World) -> None:
    assert "no active" in world.fail(world.app, "handoff", "--release")
    assert world.batons() == {}


# --- baton name --------------------------------------------------------------------------


@pytest.mark.parametrize("folder", FOLDERS)
@requires_posix_tmux
def test_an_omitted_name_is_the_one_global_portfolio_from_every_folder(world: World, folder: str) -> None:
    started = world.start(world.folders[folder])
    assert (started["name"], started["baton"]["role"]) == ("portfolio", "portfolio-coordinator")
    assert started["baton"]["start_dir"] == str(world.folders[folder])
    for other in world.folders.values():
        assert world.ok(other, "coord", "--no-attach")["action"] == "reattach"
        assert world.ok(other, "attach")["baton"] == started["baton"]
    assert world.ok(world.outside, "handoff", "--check")["name"] == "portfolio"
    assert world.ok(world.lib, "handoff", "--to", "agy")["baton"]["generation"] == 2
    assert world.ok(world.twin, "handoff", "--release")["name"] == "portfolio"


def test_the_environment_names_the_baton_only_inside_a_managed_coordinator(world: World) -> None:
    world.start(world.app, "--name", "billing")
    world.start(world.app)
    for env, name in (
        ({"PORTULA_BATON_NAME": "billing"}, "portfolio"),
        ({"PORTULA_COORD_MANAGED": "1"}, "portfolio"),
        ({"PORTULA_COORD_MANAGED": "1", "PORTULA_BATON_NAME": "billing"}, "billing"),
        # What 0.2.0 exported names nothing.
        ({"PORTULA_COORD_MANAGED": "1", "PORTULA_BATON_WORKSTREAM": "billing"}, "portfolio"),
    ):
        assert world.ok(world.lib, "attach", env=env)["name"] == name


@pytest.mark.parametrize("command", ["coord", "attach", "handoff --check", "org", "tui", "org update n"])
def test_the_old_workstream_option_is_gone(tmp_path: Path, command: str, capsys: pytest.CaptureFixture[str]) -> None:
    code, _, _ = run_cli([*command.split(), "--workstream=x"], cwd=tmp_path)
    assert code == 2
    assert "unrecognized arguments: --workstream" in capsys.readouterr().err


# --- roles ------------------------------------------------------------------------------------


def test_a_child_baton_is_one_layer_below_its_parent_unless_told_otherwise(world: World) -> None:
    started = [
        world.start(world.app, *argv)["baton"]
        for argv in (
            (), ("--name", "app", "--parent", "portfolio"), ("--name", "epic", "--parent", "app"),
            ("--name", "sub", "--parent", "epic"), ("--name", "early", "--parent", "not-started-yet"),
            ("--name", "alone"), ("--name", "chosen", "--parent", "portfolio", "--role", "epic_coordinator"),
        )
    ]
    assert {b["name"]: b["role"] for b in started} == {
        "portfolio": "portfolio-coordinator", "app": "project-coordinator", "epic": "epic-coordinator",
        "sub": "epic-coordinator", "early": "project-coordinator", "alone": "portfolio-coordinator",
        "chosen": "epic-coordinator",
    }
    # The role belongs to the baton: its successors on other hosts keep it.
    moved = world.ok(world.lib, "handoff", "--name", "epic", "--to", "agy")
    assert moved["baton"]["role"] == "epic-coordinator"
    nodes = {n["node_id"]: n["role"] for n in world.ok(world.lib, "org")["nodes"]}
    assert nodes["baton:epic"] == "epic-coordinator" and nodes["baton:app"] == "project-coordinator"


@pytest.mark.parametrize("role", ["workstream-coordinator", "workstream_coordinator", "leaf-worker", "reviewer", "boss"])
def test_a_baton_refuses_any_role_that_is_not_a_coordinators(world: World, default_root: Path, role: str) -> None:
    assert "--role: invalid role" in world.fail(world.app, "coord", "--host", "codex", "--no-attach", "--role", role)
    assert not default_root.exists()


def test_a_conflicting_role_needs_force_new(world: World) -> None:
    first = world.start(world.app, "--name", "billing", "--role", "project-coordinator")
    name = ("--name", "billing", "--no-attach")
    assert "its role is project-coordinator: omit --role" in world.fail(
        world.lib, "coord", *name, "--role", "epic-coordinator"
    )
    same = world.ok(world.lib, "coord", *name, "--role", "project-coordinator")
    assert (same["action"], same["baton"]) == ("reattach", first["baton"])
    forced = world.start(world.app, "--name", "billing", "--role", "epic-coordinator", "--force-new")
    assert (forced["baton"]["generation"], forced["baton"]["role"]) == (2, "epic-coordinator")


def test_a_coordinator_started_from_a_delegated_session_inherits_none_of_it(world: World) -> None:
    baton = world.start(world.app, "--name", "billing")["baton"]
    state_root = world.app.parent / "state"
    delegated = {
        "PORTULA_ROLE": "leaf-worker", "PORTULA_LABEL": "Ticket", "PORTULA_PARENT_NODE": "epic:1",
        "PORTULA_WORKSTREAM": "x", "PORTULA_BATON_WORKSTREAM": "x", "CODEX_THREAD_ID": "w-1", "KEEP": "1",
    }
    child = coord.build_child_env(baton, state_root=state_root, base_env=delegated)
    assert child == {
        "KEEP": "1", "PORTULA_COORD_MANAGED": "1", "PORTULA_BATON_NAME": "billing",
        "PORTULA_BATON_ROLE": "portfolio-coordinator", "PORTULA_BATON_GENERATION": "1",
        "PORTULA_ROLE": "portfolio-coordinator", "PORTULA_STATE_DIR": str(state_root), "PORTULA_HOST": "codex",
    }


COMMANDS = {
    "coord": ["coord", "--host", "codex", "--no-attach"],
    "attach": ["attach"],
    "check": ["handoff", "--check"],
    "to": ["handoff", "--to", "agy"],
    "auto": ["handoff", "--auto"],
    "release": ["handoff", "--release"],
}


def test_a_released_name_is_free_for_another_repository(world: World) -> None:
    world.start(world.twin)
    world.ok(world.twin, "handoff", "--release")
    started = world.start(world.app)
    assert (started["baton"]["generation"], started["baton"]["start_dir"]) == (2, str(world.app))


@requires_posix_tmux
def test_a_coordinator_that_omits_the_name_means_its_own_baton(world: World, tmp_path: Path) -> None:
    world.start(world.lib, "--name", "lib")
    billing = world.start(world.app, "--name", "billing")
    # It may have moved into another repository, or out of all of them.
    for cwd in (world.lib, world.outside):
        assert world.ok(cwd, "attach", env=billing["attach_plan"]["env"])["name"] == "billing"
    ((code, _, err),) = Pane(tmp_path).run(
        billing["attach_plan"]["env"], Pane.portula("handoff", "--release"), cwd=world.lib
    )
    assert code == 0, err
    assert {n: b["status"] for n, b in world.batons().items()} == {
        "billing": "released", "lib": "pending_launch"
    }


@requires_posix_tmux
def test_names_are_exact_and_get_separate_sessions(world: World) -> None:
    names = ["billing", "Billing", "a.b", "a_b", "a:b", "é", "x;", "#{pid}", "n" * 128]
    sessions = {world.start(world.app, "--name", n)["tmux"]["session"] for n in names}
    assert len(sessions) == len(names)
    assert set(world.batons()) == set(names)


@pytest.mark.parametrize("bad", ["", " ", "a b", "a\tb", "a\nb", "n" * 129])
def test_invalid_names_are_refused(world: World, bad: str) -> None:
    assert "baton" in world.fail(world.app, "coord", "--host", "codex", "--name", bad)


def test_a_repository_git_cannot_read_is_not_mistaken_for_no_repository(
    world: World, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    bin_dir = tmp_path / "broken-git"
    write_executable(bin_dir / "git", "import sys\nsys.exit('fatal: detected dubious ownership')\n")
    env = {"PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}"}
    if sys.platform == "win32":
        # CreateProcess finds bare git.exe using the parent's PATH.
        monkeypatch.setenv("PATH", env["PATH"])
    assert "dubious ownership" in world.fail(world.app, "coord", "--host", "codex", env=env)
    assert world.ok(world.app, "status", env=env)["coordinator_batons"] == []


# --- baton state x start folder ---------------------------------------------------------------


@pytest.mark.parametrize("status", ["none", "released"])
@pytest.mark.parametrize("command", ["attach", "check", "to", "release"])
def test_commands_need_an_open_baton(world: World, status: str, command: str) -> None:
    if status == "released":
        world.start(world.app)
        world.ok(world.app, "handoff", "--release")
    # An open baton of another baton is not used in its place.
    world.start(world.lib, "--name", "other")
    before = world.batons()
    err = world.fail(world.app, *COMMANDS[command])
    assert "no active" in err and "'portfolio'" in err
    assert world.batons() == before


@pytest.mark.parametrize("status", ["pending_launch", "active"])
@pytest.mark.parametrize("gone", ["deleted", "removed-worktree", "replaced-by-symlink"])
@requires_posix_tmux
def test_a_missing_start_folder_is_reported_and_nothing_starts_elsewhere(
    world: World, tmp_path: Path, fake_tmux_bin: Path, status: str, gone: str  # noqa: F811
) -> None:
    folder = world.worktree if gone == "removed-worktree" else tmp_path / "start"
    folder.mkdir(exist_ok=True)
    name = ("--name", "billing")
    started = world.start(folder, *name, "--prompt", "Keep me")
    store = BatonStore(load_config(start_dir=world.app).roots)
    if status == "active":
        store.activate_baton(name="billing", expected_generation=1, clear_pending_prompt=False)
    if gone == "removed-worktree":
        subprocess.run(["git", "-C", str(world.app), "worktree", "remove", str(folder)], check=True)
    else:
        folder.rmdir()
    if gone == "replaced-by-symlink":
        folder.symlink_to(world.lib)
    before = world.batons()["billing"]
    sessions = len(pane_folders(fake_tmux_bin))

    for argv in (["coord", "--no-attach"], ["attach"], ["handoff", "--to", "agy"], ["_coord-run"]):
        err = world.fail(world.app, *argv, *name)
        assert f"the start folder of baton 'billing' no longer exists or cannot be entered: {folder}" in err
        assert "--force-new" in err
    # Neither the baton nor its prompt was consumed, and no session was started.
    assert world.batons()["billing"] == before
    assert len(pane_folders(fake_tmux_bin)) == sessions

    check = world.ok(world.app, "handoff", "--check", *name, env=quota_env(tmp_path))
    assert check["recommended_target"] == "agy"
    # A new baton adopts the folder it is started from; releasing always works.
    moved = world.start(world.lib, *name, "--force-new")
    assert moved["baton"]["start_dir"] == str(world.lib)
    assert pane_folders(fake_tmux_bin)[-1] == str(world.lib)
    assert started["baton"]["start_dir"] == str(folder)
    world.ok(world.outside, "handoff", "--release", *name)


def test_batons_do_not_touch_each_other(world: World) -> None:
    for folder, name in ((world.app, "a"), (world.app, "b"), (world.lib, "c")):
        world.start(folder, "--name", name)
    before = world.batons()
    world.ok(world.lib, "handoff", "--to", "agy", "--name", "a")
    after = world.batons()
    assert after.pop("a")["generation"] == 2
    before.pop("a")
    assert after == before


@pytest.mark.skipif(os.name == "nt", reason="launches concurrent POSIX tmux fixture sessions")
def test_concurrent_coord_calls_from_two_repositories_start_one_coordinator(
    world: World, fake_tmux_bin: Path  # noqa: F811
) -> None:
    write_executable(fake_tmux_bin / "tmux", LIVE_TMUX)
    argv = [sys.executable, "-m", "portula", "coord", "--name", "billing", "--host", "codex",
            "--no-attach", "--json"]
    folders = (world.app, world.lib, world.twin, world.outside)
    procs = [
        subprocess.Popen(
            argv, cwd=folder, env={**os.environ, "PYTHONPATH": str(SRC), "PWD": str(folder)},
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        for folder in folders
    ]
    results = [(*p.communicate(timeout=60), p.returncode) for p in procs]
    assert [code for _, _, code in results] == [0] * 4, results
    replies = [json.loads(out) for out, _, _ in results]
    actions = [reply["action"] for reply in replies]
    assert sorted(actions) == ["created"] + ["reattach"] * 3
    start_dir = str(folders[actions.index("created")])
    assert pane_folders(fake_tmux_bin) == [start_dir]
    baton = world.batons()["billing"]
    assert (baton["generation"], baton["start_dir"]) == (1, start_dir)
    for reply in replies:
        assert reply["baton"] == baton
        assert reply["tmux"]["started"] is (reply["action"] == "created")


@pytest.mark.parametrize(
    ("column", "value"),
    [("generation", "junk"), ("generation", 0), ("host", "vim"), ("status", "odd"), ("start_dir", "rel"), ("role", "leaf-worker"),
     ("name", b"\xff\xfe")],
)
def test_a_damaged_baton_does_not_block_the_others(
    world: World, default_root: Path, column: str, value: object
) -> None:
    world.start(world.app, "--name", "bad")
    good = world.start(world.lib, "--name", "good")
    with contextlib.closing(sqlite3.connect(default_root / "portula.sqlite3")) as conn:
        conn.execute("PRAGMA ignore_check_constraints = ON")
        if isinstance(value, bytes):  # undecodable text, in a row that is damaged as well
            conn.execute(
                "UPDATE coordinator_baton SET name = CAST(? AS TEXT), host = 'vim' "
                "WHERE name = 'bad'", (value,),
            )
        else:
            conn.execute(f"UPDATE coordinator_baton SET {column} = ? WHERE name = 'bad'", (value,))
        conn.commit()

    status = world.ok(world.outside, "status")
    assert status["coordinator_batons"] == [good["baton"]]
    assert len(status["damaged_batons"]) == 1
    code, out, _ = run_cli(["status"], cwd=world.outside)
    assert code == 0 and "damaged_batons (1):" in out
    if not isinstance(value, bytes):
        assert "the record of baton 'bad' is damaged" in world.fail(
            world.app, "attach", "--name", "bad"
        )
    assert world.ok(world.app, "handoff", "--to", "agy", "--name", "good")["handed_off"] is True
    world.start(world.app, "--name", "third")


@pytest.mark.parametrize(
    ("column", "value", "generation"),
    [("generation", "junk", 3), ("generation", 0, 3), ("generation", -5, 3), ("host", "vim", 3),
     ("status", "odd", 3), ("start_dir", "rel", 3), ("role", "reviewer", 3), ("parent_name", "portfolio", 3)],
)
@pytest.mark.parametrize("named", [True, False], ids=["named", "default-name"])
@requires_posix_tmux
def test_force_new_replaces_a_damaged_baton_and_only_that_one(
    world: World, default_root: Path, fake_tmux_bin: Path, column: str, value: object,  # noqa: F811
    generation: int, named: bool,
) -> None:
    write_executable(fake_tmux_bin / "tmux", LIVE_TMUX)
    name = ("--name", "portfolio") if named else ()
    world.start(world.app)
    world.ok(world.app, "handoff", "--to", "agy")
    good = world.start(world.lib, "--name", "good")
    with contextlib.closing(sqlite3.connect(default_root / "portula.sqlite3")) as conn:
        conn.execute("PRAGMA ignore_check_constraints = ON")
        conn.execute(f"UPDATE coordinator_baton SET {column} = ? WHERE name = 'portfolio'", (value,))
        conn.commit()

    # Every other command refuses, changes nothing, and says what to do.
    for command in COMMANDS.values():
        err = world.fail(world.app, *command, *name)
        assert "run" in err and "`portula coord --name portfolio --force-new`" in err
    started = world.start(world.app, *name, "--force-new")
    # Later than every generation in the log, so a coordinator that is still open cannot act on it.
    assert (started["baton"]["generation"], started["baton"]["host"]) == (generation, "codex")
    assert started["baton"]["start_dir"] == str(world.app)
    assert json.loads((fake_tmux_bin / "sessions.json").read_text()).keys() == {"portula-portfolio", "portula-good"}
    status = world.ok(world.outside, "status")
    assert status["damaged_batons"] == []
    assert {b["name"]: b for b in status["coordinator_batons"]}["good"] == good["baton"]
    world.ok(world.app, "handoff", "--release", *name)


@pytest.mark.skipif(sys.platform == "win32", reason="holds the POSIX tmux start lock with flock")
def test_a_baton_busy_starting_does_not_block_the_others(world: World, default_root: Path) -> None:
    from test_coord_tmux import hold_session_start_lock

    world.start(world.app, "--name", "busy")
    with hold_session_start_lock(default_root, "busy"):
        with ThreadPoolExecutor(1) as pool:
            started = pool.submit(world.start, world.lib, "--name", "free").result(timeout=10)
        assert started["action"] == "created"
        assert world.ok(world.lib, "handoff", "--release", "--name", "free")["released"] is True


# --- what 0.1.0 left in the repository --------------------------------------------------------

V1_BATON_SQL = """
CREATE TABLE coordinator_baton (
    workstream TEXT PRIMARY KEY DEFAULT 'default', generation INTEGER NOT NULL DEFAULT 1,
    host TEXT NOT NULL, session_id TEXT, launch_mode TEXT NOT NULL DEFAULT 'tmux', status TEXT NOT NULL,
    pending_prompt TEXT, reason TEXT, previous_host TEXT, previous_session_id TEXT, last_handoff_at TEXT,
    created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
CREATE TABLE sessions (
    host TEXT NOT NULL, session_id TEXT NOT NULL, role TEXT NOT NULL, status TEXT NOT NULL,
    created_at TEXT NOT NULL, updated_at TEXT NOT NULL, baton_released_at TEXT,
    PRIMARY KEY (host, session_id));
CREATE TABLE coordinator_handoffs (
    handoff_id INTEGER PRIMARY KEY AUTOINCREMENT, workstream TEXT NOT NULL, generation INTEGER NOT NULL,
    from_host TEXT, from_session_id TEXT, to_host TEXT NOT NULL, to_session_id TEXT, trigger TEXT NOT NULL,
    reason TEXT, created_at TEXT NOT NULL);
"""


def make_v1_store(path: Path, status: str | None) -> Path:
    """Write a store as 0.1.0 did, with the group-writable mode a 002 umask gave it."""
    path.mkdir()
    path.chmod(0o775)
    (path / "store.json").write_text(json.dumps({"format": "portula-store-v1", "project": "a" * 32}))
    (path / "store.lock").touch(0o600)
    conn = sqlite3.connect(path / "portula.sqlite3")
    conn.execute("PRAGMA journal_mode = WAL")
    conn.executescript(V1_BATON_SQL)
    if status is not None:
        conn.execute(
            "INSERT INTO coordinator_baton (workstream, host, status, created_at, updated_at) "
            "VALUES ('default', 'codex', ?, '2026-12-18T00:00:00Z', '2026-12-18T00:00:00Z')",
            (status,),
        )
    conn.commit()
    conn.close()
    return path


OLD_STORE_COMMANDS = {
    "status": ["status"],
    "coord": ["coord", "--host", "codex", "--no-attach"],
    "attach": ["attach", "--print-command"],
    "handoff": ["handoff", "--release"],
}


@pytest.mark.parametrize("command", OLD_STORE_COMMANDS)
@pytest.mark.parametrize("where", ["repository", "linked-worktree", "outside"])
def test_an_active_0_1_0_baton_is_reported_with_the_command_that_releases_it(
    world: World, command: str, where: str
) -> None:
    cwd = {"repository": world.app, "linked-worktree": world.worktree, "outside": world.outside}[where]
    old = make_v1_store(world.outside / ".portula" if where == "outside" else world.app / ".git/portula", "active")
    argv = OLD_STORE_COMMANDS[command]
    _, _, err = run_cli([*argv] if command == "status" else [*argv, "--name", "w"], cwd=cwd)
    release = ["handoff", "--release", "--name", "default", "--state-dir", str(old)]
    command_text = shlex.join(["portula", *release])
    assert f"Release it with: {command_text}\n" in err

    # The named command works from anywhere, keeps the old store, and ends the notice.
    assert world.ok(world.lib, *release)["baton"]["status"] == "released"
    assert json.loads((old / "store.json").read_text())["format"] == "portula-store-v1"
    code, out, err = run_cli(["status", "--json"], cwd=cwd)
    assert (code, err, json.loads(out)["notices"]) == (0, "", [])
    # Nothing was imported.
    assert "default" not in world.batons()


@pytest.mark.parametrize("old", ["absent", "no-baton", "released"])
def test_a_0_1_0_store_without_an_open_baton_is_silent(world: World, old: str) -> None:
    if old != "absent":
        make_v1_store(world.app / ".git/portula", "released" if old == "released" else None)
    code, _, err = run_cli(["coord", "--host", "codex", "--no-attach"], cwd=world.app)
    assert (code, err) == (0, "")


@pytest.mark.parametrize("damage", ["store.json", "database", "locked", "symlink"])
def test_an_unreadable_0_1_0_store_is_reported_and_blocks_nothing(
    world: World, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, damage: str
) -> None:
    old = make_v1_store(world.app / ".git/portula", "active")
    fd = None
    if damage == "store.json":
        (old / "store.json").write_text("{")
    elif damage == "database":
        (old / "portula.sqlite3").write_bytes(b"not a database" * 100)
    elif damage == "symlink":
        old.rename(tmp_path / "moved")
        old.symlink_to(tmp_path / "moved")
    else:
        if sys.platform == "win32":
            pytest.skip("holds the legacy POSIX store lock with flock")
        monkeypatch.setattr(coord, "OLD_STORE_LOCK_TIMEOUT", 0.2)
        fd = os.open(old / "store.lock", os.O_CREAT | os.O_RDWR, 0o600)
        fcntl.flock(fd, fcntl.LOCK_EX)
    try:
        code, _, err = run_cli(["coord", "--host", "codex", "--no-attach"], cwd=world.app)
    finally:
        if fd is not None:
            os.close(fd)
    assert code == 0, err
    assert f"cannot read the state that portula 0.1.0 left in {old}" in err


def files_of(folder: Path) -> dict[str, tuple[object, ...]]:
    """Return everything a reader could have changed in *folder*, and the folder's own times."""
    found: dict[str, tuple[object, ...]] = {}
    for path in (folder, *sorted(folder.rglob("*"))):
        info = path.lstat()
        content = path.read_bytes() if path.is_file() else b""
        found[str(path.relative_to(folder))] = (
            info.st_ino, oct(info.st_mode), info.st_mtime_ns, info.st_ctime_ns, content
        )
    return found


# Opens the store as a running 0.1.0 does and records a baton that stays in the write-ahead log.
_V1_WRITER = """
import os, sqlite3, sys
conn = sqlite3.connect(sys.argv[1], isolation_level=None)
conn.execute("PRAGMA wal_autocheckpoint = 0")
conn.execute("INSERT INTO coordinator_baton (workstream, host, status, created_at, updated_at) "
             "VALUES ('default', 'codex', 'active', '2026-12-18T00:00:00Z', '2026-12-18T00:00:00Z')")
print("ready", flush=True)
sys.stdin.read()
os._exit(0)  # like a crash: no checkpoint
"""

EVERY_COMMAND = {
    **OLD_STORE_COMMANDS,
    "check": ["handoff", "--check"], "to": ["handoff", "--to", "agy"], "auto": ["handoff", "--auto"],
    "config": ["config", "show"], "hook": ["hook", "session-start", "--host", "codex"],
}


@pytest.mark.parametrize("command", EVERY_COMMAND)
@pytest.mark.parametrize("writer", ["none", "open", "crashed"])
@requires_posix_tmux
def test_no_command_changes_anything_in_a_0_1_0_store(world: World, command: str, writer: str) -> None:
    old = make_v1_store(world.app / ".git/portula", "active" if writer == "none" else None)
    argv = EVERY_COMMAND[command]
    if command not in ("status", "config", "hook"):
        argv = [*argv, "--name", "w"]
    world.start(world.lib, "--name", "w")
    with contextlib.ExitStack() as stack:
        if writer != "none":
            proc = stack.enter_context(
                subprocess.Popen(
                    [sys.executable, "-c", _V1_WRITER, str(old / "portula.sqlite3")],
                    stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
                )
            )
            stack.callback(proc.kill)
            assert proc.stdout.readline() == "ready\n"
            if writer == "crashed":
                proc.communicate("")
            assert (old / "portula.sqlite3-wal").stat().st_size > 0
        before = files_of(old)
        _, _, err = run_cli(argv, cwd=world.app, stdin_text='{"session_id": "s"}')
        assert files_of(old) == before
    # The baton is found even when only the write-ahead log has it.
    if command not in ("config", "hook"):
        assert f"Release it with: portula handoff --release --name default --state-dir {shlex.quote(str(old))}" in err


@pytest.mark.parametrize("leftover", ["empty", "lock-only", "unreadable"])
def test_a_folder_without_a_0_1_0_store_is_not_one(world: World, leftover: str) -> None:
    if sys.platform == "win32" and leftover == "unreadable":
        pytest.skip("chmod(0) denies directory access with POSIX permissions")
    folder = world.app / ".git/portula"
    folder.mkdir()
    folder.chmod(0o775)
    if leftover == "lock-only":
        (folder / "store.lock").touch()
    elif leftover == "unreadable":
        folder.chmod(0)
    try:
        code, _, err = run_cli(["status"], cwd=world.app)
    finally:
        folder.chmod(0o775)
    assert code == 0
    # What cannot be looked into may still hold a baton.
    assert err == "" if leftover != "unreadable" else "cannot read the state" in err


def test_a_0_1_0_store_in_the_ignored_configuration_is_found(world: World) -> None:
    old = make_v1_store(world.app / "state", "active")
    (world.app / "portula.toml").write_text('state_dir = "state"\n')
    code, _, err = run_cli(["status"], cwd=world.app)
    assert code == 0
    assert f"--state-dir {shlex.quote(str(old))}" in err


@requires_posix_tmux
def test_a_0_1_0_store_kept_with_state_dir_still_works_but_has_no_start_folder(world: World) -> None:
    old = str(make_v1_store(world.app / ".git/portula", "active"))
    name = ("--name", "default", "--state-dir", old)
    assert "has no recorded start folder" in world.fail(world.app, "attach", *name)
    assert world.ok(world.app, "handoff", "--to", "agy", *name)["baton"]["start_dir"] is None
    started = world.ok(world.lib, "coord", "--host", "codex", "--no-attach", "--force-new", *name)
    assert (started["baton"]["generation"], started["baton"]["start_dir"]) == (3, str(world.lib))


# --- state directory --------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("case", "expected"),
    [
        ("default", "home"), ("xdg", "xdg"), ("xdg-empty", "home"), ("xdg-relative", "home"),
        ("config", "config"), ("env", "env"), ("flag", "flag"), ("env-relative", "relative"),
        ("flag-tilde", "tilde"),
    ],
)
@requires_posix_tmux
def test_where_the_state_directory_is(world: World, tmp_path: Path, case: str, expected: str) -> None:
    home = Path(os.environ["HOME"])
    env = {"XDG_STATE_HOME": ""}
    argv: list[str] = []
    if case.startswith("xdg"):
        env["XDG_STATE_HOME"] = {"xdg": str(tmp_path / "xdg"), "xdg-empty": "", "xdg-relative": "rel"}[case]
    # Each source is added on top of the ones it overrides.
    if case in ("config", "env", "flag", "env-relative", "flag-tilde"):
        user_config().write_text(f'state_dir = "{tmp_path / "config"}"\n')
    if case in ("env", "flag", "env-relative", "flag-tilde"):
        env["PORTULA_STATE_DIR"] = "here" if case == "env-relative" else str(tmp_path / "env")
    if case.startswith("flag"):
        argv = ["--state-dir", "~/tilde" if case == "flag-tilde" else str(tmp_path / "flag")]
    paths = {
        "home": home / ".local/state/portula", "xdg": tmp_path / "xdg/portula", "config": tmp_path / "config",
        "env": tmp_path / "env", "flag": tmp_path / "flag", "relative": world.app / "here",
        "tilde": home / "tilde",
    }
    started = world.ok(world.app, "coord", "--host", "codex", "--no-attach", *argv, env=env)
    assert started["attach_plan"]["env"]["PORTULA_STATE_DIR"] == str(paths[expected])
    # The baton is there and in no other place, neither an overridden one nor the repository.
    assert [p.parent for p in tmp_path.rglob("portula.sqlite3")] == [paths[expected]]


@pytest.mark.parametrize("env", [{}, {"HOME": ""}, {"HOME": "relative"}])
@pytest.mark.skipif(sys.platform == "win32", reason="checks POSIX HOME and XDG defaults")
def test_without_home_the_default_is_refused(env: dict[str, str]) -> None:
    # Never fall back to the account's home folder, which the caller did not name.
    for resolve in (
        lambda: state.user_directory(env, "XDG_STATE_HOME", ".local/state"),
        lambda: state.expand_home("~/state", env),
    ):
        with pytest.raises(state.PortulaError, match="HOME is not set"):
            resolve()
    assert state.user_directory({**env, "XDG_STATE_HOME": "/x"}, "XDG_STATE_HOME", "") == Path("/x/portula")


@pytest.mark.skipif(sys.platform == "win32", reason="checks POSIX umask and state file modes")
@pytest.mark.parametrize("umask", [0o000, 0o002, 0o077])
def test_the_store_is_created_private(world: World, default_root: Path, umask: int) -> None:
    old = os.umask(umask)
    try:
        world.start(world.app)
        world.ok(world.app, "handoff", "--to", "agy")
    finally:
        os.umask(old)
    for folder in (default_root, default_root.parent, default_root.parent.parent):
        assert stat.S_IMODE(folder.stat().st_mode) == 0o700
    files = [p for p in default_root.rglob("*")]
    assert {"portula.sqlite3", "store.json", "store.lock", "tmux.conf"} <= {p.name for p in files}
    assert {p.name: oct(stat.S_IMODE(p.stat().st_mode)) for p in files if stat.S_IMODE(p.stat().st_mode) != 0o600} == {}


@pytest.mark.parametrize(
    ("case", "message"),
    [
        ("symlink", "refusing symlink"), ("symlinked-parent", "refusing symlink"),
        ("dangling", "refusing symlink"), ("foreign-owner", "belongs to another user"),
        ("group-writable", "chmod 700"), ("world-writable", "chmod 700"),
        ("v1-group-writable", "chmod 700"), ("unrelated", "refusing unrelated existing directory"),
        ("unclaimed", "refusing unclaimed store"), ("file", "expected a directory"),
        ("bad-identity", "invalid store identity"),
    ],
)
def test_an_unsafe_state_directory_is_refused(
    world: World, tmp_path: Path, default_root: Path, monkeypatch: pytest.MonkeyPatch, case: str, message: str
) -> None:
    if sys.platform == "win32" and (case == "foreign-owner" or case.endswith("-writable")):
        pytest.skip("simulates POSIX mode bits and effective user IDs")
    default_root.parent.mkdir(parents=True)
    target = tmp_path / "target"
    if case == "symlinked-parent":
        target.mkdir()
        default_root.parent.rmdir()
        default_root.parent.symlink_to(target)
    elif case in ("symlink", "dangling"):
        if case == "symlink":
            target.mkdir()
        default_root.symlink_to(target)
    elif case == "file":
        default_root.write_text("x")
    elif case == "v1-group-writable":  # allowed only for a store named explicitly
        make_v1_store(default_root, None)
    else:
        default_root.mkdir(mode=0o777 if sys.platform == "win32" else 0o700)
        if case == "foreign-owner":
            owner = os.geteuid()
            monkeypatch.setattr(state.os, "geteuid", lambda: owner + 1)
        elif case.endswith("-writable"):
            default_root.chmod(0o770 if case.startswith("group") else 0o702)
        elif case == "unrelated":
            (default_root / "notes.txt").write_text("mine")
        elif case == "unclaimed":
            (default_root / "portula.sqlite3").touch()
        elif case == "bad-identity":
            (default_root / "store.json").write_text('{"format": "other"}')
    before = sorted(p.name for p in tmp_path.rglob("*"))
    for argv in (["status"], ["coord", "--name", "w", "--host", "codex", "--no-attach"]):
        assert message in world.fail(world.app, *argv)
    assert sorted(p.name for p in tmp_path.rglob("*")) == before


@pytest.mark.parametrize("how", ["default", "flag"])
def test_a_symlinked_state_folder_is_refused_with_a_way_out(world: World, tmp_path: Path, how: str) -> None:
    real = tmp_path / "disk"
    real.mkdir()
    link = Path(os.environ["XDG_STATE_HOME"]) if how == "default" else tmp_path / "link"
    link.parent.mkdir(parents=True, exist_ok=True)
    link.symlink_to(real)
    argv = [] if how == "default" else ["--state-dir", str(link / "portula")]
    err = world.fail(world.app, "status", *argv)
    refusal = "refusing symlink or reparse point" if sys.platform == "win32" else "refusing symlink"
    assert f"{refusal} at {link}" in err
    assert "--state-dir PATH or PORTULA_STATE_DIR" in err
    assert f"(this one is really {real / 'portula'})" in err
    assert world.ok(world.app, "status", "--state-dir", str(real / "portula"))["coordinator_batons"] == []


@pytest.mark.skipif(sys.platform == "win32", reason="uses POSIX file modes to deny writes")
@pytest.mark.skipif(getattr(os, "geteuid", lambda: -1)() == 0, reason="root can write anywhere")
@pytest.mark.parametrize("state_of_it", ["empty", "locked-once", "used"])
def test_a_state_directory_that_cannot_be_written_is_a_clear_error(
    world: World, default_root: Path, state_of_it: str
) -> None:
    if state_of_it == "used":
        world.start(world.app)
    else:
        default_root.mkdir(parents=True, mode=0o700)
        if state_of_it == "locked-once":  # a first command got no further than its lock
            (default_root / "store.lock").touch(0o600)
    default_root.chmod(0o500)
    try:
        errors = [world.fail(world.app, "coord", "--name", "w", "--host", "codex", "--no-attach")]
        if state_of_it == "used":  # an open baton, whose session has to be started again
            errors += [world.fail(world.app, "coord", "--no-attach"), world.fail(world.app, "attach")]
    finally:
        default_root.chmod(0o700)
    for err in errors:
        assert err.startswith("portula: ") and err.count("\n") == 1
        assert str(default_root) in err


@requires_posix_tmux
def test_the_quota_command_runs_in_the_start_folder_wherever_the_caller_is(
    world: World, tmp_path: Path
) -> None:
    env = quota_env(tmp_path)
    seen = tmp_path / "seen"
    stub = tmp_path / "quota-bin" / "agr"
    stub.write_text(
        stub.read_text().replace("import json, sys", f"import json, os, sys\nopen({str(seen)!r}, 'a').write(os.getcwd() + '\\n')")
    )
    start = tmp_path / "start"
    start.mkdir()
    name = ("--name", "billing")
    world.start(start, *name)
    world.ok(world.lib, "handoff", "--check", *name, env=env)
    world.ok(world.lib, "handoff", "--auto", *name, env=env)
    start.rmdir()
    world.ok(world.lib, "handoff", "--check", *name, env=env)
    assert seen.read_text().splitlines() == [str(start), str(start), str(world.lib)]


def test_commands_that_start_nothing_create_nothing(world: World, tmp_path: Path, default_root: Path) -> None:
    before = sorted(tmp_path.rglob("*"))
    assert world.batons() == {}
    for folder in (world.app, world.worktree, world.outside):
        for argv in (["status"], ["config", "show"], ["attach", "--name", "w"],
                     ["handoff", "--check", "--name", "w"], ["hook", "session-start"]):
            code, _, err = run_cli(argv, cwd=folder, stdin_text='{"session_id": "s"}')
            if argv[0] == "attach":
                assert code == 1 and "no active or pending coordinator baton" in err
    assert sorted(tmp_path.rglob("*")) == before
    assert not default_root.parent.exists()


@pytest.mark.skipif(sys.platform == "win32", reason="starts multiple clients of the POSIX tmux fixture")
def test_processes_that_create_the_store_at_once_share_it(world: World) -> None:
    script = "import sys; from portula.cli import main; sys.exit(main())"
    procs = [
        subprocess.Popen(
            [sys.executable, "-c", script, "coord", "--name", f"w{i}", "--host", "codex", "--no-attach"],
            cwd=world.app, env={**os.environ, "PYTHONPATH": str(SRC), "PWD": str(world.app)},
            stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True,
        )
        for i in range(6)
    ]
    assert [(p.communicate(timeout=60)[1], p.returncode) for p in procs] == [("", 0)] * 6
    assert set(world.batons()) == {f"w{i}" for i in range(6)}


def test_a_symlinked_user_configuration_is_refused(world: World, tmp_path: Path) -> None:
    real = tmp_path / "real.toml"
    real.write_text("")
    user_config().symlink_to(real)
    assert "config: refusing symlink" in world.fail(world.app, "status")


# --- the isolation guard ----------------------------------------------------------------------


@pytest.mark.parametrize("name", [".codex", ".claude", ".gemini", ".config", ".local/state", ".local/share"])
def test_the_guard_rejects_the_real_home(tmp_path: Path, name: str) -> None:
    for home in conftest._REAL_HOMES:
        target = home / name / "x"
        assert conftest.real_path_violation("open", (str(target), "w", os.O_WRONLY | os.O_CREAT))
        assert conftest.real_path_violation("os.mkdir", (str(target), 0o700, -1))
        assert conftest.real_path_violation("sqlite3.connect", (target.as_uri() + "?mode=ro",))
        assert conftest.subprocess_violation(["true"], {"HOME": str(home)}, tmp_path)
    assert conftest.real_path_violation("open", (str(tmp_path / "x"), "w", os.O_WRONLY)) is None
    assert conftest.subprocess_violation(["true"], {}, tmp_path)


def test_the_guard_allows_only_pytests_own_folder_under_the_real_home(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A job runner may keep its temporary files in the real state folder."""
    state = tmp_path / "real/.local/state"
    own = state / "job/pytest-0"
    own.mkdir(parents=True)
    (own / "out").symlink_to(state)

    def write(path: Path) -> str | None:
        return conftest.real_path_violation("open", (str(path), "w", os.O_WRONLY | os.O_CREAT))

    def run(state_home: Path) -> str | None:
        env = {"HOME": str(own), "XDG_STATE_HOME": str(state_home)}
        return conftest.subprocess_violation(["true"], env, own)

    with monkeypatch.context() as patch:
        patch.setattr(conftest, "_FORBIDDEN", (state,))
        patch.setattr(conftest, "_active_tmp", own)
        assert write(own / "x") is None
        assert run(own / "state") is None
        for outside in ("portula", "job/pytest-1", "job/pytest-0/../../portula", "job/pytest-0/out/portula"):
            assert write(state / outside), outside
            assert run(state / outside), outside


def test_the_guard_rejects_a_real_host(tmp_path: Path) -> None:
    write_executable(tmp_path / "real" / "claude", "")
    write_executable(tmp_path / "test" / "claude", "")
    env = {"HOME": str(tmp_path), "PATH": str(tmp_path / "real")}
    assert conftest.subprocess_violation(["claude"], env, tmp_path / "test")
    env["PATH"] = str(tmp_path / "test")
    assert conftest.subprocess_violation(["claude"], env, tmp_path / "test") is None
    assert shutil.which("claude", path=env["PATH"])
