"""Exercise the ownership checker with tracker snapshots and public org event exports."""

import json
import subprocess
import sys
from pathlib import Path

import pytest

from test_portfolio_dispatch import done, register, run_cli, run_json, seed_portfolio, update


class Scenario:
    def __init__(self, folder):
        self.folder = folder
        self.state = folder / "state"
        self.portfolio = "baton:portfolio"
        seed_portfolio(folder, self.state)
        self.parents = {"P": None}
        self.kinds = {"P": "project"}
        self.active = {"P"}
        self.bindings = {}
        self.previous = {}
        self.previous_bindings = {}
        self.checkpoint = 0
        self.add("PC", "project-coordinator", "P", self.portfolio)

    def unit(self, name, kind, parent):
        self.parents[name] = parent
        self.kinds[name] = kind
        self.active.add(name)

    def add(self, node, role, scope, parent, **identity):
        self.bindings[node] = scope
        project = scope
        while self.parents[project] is not None:
            project = self.parents[project]
        if role in ("project-coordinator", "epic-coordinator", "leaf-worker", "reviewer"):
            identity.setdefault("host", "claude")
            identity.setdefault("session_id", f"session-{node}")
            if role in ("leaf-worker", "reviewer"):
                identity.setdefault("agent_id", f"agent-{node}")
        register(self.folder, self.state, node, role, parent=parent, project=project, **identity)

    def dispatch(self, ticket, parent):
        self.add("W" + ticket, "leaf-worker", ticket, parent)
        self.add("R" + ticket, "reviewer", ticket, "W" + ticket)

    def move(self, node, *options):
        update(self.folder, self.state, node, *options)

    def finish(self, node):
        done(self.folder, self.state, node, "--recursive", "--outcome", "completed")

    def events(self):
        return run_json(["org", "events"], cwd=self.folder, state_dir=self.state)

    def remember(self):
        self.previous = dict(self.parents)
        self.previous_bindings = dict(self.bindings)
        self.checkpoint = self.events()["head_seq"]

    def check(self, events=None):
        tracker = dict(portfolio=self.portfolio, parents=self.parents, kinds=self.kinds,
                       active=sorted(self.active), bindings=self.bindings,
                       previous_parents=self.previous, previous_bindings=self.previous_bindings, checkpoint=self.checkpoint)
        for name, obj in (("tracker", tracker), ("events", events or self.events())):
            (self.folder / (name + ".json")).write_text(json.dumps(obj), encoding="utf-8")
        return run_cli(["org", "check-ownership", "--tracker", "tracker.json", "--events", "events.json",
                        "--json"], cwd=self.folder, state_dir=self.state)


def test_x1_standalone_ticket_coordinator(tmp_path):
    scenario = Scenario(tmp_path)
    scenario.unit("B", "ticket", "P")
    scenario.add("EB", "epic-coordinator", "B", "PC")
    code, out, err = scenario.check()
    assert code == 1, (code, out, err)
    print("X1", err.strip())
    assert "B: ticket has epic coordinator EB" in err


def flat(s):
    s.unit("A", "epic", "P")
    for ticket in ("A1", "A2"):
        s.unit(ticket, "ticket", "A")
        s.dispatch(ticket, "PC")
    s.remember()


def expand(s):
    s.unit("B", "ticket", "P")
    s.dispatch("B", "PC")
    s.add("EA", "epic-coordinator", "A", "PC")
    for ticket in ("A1", "A2"):
        s.move("W" + ticket, "--parent", "EA")


def nested(s, step):
    for unit, kind, parent in (("A", "epic", "P"), ("S", "epic", "A"),
                               ("S1a", "ticket", "S1"), ("S1", "ticket", "S"),
                               ("S2", "ticket", "S"), ("S3", "ticket", "S")):
        s.unit(unit, kind, parent)
    workers = ["WS1", "WS2", "WS3"]
    for ticket in ("S1", "S2", "S3"):
        s.dispatch(ticket, "PC")
    s.remember()
    if step == 0:
        return
    s.unit("B", "ticket", "P")
    s.dispatch("B", "PC")
    s.add("EA", "epic-coordinator", "A", "PC")
    for node in workers:
        s.move(node, "--parent", "EA")
    if step == 1:
        return
    s.remember()
    s.unit("A3", "ticket", "A")
    s.dispatch("A3", "EA")
    s.add("ES", "epic-coordinator", "S", "EA")
    for node in workers:
        s.move(node, "--parent", "ES")
    if step == 2:
        return
    s.remember()
    for status in ("waiting", "active"):
        s.move("ES", "--status", status)
    if step == 3:
        return
    s.finish("ES")
    s.active -= {"S", "S1", "S2", "S3", "S1a"}
    if step == 4:
        return
    s.remember()
    s.move("WA3", "--parent", "PC")
    s.finish("WB")
    s.finish("EA")
    s.active.remove("B")


