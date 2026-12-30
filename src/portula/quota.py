"""Evaluate quota snapshots from required coord companion agroute or a configured command."""

from collections.abc import Mapping
import json
import math
import os
from pathlib import Path
import subprocess

from .config import CoordConfig
from .process import cmd_exe_would_alter, find_executable, is_batch_file
from .validation import (
    HOSTS,
    PortulaError,
    normalize_host,
    parse_iso_datetime,
    parse_iso_utc,
    utc_now,
)

USAGE_SNAPSHOT_FORMAT = "agroute-usage-snapshot-v1"
DEFAULT_QUOTA_CMD: tuple[str, ...] = ("agr", "usage", "show", "--json")


def _refuse_altered_arguments(argv: list[str]) -> list[str]:
    """Return *argv*, unless it is a Windows batch file with text that ``cmd.exe`` would act on.

    A batch file is allowed otherwise: the default arguments are fixed words, and no prompt, label,
    or other text from outside the user's own configuration is ever added to them.
    """
    if is_batch_file(argv[0]) and cmd_exe_would_alter(argv):
        raise PortulaError(
            f"quota: {argv[0]} is a batch file, which Windows runs through cmd.exe, and its path or "
            "arguments hold characters that cmd.exe acts on (& | < > ^ % ! \" or a control "
            "character); use a native .exe or remove those characters"
        )
    return argv


def resolve_quota_cmd(
    coord: CoordConfig,
    *,
    config_dir: Path | None = None,
    cwd: Path | None = None,
    env: Mapping[str, str] | None = None,
) -> list[str]:
    """Resolve the argv used to fetch a live usage snapshot, failing closed if unavailable."""
    env_map = os.environ if env is None else env
    path_str = env_map.get("PATH")

    if coord.quota_cmd is not None:
        if len(coord.quota_cmd) == 0:
            raise PortulaError(
                "quota: [coord].quota_cmd is disabled ([]); "
                "configure [coord].quota_cmd or pass --host / --to explicitly"
            )
        exe = coord.quota_cmd[0]
        if os.path.sep in exe or (os.path.altsep and os.path.altsep in exe):
            candidate = Path(exe).expanduser()
            if not candidate.is_absolute():
                base_dir = config_dir if config_dir is not None else cwd
                if base_dir is not None:
                    candidate = base_dir / candidate
            if not candidate.exists():
                raise PortulaError(f"quota: configured quota_cmd executable not found: {exe}")
            return _refuse_altered_arguments([str(candidate), *coord.quota_cmd[1:]])
        resolved = find_executable(exe, path=path_str)
        if resolved is None:
            raise PortulaError(
                f"quota: configured quota_cmd executable {exe!r} was not found on PATH"
            )
        return _refuse_altered_arguments([resolved, *coord.quota_cmd[1:]])

    agr_path = find_executable(DEFAULT_QUOTA_CMD[0], path=path_str)
    if agr_path is None:
        raise PortulaError(
            "quota: 'agr' was not found on PATH and [coord].quota_cmd is not configured; "
            "install agroute (for example via gardenia host setup), set [coord].quota_cmd, "
            "or use handoff --to explicitly"
        )
    return _refuse_altered_arguments([agr_path, *DEFAULT_QUOTA_CMD[1:]])


def _parse_window_used_pct(raw_window: object, *, field: str) -> float | None:
    if not isinstance(raw_window, dict):
        raise PortulaError(f"quota: {field} must be a JSON object")
    if "used_pct" not in raw_window:
        raise PortulaError(f"quota: {field}.used_pct is required")
    used = raw_window["used_pct"]
    if used is None:
        return None
    if isinstance(used, bool) or not isinstance(used, (int, float)) or not math.isfinite(used):
        raise PortulaError(f"quota: {field}.used_pct must be null or a finite number in [0, 100]")
    num = float(used)
    if num < 0.0 or num > 100.0:
        raise PortulaError(f"quota: {field}.used_pct out of range [0, 100]: {used!r}")
    return num


