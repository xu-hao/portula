"""The tables of docs/baton-protocol.md are what the implementation does."""

from concurrent.futures import ThreadPoolExecutor
import inspect
import json
import os
from pathlib import Path
import signal
import sys
import threading
import time

import pytest

from portula import config as portula_config, failover, quota, supervise
from portula.store import BatonStore
from portula.validation import PortulaError
from test_hooks import hook, repo, run, start_baton, store_for  # noqa: F401 (repo is a fixture)
from test_quota_refresh import agent, at, evaluate, window

REPORT = Path(__file__).resolve().parents[1] / "docs" / "baton-protocol.md"
HANDED_OVER = "defaults, a refresh was running when the baton changed hands"
PROJECT = "project-coordinator"


def table(header: str) -> list[list[str]]:
    """The rows below the table header that starts with *header*, without code marks.

    A table may be indented, as one inside a list item is.
    """
    lines = (line.strip() for line in REPORT.read_text(encoding="utf-8").splitlines())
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
    if os.name != "nt":
        assert (signal.SIGTERM, signal.SIGKILL) == (15, 9)


@pytest.mark.parametrize("row", table("Host"), ids=lambda row: row[0])
def test_endings(tmp_path: Path, row: list[str]) -> None:
    host, baton, ended, status = row
    if os.name == "nt" and int(status) < 0:
        pytest.skip("negative child exit statuses identify POSIX signals")
    run = supervise.run_host(
        [sys.executable, "-c", HOSTS[host]], cwd=tmp_path, env=dict(os.environ),
        should_stop=lambda: {"has left": True, "unchanged": False}[baton],
        # The grace window is longer than the second host's work; the last host outlasts all bounds.
        grace_seconds=20.0 if "inside" in host else 0.1, terminate_seconds=0.3, poll_seconds=0.1,
    )
    assert [run.ended, str(run.returncode)] == [ended, status]


@pytest.mark.skipif(os.name == "nt", reason="exercises the POSIX signal-group kill path")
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


# ---------------------------------------------------------------------------
# Failing over when the holder has no quota left
# ---------------------------------------------------------------------------

USAGE = {
    "rate-limited": agent(rate_limited=True),
    "usage unknown": agent(None, None),
    "100% of a window that has reset": agent(session_5h=window(100.0, reset_in=-1)),
    "not installed": agent(),
}


def usage(cell: str) -> dict[str, object]:
    """The snapshot entry of a host whose fullest window is as *cell* says."""
    if cell in USAGE:
        return USAGE[cell]
    used, _, name = cell.partition("% of ")
    return agent(20.0, float(used)) if name == "weekly_7d" else agent(float(used.rstrip("%")), 20.0)


@pytest.mark.parametrize("row", table("Holder"), ids=" / ".join)
def test_failover_decisions(row: list[str]) -> None:
    holder, claude, codex, stored, decision = row
    cells = {"claude": claude, "codex": codex}
    evaluation = evaluate(active="agy", agy=usage(holder), claude=usage(claude), codex=usage(codex))
    ago = int(stored.split()[2]) if stored.startswith("last failover") else None
    assert stored == "—" or ago is not None or stored == "a node under the baton is waiting"

    made = failover.decide(
        evaluation,
        waiting=[{"node_id": "billing", "label": None}] if "waiting" in stored else [],
        startable=lambda host: cells[host] != "not installed",
        last_failover_at=None if ago is None else at(-ago),
        now=at(0),
        min_interval_seconds=portula_config.CoordConfig().failover_min_interval_seconds,
    )

    assert made.action + (f" to {made.target}" if made.target else "") == decision
    assert (made.note is None) is (made.action in ("none", "failover"))


@pytest.mark.parametrize("row", table("Minimum interval in seconds"), ids=" ".join)
def test_failovers_in_the_hour_after_one(row: list[str]) -> None:
    interval, check, most = (int(cell) for cell in row)
    # The worst snapshot: whichever host holds the baton looks exhausted, and another one usable.
    evaluation = evaluate(active="agy", agy=agent(100.0, 20.0))
    last, count = at(0), 0
    for moment in range(check, 3600 + 1, check):
        made = failover.decide(
            evaluation, waiting=[], startable=lambda host: True,
            last_failover_at=last, now=at(moment), min_interval_seconds=interval,
        )
        if made.action == "failover":
            last, count = at(moment), count + 1
    assert count == most


