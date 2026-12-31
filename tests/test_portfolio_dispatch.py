"""Exercise portfolio ownership against org events and separate tracker ancestry inputs."""

from __future__ import annotations

import io
import json
import os
from pathlib import Path
import re
import subprocess
import sys

import pytest

from portula.cli import main as cli_main
from portula.config import load_config
from portula.store import BatonStore


_STRIP = ("PORTULA_", "CLAUDE_", "CODEX_", "AGY_", "ANTIGRAVITY_")
_ROOT = Path(__file__).resolve().parents[1]
_CHECKER = _ROOT / "scripts" / "check-mermaid-diagrams.py"
_REPORT = _ROOT / "docs" / "coordinator-work-tree.md"


def run_cli(argv: list[str], *, cwd: Path, state_dir: Path) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    env = {key: value for key, value in os.environ.items() if not key.startswith(_STRIP)}
    env["PORTULA_STATE_DIR"] = str(state_dir)
    code = cli_main(argv, stdin=io.StringIO(), stdout=out, stderr=err, env=env, cwd=cwd)
    return code, out.getvalue(), err.getvalue()


def run_json(argv: list[str], *, cwd: Path, state_dir: Path) -> dict[str, object]:
    args = argv if "--json" in argv else [*argv, "--json"]
    code, out, err = run_cli(args, cwd=cwd, state_dir=state_dir)
    assert code == 0, f"{argv} failed ({code}): {err}"
    assert err == ""
    value = json.loads(out)
    assert isinstance(value, dict)
    return value


def seed_portfolio(cwd: Path, state_dir: Path) -> BatonStore:
    store = BatonStore(load_config(start_dir=cwd, state_dir=str(state_dir)).roots)
    store.start_baton(
        name="portfolio",
        role="portfolio-coordinator",
        host="claude",
        session_id="portfolio-session",
        start_dir=cwd,
        status="active",
        now="2026-12-31T12:00:00Z",
    )
    return store


def register(
    cwd: Path,
    state_dir: Path,
    node_id: str,
    role: str,
    *,
    parent: str | None = None,
    project: str | None = "release-24",
    label: str | None = None,
) -> dict[str, object]:
    argv = ["org", "register", "--id", node_id, "--role", role]
    if parent is not None:
        argv.extend(("--parent", parent))
    if project is not None:
        argv.extend(("--project", project))
    if label is not None:
        argv.extend(("--label", label))
    result = run_json(argv, cwd=cwd, state_dir=state_dir)
    node = result["node"]
    assert isinstance(node, dict)
    return node


def update(cwd: Path, state_dir: Path, node_id: str, *options: str) -> dict[str, object]:
    result = run_json(["org", "update", node_id, *options], cwd=cwd, state_dir=state_dir)
    node = result["node"]
    assert isinstance(node, dict)
    return node


def done(cwd: Path, state_dir: Path, node_id: str, *options: str) -> dict[str, object]:
    result = run_json(["org", "done", node_id, *options], cwd=cwd, state_dir=state_dir)
    node = result["node"]
    assert isinstance(node, dict)
    return node


def snapshot(cwd: Path, state_dir: Path) -> tuple[dict[str, dict[str, object]], list[dict[str, object]]]:
    view = run_json(["org", "--all"], cwd=cwd, state_dir=state_dir)
    event_view = run_json(["org", "events"], cwd=cwd, state_dir=state_dir)
    nodes, events = view["nodes"], event_view["events"]
    assert isinstance(nodes, list) and isinstance(events, list)
    return {str(node["node_id"]): node for node in nodes}, events


def write_tracker(path: Path, parents: dict[str, str | None], kinds: dict[str, str]) -> Path:
    path.write_text(json.dumps({"parents": parents, "kinds": kinds}, indent=2), encoding="utf-8")
    return path


def read_tracker(path: Path) -> dict[str, object]:
    value = json.loads(path.read_text(encoding="utf-8"))
    assert isinstance(value, dict)
    return value


def children(tree: dict[str, object], parent: str, active: set[str]) -> set[str]:
    parents = tree["parents"]
    assert isinstance(parents, dict)
    return {unit for unit, parent_id in parents.items() if parent_id == parent and unit in active}


