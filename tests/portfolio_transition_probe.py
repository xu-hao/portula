"""Paired public-CLI probe for the portfolio-parent transition guard.

Run this from a checkout with a Python interpreter on PATH:

    python tests/portfolio_transition_probe.py BEFORE_ROOT AFTER_ROOT \
        --scratch SCRATCH --exports SCRATCH/transition-exports.jsonl

Each operation gets a fresh state store. The full before and after
``portula org events --json`` exports are retained in the JSONL output.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
from pathlib import Path
import shlex
import subprocess
import sys
import tempfile
from typing import Any

from portfolio_trial_worker import is_cli_refusal


BASE_SEED = 20_270_101
SEED_STRIDE = 1_000
OPERATIONS = (
    "register-leaf-worker",
    "register-reviewer",
    "reparent-leaf-worker",
    "role-change-to-leaf-worker",
    "register-project-coordinator",
    "unknown-node-refusal-control",
)
STRIP_PREFIXES = ("PORTULA_", "CLAUDE_", "CODEX_", "AGY_", "ANTIGRAVITY_")


def wilson(successes: int, trials: int, *, z: float = 1.96) -> tuple[float, float]:
    """Return the two-sided Wilson score interval for one binary outcome."""
    if trials <= 0 or not 0 <= successes <= trials:
        raise ValueError("Wilson interval requires 0 <= successes <= trials and trials > 0")
    rate = successes / trials
    z2 = z * z
    denominator = 1 + z2 / trials
    center = (rate + z2 / (2 * trials)) / denominator
    half = z * math.sqrt(rate * (1 - rate) / trials + z2 / (4 * trials * trials)) / denominator
    return max(0.0, center - half), min(1.0, center + half)


def export_digest(value: dict[str, Any]) -> str:
    encoded = json.dumps(value, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def classify_transition(
    code: int,
    before: dict[str, Any],
    after: dict[str, Any],
    stdout: str = "",
    stderr: str = "",
) -> str:
    """Classify only successful changes or the CLI's formatted refusal response."""
    if code == 0 and before != after:
        return "ADMITTED"
    if code != 0 and before == after and is_cli_refusal(code, stdout, stderr):
        return "REFUSED"
    if code != 0 and before == after:
        return "UNEXPECTED_FAILURE"
    raise AssertionError(
        f"inconsistent transition result: exit={code}, export_changed={before != after}"
    )


