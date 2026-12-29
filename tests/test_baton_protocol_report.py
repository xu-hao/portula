"""The tables of docs/baton-protocol.md are what the implementation does."""

from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path

import pytest

from portula.validation import PortulaError
from test_hooks import hook, repo, run, start_baton, store_for  # noqa: F401 (repo is a fixture)

REPORT = Path(__file__).resolve().parents[1] / "docs" / "baton-protocol.md"
PROJECT = "project-coordinator"


def table(header: str, report: Path = REPORT) -> list[list[str]]:
    """The rows below the table header that starts with *header*, without code marks."""
    lines = iter(report.read_text(encoding="utf-8").splitlines())
    next(line for line in lines if line.startswith(f"| {header} |"))
    next(lines)
    rows = []
    for line in lines:
        if not line.startswith("|"):
            break
        rows.append([cell.strip().replace("`", "") for cell in line.strip("|").split("|")])
    return rows


@pytest.mark.parametrize("row", table("Writers that all read generation 1"), ids=lambda row: row[0])
def test_concurrent_writers(repo: Path, row: list[str]) -> None:  # noqa: F811
    start_baton(repo)
    store = store_for(repo)
    expected = None if "without" in row[0] else 1

    def write(_: int) -> bool:
        try:
            store.handoff_baton(name="ops", to_host="agy", expected_generation=expected)
        except PortulaError as exc:
            assert "generation conflict" in str(exc)
            return False
        return True

    writers = int(row[0].split(",")[0])
    with ThreadPoolExecutor(writers) as pool:
        accepted = sum(pool.map(write, range(writers)))
    generation = store.get_baton("ops")["generation"]
    assert [str(accepted), str(writers - accepted), str(generation)] == row[1:]


CALLERS = {
    "A plain terminal": ({}, []),
    "Session holder": ({"CLAUDE_SESSION_ID": "holder"}, []),
    "Another session, other": ({"CLAUDE_SESSION_ID": "other"}, []),
    "Role leaf-worker, no session ID": ({"PORTULA_ROLE": "leaf-worker"}, []),
    "Role project-coordinator, no session ID": ({"PORTULA_ROLE": PROJECT}, []),
    "Session holder, but recorded with baton_holder = 0": ({"CLAUDE_SESSION_ID": "holder"}, []),
    "A plain terminal that expects generation 7": ({}, ["--expected-generation", "7"]),
}


def test_every_caller_of_the_report_is_checked() -> None:
    assert [row[0] for row in table("Caller")] == list(CALLERS)


@pytest.mark.parametrize("row", table("Caller"), ids=lambda row: row[0])
def test_callers(repo: Path, row: list[str]) -> None:  # noqa: F811
    env, options = CALLERS[row[0]]
    start_baton(repo, role=PROJECT, session_id="holder")
    store_for(repo).register_session(
        host="claude", session_id="holder", role=PROJECT, baton_holder="baton_holder = 0" not in row[0]
    )
    code, _, err = run(["handoff", "--name", "ops", "--release", *options], cwd=repo, **env)
    assert {0: "accepted", 1: "refused"}[code] == row[1], err


@pytest.mark.parametrize("row", table("Parent baton"), ids=lambda row: row[0])
def test_new_batons(repo: Path, row: list[str]) -> None:  # noqa: F811
    parent = None if row[0] == "none" else "parent"
    if row[0].endswith("-coordinator"):
        start_baton(repo, "parent", role=row[0])
    start_baton(repo, "child", parent_name=parent)
    assert store_for(repo).get_baton("child")["role"] == row[1]


@pytest.mark.parametrize("row", table("`PORTULA_ROLE`"), ids=lambda row: f"{row[0]}-{row[1]}")
def test_helper_roles(repo: Path, row: list[str]) -> None:  # noqa: F811
    role, label, recorded = row
    env = {**start_baton(repo, role=PROJECT, session_id="holder"), "PORTULA_ROLE": role}
    if label != "—":
        env["PORTULA_LABEL"] = label
    payload = {"session_id": "holder", "agent_id": "a", "agent_type": "reviewer"}
    assert hook("session-start", json.dumps(payload), cwd=repo, host="claude", **env) == {}
    assert store_for(repo).get_org_node("claude:holder:a")["role"] == recorded
