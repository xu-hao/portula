"""The live quota refresh and hard-exhaustion evaluation that a supervisor calls."""

from contextlib import suppress
from datetime import datetime, timedelta, timezone
import io
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import time

import pytest

from coordinator_pane import write_windows_executable
from portula import quota
from portula.cli import main as cli_main
from portula.config import CoordConfig, load_config
from portula.process import is_pid_alive
from portula.quota import evaluate_hard_exhaustion, parse_usage_snapshot, refresh_usage_snapshot
from portula.validation import PortulaError

NOW = "2026-12-15T10:00:00Z"
HOSTS = ("agy", "claude", "codex")


def at(seconds: float) -> str:
    """The time *seconds* after NOW (negative: before it)."""
    moment = datetime(2026, 12, 15, 10, tzinfo=timezone.utc) + timedelta(seconds=seconds)
    return moment.isoformat().replace("+00:00", "Z")


def window(used: float | None, *, age: float = 60, reset_in: float | None = 3600) -> dict[str, object]:
    """One window as ``agr usage show`` prints it; an unknown window has no times."""
    if used is None:
        return {"used_pct": None, "reset_at": None}
    return {
        "used_pct": used,
        "reset_at": None if reset_in is None else at(reset_in),
        "observed_at": at(-age),
        "measured_at": at(-age),
    }


# What `agr usage show` (0.20.0) prints for a window whose reset has passed, and for one never
# reported: no percentage and no times.
BLANK: dict[str, object] = {"used_pct": None, "reset_at": None}


def reported_empty(age: float = 60) -> dict[str, object]:
    """A window that the provider said it has no figure for."""
    return {**BLANK, "status": "reported", "observed_at": at(-age)}


def dropped(entry: dict[str, object]) -> dict[str, object]:
    """What `agr usage show` prints for an old window after a failed probe: the times stay."""
    return {**entry, "used_pct": None}


def agent(
    five: float | None = 20.0, week: float | None = 20.0, *, age: float = 60, **extra: object
) -> dict[str, object]:
    entry: dict[str, object] = {
        "enabled": True,
        "rate_limited": False,
        "cooldown_until": None,
        "eligible_as_host_native": True,
        "host_native_exclusion_reason": None,
        "session_5h": window(five, age=age),
        "weekly_7d": window(week, age=age),
        "updated_at": at(-age),
        "probe": {},
    }
    entry.update(extra)
    return entry


def raw_snapshot(*, at_time: str = NOW, **agents: dict[str, object]) -> dict[str, object]:
    """A snapshot with three healthy hosts, except those given."""
    return {
        "format": "agroute-usage-snapshot-v1",
        "evaluated_at": at_time,
        "agents": {host: agents.get(host, agent()) for host in HOSTS},
    }


# ---------------------------------------------------------------------------
# Live refresh, with a fake `agr` as the only program on PATH
# ---------------------------------------------------------------------------

FAKE_AGR = """
import json, os, signal, subprocess, sys, time
from datetime import datetime
from pathlib import Path


def as_agr_shows(text):
    # agroute does not print a window whose reset has passed: it prints an empty one.
    try:
        data = json.loads(text)
        now = datetime.fromisoformat(data["evaluated_at"])
        for entry in data["agents"].values():
            for name in ("session_5h", "weekly_7d"):
                reset_at = entry[name].get("reset_at")
                if reset_at and datetime.fromisoformat(reset_at) <= now:
                    entry[name] = {"used_pct": None, "reset_at": None}
    except (ValueError, KeyError, TypeError, AttributeError):
        return text
    return json.dumps(data)


here = Path(__file__).parent
args = sys.argv[1:]
with open(here / "calls.jsonl", "a", encoding="utf-8") as fh:
    session = hasattr(os, "getsid") and os.getsid(0) == os.getpid()
    fh.write(json.dumps({"argv": args, "cwd": os.getcwd(), "session": session}) + "\\n")
mode = (here / "mode").read_text() if (here / "mode").exists() else "ok"
if args == ["usage", "show", "--json"]:
    after = here / "show_after_probe.json"
    if (here / "probed").exists() and mode == "broken-after-probe":
        print("not json")
    else:
        shown = after if (here / "probed").exists() and after.exists() else here / "show.json"
        sys.stdout.write(as_agr_shows(shown.read_text()))
    sys.exit(0)
assert args == ["usage", "probe", "--json"], args
assert sys.stdin.read() == ""
(here / "probed").touch()  # a probe can record part of its results before it fails
if mode == "fail":
    print("usage probe: provider 'claude' failed: boom", file=sys.stderr)
    sys.exit(2)
if mode in ("hang", "stubborn"):
    if mode == "stubborn":
        signal.signal(signal.SIGTERM, signal.SIG_IGN)  # a child inherits an ignored signal
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"])
    (here / "pids").write_text(f"{os.getpid()} {child.pid}")
    time.sleep(120)
print(json.dumps({"probed": {}, "warnings": []}))
"""


