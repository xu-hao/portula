"""The state matrix of workstreams that are shared by every folder of one user.

Rows: where a command runs, which workstream it names, what state the baton and its start folder
are in, what 0.1.0 left behind, and where the state directory is. tmux and the hosts are stubs;
``test_coord_tmux.py`` runs the same flows on a real isolated server.
"""

from concurrent.futures import ThreadPoolExecutor
import contextlib
import fcntl
import json
import os
from pathlib import Path
import shutil
import sqlite3
import stat
import subprocess
import sys

import pytest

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
    run_cli,
    tmux_calls,
    user_config,
    write_executable,
    write_quota_stub,
)
from test_coord_tmux import hold_session_start_lock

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
        return {b["workstream"]: b for b in status["coordinator_batons"]}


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
def test_a_named_workstream_is_the_same_from_every_folder(
    world: World, tmp_path: Path, fake_tmux_bin: Path, folder: str  # noqa: F811
) -> None:
    cwd = world.folders[folder]
    quota = quota_env(tmp_path)
    started = world.start(world.app, "--workstream", "billing", "--prompt", "Go")
    assert started["baton"]["start_dir"] == str(world.app)
    name = ("--workstream", "billing")

    again = world.ok(cwd, "coord", *name, "--no-attach")
    assert (again["action"], again["baton"]) == ("reattach", started["baton"])
    assert again["tmux"]["socket"] == started["tmux"]["socket"]
    assert again["attach_hint"] == "portula attach --workstream billing"
    assert world.ok(cwd, "attach", *name)["argv"] == started["tmux"]["attach_argv"]
    assert [b["workstream"] for b in world.ok(cwd, "status")["coordinator_batons"]] == ["billing"]

    check = world.ok(cwd, "handoff", "--check", *name, env=quota)
    assert (check["active_host"], check["recommended_target"]) == ("codex", "agy")
    moved = world.ok(cwd, "handoff", "--auto", *name, "--prompt", "Next", env=quota)
    assert (moved["baton"]["generation"], moved["baton"]["host"]) == (2, "agy")
    moved = world.ok(cwd, "handoff", "--to", "claude", *name)
    assert (moved["baton"]["generation"], moved["baton"]["host"]) == (3, "claude")
    code, _, err = run_cli(["attach", *name], cwd=cwd)
    assert code == 0, err

    # Every session, including the successors', starts where the workstream did.
    assert set(pane_folders(fake_tmux_bin)) == {str(world.app)}
    assert world.batons()["billing"]["start_dir"] == str(world.app)
    world.ok(cwd, "handoff", "--release", *name)
    assert world.batons()["billing"]["status"] == "released"


@pytest.mark.parametrize("folder", FOLDERS)
def test_hooks_find_the_coordinator_from_every_folder(world: World, tmp_path: Path, folder: str) -> None:
    cwd = world.folders[folder]
    baton = world.start(world.app, "--workstream", "billing", host="agy")
    env = baton["attach_plan"]["env"]
    for event, steps in (("session-start", 1), ("pre-invocation", 1)):
        payload = {"conversationId": "a-1", "invocationNum": 0, "cwd": str(cwd)}
        ((code, out, err),) = Pane(tmp_path).run(
            env, Pane.portula("hook", event, "--host", "agy", stdin=payload), cwd=cwd
        )
        assert (code, err) == (0, "")
        assert len(json.loads(out)["injectSteps"]) == steps
        assert "workstream=billing" in out
    assert [s["session_id"] for s in world.ok(cwd, "status")["active_sessions"]] == ["a-1"]


def test_attach_works_from_a_symlinked_folder_but_a_new_baton_is_refused_there(world: World) -> None:
    link = world.outside / "link"
    link.symlink_to(world.app)
    world.start(world.app, "--workstream", "billing")
    assert world.ok(link, "attach", "--workstream", "billing")["workstream"] == "billing"
    assert "refusing symlink" in world.fail(link, "attach")
    assert "refusing symlink" in world.fail(link, "coord", "--workstream", "new", "--host", "codex")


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


# --- workstream name --------------------------------------------------------------------------


