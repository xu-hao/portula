"""Focused tests for ``/proc`` ancestor PID walking, PID liveness, and passive env-leak repair."""

from __future__ import annotations

import io
import json
import os
from pathlib import Path
import subprocess

import pytest

pytestmark = pytest.mark.skipif(os.name == "nt", reason="exercises Linux /proc lineage and process metadata")

from coordinator_pane import Pane
from portula import hooks, process
from portula.cli import main as cli_main
from portula.config import load_config
from portula.coord import build_baton_env_vars
from portula.store import BatonStore
from portula.validation import PortulaError

_STRIP = ("PORTULA_", "CLAUDE_", "CODEX_", "AGY_", "ANTIGRAVITY_")


def clean_env(**extra: str) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith(_STRIP)}
    env.update(extra)
    return env


def run_cli(
    argv: list[str],
    *,
    cwd: Path,
    stdin_text: str = "",
    **env: str,
) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    code = cli_main(
        argv,
        stdin=io.StringIO(stdin_text),
        stdout=out,
        stderr=err,
        env=clean_env(**env),
        cwd=cwd,
    )
    return code, out.getvalue(), err.getvalue()


def fire_hook(
    event: str,
    payload: MappingLike,
    *,
    cwd: Path,
    host: str | None = None,
    now: str | None = None,
    **env: str,
) -> dict[str, object]:
    argv = ["hook", event]
    if host is not None:
        argv.extend(["--host", host])
    if now is not None:
        argv.extend(["--now", now])
    code, out, err = run_cli(argv, cwd=cwd, stdin_text=json.dumps(payload), **env)
    assert (code, err) == (0, "")
    parsed = json.loads(out)
    assert isinstance(parsed, dict)
    return parsed


MappingLike = dict[str, object]


def store_for(repo: Path) -> BatonStore:
    return BatonStore(load_config(start_dir=repo).roots)


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    path = tmp_path / "repo"
    path.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "main", str(path)], check=True)
    return path


