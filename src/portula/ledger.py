"""Canonical causal ledger vocabulary, ``(S x S) \\ T`` conformance grading, and claim scoring."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import json
import math
import uuid

from .validation import FIBER_KINDS, PortulaError, has_control_chars, normalize_fiber_kind

EVENT_TYPES: tuple[str, ...] = (
    "genesis.backfill",
    "baton.start",
    "baton.activate",
    "baton.adopt_session",
    "baton.handoff",
    "baton.override",
    "baton.release",
    "fiber.fork",
    "fiber.reconcile",
    "fiber.status",
    "fiber.reparent",
    "fiber.retire",
)
EVENT_SOURCES: tuple[str, ...] = ("baton", "hook", "cli", "migration")
CONFORMANCE_VALUES: tuple[str, ...] = ("allowed", "violation")
RESIDUAL_KINDS: tuple[str, ...] = ("structure", "cost", "calibration")
ANOMALY_CODES: tuple[str, ...] = (
    "layer_skip_fork",
    "recursive_leaf_delegation",
    "inherited_env_leak",
    "terminal_resurrection",
    "out_of_band_reparent",
    "out_of_band_baton_override",
    "orphan_or_retired_parent",
    "pending_native_role",
    "missed_hook_lock_timeout",
)
EXPECTED_OUTCOMES: tuple[str, ...] = ("done", "failed", "released")
TERMINAL_ORG_STATUSES: frozenset[str] = frozenset({"done", "failed", "released"})

ROLE_TIERS: Mapping[str, int] = {
    "portfolio-coordinator": 0,
    "project-coordinator": 1,
    "epic-coordinator": 2,
    "leaf-worker": 3,
    "reviewer": 3,
}
# Allowed parent -> child layer transitions in T:
# 0 -> 1, 1 -> 2, 1 -> 3, 2 -> 3.
ALLOWED_LAYER_EDGES: frozenset[tuple[int, int]] = frozenset({(0, 1), (1, 2), (1, 3), (2, 3)})


@dataclass(frozen=True)
class GradeResult:
    """Write-time conformance classification for a single ``ledger_events`` entry."""

    conformance: str
    residual_kind: str | None = None
    anomaly_code: str | None = None


def role_tier(role: str | None, *, fiber_kind: str = "delegated") -> int | None:
    """Return the 4-layer hierarchy tier (0..3) for *role* / *fiber_kind*, or ``None``."""
    if fiber_kind == "probe":
        return 3
    if role is not None and role in ROLE_TIERS:
        return ROLE_TIERS[role]
    return None


def format_fiber_id(counter: int, entropy_hex8: str | None = None) -> str:
    """Format a monotonic, globally fresh ``fib-<counter>-<hex8>`` identifier."""
    if isinstance(counter, bool) or not isinstance(counter, int) or counter < 1:
        raise PortulaError(f"fiber_id: counter must be an integer >= 1 (got {counter!r})")
    suffix = uuid.uuid4().hex[:8] if entropy_hex8 is None else entropy_hex8
    if not isinstance(suffix, str) or len(suffix) != 8:
        raise PortulaError(f"fiber_id: entropy suffix must be 8 hex chars (got {suffix!r})")
    return f"fib-{counter}-{suffix.lower()}"


def compute_policy_config_sha256(
    *,
    portula_version: str,
    host_priority: Sequence[str],
    low_headroom_pct: float,
    min_target_headroom_pct: float,
    cooldown_seconds: float,
) -> str:
    """Compute a deterministic SHA-256 hex digest for a ``policy_epochs`` snapshot."""
    canonical = json.dumps(
        {
            "portula_version": portula_version,
            "host_priority": list(host_priority),
            "low_headroom_pct": float(low_headroom_pct),
            "min_target_headroom_pct": float(min_target_headroom_pct),
            "cooldown_seconds": float(cooldown_seconds),
        },
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()


def _parse_utc_instant(value: object) -> datetime | None:
    if not isinstance(value, str) or not value.strip() or has_control_chars(value):
        return None
    text = value.strip()
    iso_text = text[:-1] + "+00:00" if text.endswith(("Z", "z")) else text
    try:
        parsed = datetime.fromisoformat(iso_text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def compute_step_wall_seconds(prev_recorded_at: str | None, now_recorded_at: str) -> float | None:
    """Return non-negative elapsed wall seconds from a fiber's previous event, or ``None``."""
    if prev_recorded_at is None:
        return None
    prev_dt = _parse_utc_instant(prev_recorded_at)
    now_dt = _parse_utc_instant(now_recorded_at)
    if prev_dt is None or now_dt is None:
        return None
    return max(0.0, (now_dt - prev_dt).total_seconds())


def compute_fiber_durations(events: Sequence[Mapping[str, object]]) -> tuple[float, float]:
    """Compute ``(actual_active_seconds, actual_total_seconds)`` from ordered fiber events."""
    active_seconds = 0.0
    total_seconds = 0.0
    prev_status: str | None = None
    for idx, raw_event in enumerate(events):
        event = raw_event if isinstance(raw_event, dict) else {k: raw_event[k] for k in raw_event.keys()}
        raw_step = event.get("step_wall_seconds")
        step = float(raw_step) if isinstance(raw_step, (int, float)) and not isinstance(raw_step, bool) else 0.0
        step = max(0.0, step)
        if idx > 0:
            total_seconds += step
            effective_from = event.get("from_status") if event.get("from_status") is not None else prev_status
            if effective_from == "active":
                active_seconds += step
        if event.get("to_status") is not None:
            prev_status = str(event["to_status"])
    return active_seconds, total_seconds


