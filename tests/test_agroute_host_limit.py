"""The handoff follows agroute's host limit: the command line and the pane with a stand-in `agr`."""

import json
from pathlib import Path
import threading
import time

import pytest

from portula.config import load_config
from portula.store import BatonStore
from test_coord_failover import (  # noqa: F401 (hosts and agr are fixtures)
    Agr,
    agr,
    configure,
    ends,
    handoffs,
    hosts,
    log_lines,
    register,
    run_loop,
    store_of,
)
from test_coord_handoff import (  # noqa: F401 (fake_tmux_bin is an autouse fixture)
    fake_tmux_bin,
    init_git_repo,
    make_agent_usage,
    path_with_git,
    run_cli,
    tmux_calls,
    user_config,
    write_executable,
    write_quota_stub,
)
from test_coord_supervisor import STAY, Hosts
from test_quota_refresh import NOW, at, raw_snapshot, window
from test_zellij_backend import zellij  # noqa: F401 (in-memory backend for initial host selection)

WEEK = 5 * 86400


def limited(
    week: float | None = 20.0,
    five: float | None = None,
    *,
    cutoff: float = 95.0,
    five_cutoff: float = 95.0,
    reserve: float = 5.0,
    held_usd: float = 0.0,
    credit_usd: float = 500.0,
    week_resets_in: float | None = WEEK,
    **extra: object,
) -> dict[str, object]:
    """One host as `agr usage show --json` prints it, with agroute's own verdict on its host limit."""
    entry: dict[str, object] = {
        "enabled": True, "rate_limited": False, "cooldown_until": None, "tiers": {}, "probe": {},
        "updated_at": at(-60),
        "session_5h": window(five), "weekly_7d": window(week, reset_in=week_resets_in),
        "quota_limits": {
            "max_session_used_pct": five_cutoff, "max_weekly_used_pct": cutoff, "max_tier_used_pct": 100.0,
            "host_reserve_pct": reserve, "min_remaining_credit_usd": 0.0,
            "host_reserve_credit_usd": held_usd, "exclude_quota_groups": [],
        },
    }
    reason, calibration = None, {}
    for name, used, cut in (("session_5h", five, five_cutoff), ("weekly_7d", week, cutoff)):
        held = max(credit_usd * (100.0 - (cut - reserve)) / 100.0, held_usd)
        left = None if used is None else max(0.0, (100.0 - used) / 100.0 * credit_usd - held)
        calibration[name] = {
            "calibrated_credit_usd": credit_usd, "reserve_credit_usd": held,
            "used_pct": used, "remaining_credit_usd": left,
        }
        if used is not None and used >= cut - reserve:
            reason = reason or f"{name} used_pct ({used:.1f}%) >= effective limit ({cut - reserve:.1f}%)"
        elif left is not None and left <= 0.0:
            reason = reason or f"{name} credit_budget exhausted (0 USD remaining after {held:g} USD reserve)"
    entry["host_credit_calibration"] = {"shared": calibration}
    entry["eligible_as_host_native"] = reason is None
    entry["host_native_exclusion_reason"] = reason
    return {**entry, **extra}


class Cli:
    """A baton on Codex, in a repository whose stand-in `agr` shows what the test says."""

    def __init__(self, tmp_path: Path) -> None:
        self.repo = init_git_repo(tmp_path / "repo")
        self.snapshot = tmp_path / "snapshot.json"
        bin_dir = tmp_path / "bin"
        write_quota_stub(bin_dir, self.snapshot)
        for name in ("codex", "claude", "agy", "howhard"):
            write_executable(bin_dir / name, "")
        self.state_root = tmp_path / "state"
        self.env = {"PATH": path_with_git(bin_dir), "PORTULA_STATE_DIR": str(self.state_root)}

    def show(self, **agents: dict[str, object]) -> None:
        self.snapshot.write_text(json.dumps(raw_snapshot(**agents)), encoding="utf-8")

    def text(self, *argv: str, now: str = NOW) -> str:
        code, out, err = run_cli([*argv, "--now", now], cwd=self.repo, env=self.env)
        assert code == 0, err
        return out

    def json(self, *argv: str, now: str = NOW) -> dict[str, object]:
        return json.loads(self.text(*argv, "--json", now=now))

    def check(self, *, now: str = NOW) -> dict[str, object]:
        return self.json("handoff", "--check", now=now)