class PublicCLI:
    def __init__(self, root: Path, work: Path) -> None:
        self.root = root.resolve()
        self.work = work
        self.state = work / "state"

    def run(self, argv: list[str]) -> dict[str, Any]:
        command = [sys.executable, "-m", "portula", *argv, "--json"]
        env = {key: value for key, value in os.environ.items()
               if not key.startswith(STRIP_PREFIXES)}
        env.update({
            "PORTULA_STATE_DIR": str(self.state),
            "HOME": str(self.work / "home"),
            "XDG_CONFIG_HOME": str(self.work / "xdg-config"),
            "XDG_STATE_HOME": str(self.work / "xdg-state"),
            "PYTHONPATH": str(self.root / "src"),
        })
        proc = subprocess.run(
            command,
            cwd=self.root,
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        return {
            "argv": command,
            "command": shlex.join(["python", "-m", "portula", *argv, "--json"]),
            "code": proc.returncode,
            "stdout": proc.stdout,
            "stderr": proc.stderr,
        }


def _json_success(result: dict[str, Any], *, description: str) -> dict[str, Any]:
    if result["code"] != 0:
        raise AssertionError(
            f"{description} setup exit={result['code']}\ncommand={result['command']}\n"
            f"stdout={result['stdout']}\nstderr={result['stderr']}"
        )
    try:
        value = json.loads(result["stdout"])
    except json.JSONDecodeError as exc:
        raise AssertionError(
            f"{description} setup returned invalid JSON\ncommand={result['command']}\n"
            f"stdout={result['stdout']}\nstderr={result['stderr']}"
        ) from exc
    if not isinstance(value, dict):
        raise AssertionError(f"{description} setup returned non-object JSON: {value!r}")
    return value


def _register(
    cli: PublicCLI,
    node_id: str,
    role: str,
    project: str,
    parent: str | None,
    *,
    host: bool = False,
) -> dict[str, Any]:
    argv = ["org", "register", "--id", node_id, "--role", role, "--project", project]
    if parent is not None:
        argv.extend(("--parent", parent))
    if host:
        argv.extend(("--host", "claude", "--session-id", f"session-{node_id}"))
        if role in {"leaf-worker", "reviewer"}:
            argv.extend(("--agent-id", f"agent-{node_id}"))
    return _json_success(cli.run(argv), description=f"register {node_id}")


def _events(cli: PublicCLI) -> dict[str, Any]:
    return _json_success(cli.run(["org", "events"]), description="export org events")


def _scenario(
    operation: str,
    seed: int,
    status: str,
    portfolio_id: str,
    cli: PublicCLI,
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any], str, str]:
    _register(cli, portfolio_id, "portfolio-coordinator", "P", None)
    if status != "active":
        changed = cli.run(["org", "update", portfolio_id, "--status", status])
        _json_success(changed, description=f"set portfolio {status}")

    node_id = f"probe-{operation}-{seed}"
    if operation == "register-leaf-worker":
        action = ["org", "register", "--id", node_id, "--role", "leaf-worker",
                  "--project", "P", "--parent", portfolio_id, "--host", "claude",
                  "--session-id", f"session-{node_id}", "--agent-id", f"agent-{node_id}"]
        expected_role, expected_parent = "leaf-worker", portfolio_id
    elif operation == "register-reviewer":
        action = ["org", "register", "--id", node_id, "--role", "reviewer",
                  "--project", "P", "--parent", portfolio_id, "--host", "claude",
                  "--session-id", f"session-{node_id}", "--agent-id", f"agent-{node_id}"]
        expected_role, expected_parent = "reviewer", portfolio_id
    elif operation == "reparent-leaf-worker":
        _register(cli, "PC", "project-coordinator", "P", portfolio_id, host=True)
        _register(cli, node_id, "leaf-worker", "P", "PC", host=True)
        action = ["org", "update", node_id, "--parent", portfolio_id]
        expected_role, expected_parent = "leaf-worker", portfolio_id
    elif operation == "role-change-to-leaf-worker":
        _register(cli, "PC", "project-coordinator", "P", portfolio_id, host=True)
        node_id = "PC"
        action = ["org", "update", node_id, "--role", "leaf-worker"]
        expected_role, expected_parent = "leaf-worker", portfolio_id
    elif operation == "register-project-coordinator":
        action = ["org", "register", "--id", node_id, "--role", "project-coordinator",
                  "--project", "P", "--parent", portfolio_id, "--host", "claude",
                  "--session-id", f"session-{node_id}"]
        expected_role, expected_parent = "project-coordinator", portfolio_id
    elif operation == "unknown-node-refusal-control":
        node_id = f"missing-{seed}"
        action = ["org", "update", node_id, "--parent", portfolio_id]
        expected_role, expected_parent = "", ""
    else:
        raise AssertionError(f"unknown transition operation: {operation}")

    before = _events(cli)
    action_result = cli.run(action)
    after = _events(cli)
    expected = ("REFUSED" if operation == "unknown-node-refusal-control" else None)
    if action_result["code"] == 0:
        try:
            result = json.loads(action_result["stdout"])
        except json.JSONDecodeError as exc:
            raise AssertionError(
                f"admitted command returned invalid JSON; command={action_result['command']}\n"
                f"stdout={action_result['stdout']}\nstderr={action_result['stderr']}"
            ) from exc
        node = result.get("node") if isinstance(result, dict) else None
        if not isinstance(node, dict) or (node.get("role"), node.get("parent_node_id")) != (
            expected_role, expected_parent
        ):
            raise AssertionError(
                f"admitted command returned wrong identity; command={action_result['command']}\n"
                f"node={node!r}\nstdout={action_result['stdout']}\nstderr={action_result['stderr']}"
            )
    try:
        outcome = classify_transition(
            action_result["code"], before, after,
            action_result["stdout"], action_result["stderr"],
        )
    except AssertionError as exc:
        raise AssertionError(
            f"{exc}; command={action_result['command']}\n"
            f"stdout={action_result['stdout']}\nstderr={action_result['stderr']}"
        ) from exc

    if expected is not None and outcome != expected:
        raise AssertionError(f"{operation} expected {expected}, got {outcome}")
    return before, after, action_result, outcome, node_id


def _case_context(index: int) -> tuple[int, str, str]:
    # Four consecutive trials cover each status and portfolio-ID combination equally.
    status = "active" if index % 4 in (0, 2) else "waiting"
    portfolio_id = "PF" if index % 4 in (0, 1) else "portfolio-custom"
    return BASE_SEED + index, status, portfolio_id


