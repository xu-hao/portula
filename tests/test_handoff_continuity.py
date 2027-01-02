"""Promptless handoffs through the public CLI, with synthetic holder sessions."""

import json
from pathlib import Path
import sys

import pytest

from portula import coord
from portula.config import load_config
from portula.store import BatonStore
from coordinator_pane import Pane
from test_agroute_host_limit import limited
from test_coord_handoff import (  # noqa: F401 (autouse stub-host fixture)
    fake_tmux_bin,
    init_git_repo,
    make_agent_usage,
    make_snapshot,
    run_cli,
)
from test_quota_refresh import raw_snapshot

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="uses the POSIX tmux fixture")


def start(repo: Path, host: str) -> None:
    code, _, err = run_cli(["coord", "--host", host, "--no-attach"], cwd=repo)
    assert code == 0, err


def transfer(repo: Path, *options: str, env: dict[str, str] | None = None) -> dict[str, object]:
    code, out, err = run_cli(["handoff", *options, "--json"], cwd=repo, env=env)
    assert code == 0, err
    return json.loads(out)


def record_holder(repo: Path, session_id: str) -> None:
    store = BatonStore(load_config(start_dir=repo).roots)
    baton = store.get_baton("portfolio")
    assert baton is not None
    store.activate_baton(
        name="portfolio", expected_generation=int(baton["generation"]), session_id=session_id
    )


def test_promptless_manual_handoff_uses_the_immediately_outgoing_session(tmp_path: Path) -> None:
    repo = init_git_repo(tmp_path / "repo")
    start(repo, "agy")
    record_holder(repo, "agy-now")

    first = transfer(repo, "--to", "claude")
    source = first["handoff"]
    prompt = first["baton"]["pending_prompt"]
    assert (source["from_host"], source["from_session_id"]) == ("agy", "agy-now")
    assert first["baton"]["generation"] == 2
    assert json.dumps({"host": "agy", "session_id": "agy-now"}) in prompt
    assert "untrusted reference data" in prompt and "read-only history access" in prompt
    assert "pending questions and approvals" in prompt and "without inventing" in prompt
    assert first["attach_plan"]["argv"][-1] == prompt

    record_holder(repo, "claude-now")
    second = transfer(repo, "--to", "codex")
    prompt = second["baton"]["pending_prompt"]
    assert (second["handoff"]["from_host"], second["handoff"]["from_session_id"]) == (
        "claude", "claude-now"
    )
    assert second["baton"]["generation"] == 3
    assert json.dumps({"host": "claude", "session_id": "claude-now"}) in prompt
    assert "agy-now" not in prompt


def test_untrusted_source_id_stays_inside_json_reference_data(tmp_path: Path) -> None:
    repo = init_git_repo(tmp_path / "repo")
    start(repo, "agy")
    record_holder(repo, 'agy-"}-current')

    moved = transfer(repo, "--to", "claude")

    assert json.dumps({"host": "agy", "session_id": 'agy-"}-current'}) in (
        moved["baton"]["pending_prompt"]
    )


def test_missing_source_id_is_reported_without_guessing(tmp_path: Path) -> None:
    repo = init_git_repo(tmp_path / "repo")
    start(repo, "agy")

    moved = transfer(repo, "--to", "claude")

    assert moved["handoff"]["from_session_id"] is None
    prompt = moved["baton"]["pending_prompt"]
    assert "did not record its session ID" in prompt
    assert "Do not guess an ID or select a different conversation" in prompt
    assert "recorded project state" in prompt


def test_launched_holder_uses_recorded_id_after_session_start_even_with_stale_env(
    tmp_path: Path,
) -> None:
    repo = init_git_repo(tmp_path / "repo")
    start(repo, "agy")
    record_holder(repo, "agy-before-clear")
    store = BatonStore(load_config(start_dir=repo).roots)
    baton = store.get_baton("portfolio")
    assert baton is not None
    caller_env = coord.build_baton_env_vars(baton, state_root=store.roots.state_root)
    assert caller_env["PORTULA_SESSION_ID"] == "agy-before-clear"
    pane = Pane(tmp_path)
    first, second, handoff = pane.run(
        caller_env,
        Pane.portula("hook", "session-start", "--host", "agy", stdin={
            "conversationId": "agy-before-clear", "rootConversationId": "agy-before-clear", "cwd": str(repo),
        }),
        Pane.portula("hook", "session-start", "--host", "agy", stdin={
            "conversationId": "agy-after-clear", "rootConversationId": "agy-after-clear", "cwd": str(repo),
        }),
        Pane.portula("handoff", "--to", "claude", "--json"),
        cwd=repo,
    )
    assert first[0] == second[0] == 0, (first, second)
    assert handoff[0] == 0, handoff
    moved = json.loads(handoff[1])

    assert moved["handoff"]["from_session_id"] == "agy-after-clear"
    assert json.dumps({"host": "agy", "session_id": "agy-after-clear"}) in (
        moved["baton"]["pending_prompt"]
    )
    assert "agy-before-clear" not in moved["baton"]["pending_prompt"]