@pytest.fixture
def cli(tmp_path: Path) -> Cli:
    made = Cli(tmp_path)
    roots = load_config(start_dir=made.repo, state_dir=made.state_root).roots
    BatonStore(roots).start_baton(
        name="portfolio", host="codex", start_dir=made.repo, start_repository=roots.repository(), now=NOW
    )
    made.show()
    return made


FULL = {"agy": limited(99.0), "claude": limited(99.0, week_resets_in=86400)}


# ---------------------------------------------------------------------------
# Leaving the active host
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "used, cutoff, headroom, leaves",
    [
        (84.0, 95.0, 6.0, False),
        (84.0, 88.0, -1.0, True),  # host limit 83%, below portula's own 90%
        (92.0, 100.0, 3.0, False),  # host limit 95%, above it
        (94.9, 100.0, 0.1, False),
        (95.0, 100.0, 0.0, True),
    ],
)
def test_the_active_host_is_left_exactly_at_its_host_limit(
    cli: Cli, used: float, cutoff: float, headroom: float, leaves: bool
) -> None:
    cli.show(codex=limited(used, cutoff=cutoff), claude=limited(20.0), agy=limited(99.0))

    check = cli.check()

    assert check["decision"] == ("handoff_recommended" if leaves else "healthy")
    assert check["active_effective_headroom_pct"] == pytest.approx(headroom)
    assert check["recommended_target"] == ("claude" if leaves else None)
    assert check["rule"] == "agroute_host_limit"
    assert "rule: agroute's host limit" in cli.text("handoff", "--check")


def test_healthy_agroute_headroom_does_not_claim_the_percentage_rule_decided(cli: Cli) -> None:
    cli.show(codex=limited(92.0, cutoff=100.0), claude=limited(20.0), agy=limited(99.0))

    check = cli.check()
    text = cli.text("handoff", "--check")

    assert check["decision"] == "healthy" and check["active_effective_headroom_pct"] == pytest.approx(3.0)
    assert "rule: agroute's host limit" in text
    assert "effective headroom 3% > low_headroom_pct 10%" not in text

    cli.show(
        codex=make_agent_usage(session_used=None, weekly_used=89.0),
        claude=make_agent_usage(session_used=None, weekly_used=20.0),
        agy=make_agent_usage(session_used=None, weekly_used=99.0),
    )
    assert "effective headroom 11% > low_headroom_pct 10%" in cli.text("handoff", "--check")


def test_a_dollar_reserve_that_is_worth_more_than_the_percentage_sets_the_limit(cli: Cli) -> None:
    # 100 of 500 USD held back is 20%, more than the 10% of the cutoff and the reserve: limit 80%.
    cli.show(codex=limited(70.0, held_usd=100.0))
    check = cli.check()
    assert (check["decision"], check["active_effective_headroom_pct"]) == ("healthy", 10.0)
    assert check["hosts"]["codex"]["host_limit_pct"] == {"weekly_7d": 80.0}

    cli.show(codex=limited(80.0, held_usd=100.0), claude=limited(10.0), agy=limited(99.0))
    moved = cli.json("handoff", "--auto")
    assert (moved["handed_off"], moved["baton"]["host"]) == (True, "claude")
    assert "credit_budget exhausted" in moved["handoff"]["reason"]


def test_credit_reserved_for_running_routes_lowers_the_host_limit(cli: Cli) -> None:
    codex = limited(75.0, credit_usd=500.0)
    codex["host_credit_calibration"]["shared"]["weekly_7d"]["reserved_credit_usd"] = 50.0
    cli.show(codex=codex)

    check = cli.check()

    assert check["hosts"]["codex"]["host_limit_pct"] == {"weekly_7d": 80.0}
    assert check["active_effective_headroom_pct"] == 5.0


