"""Trial verdicts are based on the observed behavior, not diagnostic wording."""

from __future__ import annotations

import pytest

from portfolio_trial_worker import audited


class RewordedRejection:
    seed = 20270101
    last_export_unchanged = True

    def tree(self) -> dict[str, object]:
        return {"nodes": []}

    def check(self, events: object = None) -> tuple[int, str, str]:
        return 1, "", "portula: dispatch is not allowed by the portfolio policy"

    def trace(self, code: int, out: str, err: str) -> str:
        return f"ownership check exit={code}; stderr={err}"


class AlternateNonzeroRejection(RewordedRejection):
    def check(self, events: object = None) -> tuple[int, str, str]:
        return 2, "", "portula: checker rejected the fixture with another nonzero status"


def test_correct_checker_rejection_with_reworded_diagnostic_counts_as_pass() -> None:
    trial = RewordedRejection()

    code, out, err = audited(
        trial, 1, error="portfolio may dispatch only a project coordinator"
    )

    assert (code, out, err) == (
        1,
        "",
        "portula: dispatch is not allowed by the portfolio policy",
    )


def test_checker_rejection_with_changed_export_fails_semantic_score() -> None:
    trial = RewordedRejection()
    trial.last_export_unchanged = False

    with pytest.raises(AssertionError, match="event export unchanged=False"):
        audited(trial, 1, error="portfolio may dispatch only a project coordinator")


def test_checker_rejection_uses_status_class_not_exact_nonzero_code() -> None:
    code, out, err = audited(AlternateNonzeroRejection(), 1)

    assert (code, out, err) == (
        2,
        "",
        "portula: checker rejected the fixture with another nonzero status",
    )