def _score(outcomes: list[str]) -> dict[str, Any]:
    count = len(outcomes)
    admitted = outcomes.count("ADMITTED")
    refused = outcomes.count("REFUSED")
    admitted_interval = wilson(admitted, count)
    refused_interval = wilson(refused, count)
    return {
        "trials": count,
        "admitted": {"count": admitted, "wilson_95": [round(100 * n, 1) for n in admitted_interval]},
        "refused": {"count": refused, "wilson_95": [round(100 * n, 1) for n in refused_interval]},
        "unexpected_failure": {
            "count": outcomes.count("UNEXPECTED_FAILURE"),
            "wilson_95": [
                round(100 * n, 1)
                for n in wilson(outcomes.count("UNEXPECTED_FAILURE"), count)
            ],
        },
    }


def run_pair(before_root: Path, after_root: Path, scratch: Path, exports: Path,
             trials: int = 32) -> dict[str, Any]:
    before_root, after_root = before_root.resolve(), after_root.resolve()
    for root in (before_root, after_root):
        if not (root / "src" / "portula" / "__main__.py").is_file():
            raise ValueError(f"not a portula source checkout: {root}")
    if trials <= 0 or trials % 4:
        raise ValueError("trials must be a positive multiple of four for balanced status/ID coverage")
    scratch.mkdir(parents=True, exist_ok=True)
    # Use the real directory so the isolated state path contains no symlink.
    scratch = scratch.resolve()
    exports.parent.mkdir(parents=True, exist_ok=True)

    outcomes: dict[str, dict[str, list[str]]] = {
        "before": {operation: [] for operation in OPERATIONS},
        "after": {operation: [] for operation in OPERATIONS},
    }
    samples: dict[str, dict[str, dict[str, Any]]] = {"before": {}, "after": {}}
    mismatches: list[dict[str, Any]] = []
    with exports.open("w", encoding="utf-8") as output:
        for revision, root in (("before", before_root), ("after", after_root)):
            for operation_index, operation in enumerate(OPERATIONS):
                for trial_index in range(trials):
                    seed, status, portfolio_id = _case_context(
                        operation_index * SEED_STRIDE + trial_index
                    )
                    with tempfile.TemporaryDirectory(prefix="transition-", dir=scratch) as raw:
                        work = Path(raw)
                        cli = PublicCLI(root, work)
                        before, after, action, outcome, node_id = _scenario(
                            operation, seed, status, portfolio_id, cli
                        )
                    outcomes[revision][operation].append(outcome)
                    expected_outcome = (
                        "REFUSED"
                        if operation == "unknown-node-refusal-control"
                        or (revision == "after" and operation in OPERATIONS[:4])
                        else "ADMITTED"
                    )
                    record = {
                        "revision": revision,
                        "operation": operation,
                        "seed": seed,
                        "portfolio_status": status,
                        "portfolio_id": portfolio_id,
                        "node_id": node_id,
                        "command": action["command"],
                        "exit_code": action["code"],
                        "outcome": outcome,
                        "expected_outcome": expected_outcome,
                        "before_export": before,
                        "after_export": after,
                    }
                    output.write(json.dumps(record, sort_keys=True) + "\n")
                    if outcome != expected_outcome:
                        mismatches.append({
                            "revision": revision,
                            "operation": operation,
                            "seed": seed,
                            "expected": expected_outcome,
                            "observed": outcome,
                            "command": action["command"],
                            "exit_code": action["code"],
                            "stderr": action["stderr"],
                        })
                    if outcome not in samples[revision]:
                        samples[revision][outcome] = {
                            "operation": operation,
                            "seed": seed,
                            "portfolio_status": status,
                            "portfolio_id": portfolio_id,
                            "command": action["command"],
                            "exit_code": action["code"],
                            "before_export_sha256": export_digest(before),
                            "after_export_sha256": export_digest(after),
                        }

    summary: dict[str, Any] = {
        "trials_per_operation": trials,
        "revisions": {},
        "samples": samples,
        "mismatches": mismatches,
    }
    for revision in ("before", "after"):
        summary["revisions"][revision] = {
            operation: _score(values)
            for operation, values in outcomes[revision].items()
        }
    return summary


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("before_root", type=Path)
    parser.add_argument("after_root", type=Path)
    parser.add_argument("--scratch", required=True, type=Path)
    parser.add_argument("--exports", required=True, type=Path)
    parser.add_argument("--trials", default=32, type=int)
    args = parser.parse_args(argv)
    try:
        summary = run_pair(args.before_root, args.after_root, args.scratch, args.exports, args.trials)
    except (AssertionError, OSError, ValueError) as exc:
        print(f"portfolio transition probe failed: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(summary, indent=2, sort_keys=True))
    return 1 if summary["mismatches"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