def parse_usage_snapshot(raw: object) -> dict[str, object]:
    """Strictly validate an ``agroute-usage-snapshot-v1`` payload."""
    if not isinstance(raw, dict):
        raise PortulaError("quota: usage snapshot must be a JSON object")
    fmt = raw.get("format")
    if fmt != USAGE_SNAPSHOT_FORMAT:
        raise PortulaError(
            f"quota: unexpected usage snapshot format {fmt!r} (expected {USAGE_SNAPSHOT_FORMAT!r})"
        )
    evaluated_at: str | None = None
    if raw.get("evaluated_at") is not None:
        evaluated_at = parse_iso_utc(raw["evaluated_at"], field="quota.evaluated_at")

    raw_agents = raw.get("agents")
    if not isinstance(raw_agents, dict):
        raise PortulaError("quota: snapshot 'agents' must be a JSON object")

    agents: dict[str, dict[str, object]] = {}
    for raw_name, entry in raw_agents.items():
        if not isinstance(raw_name, str):
            raise PortulaError("quota: snapshot agent keys must be strings")
        lower_name = raw_name.strip().lower()
        if lower_name not in HOSTS:
            continue
        if not isinstance(entry, dict):
            raise PortulaError(f"quota: agents.{lower_name} must be a JSON object")

        for bool_field in ("enabled", "rate_limited", "eligible_as_host_native"):
            if bool_field not in entry or type(entry[bool_field]) is not bool:
                raise PortulaError(
                    f"quota: agents.{lower_name}.{bool_field} must be a boolean"
                )

        cooldown_raw = entry.get("cooldown_until")
        cooldown_until: str | None = None
        if cooldown_raw is not None:
            cooldown_until = parse_iso_utc(
                cooldown_raw, field=f"quota.agents.{lower_name}.cooldown_until"
            )

        if "session_5h" not in entry:
            raise PortulaError(f"quota: agents.{lower_name}.session_5h is required")
        if "weekly_7d" not in entry:
            raise PortulaError(f"quota: agents.{lower_name}.weekly_7d is required")
        s5_used = _parse_window_used_pct(
            entry["session_5h"], field=f"agents.{lower_name}.session_5h"
        )
        w7_used = _parse_window_used_pct(
            entry["weekly_7d"], field=f"agents.{lower_name}.weekly_7d"
        )

        exclusion_reason = entry.get("host_native_exclusion_reason")
        if exclusion_reason is not None and not isinstance(exclusion_reason, str):
            raise PortulaError(
                f"quota: agents.{lower_name}.host_native_exclusion_reason must be a string or null"
            )

        headrooms: list[float] = []
        if s5_used is not None:
            headrooms.append(round(100.0 - s5_used, 6))
        if w7_used is not None:
            headrooms.append(round(100.0 - w7_used, 6))
        effective_headroom = min(headrooms) if headrooms else None

        agents[lower_name] = {
            "enabled": entry["enabled"],
            "rate_limited": entry["rate_limited"],
            "cooldown_until": cooldown_until,
            "eligible_as_host_native": entry["eligible_as_host_native"],
            "host_native_exclusion_reason": exclusion_reason,
            "session_5h_used_pct": s5_used,
            "weekly_7d_used_pct": w7_used,
            "effective_headroom_pct": effective_headroom,
        }

    return {
        "format": USAGE_SNAPSHOT_FORMAT,
        "evaluated_at": evaluated_at,
        "agents": agents,
    }


def fetch_usage_snapshot(
    coord: CoordConfig,
    *,
    config_dir: Path | None = None,
    cwd: Path | None = None,
    env: Mapping[str, str] | None = None,
    timeout: float = 30.0,
) -> dict[str, object]:
    """Execute the configured/auto-detected quota command and parse its snapshot."""
    argv = resolve_quota_cmd(coord, config_dir=config_dir, cwd=cwd, env=env)
    run_env = dict(os.environ if env is None else env)
    try:
        proc = subprocess.run(
            argv,
            cwd=cwd,
            env=run_env,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise PortulaError(f"quota: command {argv[0]!r} timed out after {timeout:g}s") from exc
    except OSError as exc:
        raise PortulaError(f"quota: failed to execute {argv[0]!r}: {exc}") from exc

    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout).strip() or f"exit {proc.returncode}"
        raise PortulaError(f"quota: command {argv[0]!r} failed (exit {proc.returncode}): {detail}")

    try:
        raw = json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        raise PortulaError(f"quota: invalid JSON from {argv[0]!r}: {exc}") from exc

    return parse_usage_snapshot(raw)


def _priority_rank(host: str, host_priority: tuple[str, ...]) -> int:
    if host in host_priority:
        return host_priority.index(host)
    return len(host_priority) + HOSTS.index(host)


