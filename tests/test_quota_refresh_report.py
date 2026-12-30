"""The tables of docs/quota-exhaustion.md are what the implementation does."""

import inspect
from pathlib import Path
import re

import pytest

from portula import quota
from portula.config import CoordConfig
from test_quota_refresh import (  # noqa: F401 (agr is a fixture)
    FakeAgr,
    agent,
    agr,
    at,
    evaluate,
    raw_snapshot,
    refresh,
    window,
)

REPORT = Path(__file__).resolve().parents[1] / "docs" / "quota-exhaustion.md"


def table(header: str) -> list[list[str]]:
    """The rows below the table header that starts with *header*, without code marks."""
    lines = iter(REPORT.read_text(encoding="utf-8").splitlines())
    next(line for line in lines if line.startswith(f"| {header} |"))
    next(lines)
    rows = []
    for line in lines:
        if not line.startswith("|"):
            break
        rows.append([cell.strip().replace("`", "") for cell in line.strip("|").split("|")])
    return rows


def percent(text: str) -> float | None:
    return None if text == "unknown" else float(text)


def seconds(text: str) -> int:
    return int(re.search(r"\d+", text).group())


@pytest.mark.parametrize("row", table("5h used"), ids=" ".join)
def test_exhaustion_decisions(row: list[str]) -> None:
    five, week, limited, reset, exhausted, reasons = row
    entry = agent(percent(five), percent(week), rate_limited=limited == "yes")
    if reset.startswith("reset "):
        entry["session_5h"] = window(percent(five), reset_in=-seconds(reset))

    result = evaluate(claude=entry)

    assert result["exhausted"] is (exhausted == "yes")
    assert (", ".join(reason["code"] for reason in result["reasons"]) or "—") == reasons


@pytest.mark.parametrize("row", table("`agy`"), ids=" ".join)
def test_eligible_targets(row: list[str]) -> None:
    agy, codex, minimum, targets = row

    def host(cell: str) -> dict[str, object]:
        if cell == "unknown":
            return agent(None, None)
        return agent(*(percent(value.strip()) for value in cell.split("/")))

    result = evaluate(
        coord=CoordConfig(min_target_headroom_pct=float(minimum)),
        claude=agent(100.0),
        agy=host(agy),
        codex=host(codex),
    )

    assert result["exhausted"] is True
    assert (", ".join(result["eligible_targets"]) or "none") == targets


@pytest.mark.parametrize("row", table("Evidence"), ids=" ".join)
def test_probe_decisions(agr: FakeAgr, row: list[str]) -> None:  # noqa: F811
    evidence, measured, last_probe, probe = row
    if evidence == "none":
        entry = agent(None, None)
    elif "reset" in evidence:
        entry = agent(session_5h=window(100.0, age=seconds(measured), reset_in=-60))
    else:
        entry = agent(40.0, 30.0, age=seconds(measured))
    agr.show(raw_snapshot(claude=entry))

    refresh(agr, last_probe_at=None if last_probe == "never" else at(-seconds(last_probe)))

    assert ("probe" in agr.commands()) is (probe == "yes")


@pytest.mark.parametrize("row", table("Staleness bound"), ids=" ".join)
def test_probes_in_an_hour_of_polling(agr: FakeAgr, row: list[str]) -> None:  # noqa: F811
    bound, limited, unlimited = seconds(row[0]), int(row[1]), int(row[2])
    # The other hosts report afresh, so only the silent one asks for a probe.
    last_probe_at = None
    polls = range(0, 3600, 60)
    for moment in polls:
        healthy = agent(session_5h=window(20.0, age=-moment), weekly_7d=window(20.0, age=-moment))
        agr.show(raw_snapshot(agy=healthy, codex=healthy, claude=agent(None, None)))
        result = refresh(agr, CoordConfig(quota_stale_after_seconds=bound), now=at(moment),
                         last_probe_at=last_probe_at)
        last_probe_at = result["refresh"]["attempted_at"] or last_probe_at
        assert result["refresh"]["triggers"], "without the limit, this poll would probe"

    assert agr.commands().count("probe") == limited
    assert len(polls) == unlimited


def test_the_stated_time_limits() -> None:
    read = inspect.signature(quota.refresh_usage_snapshot).parameters["snapshot_timeout"].default
    coord = CoordConfig()
    total = read + coord.quota_probe_timeout_seconds + 2 * quota._PROBE_END_GRACE_SECONDS + read
    detected = coord.quota_stale_after_seconds + 60 + total
    text = REPORT.read_text(encoding="utf-8")

    assert f"at most {total:g} seconds" in text
    assert f"in by {detected:g} s" in text
    assert coord.quota_stale_after_seconds == 600