def grade_transition(
    *,
    event_type: str,
    fiber_kind: str,
    source: str,
    from_status: str | None = None,
    to_status: str | None = None,
    from_role: str | None = None,
    to_role: str | None = None,
    from_parent_node_id: str | None = None,
    to_parent_node_id: str | None = None,
    parent_exists: bool = True,
    parent_status: str | None = None,
    parent_role: str | None = None,
    parent_fiber_kind: str | None = None,
    trigger: str = "",
    inherited_env_leak: bool = False,
    pending_native_role: bool = False,
    hook_lock_timeout: bool = False,
) -> GradeResult:
    """Classify a state transition against ``(S x S) \\ T`` into conformance and anomaly code."""
    norm_kind = normalize_fiber_kind(fiber_kind, allowed=FIBER_KINDS)

    if hook_lock_timeout:
        return GradeResult("violation", "structure", "missed_hook_lock_timeout")

    if event_type == "genesis.backfill":
        return GradeResult("allowed")

    if inherited_env_leak:
        return GradeResult("violation", "structure", "inherited_env_leak")

    if event_type == "baton.override" or trigger == "attach-override":
        return GradeResult("violation", "structure", "out_of_band_baton_override")

    if (
        from_status in TERMINAL_ORG_STATUSES
        and to_status is not None
        and to_status not in TERMINAL_ORG_STATUSES
        and event_type != "baton.start"
    ):
        return GradeResult("violation", "structure", "terminal_resurrection")

    checks_parent = event_type in ("fiber.fork", "fiber.reparent", "baton.start") or (
        event_type == "fiber.reconcile" and to_parent_node_id != from_parent_node_id
    )
    if checks_parent and to_parent_node_id is not None:
        if not parent_exists or parent_status in TERMINAL_ORG_STATUSES:
            return GradeResult("violation", "structure", "orphan_or_retired_parent")
        if norm_kind != "baton" and (
            parent_role in ("leaf-worker", "reviewer") or parent_fiber_kind == "probe"
        ):
            return GradeResult("violation", "structure", "recursive_leaf_delegation")
        if norm_kind != "baton":
            parent_tier = role_tier(parent_role, fiber_kind=parent_fiber_kind or "delegated")
            child_tier = role_tier(to_role, fiber_kind=norm_kind)
            if (
                parent_tier is not None
                and child_tier is not None
                and (parent_tier, child_tier) not in ALLOWED_LAYER_EDGES
            ):
                return GradeResult("violation", "structure", "layer_skip_fork")

    if (
        event_type == "fiber.reparent"
        and source == "cli"
        and from_parent_node_id is not None
        and to_parent_node_id != from_parent_node_id
    ):
        return GradeResult("violation", "structure", "out_of_band_reparent")

    if pending_native_role:
        return GradeResult("violation", "structure", "pending_native_role")

    return GradeResult("allowed")


def normalize_expected_outcome(value: object, *, field: str = "expected_outcome") -> str:
    """Validate a ``ledger_claims.expected_outcome`` value."""
    if not isinstance(value, str):
        raise PortulaError(f"{field}: expected a string outcome")
    normalized = value.strip().lower()
    if normalized not in EXPECTED_OUTCOMES:
        choices = ", ".join(EXPECTED_OUTCOMES)
        raise PortulaError(f"{field}: invalid expected outcome {value!r} (expected one of: {choices})")
    return normalized


def normalize_p_success(value: object, *, field: str = "p_success") -> float:
    """Validate a probability in ``[0.0, 1.0]``."""
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise PortulaError(f"{field}: expected a finite probability in [0.0, 1.0]")
    prob = float(value)
    if prob < 0.0 or prob > 1.0:
        raise PortulaError(f"{field}: probability must be in [0.0, 1.0] (got {value!r})")
    return prob


def normalize_predicted_seconds(value: object, *, field: str) -> float:
    """Validate a non-negative predicted duration in seconds."""
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise PortulaError(f"{field}: expected a finite non-negative number of seconds")
    secs = float(value)
    if secs < 0.0:
        raise PortulaError(f"{field}: seconds must be >= 0.0 (got {value!r})")
    return secs


def score_claim_outcome(
    *,
    p_success: float,
    actual_status: str,
    actual_active_seconds: float | None = None,
    actual_total_seconds: float | None = None,
) -> dict[str, object]:
    """Compute mechanical calibration scoring fields when a fiber retires."""
    prob = normalize_p_success(p_success)
    actual_success = 1 if actual_status == "done" else 0
    residual = float(actual_success) - prob
    calibration_error = abs(residual)
    flip = 1 if (prob >= 0.5) != bool(actual_success) else 0
    return {
        "actual_status": actual_status,
        "actual_success": actual_success,
        "calibration_error": calibration_error,
        "residual": residual,
        "flip": flip,
        "actual_active_seconds": actual_active_seconds,
        "actual_total_seconds": actual_total_seconds,
    }


__all__ = [
    "ALLOWED_LAYER_EDGES",
    "ANOMALY_CODES",
    "CONFORMANCE_VALUES",
    "EVENT_SOURCES",
    "EVENT_TYPES",
    "EXPECTED_OUTCOMES",
    "GradeResult",
    "RESIDUAL_KINDS",
    "ROLE_TIERS",
    "TERMINAL_ORG_STATUSES",
    "compute_fiber_durations",
    "compute_policy_config_sha256",
    "compute_step_wall_seconds",
    "format_fiber_id",
    "grade_transition",
    "normalize_expected_outcome",
    "normalize_p_success",
    "normalize_predicted_seconds",
    "role_tier",
    "score_claim_outcome",
]