@pytest.mark.parametrize("five, week, headroom", [(None, 50.0, 40.0), (50.0, None, 30.0), (75.0, 50.0, 5.0)])
def test_only_reported_windows_count_each_against_its_own_limit(
    cli: Cli, five: float | None, week: float | None, headroom: float
) -> None:
    cli.show(codex=limited(week, five, five_cutoff=85.0))
    check = cli.check()
    assert (check["decision"], check["active_effective_headroom_pct"]) == ("healthy", headroom)


def test_antigravity_counts_the_bucket_that_agroute_can_still_use(cli: Cli) -> None:
    tiers = {
        "gemini-5h": window(10.0), "gemini-weekly": window(99.0), "3p-5h": window(0.0), "3p-weekly": window(60.0),
    }
    cli.show(
        codex=limited(95.0), claude=limited(99.0),
        # The top level shows the fuller bucket; agroute allows the host for the other one.
        agy=limited(99.0, 10.0, tiers=tiers, eligible_as_host_native=True, host_native_exclusion_reason=None,
                    host_credit_calibration={}),
    )
    check = cli.check()
    assert check["recommended_target"] == "agy"
    assert check["hosts"]["agy"]["effective_headroom_pct"] == 30.0


# ---------------------------------------------------------------------------
# Accepting a target
# ---------------------------------------------------------------------------


def test_a_target_is_accepted_just_under_its_host_limit_and_refused_at_it(cli: Cli) -> None:
    cli.show(codex=limited(95.0), claude=limited(90.0), agy=limited(89.9))
    check = cli.check()
    assert check["candidate_targets"] == ["agy"]
    assert check["hosts"]["agy"]["effective_headroom_pct"] == pytest.approx(0.1)
    assert "effective limit (90.0%)" in check["hosts"]["claude"]["reasons"][0]

    moved = cli.json("handoff", "--auto")
    assert (moved["handed_off"], moved["baton"]["host"]) == (True, "agy")


def test_force_never_moves_the_baton_to_a_host_past_its_limit(cli: Cli) -> None:
    cli.show(codex=limited(95.0), **FULL)
    result = cli.json("handoff", "--auto", "--force")
    assert (result["handed_off"], result["status"]) == (False, "no_eligible_target")


def test_a_target_whose_window_has_just_reset_is_accepted_without_a_figure(cli: Cli) -> None:
    cli.show(codex=limited(95.0), claude=limited(None), agy=limited(99.0))
    assert cli.check()["recommended_target"] == "claude"
    cli.show(codex=limited(95.0), claude=limited(None), agy=limited(80.0))
    assert cli.check()["candidate_targets"] == ["agy", "claude"], "a host with known room comes first"


@pytest.mark.usefixtures("zellij")
def test_the_first_host_of_a_new_baton_is_the_one_with_most_room_below_its_limit(cli: Cli) -> None:
    # Codex has the most quota left, but Claude the most below its host limit.
    cli.show(codex=limited(50.0, cutoff=60.0), claude=limited(60.0, cutoff=100.0), agy=limited(99.0))
    made = cli.json("coord", "--name", "other", "--no-attach")
    assert made["baton"]["host"] == "claude"
    assert made["quota_selection"]["effective_headroom_pct"] == 35.0
    assert made["quota_selection"]["rule"] == "agroute_host_limit"

    cli.show(codex=limited(95.0, week_resets_in=2 * 86400), **FULL)
    code, _, err = run_cli(["coord", "--name", "third", "--no-attach", "--now", NOW], cwd=cli.repo, env=cli.env)
    assert code != 0 and f"waiting for claude (resets {at(86400)})" in err


# ---------------------------------------------------------------------------
# Waiting
# ---------------------------------------------------------------------------