def planned_epic_scopes(tree: dict[str, object], active: set[str]) -> set[str]:
    parents, kinds = tree["parents"], tree["kinds"]
    assert isinstance(parents, dict) and isinstance(kinds, dict)
    planned: set[str] = set()
    for parent in parents:
        immediate = children(tree, parent, active)
        epics = {unit for unit in immediate if kinds[unit] == "epic"}
        if len(immediate) >= 2:
            planned.update(epics)
    return planned


def runtime_epic_scopes(nodes: dict[str, dict[str, object]]) -> set[str]:
    return {
        node_id.removeprefix("epic:")
        for node_id, node in nodes.items()
        if node["role"] == "epic-coordinator" and node["status"] in ("active", "waiting")
    }


def forks(events: list[dict[str, object]], node_id: str) -> list[dict[str, object]]:
    return [event for event in events if event.get("event_type") == "fiber.fork" and event.get("node_id") == node_id]


def reported_coordinator_counts() -> dict[str, int]:
    report = _REPORT.read_text(encoding="utf-8")
    section = report.split("## Coordinator counts\n", maxsplit=1)[1].split("\n## ", maxsplit=1)[0]
    rows = [line for line in section.splitlines() if line.startswith("|")]
    result = {}
    for row in rows[2:]:
        cells = [cell.strip() for cell in row.strip("|").split("|")]
        count = re.match(r"\d+", cells[2])
        assert count is not None
        result[cells[0]] = int(count.group())
    return result


def assert_tracker_tree_unchanged(before: dict[str, object], after: dict[str, object]) -> None:
    assert after["parents"] == before["parents"]
    assert after["kinds"] == before["kinds"]


@pytest.mark.parametrize("role", ["leaf-worker", "reviewer"])
@pytest.mark.parametrize("operation", ["register", "reparent"])
def test_active_portfolio_does_not_register_leaf_or_reviewer_as_child(
    tmp_path: Path, role: str, operation: str
) -> None:
    state_dir = tmp_path / "state"
    seed_portfolio(tmp_path, state_dir)
    node_id = f"{role}:direct"
    if operation == "register":
        argv = ["org", "register", "--id", node_id, "--role", role,
                "--parent", "baton:portfolio", "--project", "release-24", "--json"]
    else:
        register(tmp_path, state_dir, "project:release-24", "project-coordinator", parent="baton:portfolio")
        register(tmp_path, state_dir, node_id, role, parent="project:release-24")
        argv = ["org", "update", node_id, "--parent", "baton:portfolio", "--json"]
    before = run_json(["org", "events"], cwd=tmp_path, state_dir=state_dir)

    code, out, err = run_cli(argv, cwd=tmp_path, state_dir=state_dir)

    assert code == 1
    assert out == ""
    assert "portfolio coordinator may dispatch only to project-coordinator" in err
    after = run_json(["org", "events"], cwd=tmp_path, state_dir=state_dir)
    assert after["head_seq"] == before["head_seq"]
    events = after["events"]
    assert isinstance(events, list)
    if operation == "register":
        assert all(event.get("node_id") != node_id for event in events)