@pytest.mark.parametrize("folder", ["start-repository", "subfolder", "linked-worktree"])
def test_an_omitted_name_is_the_repository_name_in_all_its_worktrees(world: World, folder: str) -> None:
    started = world.start(world.folders[folder])
    assert started["workstream"] == "app"
    assert started["baton"]["start_dir"] == str(world.folders[folder])
    for other in (world.app, world.worktree):
        assert world.ok(other, "attach")["baton"] == started["baton"]
    world.ok(world.app, "handoff", "--release")


COMMANDS = {
    "coord": ["coord", "--host", "codex", "--no-attach"],
    "attach": ["attach"],
    "check": ["handoff", "--check"],
    "to": ["handoff", "--to", "agy"],
    "auto": ["handoff", "--auto"],
    "release": ["handoff", "--release"],
}


@pytest.mark.parametrize("command", COMMANDS)
def test_an_omitted_name_is_refused_outside_a_repository(world: World, command: str) -> None:
    err = world.fail(world.outside, *COMMANDS[command])
    assert "not inside a Git repository; pass --workstream NAME" in err


@pytest.mark.parametrize("command", COMMANDS)
@pytest.mark.parametrize("taken_by", ["same-name", "outside"])
def test_an_omitted_name_taken_by_a_workstream_started_elsewhere_is_refused(
    world: World, command: str, taken_by: str
) -> None:
    started = world.start(world.folders[taken_by], "--workstream", "app")
    err = world.fail(world.app, *COMMANDS[command])
    assert "'app' is taken by a workstream started in " + str(world.folders[taken_by]) in err
    assert "pass --workstream NAME" in err
    assert world.batons() == {"app": started["baton"]}
    # Named explicitly, it is that workstream.
    assert world.ok(world.app, "attach", "--workstream", "app")["baton"] == started["baton"]


def test_force_new_does_not_take_an_omitted_name_from_another_repository(world: World) -> None:
    world.start(world.twin)
    assert "is taken" in world.fail(world.app, "coord", "--host", "agy", "--force-new", "--no-attach")


def test_a_released_name_is_free_for_another_repository(world: World) -> None:
    world.start(world.twin)
    world.ok(world.twin, "handoff", "--release")
    started = world.start(world.app)
    assert (started["baton"]["generation"], started["baton"]["start_dir"]) == (2, str(world.app))


def test_a_coordinator_that_omits_the_name_means_its_own_workstream(world: World, tmp_path: Path) -> None:
    world.start(world.lib)
    billing = world.start(world.app, "--workstream", "billing")
    # It may have moved into another repository, or out of all of them.
    for cwd in (world.lib, world.outside):
        assert world.ok(cwd, "attach", env=billing["attach_plan"]["env"])["workstream"] == "billing"
    ((code, _, err),) = Pane(tmp_path).run(
        billing["attach_plan"]["env"], Pane.portula("handoff", "--release"), cwd=world.lib
    )
    assert code == 0, err
    assert {n: b["status"] for n, b in world.batons().items()} == {
        "billing": "released", "lib": "pending_launch"
    }


def test_names_are_exact_and_get_separate_sessions(world: World) -> None:
    names = ["billing", "Billing", "a.b", "a_b", "a:b", "é", "x;", "#{pid}", "n" * 128]
    sessions = {world.start(world.app, "--workstream", n)["tmux"]["session"] for n in names}
    assert len(sessions) == len(names)
    assert set(world.batons()) == set(names)


@pytest.mark.parametrize("bad", ["", " ", "a b", "a\tb", "a\nb", "n" * 129])
def test_invalid_names_are_refused(world: World, bad: str) -> None:
    assert "workstream" in world.fail(world.app, "coord", "--host", "codex", "--workstream", bad)


def test_a_repository_name_that_cannot_be_a_workstream_name_asks_for_one(tmp_path: Path, world: World) -> None:
    spaced = init_git_repo(tmp_path / "my app")
    err = world.fail(spaced, "coord", "--host", "codex")
    assert "the repository name 'my app' cannot be a workstream name; pass --workstream NAME" in err
    assert world.start(spaced, "--workstream", "mine")["baton"]["start_dir"] == str(spaced)


