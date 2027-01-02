"""The supervisor's own handoff for a host that has no quota left: fake hosts and a fake `agr` on PATH."""

from collections.abc import Iterator
from contextlib import closing
import errno
import io
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import threading
import time

import pytest

import conftest
from portula import cli, coord, failover, process, tui
from portula.config import load_config
from portula.store import BatonStore
from portula.validation import HANDOFF_TRIGGERS, PortulaError
from test_coord_handoff import (  # noqa: F401 (fake_tmux_bin is an autouse fixture)
    fake_tmux_bin,
    init_git_repo,
    path_with_git,
    run_cli,
    tmux_calls,
    user_config,
)
from test_coord_supervisor import HANDOFF, STAY, Hosts, _start_loop, alive, ends, process_state, wait_until
from test_quota_refresh import FAKE_AGR, NOW, FakeAgr, agent, at, raw_snapshot

# What the fake `agr` does before it answers as the one of the quota tests does: it can be slow,
# fail, or print something that is no snapshot.
_FAULTS = """
import os, sys, time
from pathlib import Path
_here = Path(__file__).parent
if sys.argv[1:] == ["usage", "show", "--json"]:
    if (_here / "delay").exists():
        (_here / "agr.pid").write_text(str(os.getpid()))
        time.sleep(float((_here / "delay").read_text()))
    if (_here / "fault").exists():
        with open(_here / "calls.jsonl", "a", encoding="utf-8") as fh:
            fh.write('{"argv": ["usage", "show", "--json"]}\\n')
        fault = (_here / "fault").read_text()
        if fault == "garbage":
            print("not a snapshot")
            sys.exit(0)
        print("usage show: state is locked", file=sys.stderr)
        sys.exit(3)
"""

# What the real `agr usage show --json` (0.20.0) prints for a host that has nothing left: the
# window at 100%, or the refusal, and the host no longer eligible, with the reason as text.
REFUSED: dict[str, object] = {
    "eligible_as_host_native": False,
    "host_native_exclusion_reason": "usage limit reached",
}
SESSION_EXHAUSTED = agent(100.0, 20.0, **REFUSED)
WEEK_EXHAUSTED = agent(20.0, 100.0, **REFUSED)
RATE_LIMITED = agent(None, 33.0, rate_limited=True, cooldown_until=at(3600), **REFUSED)
CONFIG = "[coord]\nhandoff_grace_seconds = {grace}\nhandoff_terminate_seconds = 1\nquota_check_seconds = 1\n{more}"


class Agr(FakeAgr):
    """The fake `agr` of the quota tests, first on the coordinator's PATH."""

    def __init__(self, folder: Path) -> None:
        super().__init__(folder)
        (folder / "agr").write_text(f"#!{sys.executable}\n{_FAULTS}{FAKE_AGR}", encoding="utf-8")

    def slow(self, seconds: float) -> None:
        (self.folder / "delay").write_text(str(seconds), encoding="utf-8")

    def fault(self, kind: str) -> None:
        (self.folder / "fault").write_text(kind, encoding="utf-8")


@pytest.fixture
def hosts(tmp_path: Path) -> Iterator[Hosts]:
    if sys.platform == "win32":
        pytest.skip("requires POSIX host scripts and the tmux supervisor fixture")
    found = Hosts(tmp_path)
    configure()
    try:
        yield found
    finally:
        found.stop_all()


@pytest.fixture
def agr(hosts: Hosts) -> Iterator[Agr]:
    fake = Agr(hosts.bin)
    try:
        yield fake
    finally:
        pid = fake.folder / "agr.pid"
        if pid.exists() and alive(int(pid.read_text())):
            os.kill(int(pid.read_text()), 9)


def configure(*, grace: float = 30, more: str = "") -> None:
    """A grace window that no test could wait for, unless it says otherwise: a failover gives none."""
    user_config().write_text(CONFIG.format(grace=grace, more=more), encoding="utf-8")


def store_of(hosts: Hosts) -> BatonStore:
    return BatonStore(load_config(start_dir=hosts.repo).roots)


def run_loop(hosts: Hosts, *argv: str, env: dict[str, str] | None = None) -> tuple[dict[str, object], str]:
    """Run the pane's loop to its end at the time of the fake snapshots; return its report and its log."""
    code, out, err = run_cli(
        ["_coord-run", "--json", "--now", NOW, *argv], cwd=hosts.repo, env=env or hosts.env
    )
    assert code == 0, err
    return json.loads(out[out.index("{"):]), err


def handoffs(hosts: Hosts) -> list[tuple[object, ...]]:
    return [
        (row["generation"], row["trigger"], row["from_host"], row["to_host"])
        for row in store_of(hosts).list_handoffs("portfolio")
    ]


def log_lines(err: str, text: str) -> list[str]:
    return [line for line in err.splitlines() if text in line]


STAYS_BRIEFLY = "time.sleep(3.5)\nnote('agy.finished')\nsys.exit(7)\n"
TERM_NOTED = "signal.signal(signal.SIGTERM, lambda *_: (note(HOST + '.sigterm'), sys.exit(0)))\n"


# ---------------------------------------------------------------------------
# The failover
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "exhausted, cause",
    [(SESSION_EXHAUSTED, "session_5h at 100%"), (WEEK_EXHAUSTED, "weekly_7d at 100%"), (RATE_LIMITED, "rate-limited")],
    ids=["session-window", "weekly-window", "rate-limited"],
)
def test_an_exhausted_host_is_replaced_without_its_help(
    hosts: Hosts, agr: Agr, fake_tmux_bin: Path, exhausted: dict[str, object], cause: str
) -> None:
    agr.show(raw_snapshot(agy=exhausted, claude=WEEK_EXHAUSTED))
    hosts.write("agy", TERM_NOTED + STAY)  # it never runs `portula handoff`
    hosts.write("codex", "note('codex.argv', sys.argv[1:])\nnote('codex.env', dict(os.environ))\n")
    code, out, err = run_cli(["coord", "--host", "agy", "--no-attach", "--json"], cwd=hosts.repo, env=hosts.env)
    assert code == 0, err
    tmux = json.loads(out)["tmux"]
    store_of(hosts).activate_baton(
        name="portfolio", expected_generation=1, session_id="agy-exhausted-current"
    )

    started = time.monotonic()
    result, log = run_loop(hosts, "--tmux-socket", tmux["socket"], "--tmux-session", tmux["session"])

    # No grace window: the 30 seconds of the configuration are for a host that has an answer to finish.
    assert time.monotonic() - started < 20
    assert ends(result) == [("agy", "supervisor-terminated"), ("codex", "self-exit")]
    assert [a["stopped_for"] for a in result["attachments"]] == ["quota-exhausted", None]
    assert hosts.has("agy.sigterm") and not alive(hosts.note("agy.pid"))
    assert handoffs(hosts) == [(1, "start", None, "agy"), (2, "quota-exhausted", "agy", "codex")]
    baton = result["baton"]
    assert (baton["generation"], baton["host"], baton["status"], baton["previous_host"]) == (2, "codex", "active", "agy")
    assert cause in store_of(hosts).list_handoffs("portfolio")[-1]["reason"]
    # The successor starts in the same pane with the recovery prompt, as the holder of generation 2.
    (prompt,) = hosts.note("codex.argv")
    assert prompt.splitlines()[0] == (
        "You now hold portula baton portfolio (role portfolio-coordinator, generation 2) on codex."
    )
    assert "ran out of quota" in prompt and "reconcile live tracker state" in prompt
    assert json.dumps({"host": "agy", "session_id": "agy-exhausted-current"}) in prompt
    assert "read-only history access" in prompt and "pending questions and approvals" in prompt
    assert hosts.note("codex.env")["PORTULA_BATON_GENERATION"] == "2"
    status = [c[-1].split("#[default] ")[1].strip() for c in tmux_calls(fake_tmux_bin) if "status-left" in c]
    assert [s.split(" · ", 3)[3] for s in status] == ["gen:1 · agy", "gen:2 · codex"]
    assert len(log_lines(log, "failed over baton 'portfolio'")) == 1
    events = [e for e in store_of(hosts).list_ledger_events(baton="portfolio") if e["event_type"] == "baton.handoff"]
    assert [(e["trigger"], e["baton_generation"], e["host"], e["conformance"]) for e in events] == [
        ("quota-exhausted", 2, "codex", "allowed")
    ]