def test_standalone_project_coordinator_keeps_direct_leaf_routing(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    store = BatonStore(load_config(start_dir=tmp_path, state_dir=str(state_dir)).roots)
    store.start_baton(
        name="standalone",
        role="project-coordinator",
        host="claude",
        session_id="standalone-session",
        start_dir=tmp_path,
        status="active",
        now="2026-12-31T12:00:00Z",
    )

    worker = register(tmp_path, state_dir, "worker:T1", "leaf-worker", parent="baton:standalone")

    assert worker["parent_node_id"] == "baton:standalone"
    assert worker["role"] == "leaf-worker"


def test_c1_single_epic_is_carried_by_project_coordinator(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    seed_portfolio(tmp_path, state_dir)
    tracker_path = write_tracker(
        tmp_path / "tracker.json",
        {"P": None, "A": "P", "A1": "A", "A2": "A"},
        {"P": "project", "A": "epic", "A1": "ticket", "A2": "ticket"},
    )
    tree_before = read_tracker(tracker_path)
    register(tmp_path, state_dir, "project:release-24", "project-coordinator", parent="baton:portfolio")
    register(tmp_path, state_dir, "worker:A1", "leaf-worker", parent="project:release-24", label="A1")
    register(tmp_path, state_dir, "reviewer:A1", "reviewer", parent="worker:A1", label="A1 review")
    register(tmp_path, state_dir, "worker:A2", "leaf-worker", parent="project:release-24", label="A2")
    register(tmp_path, state_dir, "reviewer:A2", "reviewer", parent="worker:A2", label="A2 review")

    nodes, events = snapshot(tmp_path, state_dir)
    live = {node_id: node for node_id, node in nodes.items() if node["status"] in ("active", "waiting")}
    assert runtime_epic_scopes(live) == planned_epic_scopes(tree_before, {"A", "A1", "A2"}) == set()
    assert live["worker:A1"]["parent_node_id"] == "project:release-24"
    assert live["worker:A2"]["parent_node_id"] == "project:release-24"
    assert live["reviewer:A1"]["parent_node_id"] == "worker:A1"
    assert live["reviewer:A2"]["parent_node_id"] == "worker:A2"
    assert len(forks(events, "worker:A1")) == len(forks(events, "worker:A2")) == 1
    assert children(tree_before, "P", {"A"}) == {"A"}
    assert read_tracker(tracker_path) == tree_before


@pytest.mark.parametrize("block_reason", ["routing unavailable", "quota exhausted"])
def test_c2_c3_c6_c7_expansion_and_short_circuit_keep_worker_identity(
    tmp_path: Path, block_reason: str
) -> None:
    state_dir = tmp_path / "state"
    seed_portfolio(tmp_path, state_dir)
    tracker_path = write_tracker(
        tmp_path / "tracker.json",
        {"P": None, "A": "P", "B": "P", "A1": "A", "A2": "A"},
        {"P": "project", "A": "epic", "B": "ticket", "A1": "ticket", "A2": "ticket"},
    )
    tree_before = read_tracker(tracker_path)
    register(tmp_path, state_dir, "project:release-24", "project-coordinator", parent="baton:portfolio")
    register(tmp_path, state_dir, "worker:A1", "leaf-worker", parent="project:release-24", label="A1")
    register(tmp_path, state_dir, "reviewer:A1", "reviewer", parent="worker:A1", label="A1 review")
    register(tmp_path, state_dir, "worker:A2", "leaf-worker", parent="project:release-24", label="A2")
    register(tmp_path, state_dir, "reviewer:A2", "reviewer", parent="worker:A2", label="A2 review")
    before_nodes, before_events = snapshot(tmp_path, state_dir)
    original_fibers = {node_id: before_nodes[node_id]["fiber_id"] for node_id in ("worker:A1", "worker:A2")}

    # B becomes active in the separate tracker input; a blocked route leaves one visible pending transfer.
    active = {"A", "A1", "A2", "B"}
    assert children(tree_before, "P", active) == {"A", "B"}
    plan_with_blocked_route = planned_epic_scopes(tree_before, active)
    assert plan_with_blocked_route == {"A"}
    update(tmp_path, state_dir, "worker:A1", "--label", f"A1 transfer pending to EA ({block_reason})")
    update(tmp_path, state_dir, "worker:A2", "--label", f"A2 transfer pending to EA ({block_reason})")
    blocked_nodes, blocked_events = snapshot(tmp_path, state_dir)
    assert "epic:A" not in blocked_nodes
    assert blocked_nodes["worker:A1"]["parent_node_id"] == "project:release-24"
    assert blocked_nodes["worker:A2"]["parent_node_id"] == "project:release-24"
    assert "pending to EA" in str(blocked_nodes["worker:A1"]["label"])
    assert all(len(forks(blocked_events, node_id)) == 1 for node_id in original_fibers)
    assert {node_id: blocked_nodes[node_id]["fiber_id"] for node_id in original_fibers} == original_fibers
    assert read_tracker(tracker_path) == tree_before

    register(tmp_path, state_dir, "epic:A", "epic-coordinator", parent="project:release-24", label="A")
    register(tmp_path, state_dir, "worker:B", "leaf-worker", parent="project:release-24", label="B")
    register(tmp_path, state_dir, "reviewer:B", "reviewer", parent="worker:B", label="B review")
    update(tmp_path, state_dir, "worker:A1", "--parent", "epic:A", "--label", "A1")
    update(tmp_path, state_dir, "worker:A2", "--parent", "epic:A", "--label", "A2")
    expanded_nodes, expanded_events = snapshot(tmp_path, state_dir)
    expanded_live = {
        node_id: node for node_id, node in expanded_nodes.items() if node["status"] in ("active", "waiting")
    }
    assert sum(node["role"] == "epic-coordinator" for node in expanded_live.values()) == 1
    assert runtime_epic_scopes(expanded_live) == plan_with_blocked_route
    assert expanded_live["epic:A"]["parent_node_id"] == "project:release-24"
    assert expanded_live["worker:B"]["parent_node_id"] == "project:release-24"
    assert expanded_live["worker:A1"]["parent_node_id"] == expanded_live["worker:A2"]["parent_node_id"] == "epic:A"
    assert expanded_live["reviewer:A1"]["parent_node_id"] == "worker:A1"
    assert expanded_live["reviewer:A2"]["parent_node_id"] == "worker:A2"
    assert expanded_live["reviewer:B"]["parent_node_id"] == "worker:B"
    assert {node_id: expanded_nodes[node_id]["fiber_id"] for node_id in original_fibers} == original_fibers
    assert all(len(forks(expanded_events, node_id)) == 1 for node_id in original_fibers)
    assert read_tracker(tracker_path) == tree_before
    assert len([node for node in expanded_live.values() if node["role"] == "epic-coordinator"]) == 1

    update(tmp_path, state_dir, "epic:A", "--status", "waiting")
    resumed_nodes, resumed_events = snapshot(tmp_path, state_dir)
    update(tmp_path, state_dir, "epic:A", "--status", "active")
    resumed_nodes, resumed_events = snapshot(tmp_path, state_dir)
    resumed_live = {
        node_id: node for node_id, node in resumed_nodes.items() if node["status"] in ("active", "waiting")
    }
    assert sum(node["role"] == "epic-coordinator" for node in resumed_live.values()) == 1
    assert {node_id: resumed_nodes[node_id]["fiber_id"] for node_id in original_fibers} == original_fibers
    assert all(len(forks(resumed_events, node_id)) == 1 for node_id in original_fibers)
    assert read_tracker(tracker_path) == tree_before

    done(tmp_path, state_dir, "worker:B", "--outcome", "completed")
    done(tmp_path, state_dir, "epic:A", "--outcome", "completed")
    update(tmp_path, state_dir, "worker:A1", "--parent", "project:release-24")
    update(tmp_path, state_dir, "worker:A2", "--parent", "project:release-24")
    active.remove("B")
    short_nodes, short_events = snapshot(tmp_path, state_dir)
    short_live = {node_id: node for node_id, node in short_nodes.items() if node["status"] in ("active", "waiting")}
    assert sum(node["role"] == "epic-coordinator" for node in short_live.values()) == 0
    assert short_nodes["worker:A1"]["parent_node_id"] == "project:release-24"
    assert short_nodes["worker:A2"]["parent_node_id"] == "project:release-24"
    assert short_nodes["reviewer:A1"]["parent_node_id"] == "worker:A1"
    assert short_nodes["reviewer:A2"]["parent_node_id"] == "worker:A2"
    assert {node_id: short_nodes[node_id]["fiber_id"] for node_id in original_fibers} == original_fibers
    assert all(len(forks(short_events, node_id)) == 1 for node_id in original_fibers)
    assert runtime_epic_scopes(short_live) == planned_epic_scopes(tree_before, active) == set()
    assert read_tracker(tracker_path) == tree_before
    assert len(forks(before_events, "worker:A1")) == 1


def test_c4_two_real_epics_get_one_coordinator_each(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    seed_portfolio(tmp_path, state_dir)
    tracker_path = write_tracker(
        tmp_path / "tracker.json",
        {"P": None, "A": "P", "B": "P", "A1": "A", "B1": "B"},
        {"P": "project", "A": "epic", "B": "epic", "A1": "ticket", "B1": "ticket"},
    )
    tree = read_tracker(tracker_path)
    register(tmp_path, state_dir, "project:release-24", "project-coordinator", parent="baton:portfolio")
    register(tmp_path, state_dir, "epic:A", "epic-coordinator", parent="project:release-24", label="A")
    register(tmp_path, state_dir, "epic:B", "epic-coordinator", parent="project:release-24", label="B")
    register(tmp_path, state_dir, "worker:A1", "leaf-worker", parent="epic:A", label="A1")
    register(tmp_path, state_dir, "worker:B1", "leaf-worker", parent="epic:B", label="B1")

    nodes, _events = snapshot(tmp_path, state_dir)
    active = {node_id: node for node_id, node in nodes.items() if node["status"] in ("active", "waiting")}
    epics = {node_id for node_id, node in active.items() if node["role"] == "epic-coordinator"}
    assert epics == {"epic:A", "epic:B"}
    assert runtime_epic_scopes(active) == planned_epic_scopes(tree, {"A", "B", "A1", "B1"})
    assert active["epic:A"]["parent_node_id"] == active["epic:B"]["parent_node_id"] == "project:release-24"
    assert active["worker:A1"]["parent_node_id"] == "epic:A"
    assert active["worker:B1"]["parent_node_id"] == "epic:B"
    assert children(tree, "P", {"A", "B"}) == {"A", "B"}


@pytest.mark.parametrize("ticket_count", [2, 7])
def test_c5_standalone_tickets_never_get_epic_coordinators(tmp_path: Path, ticket_count: int) -> None:
    state_dir = tmp_path / "state"
    seed_portfolio(tmp_path, state_dir)
    units = {f"T{index}" for index in range(ticket_count)}
    parents = {"P": None, **{ticket: "P" for ticket in units}}
    kinds = {"P": "project", **{ticket: "ticket" for ticket in units}}
    tracker_path = write_tracker(tmp_path / "tracker.json", parents, kinds)
    tree = read_tracker(tracker_path)
    register(tmp_path, state_dir, "project:release-24", "project-coordinator", parent="baton:portfolio")
    for ticket in sorted(units):
        register(tmp_path, state_dir, f"worker:{ticket}", "leaf-worker", parent="project:release-24", label=ticket)
        register(tmp_path, state_dir, f"reviewer:{ticket}", "reviewer", parent=f"worker:{ticket}", label=f"{ticket} review")

    nodes, _events = snapshot(tmp_path, state_dir)
    active = {node_id: node for node_id, node in nodes.items() if node["status"] in ("active", "waiting")}
    assert runtime_epic_scopes(active) == planned_epic_scopes(tree, units) == set()
    assert {node_id for node_id, node in active.items() if node["role"] == "leaf-worker"} == {
        f"worker:{ticket}" for ticket in units
    }
    assert all(active[f"worker:{ticket}"]["parent_node_id"] == "project:release-24" for ticket in units)
    assert all(active[f"reviewer:{ticket}"]["parent_node_id"] == f"worker:{ticket}" for ticket in units)
    assert children(tree, "P", units) == units


def test_c8_distinct_project_keeps_its_own_owner_after_similar_project_is_done(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    seed_portfolio(tmp_path, state_dir)
    first_tree = write_tracker(
        tmp_path / "first-tracker.json", {"P1": None, "T1": "P1"}, {"P1": "project", "T1": "ticket"}
    )
    second_tree = write_tracker(
        tmp_path / "second-tracker.json", {"P2": None, "T2": "P2"}, {"P2": "project", "T2": "ticket"}
    )
    first = read_tracker(first_tree)
    second = read_tracker(second_tree)
    register(tmp_path, state_dir, "project:alpha-ui", "project-coordinator", parent="baton:portfolio", project="alpha-ui")
    register(tmp_path, state_dir, "worker:T1", "leaf-worker", parent="project:alpha-ui", project="alpha-ui", label="T1")
    done(tmp_path, state_dir, "project:alpha-ui", "--outcome", "completed")
    register(tmp_path, state_dir, "project:alpha-ui-help", "project-coordinator", parent="baton:portfolio", project="alpha-ui-help")
    register(tmp_path, state_dir, "worker:T2", "leaf-worker", parent="project:alpha-ui-help", project="alpha-ui-help", label="T2")

    nodes, _events = snapshot(tmp_path, state_dir)
    assert nodes["project:alpha-ui"]["status"] == "done"
    assert nodes["project:alpha-ui-help"]["status"] == "active"
    assert nodes["project:alpha-ui"]["node_id"] != nodes["project:alpha-ui-help"]["node_id"]
    assert nodes["worker:T1"]["parent_node_id"] == "project:alpha-ui"
    assert nodes["worker:T2"]["parent_node_id"] == "project:alpha-ui-help"
    assert nodes["worker:T1"]["project"] == "alpha-ui"
    assert nodes["worker:T2"]["project"] == "alpha-ui-help"
    assert read_tracker(first_tree) == first
    assert read_tracker(second_tree) == second


def test_nested_n0_to_n5_counts_immediate_children_and_preserves_ancestry(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    seed_portfolio(tmp_path, state_dir)
    tracker_path = write_tracker(
        tmp_path / "tracker.json",
        {"P": None, "A": "P", "B": "P", "S": "A", "S1": "S", "S1a": "S1",
         "S2": "S", "S3": "S", "A3": "A"},
        {"P": "project", "A": "epic", "B": "ticket", "S": "epic", "S1": "ticket",
         "S1a": "ticket", "S2": "ticket", "S3": "ticket", "A3": "ticket"},
    )
    tree = read_tracker(tracker_path)
    active = {"A", "S", "S1", "S1a", "S2", "S3"}
    assert children(tree, "P", active) == {"A"}
    assert children(tree, "A", active) == {"S"}
    assert len(children(tree, "S", active) | children(tree, "S1", active)) == 4

    register(tmp_path, state_dir, "project:release-24", "project-coordinator", parent="baton:portfolio")
    for ticket in ("S1", "S2", "S3"):
        register(tmp_path, state_dir, f"worker:{ticket}", "leaf-worker", parent="project:release-24", label=ticket)
        register(tmp_path, state_dir, f"reviewer:{ticket}", "reviewer", parent=f"worker:{ticket}", label=f"{ticket} review")
    n0, n0_events = snapshot(tmp_path, state_dir)
    assert runtime_epic_scopes(n0) == planned_epic_scopes(tree, active) == set()
    initial_worker_fibers = {f"worker:{ticket}": n0[f"worker:{ticket}"]["fiber_id"] for ticket in ("S1", "S2", "S3")}

    active.add("B")
    assert children(tree, "P", active) == {"A", "B"}
    assert children(tree, "A", active) == {"S"}
    register(tmp_path, state_dir, "epic:A", "epic-coordinator", parent="project:release-24", label="A")
    register(tmp_path, state_dir, "worker:B", "leaf-worker", parent="project:release-24", label="B")
    for ticket in ("S1", "S2", "S3"):
        update(tmp_path, state_dir, f"worker:{ticket}", "--parent", "epic:A")
    n1, n1_events = snapshot(tmp_path, state_dir)
    assert runtime_epic_scopes(n1) == planned_epic_scopes(tree, active) == {"A"}
    assert all(n1[f"worker:{ticket}"]["parent_node_id"] == "epic:A" for ticket in ("S1", "S2", "S3"))
    assert all(len(forks(n1_events, node_id)) == 1 for node_id in initial_worker_fibers)

    active.add("A3")
    assert children(tree, "A", active) == {"S", "A3"}
    register(tmp_path, state_dir, "epic:S", "epic-coordinator", parent="epic:A", label="S")
    register(tmp_path, state_dir, "worker:A3", "leaf-worker", parent="epic:A", label="A3")
    register(tmp_path, state_dir, "reviewer:A3", "reviewer", parent="worker:A3", label="A3 review")
    for ticket in ("S1", "S2", "S3"):
        update(tmp_path, state_dir, f"worker:{ticket}", "--parent", "epic:S")
    n2, n2_events = snapshot(tmp_path, state_dir)
    assert {node_id for node_id, node in n2.items() if node["role"] == "epic-coordinator" and node["status"] == "active"} == {
        "epic:A", "epic:S"
    }
    assert n2["worker:A3"]["parent_node_id"] == "epic:A"
    assert runtime_epic_scopes(n2) == planned_epic_scopes(tree, active) == {"A", "S"}
    assert all(n2[f"worker:{ticket}"]["parent_node_id"] == "epic:S" for ticket in ("S1", "S2", "S3"))
    assert {node_id: n2[node_id]["fiber_id"] for node_id in initial_worker_fibers} == initial_worker_fibers
    assert all(len(forks(n2_events, node_id)) == 1 for node_id in initial_worker_fibers)

    update(tmp_path, state_dir, "epic:A", "--status", "waiting")
    update(tmp_path, state_dir, "epic:S", "--status", "waiting")
    update(tmp_path, state_dir, "epic:A", "--status", "active")
    update(tmp_path, state_dir, "epic:S", "--status", "active")
    n3, n3_events = snapshot(tmp_path, state_dir)
    assert {node_id for node_id, node in n3.items() if node["role"] == "epic-coordinator" and node["status"] == "active"} == {
        "epic:A", "epic:S"
    }
    assert {node_id: n3[node_id]["fiber_id"] for node_id in initial_worker_fibers} == initial_worker_fibers
    assert runtime_epic_scopes(n3) == planned_epic_scopes(tree, active) == {"A", "S"}
    assert all(len(forks(n3_events, node_id)) == 1 for node_id in initial_worker_fibers)

    active -= {"S", "S1", "S1a", "S2", "S3"}
    assert children(tree, "A", active) == {"A3"}
    done(tmp_path, state_dir, "epic:S", "--recursive", "--outcome", "completed")
    n4, n4_events = snapshot(tmp_path, state_dir)
    assert runtime_epic_scopes(n4) == planned_epic_scopes(tree, active) == {"A"}
    assert all(len(forks(n4_events, node_id)) == 1 for node_id in initial_worker_fibers)

    active.remove("B")
    assert children(tree, "P", active) == {"A"}
    done(tmp_path, state_dir, "worker:B", "--outcome", "completed")
    done(tmp_path, state_dir, "epic:A", "--outcome", "completed")
    update(tmp_path, state_dir, "worker:A3", "--parent", "project:release-24")
    n5, n5_events = snapshot(tmp_path, state_dir)
    assert runtime_epic_scopes(n5) == planned_epic_scopes(tree, active) == set()
    assert n5["worker:A3"]["parent_node_id"] == "project:release-24"
    assert n5["reviewer:A3"]["parent_node_id"] == "worker:A3"
    assert all(len(forks(n5_events, node_id)) == 1 for node_id in initial_worker_fibers)
    assert read_tracker(tracker_path) == tree
    assert_tracker_tree_unchanged(tree, read_tracker(tracker_path))
    assert len(forks(n0_events, "worker:S1")) == len(forks(n1_events, "worker:S1")) == 1
    assert len(forks(n2_events, "worker:S1")) == len(forks(n3_events, "worker:S1")) == 1


def test_report_count_table_matches_immediate_child_scenarios() -> None:
    flat = {
        "parents": {"P": None, "A": "P", "B": "P", "A1": "A", "A2": "A"},
        "kinds": {"P": "project", "A": "epic", "B": "ticket", "A1": "ticket", "A2": "ticket"},
    }
    nested = {
        "parents": {"P": None, "A": "P", "B": "P", "S": "A", "S1": "S", "S1a": "S1",
                     "S2": "S", "S3": "S", "A3": "A"},
        "kinds": {"P": "project", "A": "epic", "B": "ticket", "S": "epic", "S1": "ticket",
                  "S1a": "ticket", "S2": "ticket", "S3": "ticket", "A3": "ticket"},
    }
    flat_only_a = {"A", "A1", "A2"}
    flat_a_and_b = flat_only_a | {"B"}
    nested_n0 = {"A", "S", "S1", "S1a", "S2", "S3"}
    nested_n1 = nested_n0 | {"B"}
    nested_n2 = nested_n1 | {"A3"}
    nested_n4 = nested_n2 - {"S", "S1", "S1a", "S2", "S3"}
    expected = {
        "0": len(planned_epic_scopes(flat, flat_only_a)),
        "1": len(planned_epic_scopes(flat, flat_a_and_b)),
        "2": len(planned_epic_scopes(flat, flat_a_and_b)),
        "3": len(planned_epic_scopes(flat, flat_only_a)),
        "N0": len(planned_epic_scopes(nested, nested_n0)),
        "N1": len(planned_epic_scopes(nested, nested_n1)),
        "N2": len(planned_epic_scopes(nested, nested_n2)),
        "N3": len(planned_epic_scopes(nested, nested_n2)),
        "N4": len(planned_epic_scopes(nested, nested_n4)),
        "N5": len(planned_epic_scopes(nested, nested_n4 - {"B"})),
    }
    assert reported_coordinator_counts() == expected


def test_diagram_checker_accepts_shipped_report_and_rejects_structural_errors(tmp_path: Path) -> None:
    good = subprocess.run(
        [sys.executable, str(_CHECKER), str(_REPORT)],
        check=False,
        capture_output=True,
        text=True,
    )
    assert good.returncode == 0, good.stderr + good.stdout
    assert good.stderr == ""
    assert good.stdout.startswith("blocks checked: 7; stable IDs: ")
    assert good.stdout.endswith("; errors: 0\n")

    missing_legend = tmp_path / "missing-legend.md"
    missing_legend.write_text("# Example\n\n```mermaid\nflowchart TB\n  A --> B\n```\n", encoding="utf-8")
    invalid = subprocess.run(
        [sys.executable, str(_CHECKER), str(missing_legend)],
        check=False,
        capture_output=True,
        text=True,
    )
    assert invalid.returncode == 1
    assert "legend" in invalid.stdout


def test_diagram_checker_rejects_counts_table_ids_not_in_nested_diagram(tmp_path: Path) -> None:
    document = _REPORT.read_text(encoding="utf-8")
    document = document.replace(
        "| N2 | Ticket A3 opens under A |",
        "| N2 | Ticket A2 opens under A |",
    ).replace(
        "| N5 | B's pull request merges | 0 | −1 (short circuit; A3 re-parented to PC) |",
        "| N5 | B's pull request merges | 0 | −1 (short circuit; A2 re-parented to PC) |",
    )
    report = tmp_path / "counts-table-id-mismatch.md"
    report.write_text(document, encoding="utf-8")

    result = subprocess.run(
        [sys.executable, str(_CHECKER), str(report)],
        check=False,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 1, result.stderr + result.stdout
    assert "N2 table references IDs absent from its diagram: ['A2']" in result.stdout
    assert "N5 table references IDs absent from its diagram: ['A2']" in result.stdout


def test_diagram_checker_rejects_mixed_panels_unclosed_blocks_and_conflicting_ids(tmp_path: Path) -> None:
    legend = """## Legend
- Solid arrow `-->`: contains. It is the tracker ancestry. It is unlabelled.
- Dashed arrow `-.->` with a label: manages or dispatches. It is the runtime ownership.
- Square box: a ticket or a worker. Double-square box `[[ ]]`: a coordinator. Stadium box `([ ])`: an epic.
- The same ID (for example `A`, `A1`, `WB`) names the same unit in every panel.
"""
    cases = {
        "mixed.md": (
            legend + '\n```mermaid\nflowchart TB\n A["A"] --> B["B"]\n B -.->|"manages"| C["C"]\n```\n',
            "one panel mixes solid contains and dashed manages edges",
        ),
        "unclosed.md": (legend + "\n```mermaid\nflowchart TB\n A --> B\n", "mermaid fence never closed"),
        "conflict.md": (
            legend + '\n```mermaid\nflowchart TB\n A["A first"] --> B["B"]\n```\n'
            + '```mermaid\nflowchart TB\n A["A second"] -.->|"manages"| B["B"]\n```\n',
            "stable ID A has conflicting labels",
        ),
    }
    for name, (document, expected) in cases.items():
        path = tmp_path / name
        path.write_text(document, encoding="utf-8")
        result = subprocess.run(
            [sys.executable, str(_CHECKER), str(path)],
            check=False,
            capture_output=True,
            text=True,
        )
        assert result.returncode == 1
        assert expected in result.stdout