@pytest.mark.parametrize(
    ("common", "name"),
    [("/x/app/.git", "app"), ("/x/app.git", "app"), ("/x/app/.bare", "app"), ("/x/s/.git/modules/lib", "lib")],
)
def test_repository_name_of_unusual_layouts(common: str, name: str) -> None:
    assert state.repository_name(Path(common)) == name


def test_a_repository_git_cannot_read_is_not_mistaken_for_no_repository(world: World, tmp_path: Path) -> None:
    bin_dir = tmp_path / "broken-git"
    write_executable(bin_dir / "git", "import sys\nsys.exit('fatal: detected dubious ownership')\n")
    env = {"PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}"}
    assert "dubious ownership" in world.fail(world.app, "coord", "--host", "codex", env=env)
    assert world.ok(world.app, "status", env=env)["coordinator_batons"] == []


# --- baton state x start folder ---------------------------------------------------------------


@pytest.mark.parametrize("status", ["none", "released"])
@pytest.mark.parametrize("command", ["attach", "check", "to", "release"])
def test_commands_need_an_open_baton(world: World, status: str, command: str) -> None:
    if status == "released":
        world.start(world.app)
        world.ok(world.app, "handoff", "--release")
    # An open baton of another workstream is not used in its place.
    world.start(world.lib)
    before = world.batons()
    err = world.fail(world.app, *COMMANDS[command])
    assert "no active" in err and "workstream 'app'" in err
    assert world.batons() == before


@pytest.mark.parametrize("status", ["pending_launch", "active"])
@pytest.mark.parametrize("gone", ["deleted", "removed-worktree", "replaced-by-symlink"])
def test_a_missing_start_folder_is_reported_and_nothing_starts_elsewhere(
    world: World, tmp_path: Path, fake_tmux_bin: Path, status: str, gone: str  # noqa: F811
) -> None:
    folder = world.worktree if gone == "removed-worktree" else tmp_path / "start"
    folder.mkdir(exist_ok=True)
    name = ("--workstream", "billing")
    started = world.start(folder, *name, "--prompt", "Keep me")
    store = BatonStore(load_config(start_dir=world.app).roots)
    if status == "active":
        store.activate_baton(workstream="billing", expected_generation=1, clear_pending_prompt=False)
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
        assert f"the start folder of workstream 'billing' no longer exists or cannot be entered: {folder}" in err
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


def test_workstreams_do_not_touch_each_other(world: World) -> None:
    for folder, name in ((world.app, "a"), (world.app, "b"), (world.lib, "c")):
        world.start(folder, "--workstream", name)
    before = world.batons()
    world.ok(world.lib, "handoff", "--to", "agy", "--workstream", "a")
    after = world.batons()
    assert after.pop("a")["generation"] == 2
    before.pop("a")
    assert after == before