def test_the_failover_shows_in_the_event_log_the_audit_and_the_baton_view(hosts: Hosts, agr: Agr) -> None:
    agr.show(raw_snapshot(agy=SESSION_EXHAUSTED, claude=WEEK_EXHAUSTED))
    hosts.write("agy", STAY)
    hosts.write("codex")
    hosts.start()
    run_loop(hosts)

    code, out, err = run_cli(["org", "events", "--baton", "portfolio"], cwd=hosts.repo, env=hosts.env)
    assert code == 0, err
    assert len([line for line in out.splitlines() if "baton.handoff trigger=quota-exhausted" in line]) == 1
    code, out, err = run_cli(["org", "audit", "--json"], cwd=hosts.repo, env=hosts.env)
    assert code == 0, err
    assert json.loads(out)["cost_residuals"]["handoffs"]["by_trigger"] == {"quota-exhausted": 1, "start": 1}
    snapshot = tui.read_snapshot(store_of(hosts), env={**os.environ, **hosts.env})
    (row,) = tui.baton_rows(snapshot, history=True)
    assert row["swaps"] == 1
    assert "gen 2 quota-exhausted: agy → codex · agy has no quota left" in tui._handoff_line(row["handoffs"][-1])


def test_the_first_startable_target_in_priority_order_takes_over(hosts: Hosts, agr: Agr) -> None:
    agr.show(raw_snapshot(agy=SESSION_EXHAUSTED))  # claude and codex both have room, claude first
    hosts.write("agy", STAY)
    hosts.write("codex", "note('codex.started')\n")
    hosts.start()
    # A PATH with `agr`, `agy` and `codex`, but no `claude`: it could not be started.
    env = {"PATH": path_with_git(hosts.bin)}

    result, log = run_loop(hosts, env=env)

    assert ends(result) == [("agy", "supervisor-terminated"), ("codex", "self-exit")]
    assert handoffs(hosts)[-1] == (2, "quota-exhausted", "agy", "codex")


def test_a_host_that_this_machine_cannot_start_is_not_a_target(
    hosts: Hosts, agr: Agr, monkeypatch: pytest.MonkeyPatch
) -> None:
    # As on Windows when PATH has only a batch file for `claude`: found, but never started.
    monkeypatch.setattr(coord, "is_batch_file", lambda found: Path(found).name == "claude")
    agr.show(raw_snapshot(agy=SESSION_EXHAUSTED))
    hosts.write("agy", STAY)
    hosts.write("claude", "note('claude.started')\n")
    hosts.write("codex", "note('codex.started')\n")
    hosts.start()
    config = load_config(start_dir=hosts.repo)

    result = coord.run_coord_loop(
        store=BatonStore(config.roots), config=config, name="portfolio", env={**os.environ, **hosts.env}, now=NOW
    )

    assert ends(result) == [("agy", "supervisor-terminated"), ("codex", "self-exit")]
    assert handoffs(hosts)[-1] == (2, "quota-exhausted", "agy", "codex") and not hosts.has("claude.started")


# ---------------------------------------------------------------------------
# The recovery prompt
# ---------------------------------------------------------------------------


def register(hosts: Hosts, node: str, *argv: str, now: str = NOW) -> None:
    code, _, err = run_cli(
        ["org", "register", "--id", node, "--now", now, *argv], cwd=hosts.repo, env=hosts.env
    )
    assert code == 0, err


def test_the_recovery_prompt_is_plain_text_from_the_store_alone(hosts: Hosts, agr: Agr, tmp_path: Path) -> None:
    hosts.write("agy")
    code, _, err = run_cli(["coord", "--host", "agy", "--no-attach", "--now", at(-600)], cwd=hosts.repo, env=hosts.env)
    assert code == 0, err
    register(
        hosts, "billing", "--role", "project-coordinator", "--parent", "baton:portfolio", "--host", "codex",
        "--project", "billing", "--label", "billing: example/shop#12 retry headers", now=at(-300),
    )
    register(hosts, "billing-worker", "--role", "leaf-worker", "--parent", "billing", "--label", "example/shop#14")
    register(hosts, "finished", "--role", "reviewer", "--parent", "billing", "--status", "done")
    register(hosts, "elsewhere", "--role", "leaf-worker", "--baton", "other", "--label", "not this baton's")
    store = store_of(hosts)

    prompt = failover.build_recovery_prompt(store, name="portfolio", to_host="codex")

    assert prompt.splitlines()[0] == (
        "You now hold portula baton portfolio (role portfolio-coordinator, generation 2) on codex."
    )
    assert "ran out of quota" in prompt and "reconcile live tracker state" in prompt
    for literal in (
        f"start folder: {hosts.repo}", "generation: 2 (was 1)", "host: codex (was agy)",
        "billing | project-coordinator | active | codex | project=billing | parent=baton:portfolio"
        " | billing: example/shop#12 retry headers",
        "billing-worker | leaf-worker | active", "parent=billing | example/shop#14",
        "baton.start trigger=start", "fiber.fork",
    ):
        assert literal in prompt, literal
    assert "finished | reviewer" not in prompt and "elsewhere" not in prompt and "not this baton's" not in prompt
    assert all(ch == "\n" or ch.isprintable() for ch in prompt)
    assert "](" not in prompt and "file://" not in prompt

    # The same store gives the same bytes: at another moment, and from a copy in another folder.
    time.sleep(0.01)
    assert failover.build_recovery_prompt(store, name="portfolio", to_host="codex") == prompt
    copy = tmp_path / "copy"
    shutil.copytree(store.roots.state_root, copy)
    copied = BatonStore(load_config(start_dir=hosts.repo, state_dir=copy).roots)
    assert failover.build_recovery_prompt(copied, name="portfolio", to_host="codex").encode() == prompt.encode()
    # Another store state gives another text.
    register(hosts, "late", "--role", "reviewer", "--parent", "billing")
    assert failover.build_recovery_prompt(store, name="portfolio", to_host="codex") != prompt


