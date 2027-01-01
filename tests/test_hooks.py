"""Behavioral tests for the session-start and pre-invocation hooks through the CLI."""

import io
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys

import pytest

from coordinator_pane import Pane
from portula import process
from portula.cli import main as cli_main
from portula.coord import build_baton_env_vars
from portula.config import load_config
from portula.store import BatonStore
from portula.validation import PortulaError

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


def pane_hook(event: str, payload: object, *, cwd: Path, pane: Pane, **env: str) -> dict:
    """Run a hook the way the host that `portula coord` launched does."""
    step = Pane.portula("hook", event, "--host", env["PORTULA_HOST"], stdin=payload)
    ((code, out, err),) = pane.run(env, step, cwd=cwd)
    assert (code, err) == (0, "")
    return json.loads(out)


def run(argv: list[str], *, cwd: Path, **env: str) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    code = cli_main(argv, stdin=io.StringIO(""), stdout=out, stderr=err, env=clean_env(**env), cwd=cwd)
    return code, out.getvalue(), err.getvalue()


def store_for(repo: Path) -> BatonStore:
    return BatonStore(load_config(start_dir=repo).roots)


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    path = tmp_path / "repo"
    path.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "main", str(path)], check=True)
    return path


def start_baton(repo: Path, name: str = "ops", host: str = "claude", **fields: object) -> dict[str, str]:
    """Record an open baton and return the environment its coordinator is launched with."""
    store = store_for(repo)
    baton, _ = store.start_baton(
        name=name, host=host, start_dir=repo, status="active", **fields
    )
    return build_baton_env_vars(baton, state_root=store.roots.state_root)


def context(out: dict) -> str:
    return out["hookSpecificOutput"]["additionalContext"]


@pytest.mark.parametrize("in_repository", [True, False])
@pytest.mark.parametrize("env", [{}, {"PORTULA_ROLE": "portfolio-coordinator"}], ids=["plain", "role-only"])
def test_an_ordinary_session_is_not_recorded_and_gets_no_role(
    repo: Path, tmp_path: Path, env: dict[str, str], in_repository: bool
) -> None:
    folder = repo if in_repository else tmp_path
    env_file = tmp_path / "claude.env"
    payload = {"session_id": "c-1", "cwd": str(folder)}
    assert hook("session-start", payload, cwd=folder, host="claude", CLAUDE_ENV_FILE=str(env_file), **env) == {}
    assert not store_for(repo).roots.state_root.exists()

    # The same with an open baton for another session: still nobody's coordinator.
    start_baton(repo, session_id="holder")
    assert hook("session-start", payload, cwd=folder, host="claude", CLAUDE_ENV_FILE=str(env_file), **env) == {}
    assert store_for(repo).get_session(host="claude", session_id="c-1") is None
    # Its ID is still exported, which is how `portula handoff` recognizes and refuses it.
    assert set(env_file.read_text().splitlines()) == {"export PORTULA_SESSION_ID=c-1"}


@pytest.mark.parametrize("host", ["claude", "codex", "agy"])
def test_a_session_started_by_coord_is_recorded_and_told_its_baton(repo: Path, tmp_path: Path, host: str) -> None:
    env = start_baton(repo, host=host)
    if sys.platform == "win32":
        shadow = tmp_path / "shadow"
        (shadow / "portula").mkdir(parents=True)
        (shadow / "portula" / "__init__.py").write_text(
            'raise RuntimeError("hook imported portula from PYTHONPATH")\n', encoding="utf-8",
        )
        env["PYTHONPATH"] = str(shadow)
    key = "conversationId" if host == "agy" else "session_id"
    outside = tmp_path / "elsewhere"
    outside.mkdir()
    env_file = tmp_path / "claude.env"
    out = pane_hook(
        "session-start", {key: "s-1", "cwd": str(outside)}, cwd=outside, pane=Pane(tmp_path),
        **env, CLAUDE_ENV_FILE=str(env_file),
    )
    managed = f"portula coord: managed coordinator baton=ops generation=1 host={host}"
    prefix = f"portula: role=portfolio-coordinator; {managed}; "
    if host == "agy":
        injected = out["injectSteps"][0]["systemMessage"]["systemMessage"]
        assert injected.startswith(prefix)
        assert "portfolio-coordinator skill" in injected
        assert "PORTULA_PARENT_NODE=baton:ops" in injected
        assert "portula org done <node_id> --recursive" in injected
    else:
        assert context(out).startswith(prefix)
        assert "portfolio-coordinator skill" in context(out)
        assert "PORTULA_PARENT_NODE=baton:ops" in context(out)
        assert out.get("systemMessage") == (managed if host == "claude" else None)
        assert env_file.read_text() == (
            "export PORTULA_SESSION_ID=s-1\nexport PORTULA_ROLE=portfolio-coordinator\n"
        )
    session = store_for(repo).get_session(host=host, session_id="s-1")
    assert session is not None
    assert (session["role"], session["status"]) == ("portfolio-coordinator", "active")


@pytest.mark.parametrize("host", ["claude", "codex", "agy"])
@pytest.mark.parametrize("role", ["portfolio-coordinator", "project-coordinator", "epic-coordinator"])
def test_managed_portfolio_baton_injects_front_door_guidance_outside_repo_while_lower_batons_do_not(
    tmp_path: Path, host: str, role: str
) -> None:
    plain_home = tmp_path / f"plain-{host}-{role}"
    plain_home.mkdir()
    store = BatonStore(load_config(start_dir=plain_home).roots)
    baton_name = "portfolio" if role == "portfolio-coordinator" else f"sub-{role}"
    baton, _ = store.start_baton(
        name=baton_name,
        host=host,
        role=role,
        start_dir=plain_home,
        status="active",
    )
    env = build_baton_env_vars(baton, state_root=store.roots.state_root)
    pane = Pane(tmp_path)
    key = "conversationId" if host == "agy" else "session_id"
    payload: dict[str, object] = {key: f"sid-{role}", "cwd": str(plain_home)}
    if host == "agy":
        payload["rootConversationId"] = f"sid-{role}"

    out = pane_hook("session-start", payload, cwd=plain_home, pane=pane, **env)
    managed = f"portula coord: managed coordinator baton={baton_name} generation=1 host={host}"
    base_summary = f"portula: role={role}; {managed}"

    if host == "agy":
        injected = out["injectSteps"][0]["systemMessage"]["systemMessage"]
    else:
        injected = context(out)
        assert out.get("systemMessage") == (managed if host == "claude" else None)

    if role == "portfolio-coordinator":
        assert injected.startswith(f"{base_summary}; ")
        assert "conversational front-door portfolio-coordinator" in injected
        assert "Project Charter" in injected
        assert "PORTULA_ROLE=project-coordinator" in injected
        assert "PORTULA_PARENT_NODE=baton:portfolio" in injected
        assert "portula org done <node_id> --recursive" in injected
        assert "coordinator-handoff" in injected
    else:
        assert injected == base_summary

    if host == "agy":
        pre_payload = {
            "conversationId": f"sid-{role}",
            "invocationNum": 0,
            "artifactDirectoryPath": str(tmp_path / f"art-{role}"),
        }
        pre_out = pane_hook("pre-invocation", pre_payload, cwd=plain_home, pane=pane, **env)
        pre_injected = pre_out["injectSteps"][0]["systemMessage"]["systemMessage"]
        assert pre_injected == injected
        assert pane_hook("pre-invocation", pre_payload, cwd=plain_home, pane=pane, **env) == {}