def test_failover_settings(tmp_path: Path) -> None:
    coord = portula_config.CoordConfig()
    low = {"quota_check_seconds": portula_config.MIN_QUOTA_CHECK_SECONDS, "failover_min_interval_seconds": 0}
    high = portula_config._MAX_QUOTA_SECONDS
    assert table("Setting") == [[key, f"{getattr(coord, key):g}", f"{low[key]:g}", f"{high:g}"] for key in low]
    path = tmp_path / "portula.toml"
    for key, lowest in low.items():  # either end is accepted, one step beyond it is refused
        for value, accepted in ((lowest, True), (high, True), (lowest - 0.01, False), (high + 1, False)):
            path.write_text(f"[coord]\n{key} = {value}\n", encoding="utf-8")
            if accepted:
                assert getattr(portula_config.load_config(start_dir=tmp_path, config_path=path).coord, key) == value
            else:
                with pytest.raises(PortulaError, match="number of seconds"):
                    portula_config.load_config(start_dir=tmp_path, config_path=path)


def refresh_seconds() -> float:
    """The longest that one refresh takes with the default timeouts, as the quota report adds it up."""
    read = inspect.signature(quota.refresh_usage_snapshot).parameters["snapshot_timeout"].default
    probe = portula_config.CoordConfig().quota_probe_timeout_seconds
    return read + probe + 2 * quota._PROBE_END_GRACE_SECONDS + read


@pytest.mark.parametrize("row", table("Failover settings"), ids=lambda row: row[0])
def test_longest_time_on_an_exhausted_host(row: list[str]) -> None:
    name, check, refresh, polls, terminate, longest = row
    coord = portula_config.CoordConfig()
    # A refresh without a probe is one read of the snapshot, which is ended at its timeout.
    read = inspect.signature(quota.refresh_usage_snapshot).parameters["snapshot_timeout"].default
    expected = {
        "defaults": (coord.quota_check_seconds, refresh_seconds(), coord.handoff_terminate_seconds),
        "defaults, no probe needed": (coord.quota_check_seconds, read, coord.handoff_terminate_seconds),
        "lowest": (
            portula_config.MIN_QUOTA_CHECK_SECONDS, refresh_seconds(), portula_config.MIN_HANDOFF_TERMINATE_SECONDS
        ),
        # The refresh of the holder before, which had waited for the check interval, and then its own.
        HANDED_OVER: (0, 2 * refresh_seconds(), coord.handoff_terminate_seconds),
    }[name]
    # One poll starts the refresh and a later one takes its result; before that, one drops the result
    # of a refresh that was started for the holder before.
    two_polls = 2 * supervise.SUPERVISOR_POLL_SECONDS
    waited = (3 if name == HANDED_OVER else 2) * supervise.SUPERVISOR_POLL_SECONDS
    assert [check, refresh, terminate] == [f"{value:g}" for value in expected]
    assert polls == f"{waited:g}"
    assert f"{sum(expected) + waited:g}" == longest
    text = " ".join(REPORT.read_text(encoding="utf-8").split())
    assert f"take 30 + 60 + 4 + 30 = {refresh_seconds():g} seconds" in text
    assert f"which is ended after {read:g} seconds" in text
    at_once = coord.quota_check_seconds + two_polls + coord.handoff_terminate_seconds  # a read that takes no time
    assert f"about {at_once:g} seconds after the snapshot first shows the exhaustion" in text
    if name == HANDED_OVER:
        both = f"{refresh_seconds():g} + {refresh_seconds():g} + {waited:g} + {coord.handoff_terminate_seconds:g}"
        assert f"{both} = {longest} seconds" in text
        usual = coord.quota_check_seconds + refresh_seconds() + two_polls + coord.handoff_terminate_seconds
        assert f"{refresh_seconds():g} seconds with the default timeouts: {longest} seconds in all, against {usual:g}." in text


def test_every_failover_timing_of_the_report_is_checked() -> None:
    names = ["defaults", "defaults, no probe needed", "lowest", HANDED_OVER]
    assert [row[0] for row in table("Failover settings")] == names


def test_a_refresh_of_the_holder_before_is_finished_and_dropped_before_the_next_one_starts(tmp_path: Path) -> None:
    """What the last row of the timing table adds up: three polls and two refreshes, one at a time."""
    config = portula_config.load_config(start_dir=tmp_path, state_dir=tmp_path / "state")
    watch = failover.FailoverWatch(store=BatonStore(config.roots), config=config, name="ops", env={}, launch_mode="tmux")
    running: list[threading.Event] = []

    def refresh(*args: object, **kwargs: object) -> dict[str, object]:
        running.append(threading.Event())
        running[-1].wait(10)
        raise PortulaError("no quota command in this test")

    before, after = {"host": "agy", "generation": 1}, {"host": "codex", "generation": 2}
    original, failover.refresh_usage_snapshot = failover.refresh_usage_snapshot, refresh
    try:
        watch.poll(before, cwd=tmp_path)  # starts the refresh of the holder before
        wait_for(lambda: len(running) == 1)
        watch.poll(after, cwd=tmp_path)  # the baton has changed hands: the refresh is left to run
        assert len(running) == 1
        running[0].set()
        wait_for(lambda: watch._refresh.done.is_set())
        watch.poll(after, cwd=tmp_path)  # first poll: its result is dropped
        assert len(running) == 1 and watch.log == []
        watch.poll(after, cwd=tmp_path)  # second poll: the refresh of the new holder starts
        wait_for(lambda: len(running) == 2)
        running[1].set()
        wait_for(lambda: watch._refresh.done.is_set())
        watch.poll(after, cwd=tmp_path)  # third poll: its result is taken
        assert watch.log == ["quota check skipped: no quota command in this test"]
    finally:
        failover.refresh_usage_snapshot = original
        for event in running:
            event.set()