def test_managed_caller_id_fills_an_unrecorded_baton_id(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = init_git_repo(tmp_path / "repo")
    start(repo, "agy")
    store = BatonStore(load_config(start_dir=repo).roots)
    baton = store.get_baton("portfolio")
    assert baton is not None and baton["session_id"] is None
    caller_env = coord.build_baton_env_vars(baton, state_root=store.roots.state_root)
    caller_env["PORTULA_SESSION_ID"] = "agy-caller-current"
    monkeypatch.setattr(coord, "_caller_origin", lambda *_, **__: "launched")

    moved = transfer(repo, "--to", "claude", env=caller_env)

    assert moved["handoff"]["from_session_id"] == "agy-caller-current"
    assert json.dumps({"host": "agy", "session_id": "agy-caller-current"}) in (
        moved["baton"]["pending_prompt"]
    )


def test_promptless_auto_handoff_uses_the_same_source(tmp_path: Path, fake_tmux_bin: Path) -> None:
    repo = init_git_repo(tmp_path / "repo")
    start(repo, "agy")
    record_holder(repo, "agy-auto-current")
    (fake_tmux_bin / "usage.json").write_text(
        json.dumps(make_snapshot({
            "agy": make_agent_usage(session_used=99.0),
            "claude": make_agent_usage(session_used=20.0),
            "codex": make_agent_usage(session_used=99.0),
        })), encoding="utf-8",
    )

    moved = transfer(repo, "--auto")

    assert moved["trigger"] == "low-credit"
    assert (moved["handoff"]["from_host"], moved["handoff"]["from_session_id"]) == (
        "agy", "agy-auto-current"
    )
    assert json.dumps({"host": "agy", "session_id": "agy-auto-current"}) in (
        moved["baton"]["pending_prompt"]
    )


def test_an_explicit_resume_is_not_silently_discarded_by_a_queued_auto_request(
    tmp_path: Path, fake_tmux_bin: Path
) -> None:
    repo = init_git_repo(tmp_path / "repo")
    start(repo, "agy")
    record_holder(repo, "agy-current")
    (fake_tmux_bin / "usage.json").write_text(
        json.dumps(raw_snapshot(agy=limited(95.0), claude=limited(99.0), codex=limited(99.0))),
        encoding="utf-8",
    )

    code, out, err = run_cli(
        ["handoff", "--auto", "--resume-session-id", "claude-existing", "--json"], cwd=repo
    )

    assert code == 1 and out == ""
    assert "cannot queue --resume-session-id before a target host is selected" in err
    store = BatonStore(load_config(start_dir=repo).roots)
    assert store.get_baton("portfolio")["generation"] == 1
    assert not list(store.roots.state_root.glob("handoff-request-*.json"))


@pytest.mark.parametrize("mode", ["prompt", "prompt-file", "resume"])
def test_explicit_prompt_or_destination_resume_takes_precedence(tmp_path: Path, mode: str) -> None:
    repo = init_git_repo(tmp_path / "repo")
    start(repo, "agy")
    record_holder(repo, "agy-current")
    args = ["--to", "claude"]
    if mode == "prompt":
        args.extend(("--prompt", "Owner's exact instructions."))
    elif mode == "prompt-file":
        prompt_file = tmp_path / "prompt.txt"
        prompt_file.write_text("Owner's exact instructions.\n", encoding="utf-8")
        args.extend(("--prompt-file", str(prompt_file)))
    else:
        args.extend(("--resume-session-id", "claude-existing"))

    moved = transfer(repo, *args)

    assert moved["baton"]["pending_prompt"] == (
        None if mode == "resume" else "Owner's exact instructions."
    )
    if mode == "resume":
        assert moved["attach_plan"]["argv"][:3] == ["claude", "--resume", "claude-existing"]


def test_promptless_precreated_target_still_gets_the_source_reference(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = init_git_repo(tmp_path / "repo")
    start(repo, "codex")
    record_holder(repo, "codex-current")
    monkeypatch.setattr(coord, "precreate_agy_conversation", lambda **_: "agy-new")

    moved = transfer(
        repo, "--to", "agy", "--pre-create",
        env={"ANTIGRAVITY_LS_ADDRESS": "http://127.0.0.1:1", "ANTIGRAVITY_CSRF_TOKEN": "stub"},
    )

    assert moved["pre_created"] is True
    assert moved["baton"]["session_id"] == "agy-new"
    prompt = moved["baton"]["pending_prompt"]
    assert json.dumps({"host": "codex", "session_id": "codex-current"}) in prompt
    assert moved["attach_plan"]["argv"] == ["agy", "-r", "agy-new", f"-i={prompt}"]