class FakeProc:
    """Synthetic ``/proc`` tree helper for deterministic ancestor and liveness tests."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.root.mkdir(parents=True, exist_ok=True)

    def add(
        self,
        pid: int,
        ppid: int,
        *,
        state: str = "S",
        comm: str = "agent",
        argv: tuple[str, ...] = (),
        pgrp: int | None = None,
    ) -> Path:
        entry = self.root / str(pid)
        entry.mkdir(parents=True, exist_ok=True)
        grp = pid if pgrp is None else pgrp
        (entry / "stat").write_text(
            f"{pid} ({comm}) {state} {ppid} {grp} {grp} 0\n",
            encoding="utf-8",
        )
        if argv:
            (entry / "cmdline").write_bytes(b"\0".join(a.encode("utf-8") for a in argv) + b"\0")
        return entry


# ---------------------------------------------------------------------------
# 1. Process helpers: ancestor_pids() and is_pid_alive()
# ---------------------------------------------------------------------------


def test_ancestor_pids_and_is_pid_alive_on_real_proc() -> None:
    own_pid = os.getpid()
    ppid = os.getppid()
    assert process.is_pid_alive(own_pid) is True
    assert process.is_pid_alive(ppid) is True

    assert process.ancestor_pids(start_pid=own_pid)[0] == own_pid
    ancs = process.ancestor_pids()
    if ppid > 1:
        assert ancs[0] == ppid
        assert all(pid > 1 for pid in ancs)
    else:
        assert ancs == []


def test_is_pid_alive_handles_live_zombie_dead_missing_malformed_and_unreadable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = FakeProc(tmp_path / "proc")
    monkeypatch.setattr(process, "_PROC", fake.root)

    fake.add(100, 1, state="S", comm="claude")
    fake.add(101, 100, state="R", comm="weird (nested)\ncmd name")
    fake.add(102, 100, state="Z", comm="defunct")
    fake.add(103, 100, state="X", comm="dead-upper")
    fake.add(104, 100, state="x", comm="dead-lower")

    malformed = fake.root / "105"
    malformed.mkdir()
    (malformed / "stat").write_text("not a valid proc stat line\n", encoding="utf-8")

    empty = fake.root / "106"
    empty.mkdir()
    (empty / "stat").write_text("", encoding="utf-8")

    assert process.is_pid_alive(100) is True
    assert process.is_pid_alive(101) is True
    assert process.is_pid_alive(102) is False
    assert process.is_pid_alive(103) is False
    assert process.is_pid_alive(104) is False
    assert process.is_pid_alive(105) is False
    assert process.is_pid_alive(106) is False
    assert process.is_pid_alive(999999) is False

    for bad_pid in (0, -1, -99, True, False):
        assert process.is_pid_alive(bad_pid) is False  # type: ignore[arg-type]

    if os.geteuid() != 0:
        unreadable = fake.add(107, 100, state="S")
        stat_file = unreadable / "stat"
        stat_file.chmod(0o000)
        try:
            assert process.is_pid_alive(107) is False
        finally:
            stat_file.chmod(0o644)

    monkeypatch.setattr(process, "_PROC", tmp_path / "missing-proc")
    assert process.is_pid_alive(100) is False


def test_ancestor_pids_stops_on_init_cycles_missing_unreadable_and_max_depth(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = FakeProc(tmp_path / "proc")
    monkeypatch.setattr(process, "_PROC", fake.root)

    # Normal chain: 400 -> 300 -> 200 -> 100 -> 1
    fake.add(1, 0)
    fake.add(100, 1)
    fake.add(200, 100, comm="cmd (with) spaces")
    fake.add(300, 200)
    fake.add(400, 300)

    monkeypatch.setattr(process.os, "getppid", lambda: 400)
    assert process.ancestor_pids() == [400, 300, 200, 100]
    assert process.ancestor_pids(start_pid=300) == [300, 200, 100]
    assert process.ancestor_pids(start_pid=400, max_depth=2) == [400, 300]
    assert process.ancestor_pids(start_pid=400, max_depth=0) == []
    assert process.ancestor_pids(start_pid=1) == []
    assert process.ancestor_pids(start_pid=0) == []

    # Self-cycle: 500 -> 500
    fake.add(500, 500)
    assert process.ancestor_pids(start_pid=500) == [500]

    # Multi-node cycle: 602 -> 601 -> 602
    fake.add(601, 602)
    fake.add(602, 601)
    assert process.ancestor_pids(start_pid=602) == [602, 601]

    # Broken mid-chain: 702 -> 701 -> 700 (700 missing)
    fake.add(701, 700)
    fake.add(702, 701)
    assert process.ancestor_pids(start_pid=702) == [702, 701]

    # Unreadable / missing /proc root fails closed to []
    monkeypatch.setattr(process, "_PROC", tmp_path / "no-proc")
    assert process.ancestor_pids() == []


# ---------------------------------------------------------------------------
# 2. Passive PORTULA_* env-inheritance leak repair & provenance
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("child_host", ["codex", "claude", "agy"])
def test_passive_env_inheritance_repairs_duplicate_project_coordinator_into_leaf_worker(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, child_host: str
) -> None:
    fake = FakeProc(tmp_path / "proc")
    fake.add(1, 0)
    fake.add(100, 1, comm="tmux")
    fake.add(200, 100, comm="claude")
    fake.add(250, 200, comm="bash")
    fake.add(300, 250, comm=child_host)
    monkeypatch.setattr(process, "_PROC", fake.root)

    store = store_for(repo)
    baton, _ = store.start_baton(
        name="portfolio",
        host="claude",
        start_dir=repo,
        session_id="front-door",
        status="active",
        now="2026-12-29T09:00:00Z",
    )
    baton_env = build_baton_env_vars(baton, state_root=store.roots.state_root)

    # Portfolio delegates project-coordinator A (pid=200) under baton:portfolio.
    proj_env = {
        **baton_env,
        "PORTULA_ROLE": "project-coordinator",
        "PORTULA_PARENT_NODE": "baton:portfolio",
        "PORTULA_PROJECT": "alpha",
        "PORTULA_LABEL": "alpha: ship core epic",
    }
    monkeypatch.setattr(os, "getppid", lambda: 200)
    out_a = fire_hook(
        "session-start",
        {"session_id": "proj-a", "cwd": str(repo)},
        cwd=repo,
        host="claude",
        now="2026-12-29T09:01:00Z",
        **proj_env,
    )
    assert out_a["hookSpecificOutput"]["additionalContext"] == "portula: role=project-coordinator"  # type: ignore[index]
    node_a = store.get_org_node("claude:proj-a")
    assert node_a is not None
    assert (
        node_a["parent_node_id"],
        node_a["role"],
        node_a["project"],
        node_a["label"],
        node_a["pid"],
    ) == ("baton:portfolio", "project-coordinator", "alpha", "alpha: ship core epic", 200)

    # Verify structured provenance directly before firing the CLI hook.
    monkeypatch.setattr(os, "getppid", lambda: 300)
    resolution = hooks.resolve_delegated_lineage(
        store,
        host=child_host,
        session_id="nested-1",
        delegated_role="project-coordinator",
        env=clean_env(**proj_env),
    )
    assert resolution.inherited_env_leak is True
    assert resolution.proc_ancestor_node_id == "claude:proj-a"
    assert resolution.env_claimed_parent_id == "baton:portfolio"
    assert resolution.env_claimed_role == "project-coordinator"
    assert resolution.role == "leaf-worker"
    assert resolution.parent_node_id == "claude:proj-a"
    assert resolution.label is None
    assert resolution.project is None

    # A spawns nested CLI subprocess B (pid=300 via shell pid=250) passively inheriting proj_env!
    env_file = tmp_path / f"{child_host}.env"
    sid_key = "conversationId" if child_host == "agy" else (
        "thread_id" if child_host == "codex" else "session_id"
    )
    out_b = fire_hook(
        "session-start",
        {sid_key: "nested-1", "cwd": str(repo)},
        cwd=repo,
        host=child_host,
        now="2026-12-29T09:02:00Z",
        CLAUDE_ENV_FILE=str(env_file),
        **proj_env,
    )

    expected_summary = (
        "portula: role=leaf-worker; portula env-leak repair: "
        "inherited_env_leak=true "
        "proc_ancestor_node_id=claude:proj-a "
        "env_claimed_parent_id=baton:portfolio "
        "env_claimed_role=project-coordinator"
    )
    if child_host == "agy":
        assert out_b == {
            "injectSteps": [{"systemMessage": {"systemMessage": expected_summary}}],
        }
        pre_out = fire_hook(
            "pre-invocation",
            {
                "conversationId": "nested-1",
                "invocationNum": 0,
                "artifactDirectoryPath": str(tmp_path / "agy-art"),
            },
            cwd=repo,
            host="agy",
            **proj_env,
        )
        assert pre_out["injectSteps"][0]["systemMessage"]["systemMessage"] == (  # type: ignore[index]
            "portula: role=leaf-worker"
        )
    else:
        assert out_b["hookSpecificOutput"]["additionalContext"] == expected_summary  # type: ignore[index]
        assert env_file.read_text(encoding="utf-8") == (
            "export PORTULA_SESSION_ID=nested-1\n"
            "export PORTULA_ROLE=leaf-worker\n"
            "export PORTULA_PARENT_NODE=claude:proj-a\n"
            "unset PORTULA_LABEL\n"
        )

    # Verify sessions table consistency.
    sess_b = store.get_session(host=child_host, session_id="nested-1")
    assert sess_b is not None
    assert (sess_b["role"], sess_b["status"], sess_b["baton_holder"]) == (
        "leaf-worker",
        "active",
        False,
    )

    # Verify org_nodes hierarchy: attached under claude:proj-a (NOT baton:portfolio), cleared label,
    # inherited claude:proj-a's current project ("alpha"), role overridden to leaf-worker.
    child_node_id = f"{child_host}:nested-1"
    node_b = store.get_org_node(child_node_id)
    assert node_b is not None
    assert (
        node_b["parent_node_id"],
        node_b["baton"],
        node_b["role"],
        node_b["project"],
        node_b["label"],
        node_b["pid"],
    ) == ("claude:proj-a", "portfolio", "leaf-worker", "alpha", None, 300)

    # Recursive completion of claude:proj-a closes nested-1 as part of its subtree!
    code, done_out, err = run_cli(
        ["org", "done", "claude:proj-a", "--recursive", "--json", "--now", "2026-12-29T09:03:00Z"],
        cwd=repo,
    )
    assert (code, err) == (0, "")
    done_payload = json.loads(done_out)
    assert set(done_payload["updated_node_ids"]) == {"claude:proj-a", child_node_id}


def test_valid_explicit_child_export_and_multihop_proc_chain(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = FakeProc(tmp_path / "proc")
    # 1 -> 100 -> 200 (proj) -> 250 (sh) -> 300 (epic) -> 350 (sh) -> 375 (python) -> 400 (worker)
    # Also sibling 201 -> 100 (second independent project-coordinator, NOT under 200!)
    fake.add(1, 0)
    fake.add(100, 1)
    fake.add(200, 100)
    fake.add(201, 100)
    fake.add(250, 200)
    fake.add(300, 250)
    fake.add(350, 300)
    fake.add(375, 350)
    fake.add(400, 375)
    fake.add(450, 300)
    monkeypatch.setattr(process, "_PROC", fake.root)

    store = store_for(repo)
    store.start_baton(
        name="portfolio",
        host="claude",
        start_dir=repo,
        session_id="front-door",
        status="active",
        now="2026-12-29T10:00:00Z",
    )

    # 1. Start proj-1 (pid=200)
    proj1_env = {
        "PORTULA_ROLE": "project-coordinator",
        "PORTULA_PARENT_NODE": "baton:portfolio",
        "PORTULA_PROJECT": "alpha",
        "PORTULA_LABEL": "alpha: charter",
    }
    monkeypatch.setattr(os, "getppid", lambda: 200)
    fire_hook("session-start", {"session_id": "proj-1"}, cwd=repo, host="claude", **proj1_env)

    # 2. Sibling OS process (pid=201 -> 100, NOT under 200) starts proj-2 legitimately under baton:portfolio!
    proj2_env = {
        "PORTULA_ROLE": "project-coordinator",
        "PORTULA_PARENT_NODE": "baton:portfolio",
        "PORTULA_PROJECT": "beta",
        "PORTULA_LABEL": "beta: charter",
    }
    monkeypatch.setattr(os, "getppid", lambda: 201)
    fire_hook("session-start", {"session_id": "proj-2"}, cwd=repo, host="claude", **proj2_env)
    proj2 = store.get_org_node("claude:proj-2")
    assert proj2 is not None
    assert (proj2["parent_node_id"], proj2["role"], proj2["project"], proj2["label"]) == (
        "baton:portfolio",
        "project-coordinator",
        "beta",
        "beta: charter",
    )

    # 3. Valid explicit child export under proj-1 (pid=300 -> 250 -> 200): PORTULA_PARENT_NODE == A.node_id!
    epic_env = {
        "PORTULA_ROLE": "epic-coordinator",
        "PORTULA_PARENT_NODE": "claude:proj-1",
        "PORTULA_LABEL": "Epic #40",
    }
    monkeypatch.setattr(os, "getppid", lambda: 300)
    res_epic = hooks.resolve_delegated_lineage(
        store,
        host="claude",
        session_id="epic-40",
        delegated_role="epic-coordinator",
        env=clean_env(**epic_env),
    )
    assert res_epic.inherited_env_leak is False
    assert res_epic.proc_ancestor_node_id == "claude:proj-1"
    assert res_epic.env_claimed_parent_id == "claude:proj-1"
    assert res_epic.env_claimed_role == "epic-coordinator"

    env_file = tmp_path / "epic.env"
    out_epic = fire_hook(
        "session-start",
        {"session_id": "epic-40"},
        cwd=repo,
        host="claude",
        CLAUDE_ENV_FILE=str(env_file),
        **epic_env,
    )
    assert out_epic["hookSpecificOutput"]["additionalContext"] == "portula: role=epic-coordinator"  # type: ignore[index]
    assert "export PORTULA_ROLE=epic-coordinator\n" in env_file.read_text(encoding="utf-8")
    epic_node = store.get_org_node("claude:epic-40")
    assert epic_node is not None
    assert (epic_node["parent_node_id"], epic_node["role"], epic_node["project"], epic_node["label"]) == (
        "claude:proj-1",
        "epic-coordinator",
        "alpha",
        "Epic #40",
    )

    # 4. Valid same-role sub-epic export (PORTULA_PARENT_NODE == claude:epic-40, PORTULA_ROLE == epic-coordinator):
    sub_epic_env = {
        "PORTULA_ROLE": "epic-coordinator",
        "PORTULA_PARENT_NODE": "claude:epic-40",
        "PORTULA_LABEL": "Sub-epic #40a",
    }
    monkeypatch.setattr(os, "getppid", lambda: 450)
    out_sub = fire_hook("session-start", {"session_id": "sub-epic-40a"}, cwd=repo, host="claude", **sub_epic_env)
    assert out_sub["hookSpecificOutput"]["additionalContext"] == "portula: role=epic-coordinator"  # type: ignore[index]
    sub_node = store.get_org_node("claude:sub-epic-40a")
    assert sub_node is not None
    assert (sub_node["parent_node_id"], sub_node["role"], sub_node["label"]) == (
        "claude:epic-40",
        "epic-coordinator",
        "Sub-epic #40a",
    )

    # 5. Multi-hop passive leak (pid=400 -> 375 -> 350 -> 300 -> 250 -> 200) inherits epic_env:
    # nearest tracked live ancestor is claude:epic-40 (pid=300), NOT claude:proj-1 (pid=200)!
    monkeypatch.setattr(os, "getppid", lambda: 400)
    out_leaf = fire_hook("session-start", {"thread_id": "worker-43"}, cwd=repo, host="codex", **epic_env)
    assert out_leaf["hookSpecificOutput"]["additionalContext"] == (  # type: ignore[index]
        "portula: role=leaf-worker; portula env-leak repair: "
        "inherited_env_leak=true "
        "proc_ancestor_node_id=claude:epic-40 "
        "env_claimed_parent_id=claude:proj-1 "
        "env_claimed_role=epic-coordinator"
    )
    leaf_node = store.get_org_node("codex:worker-43")
    assert leaf_node is not None
    assert (
        leaf_node["parent_node_id"],
        leaf_node["role"],
        leaf_node["project"],
        leaf_node["label"],
    ) == ("claude:epic-40", "leaf-worker", "alpha", None)


def test_shared_pid_native_helper_and_dead_or_done_ancestors_do_not_break_leak_detection(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = FakeProc(tmp_path / "proc")
    fake.add(1, 0)
    fake.add(100, 1)
    fake.add(200, 100)
    fake.add(300, 200)
    fake.add(400, 300)
    monkeypatch.setattr(process, "_PROC", fake.root)

    store = store_for(repo)
    baton, _ = store.start_baton(
        name="portfolio",
        host="claude",
        start_dir=repo,
        session_id="root",
        status="active",
        now="2026-12-29T11:00:00Z",
    )

    proj_env = {
        **build_baton_env_vars(baton, state_root=store.roots.state_root),
        "PORTULA_ROLE": "project-coordinator",
        "PORTULA_PARENT_NODE": "baton:portfolio",
        "PORTULA_PROJECT": "portula",
        "PORTULA_LABEL": "portula: epic 40",
    }
    monkeypatch.setattr(os, "getppid", lambda: 200)
    fire_hook(
        "session-start",
        {"session_id": "proj-1"},
        cwd=repo,
        host="claude",
        now="2026-12-29T11:01:00Z",
        **proj_env,
    )
    # In-process native helper inside claude:proj-1 shares PID 200 and has a later updated_at.
    fire_hook(
        "session-start",
        {"session_id": "proj-1", "agent_id": "explore-1", "agent_type": "Explore"},
        cwd=repo,
        host="claude",
        now="2026-12-29T11:02:00Z",
        **proj_env,
    )

    # An older finished node at pid=300 (status='done') and an active node with a zombie PID (350, state='Z')
    # must both be ignored as non-live.
    fake.add(350, 300, state="S")
    fake.add(400, 350)
    monkeypatch.setattr(os, "getppid", lambda: 300)
    fire_hook(
        "session-start",
        {"session_id": "old-epic"},
        cwd=repo,
        host="claude",
        now="2026-12-29T11:02:30Z",
        PORTULA_ROLE="epic-coordinator",
        PORTULA_PARENT_NODE="claude:proj-1",
    )
    code, _, err = run_cli(["org", "done", "claude:old-epic", "--now", "2026-12-29T11:02:45Z"], cwd=repo)
    assert (code, err) == (0, "")

    monkeypatch.setattr(os, "getppid", lambda: 350)
    fire_hook(
        "session-start",
        {"session_id": "zombie-proj"},
        cwd=repo,
        host="claude",
        now="2026-12-29T11:02:50Z",
        **proj_env,
    )
    # Mark pid 350 as a zombie ('Z') in /proc: is_pid_alive(350) is False, so it must be skipped!
    fake.add(350, 300, state="Z")

    # Nested CLI spawned at pid=400 (-> 350 zombie -> 300 done -> 200 active proj-1 + explore-1) passively
    # inheriting proj_env must match claude:proj-1 (not zombie-proj, not old-epic, and not explore-1)!
    monkeypatch.setattr(os, "getppid", lambda: 400)
    out = fire_hook(
        "session-start",
        {"thread_id": "nested-codex"},
        cwd=repo,
        host="codex",
        now="2026-12-29T11:03:00Z",
        **proj_env,
    )
    assert out["hookSpecificOutput"]["additionalContext"] == (  # type: ignore[index]
        "portula: role=leaf-worker; portula env-leak repair: "
        "inherited_env_leak=true "
        "proc_ancestor_node_id=claude:proj-1 "
        "env_claimed_parent_id=baton:portfolio "
        "env_claimed_role=project-coordinator"
    )
    nested = store.get_org_node("codex:nested-codex")
    assert nested is not None
    assert (nested["parent_node_id"], nested["role"], nested["project"], nested["label"]) == (
        "claude:proj-1",
        "leaf-worker",
        "portula",
        None,
    )


def test_real_subprocess_tree_repairs_passive_env_leak_across_nested_hosts(
    repo: Path, tmp_path: Path
) -> None:
    store = store_for(repo)
    baton, _ = store.start_baton(
        name="portfolio",
        host="claude",
        start_dir=repo,
        session_id="root",
        status="active",
    )
    baton_env = build_baton_env_vars(baton, state_root=store.roots.state_root)
    proj_env = {
        **baton_env,
        "PORTULA_ROLE": "project-coordinator",
        "PORTULA_PARENT_NODE": "baton:portfolio",
        "PORTULA_PROJECT": "portula",
        "PORTULA_LABEL": "portula: real proc test",
    }

    pane = Pane(tmp_path)
    # Run inside a real nested host process tree:
    # _coord-run -> claude (root) -> claude (proj-real) -> sh -> codex (worker-real)
    proj_step = pane.agent(
        "claude",
        Pane.portula("hook", "session-start", "--host", "claude", stdin={"session_id": "proj-real"}),
        pane.agent(
            "codex",
            Pane.portula("hook", "session-start", "--host", "codex", stdin={"thread_id": "worker-real"}),
            wrapper=["sh", "-c", '"$@"; exit $?', "sh"],
        ),
    )
    ((proj_code, proj_out, proj_err),) = pane.run(proj_env, proj_step, cwd=repo)
    assert (proj_code, proj_err) == (0, "")
    first_hook, second_agent = json.loads(proj_out)
    assert json.loads(first_hook[1])["hookSpecificOutput"]["additionalContext"] == (
        "portula: role=project-coordinator"
    )
    (worker_hook,) = json.loads(second_agent[1])
    assert json.loads(worker_hook[1])["hookSpecificOutput"]["additionalContext"] == (
        "portula: role=leaf-worker; portula env-leak repair: "
        "inherited_env_leak=true "
        "proc_ancestor_node_id=claude:proj-real "
        "env_claimed_parent_id=baton:portfolio "
        "env_claimed_role=project-coordinator"
    )

    proj_node = store.get_org_node("claude:proj-real")
    worker_node = store.get_org_node("codex:worker-real")
    assert proj_node is not None and worker_node is not None
    assert proj_node["parent_node_id"] == "baton:portfolio"
    assert (
        worker_node["parent_node_id"],
        worker_node["role"],
        worker_node["project"],
        worker_node["label"],
    ) == ("claude:proj-real", "leaf-worker", "portula", None)
    assert store.get_session(host="codex", session_id="worker-real")["role"] == "leaf-worker"  # type: ignore[index]


# ---------------------------------------------------------------------------
# 3. Helper org-node inherited-env protection & CLI reconcile PID preservation
# ---------------------------------------------------------------------------


def test_helper_org_node_never_reparents_to_baton_under_inherited_parent_env(
    repo: Path,
) -> None:
    store = store_for(repo)
    store.start_baton(
        name="portfolio",
        host="claude",
        start_dir=repo,
        session_id="root",
        status="active",
        now="2026-12-29T12:00:00Z",
    )

    # Native Claude project subagent under baton:portfolio, and a native worker reparented under it.
    fire_hook(
        "session-start",
        {"session_id": "root", "agent_id": "proj-a"},
        cwd=repo,
        host="claude",
        now="2026-12-29T12:01:00Z",
        PORTULA_ROLE="project-coordinator",
    )
    code, _, err = run_cli(
        [
            "org",
            "update",
            "claude:root:proj-a",
            "--role",
            "project-coordinator",
            "--project",
            "alpha",
            "--label",
            "alpha: charter",
        ],
        cwd=repo,
    )
    assert (code, err) == (0, "")

    fire_hook(
        "session-start",
        {"session_id": "root", "agent_id": "worker-b", "agent_type": "reviewer"},
        cwd=repo,
        host="claude",
        now="2026-12-29T12:02:00Z",
        PORTULA_ROLE="reviewer",
        PORTULA_PARENT_NODE="claude:root:proj-a",
    )
    code, _, err = run_cli(
        [
            "org",
            "update",
            "claude:root:worker-b",
            "--parent",
            "claude:root:proj-a",
            "--role",
            "reviewer",
            "--label",
            "Review #43",
        ],
        cwd=repo,
    )
    assert (code, err) == (0, "")

    # Re-firing worker-b with proj-a's inherited PORTULA_PARENT_NODE=baton:portfolio must NOT
    # reparent worker-b back up to baton:portfolio!
    fire_hook(
        "session-start",
        {"session_id": "root", "agent_id": "worker-b", "agent_type": "Explore"},
        cwd=repo,
        host="claude",
        now="2026-12-29T12:03:00Z",
        PORTULA_PARENT_NODE="baton:portfolio",
        PORTULA_ROLE="project-coordinator",
        PORTULA_PROJECT="alpha",
        PORTULA_LABEL="alpha: charter",
    )
    worker = store.get_org_node("claude:root:worker-b")
    assert worker is not None
    assert (worker["parent_node_id"], worker["role"], worker["project"], worker["label"]) == (
        "claude:root:proj-a",
        "reviewer",
        "alpha",
        "Review #43",
    )


def test_passive_env_leak_preserves_distinct_child_project_override(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = FakeProc(tmp_path / "proc")
    fake.add(1, 0)
    fake.add(100, 1)
    fake.add(200, 100)
    fake.add(300, 200)
    monkeypatch.setattr(process, "_PROC", fake.root)

    store = store_for(repo)
    baton, _ = store.start_baton(
        name="portfolio",
        host="claude",
        start_dir=repo,
        session_id="root",
        status="active",
        now="2026-12-29T09:10:00Z",
    )
    baton_env = build_baton_env_vars(baton, state_root=store.roots.state_root)
    monkeypatch.setattr(os, "getppid", lambda: 200)
    fire_hook(
        "session-start",
        {"session_id": "proj-a", "cwd": str(repo)},
        cwd=repo,
        host="claude",
        **{
            **baton_env,
            "PORTULA_ROLE": "project-coordinator",
            "PORTULA_PARENT_NODE": "baton:portfolio",
            "PORTULA_PROJECT": "alpha",
            "PORTULA_LABEL": "alpha: charter",
        },
    )

    # Child inherits parent/role/label but explicitly overrides PORTULA_PROJECT to "beta".
    env_file = tmp_path / "override.env"
    child_env = {
        **baton_env,
        "PORTULA_ROLE": "project-coordinator",
        "PORTULA_PARENT_NODE": "baton:portfolio",
        "PORTULA_PROJECT": "beta",
        "PORTULA_LABEL": "alpha: charter",
        "CLAUDE_ENV_FILE": str(env_file),
    }
    monkeypatch.setattr(os, "getppid", lambda: 300)
    out = fire_hook(
        "session-start",
        {"thread_id": "child-beta", "cwd": str(repo)},
        cwd=repo,
        host="codex",
        **child_env,
    )
    assert out["hookSpecificOutput"]["additionalContext"] == (  # type: ignore[index]
        "portula: role=leaf-worker; portula env-leak repair: "
        "inherited_env_leak=true "
        "proc_ancestor_node_id=claude:proj-a "
        "env_claimed_parent_id=baton:portfolio "
        "env_claimed_role=project-coordinator"
    )
    assert env_file.read_text(encoding="utf-8") == (
        "export PORTULA_SESSION_ID=child-beta\n"
        "export PORTULA_ROLE=leaf-worker\n"
        "export PORTULA_PARENT_NODE=claude:proj-a\n"
        "unset PORTULA_LABEL\n"
    )
    node = store.get_org_node("codex:child-beta")
    assert node is not None
    assert (node["parent_node_id"], node["role"], node["project"], node["label"]) == (
        "claude:proj-a",
        "leaf-worker",
        "beta",
        None,
    )
    assert store.get_session(host="codex", session_id="child-beta")["role"] == "leaf-worker"  # type: ignore[index]


def test_passive_env_leak_replaces_stale_project_on_existing_org_row(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = FakeProc(tmp_path / "proc")
    fake.add(1, 0)
    fake.add(100, 1)
    fake.add(200, 100)
    fake.add(301, 200)
    fake.add(302, 200)
    fake.add(303, 200)
    fake.add(304, 200)
    fake.add(305, 200)
    fake.add(306, 200)
    monkeypatch.setattr(process, "_PROC", fake.root)

    store = store_for(repo)
    store.start_baton(
        name="portfolio",
        host="claude",
        start_dir=repo,
        session_id="root",
        status="active",
        now="2026-12-29T09:15:00Z",
    )
    monkeypatch.setattr(os, "getppid", lambda: 200)
    fire_hook(
        "session-start",
        {"session_id": "proj-a"},
        cwd=repo,
        host="claude",
        PORTULA_ROLE="project-coordinator",
        PORTULA_PARENT_NODE="baton:portfolio",
        PORTULA_PROJECT="alpha",
        PORTULA_LABEL="alpha: charter",
    )
    code, _, err = run_cli(["org", "update", "claude:proj-a", "--project", "alpha-v2"], cwd=repo)
    assert (code, err) == (0, "")

    # Pre-existing CLI rows with stale project="alpha" must inherit ancestor's current "alpha-v2"
    # when PORTULA_PROJECT is unset, invalid, or matches ancestor, while preserving distinct override "beta".
    cases = [
        ("existing-unset", 301, {}, "alpha-v2", "export PORTULA_PROJECT=alpha-v2\n"),
        (
            "existing-invalid",
            302,
            {"PORTULA_PROJECT": "bad value"},
            "alpha-v2",
            "export PORTULA_PROJECT=alpha-v2\n",
        ),
        ("existing-matching", 303, {"PORTULA_PROJECT": "alpha-v2"}, "alpha-v2", None),
        ("existing-override", 304, {"PORTULA_PROJECT": "beta"}, "beta", None),
    ]
    for child_sid, child_pid, extra_env, expected_project, expected_env_line in cases:
        code, _, err = run_cli(
            [
                "org",
                "register",
                "--id",
                f"codex:{child_sid}",
                "--role",
                "project-coordinator",
                "--parent",
                "baton:portfolio",
                "--project",
                "alpha",
                "--label",
                "alpha: stale label",
            ],
            cwd=repo,
        )
        assert (code, err) == (0, "")
        env_file = tmp_path / f"{child_sid}.env"
        monkeypatch.setattr(os, "getppid", lambda p=child_pid: p)
        fire_hook(
            "session-start",
            {"thread_id": child_sid},
            cwd=repo,
            host="codex",
            CLAUDE_ENV_FILE=str(env_file),
            PORTULA_ROLE="project-coordinator",
            PORTULA_PARENT_NODE="baton:portfolio",
            PORTULA_LABEL="alpha: charter",
            **extra_env,
        )
        repaired = store.get_org_node(f"codex:{child_sid}")
        assert repaired is not None
        assert (
            repaired["parent_node_id"],
            repaired["role"],
            repaired["project"],
            repaired["label"],
        ) == ("claude:proj-a", "leaf-worker", expected_project, None)
        env_text = env_file.read_text(encoding="utf-8")
        assert "export PORTULA_PROJECT=alpha\n" not in env_text
        if expected_env_line is not None:
            assert expected_env_line in env_text
        else:
            assert "PORTULA_PROJECT" not in env_text

    # When the ancestor clears its project to None, stale existing child rows also clear to None
    # (and emit unset PORTULA_PROJECT if an invalid value was in env), while distinct valid overrides stay.
    code, _, err = run_cli(["org", "update", "claude:proj-a", "--clear-project"], cwd=repo)
    assert (code, err) == (0, "")
    for child_sid, child_pid, extra_env, should_unset in (
        ("existing-cleared-unset", 305, {}, False),
        ("existing-cleared-invalid", 306, {"PORTULA_PROJECT": "bad value"}, True),
    ):
        code, _, err = run_cli(
            [
                "org",
                "register",
                "--id",
                f"codex:{child_sid}",
                "--role",
                "project-coordinator",
                "--parent",
                "baton:portfolio",
                "--project",
                "alpha",
            ],
            cwd=repo,
        )
        assert (code, err) == (0, "")
        env_file = tmp_path / f"{child_sid}.env"
        monkeypatch.setattr(os, "getppid", lambda p=child_pid: p)
        fire_hook(
            "session-start",
            {"thread_id": child_sid},
            cwd=repo,
            host="codex",
            CLAUDE_ENV_FILE=str(env_file),
            PORTULA_ROLE="project-coordinator",
            PORTULA_PARENT_NODE="baton:portfolio",
            **extra_env,
        )
        repaired = store.get_org_node(f"codex:{child_sid}")
        assert repaired is not None
        assert (repaired["parent_node_id"], repaired["role"], repaired["project"]) == (
            "claude:proj-a",
            "leaf-worker",
            None,
        )
        env_text = env_file.read_text(encoding="utf-8")
        assert "export PORTULA_PROJECT=alpha\n" not in env_text
        assert ("unset PORTULA_PROJECT\n" in env_text) is should_unset

    fake.add(307, 200)
    code, _, err = run_cli(
        [
            "org",
            "register",
            "--id",
            "codex:existing-cleared-override",
            "--role",
            "project-coordinator",
            "--parent",
            "baton:portfolio",
            "--project",
            "alpha",
        ],
        cwd=repo,
    )
    assert (code, err) == (0, "")
    env_override = tmp_path / "existing-cleared-override.env"
    monkeypatch.setattr(os, "getppid", lambda: 307)
    fire_hook(
        "session-start",
        {"thread_id": "existing-cleared-override"},
        cwd=repo,
        host="codex",
        CLAUDE_ENV_FILE=str(env_override),
        PORTULA_ROLE="project-coordinator",
        PORTULA_PARENT_NODE="baton:portfolio",
        PORTULA_PROJECT="beta",
    )
    assert store.get_org_node("codex:existing-cleared-override")["project"] == "beta"  # type: ignore[index]
    assert "PORTULA_PROJECT" not in env_override.read_text(encoding="utf-8")

    # Ordinary upsert_org_node without replace_project_from_parent preserves existing project,
    # whereas replace_project_from_parent=True updates or clears it from the parent (unless
    # keep_existing_assignment=True protects an existing assignment).
    store.upsert_org_node(
        node_id="codex:ordinary-existing",
        role="leaf-worker",
        parent_node_id="claude:proj-a",
        project="alpha",
    )
    code, _, err = run_cli(["org", "update", "claude:proj-a", "--project", "alpha-v3"], cwd=repo)
    assert (code, err) == (0, "")
    preserved = store.upsert_org_node(
        node_id="codex:ordinary-existing",
        role="leaf-worker",
        parent_node_id="claude:proj-a",
    )
    assert preserved["project"] == "alpha"
    kept = store.upsert_org_node(
        node_id="codex:ordinary-existing",
        role="leaf-worker",
        parent_node_id="claude:proj-a",
        keep_existing_assignment=True,
        replace_project_from_parent=True,
    )
    assert kept["project"] == "alpha"
    replaced = store.upsert_org_node(
        node_id="codex:ordinary-existing",
        role="leaf-worker",
        parent_node_id="claude:proj-a",
        replace_project_from_parent=True,
    )
    assert replaced["project"] == "alpha-v3"
    code, _, err = run_cli(["org", "update", "claude:proj-a", "--clear-project"], cwd=repo)
    assert (code, err) == (0, "")
    cleared = store.upsert_org_node(
        node_id="codex:ordinary-existing",
        role="leaf-worker",
        parent_node_id="claude:proj-a",
        replace_project_from_parent=True,
    )
    assert cleared["project"] is None


def test_passive_env_leak_inherits_ancestor_project_when_unset_or_invalid(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = FakeProc(tmp_path / "proc")
    fake.add(1, 0)
    fake.add(100, 1)
    fake.add(200, 100)
    fake.add(300, 200)
    fake.add(301, 200)
    fake.add(400, 100)
    fake.add(401, 400)
    monkeypatch.setattr(process, "_PROC", fake.root)

    store = store_for(repo)
    store.start_baton(
        name="portfolio",
        host="claude",
        start_dir=repo,
        session_id="root",
        status="active",
        now="2026-12-29T09:20:00Z",
    )
    monkeypatch.setattr(os, "getppid", lambda: 200)
    fire_hook(
        "session-start",
        {"session_id": "proj-a"},
        cwd=repo,
        host="claude",
        PORTULA_ROLE="project-coordinator",
        PORTULA_PARENT_NODE="baton:portfolio",
        PORTULA_PROJECT="alpha",
        PORTULA_LABEL="alpha: charter",
    )
    code, _, err = run_cli(["org", "update", "claude:proj-a", "--project", "alpha-v2"], cwd=repo)
    assert (code, err) == (0, "")

    # Unset PORTULA_PROJECT inherits updated ancestor project and exports it to CLAUDE_ENV_FILE.
    env_unset = tmp_path / "unset.env"
    monkeypatch.setattr(os, "getppid", lambda: 300)
    fire_hook(
        "session-start",
        {"thread_id": "child-unset"},
        cwd=repo,
        host="codex",
        CLAUDE_ENV_FILE=str(env_unset),
        PORTULA_ROLE="project-coordinator",
        PORTULA_PARENT_NODE="baton:portfolio",
        PORTULA_LABEL="alpha: charter",
    )
    assert store.get_org_node("codex:child-unset")["project"] == "alpha-v2"  # type: ignore[index]
    assert "export PORTULA_PROJECT=alpha-v2\n" in env_unset.read_text(encoding="utf-8")

    # Invalid PORTULA_PROJECT is ignored and replaced with ancestor project in CLAUDE_ENV_FILE.
    env_invalid = tmp_path / "invalid.env"
    monkeypatch.setattr(os, "getppid", lambda: 301)
    fire_hook(
        "session-start",
        {"thread_id": "child-invalid"},
        cwd=repo,
        host="codex",
        CLAUDE_ENV_FILE=str(env_invalid),
        PORTULA_ROLE="project-coordinator",
        PORTULA_PARENT_NODE="baton:portfolio",
        PORTULA_PROJECT="bad value",
        PORTULA_LABEL="alpha: charter",
    )
    assert store.get_org_node("codex:child-invalid")["project"] == "alpha-v2"  # type: ignore[index]
    assert "export PORTULA_PROJECT=alpha-v2\n" in env_invalid.read_text(encoding="utf-8")

    # When ancestor has no project and leaked child had invalid PORTULA_PROJECT, unset it.
    monkeypatch.setattr(os, "getppid", lambda: 400)
    fire_hook(
        "session-start",
        {"session_id": "proj-none"},
        cwd=repo,
        host="claude",
        PORTULA_ROLE="project-coordinator",
        PORTULA_PARENT_NODE="baton:portfolio",
    )
    env_none = tmp_path / "none.env"
    monkeypatch.setattr(os, "getppid", lambda: 401)
    fire_hook(
        "session-start",
        {"thread_id": "child-none"},
        cwd=repo,
        host="codex",
        CLAUDE_ENV_FILE=str(env_none),
        PORTULA_ROLE="project-coordinator",
        PORTULA_PARENT_NODE="baton:portfolio",
        PORTULA_PROJECT="bad value",
    )
    assert store.get_org_node("codex:child-none")["project"] is None  # type: ignore[index]
    assert "unset PORTULA_PROJECT\n" in env_none.read_text(encoding="utf-8")


def test_passive_env_leak_cycle_failure_rolls_back_session_and_succeeds_on_retry(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = FakeProc(tmp_path / "proc")
    fake.add(1, 0)
    fake.add(100, 1)
    fake.add(200, 100)
    fake.add(300, 200)
    monkeypatch.setattr(process, "_PROC", fake.root)

    store = store_for(repo)
    store.start_baton(
        name="portfolio",
        host="claude",
        start_dir=repo,
        session_id="root",
        status="active",
        now="2026-12-29T09:30:00Z",
    )
    # Build a cycle scenario: child-cycle <- mid <- proj-cycle (pid=200), with no session row for child-cycle.
    code, _, err = run_cli(
        [
            "org",
            "register",
            "--id",
            "claude:child-cycle",
            "--role",
            "project-coordinator",
            "--label",
            "existing label",
        ],
        cwd=repo,
    )
    assert (code, err) == (0, "")
    code, _, err = run_cli(
        [
            "org",
            "register",
            "--id",
            "claude:mid",
            "--role",
            "epic-coordinator",
            "--parent",
            "claude:child-cycle",
        ],
        cwd=repo,
    )
    assert (code, err) == (0, "")
    monkeypatch.setattr(os, "getppid", lambda: 200)
    fire_hook(
        "session-start",
        {"session_id": "proj-cycle"},
        cwd=repo,
        host="claude",
        PORTULA_ROLE="project-coordinator",
        PORTULA_PARENT_NODE="claude:mid",
        PORTULA_LABEL="proj label",
    )

    # Firing child-cycle with proj-cycle's env triggers a leak repair pointing child-cycle -> proj-cycle,
    # creating a cycle. The transaction must roll back so neither sessions nor org_nodes nor env file changes.
    env_file = tmp_path / "cycle.env"
    monkeypatch.setattr(os, "getppid", lambda: 300)
    out_fail = fire_hook(
        "session-start",
        {"session_id": "child-cycle"},
        cwd=repo,
        host="claude",
        CLAUDE_ENV_FILE=str(env_file),
        PORTULA_ROLE="project-coordinator",
        PORTULA_PARENT_NODE="claude:mid",
        PORTULA_LABEL="proj label",
    )
    assert out_fail == {}
    assert store.get_session(host="claude", session_id="child-cycle") is None
    unchanged = store.get_org_node("claude:child-cycle")
    assert unchanged is not None
    assert (unchanged["parent_node_id"], unchanged["label"]) == (None, "existing label")
    assert not env_file.exists()

    # Break the cycle by moving claude:mid under a different project coordinator.
    store.upsert_org_node(
        node_id="proj:repair", role="project-coordinator", parent_node_id="baton:portfolio",
        now="2026-12-29T09:31:00Z",
    )
    code, _, err = run_cli(
        ["org", "update", "claude:mid", "--parent", "proj:repair"],
        cwd=repo,
    )
    assert (code, err) == (0, "")
    out_retry = fire_hook(
        "session-start",
        {"session_id": "child-cycle"},
        cwd=repo,
        host="claude",
        CLAUDE_ENV_FILE=str(env_file),
        PORTULA_ROLE="project-coordinator",
        PORTULA_PARENT_NODE="claude:mid",
        PORTULA_LABEL="proj label",
    )
    assert out_retry["hookSpecificOutput"]["additionalContext"] == (  # type: ignore[index]
        "portula: role=leaf-worker; portula env-leak repair: "
        "inherited_env_leak=true "
        "proc_ancestor_node_id=claude:proj-cycle "
        "env_claimed_parent_id=claude:mid "
        "env_claimed_role=project-coordinator"
    )
    sess = store.get_session(host="claude", session_id="child-cycle")
    assert sess is not None and sess["role"] == "leaf-worker"
    repaired = store.get_org_node("claude:child-cycle")
    assert repaired is not None
    assert (repaired["parent_node_id"], repaired["role"], repaired["label"], repaired["pid"]) == (
        "claude:proj-cycle",
        "leaf-worker",
        None,
        300,
    )
    assert env_file.read_text(encoding="utf-8") == (
        "export PORTULA_SESSION_ID=child-cycle\n"
        "export PORTULA_ROLE=leaf-worker\n"
        "export PORTULA_PARENT_NODE=claude:proj-cycle\n"
        "unset PORTULA_LABEL\n"
    )


def test_passive_env_leak_repairs_existing_org_node_and_clears_stale_label(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = FakeProc(tmp_path / "proc")
    fake.add(1, 0)
    fake.add(100, 1)
    fake.add(200, 100)
    fake.add(300, 200)
    monkeypatch.setattr(process, "_PROC", fake.root)

    store = store_for(repo)
    store.start_baton(
        name="portfolio",
        host="claude",
        start_dir=repo,
        session_id="root",
        status="active",
        now="2026-12-29T09:40:00Z",
    )
    monkeypatch.setattr(os, "getppid", lambda: 200)
    fire_hook(
        "session-start",
        {"session_id": "proj-a"},
        cwd=repo,
        host="claude",
        PORTULA_ROLE="project-coordinator",
        PORTULA_PARENT_NODE="baton:portfolio",
        PORTULA_PROJECT="alpha",
        PORTULA_LABEL="alpha: inherited label",
    )

    code, _, err = run_cli(
        [
            "org",
            "register",
            "--id",
            "codex:existing-leak",
            "--role",
            "project-coordinator",
            "--parent",
            "baton:portfolio",
            "--project",
            "alpha",
            "--label",
            "alpha: stale inherited label",
        ],
        cwd=repo,
    )
    assert (code, err) == (0, "")

    monkeypatch.setattr(os, "getppid", lambda: 300)
    fire_hook(
        "session-start",
        {"thread_id": "existing-leak"},
        cwd=repo,
        host="codex",
        PORTULA_ROLE="project-coordinator",
        PORTULA_PARENT_NODE="baton:portfolio",
        PORTULA_PROJECT="alpha",
        PORTULA_LABEL="alpha: inherited label",
    )
    repaired = store.get_org_node("codex:existing-leak")
    assert repaired is not None
    assert (
        repaired["parent_node_id"],
        repaired["role"],
        repaired["project"],
        repaired["label"],
        repaired["source"],
        repaired["pid"],
    ) == ("claude:proj-a", "leaf-worker", "alpha", None, "hook", 300)

    # Direct store API validation: clear_label clears an existing label and rejects combining with label.
    store.upsert_org_node(node_id="codex:existing-leak", role="leaf-worker", label="temp label")
    assert store.get_org_node("codex:existing-leak")["label"] == "temp label"  # type: ignore[index]
    assert (
        store.upsert_org_node(node_id="codex:existing-leak", role="leaf-worker", clear_label=True)[
            "label"
        ]
        is None
    )
    with pytest.raises(PortulaError, match="cannot combine label and clear_label"):
        store.upsert_org_node(
            node_id="codex:existing-leak",
            role="leaf-worker",
            label="x",
            clear_label=True,
        )


@pytest.mark.parametrize(
    "case",
    ["managed", "unmanaged-missing", "unmanaged-zero", "wrong-generation", "wrong-host"],
)
def test_managed_baton_fallback_validates_managed_generation_and_host(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    fake = FakeProc(tmp_path / "proc")
    fake.add(1, 0)
    fake.add(100, 1)
    fake.add(200, 100)
    fake.add(300, 200)
    monkeypatch.setattr(process, "_PROC", fake.root)

    store = store_for(repo)
    baton, _ = store.start_baton(
        name="portfolio",
        host="claude",
        start_dir=repo,
        session_id="root",
        status="active",
        now="2026-12-29T09:50:00Z",
    )
    baton_env = build_baton_env_vars(baton, state_root=store.roots.state_root)
    monkeypatch.setattr(os, "getppid", lambda: 200)
    fire_hook(
        "session-start",
        {"session_id": "proj-a"},
        cwd=repo,
        host="claude",
        **{
            **baton_env,
            "PORTULA_ROLE": "project-coordinator",
            "PORTULA_PARENT_NODE": "baton:portfolio",
            "PORTULA_PROJECT": "alpha",
            "PORTULA_LABEL": "alpha: charter",
        },
    )

    child_env: dict[str, str] = {
        **baton_env,
        "PORTULA_ROLE": "project-coordinator",
        "PORTULA_PROJECT": "beta",
        "PORTULA_LABEL": "beta: independent",
    }
    if case == "unmanaged-missing":
        child_env.pop("PORTULA_COORD_MANAGED")
    elif case == "unmanaged-zero":
        child_env["PORTULA_COORD_MANAGED"] = "0"
    elif case == "wrong-generation":
        child_env["PORTULA_BATON_GENERATION"] = str(int(baton["generation"]) + 99)
    elif case == "wrong-host":
        child_env["PORTULA_HOST"] = "codex"

    env_file = tmp_path / f"{case}.env"
    monkeypatch.setattr(os, "getppid", lambda: 300)
    out = fire_hook(
        "session-start",
        {"thread_id": f"child-{case}"},
        cwd=repo,
        host="codex",
        CLAUDE_ENV_FILE=str(env_file),
        **child_env,
    )
    node = store.get_org_node(f"codex:child-{case}")
    sess = store.get_session(host="codex", session_id=f"child-{case}")
    assert node is not None and sess is not None

    if case == "managed":
        assert out["hookSpecificOutput"]["additionalContext"] == (  # type: ignore[index]
            "portula: role=leaf-worker; portula env-leak repair: "
            "inherited_env_leak=true "
            "proc_ancestor_node_id=claude:proj-a "
            "env_claimed_parent_id=baton:portfolio "
            "env_claimed_role=project-coordinator"
        )
        assert (node["parent_node_id"], node["role"], node["project"], node["label"]) == (
            "claude:proj-a",
            "leaf-worker",
            "beta",
            None,
        )
        assert sess["role"] == "leaf-worker"
    else:
        assert out["hookSpecificOutput"]["additionalContext"] == (  # type: ignore[index]
            "portula: role=project-coordinator"
        )
        assert (node["parent_node_id"], node["baton"], node["role"], node["project"], node["label"]) == (
            "baton:portfolio",
            "portfolio",
            "project-coordinator",
            "beta",
            "beta: independent",
        )
        assert sess["role"] == "project-coordinator"
        assert env_file.read_text(encoding="utf-8") == (
            f"export PORTULA_SESSION_ID=child-{case}\nexport PORTULA_ROLE=project-coordinator\n"
        )
        res = hooks.resolve_delegated_lineage(
            store,
            host="codex",
            session_id=f"child-{case}-check",
            delegated_role="project-coordinator",
            env=clean_env(**child_env),
        )
        assert res.inherited_env_leak is False
        assert res.env_claimed_parent_id is None


@pytest.mark.parametrize(
    "case",
    ["managed", "unmanaged-missing", "unmanaged-zero", "wrong-generation", "wrong-host", "no-parent-or-baton"],
)
def test_parentless_ancestor_never_matches_absent_or_rejected_claim_as_leak(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    fake = FakeProc(tmp_path / "proc")
    fake.add(1, 0)
    fake.add(100, 1)
    fake.add(200, 100)
    fake.add(300, 200)
    monkeypatch.setattr(process, "_PROC", fake.root)

    store = store_for(repo)
    baton, _ = store.start_baton(
        name="portfolio",
        host="claude",
        start_dir=repo,
        session_id="root",
        status="active",
        now="2026-12-29T09:55:00Z",
    )
    baton_env = build_baton_env_vars(baton, state_root=store.roots.state_root)

    # Parentless tracked project-coordinator at PID 200 (parent_node_id is None).
    monkeypatch.setattr(os, "getppid", lambda: 200)
    fire_hook(
        "session-start",
        {"session_id": "proj-parentless"},
        cwd=repo,
        host="claude",
        PORTULA_ROLE="project-coordinator",
        PORTULA_PROJECT="alpha",
        PORTULA_LABEL="alpha: parentless",
    )
    parentless = store.get_org_node("claude:proj-parentless")
    assert parentless is not None
    assert (parentless["parent_node_id"], parentless["pid"]) == (None, 200)

    child_env: dict[str, str] = {
        **baton_env,
        "PORTULA_ROLE": "project-coordinator",
        "PORTULA_PROJECT": "beta",
        "PORTULA_LABEL": "beta: independent",
    }
    if case == "unmanaged-missing":
        child_env.pop("PORTULA_COORD_MANAGED")
    elif case == "unmanaged-zero":
        child_env["PORTULA_COORD_MANAGED"] = "0"
    elif case == "wrong-generation":
        child_env["PORTULA_BATON_GENERATION"] = str(int(baton["generation"]) + 99)
    elif case == "wrong-host":
        child_env["PORTULA_HOST"] = "codex"
    elif case == "no-parent-or-baton":
        child_env = {
            "PORTULA_ROLE": "project-coordinator",
            "PORTULA_PROJECT": "beta",
            "PORTULA_LABEL": "beta: independent",
        }

    env_file = tmp_path / f"parentless-{case}.env"
    monkeypatch.setattr(os, "getppid", lambda: 300)
    out = fire_hook(
        "session-start",
        {"thread_id": f"child-{case}"},
        cwd=repo,
        host="codex",
        CLAUDE_ENV_FILE=str(env_file),
        **child_env,
    )
    assert out["hookSpecificOutput"]["additionalContext"] == (  # type: ignore[index]
        "portula: role=project-coordinator"
    )
    node = store.get_org_node(f"codex:child-{case}")
    sess = store.get_session(host="codex", session_id=f"child-{case}")
    assert node is not None and sess is not None
    expected_parent = None if case == "no-parent-or-baton" else "baton:portfolio"
    expected_baton = None if case == "no-parent-or-baton" else "portfolio"
    assert (node["parent_node_id"], node["baton"], node["role"], node["project"], node["label"]) == (
        expected_parent,
        expected_baton,
        "project-coordinator",
        "beta",
        "beta: independent",
    )
    assert sess["role"] == "project-coordinator"
    assert env_file.read_text(encoding="utf-8") == (
        f"export PORTULA_SESSION_ID=child-{case}\nexport PORTULA_ROLE=project-coordinator\n"
    )
    res = hooks.resolve_delegated_lineage(
        store,
        host="codex",
        session_id=f"child-{case}-check",
        delegated_role="project-coordinator",
        env=clean_env(**child_env),
    )
    assert res.inherited_env_leak is False
    expected_claim = "baton:portfolio" if case == "managed" else None
    assert res.env_claimed_parent_id == expected_claim


@pytest.mark.parametrize("invocation", ["direct", "shell-wrapped"])
def test_same_pid_clear_or_new_conversation_is_not_demoted_while_nested_subprocess_is(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, invocation: str
) -> None:
    fake = FakeProc(tmp_path / "proc")
    fake.add(1, 0)
    fake.add(100, 1, comm="tmux")
    fake.add(200, 100, comm="claude", argv=("claude",))
    fake.add(251, 200, comm="sh", argv=("sh", "-c", "hook-a"))
    fake.add(252, 200, comm="sh", argv=("sh", "-c", "hook-b"))
    fake.add(300, 200, comm="codex", argv=("codex",))
    fake.add(351, 300, comm="sh", argv=("sh", "-c", "hook-c"))
    monkeypatch.setattr(process, "_PROC", fake.root)

    store = store_for(repo)
    baton, _ = store.start_baton(
        name="portfolio",
        host="claude",
        start_dir=repo,
        session_id="root",
        status="active",
        now="2026-12-29T09:58:00Z",
    )
    baton_env = build_baton_env_vars(baton, state_root=store.roots.state_root)
    proj_env = {
        **baton_env,
        "PORTULA_ROLE": "project-coordinator",
        "PORTULA_PARENT_NODE": "baton:portfolio",
        "PORTULA_PROJECT": "alpha",
        "PORTULA_LABEL": "alpha: charter",
    }

    # Conversation A starts inside host CLI PID 200.
    monkeypatch.setattr(os, "getppid", lambda: 200 if invocation == "direct" else 251)
    out_a = fire_hook(
        "session-start",
        {"session_id": "conv-a"},
        cwd=repo,
        host="claude",
        now="2026-12-29T09:58:10Z",
        **proj_env,
    )
    assert out_a["hookSpecificOutput"]["additionalContext"] == "portula: role=project-coordinator"  # type: ignore[index]
    node_a = store.get_org_node("claude:conv-a")
    assert node_a is not None
    assert (node_a["parent_node_id"], node_a["role"], node_a["pid"]) == (
        "baton:portfolio",
        "project-coordinator",
        200,
    )

    # Conversation B starts via /clear or /new inside the SAME host CLI PID 200 with the SAME env.
    # It must NOT mistake conversation A at PID 200 for a strict ancestor process.
    env_b = tmp_path / f"conv-b-{invocation}.env"
    monkeypatch.setattr(os, "getppid", lambda: 200 if invocation == "direct" else 252)
    res_b = hooks.resolve_delegated_lineage(
        store,
        host="claude",
        session_id="conv-b",
        delegated_role="project-coordinator",
        env=clean_env(**proj_env),
    )
    assert res_b.inherited_env_leak is False
    assert res_b.role == "project-coordinator"
    assert res_b.parent_node_id == "baton:portfolio"

    out_b = fire_hook(
        "session-start",
        {"session_id": "conv-b"},
        cwd=repo,
        host="claude",
        now="2026-12-29T09:58:20Z",
        CLAUDE_ENV_FILE=str(env_b),
        **proj_env,
    )
    assert out_b["hookSpecificOutput"]["additionalContext"] == "portula: role=project-coordinator"  # type: ignore[index]
    assert env_b.read_text(encoding="utf-8") == (
        "export PORTULA_SESSION_ID=conv-b\nexport PORTULA_ROLE=project-coordinator\n"
    )
    node_b = store.get_org_node("claude:conv-b")
    assert node_b is not None
    assert (
        node_b["parent_node_id"],
        node_b["role"],
        node_b["project"],
        node_b["label"],
        node_b["pid"],
    ) == ("baton:portfolio", "project-coordinator", "alpha", "alpha: charter", 200)
    assert store.get_session(host="claude", session_id="conv-b")["role"] == "project-coordinator"  # type: ignore[index]

    # Spawning a nested child CLI subprocess (PID 300) under PID 200 MUST still trigger leak repair.
    monkeypatch.setattr(os, "getppid", lambda: 300 if invocation == "direct" else 351)
    out_c = fire_hook(
        "session-start",
        {"thread_id": "nested-c"},
        cwd=repo,
        host="codex",
        now="2026-12-29T09:58:30Z",
        **proj_env,
    )
    assert out_c["hookSpecificOutput"]["additionalContext"] == (  # type: ignore[index]
        "portula: role=leaf-worker; portula env-leak repair: "
        "inherited_env_leak=true "
        "proc_ancestor_node_id=claude:conv-b "
        "env_claimed_parent_id=baton:portfolio "
        "env_claimed_role=project-coordinator"
    )
    node_c = store.get_org_node("codex:nested-c")
    assert node_c is not None
    assert (node_c["parent_node_id"], node_c["role"], node_c["project"], node_c["label"], node_c["pid"]) == (
        "claude:conv-b",
        "leaf-worker",
        "alpha",
        None,
        300,
    )

    # Same-PID /clear inside a nested host (PID 400 under PID 200) must still see strict ancestor PID 200,
    # never itself (PID 400): explicit PORTULA_PARENT_NODE=claude:conv-b keeps epic-coordinator under conv-b.
    fake.add(400, 200, comm="claude", argv=("claude",))
    fake.add(451, 400, comm="sh", argv=("sh", "-c", "hook-e1"))
    fake.add(452, 400, comm="sh", argv=("sh", "-c", "hook-e2"))
    epic_env = {
        **baton_env,
        "PORTULA_ROLE": "epic-coordinator",
        "PORTULA_PARENT_NODE": "claude:conv-b",
        "PORTULA_LABEL": "Epic #43",
    }
    monkeypatch.setattr(os, "getppid", lambda: 400 if invocation == "direct" else 451)
    fire_hook("session-start", {"session_id": "epic-a"}, cwd=repo, host="claude", **epic_env)
    monkeypatch.setattr(os, "getppid", lambda: 400 if invocation == "direct" else 452)
    fire_hook("session-start", {"session_id": "epic-b"}, cwd=repo, host="claude", **epic_env)
    epic_b = store.get_org_node("claude:epic-b")
    assert epic_b is not None
    assert (epic_b["parent_node_id"], epic_b["role"], epic_b["label"], epic_b["pid"]) == (
        "claude:conv-b",
        "epic-coordinator",
        "Epic #43",
        400,
    )


def test_real_subprocess_same_pid_clear_and_nested_subprocess_leak(
    repo: Path, tmp_path: Path
) -> None:
    store = store_for(repo)
    baton, _ = store.start_baton(
        name="portfolio",
        host="claude",
        start_dir=repo,
        session_id="root",
        status="active",
    )
    baton_env = build_baton_env_vars(baton, state_root=store.roots.state_root)
    proj_env = {
        **baton_env,
        "PORTULA_ROLE": "project-coordinator",
        "PORTULA_PARENT_NODE": "baton:portfolio",
        "PORTULA_PROJECT": "portula",
        "PORTULA_LABEL": "portula: clear test",
    }

    pane = Pane(tmp_path)
    # Within the same claude process: conv-a, then /clear -> conv-b, then nested claude & codex children.
    proj_step = pane.agent(
        "claude",
        Pane.portula("hook", "session-start", "--host", "claude", stdin={"session_id": "conv-a"}),
        Pane.portula("hook", "session-start", "--host", "claude", stdin={"session_id": "conv-b"}),
        pane.agent(
            "claude",
            Pane.portula("hook", "session-start", "--host", "claude", stdin={"session_id": "nested-claude"}),
        ),
        pane.agent(
            "codex",
            Pane.portula("hook", "session-start", "--host", "codex", stdin={"thread_id": "nested-codex"}),
            wrapper=["sh", "-c", '"$@"; exit $?', "sh"],
        ),
    )
    ((proj_code, proj_out, proj_err),) = pane.run(proj_env, proj_step, cwd=repo)
    assert (proj_code, proj_err) == (0, "")
    hook_a, hook_b, child_claude, child_codex = json.loads(proj_out)
    assert json.loads(hook_a[1])["hookSpecificOutput"]["additionalContext"] == (
        "portula: role=project-coordinator"
    )
    assert json.loads(hook_b[1])["hookSpecificOutput"]["additionalContext"] == (
        "portula: role=project-coordinator"
    )
    (nested_claude_hook,) = json.loads(child_claude[1])
    assert json.loads(nested_claude_hook[1])["hookSpecificOutput"]["additionalContext"] == (
        "portula: role=leaf-worker; portula env-leak repair: "
        "inherited_env_leak=true "
        "proc_ancestor_node_id=claude:conv-b "
        "env_claimed_parent_id=baton:portfolio "
        "env_claimed_role=project-coordinator"
    )
    (nested_codex_hook,) = json.loads(child_codex[1])
    assert json.loads(nested_codex_hook[1])["hookSpecificOutput"]["additionalContext"] == (
        "portula: role=leaf-worker; portula env-leak repair: "
        "inherited_env_leak=true "
        "proc_ancestor_node_id=claude:conv-b "
        "env_claimed_parent_id=baton:portfolio "
        "env_claimed_role=project-coordinator"
    )

    node_a = store.get_org_node("claude:conv-a")
    node_b = store.get_org_node("claude:conv-b")
    node_nc = store.get_org_node("claude:nested-claude")
    node_nx = store.get_org_node("codex:nested-codex")
    assert node_a is not None and node_b is not None and node_nc is not None and node_nx is not None
    assert node_a["pid"] == node_b["pid"] and node_a["pid"] is not None
    assert (node_b["parent_node_id"], node_b["role"], node_b["label"]) == (
        "baton:portfolio",
        "project-coordinator",
        "portula: clear test",
    )
    assert node_nc["pid"] != node_b["pid"]
    assert node_nx["pid"] != node_b["pid"]
    assert (node_nc["parent_node_id"], node_nc["role"], node_nc["label"]) == (
        "claude:conv-b",
        "leaf-worker",
        None,
    )
    assert (node_nx["parent_node_id"], node_nx["role"], node_nx["label"]) == (
        "claude:conv-b",
        "leaf-worker",
        None,
    )


def test_cli_org_register_preserves_hook_discovered_pid(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Regression coverage for existing ``org register`` PID preservation + explicit ``--pid`` override."""
    fake = FakeProc(tmp_path / "proc")
    fake.add(1, 0)
    fake.add(100, 1)
    fake.add(2222, 100)
    monkeypatch.setattr(process, "_PROC", fake.root)

    store = store_for(repo)
    store.start_baton(
        name="portfolio",
        host="claude",
        start_dir=repo,
        session_id="root",
        status="active",
        now="2026-12-29T13:00:00Z",
    )
    monkeypatch.setattr(os, "getppid", lambda: 2222)
    fire_hook(
        "session-start",
        {"session_id": "proj-reg"},
        cwd=repo,
        host="claude",
        PORTULA_ROLE="project-coordinator",
        PORTULA_PARENT_NODE="baton:portfolio",
        PORTULA_PROJECT="portula",
        PORTULA_LABEL="initial hook label",
    )
    assert store.get_org_node("claude:proj-reg")["pid"] == 2222  # type: ignore[index]

    # Existing behavior on origin/main (COALESCE(?, pid)): omitting --pid preserves 2222.
    code, _, err = run_cli(
        [
            "org",
            "register",
            "--id",
            "claude:proj-reg",
            "--role",
            "project-coordinator",
            "--parent",
            "baton:portfolio",
            "--label",
            "CLI reconciled label",
        ],
        cwd=repo,
    )
    assert (code, err) == (0, "")
    after_reg = store.get_org_node("claude:proj-reg")
    assert after_reg is not None
    assert (after_reg["source"], after_reg["pid"], after_reg["label"]) == (
        "cli",
        2222,
        "CLI reconciled label",
    )

    code, _, err = run_cli(
        [
            "org",
            "register",
            "--id",
            "claude:proj-reg",
            "--role",
            "project-coordinator",
            "--parent",
            "baton:portfolio",
            "--pid",
            "4444",
        ],
        cwd=repo,
    )
    assert (code, err) == (0, "")
    assert store.get_org_node("claude:proj-reg")["pid"] == 4444  # type: ignore[index]