def test_concurrent_coord_calls_from_two_repositories_start_one_coordinator(
    world: World, fake_tmux_bin: Path  # noqa: F811
) -> None:
    write_executable(fake_tmux_bin / "tmux", LIVE_TMUX)
    argv = [sys.executable, "-m", "portula", "coord", "--workstream", "billing", "--host", "codex",
            "--no-attach", "--json"]
    procs = [
        subprocess.Popen(
            argv, cwd=folder, env={**os.environ, "PYTHONPATH": str(SRC), "PWD": str(folder)},
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        for folder in (world.app, world.lib, world.twin, world.outside)
    ]
    results = [(*p.communicate(timeout=60), p.returncode) for p in procs]
    assert [code for _, _, code in results] == [0] * 4, results
    assert sorted(json.loads(out)["action"] for out, _, _ in results) == ["created"] + ["reattach"] * 3
    assert len(pane_folders(fake_tmux_bin)) == 1
    assert world.batons()["billing"]["generation"] == 1


def test_concurrent_coord_calls_in_repositories_of_the_same_name_do_not_merge(world: World) -> None:
    with ThreadPoolExecutor(2) as pool:
        results = list(
            pool.map(
                lambda f: run_cli(["coord", "--host", "codex", "--no-attach"], cwd=f), (world.app, world.twin)
            )
        )
    assert sorted(code for code, _, _ in results) == [0, 1]
    assert "is taken by a workstream started in" in "".join(err for _, _, err in results)
    assert world.batons()["app"]["generation"] == 1


@pytest.mark.parametrize(
    ("column", "value"),
    [("generation", "junk"), ("generation", 0), ("host", "vim"), ("status", "odd"), ("start_dir", "rel"),
     ("workstream", b"\xff\xfe")],
)
def test_a_damaged_workstream_does_not_block_the_others(
    world: World, default_root: Path, column: str, value: object
) -> None:
    world.start(world.app, "--workstream", "bad")
    good = world.start(world.lib, "--workstream", "good")
    with sqlite3.connect(default_root / "portula.sqlite3") as conn:
        conn.execute("PRAGMA ignore_check_constraints = ON")
        if isinstance(value, bytes):  # undecodable text, in a row that is damaged as well
            conn.execute(
                "UPDATE coordinator_baton SET workstream = CAST(? AS TEXT), host = 'vim' "
                "WHERE workstream = 'bad'", (value,),
            )
        else:
            conn.execute(f"UPDATE coordinator_baton SET {column} = ? WHERE workstream = 'bad'", (value,))
    conn.close()

    status = world.ok(world.outside, "status")
    assert status["coordinator_batons"] == [good["baton"]]
    assert len(status["damaged_workstreams"]) == 1
    code, out, _ = run_cli(["status"], cwd=world.outside)
    assert code == 0 and "damaged_workstreams (1):" in out
    if not isinstance(value, bytes):
        assert "the record of workstream 'bad' is damaged" in world.fail(
            world.app, "attach", "--workstream", "bad"
        )
    assert world.ok(world.app, "handoff", "--to", "agy", "--workstream", "good")["handed_off"] is True
    world.start(world.app, "--workstream", "third")


@pytest.mark.parametrize(
    ("column", "value", "generation"),
    [("generation", "junk", 3), ("generation", 0, 3), ("generation", -5, 3), ("host", "vim", 3),
     ("status", "odd", 3), ("start_dir", "rel", 3)],
)
@pytest.mark.parametrize("named", [True, False], ids=["named", "repository-name"])
def test_force_new_replaces_a_damaged_workstream_and_only_that_one(
    world: World, default_root: Path, fake_tmux_bin: Path, column: str, value: object,  # noqa: F811
    generation: int, named: bool,
) -> None:
    write_executable(fake_tmux_bin / "tmux", LIVE_TMUX)
    name = ("--workstream", "app") if named else ()
    world.start(world.app)
    world.ok(world.app, "handoff", "--to", "agy")
    good = world.start(world.lib, "--workstream", "good")
    with sqlite3.connect(default_root / "portula.sqlite3") as conn:
        conn.execute("PRAGMA ignore_check_constraints = ON")
        conn.execute(f"UPDATE coordinator_baton SET {column} = ? WHERE workstream = 'app'", (value,))
    conn.close()

    # Every other command refuses, changes nothing, and says what to do.
    for command in COMMANDS.values():
        err = world.fail(world.app, *command, "--workstream", "app")
        assert "run" in err and "`portula coord --workstream app --force-new`" in err
    if not named:
        # The record cannot tell whose workstream it is, so its name must be given.
        assert "--workstream app --force-new" in world.fail(world.app, "coord", "--force-new", "--host", "codex")
        return
    started = world.start(world.app, *name, "--force-new")
    # Later than every generation in the log, so a coordinator that is still open cannot act on it.
    assert (started["baton"]["generation"], started["baton"]["host"]) == (generation, "codex")
    assert started["baton"]["start_dir"] == str(world.app)
    assert json.loads((fake_tmux_bin / "sessions.json").read_text()).keys() == {"portula-app", "portula-good"}
    status = world.ok(world.outside, "status")
    assert status["damaged_workstreams"] == []
    assert {b["workstream"]: b for b in status["coordinator_batons"]}["good"] == good["baton"]
    world.ok(world.app, "handoff", "--release", *name)


def test_a_workstream_busy_starting_does_not_block_the_others(world: World, default_root: Path) -> None:
    world.start(world.app, "--workstream", "busy")
    with hold_session_start_lock(default_root, "busy"):
        with ThreadPoolExecutor(1) as pool:
            started = pool.submit(world.start, world.lib, "--workstream", "free").result(timeout=10)
        assert started["action"] == "created"
        assert world.ok(world.lib, "handoff", "--release", "--workstream", "free")["released"] is True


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
    _, _, err = run_cli([*argv] if command == "status" else [*argv, "--workstream", "w"], cwd=cwd)
    release = f"portula handoff --release --workstream default --state-dir {old}"
    assert f"Release it with: {release}\n" in err

    # The named command works from anywhere, keeps the old store, and ends the notice.
    assert world.ok(world.lib, *release.split()[1:])["baton"]["status"] == "released"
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
def test_no_command_changes_anything_in_a_0_1_0_store(world: World, command: str, writer: str) -> None:
    old = make_v1_store(world.app / ".git/portula", "active" if writer == "none" else None)
    argv = EVERY_COMMAND[command]
    if command not in ("status", "config", "hook"):
        argv = [*argv, "--workstream", "w"]
    world.start(world.lib, "--workstream", "w")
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
        assert f"Release it with: portula handoff --release --workstream default --state-dir {old}" in err


@pytest.mark.parametrize("leftover", ["empty", "lock-only", "unreadable"])
def test_a_folder_without_a_0_1_0_store_is_not_one(world: World, leftover: str) -> None:
    if leftover == "unreadable" and os.geteuid() == 0:
        pytest.skip("root bypasses chmod 0 directory permissions")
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
    assert f"--state-dir {old}" in err


def test_a_0_1_0_store_kept_with_state_dir_still_works_but_has_no_start_folder(world: World) -> None:
    old = str(make_v1_store(world.app / ".git/portula", "active"))
    name = ("--workstream", "default", "--state-dir", old)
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
def test_without_home_the_default_is_refused(env: dict[str, str]) -> None:
    # Never fall back to the account's home folder, which the caller did not name.
    for resolve in (
        lambda: state.user_directory(env, "XDG_STATE_HOME", ".local/state"),
        lambda: state.expand_home("~/state", env),
    ):
        with pytest.raises(state.PortulaError, match="HOME is not set"):
            resolve()
    assert state.user_directory({**env, "XDG_STATE_HOME": "/x"}, "XDG_STATE_HOME", "") == Path("/x/portula")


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
        default_root.mkdir(mode=0o700)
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
    for argv in (["status"], ["coord", "--workstream", "w", "--host", "codex", "--no-attach"]):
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
    assert f"refusing symlink at {link}" in err
    assert "--state-dir PATH or PORTULA_STATE_DIR" in err
    assert f"(this one is really {real / 'portula'})" in err
    assert world.ok(world.app, "status", "--state-dir", str(real / "portula"))["coordinator_batons"] == []


@pytest.mark.skipif(os.geteuid() == 0, reason="root can write anywhere")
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
        errors = [world.fail(world.app, "coord", "--workstream", "w", "--host", "codex", "--no-attach")]
        if state_of_it == "used":  # an open baton, whose session has to be started again
            errors += [world.fail(world.app, "coord", "--no-attach"), world.fail(world.app, "attach")]
    finally:
        default_root.chmod(0o700)
    for err in errors:
        assert err.startswith("portula: ") and err.count("\n") == 1
        assert str(default_root) in err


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
    name = ("--workstream", "billing")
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
        for argv in (["status"], ["config", "show"], ["attach", "--workstream", "w"],
                     ["handoff", "--check", "--workstream", "w"], ["hook", "session-start"]):
            run_cli(argv, cwd=folder, stdin_text='{"session_id": "s"}')
    assert sorted(tmp_path.rglob("*")) == before
    assert not default_root.parent.exists()


def test_processes_that_create_the_store_at_once_share_it(world: World) -> None:
    script = "import sys; from portula.cli import main; sys.exit(main())"
    procs = [
        subprocess.Popen(
            [sys.executable, "-c", script, "coord", "--workstream", f"w{i}", "--host", "codex", "--no-attach"],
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