def check_report(s, step, report=None):
    root = Path(__file__).resolve().parents[1]
    return subprocess.run(
        [sys.executable, "-I", "-S", str(root / "scripts" / "check-mermaid-diagrams.py"),
         str(report or root / "docs" / "coordinator-work-tree.md"), "--step", step,
         "--events", str(s.folder / "events.json"), "--tracker", str(s.folder / "tracker.json")],
        capture_output=True, text=True, check=False,
    )


def good(s, case):
    code, out, err = s.check()
    assert code == 0, (code, out, err)
    result = json.loads(out)
    print(case, json.dumps(result, sort_keys=True))
    report_step = {"C1": "0", "C2": "1", "C6": "2", "C3": "3"}.get(case)
    if case.startswith("N") or report_step is not None:
        report = check_report(s, report_step or case)
        assert report.returncode == 0, report.stdout + report.stderr
        print(report.stdout.strip())
    return result


@pytest.mark.parametrize(("case", "expected"), [
    ("C1", {}), ("C2", {"A": "EA"}), ("C3", {}), ("C4", {"A": "EA", "B": "EB"}),
    ("C5", {}), ("C6", {"A": "EA"}), ("C7", {}), ("C8", {}),
])
def test_controls(tmp_path, case, expected):
    s = Scenario(tmp_path)
    if case == "C5":
        for i in range(7):
            ticket = f"T{i}"
            s.unit(ticket, "ticket", "P")
            s.dispatch(ticket, "PC")
            if i == 1:
                assert good(s, "two tickets")["epics"] == {}
    elif case == "C8":
        s.unit("T1", "ticket", "P")
        s.dispatch("T1", "PC")
        s.remember()
        s.unit("P2", "project", None)
        s.add("PC2", "project-coordinator", "P2", s.portfolio)
        s.unit("T2", "ticket", "P2")
        s.dispatch("T2", "PC2")
    else:
        flat(s)
        if case == "C7":
            s.unit("B", "ticket", "P")
            for node in ("WA1", "WA2"):
                s.move(node, "--label", "transfer pending to A (quota exhausted)")
        elif case != "C1":
            expand(s)
            if case == "C3":
                s.remember()
                for node in ("WA1", "WA2"):
                    s.move(node, "--parent", "PC")
                s.finish("EA")
                s.finish("WB")
                s.active.remove("B")
            elif case == "C4":
                s.finish("WB")
                s.kinds["B"] = "epic"
                s.add("EB", "epic-coordinator", "B", "PC")
                s.unit("B1", "ticket", "B")
                s.dispatch("B1", "EB")
            elif case == "C6":
                s.remember()
                s.move("EA", "--status", "waiting")
                assert good(s, "waiting")["epics"] == expected
                s.move("EA", "--status", "active")

    result = good(s, case)
    assert result["epics"] == expected
    if case == "C1":
        # Same stable IDs and valid Mermaid, wrong numeric claim.
        report = tmp_path / "wrong.md"
        shipped = Path(__file__).resolve().parents[1] / "docs" / "coordinator-work-tree.md"
        report.write_text(shipped.read_text(encoding="utf-8").replace(
            "| 0 | Release 2.4 has epic A only | 0 |", "| 0 | Release 2.4 has epic A only | 1 |"
        ), encoding="utf-8")
        mismatch = check_report(s, "0", report)
        assert mismatch.returncode == 1
        assert "ownership check found 0" in mismatch.stdout
    if case == "C6":
        assert good(s, "replay") == result
    if case == "C7":
        assert result["pending"] == {"WA1": "A", "WA2": "A"}
        s.move("WA1", "--label", "A1")
        assert s.check()[0] == 1
    if case == "C8":
        assert result["owners"]["T1"] == "PC"
        assert result["owners"]["T2"] == "PC2"

    # Challenge the same snapshot with one incorrect ownership operation.
    if case in ("C1", "C3"):
        s.add("unneeded", "epic-coordinator", "A", "PC")
    elif case in ("C2", "C4", "C6"):
        s.move("WA1", "--parent", "PC")
    elif case == "C5":
        s.add("unneeded", "epic-coordinator", "T0", "PC")
    elif case == "C8":
        s.move("WT2", "--parent", "PC")
    assert s.check()[0] == 1


