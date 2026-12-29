"""The org chart table of docs/semantic-projects.md is what the CLI does."""

import json
from pathlib import Path
import subprocess

import pytest

from test_baton_protocol_report import table
from test_hooks import run

REPORT = Path(__file__).resolve().parents[1] / "docs" / "semantic-projects.md"

# Per report row: each project's org node ID and the repository of each of its workers.
CASES = {
    "2 projects in one repository, own IDs, 2 workers each": [
        ("project:retry-headers", ["sdk", "sdk"]),
        ("project:sdk-pagination", ["sdk", "sdk"]),
    ],
    "2 projects in one repository, both project:sdk, 2 workers each": [
        ("project:sdk", ["sdk", "sdk"]),
        ("project:sdk", ["sdk", "sdk"]),
    ],
    "1 project over 2 repositories, 1 worker in each": [
        ("project:request-tracing", ["sdk", "billing-api"]),
    ],
}


def test_every_case_of_the_report_is_checked() -> None:
    assert [row[0] for row in table("Case", REPORT)] == list(CASES)


@pytest.mark.parametrize("row", table("Case", REPORT), ids=lambda row: row[0])
def test_recursive_done_closes_what_the_report_says(tmp_path: Path, row: list[str]) -> None:
    for name in ("sdk", "billing-api"):
        subprocess.run(["git", "init", "-q", "-b", "main", str(tmp_path / name)], check=True)

    def portula(*argv: str, repository: str = "sdk") -> dict:
        code, out, err = run(
            ["--state-dir", str(tmp_path / "state"), "org", *argv, "--json"], cwd=tmp_path / repository
        )
        assert code == 0, err
        return json.loads(out)

    portula("register", "--role", "portfolio-coordinator", "--id", "portfolio")
    cases = CASES[row[0]]
    for project, _ in cases:
        portula("register", "--role", "project-coordinator", "--id", project, "--parent", "portfolio")
    for index, (project, repositories) in enumerate(cases):
        for worker, repository in enumerate(repositories):
            portula(
                "register", "--role", "leaf-worker", "--id", f"worker:{index}-{worker}",
                "--parent", project, repository=repository,
            )

    def nodes() -> list[dict]:
        return [node for node in portula("tree", "--all")["nodes"] if node["node_id"] != "portfolio"]

    project_rows = sum(node["role"] == "project-coordinator" for node in nodes())
    closed = portula("done", cases[0][0], "--recursive")["updated_node_ids"]
    active = sum(node["status"] == "active" for node in nodes())
    assert [str(project_rows), str(len(closed)), str(active)] == row[1:]