def test_without_a_target_the_check_and_auto_say_that_portula_waits(cli: Cli) -> None:
    cli.show(codex=limited(95.0), **FULL)

    check = cli.check()
    assert check["decision"] == "no_eligible_target" and check["handoff_requested"] is False
    assert check["waiting"]["next_reset_at"] == at(86400)
    assert [h["host"] for h in check["waiting"]["hosts"]] == ["claude", "agy"]
    result = cli.json("handoff", "--auto", "--prompt", "go on with the shop")
    assert (result["handed_off"], result["handoff_requested"]) == (False, True)
    assert (result["baton"]["generation"], result["baton"]["status"]) == (1, "pending_launch")
    for argv in (("handoff", "--check"), ("handoff", "--auto")):
        assert f"waiting for claude (resets {at(86400)})" in cli.text(*argv)
    assert cli.check()["handoff_requested"] is True

    # The baton's own window resets first: nothing is asked for any more.
    cli.show(codex=limited(1.0), **FULL)
    assert cli.json("handoff", "--auto")["status"] == "healthy"
    assert cli.check()["handoff_requested"] is False


def test_waiting_output_only_promises_automatic_handoff_when_the_pane_loop_runs(cli: Cli) -> None:
    cli.show(codex=limited(95.0), **FULL)

    output = cli.text("handoff", "--auto", "--prompt", "next step")

    assert "If the baton's pane loop is running" in output


def test_auto_replaces_a_waiting_prompt_when_a_target_opens_inside_cooldown(cli: Cli) -> None:
    cli.show(codex=limited(95.0), **FULL)
    cli.json("handoff", "--to", "codex", now=at(-600))
    old = cli.json("handoff", "--auto", "--prompt", "OLD")
    assert old["handoff_requested"] is True

    cli.show(codex=limited(95.0), claude=limited(0.0), agy=limited(99.0))
    new = cli.json("handoff", "--auto", "--prompt", "NEW")

    assert (new["handed_off"], new["status"], new["handoff_requested"]) == (
        False, "cooldown_active", True
    )
    (request,) = cli.state_root.glob("handoff-request-*.json")
    assert json.loads(request.read_text(encoding="utf-8"))["prompt"] == "NEW"


@pytest.fixture
def waiting_request_without_reset_time(cli: Cli) -> Path:
    cli.show(codex=limited(95.0, week_resets_in=None), **FULL)
    assert cli.json("handoff", "--auto", "--prompt", "continue")["handoff_requested"] is True
    (request,) = cli.state_root.glob("handoff-request-*.json")
    return request


def test_current_request_with_null_reset_stays_pending(cli: Cli, waiting_request_without_reset_time: Path) -> None:
    request = waiting_request_without_reset_time
    assert json.loads(request.read_text(encoding="utf-8"))["reset_at"] is None

    assert cli.check(now=at(2 * WEEK))["handoff_requested"] is True
    assert request.exists()


def test_legacy_request_without_reset_key_is_dropped(cli: Cli, waiting_request_without_reset_time: Path) -> None:
    request = waiting_request_without_reset_time
    payload = json.loads(request.read_text(encoding="utf-8"))
    del payload["reset_at"]
    request.write_text(json.dumps(payload), encoding="utf-8")

    assert cli.check()["handoff_requested"] is False
    assert not request.exists()


def test_an_unknown_reset_time_is_said_to_be_unknown(cli: Cli) -> None:
    cli.show(codex=limited(95.0), claude=limited(99.0, week_resets_in=None), agy=limited(99.0, enabled=False))
    waiting = cli.check()["waiting"]
    assert waiting["hosts"] == [{"host": "claude", "resets_at": None}] and waiting["next_reset_at"] is None
    assert "claude (reset time unknown)" in cli.text("handoff", "--check")


def test_a_model_tier_refusal_is_included_in_the_waiting_hosts(cli: Cli) -> None:
    claude = limited(20.0)
    claude["tiers"] = {
        "opus-5h": window(95.0, reset_in=3600),
        "opus-weekly": window(20.0, reset_in=WEEK),
    }
    claude["quota_limits"]["max_tier_used_pct"] = 90.0
    claude.update(
        eligible_as_host_native=False,
        host_native_exclusion_reason="opus tier used_pct (95.0%) >= effective limit (90.0%)",
    )
    cli.show(codex=limited(95.0), claude=claude, agy=limited(99.0))

    waiting = cli.check()["waiting"]

    assert waiting["hosts"][0] == {"host": "claude", "resets_at": at(3600)}


