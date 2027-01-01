"""Run one seeded portfolio ownership trial through portula's public CLI."""

from __future__ import annotations

import contextlib
import io
import json
import os
from pathlib import Path
import random
import re
import subprocess
import sys
import tempfile
from typing import Any


STRIP_PREFIXES = ("PORTULA_", "CLAUDE_", "CODEX_", "AGY_", "ANTIGRAVITY_")
_CLI_EXCEPTION_TEXT = re.compile(
    r"(?<![A-Za-z0-9_])(?:[A-Za-z_]\w*(?:Error|Exception|Warning)(?:Group)?|SystemExit|"
    r"KeyboardInterrupt|StopIteration)(?::|\b)"
)


def is_cli_refusal(code: int, stdout: str, stderr: str) -> bool:
    """Recognize one formatted CLI error, not an arbitrary failed process."""
    message = stderr[len("portula: "):-1] if stderr.startswith("portula: ") else ""
    return (
        code == 1
        and stdout == ""
        and stderr.startswith("portula: ")
        and stderr.endswith("\n")
        and len(stderr.splitlines()) == 1
        and _CLI_EXCEPTION_TEXT.search(message) is None
    )


def shuffled_mapping(values: dict[str, Any], rng: random.Random) -> dict[str, Any]:
    items = list(values.items())
    rng.shuffle(items)
    return dict(items)