@pytest.mark.parametrize(
    "why", ["stale-generation", "released", "other-host", "no-baton", "child-of-the-coordinator"]
)
def test_an_inherited_coordinator_environment_does_not_make_a_coordinator(repo: Path, why: str) -> None:
    env = start_baton(repo, session_id="holder")
    if why == "stale-generation":
        store_for(repo).start_baton(name="ops", host="claude", start_dir=repo, force_new=True)
    elif why == "released":
        store_for(repo).release_baton(name="ops")
    elif why == "other-host":
        env["PORTULA_HOST"] = "codex"
    elif why == "no-baton":
        env["PORTULA_BATON_NAME"] = "unknown"
    payload = {"session_id": "child", "source": "startup", "cwd": str(repo)}
    assert hook("session-start", payload, cwd=repo, host="claude", **env) == {}
    assert store_for(repo).get_session(host="claude", session_id="child") is None


def test_the_session_a_baton_names_is_the_coordinator_when_resumed_by_hand(repo: Path) -> None:
    start_baton(repo, session_id="holder")
    resumed = hook("session-start", {"session_id": "holder", "source": "resume"}, cwd=repo, host="claude")
    assert context(resumed) == "portula: role=portfolio-coordinator"


@pytest.mark.parametrize(
    "marks", [{}, {"PORTULA_LABEL": "Epic #3"}, {"PORTULA_PARENT_NODE": "baton:ops"}, {"PORTULA_PROJECT": "portula"}],
    ids=["inherited", "label", "parent", "project"],
)
@pytest.mark.parametrize("without", [(), ("PORTULA_BATON_ROLE",)], ids=["full", "no-baton-role"])
def test_a_child_with_its_coordinators_own_role_is_delegated_only_if_it_was_given_a_task(
    repo: Path, marks: dict[str, str], without: tuple[str, ...]
) -> None:
    env = start_baton(repo, role="epic-coordinator", session_id="holder")
    for key in without:
        del env[key]
    out = hook("session-start", {"session_id": "child"}, cwd=repo, host="claude", **env, **marks)
    session = store_for(repo).get_session(host="claude", session_id="child")
    if not marks:
        assert (out, session) == ({}, None)
        return
    assert context(out) == "portula: role=epic-coordinator"
    assert (session["role"], session["baton_holder"]) == ("epic-coordinator", False)
    # It has the baton's role and never the baton, wherever it says it runs.
    for action in (["--release"], ["--to", "agy"]):
        for caller in ({}, {"PORTULA_ROLE": "epic-coordinator"}, {**env, "PORTULA_SESSION_ID": "child"}):
            code, _, err = run(
                ["handoff", "--name", "ops", *action], cwd=repo, **{**caller, "CLAUDE_SESSION_ID": "child"}
            )
            assert code == 1, err
    assert store_for(repo).get_baton("ops")["status"] == "active"


@pytest.mark.parametrize("host", ["claude", "codex", "agy"])
@pytest.mark.parametrize("project", [None, "docs", "", "bad value", "p" * 129, "a\u200bb"])
def test_delegated_hook_infers_project_and_fails_open_to_parent(repo: Path, host: str, project: str | None) -> None:
    code, _, err = run(
        ["org", "register", "--id", "parent", "--role", "project-coordinator", "--project", "portula"], cwd=repo,
    )
    assert (code, err) == (0, "")
    env = {"PORTULA_ROLE": "leaf-worker", "PORTULA_PARENT_NODE": "parent"}
    if project is not None:
        env["PORTULA_PROJECT"] = project
    payload = {("conversationId" if host == "agy" else "session_id"): "worker"}
    hook("session-start", payload, cwd=repo, host=host, **env)
    node = store_for(repo).get_org_node(f"{host}:worker")
    assert node is not None and node["project"] == ("docs" if project == "docs" else "portula")
    assert store_for(repo).get_session(host=host, session_id="worker")["baton_holder"] is False


@pytest.mark.parametrize("host", ["claude", "agy"])
@pytest.mark.parametrize("project", [None, "docs", "", "bad value", "p" * 129, "a\u200bb"])
def test_helper_hook_infers_project_and_fails_open_to_parent(repo: Path, host: str, project: str | None) -> None:
    parent = f"{host}:parent"
    code, _, err = run(
        ["org", "register", "--id", parent, "--role", "project-coordinator", "--host", host,
         "--session-id", "parent", "--project", "portula"], cwd=repo,
    )
    assert (code, err) == (0, "")
    if host == "claude":
        payload = {"session_id": "parent", "agent_id": "worker"}
        worker = "claude:parent:worker"
    else:
        payload = {"conversationId": "worker", "parentConversationId": "parent"}
        worker = "agy:worker"
    env = {"PORTULA_PARENT_NODE": parent}
    if project is not None:
        env["PORTULA_PROJECT"] = project
    hook("session-start", payload, cwd=repo, host=host, **env)
    node = store_for(repo).get_org_node(worker)
    assert node is not None and node["project"] == ("docs" if project == "docs" else "portula")