def test_a_restored_figure_cannot_refuse_a_host_agroute_allows(
    hosts: Hosts, agr: Agr, fake_tmux_bin: Path  # noqa: F811
) -> None:
    configure(grace=0)
    agr.show(
        raw_snapshot(codex=limited(95.0), claude=limited(95.0, week_resets_in=86400), agy=limited(99.0))
    )
    hosts.write("codex", "time.sleep(3.5)\nsys.exit(7)\n")
    hosts.write("claude", "note('claude.argv', sys.argv[1:])\n")
    pane = started(hosts)
    assert run_cli(
        ["handoff", "--auto", "--prompt", "NEW", "--now", NOW], cwd=hosts.repo, env=hosts.env
    )[0] == 0

    lost = limited(None, week_resets_in=86400)
    lost["weekly_7d"] = {**lost["weekly_7d"], "reset_at": at(86400)}
    lost.update(eligible_as_host_native=True, host_native_exclusion_reason=None)
    changed = show_later(agr, 2, raw_snapshot(codex=limited(95.0), claude=lost, agy=limited(99.0)))
    result, _ = run_loop(hosts, *pane)
    changed.join()

    assert ends(result) == [("codex", "supervisor-terminated"), ("claude", "self-exit")]
    assert handoffs(hosts)[1:] == [(2, "low-credit", "codex", "claude")]
    assert "NEW" in hosts.note("claude.argv")


def show_later(agr: Agr, count: int, payload: dict[str, object]) -> threading.Thread:  # noqa: F811
    """Change what `agr` shows once the pane has read it *count* times."""
    seen = agr.commands().count("show")

    def change() -> None:
        deadline = time.monotonic() + 20
        while agr.commands().count("show") < seen + count and time.monotonic() < deadline:
            time.sleep(0.05)
        time.sleep(0.6)  # the pane takes the result of that read at its next poll
        agr.show(payload)

    thread = threading.Thread(target=change)
    thread.start()
    return thread


def started(hosts: Hosts) -> list[str]:  # noqa: F811
    code, out, err = run_cli(["coord", "--host", "codex", "--no-attach", "--json"], cwd=hosts.repo, env=hosts.env)
    assert code == 0, err
    tmux = json.loads(out)["tmux"]
    return ["--tmux-socket", tmux["socket"], "--tmux-session", tmux["session"]]


def notes(bin_dir: Path) -> list[str]:
    return [c[-1].split(" · ")[-1].strip() for c in tmux_calls(bin_dir) if "status-left" in c]


def test_the_pane_waits_and_hands_off_as_requested_once_a_window_resets(
    hosts: Hosts, agr: Agr, fake_tmux_bin: Path  # noqa: F811
) -> None:
    configure(grace=0)
    agr.show(raw_snapshot(codex=limited(95.0), **FULL))
    hosts.write("codex", STAY)
    hosts.write("claude", "note('claude.argv', sys.argv[1:])\n")
    pane = started(hosts)
    prompt_file = hosts.repo / "handoff-prompt.txt"
    prompt_file.write_text("read ticket 41", encoding="utf-8")
    check_code, check_out, check_err = run_cli(
        ["handoff", "--check", "--json", "--now", NOW], cwd=hosts.repo, env=hosts.env
    )
    assert check_code == 0, check_err
    check = json.loads(check_out)
    assert (check["should_handoff"], check["handoff_requested"]) == (False, False)
    code, _, err = run_cli(
        ["handoff", "--auto", "--prompt-file", str(prompt_file), "--now", NOW],
        cwd=hosts.repo, env=hosts.env
    )
    assert code == 0, err
    requested_code, requested_out, requested_err = run_cli(
        ["handoff", "--check", "--json", "--now", NOW], cwd=hosts.repo, env=hosts.env
    )
    assert requested_code == 0, requested_err
    assert json.loads(requested_out)["handoff_requested"] is True
    assert handoffs(hosts) == [(1, "start", None, "codex")]
    changed = show_later(agr, 2, raw_snapshot(codex=limited(95.0), agy=limited(99.0), claude=limited(0.0)))

    result, log = run_loop(hosts, *pane)
    changed.join()

    assert ends(result) == [("codex", "supervisor-terminated"), ("claude", "self-exit")]
    assert result["attachments"][0]["stopped_for"] == "handoff"
    assert handoffs(hosts)[1:] == [(2, "low-credit", "codex", "claude")]
    assert "read ticket 41" in hosts.note("claude.argv")
    wait = f"codex at its host limit: waiting for claude (resets {at(86400)}) or agy (resets {at(WEEK)})"
    assert notes(fake_tmux_bin) == ["codex", wait, "claude"]
    assert len(log_lines(log, wait)) == 1