def test_the_recovery_prompt_stays_small_however_much_the_store_holds(hosts: Hosts, agr: Agr) -> None:
    hosts.write("agy")
    hosts.start()
    store = store_of(hosts)
    store.upsert_org_node(
        node_id="project:bulk", role="project-coordinator", project="bulk",
        parent_node_id="baton:portfolio", now=at(0),
    )
    for index in range(60):
        store.upsert_org_node(
            node_id=f"worker-{index:03d}", role="leaf-worker", source="cli", parent_node_id="project:bulk",
            label=f"ticket {index} " + "x" * 480, now=at(index),
        )

    prompt = failover.build_recovery_prompt(store, name="portfolio", to_host="codex")

    assert len(prompt) <= failover.RECOVERY_PROMPT_MAX_CHARS == 8000
    assert "worker-000 | leaf-worker" in prompt and "worker-059 | leaf-worker" not in prompt
    listed = [line for line in prompt.splitlines() if "| leaf-worker |" in line]
    shown = len(listed)
    assert 0 < shown < 60
    shown_nodes = sum(
        1 for line in prompt.splitlines() if line.startswith("- ") and " | active | " in line
    )
    assert f"Nodes under this baton that are active or waiting (61, the first {shown_nodes} shown):" in prompt
    # A node is listed with its whole label or not at all.
    assert all(line.endswith("x" * 480) for line in listed) and "..." not in prompt
    events = len(store.list_ledger_events(baton="portfolio"))
    assert events > failover.RECOVERY_PROMPT_MAX_EVENTS
    assert f"Latest ledger events of this baton ({events}, the last {failover.RECOVERY_PROMPT_MAX_EVENTS} shown):" in prompt


def recorded(tmp_path: Path, folder: str, **fields: object) -> BatonStore:
    """A store with baton `portfolio` on agy that was started in *folder*, which need not exist."""
    store = BatonStore(load_config(start_dir=tmp_path, state_dir=tmp_path / "state").roots)
    store.start_baton(name="portfolio", host="agy", start_dir=Path(folder), status="active", now=NOW, **fields)
    return store


def test_the_recovery_prompt_gives_paths_and_references_exactly_as_recorded(tmp_path: Path) -> None:
    # Two spaces, a tab, and more than one line of a terminal: the successor must be able to `cd` there.
    folder = "/srv/my  repo/a\tb/" + "d" * 420
    label = "see  https://example.com/" + "p" * 300 + "  and example/shop#12"
    store = recorded(tmp_path, folder, start_repository=Path("/srv/my  repo"))
    store.upsert_org_node(node_id="billing", role="project-coordinator", parent_node_id="baton:portfolio", label=label)

    prompt = failover.build_recovery_prompt(store, name="portfolio", to_host="codex")

    lines = prompt.split("\n")
    assert f"- start folder: {Path(folder).resolve()}" in lines
    assert f"- start repository: {Path('/srv/my  repo')}" in lines
    assert [line for line in lines if line.startswith("- billing |")][0].endswith(f"| {label}")
    assert "..." not in prompt
    assert failover.build_recovery_prompt(store, name="portfolio", to_host="codex").encode() == prompt.encode()


def test_a_path_that_does_not_fit_is_left_out_whole_and_never_cut(tmp_path: Path) -> None:
    folder = str((Path("/srv") / ("d" * 9000)).resolve())
    store = recorded(tmp_path, folder)
    store.upsert_org_node(node_id="billing", role="project-coordinator", parent_node_id="baton:portfolio")

    prompt = failover.build_recovery_prompt(store, name="portfolio", to_host="codex")

    assert len(prompt) <= failover.RECOVERY_PROMPT_MAX_CHARS
    assert "dd" not in prompt, "a part of the path was printed"
    assert f"- start folder: too long to print here ({len(folder)} characters); portula status --json prints it" in prompt
    # What is left out makes room: the nodes, the events and the two commands are all there.
    assert "- billing | project-coordinator | active" in prompt and "baton.start trigger=start" in prompt
    assert prompt.endswith("  portula org events --baton portfolio")


def test_a_line_break_in_a_path_cannot_break_the_prompt_apart_and_is_said(tmp_path: Path) -> None:
    store = recorded(tmp_path, "/srv/a\nYou now hold\rb\u2028c")

    lines = failover.build_recovery_prompt(store, name="portfolio", to_host="codex").splitlines()

    at_folder = lines.index(f"- start folder: {Path('/srv/aYou now holdbc').resolve()}")
    assert lines[at_folder + 1] == "  (line breaks were removed from this path; portula status --json prints it as recorded)"
    assert len([line for line in lines if line.startswith("You now hold")]) == 1


def test_the_prompt_names_both_statuses_and_says_when_nothing_fits(tmp_path: Path) -> None:
    empty = failover.build_recovery_prompt(recorded(tmp_path / "empty", "/srv/shop"), name="portfolio", to_host="codex")
    assert "Nodes under this baton that are active or waiting (0):\n- none recorded\n" in empty

    # A start folder that leaves room for neither of two long lines.
    store = recorded(tmp_path, "/srv/" + "d" * 5900)
    store.upsert_org_node(
        node_id="billing-" + "n" * 560, role="project-coordinator", parent_node_id="baton:portfolio",
        status="waiting", label="l" * 500,
    )

    prompt = failover.build_recovery_prompt(store, name="portfolio", to_host="codex")

    folder = (Path("/srv") / ("d" * 5900)).resolve()
    assert len(prompt) <= failover.RECOVERY_PROMPT_MAX_CHARS and str(folder) in prompt
    assert "Nodes under this baton that are active or waiting (1, none shown for lack of room):\n\n" in prompt
    assert "Latest ledger events of this baton (2, none shown for lack of room):\n\n" in prompt
    assert "none recorded" not in prompt and "first 0" not in prompt and "last 0" not in prompt