@pytest.mark.parametrize("host", ["claude", "agy"])
def test_helper_project_marker_overrides_assignment_but_inherited_project_preserves_edits(repo: Path, host: str) -> None:
    start_baton(repo, host="codex", session_id="holder")
    parent = f"{host}:parent"
    parent_env = {
        "PORTULA_ROLE": "project-coordinator", "PORTULA_PARENT_NODE": "baton:ops",
        "PORTULA_LABEL": "Project task", "PORTULA_PROJECT": "portula",
    }
    key = "conversationId" if host == "agy" else "session_id"
    hook("session-start", {key: "parent"}, cwd=repo, host=host, **parent_env)
    if host == "claude":
        payload = {"session_id": "parent", "agent_id": "worker", "agent_type": "leaf-worker"}
        worker = "claude:parent:worker"
    else:
        payload = {"conversationId": "worker", "parentConversationId": "parent", "agent_type": "leaf-worker"}
        worker = "agy:worker"
    hook("session-start", payload, cwd=repo, host=host, **parent_env)
    assert store_for(repo).get_org_node(worker)["project"] == "portula"
    code, _, err = run(["org", "register", "--id", "epic", "--role", "epic-coordinator", "--parent", parent], cwd=repo)
    assert (code, err) == (0, "")
    code, _, err = run(
        ["org", "update", worker, "--parent", "epic", "--role", "reviewer", "--project", "refined"], cwd=repo,
    )
    assert (code, err) == (0, "")
    for inherited in (parent_env, {k: v for k, v in parent_env.items() if k != "PORTULA_PARENT_NODE"}):
        hook("session-start", payload, cwd=repo, host=host, **inherited)
        node = store_for(repo).get_org_node(worker)
        assert (node["parent_node_id"], node["role"], node["project"]) == ("epic", "reviewer", "refined")

    # A project supplied for the worker itself is an explicit assignment marker.
    hook("session-start", payload, cwd=repo, host=host, PORTULA_PROJECT="worker-project")
    node = store_for(repo).get_org_node(worker)
    assert (node["parent_node_id"], node["role"], node["project"]) == (parent, "leaf-worker", "worker-project")


@pytest.mark.parametrize("host", ["claude", "agy"])
@pytest.mark.parametrize(
    "change, later_project", [(["--project", "moved"], "moved"), (["--clear-project"], None)],
    ids=["changed", "cleared"],
)
def test_changing_a_parents_project_keeps_edits_to_helpers_that_share_its_launch_environment(
    repo: Path, host: str, change: list[str], later_project: str | None
) -> None:
    # Delegated by role alone: no PORTULA_PARENT_NODE shows that the helper's environment is the parent's.
    parent = f"{host}:parent"
    launch_env = {"PORTULA_ROLE": "project-coordinator", "PORTULA_PROJECT": "portula"}

    def helper(agent: str) -> tuple[dict[str, str], str]:
        if host == "claude":
            return {"session_id": "parent", "agent_id": agent}, f"claude:parent:{agent}"
        return {"conversationId": agent, "parentConversationId": "parent"}, f"agy:{agent}"

    key = "conversationId" if host == "agy" else "session_id"
    hook("session-start", {key: "parent"}, cwd=repo, host=host, **launch_env)
    payload, worker = helper("worker")
    hook("session-start", payload, cwd=repo, host=host, **launch_env)
    for argv in (
        ["org", "register", "--id", "epic", "--role", "epic-coordinator", "--parent", parent],
        ["org", "update", worker, "--parent", "epic", "--role", "reviewer"],
        ["org", "update", parent, *change],
    ):
        code, _, err = run(argv, cwd=repo)
        assert (code, err) == (0, "")
    hook("session-start", payload, cwd=repo, host=host, **launch_env)
    node = store_for(repo).get_org_node(worker)
    assert (node["parent_node_id"], node["role"], node["project"]) == ("epic", "reviewer", "portula")

    # A helper first seen after the change follows its parent, not the launch environment.
    payload, later = helper("later")
    hook("session-start", payload, cwd=repo, host=host, **launch_env)
    assert store_for(repo).get_org_node(later)["project"] == later_project


def test_project_environment_alone_never_makes_an_ordinary_session_delegated(repo: Path) -> None:
    assert hook("session-start", {"session_id": "ordinary"}, cwd=repo, host="claude", PORTULA_PROJECT="portula") == {}
    assert not store_for(repo).roots.state_root.exists()


def test_claude_helper_project_marker_updates_baton_root_assignment(repo: Path) -> None:
    start_baton(repo, role="project-coordinator", session_id="root")
    code, _, err = run(
        ["org", "register", "--id", "epic", "--role", "epic-coordinator", "--parent", "baton:ops", "--project", "old"],
        cwd=repo,
    )
    assert (code, err) == (0, "")
    payload = {"session_id": "root", "agent_id": "worker"}
    hook("session-start", payload, cwd=repo, host="claude")
    code, _, err = run(["org", "update", "claude:root:worker", "--parent", "epic"], cwd=repo)
    assert (code, err) == (0, "")
    hook("session-start", payload, cwd=repo, host="claude", PORTULA_PROJECT="docs")
    node = store_for(repo).get_org_node("claude:root:worker")
    assert (node["parent_node_id"], node["project"]) == ("baton:ops", "docs")


def test_a_delegated_session_stays_delegated_when_a_baton_takes_its_role(repo: Path) -> None:
    hook("session-start", {"session_id": "helper"}, cwd=repo, host="claude", PORTULA_ROLE="project_coordinator")
    start_baton(repo, role="project-coordinator", session_id="holder")
    store_for(repo).register_session(
        host="claude", session_id="holder", role="project-coordinator", baton_holder=True
    )
    status = json.loads(run(["status", "--json"], cwd=repo)[1])
    assert {s["session_id"]: s["baton_holder"] for s in status["active_sessions"]} == {
        "helper": False, "holder": True,
    }
    code, _, err = run(["handoff", "--release", "--name", "ops"], cwd=repo)
    assert code == 0, err
    # Releasing the baton releases its own session and leaves the helper alone.
    status = json.loads(run(["status", "--json"], cwd=repo)[1])
    assert [s["session_id"] for s in status["active_sessions"]] == ["helper"]