def test_c6_resume_keeps_epic_coordinator_identity(tmp_path):
    s = Scenario(tmp_path)
    flat(s)
    expand(s)
    s.remember()

    s.move("EA", "--status", "waiting")
    for worker in ("WA1", "WA2"):
        s.move(worker, "--parent", "PC")
    s.finish("EA")
    s.add("EA2", "epic-coordinator", "A", "PC")
    for worker in ("WA1", "WA2"):
        s.move(worker, "--parent", "EA2")

    code, out, err = s.check()
    print("C6 coordinator identity", err.strip() or out.strip())
    assert code == 1, (code, out, err)
    assert "A: in-flight epic coordinator changed from EA to EA2" in err


def test_c6_resume_keeps_claude_agent_identity_for_in_flight_worker(tmp_path):
    s = Scenario(tmp_path)
    s.unit("T", "ticket", "P")
    s.add("WT", "leaf-worker", "T", "PC", host="claude", session_id="root", agent_id="worker-a")
    s.add("RT", "reviewer", "T", "WT")
    s.remember()

    s.add("WT", "leaf-worker", "T", "PC", host="claude", session_id="root", agent_id="worker-b")
    worker_events = [event for event in s.events()["events"] if event["node_id"] == "WT"]
    assert {event["agent_id"] for event in worker_events} == {"worker-a", "worker-b"}
    assert {event["session_id"] for event in worker_events} == {"root"}

    code, out, err = s.check()
    print("C6 worker identity", err.strip() or out.strip())
    assert code == 1, (code, out, err)
    assert "WT: lost in-flight leaf-worker" in err


def test_c6_resume_keeps_project_coordinator_identity(tmp_path):
    s = Scenario(tmp_path)
    s.unit("T", "ticket", "P")
    s.dispatch("T", "PC")
    s.remember()

    s.move("PC", "--status", "done")
    s.add("PC2", "project-coordinator", "P", s.portfolio)
    s.move("WT", "--parent", "PC2")

    code, out, err = s.check()
    print("C6 project coordinator identity", err.strip() or out.strip())
    assert code == 1, (code, out, err)
    assert "P: in-flight project coordinator changed from PC to PC2" in err


def test_c6_resume_fails_closed_for_worker_missing_checkpoint_agent_id(tmp_path):
    s = Scenario(tmp_path)
    s.unit("T", "ticket", "P")
    s.add("WT", "leaf-worker", "T", "PC", host="claude", session_id="worker-root", agent_id=None)
    s.add("RT", "reviewer", "T", "WT")
    s.remember()

    s.add("WT", "leaf-worker", "T", "PC", host="claude", session_id="worker-root", agent_id="worker-a")

    code, out, err = s.check()
    print("C6 missing checkpoint worker identity", err.strip() or out.strip())
    assert code == 1, (code, out, err)
    assert "WT: in-flight leaf-worker identity indeterminate: checkpoint missing agent_id" in err


@pytest.mark.parametrize("missing_field", ["host", "session_id"])
def test_c6_resume_fails_closed_for_coordinator_missing_checkpoint_identity(tmp_path, missing_field):
    s = Scenario(tmp_path)
    s.unit("T", "ticket", "P")
    s.dispatch("T", "PC")
    s.remember()

    s.add("PC", "project-coordinator", "P", s.portfolio, host="claude", session_id="project-root")
    events = s.events()
    for event in events["events"]:
        if event["node_id"] == "PC" and event["seq"] <= s.checkpoint:
            event[missing_field] = None

    code, out, err = s.check(events)
    print("C6 missing checkpoint coordinator identity", err.strip() or out.strip())
    assert code == 1, (code, out, err)
    assert f"P: in-flight project coordinator identity indeterminate: checkpoint missing {missing_field}" in err


