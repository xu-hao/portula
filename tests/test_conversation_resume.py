"""Which conversation a coordinator resumes: recorded by its session-start hook, resumed by attach.

Each test names one row of the state matrix in the pull request body: host, how the conversation
started, baton state, whether the saved conversation is present, and whether a prompt is pending.
"""

from __future__ import annotations

import io
import json
import os
from pathlib import Path
import subprocess
import sys
import time
from types import SimpleNamespace
from collections.abc import Callable
from contextlib import closing
from typing import Any
import uuid

import pytest

from coordinator_pane import HOSTS, SRC, Pane, write_windows_executable
from portula import coord
from portula.config import load_config
from portula.store import BatonStore
from test_hooks import repo, start_baton, store_for  # noqa: F401 (repo is a fixture)

TITLE = coord.claude_session_title("ops", 1)
# A helper inside the coordinator's process: Claude and Antigravity mark it, Codex reuses the parent ID.
HELPER_PAYLOADS: dict[str, dict[str, object]] = {
    "claude": {"session_id": "helper-1", "agent_id": "a-1", "agent_type": "Explore"},
    "agy": {"conversationId": "helper-1", "rootConversationId": "conv-1"},
    "codex": {"session_id": "conv-1"},
}
_HOLD_LOCK = """
import fcntl, os, sys, time
fd = os.open(sys.argv[1], os.O_RDWR)
fcntl.flock(fd, fcntl.LOCK_EX)
print("locked", flush=True)
time.sleep(60)
"""
# A host that records its argv and fails the way a missing conversation does: at once, status 1.
_RESUMING_HOST = f"""#!{sys.executable}
import json, os, subprocess, sys
argv = sys.argv[1:]
if argv == ["--help"]:
    print("  --no-daemon  Run without the background server")
    sys.exit(0)
with open(os.environ["STUB_LOG"], "a", encoding="utf-8") as fh:
    fh.write(json.dumps(argv) + "\\n")
gone = json.loads(os.environ["STUB_GONE"])
if os.environ["STUB_FAIL"] == "1" or any(arg in gone for arg in argv):
    sys.stderr.write("No conversation found with session ID\\n")
    sys.exit(1)
text = sys.stdin.read()
for step in (json.loads(text)["steps"] if text.strip() else []):
    subprocess.run(step["argv"], input=step["stdin"], text=True, check=False)
"""


def sid_key(host: str) -> str:
    return "conversationId" if host == "agy" else "session_id"


def hook_step(host: str, sid: str, **extra: object) -> dict[str, object]:
    """Run the session-start hook the way the host runs it, for a conversation named *sid*."""
    body: dict[str, object] = {sid_key(host): sid}
    if host == "agy":
        body["rootConversationId"] = sid
    body.update(extra)
    return Pane.portula("hook", "session-start", "--host", host, stdin=body)


def baton_of(repo: Path) -> dict[str, Any]:
    baton = store_for(repo).get_baton("ops")
    assert baton is not None
    return baton


def coordinators(repo: Path) -> set[str]:
    return {
        str(s["session_id"])
        for s in store_for(repo).snapshot().sessions
        if s["baton_holder"] and s["status"] == "active"
    }


def resume_argv(host: str, sid: str) -> list[str]:
    """The arguments that resume *sid* on *host*, as the loop passes them (without the program)."""
    return {
        "claude": ["--resume", sid, "-n", TITLE],
        "codex": ["resume", "--no-daemon", sid],
        "agy": ["-r", sid],
    }[host]


