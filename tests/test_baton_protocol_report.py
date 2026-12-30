"""The tables of docs/baton-protocol.md are what the implementation does."""

from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import signal
import sys

import pytest

from portula import config as portula_config, supervise
from portula.validation import PortulaError
from test_hooks import hook, repo, run, start_baton, store_for  # noqa: F401 (repo is a fixture)

REPORT = Path(__file__).resolve().parents[1] / "docs" / "baton-protocol.md"
PROJECT = "project-coordinator"


def table(header: str) -> list[list[str]]:
    """The rows below the table header that starts with *header*, without code marks."""
    lines = iter(REPORT.read_text(encoding="utf-8").splitlines())
    next(line for line in lines if line.startswith(f"| {header} |"))
    next(lines)
    rows = []
    for line in lines:
        if not line.startswith("|"):
            break
        rows.append([cell.strip().replace("`", "") for cell in line.strip("|").split("|")])
    return rows


@pytest.mark.parametrize("row", table("Writers that all read generation 1"), ids=lambda row: row[0])
def test_concurrent_writers(repo: Path, row: list[str]) -> None:  # noqa: F811
    start_baton(repo)
    store = store_for(repo)
    expected = None if "without" in row[0] else 1

    def write(_: int) -> bool:
        try:
            store.handoff_baton(name="ops", to_host="agy", expected_generation=expected)
        except PortulaError as exc:
            assert "generation conflict" in str(exc)
            return False
        return True

    writers = int(row[0].split(",")[0])
    with ThreadPoolExecutor(writers) as pool:
        accepted = sum(pool.map(write, range(writers)))
    generation = store.get_baton("ops")["generation"]
    assert [str(accepted), str(writers - accepted), str(generation)] == row[1:]


CALLERS = {
    "A plain terminal": ({}, []),
    "Session holder": ({"CLAUDE_SESSION_ID": "holder"}, []),
    "Another session, other": ({"CLAUDE_SESSION_ID": "other"}, []),
    "Role leaf-worker, no session ID": ({"PORTULA_ROLE": "leaf-worker"}, []),
    "Role project-coordinator, no session ID": ({"PORTULA_ROLE": PROJECT}, []),
    "Session holder, but recorded with baton_holder = 0": ({"CLAUDE_SESSION_ID": "holder"}, []),
    "A plain terminal that expects generation 7": ({}, ["--expected-generation", "7"]),
}


def test_every_caller_of_the_report_is_checked() -> None:
    assert [row[0] for row in table("Caller")] == list(CALLERS)


@pytest.mark.parametrize("row", table("Caller"), ids=lambda row: row[0])
def test_callers(repo: Path, row: list[str]) -> None:  # noqa: F811
    env, options = CALLERS[row[0]]
    start_baton(repo, role=PROJECT, session_id="holder")
    store_for(repo).register_session(
        host="claude", session_id="holder", role=PROJECT, baton_holder="baton_holder = 0" not in row[0]
    )
    code, _, err = run(["handoff", "--name", "ops", "--release", *options], cwd=repo, **env)
    assert {0: "accepted", 1: "refused"}[code] == row[1], err


@pytest.mark.parametrize("row", table("Parent baton"), ids=lambda row: row[0])
def test_new_batons(repo: Path, row: list[str]) -> None:  # noqa: F811
    parent = None if row[0] == "none" else "parent"
    if row[0].endswith("-coordinator"):
        start_baton(repo, "parent", role=row[0])
    start_baton(repo, "child", parent_name=parent)
    assert store_for(repo).get_baton("child")["role"] == row[1]


@pytest.mark.parametrize("row", table("`PORTULA_ROLE`"), ids=lambda row: f"{row[0]}-{row[1]}")
def test_helper_roles(repo: Path, row: list[str]) -> None:  # noqa: F811
    role, label, recorded = row
    env = {**start_baton(repo, role=PROJECT, session_id="holder"), "PORTULA_ROLE": role}
    if label != "—":
        env["PORTULA_LABEL"] = label
    payload = {"session_id": "holder", "agent_id": "a", "agent_type": "reviewer"}
    assert hook("session-start", json.dumps(payload), cwd=repo, host="claude", **env) == {}
    assert store_for(repo).get_org_node("claude:holder:a")["role"] == recorded


