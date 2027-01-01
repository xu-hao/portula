"""Exercise portfolio ownership against org events and separate tracker ancestry inputs."""

from __future__ import annotations

import io
import json
import os
from pathlib import Path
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


@pytest.mark.parametrize(
    ("portfolio", "status"), [("baton:portfolio", "active"), ("pf:other", "active"), ("pf:other", "waiting")],
)
@pytest.mark.parametrize("role", ["leaf-worker", "reviewer"])
@pytest.mark.parametrize("operation", ["register", "reparent"])
def test_active_portfolio_does_not_register_leaf_or_reviewer_as_child(
    tmp_path: Path, portfolio: str, status: str, role: str, operation: str
) -> None:
    state_dir = tmp_path / "state"
    if portfolio == "baton:portfolio":
        seed_portfolio(tmp_path, state_dir)
    else:
        run_json(
            ["org", "register", "--id", portfolio, "--role", "portfolio-coordinator", "--status", status],
            cwd=tmp_path, state_dir=state_dir,
        )
    node_id = f"{role}:direct"
    if operation == "register":
        argv = ["org", "register", "--id", node_id, "--role", role,
                "--parent", portfolio, "--project", "release-24", "--json"]
    else:
        register(tmp_path, state_dir, "project:release-24", "project-coordinator", parent=portfolio)
        register(tmp_path, state_dir, node_id, role, parent="project:release-24")
        argv = ["org", "update", node_id, "--parent", portfolio, "--json"]
    before = run_json(["org", "events"], cwd=tmp_path, state_dir=state_dir)

    code, out, err = run_cli(argv, cwd=tmp_path, state_dir=state_dir)

    assert code == 1
    assert out == ""
    assert "portfolio coordinator may dispatch only to project-coordinator" in err
    assert portfolio in err and role in err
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