def test_a_coordinator_resumed_by_hand_exports_no_role_to_what_it_starts(repo: Path, tmp_path: Path) -> None:
    start_baton(repo, role="epic-coordinator", session_id="holder")
    env_file = tmp_path / "claude.env"
    out = hook("session-start", {"session_id": "holder"}, cwd=repo, host="claude", CLAUDE_ENV_FILE=str(env_file))
    assert context(out) == "portula: role=epic-coordinator"
    # Outside its pane nothing tells the coordinator's own role from a delegated one.
    assert env_file.read_text() == "export PORTULA_SESSION_ID=holder\n"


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
    env = start_baton(repo, host="codex", role="project-coordinator")
    code, _, err = run(["handoff", "--to", "agy", "--name", "ops"], cwd=repo, CODEX_THREAD_ID="w-1")
    assert code == 1
    assert "leaf-worker" in err

    # A worker that the coordinator launched inherits its environment, but is told only its own role.
    worker = hook("session-start", {"thread_id": "w-2"}, cwd=repo, **{**env, "PORTULA_ROLE": "reviewer"})
    assert context(worker) == "portula: role=reviewer"


@pytest.mark.parametrize("action", [["--to", "agy"], ["--release"]], ids=["to", "release"])
def test_an_ordinary_session_cannot_move_a_baton_whose_holder_is_not_known_yet(
    repo: Path, action: list[str]
) -> None:
    other = start_baton(repo, "other", host="codex")
    start_baton(repo, host="codex")
    argv = ["handoff", "--name", "ops", *action]
    # Neither an ordinary session nor the coordinator of another baton.
    for env in ({}, other):
        code, _, err = run(argv, cwd=repo, **env, CODEX_THREAD_ID="plain")
        assert code == 1
        assert "is not the coordinator that `portula coord` started for baton 'ops'" in err
    assert store_for(repo).get_baton("ops")["status"] == "active"
    code, _, err = run(argv, cwd=repo)  # a plain terminal
    assert code == 0, err


@pytest.mark.parametrize("payload", ["not json", "[1, 2]", json.dumps({"cwd": "/"})])
def test_hooks_fail_open_on_malformed_or_anonymous_payloads(repo: Path, tmp_path: Path, payload: str) -> None:
    assert hook("session-start", payload, cwd=repo) == {}
    assert hook("pre-invocation", payload, cwd=repo, host="agy") == {}
    assert not store_for(repo).roots.state_root.exists()
    # The same in the coordinator itself, where a valid payload would be recorded.
    env = start_baton(repo, host="agy")
    for event in ("session-start", "pre-invocation"):
        assert pane_hook(event, payload, cwd=repo, pane=Pane(tmp_path), **env) == {}
    assert store_for(repo).snapshot().sessions == []


def test_pre_invocation_reinjects_context_once_per_change_for_known_agy_sessions(
    repo: Path, tmp_path: Path
) -> None:
    artifacts = tmp_path / "artifacts"
    payload = {"conversationId": "a-9", "invocationNum": 0, "artifactDirectoryPath": str(artifacts)}

    # Unknown sessions and non-agy hosts get nothing.
    assert hook("pre-invocation", payload, cwd=repo, host="agy") == {}
    assert hook("pre-invocation", payload, cwd=repo, host="claude") == {}

    env = start_baton(repo, host="agy")
    pane = Pane(tmp_path)
    pane_hook("session-start", {"conversationId": "a-9", "cwd": str(repo)}, cwd=repo, pane=pane, **env)
    managed = "portula coord: managed coordinator baton=ops generation={} host=agy"
    first = pane_hook("pre-invocation", payload, cwd=repo, pane=pane, **env)
    assert first["terminationBehavior"] == ""
    first_msg = first["injectSteps"][0]["systemMessage"]["systemMessage"]
    assert first_msg.startswith(f"portula: role=portfolio-coordinator; {managed.format(1)}; ")
    assert "portfolio-coordinator skill" in first_msg
    assert "PORTULA_PARENT_NODE=baton:ops" in first_msg
    assert pane_hook("pre-invocation", payload, cwd=repo, pane=pane, **env) == {}
    # Later invocations of the same turn never inject.
    (artifacts / "scratch" / ".portula_hook_state.json").unlink()
    assert pane_hook("pre-invocation", {**payload, "invocationNum": 1}, cwd=repo, pane=pane, **env) == {}
    assert pane_hook("pre-invocation", payload, cwd=repo, pane=pane, **env) == first
    # The same session outside `portula coord` is no longer known to hold the baton.
    assert hook("pre-invocation", payload, cwd=repo, host="agy") == {}

    # A change in baton state injects again.
    env = start_baton(repo, host="agy", force_new=True)
    again = pane_hook("pre-invocation", payload, cwd=repo, pane=pane, **env)
    again_msg = again["injectSteps"][0]["systemMessage"]["systemMessage"]
    assert again_msg.startswith(f"portula: role=portfolio-coordinator; {managed.format(2)}; ")
    assert "portfolio-coordinator skill" in again_msg
    state = json.loads((artifacts / "scratch" / ".portula_hook_state.json").read_text())
    assert state["session_id"] == "a-9"


# --- a delegated session with the very role of the baton ----------------------------------------

SHARED_ROLES = ["project-coordinator", "epic-coordinator"]


def delegate(repo: Path, role: str, session_id: str = "helper", host: str = "claude") -> None:
    key = "conversationId" if host == "agy" else "session_id"
    out = hook("session-start", {key: session_id}, cwd=repo, host=host, PORTULA_ROLE=role)
    assert out != {}


def session_row(repo: Path, session_id: str = "helper") -> dict[str, object]:
    """The stored row, with the columns that `portula status` leaves out."""
    conn = sqlite3.connect(store_for(repo).db_path)
    conn.row_factory = sqlite3.Row
    try:
        return dict(conn.execute("SELECT * FROM sessions WHERE session_id = ?", (session_id,)).fetchone())
    finally:
        conn.close()


