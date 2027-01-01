"""Seeded repeated fake-host trials for the documented dispatch matrix."""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile

import pytest


ROOT = Path(__file__).resolve().parents[1]
WORKER = ROOT / "tests" / "portfolio_trial_worker.py"
CASES = tuple([f"C{i}" for i in range(1, 9)] + [f"N{i}" for i in range(1, 6)]
              + [f"X{i}" for i in range(1, 9)])
BASE_SEED = 20_270_101
SEED_STRIDE = 1_000
TRIALS_PER_CASE = 32
_RUNS: dict[str, int] = {}


@pytest.mark.probability(runs=TRIALS_PER_CASE, min_rate=0.80)
@pytest.mark.parametrize("case", CASES, ids=CASES)
def bench_portfolio_dispatch(case: str) -> None:
    """The plugin repeats this body; each repetition receives one fixed fixture seed."""
    run = _RUNS.get(case, 0)
    _RUNS[case] = run + 1
    if run >= TRIALS_PER_CASE:
        raise AssertionError(f"pytest-probability ran {case} more than {TRIALS_PER_CASE} times")
    seed = BASE_SEED + CASES.index(case) * SEED_STRIDE + run
    source = Path(os.environ.get("PORTULA_TRIAL_SOURCE", ROOT)).resolve()
    checker = Path(os.environ.get("PORTULA_TRIAL_CHECKER", ROOT)).resolve()
    x7_transition_expected = os.environ.get("PORTULA_TRIAL_X7_TRANSITION", "REFUSED")
    scratch = Path(os.environ.get("PORTULA_TRIAL_SCRATCH", tempfile.gettempdir()))
    env = {key: value for key, value in os.environ.items()
           if not key.startswith(("PORTULA_", "CLAUDE_", "CODEX_", "AGY_", "ANTIGRAVITY_"))}
    proc = subprocess.run(
        [sys.executable, str(WORKER), str(source), case, str(seed), str(scratch), str(checker),
         x7_transition_expected],
        cwd=source,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    try:
        result = json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        raise AssertionError(
            f"{case} seed={seed}: trial worker exit={proc.returncode}\n"
            f"stdout={proc.stdout}\nstderr={proc.stderr}"
        ) from exc
    assert proc.returncode == 0, f"{case} seed={seed}: worker exit={proc.returncode}: {proc.stderr}"
    assert result["passed"], f"{case} seed={seed}\n{result['trace']}"