def wait_for(condition: object) -> None:
    deadline = time.monotonic() + 10
    while not condition():  # type: ignore[operator]
        assert time.monotonic() < deadline, "timed out"
        time.sleep(0.01)


def test_recovery_prompt_limits() -> None:
    assert table("Limit of the recovery prompt") == [
        ["characters", str(failover.RECOVERY_PROMPT_MAX_CHARS)],
        ["nodes listed", str(failover.RECOVERY_PROMPT_MAX_NODES)],
        ["ledger events listed", str(failover.RECOVERY_PROMPT_MAX_EVENTS)],
        ["characters of the listed events", str(failover.RECOVERY_EVENTS_MAX_CHARS)],
    ]


@pytest.mark.skipif(os.name == "nt", reason="recomputes the report examples with their literal POSIX paths")
def test_the_recovery_prompt_of_the_report(repo: Path) -> None:  # noqa: F811
    store = store_for(repo)
    store.start_baton(
        name="portfolio", host="agy", start_dir=Path("/work/shop"), session_id="conv-7", status="active",
        now="2026-12-15T09:00:00Z",
    )
    store.upsert_org_node(
        node_id="billing", role="project-coordinator", parent_node_id="baton:portfolio", host="codex",
        project="billing", label="billing: example/shop#12 retry headers", now="2026-12-15T09:05:00Z",
    )
    text = REPORT.read_text(encoding="utf-8")
    printed = text.split("### The recovery prompt")[1].split("```text\n")[1].split("\n```")[0]

    assert failover.build_recovery_prompt(store, name="portfolio", to_host="codex") == printed

    for index in range(60):
        store.upsert_org_node(
            node_id=f"worker-{index:02d}", role="leaf-worker", parent_node_id="billing",
            label=f"example/shop#{100 + index} " + "x" * 200, now="2026-12-15T09:06:00Z",
        )
        assert len(store.get_org_node(f"worker-{index:02d}")["label"]) == 217
    long = failover.build_recovery_prompt(store, name="portfolio", to_host="codex")
    heading = next(line for line in long.splitlines() if line.startswith("Nodes under this baton"))
    assert f"`{heading}`" in text and len(long) <= failover.RECOVERY_PROMPT_MAX_CHARS


@pytest.mark.skipif(os.name == "nt", reason="recomputes the report examples with their literal POSIX paths")
def test_the_limits_that_the_report_gives_for_one_line(tmp_path: Path) -> None:
    text = REPORT.read_text(encoding="utf-8")
    config = portula_config.load_config(start_dir=tmp_path, state_dir=tmp_path / "state")
    store = BatonStore(config.roots)
    folder = "/" + "d" * 8999
    store.start_baton(name="portfolio", host="agy", start_dir=Path(folder), status="active")
    prompt = failover.build_recovery_prompt(store, name="portfolio", to_host="codex")
    line = next(line for line in prompt.splitlines() if line.startswith("- start folder"))
    assert len(folder) == 9000 and f"`{line}`" in text

    # The longest values that the store takes, as the report gives them.
    longest = {"node_id": "n" * 576, "parent_node_id": "p" * 576, "label": "l" * 512, "project": "j" * 128}
    store.upsert_org_node(node_id=longest["parent_node_id"], role="project-coordinator", baton="portfolio")
    store.upsert_org_node(role="leaf-worker", host="claude", status="waiting", **longest)
    for key, value in longest.items():
        with pytest.raises(PortulaError):
            store.upsert_org_node(**{"node_id": "x", "role": "leaf-worker", key: value + "x"})
    node = failover.build_recovery_prompt(store, name="portfolio", to_host="codex").splitlines()
    assert 1800 < max(len(line) for line in node if line.startswith("- nnn")) <= 1900
    assert "512 characters and no node ID of more than 576" in " ".join(text.split())
