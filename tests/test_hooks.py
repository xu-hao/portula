"""Behavioral tests for the session-start and pre-invocation hooks through the CLI."""

import io
import json
import os
from pathlib import Path
import subprocess

import pytest

from portula.cli import main as cli_main
from portula.config import load_config
from portula.store import BatonStore

_STRIP = ("PORTULA_", "CLAUDE_", "CODEX_", "AGY_", "ANTIGRAVITY_")


def clean_env(**extra: str) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith(_STRIP)}
    env.update(extra)
    return env


def hook(event: str, payload: object, *, cwd: Path, host: str | None = None, **env: str) -> dict:
    argv = ["hook", event] + (["--host", host] if host else [])
    out, err = io.StringIO(), io.StringIO()
    code = cli_main(
        argv,
        stdin=io.StringIO(payload if isinstance(payload, str) else json.dumps(payload)),
        stdout=out,
        stderr=err,
        env=clean_env(**env),
        cwd=cwd,
    )
    assert code == 0, err.getvalue()
    assert err.getvalue() == ""
    return json.loads(out.getvalue())


def run(argv: list[str], *, cwd: Path, **env: str) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    code = cli_main(argv, stdin=io.StringIO(""), stdout=out, stderr=err, env=clean_env(**env), cwd=cwd)
    return code, out.getvalue(), err.getvalue()


def store_for(repo: Path) -> BatonStore:
    return BatonStore(load_config(start_dir=repo, env={}).roots)


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    path = tmp_path / "repo"
    path.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "main", str(path)], check=True)
    return path


def test_session_start_records_a_coordinator_and_reports_its_role(repo: Path) -> None:
    out = hook("session-start", {"session_id": "c-1", "cwd": str(repo)}, cwd=repo, host="claude")
    assert out == {
        "hookSpecificOutput": {
            "hookEventName": "SessionStart",
            "additionalContext": "portula: role=workstream-coordinator",
        }
    }
    session = store_for(repo).get_session(host="claude", session_id="c-1")
    assert session is not None
    assert (session["role"], session["status"]) == ("workstream-coordinator", "active")


def test_session_start_inside_a_managed_coordinator_names_the_baton(repo: Path) -> None:
    managed = {
        "PORTULA_COORD_MANAGED": "1",
        "PORTULA_BATON_WORKSTREAM": "ops",
        "PORTULA_BATON_GENERATION": "3",
        "PORTULA_HOST": "claude",
    }
    out = hook("session-start", {"session_id": "c-2", "cwd": str(repo)}, cwd=repo, host="claude", **managed)
    summary = "portula coord: managed coordinator workstream=ops generation=3 host=claude"
    assert out["systemMessage"] == summary
    assert out["hookSpecificOutput"]["additionalContext"] == f"portula: role=workstream-coordinator; {summary}"

    agy = hook("session-start", {"conversationId": "a-1", "cwd": str(repo)}, cwd=repo, **managed)
    assert agy == {
        "injectSteps": [{"systemMessage": {"systemMessage": f"portula: role=workstream-coordinator; {summary}"}}]
    }


def test_session_start_writes_portula_identity_to_the_claude_env_file(repo: Path, tmp_path: Path) -> None:
    env_file = tmp_path / "claude.env"
    hook(
        "session-start",
        {"session_id": "c-3", "cwd": str(repo)},
        cwd=repo,
        host="claude",
        CLAUDE_ENV_FILE=str(env_file),
    )
    assert env_file.read_text() == "export PORTULA_SESSION_ID=c-3\nexport PORTULA_ROLE=workstream-coordinator\n"


def test_delegated_role_from_environment_is_recorded_and_never_promoted_on_resume(repo: Path) -> None:
    out = hook(
        "session-start",
        {"thread_id": "w-1", "cwd": str(repo)},
        cwd=repo,
        PORTULA_ROLE="leaf_worker",
    )
    assert out["hookSpecificOutput"]["additionalContext"] == "portula: role=leaf-worker"
    # The Codex thread key identified the host.
    assert store_for(repo).get_session(host="codex", session_id="w-1")["role"] == "leaf-worker"

    resumed = hook("session-start", {"thread_id": "w-1", "source": "resume", "cwd": str(repo)}, cwd=repo)
    assert resumed["hookSpecificOutput"]["additionalContext"] == "portula: role=leaf-worker"
    # A delegated session cannot hand off the baton.
    store_for(repo).start_baton(host="codex", status="active")
    code, _, err = run(["handoff", "--to", "agy"], cwd=repo, CODEX_THREAD_ID="w-1")
    assert code == 1
    assert "leaf-worker" in err


def test_session_start_outside_a_repository_creates_no_state(tmp_path: Path) -> None:
    plain = tmp_path / "plain"
    plain.mkdir()
    assert hook("session-start", {"session_id": "s", "cwd": str(plain)}, cwd=plain, host="claude") == {}
    assert not (plain / ".portula").exists()


@pytest.mark.parametrize("payload", ["not json", "[1, 2]", json.dumps({"cwd": "/"})])
def test_hooks_fail_open_on_malformed_or_anonymous_payloads(repo: Path, payload: str) -> None:
    assert hook("session-start", payload, cwd=repo) == {}
    assert hook("pre-invocation", payload, cwd=repo, host="agy") == {}


def test_pre_invocation_reinjects_context_once_per_change_for_known_agy_sessions(
    repo: Path, tmp_path: Path
) -> None:
    artifacts = tmp_path / "artifacts"
    payload = {"conversationId": "a-9", "invocationNum": 0, "artifactDirectoryPath": str(artifacts)}

    # Unknown sessions and non-agy hosts get nothing.
    assert hook("pre-invocation", payload, cwd=repo, host="agy") == {}
    assert hook("pre-invocation", payload, cwd=repo, host="claude") == {}

    hook("session-start", {"conversationId": "a-9", "cwd": str(repo)}, cwd=repo)
    expected = {
        "injectSteps": [{"systemMessage": {"systemMessage": "portula: role=workstream-coordinator"}}],
        "terminationBehavior": "",
    }
    assert hook("pre-invocation", payload, cwd=repo, host="agy") == expected
    assert hook("pre-invocation", payload, cwd=repo, host="agy") == {}
    # Later invocations of the same turn never inject.
    assert hook("pre-invocation", {**payload, "invocationNum": 1}, cwd=repo, host="agy") == {}

    # A change in baton state injects again.
    managed = hook(
        "pre-invocation",
        payload,
        cwd=repo,
        host="agy",
        PORTULA_COORD_MANAGED="1",
        PORTULA_BATON_WORKSTREAM="default",
        PORTULA_BATON_GENERATION="2",
        PORTULA_HOST="agy",
    )
    assert managed["injectSteps"][0]["systemMessage"]["systemMessage"] == (
        "portula: role=workstream-coordinator; "
        "portula coord: managed coordinator workstream=default generation=2 host=agy"
    )
    state = json.loads((artifacts / "scratch" / ".portula_hook_state.json").read_text())
    assert state["session_id"] == "a-9"