class Trial:
    def __init__(self, root: Path, work: Path, state: Path, seed: int,
                 checker_root: Path) -> None:
        self.root = root
        self.work = work
        self.state = state
        self.seed = seed
        self.checker_root = checker_root
        self.portfolio = "PF"
        self.parents: dict[str, str | None] = {"P": None}
        self.kinds: dict[str, str] = {"P": "project"}
        self.active = {"P"}
        self.bindings: dict[str, str] = {}
        self.previous_parents: dict[str, str | None] = {}
        self.previous_bindings: dict[str, str] = {}
        self.checkpoint = 0
        self.commands: list[dict[str, object]] = []
        self.last_export_unchanged = False
        self.register("PF", "portfolio-coordinator", "P", None)
        self.add("PC", "project-coordinator", "P", "PF")

    def command(self, argv: list[str]) -> tuple[int, str, str]:
        from portula.cli import main

        stdout, stderr = io.StringIO(), io.StringIO()
        parser_stdout, parser_stderr = io.StringIO(), io.StringIO()
        env = {key: value for key, value in os.environ.items()
               if not key.startswith(STRIP_PREFIXES)}
        env["PORTULA_STATE_DIR"] = str(self.state)
        env["HOME"] = str(self.work / "home")
        env["XDG_CONFIG_HOME"] = str(self.work / "xdg-config")
        env["XDG_STATE_HOME"] = str(self.work / "xdg-state")
        with contextlib.redirect_stdout(parser_stdout), contextlib.redirect_stderr(parser_stderr):
            try:
                code = main([*argv, "--json"], stdin=io.StringIO(), stdout=stdout,
                            stderr=stderr, env=env, cwd=self.work)
            except SystemExit as exc:
                code = exc.code if isinstance(exc.code, int) else 1
        stdout.write(parser_stdout.getvalue())
        stderr.write(parser_stderr.getvalue())
        result = (int(code), stdout.getvalue(), stderr.getvalue())
        self.commands.append({"argv": argv, "code": result[0], "stdout": result[1], "stderr": result[2]})
        return result

    def public_command(self, argv: list[str]) -> tuple[int, str, str]:
        """Run the tested checkout's CLI in a child process and preserve its streams."""
        command = [sys.executable, "-m", "portula", *argv, "--json"]
        env = {key: value for key, value in os.environ.items()
               if not key.startswith(STRIP_PREFIXES)}
        env["PORTULA_STATE_DIR"] = str(self.state)
        env["HOME"] = str(self.work / "home")
        env["XDG_CONFIG_HOME"] = str(self.work / "xdg-config")
        env["XDG_STATE_HOME"] = str(self.work / "xdg-state")
        env["PYTHONPATH"] = str(self.root / "src")
        proc = subprocess.run(
            command,
            cwd=self.work,
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        result = (proc.returncode, proc.stdout, proc.stderr)
        self.commands.append({"argv": argv, "code": result[0], "stdout": result[1], "stderr": result[2]})
        return result

    def json_command(self, argv: list[str]) -> dict[str, Any]:
        code, out, err = self.command(argv)
        if code != 0:
            raise AssertionError(f"CLI setup failed: {argv!r} exit={code}\nstdout={out}\nstderr={err}")
        value = json.loads(out)
        if not isinstance(value, dict):
            raise AssertionError(f"CLI returned non-object JSON for {argv!r}: {out}")
        return value

    def register(
        self, node: str, role: str, scope: str, parent: str | None,
        *, host: str | None = None, session: str | None = None,
    ) -> dict[str, Any]:
        argv = ["org", "register", "--id", node, "--role", role, "--project", scope]
        if parent is not None:
            argv.extend(("--parent", parent))
        if host is not None:
            argv.extend(("--host", host, "--session-id", session or f"fake-{node}"))
            if role in {"leaf-worker", "reviewer"}:
                argv.extend(("--agent-id", f"agent-{node}"))
        return self.json_command(argv)["node"]

    def add(self, node: str, role: str, scope: str, parent: str | None) -> dict[str, Any]:
        self.bindings[node] = scope
        project = scope
        while self.parents.get(project) is not None:
            project = self.parents[project]
        return self.register(node, role, project, parent, host="claude")

    def unit(self, name: str, kind: str, parent: str, *, active: bool = True) -> None:
        self.parents[name] = parent
        self.kinds[name] = kind
        if active:
            self.active.add(name)

    def dispatch(self, ticket: str, parent: str) -> None:
        self.add("W" + ticket, "leaf-worker", ticket, parent)
        self.add("R" + ticket, "reviewer", ticket, "W" + ticket)

    def update(self, node: str, *options: str) -> dict[str, Any]:
        return self.json_command(["org", "update", node, *options])["node"]

    def finish(self, node: str) -> dict[str, Any]:
        return self.json_command(["org", "done", node, "--recursive", "--outcome", "completed"])["node"]

    def events(self) -> dict[str, Any]:
        return self.json_command(["org", "events"])

    def remember(self) -> None:
        self.previous_parents = dict(self.parents)
        self.previous_bindings = dict(self.bindings)
        self.checkpoint = int(self.events()["head_seq"])

    def tracker(self) -> dict[str, Any]:
        rng = random.Random(self.seed ^ 0x5EED133)
        return {
            "portfolio": "PF",
            "parents": shuffled_mapping(self.parents, rng),
            "kinds": shuffled_mapping(self.kinds, rng),
            "active": list(shuffle(self.active, rng)),
            "bindings": shuffled_mapping(self.bindings, rng),
            "previous_parents": shuffled_mapping(self.previous_parents, rng),
            "previous_bindings": shuffled_mapping(self.previous_bindings, rng),
            "checkpoint": self.checkpoint,
        }

    def add_inactive_decoys(self) -> None:
        rng = random.Random(self.seed)
        eligible = [name for name, kind in self.kinds.items() if kind in {"project", "epic"}]
        for index in range(rng.randrange(0, 4)):
            parent = rng.choice(eligible)
            name = f"inactive-{self.seed:x}-{index}"
            self.unit(name, "ticket", parent, active=False)

    def check(self, events: dict[str, Any] | None = None) -> tuple[int, str, str]:
        payload = self.tracker()
        event_payload = self.events() if events is None else events
        (self.work / "tracker.json").write_text(json.dumps(payload), encoding="utf-8")
        events_path = self.work / "events.json"
        events_path.write_text(json.dumps(event_payload), encoding="utf-8")
        before_export = events_path.read_bytes()
        argv = ["org", "check-ownership", "--tracker", "tracker.json", "--events", "events.json"]
        env = {key: value for key, value in os.environ.items()
               if not key.startswith(STRIP_PREFIXES)}
        env["PORTULA_STATE_DIR"] = str(self.state)
        env["HOME"] = str(self.work / "home")
        env["XDG_CONFIG_HOME"] = str(self.work / "xdg-config")
        env["XDG_STATE_HOME"] = str(self.work / "xdg-state")
        env["PYTHONPATH"] = str(self.checker_root / "src")
        proc = subprocess.run(
            [sys.executable, "-m", "portula", *argv, "--json"],
            cwd=self.work,
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        result = (proc.returncode, proc.stdout, proc.stderr)
        self.last_export_unchanged = events_path.read_bytes() == before_export
        self.commands.append({"argv": argv, "code": result[0], "stdout": result[1], "stderr": result[2]})
        return result

    def tree(self) -> dict[str, Any]:
        return self.json_command(["org", "tree"])

    def trace(self, code: int, out: str, err: str) -> str:
        return (f"ownership check: seed={self.seed} exit={code}; command=portula org check-ownership "
                f"--tracker tracker.json --events events.json\nstdout={out.strip()}\nstderr={err.strip()}")


def shuffle(values: set[str], rng: random.Random) -> list[str]:
    result = list(values)
    rng.shuffle(result)
    return result


def flat(trial: Trial) -> None:
    trial.unit("A", "epic", "P")
    for ticket in ("A1", "A2"):
        trial.unit(ticket, "ticket", "A")
        trial.dispatch(ticket, "PC")


def expand(trial: Trial) -> None:
    trial.unit("B", "ticket", "P")
    trial.dispatch("B", "PC")
    trial.add("EA", "epic-coordinator", "A", "PC")
    for ticket in ("A1", "A2"):
        trial.update("WA" + ticket[1:], "--parent", "EA")


def nested_base(trial: Trial) -> None:
    trial.unit("A", "epic", "P")
    trial.unit("S", "epic", "A")
    for name, parent in (("S1", "S"), ("S1a", "S1"), ("S2", "S"), ("S3", "S")):
        trial.unit(name, "ticket", parent)
    for ticket in ("S1", "S2", "S3"):
        trial.dispatch(ticket, "PC")


def nested_expand(trial: Trial) -> None:
    trial.unit("B", "ticket", "P")
    trial.dispatch("B", "PC")
    trial.add("EA", "epic-coordinator", "A", "PC")
    for node in ("WS1", "WS2", "WS3"):
        trial.update(node, "--parent", "EA")


def verify_tree(trial: Trial) -> None:
    value = trial.tree()
    nodes = value.get("nodes")
    if not isinstance(nodes, list):
        raise AssertionError(f"org tree did not return nodes: {value!r}")
    for node in nodes:
        if isinstance(node, dict) and node.get("parent_node_id") == "PF":
            if node.get("role") != "project-coordinator":
                raise AssertionError(f"portfolio tree has non-project child: {node!r}")


def audited(trial: Trial, expected_code: int, expected_epics: dict[str, str] | None = None,
            expected_pending: dict[str, str] | None = None, error: str | None = None,
            events: dict[str, Any] | None = None) -> tuple[int, str, str]:
    verify_tree(trial)
    code, out, err = trial.check(events)
    expected_class = "accepted" if expected_code == 0 else "refused"
    actual_class = "accepted" if code == 0 else (
        "refused" if is_cli_refusal(code, out, err) else "unexpected failure"
    )
    if actual_class != expected_class or not trial.last_export_unchanged:
        trace = trial.trace(code, out, err)
        trace += f"\nexpected exit class={expected_class}; observed exit class={actual_class}"
        trace += f"\nevent export unchanged={trial.last_export_unchanged}"
        if error is not None:
            trace += f"\nexpected diagnostic example (not part of verdict)={error!r}"
        raise AssertionError(trace)
    if expected_code == 0:
        result = json.loads(out)
        if expected_epics is not None and result.get("epics") != expected_epics:
            raise AssertionError(f"seed={trial.seed} expected epics {expected_epics!r}, got {result!r}")
        if expected_pending is not None and result.get("pending") != expected_pending:
            raise AssertionError(f"seed={trial.seed} expected pending {expected_pending!r}, got {result!r}")
    return code, out, err


def run_case(case: str, seed: int, root: Path, scratch: Path,
             checker_root: Path | None = None,
             public_transition_expected: str = "REFUSED") -> tuple[bool, str]:
    if not scratch.is_dir():
        return False, f"trial scratch directory does not exist: {scratch}"
    # Portula refuses state paths containing symlinks, including a linked TMPDIR.
    scratch = scratch.resolve()
    if public_transition_expected not in {"ADMITTED", "REFUSED"}:
        return False, f"invalid public transition expectation: {public_transition_expected!r}"
    sys.path.insert(0, str(root / "src"))
    try:
        with tempfile.TemporaryDirectory(prefix="trial-", dir=scratch) as raw:
            work = Path(raw)
            checker = checker_root or Path(__file__).resolve().parents[1]
            trial = Trial(root, work, work / "state", seed, checker)
            if case in {"C1", "C2", "C3", "C4", "C6", "C7", "X2", "X3", "X4", "X5", "X7"}:
                flat(trial)
            elif case.startswith("N") or case == "X6":
                nested_base(trial)
            trial.add_inactive_decoys()

            if case == "C1":
                trial.remember()
                audited(trial, 0, {})
            elif case == "C2":
                trial.remember()
                expand(trial)
                audited(trial, 0, {"A": "EA"})
            elif case == "C3":
                trial.remember()
                expand(trial)
                trial.remember()
                for worker in ("WA1", "WA2"):
                    trial.update(worker, "--parent", "PC")
                trial.finish("EA")
                trial.finish("WB")
                trial.active.remove("B")
                audited(trial, 0, {})
            elif case == "C4":
                trial.remember()
                expand(trial)
                trial.finish("WB")
                trial.kinds["B"] = "epic"
                trial.add("EB", "epic-coordinator", "B", "PC")
                trial.unit("B1", "ticket", "B")
                trial.dispatch("B1", "EB")
                audited(trial, 0, {"A": "EA", "B": "EB"})
            elif case == "C5":
                for index in range(7):
                    ticket = f"T{index}"
                    trial.unit(ticket, "ticket", "P")
                    trial.dispatch(ticket, "PC")
                trial.remember()
                audited(trial, 0, {})
            elif case == "C6":
                trial.remember()
                expand(trial)
                trial.remember()
                trial.update("EA", "--status", "waiting")
                audited(trial, 0, {"A": "EA"})
                trial.update("EA", "--status", "active")
                audited(trial, 0, {"A": "EA"})
                audited(trial, 0, {"A": "EA"})
            elif case == "C7":
                trial.remember()
                trial.unit("B", "ticket", "P")
                for worker in ("WA1", "WA2"):
                    trial.update(worker, "--label", "transfer pending to A (quota exhausted)")
                audited(trial, 0, {}, {"WA1": "A", "WA2": "A"})
            elif case == "C8":
                trial.unit("T1", "ticket", "P")
                trial.dispatch("T1", "PC")
                trial.remember()
                trial.unit("P2", "project", "P")
                trial.parents["P2"] = None
                trial.add("PC2", "project-coordinator", "P2", "PF")
                trial.unit("T2", "ticket", "P2")
                trial.dispatch("T2", "PC2")
                trial.remember()
                code, out, err = audited(trial, 0, {})
                result = json.loads(out)
                if result["owners"].get("T1") != "PC" or result["owners"].get("T2") != "PC2":
                    raise AssertionError(f"seed={seed} distinct projects changed owners: {result!r}")
            elif case.startswith("N"):
                step = int(case[1:])
                trial.remember()
                if step >= 1:
                    nested_expand(trial)
                    if step == 1:
                        audited(trial, 0, {"A": "EA"})
                    else:
                        trial.remember()
                        trial.unit("A3", "ticket", "A")
                        trial.dispatch("A3", "EA")
                        trial.add("ES", "epic-coordinator", "S", "EA")
                        for worker in ("WS1", "WS2", "WS3"):
                            trial.update(worker, "--parent", "ES")
                        audited(trial, 0, {"A": "EA", "S": "ES"})
                        if step >= 3:
                            trial.remember()
                            trial.update("ES", "--status", "waiting")
                            trial.update("ES", "--status", "active")
                            audited(trial, 0, {"A": "EA", "S": "ES"})
                        if step >= 4:
                            trial.finish("ES")
                            trial.active -= {"S", "S1", "S1a", "S2", "S3"}
                            audited(trial, 0, {"A": "EA"})
                        if step >= 5:
                            trial.remember()
                            trial.update("WA3", "--parent", "PC")
                            trial.finish("WB")
                            trial.finish("EA")
                            trial.active.remove("B")
                            audited(trial, 0, {})
            elif case == "X1":
                trial.unit("B", "ticket", "P")
                trial.add("EB", "epic-coordinator", "B", "PC")
                trial.remember()
                audited(trial, 1, error="B: ticket has epic coordinator EB")
            elif case == "X2":
                trial.remember()
                trial.add("EA", "epic-coordinator", "A", "PC")
                audited(trial, 1, error="A: redundant epic coordinator EA")
            elif case == "X3":
                trial.remember()
                trial.parents["A2"] = "P"
                audited(trial, 1, error="A2: tracker parent changed from A to P")
            elif case == "X4":
                trial.remember()
                expand(trial)
                trial.finish("WA1")
                trial.add("WA1-new", "leaf-worker", "A1", "EA")
                trial.add("RA1-new", "reviewer", "A1", "WA1-new")
                audited(trial, 1, error="WA1: in-flight leaf-worker was relaunched")
            elif case == "X5":
                trial.remember()
                expand(trial)
                trial.add("EA2", "epic-coordinator", "A", "PC")
                audited(trial, 1, error="A: multiple epic coordinators EA, EA2")
            elif case == "X6":
                nested_expand(trial)
                trial.add("ES", "epic-coordinator", "S", "EA")
                trial.remember()
                audited(trial, 1, error="S: redundant epic coordinator ES")
            elif case == "X7":
                trial.remember()
                public_work = trial.work / "x7-public-transition"
                public_work.mkdir()
                public_trial = Trial(
                    trial.root, public_work, public_work / "state", seed, trial.checker_root
                )
                before = public_trial.events()
                code, out, err = public_trial.public_command([
                    "org", "register", "--id", "X7-direct-worker", "--role", "leaf-worker",
                    "--project", "P", "--parent", trial.portfolio, "--host", "claude",
                    "--session-id", "session-X7-direct-worker", "--agent-id", "agent-X7-direct-worker",
                ])
                after = public_trial.events()
                if code == 0 and before != after:
                    transition = "ADMITTED"
                elif is_cli_refusal(code, out, err) and before == after:
                    transition = "REFUSED"
                else:
                    transition = "UNEXPECTED_FAILURE"
                if transition != public_transition_expected:
                    raise AssertionError(
                        f"X7 public registration expected {public_transition_expected}, "
                        f"observed {transition}; "
                        f"exit={code}; stdout={out.strip()}\nstderr={err.strip()}"
                    )
                events = trial.events()
                for event in events["events"]:
                    if event["node_id"] == "WA1":
                        event["to_parent_node_id"] = "PF"
                audited(trial, 1, events=events, error="portfolio may dispatch only a project coordinator")
            elif case == "X8":
                trial.finish("PC")
                trial.active.clear()
                trial.unit("P2", "project", "P")
                trial.parents["P2"] = None
                trial.add("PC2", "project-coordinator", "P2", "PF")
                trial.unit("T2", "ticket", "P2")
                trial.dispatch("T2", "PC2")
                events = trial.events()
                for event in events["events"]:
                    if event["node_id"] == "WT2":
                        event["to_parent_node_id"] = "PC"
                trial.remember()
                audited(trial, 1, events=events, error="WT2: parent PC is not live")
            else:
                raise AssertionError(f"unknown case {case}")
            return True, ""
    except AssertionError as exc:
        return False, str(exc)
    except Exception as exc:
        return False, f"harness error: {type(exc).__name__}: {exc}"


def main(argv: list[str]) -> int:
    root, case, seed_text, scratch_text = argv[:4]
    checker_root = Path(argv[4]) if len(argv) > 4 else None
    public_transition_expected = argv[5] if len(argv) > 5 else "REFUSED"
    passed, trace = run_case(
        case, int(seed_text), Path(root), Path(scratch_text), checker_root,
        public_transition_expected,
    )
    print(json.dumps({"case": case, "seed": int(seed_text), "passed": passed, "trace": trace}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
