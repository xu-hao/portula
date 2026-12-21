"""Only the session that ``portula coord`` launched is a coordinator, whatever else shares its environment."""

import json
import os
from pathlib import Path
import sys
import time

import pytest

from coordinator_pane import HOSTS, Pane
from portula import process
from portula.store import BatonStore
from test_hooks import repo, run, start_baton, store_for  # noqa: F401 (repo is a fixture)


@pytest.fixture
def pane(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Pane:
    pane = Pane(tmp_path)
    monkeypatch.setenv("PATH", f"{pane.bin}{os.pathsep}{os.environ['PATH']}")
    return pane


def session_start(host: str, session_id: str, **payload: str) -> dict[str, object]:
    key = "conversationId" if host == "agy" else "session_id"
    return Pane.portula("hook", "session-start", "--host", host, stdin={key: session_id, **payload})


def coordinators(store: BatonStore) -> set[str]:
    return {
        str(s["session_id"]) for s in store.snapshot().sessions
        if s["role"] == "workstream-coordinator" and s["status"] == "active"
    }


def output(result: tuple[int, str, str]) -> dict:
    assert (result[0], result[2]) == (0, "")
    return json.loads(result[1])


def nested(result: tuple[int, str, str]) -> dict:
    """Return what the only step of a nested agent printed."""
    (inner,) = output(result)
    return output(tuple(inner))


WRAPPERS = {"direct": [], "shell": ["sh", "-c", '"$@"; exit $?', "sh"], "exec": ["sh", "-c", 'exec "$@"', "sh"]}


@pytest.mark.parametrize("host", HOSTS)
@pytest.mark.parametrize("wrapper", WRAPPERS)
def test_a_child_is_no_coordinator_whether_it_starts_before_or_after(
    repo: Path, pane: Pane, host: str, wrapper: str  # noqa: F811
) -> None:
    env = start_baton(repo, host=host)
    child = lambda sid: pane.agent(host, session_start(host, sid), wrapper=WRAPPERS[wrapper])  # noqa: E731
    before, own, after = pane.run(
        env, child("before"), session_start(host, "own"), child("after"), cwd=repo
    )
    assert "managed coordinator workstream=ops" in json.dumps(output(own))
    assert nested(before) == nested(after) == {}
    assert coordinators(store_for(repo)) == {"own"}


@pytest.mark.parametrize("host", HOSTS)
def test_sessions_that_start_at_the_same_moment_are_told_apart(
    repo: Path, pane: Pane, host: str  # noqa: F811
) -> None:
    env = start_baton(repo, host=host)
    steps = [pane.agent(host, session_start(host, f"child-{i}")) for i in range(3)]
    results = pane.run(env, steps[0], session_start(host, "own"), *steps[1:], cwd=repo, at_once=True)
    assert "workstream=ops" in json.dumps(output(results.pop(1)))
    assert [nested(r) for r in results] == [{}] * 3
    assert coordinators(store_for(repo)) == {"own"}


def _in_child_pid_namespace() -> bool:
    try:
        return os.readlink("/proc/self/ns/pid") != process._INITIAL_PID_NAMESPACE
    except OSError:
        return True


@pytest.mark.skipif(
    _in_child_pid_namespace(),
    reason="cannot prove no coordinator pane exists after exit inside a child PID namespace",
)
@pytest.mark.parametrize("host", HOSTS)
def test_a_child_that_outlives_its_parent_is_no_coordinator_and_cannot_move_the_baton(
    repo: Path, pane: Pane, tmp_path: Path, host: str  # noqa: F811
) -> None:
    env = start_baton(repo, host=host)
    out = tmp_path / "out"
    detached = pane.agent(
        host, session_start(host, "detached"), Pane.portula("handoff", "--to", "claude"),
        Pane.portula("handoff", "--release"),
        wrapper=["sh", "-c", f'plan=$(cat); (sleep 0.5; printf %s "$plan" | "$@" > {out}.tmp; mv {out}.tmp {out}) '
                             "> /dev/null 2>&1 &", "sh"],
    )
    pane.run(env, detached, cwd=repo)
    deadline = time.monotonic() + 20
    while not out.exists():
        assert time.monotonic() < deadline
        time.sleep(0.05)
    started, *moves = json.loads(out.read_text())
    assert output(started) == {}
    for code, _, err in moves:
        assert code == 1
        assert "does not run in its pane, so it cannot move the baton" in err
    assert coordinators(store_for(repo)) == set()
    baton = store_for(repo).get_baton("ops")
    assert (baton["status"], baton["generation"]) == ("active", 1)


@pytest.mark.parametrize("host", HOSTS)
def test_a_new_session_in_the_same_pane_is_still_the_coordinator(
    repo: Path, pane: Pane, host: str  # noqa: F811
) -> None:
    # Claude Code is launched with a session ID; `/clear` there and `/new` in Codex change it.
    env = start_baton(repo, host=host, session_id="first" if host == "claude" else None)
    first, second, child, moved = pane.run(
        env,
        session_start(host, "first", source="startup"),
        session_start(host, "second", source="clear"),
        pane.agent(host, session_start(host, "child", source="clear")),
        Pane.portula("handoff", "--to", "claude" if host != "claude" else "codex", "--json"),
        cwd=repo,
    )
    for result in (first, second):
        assert "workstream=ops" in json.dumps(output(result))
    assert nested(child) == {}
    assert output(moved)["baton"]["generation"] == 2
    assert store_for(repo).get_session(host=host, session_id="child") is None


@pytest.mark.parametrize("action", [["--to", "agy"], ["--release"]], ids=["to", "release"])
def test_the_coordinator_can_move_its_baton_after_clear(
    repo: Path, pane: Pane, action: list[str]  # noqa: F811
) -> None:
    env = start_baton(repo, session_id="first")
    # What the hook exported to the tools of the new session.
    moved = Pane.portula("handoff", *action, "--json")
    moved["argv"] = ["env", "PORTULA_SESSION_ID=second", *moved["argv"]]
    _, _, result = pane.run(
        env, session_start("claude", "first"), session_start("claude", "second", source="clear"), moved, cwd=repo
    )
    assert "claude:second" in output(result)["released_sessions"]
    assert coordinators(store_for(repo)) == set()


@pytest.mark.parametrize("host", HOSTS)
def test_a_resumed_coordinator_keeps_its_role_and_its_child_gets_none(
    repo: Path, pane: Pane, host: str  # noqa: F811
) -> None:
    env = start_baton(repo, host=host)
    # The pane closed and `portula attach` started the host again for the same baton.
    for source in ("startup", "resume"):
        own, child = pane.run(
            env, session_start(host, "own", source=source),
            pane.agent(host, session_start(host, "child", source=source)), cwd=repo,
        )
        assert "workstream=ops" in json.dumps(output(own))
        assert nested(child) == {}
    # A successor that resumes a session the baton names is recognized the same way.
    env = start_baton(repo, host=host, session_id="own", force_new=True)
    own, child = pane.run(
        env, session_start(host, "own", source="resume"), pane.agent(host, session_start(host, "child")), cwd=repo
    )
    assert "generation=2" in json.dumps(output(own))
    assert nested(child) == {}


@pytest.mark.parametrize("host", HOSTS)
def test_only_the_successor_is_the_coordinator_after_a_handoff(
    repo: Path, pane: Pane, host: str  # noqa: F811
) -> None:
    old = start_baton(repo, host=host)
    pane.run(old, session_start(host, "old"), cwd=repo)
    assert run(["handoff", "--to", host, "--workstream", "ops"], cwd=repo)[0] == 0
    new = {**old, "PORTULA_BATON_GENERATION": "2"}
    # The outgoing host is still open and starts a new session and a child; neither holds the baton.
    late, late_child = pane.run(
        old, session_start(host, "late"), pane.agent(host, session_start(host, "late-child")), cwd=repo
    )
    assert output(late) == nested(late_child) == {}
    own, child = pane.run(
        new, session_start(host, "new"), pane.agent(host, session_start(host, "new-child")), cwd=repo
    )
    assert "generation=2" in json.dumps(output(own))
    assert nested(child) == {}
    assert coordinators(store_for(repo)) - {"old"} == {"new"}


@pytest.mark.parametrize("action", [["--to", "claude"], ["--release"]], ids=["to", "release"])
def test_a_child_cannot_move_the_baton(repo: Path, pane: Pane, action: list[str]) -> None:  # noqa: F811
    env = start_baton(repo, host="codex")
    (result,) = pane.run(env, pane.agent("codex", Pane.portula("handoff", *action)), cwd=repo)
    ((code, _, err),) = output(result)
    assert code == 1
    assert "was started by the coordinator of workstream 'ops' and does not hold its baton" in err
    assert store_for(repo).get_baton("ops")["status"] == "active"
    (result,) = pane.run(env, Pane.portula("handoff", *action), cwd=repo)
    assert result[0] == 0, result[2]


def test_a_host_installed_as_a_script_is_the_coordinator(repo: Path, pane: Pane, tmp_path: Path) -> None:  # noqa: F811
    env = start_baton(repo, host="codex")
    launcher = tmp_path / "launcher" / "codex"
    launcher.parent.mkdir()
    launcher.write_text(f'#!/bin/bash\n(exec -a codex {sys.executable} "$1")\nexit $?\n')
    launcher.chmod(0o755)
    own, child = pane.run(
        env, session_start("codex", "own"), pane.agent("codex", session_start("codex", "child")),
        cwd=repo, launcher=[str(launcher)],
    )
    assert nested(child) == {}
    assert "workstream=ops" in json.dumps(output(own))


def test_a_pane_of_another_workstream_proves_nothing(repo: Path, pane: Pane) -> None:  # noqa: F811
    env = start_baton(repo, host="codex")
    other = start_baton(repo, "other", host="codex")
    # A loop for "other" whose child claims to belong to "ops".
    step = session_start("codex", "x")
    step["argv"] = ["env", *(f"{k}={v}" for k, v in env.items()), *step["argv"]]
    (result,) = pane.run(other, step, cwd=repo)
    assert output(result) == {}