def test_a_queued_promptless_request_uses_the_current_outgoing_session(
    hosts: Hosts, agr: Agr, fake_tmux_bin: Path  # noqa: F811
) -> None:
    configure(grace=0)
    agr.show(raw_snapshot(codex=limited(95.0), **FULL))
    hosts.write("codex", STAY)
    hosts.write("claude", "note('claude.argv', sys.argv[1:])\n")
    pane = started(hosts)
    store_of(hosts).activate_baton(
        name="portfolio", expected_generation=1, session_id="codex-queued-current"
    )
    code, out, err = run_cli(
        ["handoff", "--auto", "--json", "--now", NOW], cwd=hosts.repo, env=hosts.env
    )
    assert code == 0, err
    assert json.loads(out)["handoff_requested"] is True
    assert handoffs(hosts) == [(1, "start", None, "codex")]
    changed = show_later(agr, 2, raw_snapshot(codex=limited(95.0), agy=limited(99.0), claude=limited(0.0)))

    result, _ = run_loop(hosts, *pane)
    changed.join()

    assert ends(result) == [("codex", "supervisor-terminated"), ("claude", "self-exit")]
    assert handoffs(hosts)[-1] == (2, "low-credit", "codex", "claude")
    prompt = hosts.note("claude.argv")[-1]
    assert json.dumps({"host": "codex", "session_id": "codex-queued-current"}) in prompt
    assert "read-only history access" in prompt


def test_a_host_at_its_limit_is_not_ended_unless_its_coordinator_asked(
    hosts: Hosts, agr: Agr, fake_tmux_bin: Path  # noqa: F811
) -> None:
    agr.show(raw_snapshot(codex=limited(95.0), agy=limited(99.0), claude=limited(0.0)))
    hosts.write("codex", "time.sleep(3.5)\nsys.exit(7)\n")
    result, _ = run_loop(hosts, *started(hosts))

    assert ends(result) == [("codex", "self-exit")] and handoffs(hosts) == [(1, "start", None, "codex")]
    assert notes(fake_tmux_bin) == ["codex", "codex at its host limit: claude can take over"]


def test_a_waiting_node_pauses_a_requested_handoff(hosts: Hosts, agr: Agr, fake_tmux_bin: Path) -> None:  # noqa: F811
    agr.show(raw_snapshot(codex=limited(95.0), **FULL))
    hosts.write("codex", "time.sleep(3.5)\nsys.exit(7)\n")
    pane = started(hosts)
    assert run_cli(["handoff", "--auto", "--now", NOW], cwd=hosts.repo, env=hosts.env)[0] == 0
    register(hosts, "billing", "--role", "project-coordinator", "--parent", "baton:portfolio", "--status", "waiting")
    agr.show(raw_snapshot(codex=limited(95.0), agy=limited(99.0), claude=limited(0.0)))

    result, _ = run_loop(hosts, *pane)

    assert ends(result) == [("codex", "self-exit")] and len(handoffs(hosts)) == 1
    assert notes(fake_tmux_bin)[-1] == "codex at its host limit: handoff paused, billing is waiting"


