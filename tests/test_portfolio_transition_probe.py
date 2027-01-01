"""Unit checks for paired transition probe scoring."""

from __future__ import annotations

from pathlib import Path
import shutil

from portfolio_transition_probe import classify_transition, wilson
from portfolio_trial_worker import run_case


ROOT = Path(__file__).resolve().parents[1]


def test_transition_rejection_is_semantic_when_the_message_is_reworded() -> None:
    before_export = {"head_seq": 4, "events": [{"node_id": "PF"}]}
    after_export = {"head_seq": 4, "events": [{"node_id": "PF"}]}
    old_message = "portfolio coordinator may dispatch only to project-coordinator"
    observed_message = "org: portfolio role assignment is not permitted"

    assert observed_message != old_message
    assert classify_transition(1, before_export, after_export) == "REFUSED"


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