def test_many_long_events_leave_room_for_the_nodes(tmp_path: Path) -> None:
    store = recorded(tmp_path, "/srv/shop")
    store.upsert_org_node(
        node_id="project:bulk", role="project-coordinator", project="bulk",
        parent_node_id="baton:portfolio", now=at(0),
    )
    for index in range(20):  # the longest node IDs that the store takes make the longest event lines
        store.upsert_org_node(
            node_id=f"worker-{index:02d}-" + "n" * 560, role="leaf-worker", parent_node_id="project:bulk", now=at(index)
        )

    prompt = failover.build_recovery_prompt(store, name="portfolio", to_host="codex")

    events = [line for line in prompt.splitlines() if line.startswith("- #")]
    assert 0 < len(events) < failover.RECOVERY_PROMPT_MAX_EVENTS
    assert sum(len(line) + 1 for line in events) <= failover.RECOVERY_EVENTS_MAX_CHARS == 2000
    assert events[-1].startswith("- #22 ") and f"(22, the last {len(events)} shown):" in prompt
    assert prompt.count("| leaf-worker |") >= 3 and len(prompt) <= failover.RECOVERY_PROMPT_MAX_CHARS


# ---------------------------------------------------------------------------
# What must not trigger it
# ---------------------------------------------------------------------------


def test_a_host_that_is_only_low_is_never_failed_over(hosts: Hosts, agr: Agr) -> None:
    # 1% left is far below `low_headroom_pct`: the host can still run `portula handoff` itself.
    agr.show(raw_snapshot(agy=agent(99.0, 99.0)))
    hosts.write("agy", STAYS_BRIEFLY)
    hosts.start()

    result, log = run_loop(hosts)

    assert ends(result) == [("agy", "self-exit")] and result["attachments"][0]["returncode"] == 7
    assert handoffs(hosts) == [(1, "start", None, "agy")]
    assert len(agr.commands()) >= 2, "the check was not repeated"
    assert result["supervisor"]["log"] == [] and "[portula coord] failover" not in log


def test_without_an_eligible_target_the_baton_stays_and_it_is_said_once(
    hosts: Hosts, agr: Agr, fake_tmux_bin: Path
) -> None:
    # Codex is 10 points short of `min_target_headroom_pct` (25), and Claude is refused too.
    agr.show(raw_snapshot(agy=SESSION_EXHAUSTED, claude=RATE_LIMITED, codex=agent(85.0, 20.0)))
    hosts.write("agy", STAYS_BRIEFLY)
    hosts.write("codex", "note('codex.started')\n")
    code, out, err = run_cli(["coord", "--host", "agy", "--no-attach", "--json"], cwd=hosts.repo, env=hosts.env)
    assert code == 0, err
    tmux = json.loads(out)["tmux"]

    result, log = run_loop(hosts, "--tmux-socket", tmux["socket"], "--tmux-session", tmux["session"])

    assert ends(result) == [("agy", "self-exit")] and not hosts.has("codex.started")
    assert handoffs(hosts) == [(1, "start", None, "agy")]
    assert agr.commands().count("show") >= 2, "it was not tried again"
    assert len(log_lines(log, "no host can take over")) == 1
    assert len(result["supervisor"]["log"]) == 1
    notes = [c[-1] for c in tmux_calls(fake_tmux_bin) if "status-left" in c]
    assert [n.split(" · ")[-1].strip() for n in notes] == ["agy", "agy out of quota: no host can take over"]


def test_a_waiting_node_under_the_baton_pauses_the_failover_until_it_clears(
    hosts: Hosts, agr: Agr, fake_tmux_bin: Path
) -> None:
    agr.show(raw_snapshot(agy=SESSION_EXHAUSTED, claude=WEEK_EXHAUSTED))
    hosts.write("agy", TERM_NOTED + STAY, startup_delay=4)
    hosts.write("codex")
    code, out, err = run_cli(["coord", "--host", "agy", "--no-attach", "--json"], cwd=hosts.repo, env=hosts.env)
    assert code == 0, err
    tmux = json.loads(out)["tmux"]
    register(hosts, "billing", "--role", "project-coordinator", "--parent", "baton:portfolio")
    register(
        hosts, "billing-epic", "--role", "epic-coordinator", "--parent", "billing", "--status", "waiting",
        "--label", "billing: awaiting owner approval of the upload",
    )

    watched = fake_tmux_bin / "tmux_calls.jsonl"
    with _start_loop(
        hosts, "--now", NOW, "--tmux-socket", tmux["socket"], "--tmux-session", tmux["session"],
        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
    ) as loop:
        try:
            wait_until(lambda: "failover paused" in watched.read_text(encoding="utf-8"))
            wait_until(lambda: hosts.has("agy.staying"))
            assert handoffs(hosts) == [(1, "start", None, "agy")]
            assert alive(hosts.note("agy.pid"))
            code, updated, err = run_cli(
                ["org", "update", "billing-epic", "--status", "active", "--json"],
                cwd=hosts.repo, env=hosts.env,
            )
            assert code == 0, err
            assert json.loads(updated)["node"]["status"] == "active"
            out, log = loop.communicate(timeout=30)
            assert loop.returncode == 0, log
        finally:
            loop.kill()

    result = json.loads(out[out.index("{"):])
    assert ends(result) == [("agy", "supervisor-terminated"), ("codex", "self-exit")]
    assert handoffs(hosts)[-1] == (2, "quota-exhausted", "agy", "codex")
    assert len(log_lines(log, "failover paused, billing-epic is waiting")) == 1
    assert "billing: awaiting owner approval of the upload" in log_lines(log, "failover paused")[0]
    notes = [c[-1].split(" · ")[-1].strip() for c in tmux_calls(fake_tmux_bin) if "status-left" in c]
    assert notes == ["agy", "agy out of quota: failover paused, billing-epic is waiting", "codex"]


def test_a_node_that_waits_for_something_else_than_the_owner_pauses_the_failover_too(
    hosts: Hosts, agr: Agr
) -> None:
    """The rule is the status alone: portula cannot tell what a `waiting` node waits for."""
    agr.show(raw_snapshot(agy=SESSION_EXHAUSTED, claude=WEEK_EXHAUSTED))
    hosts.write("agy", STAYS_BRIEFLY)
    hosts.write("codex", "note('codex.started')\n")
    hosts.start()
    register(
        hosts, "billing", "--role", "project-coordinator", "--parent", "baton:portfolio", "--status", "waiting",
        "--label", "billing: waits for shipping to land example/shop#31",
    )

    result, log = run_loop(hosts)

    assert ends(result) == [("agy", "self-exit")] and not hosts.has("codex.started")
    assert handoffs(hosts) == [(1, "start", None, "agy")]
    assert len(log_lines(log, "failover paused, billing is waiting")) == 1


def test_a_waiting_node_of_another_baton_or_a_finished_one_pauses_nothing(hosts: Hosts, agr: Agr) -> None:
    agr.show(raw_snapshot(agy=SESSION_EXHAUSTED, claude=WEEK_EXHAUSTED))
    hosts.write("agy", STAY)
    hosts.write("codex")
    hosts.start()
    register(hosts, "other-work", "--role", "leaf-worker", "--baton", "other", "--status", "waiting")
    register(hosts, "billing", "--role", "project-coordinator", "--parent", "baton:portfolio", "--status", "waiting")
    code, _, err = run_cli(["org", "done", "billing"], cwd=hosts.repo, env=hosts.env)
    assert code == 0, err

    result, _ = run_loop(hosts)

    assert ends(result) == [("agy", "supervisor-terminated"), ("codex", "self-exit")]