@pytest.mark.parametrize("role", SHARED_ROLES)
def test_a_delegated_session_resumed_in_the_pane_never_takes_a_baton_of_its_role(
    repo: Path, tmp_path: Path, role: str
) -> None:
    delegate(repo, role)
    before = session_row(repo)
    env = start_baton(repo, role=role)
    out = pane_hook(
        "session-start", {"session_id": "helper", "source": "resume"}, cwd=repo, pane=Pane(tmp_path), **env
    )
    assert context(out) == f"portula: role={role}"  # and no managed baton
    assert store_for(repo).get_baton("ops")["session_id"] is None
    assert session_row(repo) == before


@pytest.mark.parametrize("role", SHARED_ROLES)
def test_the_store_never_turns_a_delegated_session_into_a_holder(repo: Path, role: str) -> None:
    delegate(repo, role)
    before = session_row(repo)
    start_baton(repo, role=role)
    store = store_for(repo)
    assert store.adopt_coordinator_session(name="ops", generation=1, host="claude", session_id="helper") is None
    for extra in ({}, {"unless_baton_superseded": True}, {"name": "ops"}):
        assert store.register_session(
            host="claude", session_id="helper", role=role, baton_holder=True, **extra
        ) is None
    assert session_row(repo) == before
    assert before["baton_holder"] == 0
    assert store.get_baton("ops")["session_id"] is None


@pytest.mark.parametrize("role", SHARED_ROLES)
@pytest.mark.parametrize("held", [None, "holder"], ids=["no-session", "held"])
@pytest.mark.parametrize("action", [["--to", "agy"], ["--release"]], ids=["to", "release"])
def test_the_batons_role_alone_does_not_move_the_baton(
    repo: Path, role: str, held: str | None, action: list[str]
) -> None:
    start_baton(repo, role=role, session_id=held)
    before = store_for(repo).get_baton("ops")
    code, _, err = run(["handoff", "--name", "ops", *action], cwd=repo, PORTULA_ROLE=role)
    assert code == 1
    assert f"this {role} is not the coordinator that `portula coord` started for baton 'ops'" in err
    assert store_for(repo).get_baton("ops") == before


@pytest.mark.parametrize("role", SHARED_ROLES)
@pytest.mark.parametrize("action", ["to", "release"])
def test_the_store_refuses_an_unmanaged_caller_with_the_batons_role(repo: Path, role: str, action: str) -> None:
    start_baton(repo, role=role)
    store = store_for(repo)
    before = store.get_baton("ops")
    with pytest.raises(PortulaError, match="is not the coordinator that `portula coord` started"):
        if action == "to":
            store.handoff_baton(name="ops", to_host="agy", caller_role=role)
        else:
            store.release_baton(name="ops", caller_role=role)
    assert store.get_baton("ops") == before


@pytest.mark.parametrize("role", SHARED_ROLES)
@pytest.mark.parametrize("action", [["--to", "agy"], ["--release"]], ids=["to", "release"])
def test_a_baton_that_names_a_delegated_session_leaves_its_row_alone(
    repo: Path, role: str, action: list[str]
) -> None:
    delegate(repo, role)
    before = session_row(repo)
    assert (before["status"], before["baton_holder"], before["baton_released_at"]) == ("active", 0, None)
    start_baton(repo, role=role, session_id="helper")
    code, _, err = run(["handoff", "--name", "ops", *action], cwd=repo)  # a plain terminal
    assert code == 0, err
    assert store_for(repo).get_baton("ops")["session_id"] is None or action == ["--release"]
    assert session_row(repo) == before


@pytest.mark.parametrize("role", SHARED_ROLES)
@pytest.mark.parametrize("open_baton", [False, True], ids=["no-baton", "in-the-pane"])
def test_pre_invocation_tells_a_delegated_coordinator_only_its_role(
    repo: Path, tmp_path: Path, role: str, open_baton: bool
) -> None:
    delegate(repo, role, host="agy")
    payload = {"conversationId": "helper", "invocationNum": 0, "artifactDirectoryPath": str(tmp_path / "a")}
    if open_baton:
        env = start_baton(repo, host="agy", role=role)
        def fire() -> dict:
            return pane_hook("pre-invocation", payload, cwd=repo, pane=Pane(tmp_path), **env)
    else:
        def fire() -> dict:
            return hook("pre-invocation", payload, cwd=repo, host="agy")
    assert fire() == {
        "injectSteps": [{"systemMessage": {"systemMessage": f"portula: role={role}"}}],
        "terminationBehavior": "",
    }
    assert fire() == {}  # once per change


@pytest.fixture
def detached_project_env(repo: Path) -> dict[str, str]:
    state = {"PORTULA_STATE_DIR": str(repo.parent / "state")}
    code, _, err = run(
        ["org", "register", "--id", "pf:x", "--role", "portfolio-coordinator", "--host", "claude"],
        cwd=repo, **state,
    )
    assert code == 0, err
    return {
        **state,
        "PORTULA_ROLE": "project-coordinator",
        "PORTULA_PARENT_NODE": "pf:x",
        "PORTULA_PROJECT": "alpha",
        "PORTULA_LABEL": "alpha:goal",
    }


@pytest.mark.parametrize("finish_first", [False, True], ids=["running", "completed"])
@pytest.mark.parametrize("marked", [False, True], ids=["legacy", "launch-id"])
@pytest.mark.usefixtures("delegation_process_tree")
def test_inherited_project_launch_does_not_register_second_coordinator(
    repo: Path, detached_project_env: dict[str, str], monkeypatch: pytest.MonkeyPatch,
    finish_first: bool, marked: bool,
) -> None:
    launch = detached_project_env
    if marked:
        launch = {**launch, "PORTULA_PROJECT_LAUNCH_ID": "b119b6c1-5465-40f2-a91e-97756bf01d29"}
    state = {"PORTULA_STATE_DIR": launch["PORTULA_STATE_DIR"]}
    first = "11111111-1111-4111-8111-111111111111"
    second = "22222222-2222-4222-8222-222222222222"
    payload = {"hook_event_name": "SessionStart", "source": "startup", "cwd": str(repo)}
    monkeypatch.setattr(os, "getppid", lambda: 200)
    hook("session-start", {**payload, "session_id": first}, cwd=repo, host="claude", **launch)
    if finish_first:
        code, _, err = run(["org", "done", f"claude:{first}", "--outcome", "completed"], cwd=repo, **state)
        assert code == 0, err
    monkeypatch.setattr(os, "getppid", lambda: 300)  # the helper runs below the coordinator
    hook("session-start", {**payload, "session_id": second}, cwd=repo, host="claude", **launch)

    code, out, err = run(["org", "--all", "--json"], cwd=repo, **state)
    assert code == 0, err
    project_nodes = [n for n in json.loads(out)["nodes"] if n["project"] == "alpha"]
    assert [(n["node_id"], n["role"], n["status"], n["outcome"]) for n in project_nodes] == [
        (
            f"claude:{first}", "project-coordinator", "done" if finish_first else "active",
            "completed" if finish_first else None,
        ),
    ]


