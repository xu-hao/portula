"""Trial tools accept scratch paths that contain a directory symlink."""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys

import pytest


ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def linked_scratch(tmp_path: Path) -> tuple[Path, Path]:
    real = tmp_path.resolve() / "real-scratch"
    real.mkdir()
    link = tmp_path.resolve() / "scratch-link"
    try:
        link.symlink_to(real, target_is_directory=True)
    except OSError as exc:
        pytest.skip(f"directory symlinks unavailable: {exc}")
    return link, real


def run_tool(name: str, *args: object) -> subprocess.CompletedProcess[str]:
    env = {key: value for key, value in os.environ.items()
           if not key.startswith(("PORTULA_", "CLAUDE_", "CODEX_", "AGY_", "ANTIGRAVITY_"))}
    return subprocess.run(
        [sys.executable, str(ROOT / "tests" / name), *(str(arg) for arg in args)],
        cwd=ROOT, env=env, capture_output=True, text=True, check=False,
    )


def test_seeded_trial_runs_with_linked_scratch(linked_scratch: tuple[Path, Path]) -> None:
    link, real = linked_scratch
    result = run_tool("portfolio_trial_worker.py", ROOT, "C1", 20270101, link, ROOT, "REFUSED")

    assert result.returncode == 0, result.stderr
    trial = json.loads(result.stdout)
    assert trial["passed"], trial["trace"]
    assert list(real.iterdir()) == []


def test_transition_probe_runs_with_linked_scratch(linked_scratch: tuple[Path, Path]) -> None:
    link, real = linked_scratch
    exports = real.parent / "exports.jsonl"
    # The same current source serves both arms, so before-guard mismatches are expected.
    result = run_tool("portfolio_transition_probe.py", ROOT, ROOT, "--scratch", link,
                      "--exports", exports, "--trials", 4)

    assert result.returncode == 1, (result.stdout, result.stderr)
    summary = json.loads(result.stdout)
    assert len(summary["mismatches"]) == 16
    assert all(item["revision"] == "before" for item in summary["mismatches"])
    assert len(exports.read_text(encoding="utf-8").splitlines()) == 48
    assert list(real.iterdir()) == []