def test_a_single_attachment_is_never_failed_over(hosts: Hosts, agr: Agr) -> None:
    agr.show(raw_snapshot(agy=SESSION_EXHAUSTED, claude=WEEK_EXHAUSTED))
    hosts.write("agy", "time.sleep(2.5)\nnote('agy.finished')\n")
    hosts.start()

    result, _ = run_loop(hosts, "--no-loop")

    assert ends(result) == [("agy", "self-exit")] and hosts.has("agy.finished")
    assert handoffs(hosts) == [(1, "start", None, "agy")] and agr.commands() == []


def test_a_second_failover_waits_for_the_minimum_interval(hosts: Hosts, agr: Agr) -> None:
    agr.show(raw_snapshot(agy=SESSION_EXHAUSTED, claude=WEEK_EXHAUSTED))
    # A baton that came back would find a host that leaves at once, so that nothing waits for it.
    hosts.write("agy", "if os.environ['PORTULA_BATON_GENERATION'] != '1':\n    sys.exit(0)\n" + STAY)
    # The successor turns out to be exhausted as well, while the first host looks usable again:
    # without the interval the baton would go straight back.
    again = raw_snapshot(codex=SESSION_EXHAUSTED, claude=WEEK_EXHAUSTED)
    hosts.write(
        "codex",
        f"(Path({str(agr.folder)!r}) / 'show.json').write_text({json.dumps(json.dumps(again))})\n"
        "note('codex.started')\ntime.sleep(3.5)\nsys.exit(9)\n",
    )
    hosts.start()

    result, log = run_loop(hosts)

    assert ends(result) == [("agy", "supervisor-terminated"), ("codex", "self-exit")]
    assert result["attachments"][1]["returncode"] == 9
    assert handoffs(hosts) == [(1, "start", None, "agy"), (2, "quota-exhausted", "agy", "codex")]
    # 1800 seconds after the failover at NOW.
    assert len(log_lines(log, f"the next failover is not before {at(1800)}")) == 1


def test_the_minimum_interval_is_kept_by_a_new_pane_of_the_same_baton(hosts: Hosts, agr: Agr) -> None:
    agr.show(raw_snapshot(agy=SESSION_EXHAUSTED, claude=WEEK_EXHAUSTED))
    hosts.write("agy", STAY)
    hosts.write("codex")  # the successor leaves at once, and the pane closes with the baton on it
    hosts.start()
    first, _ = run_loop(hosts)
    assert ends(first) == [("agy", "supervisor-terminated"), ("codex", "self-exit")]

    # Another process runs the loop, as after `portula attach`. It knows of the failover from the store alone.
    agr.show(raw_snapshot(codex=SESSION_EXHAUSTED, claude=WEEK_EXHAUSTED))
    hosts.write("codex", "time.sleep(3.5)\nsys.exit(9)\n")
    hosts.write("agy", "note('agy.back')\n")
    second, log = run_loop(hosts)

    assert ends(second) == [("codex", "self-exit")] and second["attachments"][0]["returncode"] == 9
    assert handoffs(hosts) == [(1, "start", None, "agy"), (2, "quota-exhausted", "agy", "codex")]
    assert not hosts.has("agy.back")
    assert len(log_lines(log, f"the next failover is not before {at(1800)}")) == 1


def test_with_no_minimum_interval_the_baton_moves_on_at_the_next_check(hosts: Hosts, agr: Agr) -> None:
    configure(more="failover_min_interval_seconds = 0\n")
    agr.show(raw_snapshot(agy=SESSION_EXHAUSTED, claude=WEEK_EXHAUSTED))
    again = raw_snapshot(codex=SESSION_EXHAUSTED, claude=WEEK_EXHAUSTED)
    hosts.write(
        "codex", f"(Path({str(agr.folder)!r}) / 'show.json').write_text({json.dumps(json.dumps(again))})\n" + STAY
    )
    hosts.write("agy", "if os.environ['PORTULA_BATON_GENERATION'] == '3':\n    sys.exit(0)\n" + STAY)
    hosts.start()

    result, _ = run_loop(hosts)

    assert ends(result) == [("agy", "supervisor-terminated"), ("codex", "supervisor-terminated"), ("agy", "self-exit")]
    assert handoffs(hosts)[1:] == [(2, "quota-exhausted", "agy", "codex"), (3, "quota-exhausted", "codex", "agy")]


def test_a_handoff_that_gets_there_first_wins_and_the_baton_moves_once(hosts: Hosts, agr: Agr) -> None:
    configure(grace=0.2)
    agr.show(raw_snapshot(agy=SESSION_EXHAUSTED))
    hosts.write("agy", STAY)
    hosts.write("claude", "note('claude.started')\n")
    hosts.write("codex", "note('codex.started')\n")
    hosts.start()
    config = load_config(start_dir=hosts.repo)
    raced: list[str] = []

    class Raced(BatonStore):
        """The host's own handoff lands between the supervisor's decision and its write."""

        def handoff_baton(self, **kwargs: object):  # type: ignore[no-untyped-def]
            if kwargs.get("trigger") == "quota-exhausted" and not raced:
                raced.append(str(kwargs["to_host"]))
                super().handoff_baton(name="portfolio", to_host="codex", trigger="manual", expected_generation=1)
            return super().handoff_baton(**kwargs)

    result = coord.run_coord_loop(
        store=Raced(config.roots), config=config, name="portfolio", env={**os.environ, **hosts.env}, now=NOW
    )

    assert raced == ["claude"], "the supervisor did not try to fail over"
    assert ends(result) == [("agy", "supervisor-terminated"), ("codex", "self-exit")]
    assert result["attachments"][0]["stopped_for"] == "handoff"
    assert handoffs(hosts) == [(1, "start", None, "agy"), (2, "manual", "agy", "codex")]
    assert result["baton"]["generation"] == 2 and not hosts.has("claude.started")
    assert len([line for line in result["supervisor"]["log"] if "moved first" in line]) == 1


def test_a_release_that_gets_there_first_ends_the_loop_without_a_successor(hosts: Hosts, agr: Agr) -> None:
    configure(grace=0.2)
    agr.show(raw_snapshot(agy=SESSION_EXHAUSTED))
    hosts.write("agy", STAY)
    hosts.write("claude", "note('claude.started')\n")
    hosts.start()
    config = load_config(start_dir=hosts.repo)

    class Released(BatonStore):
        def handoff_baton(self, **kwargs: object):  # type: ignore[no-untyped-def]
            self.release_baton(name="portfolio", expected_generation=1)
            return super().handoff_baton(**kwargs)

    result = coord.run_coord_loop(
        store=Released(config.roots), config=config, name="portfolio", env={**os.environ, **hosts.env}, now=NOW
    )

    assert ends(result) == [("agy", "supervisor-terminated")] and result["exited_reason"] == "released"
    assert result["attachments"][0]["stopped_for"] == "released"
    assert handoffs(hosts) == [(1, "start", None, "agy")] and not hosts.has("claude.started")