class FakeAgr:
    def __init__(self, folder: Path) -> None:
        self.folder = folder
        folder.mkdir()
        path = folder / "agr"
        path.write_text(f"#!{sys.executable}\n{FAKE_AGR}", encoding="utf-8")
        if sys.platform == "win32":
            write_windows_executable(path)
        else:
            path.chmod(0o755)
        self.show(raw_snapshot())

    def show(self, payload: object, *, after_probe: object = None) -> None:
        for leftover in ("probed", "show_after_probe.json"):
            (self.folder / leftover).unlink(missing_ok=True)
        (self.folder / "show.json").write_text(json.dumps(payload), encoding="utf-8")
        if after_probe is not None:
            (self.folder / "show_after_probe.json").write_text(json.dumps(after_probe), encoding="utf-8")

    def mode(self, value: str) -> None:
        (self.folder / "mode").write_text(value, encoding="utf-8")

    def env(self) -> dict[str, str]:
        return {**os.environ, "PATH": str(self.folder)}

    def calls(self) -> list[dict[str, object]]:
        log = self.folder / "calls.jsonl"
        if not log.exists():
            return []
        return [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]

    def commands(self) -> list[str]:
        return [str(call["argv"][1]) for call in self.calls()]

    def pids(self) -> list[int]:
        path = self.folder / "pids"
        return [int(pid) for pid in path.read_text().split()] if path.exists() else []


@pytest.fixture
def agr(tmp_path: Path):
    fake = FakeAgr(tmp_path / "bin")
    try:
        yield fake
    finally:
        for pid in fake.pids():
            with suppress(ProcessLookupError):
                os.kill(pid, signal.SIGKILL)


def refresh(agr: FakeAgr, coord: CoordConfig | None = None, **kwargs: object) -> dict[str, object]:
    kwargs.setdefault("env", agr.env())
    kwargs.setdefault("cwd", agr.folder)
    kwargs.setdefault("now", NOW)
    return refresh_usage_snapshot(coord or CoordConfig(), **kwargs)


def test_fresh_evidence_is_not_probed(agr: FakeAgr) -> None:
    result = refresh(agr)

    assert agr.commands() == ["show"]
    assert result["refresh"] == {
        "outcome": "fresh",
        "reason": None,
        "detail": None,
        "triggers": [],
        "attempted_at": None,
    }
    assert result["snapshot"] == parse_usage_snapshot(raw_snapshot())


def test_stale_evidence_is_probed_and_the_snapshot_is_read_again(agr: FakeAgr, tmp_path: Path) -> None:
    start = tmp_path / "start"
    start.mkdir()
    agr.show(
        raw_snapshot(claude=agent(40.0, 30.0, age=601)),
        after_probe=raw_snapshot(claude=agent(100.0, 31.0, age=0)),
    )

    result = refresh(agr, cwd=start)

    assert agr.commands() == ["show", "probe", "show"]
    assert [call["cwd"] for call in agr.calls()] == [str(start.resolve())] * 3
    if sys.platform != "win32":
        assert agr.calls()[1]["session"] is True  # away from the coordinator's terminal
    assert result["refresh"] == {
        "outcome": "refreshed",
        "reason": None,
        "detail": None,
        "triggers": [
            {"host": "claude", "reason": "stale", "window": "session_5h"},
            {"host": "claude", "reason": "stale", "window": "weekly_7d"},
        ],
        "attempted_at": NOW,
    }
    assert result["snapshot"]["agents"]["claude"]["session_5h_used_pct"] == 100.0


@pytest.mark.parametrize(
    "bound, age, probed", [(600, 600, False), (600, 601, True), (60, 61, True), (3600, 601, False)]
)
def test_the_staleness_bound_is_configurable_and_strict(
    agr: FakeAgr, bound: int, age: int, probed: bool
) -> None:
    agr.show(raw_snapshot(codex=agent(age=age)))

    refresh(agr, CoordConfig(quota_stale_after_seconds=bound))

    assert ("probe" in agr.commands()) is probed


