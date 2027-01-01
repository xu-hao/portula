"""Exercise portfolio ownership against org events and separate tracker ancestry inputs."""

from __future__ import annotations

import io
import json
import os
from pathlib import Path
import re
import shlex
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
    host: str | None = None,
    session_id: str | None = None,
    agent_id: str | None = None,
) -> dict[str, object]:
    argv = ["org", "register", "--id", node_id, "--role", role]
    if parent is not None:
        argv.extend(("--parent", parent))
    if project is not None:
        argv.extend(("--project", project))
    if label is not None:
        argv.extend(("--label", label))
    if host is not None:
        argv.extend(("--host", host))
    if session_id is not None:
        argv.extend(("--session-id", session_id))
    if agent_id is not None:
        argv.extend(("--agent-id", agent_id))
    result = run_json(argv, cwd=cwd, state_dir=state_dir)
    node = result["node"]
    assert isinstance(node, dict)
    return node


def documented_command(path: Path, marker: str) -> list[str]:
    text = path.read_text(encoding="utf-8")
    match = re.search(rf"<!-- {re.escape(marker)} -->\s*```sh\s*\n(.*?)\n```", text, re.DOTALL)
    assert match is not None, f"missing runnable documentation block {marker!r} in {path.name}"
    return shlex.split(match.group(1))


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
@pytest.mark.parametrize("role", ["portfolio-coordinator", "epic-coordinator", "leaf-worker", "reviewer"])
@pytest.mark.parametrize("operation", ["register", "reparent", "role-change"])
def test_active_portfolio_only_registers_project_coordinators_as_children(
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
    elif operation == "role-change":
        node_id = "project:release-24"
        register(tmp_path, state_dir, node_id, "project-coordinator", parent=portfolio)
        argv = ["org", "update", node_id, "--role", role, "--json"]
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
    elif operation == "role-change":
        row_events = [event for event in events if event.get("node_id") == node_id]
        assert row_events and row_events[-1]["to_role"] == "project-coordinator"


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


def test_documented_portfolio_delegation_registers_no_epic_coordinator_under_portfolio(
    tmp_path: Path,
) -> None:
    state_dir = tmp_path / "state"
    seed_portfolio(tmp_path, state_dir)
    command = documented_command(_ROOT / "docs" / "cli.md", "portfolio-direct-registration")

    assert command[0] == "portula"
    result = run_json(command[1:], cwd=tmp_path, state_dir=state_dir)
    child = result["node"]

    assert child["role"] == "project-coordinator"
    assert child["parent_node_id"] == "baton:portfolio"
    direct_children = [
        node for node in run_json(["org", "tree"], cwd=tmp_path, state_dir=state_dir)["nodes"]
        if node["parent_node_id"] == "baton:portfolio"
    ]
    assert [node["role"] for node in direct_children] == ["project-coordinator"]


def test_portfolio_launch_instructions_require_a_resolved_plan() -> None:
    skill = (_ROOT / "skills" / "portfolio-coordinator" / "SKILL.md").read_text(encoding="utf-8")
    marker = "| Plan state | Portfolio action |"
    assert marker in skill, "portfolio launch policy must state how each resolved-plan state is handled"
    table = skill[skill.index(marker):].split("\n\n", 1)[0]
    assert "| Resolved CLI | exact `invocation.argv` |" in table
    assert "| Resolved native with `fallback.argv` | exact plan-provided `fallback.argv` |" in table
    assert "| Resolved native without CLI fallback | native tool with exact `invocation.parameters` |" in table
    assert "| Unavailable, refused, quota exhausted, or awaiting trust approval | stop and show the owner the error |" in table

    reference = (_ROOT / "skills" / "portfolio-coordinator" / "references" / "project-charter-and-relay.md").read_text(
        encoding="utf-8"
    )
    assert "| Resolved plan | Portfolio launch |" in reference
    assert "| CLI plan | Use exact `invocation.argv`; in a managed session, pass it to the detached template. |" in reference
    assert "| Native plan without a CLI fallback | Call the native tool with exact `invocation.parameters`. |" in reference

    for path in (
        _ROOT / "skills" / "portfolio-coordinator" / "SKILL.md",
        _ROOT / "skills" / "portfolio-coordinator" / "references" / "project-charter-and-relay.md",
        _ROOT / "docs" / "cli.md",
    ):
        text = path.read_text(encoding="utf-8").lower()
        assert "without agroute it is the host's headless cli" not in text
        assert "without agroute, the host's headless cli" not in text
        assert re.search(r"\bdetach\s+(?:claude|codex|agy)\b", text) is None


def test_portfolio_skill_body_fits_antigravity_load_limit() -> None:
    skill = (_ROOT / "skills" / "portfolio-coordinator" / "SKILL.md").read_text(encoding="utf-8")
    lines = skill.splitlines(keepends=True)
    assert lines and lines[0].strip() == "---", "portfolio skill must start with YAML frontmatter"
    end = next((index for index in range(1, len(lines)) if lines[index].strip() == "---"), None)
    assert end is not None, "portfolio skill frontmatter must close"
    body_bytes = len("".join(lines[end + 1:]).encode("utf-8"))
    assert body_bytes <= 24_000, f"portfolio skill body is {body_bytes} bytes; Antigravity limit is 24000"


def test_work_tree_report_records_reviewed_windows_coverage() -> None:
    report = _REPORT.read_text(encoding="utf-8")
    assert "Windows run 53093292184 at reviewed head `1ee66bd2` passed" in report
    assert "`test_c6_resume_keeps_epic_coordinator_identity`" in report
    assert "`test_c6_resume_keeps_claude_agent_identity_for_in_flight_worker`" in report
    assert "Python 3.11 and 3.15 suite jobs" in report
    assert "macOS was not run" in report
    assert "The new identity-continuity regressions were not run on" not in report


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