def test_a_handoff_is_followed_at_once_while_a_slow_quota_check_is_still_running(hosts: Hosts, agr: Agr) -> None:
    configure(grace=0.2)
    agr.slow(8)
    hosts.write("agy", "while not (Path(%r) / 'agr.pid').exists():\n    time.sleep(0.05)\n" % str(agr.folder) + HANDOFF + STAY)
    hosts.write("codex", "note('codex.started')\n")
    hosts.start()

    started = time.monotonic()
    result, _ = run_loop(hosts)

    assert time.monotonic() - started < 7, "the loop waited for the quota check"
    assert ends(result) == [("agy", "supervisor-terminated"), ("codex", "self-exit")]
    assert handoffs(hosts)[-1] == (2, "manual", "agy", "codex")
    assert alive(int((agr.folder / "agr.pid").read_text())), "the check was not in flight any more"


def status_notes(fake_tmux_bin: Path) -> list[str]:
    """What the status bar showed after the host's name, in order."""
    return [c[-1].split(" · ")[-1].strip() for c in tmux_calls(fake_tmux_bin) if "status-left" in c]


def start_in_tmux(hosts: Hosts) -> list[str]:
    code, out, err = run_cli(["coord", "--host", "agy", "--no-attach", "--json"], cwd=hosts.repo, env=hosts.env)
    assert code == 0, err
    tmux = json.loads(out)["tmux"]
    return ["--tmux-socket", tmux["socket"], "--tmux-session", tmux["session"]]


def test_a_check_that_was_started_for_the_host_before_says_nothing_about_the_next_one(
    hosts: Hosts, agr: Agr, fake_tmux_bin: Path
) -> None:
    configure(grace=0.2)
    # What the check that agy's supervisor started will read: codex has nothing left, and claude could take over.
    agr.show(raw_snapshot(codex=SESSION_EXHAUSTED))
    agr.slow(5)
    pid = str(agr.folder / "agr.pid")
    hosts.write("agy", f"while not Path({pid!r}).exists():\n    time.sleep(0.05)\n" + HANDOFF + STAY)
    # The successor outlives that check, and leaves before a check of its own could end.
    hosts.write(
        "codex",
        f"asked = int(Path({pid!r}).read_text())\n"
        "while True:\n    try:\n        os.kill(asked, 0)\n    except OSError:\n        break\n    time.sleep(0.05)\n"
        "note('codex.outlived')\ntime.sleep(2)\nsys.exit(9)\n",
    )
    hosts.write("claude", "note('claude.started')\n")

    result, _ = run_loop(hosts, *start_in_tmux(hosts))

    assert hosts.has("codex.outlived")
    assert ends(result) == [("agy", "supervisor-terminated"), ("codex", "self-exit")]
    assert result["attachments"][1]["returncode"] == 9 and not hosts.has("claude.started")
    assert handoffs(hosts) == [(1, "start", None, "agy"), (2, "manual", "agy", "codex")]
    assert result["supervisor"]["log"] == []
    assert status_notes(fake_tmux_bin) == ["agy", "codex"]


def test_a_check_that_was_started_under_an_earlier_generation_of_the_same_host_is_dropped_too(
    hosts: Hosts, agr: Agr, fake_tmux_bin: Path
) -> None:
    """The host is the same before and after, so only the generation tells the two holdings apart."""
    configure(grace=0.2)
    agr.show(raw_snapshot(agy=SESSION_EXHAUSTED))  # what the check will read: agy has nothing left, claude has room
    agr.slow(5)
    pid = str(agr.folder / "agr.pid")
    hosts.write(
        "agy",
        "if os.environ['PORTULA_BATON_GENERATION'] == '1':\n"
        f"    while not Path({pid!r}).exists():\n        time.sleep(0.05)\n"
        '    portula("handoff", "--to", "agy", "--prompt", "Start again.")\n'
        "    time.sleep(FOREVER)\n"
        # The second holding outlives the check of the first, and ends before a check of its own could.
        f"asked = int(Path({pid!r}).read_text())\n"
        "while True:\n    try:\n        os.kill(asked, 0)\n    except OSError:\n        break\n    time.sleep(0.05)\n"
        "note('agy.outlived')\ntime.sleep(2)\nsys.exit(9)\n",
    )
    hosts.write("claude", "note('claude.started')\n")

    result, _ = run_loop(hosts, *start_in_tmux(hosts))

    assert hosts.has("agy.outlived")
    assert ends(result) == [("agy", "supervisor-terminated"), ("agy", "self-exit")]
    assert result["attachments"][1]["returncode"] == 9 and not hosts.has("claude.started")
    assert handoffs(hosts) == [(1, "start", None, "agy"), (2, "manual", "agy", "agy")]
    assert result["supervisor"]["log"] == []
    assert status_notes(fake_tmux_bin) == ["agy", "agy"]


def test_a_host_that_gets_the_baton_back_is_told_again_why_nothing_happens(
    hosts: Hosts, agr: Agr, fake_tmux_bin: Path
) -> None:
    configure(grace=0.2)
    agr.show(raw_snapshot(agy=SESSION_EXHAUSTED, claude=RATE_LIMITED, codex=agent(85.0, 20.0)))
    wait = "for _ in range(400):\n    if (OUT / {name!r}).exists():\n        break\n    time.sleep(0.05)\n"
    # agy goes to codex by hand once the status bar has said why, gets the baton back, and waits for the bar again.
    hosts.write(
        "agy",
        "if os.environ['PORTULA_BATON_GENERATION'] == '3':\n"
        + "".join(f"    {line}\n" for line in wait.format(name="told-2").splitlines())
        + "    sys.exit(7)\n" + wait.format(name="told-1") + HANDOFF + STAY,
    )
    hosts.write("codex", 'portula("handoff", "--to", "agy", "--prompt", "Back to you.")\n' + STAY)
    argv = start_in_tmux(hosts)
    watched = fake_tmux_bin / "tmux_calls.jsonl"

    def told() -> None:
        for count in (1, 2):
            while (watched.read_text(encoding="utf-8") if watched.exists() else "").count("no host can take over") < count:
                time.sleep(0.05)
            (hosts.out / f"told-{count}").touch()

    teller = threading.Thread(target=told, daemon=True)
    teller.start()
    result, log = run_loop(hosts, *argv)
    teller.join(timeout=5)

    assert ends(result) == [("agy", "supervisor-terminated"), ("codex", "supervisor-terminated"), ("agy", "self-exit")]
    note = "agy out of quota: no host can take over"
    assert status_notes(fake_tmux_bin) == ["agy", note, "codex", "agy", note]
    assert len(log_lines(log, "no host can take over")) == 2  # once for each time that agy held the baton
    assert handoffs(hosts)[1:] == [(2, "manual", "agy", "codex"), (3, "manual", "codex", "agy")]