def test_an_exhausted_host_waits_and_fails_over_to_a_host_just_under_its_limit(
    hosts: Hosts, agr: Agr, fake_tmux_bin: Path  # noqa: F811
) -> None:
    agr.show(raw_snapshot(codex=limited(100.0), **FULL))
    hosts.write("codex", STAY)
    hosts.write("claude")
    # 89% used is far past portula's own 25% headroom, and under agroute's host limit of 90%.
    pane = started(hosts)
    changed = show_later(agr, 2, raw_snapshot(codex=limited(100.0), agy=limited(99.0), claude=limited(89.0)))
    result, _ = run_loop(hosts, *pane)
    changed.join()

    assert handoffs(hosts)[1:] == [(2, "quota-exhausted", "codex", "claude")]
    assert notes(fake_tmux_bin)[1].startswith(f"codex out of quota: waiting for claude (resets {at(86400)})")
    assert ends(result)[-1] == ("claude", "self-exit")


def test_a_damaged_request_does_not_keep_an_exhausted_host_from_failing_over(
    hosts: Hosts, agr: Agr  # noqa: F811
) -> None:
    agr.show(raw_snapshot(codex=limited(95.0), **FULL))
    hosts.write("codex", STAY)
    hosts.write("claude")
    pane = started(hosts)
    assert run_cli(["handoff", "--auto", "--now", NOW], cwd=hosts.repo, env=hosts.env)[0] == 0
    (request,) = store_of(hosts).roots.state_root.glob("handoff-request-*.json")
    request.write_text("{", encoding="utf-8")
    agr.show(raw_snapshot(codex=limited(100.0), agy=limited(99.0), claude=limited(0.0)))

    run_loop(hosts, *pane)

    assert handoffs(hosts)[1:] == [(2, "quota-exhausted", "codex", "claude")]


def test_a_requested_handoff_still_waits_for_the_cooldown(
    hosts: Hosts, agr: Agr, fake_tmux_bin: Path  # noqa: F811
) -> None:
    agr.show(raw_snapshot(codex=limited(95.0), **FULL))
    hosts.write("codex", "time.sleep(3.5)\nsys.exit(7)\n")
    pane = started(hosts)
    assert run_cli(["handoff", "--to", "codex", "--now", at(-600)], cwd=hosts.repo, env=hosts.env)[0] == 0
    assert run_cli(["handoff", "--auto", "--now", NOW], cwd=hosts.repo, env=hosts.env)[0] == 0
    agr.show(raw_snapshot(codex=limited(95.0), agy=limited(99.0), claude=limited(0.0)))

    run_loop(hosts, *pane)

    assert len(handoffs(hosts)) == 2
    assert notes(fake_tmux_bin)[-1] == f"codex at its host limit: handoff to claude not before {at(1200)}"


def test_a_host_agroute_allows_after_it_loses_its_figure_is_accepted(
    hosts: Hosts, agr: Agr  # noqa: F811
) -> None:
    lost = limited(99.0, week_resets_in=86400)
    lost["weekly_7d"] = {**lost["weekly_7d"], "used_pct": None}
    lost.update(eligible_as_host_native=True, host_native_exclusion_reason=None)
    agr.show(raw_snapshot(codex=limited(100.0), **FULL))
    hosts.write("codex", "time.sleep(6)\nsys.exit(7)\n")
    pane = started(hosts)
    changed = show_later(agr, 2, raw_snapshot(codex=limited(100.0), agy=limited(99.0), claude=lost))
    result, _ = run_loop(hosts, *pane)
    changed.join()

    assert ends(result) == [("codex", "supervisor-terminated"), ("claude", "self-exit")]
    assert handoffs(hosts)[1:] == [(2, "quota-exhausted", "codex", "claude")]