def test_bounds() -> None:
    low = {"handoff_grace_seconds": 0.0, "handoff_terminate_seconds": portula_config.MIN_HANDOFF_TERMINATE_SECONDS}
    expected = [
        [key, f"{getattr(portula_config.CoordConfig(), key):g}", f"{low[key]:g}", f"{portula_config.MAX_HANDOFF_SECONDS:g}"]
        for key in low
    ] + [["poll interval"] + [f"{supervise.SUPERVISOR_POLL_SECONDS:g}"] * 3]
    assert table("Bound") == expected
    # The two figures quoted in the text: how often the child is looked at, and the wait after a kill.
    assert (supervise._TICK_SECONDS, supervise._KILL_WAIT_SECONDS) == (0.05, 10)


@pytest.mark.parametrize("row", table("Settings"), ids=lambda row: row[0])
def test_longest_time_to_end_the_host(tmp_path: Path, row: list[str]) -> None:
    name, poll, grace, terminate, longest = row
    text = "" if name == "defaults" else f"handoff_grace_seconds = {grace}\nhandoff_terminate_seconds = {terminate}\n"
    path = tmp_path / "portula.toml"
    path.write_text(f"[coord]\n{text}", encoding="utf-8")
    coord = portula_config.load_config(start_dir=tmp_path, config_path=path).coord
    assert [f"{coord.handoff_grace_seconds:g}", f"{coord.handoff_terminate_seconds:g}"] == [grace, terminate]
    assert f"{supervise.SUPERVISOR_POLL_SECONDS:g}" == poll
    total = supervise.SUPERVISOR_POLL_SECONDS + coord.handoff_grace_seconds + coord.handoff_terminate_seconds
    assert f"{total:g}" == longest
    if name != "defaults":  # one step beyond either end is refused
        step = -0.01 if name == "lowest" else 0.01
        for key, value in (("handoff_grace_seconds", grace), ("handoff_terminate_seconds", terminate)):
            path.write_text(f"[coord]\n{key} = {float(value) + step}\n", encoding="utf-8")
            with pytest.raises(PortulaError, match="number of seconds"):
                portula_config.load_config(start_dir=tmp_path, config_path=path)


HOSTS = {
    "exits with status 3": "import sys; sys.exit(3)",
    "exits with status 0 inside the grace window": "import time; time.sleep(0.4)",
    "stays, and leaves on SIGTERM": "import time; time.sleep(60)",
    "stays, and ignores SIGTERM": "import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(60)",
    "stays": "import time; time.sleep(1.5)",
}


def test_every_host_of_the_report_is_checked() -> None:
    assert [row[0] for row in table("Host")] == list(HOSTS)
    assert (signal.SIGTERM, signal.SIGKILL) == (15, 9)


@pytest.mark.parametrize("row", table("Host"), ids=lambda row: row[0])
def test_endings(tmp_path: Path, row: list[str]) -> None:
    host, baton, ended, status = row
    run = supervise.run_host(
        [sys.executable, "-c", HOSTS[host]], cwd=tmp_path, env=dict(os.environ),
        should_stop=lambda: {"has left": True, "unchanged": False}[baton],
        # The grace window is longer than the second host's work; the last host outlasts all bounds.
        grace_seconds=20.0 if "inside" in host else 0.1, terminate_seconds=0.3, poll_seconds=0.1,
    )
    assert [run.ended, str(run.returncode)] == [ended, status]


def test_a_host_that_cannot_be_killed_fails_the_loop_after_one_wait(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The limits table gives 10 more seconds: one wait after the kill, never a second round."""
    waits: list[float] = []
    signal_group = supervise._signal_group
    monkeypatch.setattr(supervise, "_signal_group", lambda group, signum: None)  # no signal gets through
    monkeypatch.setattr(supervise, "_KILL_WAIT_SECONDS", 0.2)
    monkeypatch.setattr(supervise, "_group_exists", lambda group: False)
    real_popen = supervise.subprocess.Popen
    hosts: list[supervise.subprocess.Popen] = []

    class Host(real_popen):
        def __init__(self, *args: object, **kwargs: object) -> None:
            super().__init__(*args, **kwargs)
            hosts.append(self)

        def wait(self, timeout: float | None = None) -> int:
            waits.append(timeout)
            return super().wait(timeout)

    monkeypatch.setattr(supervise.subprocess, "Popen", Host)
    try:
        with pytest.raises(PortulaError, match="could not be killed"):
            supervise.run_host(
                [sys.executable, "-c", "import time; time.sleep(60)"], cwd=tmp_path, env=dict(os.environ),
                should_stop=lambda: True, grace_seconds=0, terminate_seconds=0.1, poll_seconds=0,
            )
    finally:
        for host in hosts:
            signal_group(host.pid, signal.SIGKILL)
            real_popen.wait(host)
    assert waits == [0.1, 0.2]  # the termination bound, then the wait after the kill