def _hard_availability_reasons(info: Mapping[str, object], unstartable: str | None) -> list[str]:
    reasons: list[str] = [unstartable] if unstartable is not None else []
    if info["enabled"] is not True:
        reasons.append("host is disabled")
    if info["rate_limited"] is not False:
        reasons.append("host is rate-limited")
    if info["cooldown_until"] is not None:
        reasons.append(f"host is in cooldown until {info['cooldown_until']}")
    if info["eligible_as_host_native"] is not True:
        detail = info.get("host_native_exclusion_reason")
        reasons.append(str(detail) if detail else "eligible_as_host_native is false")
    return reasons


def evaluate_handoff(
    snapshot: Mapping[str, object],
    *,
    active_host: str,
    coord: CoordConfig,
    last_handoff_at: str | None = None,
    now: str | None = None,
    force: bool = False,
    unstartable: Mapping[str, str] | None = None,
) -> dict[str, object]:
    """Evaluate low-credit status, cooldown, and candidate target eligibility.

    *unstartable* maps each host that this machine cannot start to the reason; none is a target.
    """
    norm_active = normalize_host(active_host, field="active_host")
    now_iso = utc_now(now)
    now_dt = parse_iso_datetime(now_iso)

    agents = snapshot.get("agents")
    if not isinstance(agents, dict):
        raise PortulaError("quota: invalid parsed usage snapshot")
    if norm_active not in agents:
        raise PortulaError(f"quota: snapshot does not contain active host {norm_active!r}")

    active_info = agents[norm_active]
    active_headroom = active_info["effective_headroom_pct"]
    active_reasons: list[str] = []
    active_low_credit = False

    if active_info["eligible_as_host_native"] is False:
        active_low_credit = True
        detail = active_info.get("host_native_exclusion_reason")
        active_reasons.append(str(detail) if detail else "eligible_as_host_native is false")
    if active_headroom is not None and active_headroom <= coord.low_headroom_pct:
        active_low_credit = True
        active_reasons.append(
            f"effective headroom {active_headroom:g}% <= low_headroom_pct {coord.low_headroom_pct:g}%"
        )
    if not active_low_credit:
        if active_headroom is not None:
            active_reasons.append(
                f"effective headroom {active_headroom:g}% > low_headroom_pct {coord.low_headroom_pct:g}%"
            )
        else:
            active_reasons.append("eligible_as_host_native is true (no reported window percentages)")

    cooldown_remaining_seconds = 0.0
    cooldown_active = False
    if last_handoff_at is not None:
        last_dt = parse_iso_datetime(last_handoff_at, field="last_handoff_at")
        elapsed = (now_dt - last_dt).total_seconds()
        if elapsed < float(coord.cooldown_seconds):
            cooldown_active = True
            remaining = float(coord.cooldown_seconds) - elapsed
            cooldown_remaining_seconds = math.ceil(round(remaining, 9) * 1000.0) / 1000.0

    hosts_report: dict[str, dict[str, object]] = {}
    strict_candidates: list[tuple[float, int, str]] = []
    forced_candidates: list[tuple[int, float, int, str]] = []

    for host in HOSTS:
        if host not in agents:
            hosts_report[host] = {
                "present": False,
                "active": host == norm_active,
                "eligible_as_handoff_target": False,
                "effective_headroom_pct": None,
                "reasons": ["missing from usage snapshot"],
            }
            continue

        info = agents[host]
        headroom = info["effective_headroom_pct"]
        hard_reasons = _hard_availability_reasons(info, (unstartable or {}).get(host))
        reasons = list(hard_reasons)
        eligible_target = False

        if host == norm_active:
            reasons = list(active_reasons)
        else:
            meets_hysteresis = (
                headroom is not None and headroom >= coord.min_target_headroom_pct
            )
            if not meets_hysteresis:
                if headroom is None:
                    reasons.append("unknown headroom (no reported session_5h or weekly_7d usage)")
                else:
                    reasons.append(
                        f"effective headroom {headroom:g}% < min_target_headroom_pct "
                        f"{coord.min_target_headroom_pct:g}%"
                    )

            prio = _priority_rank(host, coord.host_priority)
            if not hard_reasons and meets_hysteresis:
                assert headroom is not None
                eligible_target = True
                strict_candidates.append((-headroom, prio, host))
                forced_candidates.append((0, -headroom, prio, host))
            elif force and not hard_reasons:
                eligible_target = True
                score_headroom = -headroom if headroom is not None else 1.0
                forced_candidates.append((1, score_headroom, prio, host))

        hosts_report[host] = {
            "present": True,
            "active": host == norm_active,
            "enabled": info["enabled"],
            "rate_limited": info["rate_limited"],
            "cooldown_until": info["cooldown_until"],
            "eligible_as_host_native": info["eligible_as_host_native"],
            "session_5h_used_pct": info["session_5h_used_pct"],
            "weekly_7d_used_pct": info["weekly_7d_used_pct"],
            "effective_headroom_pct": headroom,
            "eligible_as_handoff_target": eligible_target,
            "reasons": reasons,
        }

    if force:
        forced_candidates.sort()
        ranked_targets = [host for _, _, _, host in forced_candidates]
    else:
        strict_candidates.sort()
        ranked_targets = [host for _, _, host in strict_candidates]

    if not force and not active_low_credit:
        decision = "healthy"
        should_handoff = False
        recommended_target: str | None = None
    elif not force and cooldown_active:
        decision = "cooldown_active"
        should_handoff = False
        recommended_target = None
    elif not ranked_targets:
        decision = "no_eligible_target"
        should_handoff = False
        recommended_target = None
    else:
        decision = "handoff_recommended"
        should_handoff = True
        recommended_target = ranked_targets[0]

    return {
        "evaluated_at": now_iso,
        "snapshot_evaluated_at": snapshot.get("evaluated_at"),
        "active_host": norm_active,
        "active_low_credit": active_low_credit,
        "active_effective_headroom_pct": active_headroom,
        "active_reasons": active_reasons,
        "low_headroom_pct": coord.low_headroom_pct,
        "min_target_headroom_pct": coord.min_target_headroom_pct,
        "cooldown_seconds": coord.cooldown_seconds,
        "last_handoff_at": last_handoff_at,
        "cooldown_active": cooldown_active,
        "cooldown_remaining_seconds": cooldown_remaining_seconds,
        "force": force,
        "decision": decision,
        "should_handoff": should_handoff,
        "recommended_target": recommended_target,
        "candidate_targets": ranked_targets,
        "hosts": hosts_report,
    }