def test_a_waiting_request_expires_when_the_active_window_resets(
    hosts: Hosts, agr: Agr  # noqa: F811
) -> None:
    initial = limited(50.0, 95.0)
    initial["session_5h"] = window(95.0, reset_in=3600)
    agr.show(raw_snapshot(codex=initial, claude=limited(99.0), agy=limited(99.0)))
    hosts.write("codex", "time.sleep(3.5)\nsys.exit(7)\n")
    hosts.write("claude", "note('claude.argv', sys.argv[1:])\n")
    pane = started(hosts)
    assert run_cli(
        ["handoff", "--auto", "--prompt", "OLD", "--now", NOW], cwd=hosts.repo, env=hosts.env
    )[0] == 0

    agr.show(raw_snapshot(codex=limited(95.0, week_resets_in=86400), claude=limited(0.0), agy=limited(99.0)))
    code, out, err = run_cli(
        ["_coord-run", "--json", "--now", at(7200), *pane], cwd=hosts.repo, env=hosts.env
    )
    assert code == 0, err
    result = json.loads(out[out.index("{"):])

    assert ends(result) == [("codex", "self-exit")]
    assert len(handoffs(hosts)) == 1
    assert not hosts.has("claude.argv")


def test_an_exhausted_host_without_a_requested_prompt_uses_the_recovery_failover(
    hosts: Hosts, agr: Agr  # noqa: F811
) -> None:
    agr.show(raw_snapshot(codex=limited(95.0), **FULL))
    hosts.write("codex", STAY)
    hosts.write("claude", "note('claude.argv', sys.argv[1:])\n")
    pane = started(hosts)
    assert run_cli(["handoff", "--auto", "--now", NOW], cwd=hosts.repo, env=hosts.env)[0] == 0

    agr.show(raw_snapshot(codex=limited(100.0), claude=limited(0.0), agy=limited(99.0)))
    result, _ = run_loop(hosts, *pane)

    assert ends(result) == [("codex", "supervisor-terminated"), ("claude", "self-exit")]
    assert handoffs(hosts)[1:] == [(2, "quota-exhausted", "codex", "claude")]
    argv = hosts.note("claude.argv")
    assert any("quota" in arg.lower() for arg in argv)


# ---------------------------------------------------------------------------
# Limits at 100%, the fallback, and the old settings
# ---------------------------------------------------------------------------


def test_limits_at_100_percent_are_pointed_out_in_one_line(cli: Cli) -> None:
    cli.show(codex=limited(97.0, cutoff=100.0, reserve=0.0))
    assert cli.check()["decision"] == "healthy"
    (line,) = [ln for ln in cli.text("handoff", "--check").splitlines() if "100%" in ln and ln.startswith("note:")]
    assert "cannot leave before that quota is used up" in line and "weekly_7d" in line

    cli.show(codex=limited(50.0))
    assert "note:" not in cli.text("handoff", "--check")


def test_without_agroute_limits_the_percentages_decide_and_the_output_says_so(cli: Cli) -> None:
    def shown(used: float) -> dict[str, object]:
        return make_agent_usage(session_used=None, weekly_used=used)

    cli.show(codex=shown(89.0))
    assert cli.check()["decision"] == "healthy"
    cli.show(codex=shown(92.0), claude=shown(76.0), agy=shown(75.0))
    check = cli.check()
    assert (check["rule"], check["candidate_targets"]) == ("portula_percentages", ["agy"])
    assert "rule: portula's own percentages" in cli.text("handoff", "--check")
    cli.show(codex=shown(92.0), claude=shown(76.0), agy=shown(76.0))
    result = cli.json("handoff", "--auto")
    assert (result["status"], result["handoff_requested"]) == ("no_eligible_target", False)


def test_percentages_set_in_the_configuration_are_never_silently_ignored(cli: Cli) -> None:
    user_config().write_text("[coord]\nlow_headroom_pct = 30\n", encoding="utf-8")
    cli.show(codex=limited(80.0))
    assert cli.check()["decision"] == "healthy"
    text = cli.text("handoff", "--check")
    assert "low_headroom_pct not used" in text and "host_reserve_pct in agroute" in text

    cli.show(codex=make_agent_usage(weekly_used=80.0))
    assert cli.check()["decision"] == "handoff_recommended"
    assert "not used" not in cli.text("handoff", "--check")