def test_a_host_that_leaves_by_itself_after_the_failover_is_still_reported_as_failed_over(
    hosts: Hosts, agr: Agr, monkeypatch: pytest.MonkeyPatch
) -> None:
    agr.show(raw_snapshot(agy=SESSION_EXHAUSTED, claude=WEEK_EXHAUSTED))
    # The host takes longer to leave than the supervisor's next look at the baton. Unless the
    # test holds that look back until the host has exited, the supervisor ends the host itself.
    hosts.write(
        "agy",
        "while not (OUT / 'moved').exists():\n    time.sleep(0.02)\ntime.sleep(3)\nnote('agy.left')\nsys.exit(7)\n",
    )
    hosts.write("codex")
    hosts.start()

    class Busy(BatonStore):
        """The supervisor's next read of the baton fails once, and the host has left before it asks again."""

        failing = False

        def handoff_baton(self, **kwargs: object):  # type: ignore[no-untyped-def]
            moved = super().handoff_baton(**kwargs)
            self.failing = True
            (hosts.out / "moved").touch()
            return moved

        def get_baton(self, name: str):  # type: ignore[no-untyped-def]
            if self.failing:
                self.failing = False
                wait_until(lambda: hosts.has("agy.left") and process_state(hosts.note("agy.pid")) == "Z")
                raise sqlite3.OperationalError("database is locked")
            return super().get_baton(name)

    # Use the CLI entry point in-process so only the store implementation is substituted.
    monkeypatch.setattr(cli, "BatonStore", Busy)
    out, err = io.StringIO(), io.StringIO()
    code = cli.main(
        ["_coord-run", "--name", "portfolio", "--json", "--now", NOW],
        cwd=hosts.repo, env={**os.environ, **hosts.env}, stdout=out, stderr=err,
    )
    assert code == 0, err.getvalue()
    result = json.loads(out.getvalue())

    assert ends(result) == [("agy", "self-exit"), ("codex", "self-exit")]
    assert result["attachments"][0]["returncode"] == 7
    assert [run["stopped_for"] for run in result["attachments"]] == ["quota-exhausted", None]


# ---------------------------------------------------------------------------
# Quota stays optional
# ---------------------------------------------------------------------------


def test_without_agr_and_without_a_quota_command_the_session_runs_as_before(hosts: Hosts) -> None:
    hosts.write("agy", "time.sleep(2.5)\nsys.exit(7)\n")
    hosts.start()

    result, log = run_loop(hosts, env={"PATH": path_with_git(hosts.bin)})  # no `agr` there

    assert ends(result) == [("agy", "self-exit")] and result["attachments"][0]["returncode"] == 7
    assert handoffs(hosts) == [(1, "start", None, "agy")]
    assert len(log_lines(log, "quota check skipped")) == 1 and "agr" in log_lines(log, "quota check skipped")[0]


@pytest.mark.parametrize(
    "setting, fault, said",
    [
        ("quota_cmd = []\n", None, "quota_cmd is disabled"),
        ("", "garbage", "invalid JSON"),
        ("", "failure", "state is locked"),
    ],
    ids=["disabled", "not-a-snapshot", "command-fails"],
)
def test_a_quota_error_is_said_once_and_never_disturbs_the_session(
    hosts: Hosts, agr: Agr, setting: str, fault: str | None, said: str
) -> None:
    configure(more=setting)
    if fault is not None:
        agr.fault(fault)
    agr.show(raw_snapshot(agy=SESSION_EXHAUSTED))
    hosts.write("agy", STAYS_BRIEFLY)
    hosts.start()

    result, log = run_loop(hosts)

    assert ends(result) == [("agy", "self-exit")] and result["attachments"][0]["returncode"] == 7
    assert hosts.has("agy.finished") and handoffs(hosts) == [(1, "start", None, "agy")]
    assert len(log_lines(log, "quota check skipped")) == 1 and said in log
    if fault is not None:
        assert agr.commands().count("show") >= 2, "the check was given up after one error"


def test_a_fault_of_the_check_itself_is_said_once_and_never_ends_the_session(hosts: Hosts, agr: Agr) -> None:
    agr.show(raw_snapshot(agy=SESSION_EXHAUSTED))
    hosts.write("agy", STAYS_BRIEFLY)
    hosts.start()
    config = load_config(start_dir=hosts.repo)

    class Broken(BatonStore):
        """A fault that nobody foresaw, where the supervisor writes the successor's prompt."""

        def read_snapshot_with_events(self):  # type: ignore[no-untyped-def]
            raise RuntimeError("no such column")

    result = coord.run_coord_loop(
        store=Broken(config.roots), config=config, name="portfolio", env={**os.environ, **hosts.env}, now=NOW
    )

    assert ends(result) == [("agy", "self-exit")] and result["attachments"][0]["returncode"] == 7
    assert hosts.has("agy.finished") and handoffs(hosts) == [(1, "start", None, "agy")]
    said = [line for line in result["supervisor"]["log"] if "failover check failed" in line]
    assert said == ["failover check failed: RuntimeError: no such column"]
    assert agr.commands().count("show") >= 2, "the check was given up after one fault"


def test_a_pane_that_can_no_longer_be_written_to_does_not_fail_the_loop(hosts: Hosts, agr: Agr) -> None:
    agr.fault("failure")
    hosts.write("agy", STAYS_BRIEFLY)
    hosts.start()
    config = load_config(start_dir=hosts.repo)

    class Gone(io.StringIO):
        """The pane's stream once its terminal is gone, as after a hang-up: what was held cannot be written."""

        def write(self, text: str) -> int:
            if "quota check skipped" in text:
                raise OSError(errno.EIO, "Input/output error")
            return super().write(text)

    result = coord.run_coord_loop(
        store=BatonStore(config.roots), config=config, name="portfolio", env={**os.environ, **hosts.env},
        now=NOW, status_stream=Gone(),
    )

    assert ends(result) == [("agy", "self-exit")] and result["attachments"][0]["returncode"] == 7
    assert len([line for line in result["supervisor"]["log"] if "quota check skipped" in line]) == 1