@pytest.mark.parametrize(
    "entry, trigger",
    [
        (agent(None, None), ("missing", None)),
        (
            agent(session_5h={"used_pct": 10.0, "reset_at": None}, weekly_7d=window(20.0), updated_at=None),
            ("missing", "session_5h"),
        ),
        (agent(session_5h=window(100.0, reset_in=-1)), ("missing", "session_5h")),
        (agent(session_5h=window(100.0, reset_in=0)), ("missing", "session_5h")),
        (agent(session_5h=BLANK), ("missing", "session_5h")),
        (agent(weekly_7d=dropped(window(100.0))), ("missing", "weekly_7d")),
        (agent(None, None, rate_limited=True, age=601), ("stale", None)),
    ],
    ids=[
        "no-usage",
        "no-time",
        "reset-passed",
        "reset-now",
        "blank-window",
        "dropped-figure",
        "stale-refusal",
    ],
)
def test_each_kind_of_outdated_evidence_is_probed(
    agr: FakeAgr, entry: dict[str, object], trigger: tuple[str, str | None]
) -> None:
    trigger_entry = [trigger]
    agr.show(raw_snapshot(agy=entry))

    result = refresh(agr)

    assert agr.commands() == ["show", "probe", "show"]
    assert result["refresh"]["triggers"] == [
        {"host": "agy", "reason": reason, "window": name} for reason, name in trigger_entry
    ]


@pytest.mark.parametrize(
    "entry",
    [
        agent(session_5h=reported_empty()),
        agent(None, None, enabled=False),
        agent(age=9000, enabled=False),
        agent(None, None, rate_limited=True),
    ],
    ids=["reported-empty-window", "disabled-without-usage", "disabled-stale", "fresh-refusal"],
)
def test_evidence_that_a_probe_cannot_improve_is_left_alone(
    agr: FakeAgr, entry: dict[str, object]
) -> None:
    agr.show(raw_snapshot(claude=entry))

    assert refresh(agr)["refresh"]["outcome"] == "fresh"
    assert agr.commands() == ["show"]


def test_a_failed_probe_falls_back_to_the_snapshot_and_says_why(agr: FakeAgr) -> None:
    agr.mode("fail")
    agr.show(raw_snapshot(claude=agent(age=900)), after_probe=raw_snapshot(codex=agent(70.0, age=0)))

    result = refresh(agr)

    assert agr.commands() == ["show", "probe", "show"]
    assert result["refresh"]["outcome"] == "skipped"
    assert result["refresh"]["reason"] == "probe_failed"
    assert "exit 2" in result["refresh"]["detail"] and "boom" in result["refresh"]["detail"]
    assert result["refresh"]["attempted_at"] == NOW
    # The hosts that the failed probe did reach are not thrown away.
    assert result["snapshot"]["agents"]["codex"]["session_5h_used_pct"] == 70.0


def test_a_snapshot_that_cannot_be_reread_leaves_the_one_read_before(agr: FakeAgr) -> None:
    agr.mode("broken-after-probe")
    agr.show(raw_snapshot(claude=agent(40.0, age=900)))

    result = refresh(agr)

    assert result["refresh"]["outcome"] == "skipped"
    assert result["refresh"]["reason"] == "snapshot_reread_failed"
    assert result["snapshot"]["agents"]["claude"]["session_5h_used_pct"] == 40.0


@pytest.mark.parametrize("mode", ["hang", "stubborn"])
@pytest.mark.skipif(sys.platform == "win32", reason="tests POSIX process-group cleanup and SIGTERM inheritance")
def test_a_hanging_probe_and_what_it_started_are_ended_at_the_timeout(agr: FakeAgr, mode: str) -> None:
    agr.mode(mode)
    agr.show(raw_snapshot(claude=agent(age=900)))

    started = time.monotonic()
    result = refresh(agr, CoordConfig(quota_probe_timeout_seconds=3))

    assert time.monotonic() - started < 30
    assert result["refresh"]["reason"] == "probe_timeout"
    assert result["snapshot"]["agents"]["claude"]["session_5h_used_pct"] == 20.0
    pids = agr.pids()
    assert len(pids) == 2
    deadline = time.monotonic() + 5
    while any(is_pid_alive(pid) for pid in pids) and time.monotonic() < deadline:
        time.sleep(0.05)
    assert [pid for pid in pids if is_pid_alive(pid)] == []


def test_a_probe_that_cannot_start_falls_back(agr: FakeAgr, monkeypatch: pytest.MonkeyPatch) -> None:
    agr.show(raw_snapshot(claude=agent(age=900)))
    real_popen = subprocess.Popen

    def popen(argv: list[str], *args: object, **kwargs: object):
        if list(argv)[1:] == ["usage", "probe", "--json"]:
            raise OSError("exec format error")
        return real_popen(argv, *args, **kwargs)

    monkeypatch.setattr(subprocess, "Popen", popen)

    result = refresh(agr)

    assert result["refresh"]["reason"] == "probe_failed"
    assert "exec format error" in result["refresh"]["detail"]
    assert result["snapshot"] is not None


