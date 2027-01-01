"""Unit checks for paired transition probe scoring."""

from __future__ import annotations

from pathlib import Path
import shutil

from portfolio_transition_probe import classify_transition, run_pair, wilson
from portfolio_trial_worker import run_case


ROOT = Path(__file__).resolve().parents[1]


def _copy_source(tmp_path: Path, name: str) -> Path:
    root = tmp_path / name
    root.mkdir()
    shutil.copytree(ROOT / "src", root / "src")
    return root


def _disable_writer_guard(root: Path) -> None:
    store = root / "src" / "portula" / "store.py"
    source = store.read_text(encoding="utf-8")
    original = (
        "def _reject_portfolio_non_project_parent_in_tx(\n"
        "    conn: sqlite3.Connection, *, role: str, parent_node_id: str | None\n"
        ") -> None:\n"
        "    \"\"\"Keep active portfolio rows from owning anything but project coordinators.\"\"\"\n"
        "    if parent_node_id is None or role == \"project-coordinator\":\n"
        "        return\n"
        "    parent = conn.execute(\n"
        "        \"SELECT role, status FROM org_nodes WHERE node_id = ?\", (parent_node_id,)\n"
        "    ).fetchone()\n"
        "    if (\n"
        "        parent is not None\n"
        "        and parent[\"role\"] == \"portfolio-coordinator\"\n"
        "        and parent[\"status\"] in (\"active\", \"waiting\")\n"
        "    ):\n"
        "        raise PortulaError(\n"
        "            \"org: portfolio coordinator may dispatch only to project-coordinator; \"\n"
        "            f\"cannot assign {role} directly to {parent_node_id!r} ({parent['status']})\"\n"
        "        )\n"
    )
    replacement = (
        "def _reject_portfolio_non_project_parent_in_tx(\n"
        "    conn: sqlite3.Connection, *, role: str, parent_node_id: str | None\n"
        ") -> None:\n"
        "    \"\"\"Keep active portfolio rows from owning anything but project coordinators.\"\"\"\n"
        "    return\n"
    )
    assert source.count(original) == 1, "portfolio writer guard changed; update this mutation"
    store.write_text(source.replace(original, replacement), encoding="utf-8")


def _force_writer_crash(root: Path) -> None:
    store = root / "src" / "portula" / "store.py"
    source = store.read_text(encoding="utf-8")
    original = (
        "    if parent_node_id is None or role == \"project-coordinator\":\n"
        "        return\n"
    )
    replacement = (
        "    if parent_node_id in {\"PF\", \"portfolio-custom\"} and role == \"leaf-worker\":\n"
        "        raise RuntimeError(\"forced transition crash\")\n"
        + original
    )
    assert source.count(original) == 1, "portfolio writer guard changed; update this mutation"
    store.write_text(source.replace(original, replacement), encoding="utf-8")


def _force_checker_crash(root: Path) -> None:
    checker = root / "src" / "portula" / "work_tree.py"
    source = checker.read_text(encoding="utf-8")
    original = (
        "def check_ownership(tracker_path: Path, events_path: Path) -> dict:\n"
        "    tracker = read_object(tracker_path)\n"
    )
    replacement = (
        "def check_ownership(tracker_path: Path, events_path: Path) -> dict:\n"
        "    raise RuntimeError(\"forced checker crash\")\n"
    )
    assert source.count(original) == 1, "ownership checker changed; update this mutation"
    checker.write_text(source.replace(original, replacement), encoding="utf-8")


def test_transition_rejection_is_semantic_when_the_message_is_reworded() -> None:
    before_export = {"head_seq": 4, "events": [{"node_id": "PF"}]}
    after_export = {"head_seq": 4, "events": [{"node_id": "PF"}]}
    old_message = "portfolio coordinator may dispatch only to project-coordinator"
    observed_message = "portula: org: portfolio role assignment is not permitted\n"

    assert observed_message != old_message
    assert classify_transition(1, before_export, after_export, "", observed_message) == "REFUSED"


def test_runtime_error_in_after_arm_is_not_scored_as_refusal(tmp_path: Path) -> None:
    before_root = _copy_source(tmp_path, "before")
    after_root = _copy_source(tmp_path, "after-crash")
    _disable_writer_guard(before_root)
    _force_writer_crash(after_root)

    summary = run_pair(
        before_root,
        after_root,
        tmp_path / "scratch",
        tmp_path / "exports.jsonl",
        trials=4,
    )

    leaf_worker_failures = [
        mismatch for mismatch in summary["mismatches"]
        if mismatch["revision"] == "after"
        and mismatch["operation"] == "register-leaf-worker"
    ]
    assert len(leaf_worker_failures) == 4, summary["mismatches"]
    assert all(item["observed"] == "UNEXPECTED_FAILURE" for item in leaf_worker_failures)
    assert all("Traceback (most recent call last):" in item["stderr"] for item in leaf_worker_failures)