@pytest.fixture
def pane(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Pane:
    pane = Pane(tmp_path)
    monkeypatch.setenv("PATH", f"{pane.bin}{os.pathsep}{os.environ['PATH']}")
    return pane


# --- the hook records the coordinator's own conversation --------------------------------------


@pytest.mark.parametrize("host", ["codex", "agy"])
def test_first_conversation_of_a_launched_coordinator_is_recorded(repo: Path, pane: Pane, host: str) -> None:
    # launch, no saved ID yet, baton open, no prompt pending
    env = start_baton(repo, host=host)
    assert baton_of(repo)["session_id"] is None
    pane.run(env, hook_step(host, "conv-1"), cwd=repo)
    baton = baton_of(repo)
    assert (baton["session_id"], baton["generation"], baton["status"]) == ("conv-1", 1, "active")
    assert coordinators(repo) == {"conv-1"}


@pytest.mark.parametrize("host", HOSTS)
def test_a_new_conversation_in_the_same_process_becomes_the_resumed_one(repo: Path, pane: Pane, host: str) -> None:
    # /new or /clear: the same host process reports a second conversation
    env = start_baton(repo, host=host)
    pane.run(env, hook_step(host, "conv-1"), hook_step(host, "conv-2"), cwd=repo)
    assert baton_of(repo)["session_id"] == "conv-2"
    assert coordinators(repo) == {"conv-2"}


@pytest.mark.parametrize("host", HOSTS)
def test_returning_to_an_earlier_conversation_makes_it_the_resumed_one_again(repo: Path, pane: Pane, host: str) -> None:
    # /resume of an earlier conversation inside the same process
    env = start_baton(repo, host=host)
    pane.run(env, hook_step(host, "conv-1"), hook_step(host, "conv-2"), hook_step(host, "conv-1"), cwd=repo)
    assert baton_of(repo)["session_id"] == "conv-1"
    assert coordinators(repo) == {"conv-1"}


@pytest.mark.parametrize("host", HOSTS)
def test_a_helper_inside_the_coordinator_process_never_replaces_its_conversation(repo: Path, pane: Pane, host: str) -> None:
    # in-process subagent (Task, spawn_agent, subagents): its hook runs in the coordinator's process
    env = start_baton(repo, host=host)
    helper = Pane.portula("hook", "session-start", "--host", host, stdin=HELPER_PAYLOADS[host])
    pane.run(env, hook_step(host, "conv-1"), helper, cwd=repo)
    assert baton_of(repo)["session_id"] == "conv-1"
    assert coordinators(repo) == {"conv-1"}


@pytest.mark.parametrize("host", HOSTS)
@pytest.mark.parametrize("wrapper", ["direct", "shell"])
def test_a_session_the_coordinator_started_never_changes_its_baton(repo: Path, pane: Pane, host: str, wrapper: str) -> None:
    # nested session started by the coordinator through its own tools
    env = start_baton(repo, host=host)
    wrappers = {"direct": [], "shell": ["sh", "-c", '"$@"; exit $?', "sh"]}
    child = pane.agent(host, hook_step(host, "child-1"), wrapper=wrappers[wrapper])
    pane.run(env, hook_step(host, "conv-1"), child, cwd=repo)
    assert baton_of(repo)["session_id"] == "conv-1"
    assert coordinators(repo) == {"conv-1"}


@pytest.mark.parametrize("host", HOSTS)
def test_a_late_hook_from_an_earlier_generation_changes_nothing(repo: Path, pane: Pane, host: str) -> None:
    # baton handed on to generation 2 (no session yet); generation 1's process reports late
    old_env = start_baton(repo, host=host)
    store_for(repo).start_baton(name="ops", host=host, start_dir=repo, status="active", force_new=True)
    pane.run(old_env, hook_step(host, "late-1"), cwd=repo)
    baton = baton_of(repo)
    assert (baton["generation"], baton["session_id"]) == (2, None)
    assert coordinators(repo) == set()


@pytest.mark.parametrize("host", HOSTS)
def test_a_session_of_another_baton_changes_only_its_own_baton(repo: Path, pane: Pane, host: str) -> None:
    other_env = start_baton(repo, name="other", host=host)
    start_baton(repo, name="ops", host=host)
    pane.run(other_env, hook_step(host, "other-1"), cwd=repo)
    assert baton_of(repo)["session_id"] is None
    assert store_for(repo).get_baton("other")["session_id"] == "other-1"


@pytest.mark.parametrize("host", HOSTS)
def test_a_released_baton_is_not_recorded_again(repo: Path, pane: Pane, host: str) -> None:
    # baton state: released
    env = start_baton(repo, host=host)
    store_for(repo).release_baton(name="ops")
    pane.run(env, hook_step(host, "conv-1"), cwd=repo)
    assert baton_of(repo)["status"] == "released"
    assert baton_of(repo)["session_id"] is None
    assert coordinators(repo) == set()


def test_an_agy_that_sends_no_root_conversation_id_keeps_the_recorded_one(repo: Path, pane: Pane) -> None:
    # Antigravity before CLI 1.5.22 sends no rootConversationId, so its ID cannot be told apart from a
    # helper's: the role is given, but the conversation is not recorded on the baton
    env = start_baton(repo, host="agy")
    old_style = Pane.portula("hook", "session-start", "--host", "agy", stdin={"conversationId": "conv-2"})
    results = pane.run(env, hook_step("agy", "conv-1"), old_style, cwd=repo)
    assert "portfolio-coordinator" in results[1][1]
    assert baton_of(repo)["session_id"] == "conv-1"


@pytest.mark.parametrize("host", HOSTS)
def test_a_damaged_store_leaves_the_session_alone_and_does_not_fail(repo: Path, pane: Pane, host: str) -> None:
    env = start_baton(repo, host=host)
    store_for(repo).db_path.write_bytes(b"not a sqlite database")
    ((code, out, err),) = pane.run(env, hook_step(host, "conv-1"), cwd=repo)
    assert (code, json.loads(out), err) == (0, {}, "")


@pytest.mark.parametrize("host", HOSTS)
@pytest.mark.skipif(sys.platform == "win32", reason="holds the lock from a POSIX flock subprocess")
def test_a_busy_store_leaves_the_session_alone_and_returns_quickly(repo: Path, pane: Pane, host: str) -> None:
    env = start_baton(repo, host=host)
    lock = store_for(repo).roots.state_root / "store.lock"
    holder = subprocess.Popen([sys.executable, "-c", _HOLD_LOCK, str(lock)], stdout=subprocess.PIPE, text=True)
    try:
        assert holder.stdout is not None and holder.stdout.readline() == "locked\n"
        started = time.monotonic()
        ((code, out, err),) = pane.run(env, hook_step(host, "conv-1"), cwd=repo)
        elapsed = time.monotonic() - started
    finally:
        holder.kill()
        holder.wait()
    assert (code, json.loads(out), err) == (0, {}, "")
    assert elapsed < 15
    assert baton_of(repo)["session_id"] is None


def test_the_store_moves_a_session_only_for_the_open_baton_of_its_generation_and_host(repo: Path) -> None:
    store = store_for(repo)
    store.start_baton(name="ops", host="codex", start_dir=repo, status="active")

    def adopt(**fields: object) -> object:
        options = {"name": "ops", "generation": 1, "host": "codex", "session_id": "conv-1", **fields}
        return store.adopt_coordinator_session(**options)  # type: ignore[arg-type]

    assert adopt(generation=2) is None
    assert adopt(host="claude") is None
    assert baton_of(repo)["session_id"] is None
    assert adopt() is not None
    assert baton_of(repo)["session_id"] == "conv-1"
    store.release_baton(name="ops")
    assert adopt(session_id="conv-2") is None


# --- attach resumes the recorded conversation -------------------------------------------------


@pytest.fixture
def stub_hosts(tmp_path: Path) -> SimpleNamespace:
    bin_dir = tmp_path / "stub-bin"
    bin_dir.mkdir()
    for host in HOSTS:
        script = bin_dir / host
        script.write_text(_RESUMING_HOST, encoding="utf-8")
        if sys.platform == "win32":
            write_windows_executable(script)
        else:
            script.chmod(0o755)
    env = {"PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
           "STUB_LOG": str(tmp_path / "launches.jsonl")}
    if sys.platform != "win32":
        env["PYTHONPATH"] = str(SRC)
    return SimpleNamespace(env=env, log=tmp_path / "launches.jsonl")


def run_loop(repo: Path, world: SimpleNamespace, *, steps: tuple = (), gone: tuple = (), fail: bool = False) -> subprocess.CompletedProcess:
    """Run one pane loop (portula _coord-run) in a real process, and wait for it."""
    env = {**os.environ, **world.env, "STUB_GONE": json.dumps(list(gone)), "STUB_FAIL": "1" if fail else "0"}
    python = [sys.executable]
    encoding = None
    if sys.platform == "win32":
        # Isolated mode ignores PYTHONUTF8, so set UTF-8 for the two ends of the pipe.
        python.extend(("-I", "-X", "utf8"))
        encoding = "utf-8"
    proc = subprocess.run(
        [*python, "-m", "portula", "_coord-run", "--name", "ops"],
        cwd=repo, env=env, input=json.dumps({"steps": list(steps)}),
        capture_output=True, text=True, encoding=encoding, timeout=120, check=False,
    )
    assert proc.returncode == 0, proc.stderr
    return proc


def launches(world: SimpleNamespace) -> list[list[str]]:
    if not world.log.exists():
        return []
    return [json.loads(line) for line in world.log.read_text(encoding="utf-8").splitlines()]


@pytest.mark.parametrize("host", HOSTS)
def test_attach_resumes_the_latest_conversation_of_the_launched_coordinator(
    repo: Path, stub_hosts: SimpleNamespace, host: str
) -> None:
    start_baton(repo, host=host)
    run_loop(repo, stub_hosts, steps=[hook_step(host, "conv-1"), hook_step(host, "conv-2")])  # then /new
    run_loop(repo, stub_hosts)
    assert launches(stub_hosts)[-1] == resume_argv(host, "conv-2")


def test_attach_without_a_codex_hook_id_offers_the_picker_then_resumes_the_chosen_conversation(
    repo: Path, stub_hosts: SimpleNamespace
) -> None:
    # A real first launch is pending, and may exit before Codex trusts the session-start hook.
    store_for(repo).start_baton(name="ops", host="codex", start_dir=repo, status="pending_launch")
    run_loop(repo, stub_hosts)
    assert (baton_of(repo)["status"], baton_of(repo)["session_id"]) == ("active", None)
    # Another conversation in the same directory must not be selected by recency.
    start_baton(repo, name="other", host="codex", session_id="unrelated-newer")
    run_loop(repo, stub_hosts, steps=[hook_step("codex", "chosen-coordinator")])
    run_loop(repo, stub_hosts)
    assert launches(stub_hosts) == [
        ["--no-daemon"],
        ["resume", "--no-daemon"],
        ["resume", "--no-daemon", "chosen-coordinator"],
    ]
    assert baton_of(repo)["session_id"] == "chosen-coordinator"
    assert store_for(repo).get_baton("other")["session_id"] == "unrelated-newer"


@pytest.mark.parametrize("status,prompt", [
    ("pending_launch", None),
    ("pending_launch", "Continue #9."),
    ("pending_launch", "- Continue #9."),
    ("active", "- Continue #9."),
])
def test_an_unknown_codex_id_keeps_new_launches_and_pending_prompts_out_of_the_picker(
    repo: Path, stub_hosts: SimpleNamespace, status: str, prompt: str | None
) -> None:
    store_for(repo).start_baton(
        name="ops", host="codex", start_dir=repo, status=status, pending_prompt=prompt
    )
    run_loop(repo, stub_hosts)
    prompt_args = (["--", prompt] if prompt.startswith("-") else [prompt]) if prompt else []
    assert launches(stub_hosts) == [["--no-daemon", *prompt_args]]
    assert baton_of(repo)["pending_prompt"] is None


@pytest.mark.parametrize("fail", [False, True], ids=["clean-exit", "failed-exit"])
def test_a_codex_picker_that_exits_does_not_start_a_replacement(
    repo: Path, stub_hosts: SimpleNamespace, fail: bool
) -> None:
    start_baton(repo, host="codex")
    run_loop(repo, stub_hosts, fail=fail)
    run_loop(repo, stub_hosts, fail=fail)
    assert launches(stub_hosts) == [["resume", "--no-daemon"], ["resume", "--no-daemon"]]
    assert baton_of(repo)["session_id"] is None


@pytest.mark.parametrize("host", ["claude", "codex"])
def test_a_conversation_that_is_gone_is_replaced_once_and_the_pane_says_so(
    repo: Path, stub_hosts: SimpleNamespace, host: str
) -> None:
    # saved conversation gone, no prompt pending
    start_baton(repo, host=host)
    run_loop(repo, stub_hosts, steps=[hook_step(host, "conv-1")])
    second = run_loop(repo, stub_hosts, gone=("conv-1",))
    calls = launches(stub_hosts)
    assert calls[-2] == resume_argv(host, "conv-1")
    if host == "claude":
        assert calls[-1][0] == "--session-id" and calls[-1][2:] == ["-n", TITLE]
        uuid.UUID(calls[-1][1])
        assert baton_of(repo)["session_id"] == calls[-1][1]
    else:
        assert calls[-1] == ["--no-daemon"]
        assert baton_of(repo)["session_id"] == "conv-1"  # kept until the hook records a new one
    assert "conv-1" in second.stderr and "new" in second.stderr


@pytest.mark.parametrize("host", ["claude", "codex"])
def test_a_replacement_that_fails_too_is_not_retried(repo: Path, stub_hosts: SimpleNamespace, host: str) -> None:
    start_baton(repo, host=host)
    run_loop(repo, stub_hosts, steps=[hook_step(host, "conv-1")])
    run_loop(repo, stub_hosts, fail=True)
    assert len(launches(stub_hosts)) == 1 + 2  # the first run, then resume and one replacement
    assert baton_of(repo)["session_id"] == "conv-1"  # the saved conversation is still the baton's


@pytest.fixture
def host_bin(tmp_path: Path) -> Path:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for host in HOSTS:
        script = bin_dir / host
        script.write_text("#!/bin/sh\n", encoding="utf-8")
        if sys.platform == "win32":
            script.with_suffix(".exe").touch()  # fake_run handles every launch
        else:
            script.chmod(0o755)
    return bin_dir


def loop_with_outcomes(
    repo: Path,
    host_bin: Path,
    monkeypatch: pytest.MonkeyPatch,
    outcomes: list[tuple[int, float]],
    *,
    on_launch: Callable[[int], None] | None = None,
    timeline: list[tuple[str, object]] | None = None,
) -> tuple[list[list[str]], str, dict[str, Any]]:
    """Run the attach loop in-process; each launch exits with (status, seconds it took).

    on_launch(index) runs as each launch starts. With timeline, status-bar updates and launches are
    recorded in order.
    """
    calls: list[list[str]] = []
    clock = [0.0]
    real_run = subprocess.run

    def fake_run(argv: list[str], **kwargs: object) -> Any:
        if (Path(argv[0]).stem if sys.platform == "win32" else Path(argv[0]).name) not in HOSTS:
            return real_run(argv, **kwargs)  # git, and anything else the loop runs
        if list(argv[1:]) == ["--help"]:
            return SimpleNamespace(returncode=0, stdout="  --no-daemon  Run without the background server\n")
        index = len(calls)
        code, took = outcomes.pop(0)
        calls.append(list(argv[1:]))
        if timeline is not None:
            timeline.append(("launch", list(argv[1:])))
        clock[0] += took
        if on_launch is not None:
            on_launch(index)
        return SimpleNamespace(returncode=code)

    def record_status(target: object, *, repo: object, baton: object, env: object, note: object = None) -> None:
        assert timeline is not None
        timeline.append(("status", note))

    def fake_host(argv: list[str], **kwargs: object) -> Any:
        return coord.supervise.HostRun(returncode=fake_run(argv).returncode, ended=coord.supervise.ENDED_SELF)

    monkeypatch.setattr(coord.subprocess, "run", fake_run)
    monkeypatch.setattr(coord.supervise, "run_host", fake_host)
    monkeypatch.setattr(coord, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    if timeline is not None:
        monkeypatch.setattr(coord, "tmux_set_status", record_status)
        monkeypatch.setattr(coord, "tmux_kill_session", lambda *args, **kwargs: False)
    config = load_config(start_dir=repo)
    stream = io.StringIO()
    coord.run_coord_loop(
        store=BatonStore(config.roots), config=config, name="ops",
        env={"PATH": f"{host_bin}{os.pathsep}{os.environ['PATH']}"}, status_stream=stream,
        tmux_target=object() if timeline is not None else None,  # type: ignore[arg-type]
    )
    return calls, stream.getvalue(), BatonStore(config.roots).get_baton("ops") or {}


@pytest.mark.parametrize("host", ["claude", "codex", "agy"])
def test_a_long_failed_session_is_not_replaced(repo: Path, host_bin: Path, monkeypatch: pytest.MonkeyPatch, host: str) -> None:
    start_baton(repo, host=host, session_id="conv-1")
    calls, stream, _ = loop_with_outcomes(repo, host_bin, monkeypatch, [(1, 120.0)])
    assert len(calls) == 1 and "conv-1" not in stream


@pytest.mark.parametrize("host", ["claude", "codex", "agy"])
def test_a_clean_exit_is_never_replaced(repo: Path, host_bin: Path, monkeypatch: pytest.MonkeyPatch, host: str) -> None:
    start_baton(repo, host=host, session_id="conv-1")
    calls, stream, _ = loop_with_outcomes(repo, host_bin, monkeypatch, [(0, 2.0)])
    assert len(calls) == 1 and "conv-1" not in stream


@pytest.mark.parametrize("host", ["claude", "codex"])
def test_a_quick_failure_replaces_the_conversation_once_and_keeps_the_prompt(
    repo: Path, host_bin: Path, monkeypatch: pytest.MonkeyPatch, host: str
) -> None:
    # saved conversation gone, prompt pending
    start_baton(repo, host=host, session_id="conv-1", pending_prompt="Continue #9.")
    calls, stream, baton = loop_with_outcomes(repo, host_bin, monkeypatch, [(1, 2.0), (0, 60.0)])
    assert len(calls) == 2
    assert "conv-1" in calls[0] and calls[0][-1] == "Continue #9."
    assert calls[1][-1] == "Continue #9."
    if host == "claude":
        assert calls[1][:1] == ["--session-id"] and calls[1][2:] == ["-n", TITLE, "Continue #9."]
        uuid.UUID(str(baton["session_id"]))
        assert baton["session_id"] != "conv-1"
    else:
        assert calls[1] == ["--no-daemon", "Continue #9."]
        assert baton["session_id"] == "conv-1"  # kept until the hook records a new conversation
    assert "conv-1" in stream and "new" in stream


def test_agy_gone_is_not_detectable_so_it_is_not_replaced(repo: Path, host_bin: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # agy -r of a missing conversation starts a new one silently, so no failure shows
    start_baton(repo, host="agy", session_id="conv-1")
    calls, stream, _ = loop_with_outcomes(repo, host_bin, monkeypatch, [(1, 2.0)])
    assert calls == [resume_argv("agy", "conv-1")] and "conv-1" not in stream


@pytest.mark.parametrize("host", ["codex", "agy"])
def test_a_fresh_conversation_that_fails_is_not_replaced(repo: Path, host_bin: Path, monkeypatch: pytest.MonkeyPatch, host: str) -> None:
    # no saved conversation to resume: nothing to replace
    start_baton(repo, host=host)
    calls, _, _ = loop_with_outcomes(repo, host_bin, monkeypatch, [(1, 2.0)])
    assert len(calls) == 1


def test_a_main_session_that_names_an_agent_is_recorded(repo: Path, pane: Pane) -> None:
    # claude --agent <name>: the main session carries agent_type, not agent_id
    env = start_baton(repo, host="claude")
    named = Pane.portula("hook", "session-start", "--host", "claude",
                         stdin={"session_id": "conv-1", "agent_type": "security-reviewer"})
    pane.run(env, named, cwd=repo)
    assert baton_of(repo)["session_id"] == "conv-1"
    assert coordinators(repo) == {"conv-1"}


@pytest.mark.parametrize("host", ["claude", "codex"])
def test_a_replacement_that_fails_at_once_leaves_the_saved_conversation_on_the_baton(
    repo: Path, host_bin: Path, monkeypatch: pytest.MonkeyPatch, host: str
) -> None:
    # the saved conversation is gone or the config is broken: the replacement fails at once too
    start_baton(repo, host=host, session_id="conv-1")
    store_for(repo).adopt_coordinator_session(name="ops", generation=1, host=host, session_id="conv-1")
    calls, stream, baton = loop_with_outcomes(repo, host_bin, monkeypatch, [(1, 2.0), (1, 2.0)])
    assert len(calls) == 2
    assert baton["session_id"] == "conv-1"
    assert coordinators(repo) == {"conv-1"}
    assert "could not be reopened" in stream


@pytest.mark.parametrize("host", ["claude", "codex"])
def test_a_conversation_the_hook_records_during_a_replacement_is_not_overwritten(
    repo: Path, host_bin: Path, monkeypatch: pytest.MonkeyPatch, host: str
) -> None:
    start_baton(repo, host=host, session_id="conv-1")
    store_for(repo).adopt_coordinator_session(name="ops", generation=1, host=host, session_id="conv-1")

    def hook_records_conv_3(index: int) -> None:
        if index == 1:  # the replacement has started, and its session-start hook reports conv-3
            store_for(repo).adopt_coordinator_session(name="ops", generation=1, host=host, session_id="conv-3")

    _, _, baton = loop_with_outcomes(
        repo, host_bin, monkeypatch, [(1, 2.0), (1, 2.0)], on_launch=hook_records_conv_3
    )
    assert baton["session_id"] == "conv-3"
    assert coordinators(repo) == {"conv-3"}


def test_the_status_bar_says_while_the_replacement_runs_that_the_saved_chat_was_not_reopened(
    repo: Path, host_bin: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Claude Code and Codex clear the pane when they start, so the status bar carries the news
    start_baton(repo, host="codex", session_id="conv-1")
    timeline: list[tuple[str, object]] = []
    loop_with_outcomes(repo, host_bin, monkeypatch, [(1, 2.0), (0, 60.0)], timeline=timeline)
    assert timeline == [
        ("status", None),
        ("launch", ["resume", "--no-daemon", "conv-1"]),
        ("status", "saved chat not reopened"),
        ("launch", ["--no-daemon"]),
    ]


@pytest.mark.parametrize("change", ["handoff", "release"])
def test_a_handoff_or_release_during_a_failing_resume_is_followed_not_replaced(
    repo: Path, host_bin: Path, monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    # the baton moves on while the resume is failing: no replacement, no note, the loop follows the baton
    start_baton(repo, host="codex", session_id="conv-1")
    store_for(repo).adopt_coordinator_session(name="ops", generation=1, host="codex", session_id="conv-1")

    def land_change(index: int) -> None:
        if index == 0:  # while the resume is failing
            if change == "handoff":
                store_for(repo).start_baton(
                    name="ops", host="claude", start_dir=repo, status="active", force_new=True
                )
            else:
                store_for(repo).release_baton(name="ops")

    timeline: list[tuple[str, object]] = []
    outcomes = [(1, 2.0), (0, 5.0)] if change == "handoff" else [(1, 2.0)]
    calls, stream, _ = loop_with_outcomes(
        repo, host_bin, monkeypatch, outcomes, on_launch=land_change, timeline=timeline
    )
    assert "could not be reopened" not in stream
    assert ("status", "saved chat not reopened") not in timeline
    if change == "handoff":
        assert len(calls) == 2 and calls[1][0] == "--session-id"  # the successor, not a replacement
    else:
        assert len(calls) == 1


def test_a_codex_replacement_keeps_the_saved_id_until_the_hook_records_a_new_one(
    repo: Path, host_bin: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    start_baton(repo, host="codex", session_id="conv-1")
    calls, _, baton = loop_with_outcomes(repo, host_bin, monkeypatch, [(1, 2.0), (0, 60.0)])
    assert calls[1] == ["--no-daemon"]
    assert baton["session_id"] == "conv-1"


def test_a_codex_replacement_records_the_conversation_its_hook_reports(repo: Path, stub_hosts: SimpleNamespace) -> None:
    start_baton(repo, host="codex")
    run_loop(repo, stub_hosts, steps=[hook_step("codex", "conv-1")])
    run_loop(repo, stub_hosts, gone=("conv-1",), steps=[hook_step("codex", "conv-2")])
    assert baton_of(repo)["session_id"] == "conv-2"
    assert coordinators(repo) == {"conv-2"}


def test_a_handoff_from_a_codex_replacement_whose_conversation_is_not_recorded_yet_works(
    repo: Path, stub_hosts: SimpleNamespace
) -> None:
    start_baton(repo, host="codex")
    run_loop(repo, stub_hosts, steps=[hook_step("codex", "conv-1")])
    handoff = Pane.portula("handoff", "--to", "claude", "--prompt", "Continue.", "--reason", "test")
    run_loop(repo, stub_hosts, gone=("conv-1",), steps=[handoff])
    baton = baton_of(repo)
    assert (baton["generation"], baton["host"]) == (2, "claude")


# --- a conversation belongs to one baton -------------------------------------------------


def refused_by_other_baton(host: str, holder: str, mine: str) -> dict[str, object]:
    """What the hook shows when another baton keeps the conversation: a message, no role."""
    message = f"portula: this conversation belongs to baton {holder!r}, so baton {mine!r} keeps its own."
    if host == "agy":
        return {"injectSteps": [{"systemMessage": {"systemMessage": message}}]}
    return {"systemMessage": message}


def baton_in(repo: Path, name: str) -> dict[str, Any]:
    baton = store_for(repo).get_baton(name)
    assert baton is not None
    return baton


@pytest.mark.parametrize("host", HOSTS)
def test_a_conversation_of_another_open_baton_is_not_recorded(repo: Path, pane: Pane, host: str) -> None:
    # a user resumes ops's conversation inside the coordinator of baton other
    env_ops = start_baton(repo, name="ops", host=host)
    pane.run(env_ops, hook_step(host, "conv-1"), cwd=repo)
    env_other = start_baton(repo, name="other", host=host)
    ((code, out, err),) = pane.run(env_other, hook_step(host, "conv-1"), cwd=repo)
    assert (code, json.loads(out), err) == (0, refused_by_other_baton(host, "ops", "other"), "")
    assert baton_in(repo, "other")["session_id"] is None
    assert baton_in(repo, "ops")["session_id"] == "conv-1"
    assert coordinators(repo) == {"conv-1"}


@pytest.mark.parametrize("how", ["handoff", "force-new"])
def test_a_conversation_another_baton_handed_off_is_not_taken_back(repo: Path, pane: Pane, how: str) -> None:
    host = "claude"
    env_ops = start_baton(repo, name="ops", host=host)
    pane.run(env_ops, hook_step(host, "conv-1"), cwd=repo)
    store = store_for(repo)
    if how == "handoff":
        store.handoff_baton(name="ops", to_host="codex")
    elif how == "release":
        store.release_baton(name="ops")
    else:
        store.start_baton(name="ops", host="codex", start_dir=repo, status="active", force_new=True)
    env_other = start_baton(repo, name="other", host=host)
    ((code, out, err),) = pane.run(env_other, hook_step(host, "conv-1"), cwd=repo)
    assert (code, json.loads(out), err) == (0, refused_by_other_baton(host, "ops", "other"), "")
    assert baton_in(repo, "other")["session_id"] is None
    session = store_for(repo).get_session(host=host, session_id="conv-1")
    assert session is not None and session["status"] == "released"


def test_an_agy_before_root_ids_does_not_take_back_another_batons_conversation(repo: Path, pane: Pane) -> None:
    env_ops = start_baton(repo, name="ops", host="agy")
    pane.run(env_ops, hook_step("agy", "conv-1"), cwd=repo)
    env_other = start_baton(repo, name="other", host="agy")
    old_style = Pane.portula("hook", "session-start", "--host", "agy", stdin={"conversationId": "conv-1"})
    ((code, out, err),) = pane.run(env_other, old_style, cwd=repo)
    assert (code, json.loads(out), err) == (0, refused_by_other_baton("agy", "ops", "other"), "")
    assert baton_in(repo, "other")["session_id"] is None
    assert baton_in(repo, "ops")["session_id"] == "conv-1"


def test_a_conversation_handed_off_and_back_within_its_baton_is_recorded_again(repo: Path, pane: Pane) -> None:
    host = "claude"
    env = start_baton(repo, name="ops", host=host)
    pane.run(env, hook_step(host, "conv-1"), cwd=repo)
    store = store_for(repo)
    store.handoff_baton(name="ops", to_host="codex")
    store.handoff_baton(name="ops", to_host=host, to_session_id="conv-1")
    env_back = coord.build_baton_env_vars(baton_in(repo, "ops"), state_root=store.roots.state_root)
    ((code, out, err),) = pane.run(env_back, hook_step(host, "conv-1"), cwd=repo)
    assert "portfolio-coordinator" in out
    assert baton_in(repo, "ops")["session_id"] == "conv-1"


_HOLD_WRITE = """
import sqlite3, sys, time
conn = sqlite3.connect(sys.argv[1], isolation_level=None)
conn.execute("BEGIN IMMEDIATE")
print("locked", flush=True)
time.sleep(60)
"""


def test_a_store_held_by_another_sqlite_writer_is_given_up_within_the_hook_limit(repo: Path, pane: Pane) -> None:
    env = start_baton(repo, host="claude")
    holder = subprocess.Popen(
        [sys.executable, "-c", _HOLD_WRITE, str(store_for(repo).db_path)], stdout=subprocess.PIPE, text=True
    )
    try:
        assert holder.stdout is not None and holder.stdout.readline() == "locked\n"
        started = time.monotonic()
        ((code, out, err),) = pane.run(env, hook_step("claude", "conv-1"), cwd=repo)
        elapsed = time.monotonic() - started
    finally:
        holder.kill()
        holder.wait()
    assert (code, json.loads(out), err) == (0, {}, "")
    assert elapsed < 10  # the hook limit is 2 seconds; the SQLite wait used to be 30


# --- handoff to a conversation of another baton ------------------------------------------


def handoff_rows(repo: Path) -> int:
    import sqlite3

    with closing(sqlite3.connect(str(store_for(repo).db_path))) as conn:
        return int(conn.execute("SELECT COUNT(*) FROM coordinator_handoffs").fetchone()[0])


@pytest.mark.parametrize("how", ["open", "earlier"])
def test_a_handoff_to_another_batons_conversation_is_refused_and_changes_nothing(
    repo: Path, pane: Pane, how: str
) -> None:
    host = "claude"
    env_ops = start_baton(repo, name="ops", host=host)
    pane.run(env_ops, hook_step(host, "conv-1"), cwd=repo)
    if how == "earlier":
        store_for(repo).handoff_baton(name="ops", to_host="codex")
    env_other = start_baton(repo, name="other", host=host)
    before, rows = baton_in(repo, "other"), handoff_rows(repo)
    ((code, out, err),) = pane.run(
        env_other,
        Pane.portula("handoff", "--to", host, "--resume-session-id", "conv-1", "--prompt", "Continue."),
        cwd=repo,
    )
    assert code != 0
    assert "conv-1" in err and "'ops'" in err and "--resume-session-id" in err
    assert baton_in(repo, "other") == before
    assert handoff_rows(repo) == rows


def test_a_handoff_back_to_a_conversation_this_baton_held_still_works(repo: Path, pane: Pane) -> None:
    host = "claude"
    env_ops = start_baton(repo, name="ops", host=host)
    pane.run(env_ops, hook_step(host, "conv-1"), cwd=repo)
    store = store_for(repo)
    store.handoff_baton(name="ops", to_host="codex")
    env_codex = coord.build_baton_env_vars(baton_in(repo, "ops"), state_root=store.roots.state_root)
    ((code, out, err),) = pane.run(
        env_codex,
        Pane.portula("handoff", "--to", host, "--resume-session-id", "conv-1"),
        cwd=repo,
    )
    assert (code, err) == (0, "")
    assert baton_in(repo, "ops")["session_id"] == "conv-1"


def test_a_pre_create_for_another_batons_conversation_queues_nothing(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from portula.validation import PortulaError

    store_for(repo).start_baton(
        name="ops", host="codex", start_dir=repo, status="active", session_id="conv-1"
    )
    start_baton(repo, name="other", host="claude")
    queued: list[object] = []
    terminal = {k: v for k, v in os.environ.items() if not k.startswith("PORTULA_")}
    monkeypatch.setattr(coord, "codex_runs_alone", lambda env: False)
    monkeypatch.setattr(coord, "precreate_codex_queue", lambda **kwargs: queued.append(kwargs))
    with pytest.raises(PortulaError, match="conv-1"):
        coord.handoff_execute(
            store=store_for(repo), config=load_config(start_dir=repo), name="other", to_host="codex",
            prompt="Continue.", resume_session_id="conv-1", pre_create=True, cwd=repo, env=terminal,
        )
    assert queued == []


def test_a_refused_conversation_exports_nothing_and_says_why(repo: Path, pane: Pane) -> None:
    host = "claude"
    env_ops = start_baton(repo, name="ops", host=host)
    pane.run(env_ops, hook_step(host, "conv-1"), cwd=repo)
    env_file = repo.parent / "claude.env"
    env_other = {**start_baton(repo, name="other", host=host), "CLAUDE_ENV_FILE": str(env_file)}
    ((code, out, err),) = pane.run(env_other, hook_step(host, "conv-1"), cwd=repo)
    assert (code, err) == (0, "")
    assert json.loads(out) == {
        "systemMessage": "portula: this conversation belongs to baton 'ops', so baton 'other' keeps its own."
    }
    assert not env_file.exists() or "PORTULA_SESSION_ID" not in env_file.read_text()


def test_a_handoff_from_a_refused_pane_leaves_the_owners_row_alone(repo: Path, pane: Pane) -> None:
    host = "claude"
    env_ops = start_baton(repo, name="ops", host=host)
    pane.run(env_ops, hook_step(host, "conv-1"), cwd=repo)
    env_other = start_baton(repo, name="other", host=host)
    # the caller's ID as the host's own variables would have it
    ((code, out, err),) = pane.run(
        {**env_other, "PORTULA_SESSION_ID": "conv-1"},
        Pane.portula("handoff", "--to", "codex"),
        cwd=repo,
    )
    assert code == 0, err
    assert baton_in(repo, "other")["host"] == "codex"
    assert baton_in(repo, "ops")["session_id"] == "conv-1"
    session = store_for(repo).get_session(host=host, session_id="conv-1")
    assert session is not None and session["status"] == "active"


@pytest.mark.parametrize("via", ["hook", "handoff"])
def test_a_conversation_of_a_released_baton_is_free_to_adopt(repo: Path, pane: Pane, via: str) -> None:
    host = "claude"
    env_ops = start_baton(repo, name="ops", host=host)
    pane.run(env_ops, hook_step(host, "conv-1"), cwd=repo)
    store_for(repo).release_baton(name="ops")
    env_other = start_baton(repo, name="other", host=host)
    if via == "hook":
        pane.run(env_other, hook_step(host, "conv-1"), cwd=repo)
    else:
        ((code, out, err),) = pane.run(
            env_other, Pane.portula("handoff", "--to", host, "--resume-session-id", "conv-1"), cwd=repo
        )
        assert code == 0, err
    assert baton_in(repo, "other")["session_id"] == "conv-1"