def test_the_probe_runs_the_program_that_the_shared_lookup_finds(
    agr: FakeAgr, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # On Windows that lookup never searches the current folder; the probe must not search by itself.
    found = str(agr.folder / ("agr.exe" if sys.platform == "win32" else "agr"))
    monkeypatch.setattr(quota, "find_executable", lambda command, **_: found)
    agr.show(raw_snapshot(claude=agent(age=900)))

    result = refresh(agr, env={**agr.env(), "PATH": str(tmp_path / "nothing")})

    assert result["refresh"]["outcome"] == "refreshed", result["refresh"]["detail"]
    assert agr.commands() == ["show", "probe", "show"]


def test_a_custom_quota_cmd_is_never_probed(agr: FakeAgr, tmp_path: Path) -> None:
    custom = tmp_path / "custom-quota"
    payload = json.dumps(raw_snapshot(claude=agent(age=900)))
    custom.write_text(f"#!{sys.executable}\nprint({payload!r})\n", encoding="utf-8")
    if sys.platform == "win32":
        custom = write_windows_executable(custom)
    else:
        custom.chmod(0o755)

    result = refresh(agr, CoordConfig(quota_cmd=(str(custom),)))

    assert agr.calls() == []
    assert result["refresh"]["outcome"] == "skipped"
    assert result["refresh"]["reason"] == "custom_quota_cmd"
    assert result["refresh"]["attempted_at"] is None
    assert {trigger["host"] for trigger in result["refresh"]["triggers"]} == {"claude"}
    assert result["snapshot"]["agents"]["claude"]["session_5h_used_pct"] == 20.0


@pytest.mark.parametrize(
    "coord, reason, detail",
    [
        (CoordConfig(), "agr_not_found", "'agr' was not found on PATH"),
        (CoordConfig(quota_cmd=()), "quota_disabled", "quota_cmd is disabled"),
    ],
)
def test_without_a_snapshot_source_it_reports_instead_of_raising(
    tmp_path: Path, coord: CoordConfig, reason: str, detail: str
) -> None:
    result = refresh_usage_snapshot(coord, env={**os.environ, "PATH": str(tmp_path)}, now=NOW)

    assert result["snapshot"] is None
    assert result["refresh"]["outcome"] == "skipped"
    assert result["refresh"]["reason"] == reason
    assert detail in result["refresh"]["detail"]


@pytest.mark.parametrize(
    "first, later, reason, detail",
    [
        (None, r"C:\Native\agr.exe", "agr_not_found", "'agr' was not found on PATH"),
        (r"C:\R&D\agr.cmd", None, "agr_refused", "cmd.exe"),
        (None, None, "agr_not_found", "'agr' was not found on PATH"),
        (r"C:\R&D\agr.cmd", r"C:\R&D\agr.cmd", "agr_refused", "cmd.exe"),
    ],
    ids=["missing-then-native", "refused-then-missing", "still-missing", "still-refused"],
)
def test_an_unavailable_source_keeps_the_first_lookup_failure(
    monkeypatch: pytest.MonkeyPatch,
    first: str | None,
    later: str | None,
    reason: str,
    detail: str,
) -> None:
    lookups: list[tuple[str, str | None]] = []

    def find(command: str, *, path: str | None) -> str | None:
        lookups.append((command, path))
        return first if len(lookups) == 1 else later

    monkeypatch.setattr(quota, "find_executable", find)
    monkeypatch.setattr(quota, "is_batch_file", lambda path: path.lower().endswith(".cmd"))
    monkeypatch.setattr(
        subprocess, "Popen", lambda *_args, **_kwargs: pytest.fail("unavailable agr was launched")
    )

    result = refresh_usage_snapshot(CoordConfig(), env={"PATH": "injected-path"}, now=NOW)

    assert result["snapshot"] is None
    assert result["refresh"] == {
        "outcome": "skipped",
        "reason": reason,
        "detail": result["refresh"]["detail"],
        "triggers": [],
        "attempted_at": None,
    }
    assert detail in result["refresh"]["detail"]
    assert lookups == [("agr", "injected-path")]


def test_a_snapshot_command_that_fails_is_still_an_error(agr: FakeAgr) -> None:
    (agr.folder / "show.json").write_text("not json", encoding="utf-8")

    with pytest.raises(PortulaError, match="invalid JSON"):
        refresh(agr)


@pytest.mark.skipif(sys.platform == "win32", reason="redirects stdin to a POSIX pseudo-terminal with openpty")
def test_the_snapshot_command_never_gets_the_terminal_of_its_caller(agr: FakeAgr, tmp_path: Path) -> None:
    """A supervisor runs it while a host owns the keyboard of the pane, where a read would stop it."""
    seen = tmp_path / "stdin"
    command = tmp_path / "quota"
    command.write_text(
        f"#!{sys.executable}\nimport json, os\nfrom pathlib import Path\n"
        f"Path({str(seen)!r}).write_text(json.dumps([os.isatty(0), os.read(0, 1).decode()]))\n"
        f"print(Path({str(agr.folder / 'show.json')!r}).read_text())\n",
        encoding="utf-8",
    )
    command.chmod(0o755)
    master, slave = os.openpty()
    saved = os.dup(0)
    os.dup2(slave, 0)
    try:
        result = refresh(agr, CoordConfig(quota_cmd=(str(command),)), snapshot_timeout=5)
    finally:
        os.dup2(saved, 0)
        for fd in (saved, master, slave):
            os.close(fd)

    assert json.loads(seen.read_text(encoding="utf-8")) == [False, ""]
    assert result["snapshot"]["agents"]["agy"]["session_5h_used_pct"] == 20.0


@pytest.mark.parametrize(
    "recorded, remembered, probed",
    [
        (None, None, True),
        (-10, None, False),
        (None, -10, False),
        (-599, None, False),
        (-600, None, True),
        (-9000, -10, False),
        (60, None, True),
    ],
)
def test_a_probe_is_not_repeated_within_the_staleness_bound(
    agr: FakeAgr, recorded: int | None, remembered: int | None, probed: bool
) -> None:
    probe = {} if recorded is None else {"attempted_at": at(recorded)}
    agr.show(raw_snapshot(codex=agent(None, None, probe=probe)))

    result = refresh(agr, last_probe_at=None if remembered is None else at(remembered))

    assert ("probe" in agr.commands()) is probed
    if not probed:
        assert result["refresh"]["outcome"] == "skipped"
        assert result["refresh"]["reason"] == "recently_attempted"
        assert result["refresh"]["attempted_at"] is None


@pytest.mark.parametrize("attempt, probed", [(-10, False), (-599, False), (-600, True)])
def test_a_blank_window_waits_for_the_probe_back_off(agr: FakeAgr, attempt: int, probed: bool) -> None:
    agr.show(raw_snapshot(claude=agent(session_5h=BLANK, probe={"attempted_at": at(attempt)})))

    result = refresh(agr)

    assert ("probe" in agr.commands()) is probed
    assert result["refresh"]["reason"] == (None if probed else "recently_attempted")


@pytest.mark.parametrize(
    "attempt, remembered, probed",
    [(-120, True, True), (-30, True, False), (-120, False, False)],
    ids=["attempt-before-reset", "attempt-after-reset", "reset-time-unknown"],
)
def test_a_reset_dated_by_the_previous_snapshot_is_probed_after_an_earlier_attempt(
    agr: FakeAgr, attempt: int, remembered: bool, probed: bool
) -> None:
    full = window(100.0, reset_in=-60)
    previous = parse_usage_snapshot(raw_snapshot(claude=agent(session_5h=full), at_time=at(-300)))
    agr.show(raw_snapshot(claude=agent(session_5h=full, probe={"attempted_at": at(attempt)})))

    result = refresh(agr, previous=previous if remembered else None)

    assert ("probe" in agr.commands()) is probed
    assert result["refresh"]["triggers"] == [
        {"host": "claude", "reason": "window_reset" if remembered else "missing", "window": "session_5h"}
    ]


def test_a_full_window_is_probed_at_the_first_call_after_it_resets(agr: FakeAgr) -> None:
    full = agent(session_5h=window(100.0, reset_in=120), probe={"attempted_at": at(0)})
    agr.show(raw_snapshot(claude=full))
    before = refresh(agr)
    assert before["refresh"]["outcome"] == "fresh"

    later = agent(session_5h=window(100.0, reset_in=120), age=-100, probe={"attempted_at": at(0)})
    later["weekly_7d"] = window(20.0, age=-100)
    agr.show(raw_snapshot(claude=later, agy=agent(age=-100), codex=agent(age=-100), at_time=at(130)))
    after = refresh(agr, now=at(130), previous=before["snapshot"])

    assert after["refresh"]["triggers"] == [
        {"host": "claude", "reason": "window_reset", "window": "session_5h"}
    ]
    assert after["refresh"]["outcome"] == "refreshed"


@pytest.mark.parametrize("mode", ["fail", "ok"], ids=["probe-fails", "probe-exits-zero"])
def test_a_figure_that_a_probe_drops_does_not_erase_an_exhaustion(agr: FakeAgr, mode: str) -> None:
    # A probe of every host exits 0 even when one host's check failed and its figures were dropped.
    full = window(100.0, age=2000)
    agr.mode(mode)
    agr.show(
        raw_snapshot(claude=agent(weekly_7d=full)),
        after_probe=raw_snapshot(claude=agent(weekly_7d=dropped(full))),
    )

    first = refresh(agr)

    assert agr.commands() == ["show", "probe", "show"]
    assert first["snapshot"]["agents"]["claude"]["weekly_7d_used_pct"] == 100.0
    assert first["snapshot"]["agents"]["claude"]["effective_headroom_pct"] == 0.0

    # agr goes on printing no percentage, so the next call needs the snapshot of this one.
    agr.show(raw_snapshot(claude=agent(weekly_7d=dropped(full), probe={"attempted_at": NOW})))
    second = refresh(agr, previous=first["snapshot"])
    for result in (first, second):
        verdict = evaluate_hard_exhaustion(
            result["snapshot"], active_host="claude", coord=CoordConfig(), now=NOW
        )
        assert [reason["code"] for reason in verdict["reasons"]] == ["weekly_7d_exhausted"]

    forgotten = refresh(agr)
    assert forgotten["snapshot"]["agents"]["claude"]["weekly_7d_used_pct"] is None


@pytest.mark.parametrize(
    "shown",
    [
        dropped(window(100.0, reset_in=7200)),
        BLANK,
        reported_empty(),
        dropped(window(100.0, reset_in=-1)),
    ],
    ids=["another-reset-time", "blank", "reported-empty", "reset-passed"],
)
def test_an_earlier_figure_is_not_carried_to_another_window(
    agr: FakeAgr, shown: dict[str, object]
) -> None:
    previous = parse_usage_snapshot(raw_snapshot(claude=agent(weekly_7d=window(100.0))))
    agr.show(raw_snapshot(claude=agent(weekly_7d=shown)))

    result = refresh(agr, previous=previous)

    assert result["snapshot"]["agents"]["claude"]["weekly_7d_used_pct"] is None


def lifted(entry: dict[str, object]) -> dict[str, object]:
    """What `agr usage show` prints when a refused window is later reported allowed, no figure."""
    return {
        "used_pct": None,
        "reset_at": entry["reset_at"],
        "status": "allowed",
        "observed_at": at(-30),
    }


def test_a_lifted_refusal_does_not_get_its_old_figure_back(agr: FakeAgr) -> None:
    full = {**window(100.0), "status": "rejected"}
    previous = parse_usage_snapshot(raw_snapshot(claude=agent(weekly_7d=full)))
    agr.show(raw_snapshot(claude=agent(weekly_7d=lifted(full))))

    result = refresh(agr, previous=previous)

    assert result["snapshot"]["agents"]["claude"]["weekly_7d_used_pct"] is None
    verdict = evaluate_hard_exhaustion(
        result["snapshot"], active_host="claude", coord=CoordConfig(), now=NOW
    )
    assert verdict["exhausted"] is False


def test_a_refusal_that_the_probe_finds_lifted_is_not_restored(agr: FakeAgr) -> None:
    full = {**window(100.0, age=2000), "status": "rejected"}
    agr.show(
        raw_snapshot(claude=agent(weekly_7d=full)),
        after_probe=raw_snapshot(claude=agent(weekly_7d=lifted(full))),
    )

    result = refresh(agr)

    assert agr.commands() == ["show", "probe", "show"]
    assert result["snapshot"]["agents"]["claude"]["weekly_7d_used_pct"] is None


@pytest.mark.parametrize("status", ["rejected", "reported"])
def test_a_dropped_figure_is_still_restored_unless_the_window_is_allowed(
    agr: FakeAgr, status: str
) -> None:
    full = {**window(100.0), "status": status}
    previous = parse_usage_snapshot(raw_snapshot(claude=agent(weekly_7d=full)))
    agr.show(raw_snapshot(claude=agent(weekly_7d=dropped(full))))

    result = refresh(agr, previous=previous)

    assert result["snapshot"]["agents"]["claude"]["weekly_7d_used_pct"] == 100.0


def test_a_previous_value_that_is_not_a_snapshot_is_an_error(agr: FakeAgr) -> None:
    with pytest.raises(PortulaError, match="previous"):
        refresh(agr, previous={"snapshot": None})


def test_a_custom_quota_cmd_may_still_print_a_passed_reset(agr: FakeAgr, tmp_path: Path) -> None:
    custom = tmp_path / "custom-quota"
    payload = json.dumps(raw_snapshot(claude=agent(session_5h=window(100.0, reset_in=-1))))
    custom.write_text(f"#!{sys.executable}\nprint({payload!r})\n", encoding="utf-8")
    if sys.platform == "win32":
        custom = write_windows_executable(custom)
    else:
        custom.chmod(0o755)

    result = refresh(agr, CoordConfig(quota_cmd=(str(custom),)))

    assert result["refresh"]["triggers"] == [
        {"host": "claude", "reason": "window_reset", "window": "session_5h"}
    ]
    verdict = evaluate_hard_exhaustion(
        result["snapshot"], active_host="claude", coord=CoordConfig(), now=NOW
    )
    assert verdict["exhausted"] is False


def test_an_unreadable_last_probe_time_is_an_error_even_when_nothing_is_outdated(agr: FakeAgr) -> None:
    with pytest.raises(PortulaError, match="last_probe_at"):
        refresh(agr, last_probe_at="yesterday")


def test_a_host_that_was_not_just_probed_still_gets_its_probe(agr: FakeAgr) -> None:
    agr.show(
        raw_snapshot(
            agy=agent(None, None, probe={"attempted_at": at(-10)}), claude=agent(age=900)
        )
    )

    refresh(agr)

    assert agr.commands() == ["show", "probe", "show"]


# ---------------------------------------------------------------------------
# Hard exhaustion
# ---------------------------------------------------------------------------


def evaluate(active: str = "claude", coord: CoordConfig | None = None, **agents: dict[str, object]):
    snapshot = parse_usage_snapshot(raw_snapshot(**agents))
    return evaluate_hard_exhaustion(snapshot, active_host=active, coord=coord or CoordConfig(), now=NOW)


@pytest.mark.parametrize(
    "entry, codes",
    [
        (agent(100.0, 20.0), ["session_5h_exhausted"]),
        (agent(20.0, 100.0), ["weekly_7d_exhausted"]),
        (agent(100.0, None), ["session_5h_exhausted"]),
        (agent(rate_limited=True), ["rate_limited"]),
        (agent(None, None, rate_limited=True), ["rate_limited"]),
        (
            agent(100.0, 100.0, rate_limited=True),
            ["session_5h_exhausted", "weekly_7d_exhausted", "rate_limited"],
        ),
        (agent(session_5h={"used_pct": 100, "reset_at": None}), ["session_5h_exhausted"]),
        (agent(session_5h=window(100.0, reset_in=1)), ["session_5h_exhausted"]),
    ],
)
def test_each_exhaustion_trigger(entry: dict[str, object], codes: list[str]) -> None:
    result = evaluate(claude=entry)

    assert result["exhausted"] is True
    assert [reason["code"] for reason in result["reasons"]] == codes
    assert result["eligible_targets"] == ["agy", "codex"]
    assert result["recommended_target"] == "agy"


def test_reasons_carry_the_window_or_cooldown_behind_them() -> None:
    result = evaluate(claude=agent(100.0, 20.0, rate_limited=True, cooldown_until=at(120)))

    assert result["reasons"] == [
        {"code": "session_5h_exhausted", "window": "session_5h", "used_pct": 100.0, "reset_at": at(3600)},
        {"code": "rate_limited", "cooldown_until": at(120)},
    ]
    assert result["active_host"] == "claude"
    assert result["evaluated_at"] == NOW


@pytest.mark.parametrize(
    "entry",
    [
        agent(None, None),
        agent(99.0, 99.0),
        agent(99.999, 20.0),
        agent(session_5h=window(100.0, reset_in=0)),
        agent(weekly_7d=window(100.0, reset_in=-3600)),
        agent(95.0, 95.0, eligible_as_host_native=False),
        agent(enabled=False),
        agent(cooldown_until=at(120)),
    ],
    ids=[
        "unknown",
        "one-percent-left",
        "nearly-none-left",
        "reset-now",
        "reset-passed",
        "low-credit-only",
        "disabled",
        "cooldown-only",
    ],
)
def test_the_active_host_is_not_exhausted(entry: dict[str, object]) -> None:
    result = evaluate(claude=entry)

    assert result["exhausted"] is False
    assert result["reasons"] == []
    assert result["recommended_target"] is None
    assert result["eligible_targets"] == ["agy", "codex"]


def test_an_active_host_missing_from_the_snapshot_is_unknown_not_exhausted() -> None:
    raw = raw_snapshot()
    del raw["agents"]["claude"]

    result = evaluate_hard_exhaustion(
        parse_usage_snapshot(raw), active_host="claude", coord=CoordConfig(), now=NOW
    )

    assert result["exhausted"] is False
    assert result["hosts"]["claude"]["present"] is False
    assert result["recommended_target"] is None


def test_exhausted_without_an_eligible_target_recommends_none() -> None:
    result = evaluate(
        claude=agent(100.0),
        agy=agent(80.0),
        codex=agent(rate_limited=True),
    )

    assert result["exhausted"] is True
    assert result["eligible_targets"] == []
    assert result["recommended_target"] is None


@pytest.mark.parametrize(
    "entry, why",
    [
        (agent(enabled=False), "disabled"),
        (agent(rate_limited=True), "rate-limited"),
        (agent(cooldown_until=at(120)), "cooldown"),
        (agent(eligible_as_host_native=False), "eligible_as_host_native"),
        (agent(76.0, 20.0), "min_target_headroom_pct"),
        (agent(20.0, 76.0), "min_target_headroom_pct"),
        (agent(None, None), "unknown headroom"),
        (agent(session_5h=window(20.0, reset_in=-1), weekly_7d=window(None)), "unknown headroom"),
    ],
)
def test_a_target_must_be_available_with_enough_known_headroom(
    entry: dict[str, object], why: str
) -> None:
    result = evaluate(claude=agent(100.0), codex=entry)

    assert result["eligible_targets"] == ["agy"]
    assert result["hosts"]["codex"]["eligible_as_failover_target"] is False
    assert why in " ".join(result["hosts"]["codex"]["reasons"])


def test_targets_are_ordered_by_host_priority_not_by_headroom() -> None:
    coord = CoordConfig(host_priority=("codex", "agy", "claude"))

    result = evaluate(coord=coord, claude=agent(100.0), agy=agent(0.0, 0.0), codex=agent(75.0, 75.0))

    assert result["eligible_targets"] == ["codex", "agy"]
    assert result["recommended_target"] == "codex"
    assert result["hosts"]["codex"]["effective_headroom_pct"] == 25.0


def test_an_expired_window_does_not_count_against_a_target() -> None:
    entry = agent(session_5h=window(100.0, reset_in=-1), weekly_7d=window(30.0))

    result = evaluate(claude=agent(100.0), codex=entry)

    assert result["eligible_targets"] == ["agy", "codex"]
    assert result["hosts"]["codex"]["effective_headroom_pct"] == 70.0


def test_an_exhausted_target_is_refused_even_with_no_headroom_requirement() -> None:
    coord = CoordConfig(min_target_headroom_pct=0.0)

    result = evaluate(coord=coord, claude=agent(100.0), codex=agent(20.0, 100.0), agy=agent(99.0))

    assert result["eligible_targets"] == ["agy"]


def test_unreadable_times_are_unknown_times_not_errors() -> None:
    """A snapshot that `handoff` accepted before these times were read is still accepted."""
    bad = {"used_pct": 100.0, "reset_at": "tomorrow", "observed_at": 7, "measured_at": "soon"}
    parsed = parse_usage_snapshot(raw_snapshot(claude=agent(session_5h=bad, updated_at=[], probe="x")))

    entry = parsed["agents"]["claude"]
    assert entry["session_5h_reset_at"] is None
    assert entry["session_5h_observed_at"] is None
    assert entry["probe_attempted_at"] is None


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------


def config_show(cwd: Path, *flags: str) -> str:
    out, err = io.StringIO(), io.StringIO()
    code = cli_main(["config", "show", *flags], cwd=cwd, stdin=io.StringIO(), stdout=out, stderr=err)
    assert code == 0, err.getvalue()
    return out.getvalue()


def user_config(text: str) -> None:
    path = Path(os.environ["XDG_CONFIG_HOME"]) / "portula" / "portula.toml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def test_refresh_settings_have_defaults_and_overrides(tmp_path: Path) -> None:
    coord = json.loads(config_show(tmp_path, "--json"))["coord"]
    assert coord["quota_stale_after_seconds"] == 600
    assert coord["quota_probe_timeout_seconds"] == 60

    user_config("[coord]\nquota_stale_after_seconds = 90\nquota_probe_timeout_seconds = 2.5\n")

    coord = json.loads(config_show(tmp_path, "--json"))["coord"]
    assert coord["quota_stale_after_seconds"] == 90
    assert coord["quota_probe_timeout_seconds"] == 2.5
    text = config_show(tmp_path)
    assert "quota_stale_after_seconds = 90" in text
    assert "quota_probe_timeout_seconds = 2.5" in text


@pytest.mark.parametrize("key", ["quota_stale_after_seconds", "quota_probe_timeout_seconds"])
@pytest.mark.parametrize("value", ["0", "-1", "true", '"60"', "inf", "nan", "86401"])
def test_unsafe_refresh_settings_fail_closed(tmp_path: Path, key: str, value: str) -> None:
    path = tmp_path / "bad.toml"
    path.write_text(f"[coord]\n{key} = {value}\n", encoding="utf-8")

    with pytest.raises(PortulaError, match=f"coord.{key}"):
        load_config(start_dir=tmp_path, config_path=path)