def test_the_tests_never_find_a_companion_that_the_machine_has_installed() -> None:
    """The isolation of conftest.py, with the Windows lookup: programs are found by their suffixes there."""
    files = {
        "C:\\Git\\git.exe", "C:\\Git\\agr.exe",  # kept: the tests cannot do without git
        "C:\\Agroute\\agr.exe", "C:\\Shims\\howhard.cmd",  # dropped
        "C:\\Python\\python.exe", "C:\\Notes\\agr",  # kept: a file without a suffix is no program there
    }

    def holds(folder: str, name: str) -> bool:
        return process.find_executable(name, path=folder, platform="win32", is_file=files.__contains__) is not None

    path = "C:\\Git;C:\\Agroute;C:\\Python;C:\\Shims;C:\\Notes"
    assert conftest.path_without_companions(path, holds=holds, sep=";") == "C:\\Git;C:\\Python;C:\\Notes"


def test_a_host_that_the_snapshot_does_not_know_is_left_alone(hosts: Hosts, agr: Agr) -> None:
    snapshot = raw_snapshot()
    del snapshot["agents"]["agy"]  # type: ignore[attr-defined]
    agr.show(snapshot)
    hosts.write("agy", "time.sleep(2.5)\nsys.exit(7)\n")
    hosts.start()

    result, _ = run_loop(hosts)

    assert ends(result) == [("agy", "self-exit")] and handoffs(hosts) == [(1, "start", None, "agy")]


# ---------------------------------------------------------------------------
# The store and the settings
# ---------------------------------------------------------------------------


def test_a_store_from_before_the_trigger_gains_it_without_losing_a_row(tmp_path: Path) -> None:
    repo = init_git_repo(tmp_path / "repo")
    store = BatonStore(load_config(start_dir=repo, state_dir=tmp_path / "state").roots)
    store.start_baton(name="ops", host="codex", start_dir=repo, now="2026-12-20T12:00:00Z")
    store.handoff_baton(name="ops", to_host="claude", trigger="low-credit", reason="codex ran low")
    store.handoff_baton(name="ops", to_host="agy", trigger="manual")
    old_check = "CHECK (trigger IN ('start', 'manual', 'low-credit', 'attach-override'))"

    def tables(conn: sqlite3.Connection) -> dict[str, list[tuple]]:
        names = [row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table' ORDER BY name")]
        return {
            name: conn.execute(f"SELECT * FROM {name} ORDER BY 1, 2").fetchall()
            for name in names if not name.startswith("sqlite_")
        }

    def handoffs_sql(conn: sqlite3.Connection) -> str:
        return conn.execute("SELECT sql FROM sqlite_master WHERE name = 'coordinator_handoffs'").fetchone()[0]

    # Put the table back as the release before this one created it.
    with closing(sqlite3.connect(store.db_path)) as conn:
        current = handoffs_sql(conn)
        assert "'low-credit', 'attach-override', 'quota-exhausted'" in current
        conn.execute("DROP INDEX idx_coordinator_handoffs_name")
        conn.execute("ALTER TABLE coordinator_handoffs RENAME TO moved")
        conn.execute(current.replace(", 'quota-exhausted'", ""))
        conn.execute("INSERT INTO coordinator_handoffs SELECT * FROM moved")
        conn.execute("DROP TABLE moved")
        conn.execute("CREATE INDEX idx_coordinator_handoffs_name ON coordinator_handoffs (name, generation)")
        conn.commit()
        assert old_check in handoffs_sql(conn)
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("UPDATE coordinator_handoffs SET trigger = 'quota-exhausted' WHERE generation = 3")
        conn.rollback()
        before = tables(conn)
    assert len(before["coordinator_handoffs"]) == 3

    # Reading changes nothing; the first write widens the constraint and keeps every row.
    assert [row["trigger"] for row in store.list_handoffs("ops")] == ["start", "low-credit", "manual"]
    with closing(sqlite3.connect(store.db_path)) as conn:
        assert old_check in handoffs_sql(conn) and tables(conn) == before
    _, audit, _ = store.handoff_baton(
        name="ops", to_host="codex", trigger="quota-exhausted", reason="agy has no quota left", expected_generation=3
    )
    with closing(sqlite3.connect(store.db_path)) as conn:
        assert handoffs_sql(conn) == current
        after = tables(conn)
        assert "moved" not in after and "coordinator_handoffs_triggers" not in after
        indexes = [row[0] for row in conn.execute("SELECT tbl_name FROM sqlite_master WHERE name = 'idx_coordinator_handoffs_name'")]
        assert indexes == ["coordinator_handoffs"]
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("UPDATE coordinator_handoffs SET trigger = 'whim' WHERE generation = 3")
        conn.rollback()
    assert after["coordinator_handoffs"][:3] == before["coordinator_handoffs"]
    # The log goes on where it was: the new row gets the next ID.
    assert (audit["handoff_id"], audit["generation"], audit["trigger"]) == (4, 4, "quota-exhausted")
    assert [row["trigger"] for row in store.list_handoffs("ops")] == ["start", "low-credit", "manual", "quota-exhausted"]
    assert HANDOFF_TRIGGERS == ("start", "manual", "low-credit", "attach-override", "quota-exhausted")
    with pytest.raises(PortulaError, match="handoff requires"):
        store.handoff_baton(name="ops", to_host="agy", trigger="start")
    with pytest.raises(PortulaError, match="invalid trigger 'whim'"):
        store.handoff_baton(name="ops", to_host="agy", trigger="whim")


def test_the_check_interval_and_the_minimum_interval_are_validated_coord_settings(tmp_path: Path) -> None:
    repo = init_git_repo(tmp_path / "repo")
    user_config().unlink(missing_ok=True)
    code, out, err = run_cli(["config", "show", "--json"], cwd=repo)
    assert code == 0, err
    defaults = json.loads(out)["coord"]
    assert (defaults["quota_check_seconds"], defaults["failover_min_interval_seconds"]) == (60, 1800)

    user_config().write_text(
        "[coord]\nquota_check_seconds = 1\nfailover_min_interval_seconds = 0\n", encoding="utf-8"
    )
    code, out, err = run_cli(["config", "show", "--json"], cwd=repo)
    assert code == 0, err
    loaded = json.loads(out)["coord"]
    assert (loaded["quota_check_seconds"], loaded["failover_min_interval_seconds"]) == (1, 0)

    bad = tmp_path / "bad.toml"
    for content in (
        "quota_check_seconds = 0", "quota_check_seconds = 0.5", "quota_check_seconds = 86401",
        "quota_check_seconds = true", 'quota_check_seconds = "60"', "quota_check_seconds = inf",
        "failover_min_interval_seconds = -1", "failover_min_interval_seconds = 86401",
        "failover_min_interval_seconds = nan", "failover_min_interval_seconds = false",
    ):
        bad.write_text(f"[coord]\n{content}\n", encoding="utf-8")
        with pytest.raises(PortulaError, match=r"must be a number of seconds"):
            load_config(start_dir=repo, config_path=bad)
    for content in ("quota_check_seconds = 86400", "failover_min_interval_seconds = 86400"):
        bad.write_text(f"[coord]\n{content}\n", encoding="utf-8")
        load_config(start_dir=repo, config_path=bad)