@pytest.mark.parametrize(("step", "expected", "owner"), [
    (0, {}, "PC"), (1, {"A": "EA"}, "EA"), (2, {"A": "EA", "S": "ES"}, "ES"),
    (3, {"A": "EA", "S": "ES"}, "ES"), (4, {"A": "EA"}, "EA"), (5, {}, "PC"),
], ids=[f"N{i}" for i in range(6)])
def test_nested(tmp_path, step, expected, owner):
    s = Scenario(tmp_path)
    nested(s, step)
    result = good(s, f"N{step}")
    assert result["epics"] == expected
    assert result["owners"]["S1" if step < 4 else "A3"] == owner

    if step in (0, 1):
        s.add("unneeded", "epic-coordinator", "S", owner)
    elif step in (2, 3):
        # A3 is still active. Removing ES and moving all of S's workers to EA
        # is forbidden even though each worker still has a live epic coordinator.
        for worker in ("WS1", "WS2", "WS3"):
            s.move(worker, "--parent", "EA")
        s.finish("ES")
    elif step == 4:
        s.move("WA3", "--parent", "PC")
    else:
        s.add("unneeded", "epic-coordinator", "A", "PC")
    assert s.check()[0] == 1


@pytest.mark.parametrize(("case", "message"), [
    ("X2", "A: redundant epic coordinator EA"),
    ("X3", "A2: tracker parent changed from A to P"),
    ("X4", "WA1: in-flight leaf-worker was relaunched"),
    ("X5", "A: multiple epic coordinators EA, EA2"),
    ("X6", "S: redundant epic coordinator ES"),
    ("X7", "WA1: portfolio may dispatch only a project coordinator"),
    ("X8", "WT2: parent PC is not live"),
])
def test_forbidden(tmp_path, case, message):
    s = Scenario(tmp_path)
    events = None
    if case == "X6":
        nested(s, 1)
        s.add("ES", "epic-coordinator", "S", "EA")
    else:
        flat(s)
        if case == "X2":
            s.add("EA", "epic-coordinator", "A", "PC")
        elif case == "X3":
            s.parents["A2"] = "P"
        elif case == "X4":
            expand(s)
            s.finish("WA1")
            s.add("replacement", "leaf-worker", "A1", "EA")
            s.add("new-review", "reviewer", "A1", "replacement")
        elif case == "X5":
            expand(s)
            s.add("EA2", "epic-coordinator", "A", "PC")
        elif case == "X7":
            # The register guard prevents creating this row locally. Audit a bad export.
            events = s.events()
            for event in events["events"]:
                if event["node_id"] == "WA1":
                    event["to_parent_node_id"] = s.portfolio
        elif case == "X8":
            s.finish("PC")
            s.active.clear()
            s.unit("P2", "project", None)
            s.add("PC2", "project-coordinator", "P2", s.portfolio)
            s.unit("T2", "ticket", "P2")
            s.dispatch("T2", "PC2")
            events = s.events()
            for event in events["events"]:
                if event["node_id"] == "WT2":
                    event["to_parent_node_id"] = "PC"

    code, out, err = s.check(events)
    print(case, err.strip())
    assert code == 1, (code, out, err)
    assert message in err


@pytest.mark.parametrize("reason", ["routing unavailable", "quota exhausted"])
def test_pending_short_circuit_keeps_existing_owner(tmp_path, reason):
    s = Scenario(tmp_path)
    flat(s)
    expand(s)
    s.remember()
    s.finish("WB")
    s.active.remove("B")
    for worker in ("WA1", "WA2"):
        s.move(worker, "--label", f"transfer pending to P ({reason})")
    result = good(s, "blocked short circuit")
    assert result["epics"] == {"A": "EA"}
    assert result["pending"] == {"WA1": "P", "WA2": "P"}
    s.move("WA2", "--label", "A2")
    assert s.check()[0] == 1


def test_checkpoint_rejects_replaced_reviewer(tmp_path):
    s = Scenario(tmp_path)
    flat(s)
    expand(s)
    s.finish("RA1")
    s.add("another-review", "reviewer", "A1", "WA1")
    code, _, err = s.check()
    assert code == 1
    assert "RA1: in-flight reviewer was relaunched" in err


def test_reactivating_same_worker_row_during_move_is_a_restart(tmp_path):
    s = Scenario(tmp_path)
    flat(s)
    expand(s)
    s.finish("WA1")
    s.move("WA1", "--status", "active")
    s.move("RA1", "--status", "active")
    code, _, err = s.check()
    assert code == 1, err
    assert "in-flight" in err


def test_rebinding_completed_project_after_checkpoint_is_reuse(tmp_path):
    s = Scenario(tmp_path)
    s.finish("PC")
    s.active.clear()
    s.remember()
    s.unit("P2", "project", None)
    s.move("PC", "--status", "active")
    s.bindings["PC"] = "P2"
    code, _, err = s.check()
    assert code == 1, err
    assert "PC: tracker binding changed from P to P2" in err