def test_transition_probe_fails_when_public_writer_guard_is_disabled(tmp_path: Path) -> None:
    before_root = _copy_source(tmp_path, "before-no-guard")
    after_root = _copy_source(tmp_path, "after-no-guard")
    _disable_writer_guard(before_root)
    _disable_writer_guard(after_root)

    summary = run_pair(
        before_root,
        after_root,
        tmp_path / "scratch",
        tmp_path / "exports.jsonl",
        trials=4,
    )

    guard_mismatches = [
        mismatch for mismatch in summary["mismatches"]
        if mismatch["revision"] == "after"
        and mismatch["operation"] in {
            "register-leaf-worker",
            "register-reviewer",
            "reparent-leaf-worker",
            "role-change-to-leaf-worker",
        }
    ]
    assert len(guard_mismatches) == 16, summary["mismatches"]
    assert all(item["observed"] == "ADMITTED" for item in guard_mismatches)


def test_checker_runtime_error_fails_counterexample_trial(tmp_path: Path) -> None:
    checker_root = _copy_source(tmp_path, "checker-crash")
    _force_checker_crash(checker_root)
    trials = tmp_path / "trials"
    trials.mkdir()

    passed, trace = run_case("X1", 20283101, ROOT, trials, checker_root)

    assert not passed, "an uncaught checker exception must not count as X1 enforcement"
    assert "Traceback (most recent call last):" in trace
    assert "RuntimeError: forced checker crash" in trace


def test_x7_fails_when_public_registration_guard_is_disabled(tmp_path: Path) -> None:
    mutant_root = _copy_source(tmp_path, "writer-guard-removed")
    _disable_writer_guard(mutant_root)
    trials = tmp_path / "trials"
    trials.mkdir()

    passed, trace = run_case("X7", 20289101, mutant_root, trials, ROOT, "REFUSED")

    assert not passed, "X7 must fail when the public writer guard is disabled"
    assert "ADMITTED" in trace


def test_success_requires_an_export_change() -> None:
    before_export = {"head_seq": 4, "events": []}
    after_export = {"head_seq": 5, "events": [{"node_id": "PC"}]}

    assert classify_transition(0, before_export, after_export) == "ADMITTED"


def test_wilson_interval_for_thirty_two_identical_outcomes() -> None:
    lower, upper = wilson(32, 32)

    assert round(100 * lower, 1) == 89.3
    assert round(100 * upper, 1) == 100.0


def test_wilson_intervals_for_checker_detection_aggregates() -> None:
    counterexamples = wilson(256, 256)
    controls = wilson(416, 416)
    all_cases = wilson(672, 672)

    assert round(100 * counterexamples[0], 1) == 98.5
    assert round(100 * controls[0], 1) == 99.1
    assert round(100 * all_cases[0], 1) == 99.4
    assert all(round(100 * interval[1], 1) == 100.0
               for interval in (counterexamples, controls, all_cases))


def test_x5_fails_when_duplicate_epic_checker_guard_is_disabled(tmp_path: Path) -> None:
    checker_root = tmp_path / "mutated-checker"
    shutil.copytree(ROOT / "src", checker_root / "src")
    checker = checker_root / "src" / "portula" / "work_tree.py"
    source = checker.read_text(encoding="utf-8")
    original = "if len(nodes) > 1:\n                raise PortulaError(f\"{unit}: multiple {role.replace('-', ' ')}s {', '.join(nodes)}\")"
    mutant = "if len(nodes) > 1 and role != \"epic-coordinator\":\n                raise PortulaError(f\"{unit}: multiple {role.replace('-', ' ')}s {', '.join(nodes)}\")"
    assert source.count(original) == 1, "duplicate-role guard changed; update this mutation"
    checker.write_text(source.replace(original, mutant), encoding="utf-8")

    trials = tmp_path / "trials"
    trials.mkdir()
    passed, trace = run_case("X5", 20287101, ROOT, trials, checker_root)

    assert not passed, "X5 must stop detecting the duplicate when its checker guard is disabled"
    assert "exit=0" in trace