def test_cli_org_update_preserves_hook_discovered_pid_and_accepts_explicit_pid(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Protect existing ``org update`` PID preservation and verify the new ``update_org_node(pid=...)`` API."""
    fake = FakeProc(tmp_path / "proc")
    fake.add(1, 0)
    fake.add(100, 1)
    fake.add(2222, 100)
    monkeypatch.setattr(process, "_PROC", fake.root)

    store = store_for(repo)
    store.start_baton(
        name="portfolio",
        host="claude",
        start_dir=repo,
        session_id="root",
        status="active",
        now="2026-12-29T13:05:00Z",
    )
    monkeypatch.setattr(os, "getppid", lambda: 2222)
    fire_hook(
        "session-start",
        {"session_id": "proj-upd"},
        cwd=repo,
        host="claude",
        PORTULA_ROLE="project-coordinator",
        PORTULA_PARENT_NODE="baton:portfolio",
        PORTULA_PROJECT="portula",
        PORTULA_LABEL="initial hook label",
    )
    assert store.get_org_node("claude:proj-upd")["pid"] == 2222  # type: ignore[index]

    # Regression coverage of existing origin/main behavior: org update without pid leaves 2222 untouched.
    code, _, err = run_cli(
        ["org", "update", "claude:proj-upd", "--status", "waiting", "--label", "Waiting for worker"],
        cwd=repo,
    )
    assert (code, err) == (0, "")
    after_upd = store.get_org_node("claude:proj-upd")
    assert after_upd is not None
    assert (after_upd["status"], after_upd["pid"], after_upd["label"]) == (
        "waiting",
        2222,
        "Waiting for worker",
    )

    # New in this branch (fails on origin/main): store.update_org_node(..., pid=...) and baton guard.
    assert store.update_org_node("claude:proj-upd", pid=5555)["pid"] == 5555
    assert store.update_org_node("claude:proj-upd", label="Still 5555")["pid"] == 5555
    with pytest.raises(PortulaError, match="cannot change --pid"):
        store.update_org_node("baton:portfolio", pid=5555)


def test_waiting_ancestor_preserves_leak_repair_after_cli_reconcile(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """New leak-repair coverage (fails on origin/main): waiting reconciled ancestors stay detectable via PID."""
    fake = FakeProc(tmp_path / "proc")
    fake.add(1, 0)
    fake.add(100, 1)
    fake.add(2222, 100)
    fake.add(3333, 2222)
    monkeypatch.setattr(process, "_PROC", fake.root)

    store = store_for(repo)
    baton, _ = store.start_baton(
        name="portfolio",
        host="claude",
        start_dir=repo,
        session_id="root",
        status="active",
        now="2026-12-29T13:10:00Z",
    )
    proj_env = {
        **build_baton_env_vars(baton, state_root=store.roots.state_root),
        "PORTULA_ROLE": "project-coordinator",
        "PORTULA_PARENT_NODE": "baton:portfolio",
        "PORTULA_PROJECT": "portula",
        "PORTULA_LABEL": "initial hook label",
    }
    monkeypatch.setattr(os, "getppid", lambda: 2222)
    fire_hook("session-start", {"session_id": "proj-pid"}, cwd=repo, host="claude", **proj_env)
    code, _, err = run_cli(
        [
            "org",
            "register",
            "--id",
            "claude:proj-pid",
            "--role",
            "project-coordinator",
            "--parent",
            "baton:portfolio",
            "--label",
            "CLI reconciled label",
        ],
        cwd=repo,
    )
    assert (code, err) == (0, "")
    code, _, err = run_cli(
        ["org", "update", "claude:proj-pid", "--status", "waiting", "--label", "Waiting for worker"],
        cwd=repo,
    )
    assert (code, err) == (0, "")

    monkeypatch.setattr(os, "getppid", lambda: 3333)
    out = fire_hook("session-start", {"thread_id": "child-after-cli"}, cwd=repo, host="codex", **proj_env)
    assert out["hookSpecificOutput"]["additionalContext"] == (  # type: ignore[index]
        "portula: role=leaf-worker; portula env-leak repair: "
        "inherited_env_leak=true "
        "proc_ancestor_node_id=claude:proj-pid "
        "env_claimed_parent_id=baton:portfolio "
        "env_claimed_role=project-coordinator"
    )
    child = store.get_org_node("codex:child-after-cli")
    assert child is not None
    assert (child["parent_node_id"], child["role"], child["project"], child["label"]) == (
        "claude:proj-pid",
        "leaf-worker",
        "portula",
        None,
    )