@pytest.fixture
def delegation_process_tree(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    if os.name == "nt":
        pytest.skip("exercises Linux /proc-based process lineage")
    proc = tmp_path / "proc"
    for pid, ppid in ((1, 0), (100, 1), (200, 100), (300, 200)):
        entry = proc / str(pid)
        entry.mkdir(parents=True)
        (entry / "stat").write_text(f"{pid} (agent) S {ppid} {pid} {pid} 0\n", encoding="utf-8")
    monkeypatch.setattr(process, "_PROC", proc)


@pytest.mark.usefixtures("delegation_process_tree")
@pytest.mark.parametrize(
    ("variable", "value", "field"),
    [
        ("PORTULA_ROLE", "leaf-worker", "role"),
        ("PORTULA_PARENT_NODE", "claude:coordinator", "parent_node_id"),
        ("PORTULA_LABEL", "alpha: independent task", "label"),
    ],
)
def test_explicit_assignment_can_register_below_a_detached_launch(
    repo: Path, detached_project_env: dict[str, str], monkeypatch: pytest.MonkeyPatch,
    variable: str, value: str, field: str,
) -> None:
    launch = {**detached_project_env, "PORTULA_PROJECT_LAUNCH_ID": "b119b6c1-5465-40f2-a91e-97756bf01d29"}
    monkeypatch.setattr(os, "getppid", lambda: 200)
    hook("session-start", {"session_id": "coordinator", "source": "startup"}, cwd=repo, host="claude", **launch)
    child = {**launch, variable: value}
    monkeypatch.setattr(os, "getppid", lambda: 300)
    if variable == "PORTULA_ROLE":
        # The role changed, but the parent's portfolio ID is still in the launch environment.
        assert hook("session-start", {"thread_id": "worker"}, cwd=repo, host="codex", **child) == {}
        assert all(row[0] != "codex:worker" for row in alpha_rows(repo, launch))
        child["PORTULA_PARENT_NODE"] = "claude:coordinator"
    hook("session-start", {"thread_id": "worker", "source": "startup"}, cwd=repo, host="codex", **child)
    code, out, err = run(["org", "--json"], cwd=repo, PORTULA_STATE_DIR=launch["PORTULA_STATE_DIR"])
    assert code == 0, err
    nodes = {n["node_id"]: n for n in json.loads(out)["nodes"]}
    assert nodes["claude:coordinator"]["role"] == "project-coordinator"
    worker = nodes["codex:worker"]
    if variable == "PORTULA_LABEL":  # only the label is its own: still a worker under the coordinator
        # Process lineage repairs it, which drops the label as it did before.
        assert (worker["role"], worker["parent_node_id"]) == ("leaf-worker", "claude:coordinator")
    else:
        assert worker[field] == value


def start(repo: Path, session: str, env: dict[str, str], source: str = "startup") -> dict:
    return hook("session-start", {"session_id": session, "source": source}, cwd=repo, host="claude", **env)


def alpha_rows(repo: Path, env: dict[str, str]) -> list[tuple[str, str, str]]:
    code, out, err = run(["org", "--all", "--json"], cwd=repo, PORTULA_STATE_DIR=env["PORTULA_STATE_DIR"])
    assert code == 0, err
    return sorted(
        (n["node_id"], n["role"], n["status"]) for n in json.loads(out)["nodes"] if n["project"] == "alpha"
    )


def org(repo: Path, env: dict[str, str], *argv: str) -> None:
    code, _, err = run(["org", *argv], cwd=repo, PORTULA_STATE_DIR=env["PORTULA_STATE_DIR"])
    assert code == 0, err


def register_coordinator(repo: Path, env: dict[str, str], node_id: str, *extra: str) -> None:
    org(repo, env, "register", "--id", node_id, "--role", "project-coordinator", "--parent", "pf:x",
        "--project", "alpha", "--host", "claude", *extra)


LAUNCH_ID = {"PORTULA_PROJECT_LAUNCH_ID": "b119b6c1-5465-40f2-a91e-97756bf01d29"}
COORDINATOR = "project-coordinator"


@pytest.mark.parametrize("marker", [{}, LAUNCH_ID], ids=["legacy", "launch-id"])
def test_a_helper_that_arrived_first_is_corrected_with_existing_commands(
    repo: Path, detached_project_env: dict[str, str], marker: dict[str, str]
) -> None:
    launch = {**detached_project_env, **marker}
    start(repo, "helper", launch)
    assert start(repo, "coordinator", launch) == {}

    org(repo, launch, "done", "claude:helper")
    register_coordinator(repo, launch, "claude:coordinator", "--session-id", "coordinator",
                         "--label", "alpha:goal")
    start(repo, "late-helper", launch)

    assert alpha_rows(repo, launch) == [
        ("claude:coordinator", COORDINATOR, "active"), ("claude:helper", COORDINATOR, "done"),
    ]


def test_the_corrected_coordinator_can_resume_with_the_same_launch_id(
    repo: Path, detached_project_env: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("portula.hooks.ancestor_pids", lambda **kwargs: [])
    launch = {**detached_project_env, **LAUNCH_ID}
    assert context(start(repo, "helper", launch)) == "portula: role=project-coordinator"
    assert start(repo, "coordinator", launch) == {}

    org(repo, launch, "done", "claude:helper")
    register_coordinator(repo, launch, "claude:coordinator", "--session-id", "coordinator",
                         "--label", "alpha:goal")

    resumed = start(repo, "coordinator", launch, source="resume")
    assert resumed.get("hookSpecificOutput", {}).get("additionalContext") == "portula: role=project-coordinator"
    assert context(start(repo, "coordinator", launch, source="resume")) == "portula: role=project-coordinator"
    assert start(repo, "late-helper", launch) == {}
    assert alpha_rows(repo, launch) == [
        ("claude:coordinator", COORDINATOR, "active"), ("claude:helper", COORDINATOR, "done"),
    ]


@pytest.mark.parametrize("marker", [{}, LAUNCH_ID], ids=["legacy", "launch-id"])
@pytest.mark.parametrize(
    "extra", [["--label", "alpha:goal"], [], ["relabelled"]], ids=["labelled", "no-label", "relabelled"]
)
def test_a_coordinator_added_by_org_register_counts_as_the_first(
    repo: Path, detached_project_env: dict[str, str], marker: dict[str, str], extra: list[str]
) -> None:
    launch = {**detached_project_env, **marker}
    relabel = extra == ["relabelled"]
    register_coordinator(repo, launch, "project:alpha", *(["--label", "alpha:goal"] if relabel else extra))
    if relabel:
        org(repo, launch, "update", "project:alpha", "--status", "waiting", "--label", "alpha: asking")

    assert start(repo, "descendant", launch) == {}

    assert [row[0] for row in alpha_rows(repo, launch)] == ["project:alpha"]


@pytest.mark.usefixtures("delegation_process_tree")
def test_a_descendant_of_a_finished_fallback_coordinator_does_not_reopen_the_project(
    repo: Path, detached_project_env: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    launch = {**detached_project_env, **LAUNCH_ID}
    register_coordinator(repo, launch, "project:alpha", "--pid", "200", "--label", "alpha:goal")
    org(repo, launch, "done", "project:alpha", "--outcome", "completed")
    monkeypatch.setattr(os, "getppid", lambda: 300)

    assert start(repo, "descendant", launch) == {}

    assert alpha_rows(repo, launch) == [("project:alpha", COORDINATOR, "done")]


def test_two_workers_with_the_same_explicit_parent_both_register(
    repo: Path, detached_project_env: dict[str, str]
) -> None:
    for marker in ({}, LAUNCH_ID):
        launch = {**detached_project_env, **marker}
        tag = "id" if marker else "legacy"
        start(repo, "coordinator", launch)
        worker = {**launch, "PORTULA_PARENT_NODE": "claude:coordinator"}
        start(repo, f"{tag}-one", worker)
        start(repo, f"{tag}-two", worker)

    assert [row[0] for row in alpha_rows(repo, detached_project_env)] == [
        "claude:coordinator", "claude:id-one", "claude:id-two", "claude:legacy-one", "claude:legacy-two",
    ]


@pytest.mark.parametrize("marker", [{}, LAUNCH_ID], ids=["legacy", "launch-id"])
def test_two_delegated_project_coordinator_siblings_can_both_resume(
    repo: Path, detached_project_env: dict[str, str], marker: dict[str, str]
) -> None:
    launch = {**detached_project_env, **marker}
    start(repo, "coordinator", launch)
    child = {**launch, "PORTULA_PARENT_NODE": "claude:coordinator"}
    for session in ("child-a", "child-b"):
        assert context(start(repo, session, child)) == "portula: role=project-coordinator"

    assert context(start(repo, "child-a", child, source="resume")) == "portula: role=project-coordinator"
    assert context(start(repo, "child-b", child, source="resume")) == "portula: role=project-coordinator"


def test_an_already_known_coordinator_can_resume_after_a_matching_launch_correction(
    repo: Path, detached_project_env: dict[str, str]
) -> None:
    original = {**detached_project_env, "PORTULA_PROJECT_LAUNCH_ID": "11111111-1111-4111-8111-111111111111"}
    corrected = {**detached_project_env, "PORTULA_PROJECT_LAUNCH_ID": "22222222-2222-4222-8222-222222222222"}
    start(repo, "coordinator", original)
    org(repo, original, "done", "claude:coordinator", "--outcome", "completed")

    assert context(start(repo, "helper", corrected)) == "portula: role=project-coordinator"
    org(repo, corrected, "done", "claude:helper")
    register_coordinator(
        repo, corrected, "claude:coordinator", "--session-id", "coordinator", "--label", "alpha:goal"
    )

    resumed = start(repo, "coordinator", corrected, source="resume")
    assert context(resumed) == "portula: role=project-coordinator"
    assert start(repo, "late-helper", corrected) == {}
    assert alpha_rows(repo, corrected) == [
        ("claude:coordinator", COORDINATOR, "active"), ("claude:helper", COORDINATOR, "done"),
    ]


def test_antigravity_pre_invocation_suppresses_a_displaced_launch_owner(
    repo: Path, tmp_path: Path, detached_project_env: dict[str, str]
) -> None:
    launch = {**detached_project_env, **LAUNCH_ID}
    helper_payload = {"conversationId": "helper", "source": "startup", "cwd": str(repo)}
    owner_payload = {"conversationId": "coordinator", "source": "startup", "cwd": str(repo)}
    hook("session-start", helper_payload, cwd=repo, host="agy", **launch)
    assert hook("session-start", owner_payload, cwd=repo, host="agy", **launch) == {}

    org(repo, launch, "done", "agy:helper")
    org(
        repo, launch, "register", "--id", "agy:coordinator", "--role", "project-coordinator",
        "--parent", "pf:x", "--project", "alpha", "--label", "alpha:goal", "--host", "agy",
        "--session-id", "coordinator",
    )
    owner = hook("session-start", owner_payload, cwd=repo, host="agy", **launch)
    assert owner["injectSteps"][0]["systemMessage"]["systemMessage"] == "portula: role=project-coordinator"
    assert hook("session-start", {**helper_payload, "source": "resume"}, cwd=repo, host="agy", **launch) == {}

    artifacts = tmp_path / "artifacts"
    pre_invocation = hook(
        "pre-invocation",
        {"conversationId": "helper", "invocationNum": 0, "artifactDirectoryPath": str(artifacts)},
        cwd=repo,
        host="agy",
        **launch,
    )
    assert pre_invocation == {}
    assert not (artifacts / "scratch" / ".portula_hook_state.json").exists()


def test_a_successor_with_the_same_legacy_values_registers_after_the_first_is_done(
    repo: Path, detached_project_env: dict[str, str]
) -> None:
    launch = detached_project_env
    start(repo, "first", launch)
    org(repo, launch, "done", "claude:first", "--outcome", "completed")

    assert "role=project-coordinator" in context(start(repo, "successor", launch))
    assert start(repo, "helper", launch) == {}

    assert alpha_rows(repo, launch) == [
        ("claude:first", COORDINATOR, "done"), ("claude:successor", COORDINATOR, "active"),
    ]


def test_a_legacy_successor_registers_after_the_resumed_coordinator_is_closed(
    repo: Path, detached_project_env: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("portula.hooks.ancestor_pids", lambda **kwargs: [])
    launch = detached_project_env
    assert context(start(repo, "first", launch)) == "portula: role=project-coordinator"
    org(repo, launch, "done", "claude:first", "--outcome", "completed")
    assert context(start(repo, "first", launch, source="resume")) == "portula: role=project-coordinator"
    assert start(repo, "helper", launch) == {}
    org(repo, launch, "done", "claude:first", "--outcome", "completed")

    successor = start(repo, "successor", launch)
    assert successor.get("hookSpecificOutput", {}).get("additionalContext") == "portula: role=project-coordinator"
    assert alpha_rows(repo, launch) == [
        ("claude:first", COORDINATOR, "done"), ("claude:successor", COORDINATOR, "active"),
    ]


def test_resuming_an_older_legacy_coordinator_preserves_the_newer_held_claim(
    repo: Path, detached_project_env: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("portula.hooks.ancestor_pids", lambda **kwargs: [])
    launch = detached_project_env
    start(repo, "first", launch)
    org(repo, launch, "done", "claude:first", "--outcome", "completed")
    start(repo, "successor", launch)
    org(repo, launch, "done", "claude:successor", "--outcome", "completed")

    assert context(start(repo, "successor", launch, source="resume")) == "portula: role=project-coordinator"
    assert start(repo, "helper-after-successor-resume", launch) == {}

    start(repo, "first", launch, source="resume")
    org(repo, launch, "done", "claude:first", "--outcome", "completed")
    assert start(repo, "helper-after-first-close", launch) == {}

    org(repo, launch, "done", "claude:successor", "--outcome", "completed")
    assert context(start(repo, "next-successor", launch)) == "portula: role=project-coordinator"
    assert alpha_rows(repo, launch) == [
        ("claude:first", COORDINATOR, "done"),
        ("claude:next-successor", COORDINATOR, "active"),
        ("claude:successor", COORDINATOR, "done"),
    ]


def test_a_transferred_launch_claim_rejects_the_original_helper_on_resume(
    repo: Path, detached_project_env: dict[str, str], monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setattr("portula.hooks.ancestor_pids", lambda **kwargs: [])
    launch = {**detached_project_env, **LAUNCH_ID}
    env_file = tmp_path / "claude.env"
    hook_env = {**launch, "CLAUDE_ENV_FILE": str(env_file)}
    assert context(start(repo, "helper", hook_env)) == "portula: role=project-coordinator"
    assert start(repo, "coordinator", hook_env) == {}

    org(repo, launch, "done", "claude:helper")
    register_coordinator(repo, launch, "claude:coordinator", "--session-id", "coordinator",
                         "--label", "alpha:goal")
    assert context(start(repo, "coordinator", hook_env, source="resume")) == (
        "portula: role=project-coordinator"
    )
    assert start(repo, "late-helper", hook_env) == {}
    before_displaced_resume = env_file.read_text(encoding="utf-8")

    displaced_resume = start(repo, "helper", hook_env, source="resume")
    assert displaced_resume == {}
    assert env_file.read_text(encoding="utf-8") == before_displaced_resume


@pytest.mark.parametrize("first_marker", [{}, LAUNCH_ID], ids=["legacy", "launch-id"])
def test_resuming_a_finished_coordinator_does_not_let_an_inherited_session_reopen_the_project(
    repo: Path, detached_project_env: dict[str, str], first_marker: dict[str, str]
) -> None:
    launch = detached_project_env
    start(repo, "first", {**launch, **first_marker})
    org(repo, launch, "done", "claude:first", "--outcome", "completed")
    org(repo, launch, "update", "claude:first", "--label", "alpha: finished")

    start(repo, "first", launch, source="resume")
    assert start(repo, "helper", launch) == {}

    assert alpha_rows(repo, launch) == [("claude:first", COORDINATOR, "done")]


@pytest.mark.usefixtures("delegation_process_tree")
def test_session_start_demotes_passively_inherited_delegated_coordinator_under_proc_ancestor(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    delegated_env = {
        **start_baton(repo, name="portfolio", session_id="holder"),
        "PORTULA_ROLE": "project-coordinator",
        "PORTULA_PARENT_NODE": "baton:portfolio",
        "PORTULA_PROJECT": "portula",
        "PORTULA_LABEL": "portula: epic 40",
    }

    monkeypatch.setattr(os, "getppid", lambda: 200)
    first = hook("session-start", {"session_id": "proj-1"}, cwd=repo, host="claude", **delegated_env)
    assert context(first) == "portula: role=project-coordinator"

    env_file = tmp_path / "nested.env"
    monkeypatch.setattr(os, "getppid", lambda: 300)
    second = hook(
        "session-start",
        {"thread_id": "nested-worker"},
        cwd=repo,
        host="codex",
        CLAUDE_ENV_FILE=str(env_file),
        **delegated_env,
    )
    assert context(second) == (
        "portula: role=leaf-worker; portula env-leak repair: "
        "inherited_env_leak=true "
        "proc_ancestor_node_id=claude:proj-1 "
        "env_claimed_parent_id=baton:portfolio "
        "env_claimed_role=project-coordinator"
    )
    assert env_file.read_text(encoding="utf-8") == (
        "export PORTULA_SESSION_ID=nested-worker\n"
        "export PORTULA_ROLE=leaf-worker\n"
        "export PORTULA_PARENT_NODE=claude:proj-1\n"
        "unset PORTULA_LABEL\n"
    )
    store = store_for(repo)
    assert store.get_session(host="codex", session_id="nested-worker")["role"] == "leaf-worker"
    nested_node = store.get_org_node("codex:nested-worker")
    assert nested_node is not None
    assert (
        nested_node["parent_node_id"],
        nested_node["role"],
        nested_node["project"],
        nested_node["label"],
    ) == ("claude:proj-1", "leaf-worker", "portula", None)