def select_initial_host(
    snapshot: Mapping[str, object],
    *,
    coord: CoordConfig,
    unstartable: Mapping[str, str] | None = None,
) -> tuple[str, dict[str, object]]:
    """Select the healthiest initial coordinator host, never one that *unstartable* gives a reason for."""
    agents = snapshot.get("agents")
    if not isinstance(agents, dict) or not agents:
        raise PortulaError("quota: usage snapshot contains no recognized hosts (agy, claude, codex)")

    ranked: list[tuple[int, float, int, str]] = []
    exclusions: dict[str, list[str]] = {}

    for host in HOSTS:
        if host not in agents:
            exclusions[host] = ["missing from usage snapshot"]
            continue
        info = agents[host]
        hard_reasons = _hard_availability_reasons(info, (unstartable or {}).get(host))
        if hard_reasons:
            exclusions[host] = hard_reasons
            continue
        headroom = info["effective_headroom_pct"]
        prio = _priority_rank(host, coord.host_priority)
        if headroom is not None and headroom >= coord.min_target_headroom_pct:
            tier = 0
            score = -headroom
        elif headroom is not None and headroom > coord.low_headroom_pct:
            tier = 1
            score = -headroom
        elif headroom is None:
            tier = 2
            score = 0.0
        else:
            tier = 3
            score = -headroom
        ranked.append((tier, score, prio, host))

    if not ranked:
        details = "; ".join(
            f"{host}: {', '.join(reasons)}" for host, reasons in sorted(exclusions.items())
        )
        raise PortulaError(
            f"coord: no healthy host available from quota snapshot ({details}); "
            "pass --host explicitly to override"
        )

    ranked.sort()
    chosen = ranked[0][3]
    summary = {
        "selected_host": chosen,
        "effective_headroom_pct": agents[chosen]["effective_headroom_pct"],
        "exclusions": exclusions,
    }
    return chosen, summary


__all__ = [
    "DEFAULT_QUOTA_CMD",
    "USAGE_SNAPSHOT_FORMAT",
    "evaluate_handoff",
    "fetch_usage_snapshot",
    "parse_usage_snapshot",
    "resolve_quota_cmd",
    "select_initial_host",
]
