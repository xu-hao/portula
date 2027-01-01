"""Refresh and evaluate quota snapshots from agroute or a configured command."""

from collections.abc import Iterator, Mapping
from contextlib import ExitStack, contextmanager, suppress
from datetime import datetime
import json
import math
import ntpath
import os
from pathlib import Path, PureWindowsPath
import shutil
import signal
import subprocess
import tempfile
import uuid

from . import win32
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
DEFAULT_PROBE_CMD: tuple[str, ...] = ("agr", "usage", "probe", "--json")
_WINDOWS: tuple[str, ...] = ("session_5h", "weekly_7d")
_PROBE_END_GRACE_SECONDS = 2.0
# Which rule decided about a host: agroute's own host limit, or, where the snapshot does not
# report agroute's limits, the two percentages of portula.toml.
RULE_HOST_LIMIT = "agroute_host_limit"
RULE_PERCENTAGES = "portula_percentages"
# The quota buckets of Antigravity; a model uses one of them, and any usable one makes a host.
_AGY_BUCKETS: tuple[str, ...] = ("gemini", "3p")


class _AgrNotFound(PortulaError):
    """The default agr executable was absent when its command was resolved."""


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
        raise _AgrNotFound(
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


def _optional_utc(value: object) -> str | None:
    """Normalize a time that only dates evidence; an unreadable one is an unknown one."""
    try:
        return parse_iso_utc(value)
    except (PortulaError, OverflowError):
        return None


def _finite(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        return None
    return float(value)


def _parse_quota_limits(raw: object, *, field: str) -> dict[str, float] | None:
    """Return agroute's percentage limits, or ``None`` when the snapshot does not report them."""
    needed = ("max_session_used_pct", "max_weekly_used_pct", "host_reserve_pct")
    if not isinstance(raw, dict) or any(raw.get(key) is None for key in needed):
        return None
    limits: dict[str, float] = {}
    for key in (*needed, "max_tier_used_pct"):
        number = _finite(raw.get(key, 100.0))
        if number is None or not 0.0 <= number <= 100.0:
            raise PortulaError(f"quota: {field}.{key} must be a finite number in [0, 100]")
        limits[key] = number
    return limits


def _host_limit_pct(
    limits: Mapping[str, float], calibration: object, *, group: str, window: str
) -> float:
    """The used percentage at which agroute stops allowing the host, for one window of one pool.

    It is the cutoff minus the host reserve, or less where agroute reports that the credit it
    holds back (its dollar reserve, and credit reserved for running routes) is worth more.
    """
    cutoff = limits["max_session_used_pct" if window == "session_5h" else "max_weekly_used_pct"]
    limit = max(0.0, cutoff - limits["host_reserve_pct"])
    if group != "shared":
        limit = min(limit, limits["max_tier_used_pct"])
    pool = calibration.get(group) if isinstance(calibration, dict) else None
    credit = pool.get(window) if isinstance(pool, dict) else None
    if isinstance(credit, dict):
        total = _finite(credit.get("calibrated_credit_usd"))
        held = (_finite(credit.get("reserve_credit_usd")) or 0.0) + (
            _finite(credit.get("reserved_credit_usd")) or 0.0
        )
        if total is not None and total > 0.0:
            limit = min(limit, max(0.0, 100.0 - held / total * 100.0))
    return round(limit, 4)


def _host_pools(
    host: str, entry: Mapping[str, object], limits: Mapping[str, float]
) -> dict[str, dict[str, dict[str, object]]]:
    """The windows that count for *host*, by quota pool, each with its host limit.

    A host has one shared pool, except Antigravity when agroute reports its buckets: there
    the top-level windows are only a summary, and one usable bucket is enough.
    """
    tiers = entry.get("tiers")
    tiers = tiers if isinstance(tiers, dict) else {}
    sources: dict[str, dict[str, object]] = {"shared": {window: entry[window] for window in _WINDOWS}}
    if host == "agy" and all(f"{b}-5h" in tiers or f"{b}-weekly" in tiers for b in _AGY_BUCKETS):
        sources = {
            bucket: {"session_5h": tiers.get(f"{bucket}-5h"), "weekly_7d": tiers.get(f"{bucket}-weekly")}
            for bucket in _AGY_BUCKETS
        }
        quota_limits, models = entry["quota_limits"], entry.get("models")
        excluded = quota_limits.get("exclude_quota_groups")
        usable = {
            model.get("quota_group")
            for model in (models.values() if isinstance(models, dict) else ())
            if isinstance(model, dict) and model.get("native_eligible") is True
        }
        kept = {b: s for b, s in sources.items() if not (isinstance(excluded, list) and b in excluded)}
        sources = {b: s for b, s in kept.items() if b in usable} or kept or sources
    calibration = entry.get("host_credit_calibration")
    pools: dict[str, dict[str, dict[str, object]]] = {}
    for group, windows in sources.items():
        # Without a bucket report agroute books all of Antigravity's usage on its own models.
        booked = "gemini" if host == "agy" and group == "shared" else group
        pools[group] = {}
        for window, raw in windows.items():
            shown = raw if isinstance(raw, dict) else {}
            status = shown.get("status")
            pools[group][window] = {
                "used_pct": _finite(shown.get("used_pct")),
                "reset_at": _optional_utc(shown.get("reset_at")),
                "status": status if isinstance(status, str) else None,
                "limit_pct": _host_limit_pct(limits, calibration, group=booked, window=window),
            }
    return pools


def _tier_pools(
    entry: Mapping[str, object], limits: Mapping[str, float]
) -> dict[str, dict[str, dict[str, object]]]:
    """Keep per-tier windows for describing when a model-tier refusal may clear."""
    tiers = entry.get("tiers")
    if not isinstance(tiers, dict):
        return {}
    calibration = entry.get("host_credit_calibration")
    pools: dict[str, dict[str, dict[str, object]]] = {}
    for name, raw in tiers.items():
        if not isinstance(name, str) or not isinstance(raw, dict):
            continue
        if name.endswith("-5h"):
            group, window_name = name[:-3], "session_5h"
        elif name.endswith("-weekly"):
            group, window_name = name[:-7], "weekly_7d"
        else:
            continue
        pools.setdefault(group, {})[window_name] = {
            "used_pct": _finite(raw.get("used_pct")),
            "reset_at": _optional_utc(raw.get("reset_at")),
            "limit_pct": _host_limit_pct(limits, calibration, group=group, window=window_name),
        }
    return pools


def _counted_pool(
    info: Mapping[str, object], now_dt: datetime | None = None
) -> tuple[dict[str, dict[str, object]], float | None]:
    """The pool with the most room below its host limit, as its known windows, and that room.

    With *now_dt* a window whose reset has passed does not count.
    """
    best: tuple[dict[str, dict[str, object]], float | None] = ({}, None)
    for pool in info["pools"].values():
        known = {
            name: window
            for name, window in pool.items()
            if window["used_pct"] is not None
            and not (
                now_dt is not None
                and window["reset_at"] is not None
                and now_dt >= parse_iso_datetime(window["reset_at"])
            )
        }
        if known:
            room = round(min(w["limit_pct"] - w["used_pct"] for w in known.values()), 4)
            if best[1] is None or room > best[1]:
                best = (known, room)
    return best


def _set_headroom(info: dict[str, object]) -> None:
    """Fill in the headroom: to agroute's host limit if it is reported, else to 100% used."""
    if info["pools"] is not None:
        info["effective_headroom_pct"] = _counted_pool(info)[1]
        return
    known = [info[f"{w}_used_pct"] for w in _WINDOWS if info[f"{w}_used_pct"] is not None]
    info["effective_headroom_pct"] = round(100.0 - max(known), 6) if known else None


def _rule(info: Mapping[str, object]) -> str:
    return RULE_PERCENTAGES if info["pools"] is None else RULE_HOST_LIMIT


def _host_refusals(info: Mapping[str, object]) -> list[str]:
    """Why agroute does not allow this as a host; empty when it does."""
    if info["eligible_as_host_native"] is not True:
        detail = info.get("host_native_exclusion_reason")
        return [str(detail) if detail else "eligible_as_host_native is false"]
    return []


def _room_text(info: Mapping[str, object]) -> str:
    windows, room = _counted_pool(info)
    if room is None:
        return "agroute allows this host and reports no usage"
    name, window = min(windows.items(), key=lambda item: item[1]["limit_pct"] - item[1]["used_pct"])
    return (
        f"{room:g}% headroom to agroute's host limit "
        f"({name} at {window['used_pct']:g}%, host limit {window['limit_pct']:g}%)"
    )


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

        limits = _parse_quota_limits(
            entry.get("quota_limits"), field=f"agents.{lower_name}.quota_limits"
        )
        agents[lower_name] = {
            "enabled": entry["enabled"],
            "rate_limited": entry["rate_limited"],
            "cooldown_until": cooldown_until,
            "eligible_as_host_native": entry["eligible_as_host_native"],
            "host_native_exclusion_reason": exclusion_reason,
            "session_5h_used_pct": s5_used,
            "weekly_7d_used_pct": w7_used,
            "pools": _host_pools(lower_name, entry, limits) if limits is not None else None,
            "tier_pools": _tier_pools(entry, limits) if limits is not None else {},
            "restored": False,
        }
        _set_headroom(agents[lower_name])

        updated_at = _optional_utc(entry.get("updated_at"))
        for window_name, used in zip(_WINDOWS, (s5_used, w7_used)):
            window = entry[window_name]
            observed_at = _optional_utc(window.get("measured_at")) or _optional_utc(
                window.get("observed_at")
            )
            if used is not None:
                observed_at = observed_at or updated_at
            agents[lower_name][f"{window_name}_reset_at"] = _optional_utc(window.get("reset_at"))
            agents[lower_name][f"{window_name}_observed_at"] = observed_at
            status = window.get("status")
            agents[lower_name][f"{window_name}_status"] = status if isinstance(status, str) else None
        probe = entry.get("probe")
        agents[lower_name]["updated_at"] = updated_at
        agents[lower_name]["probe_attempted_at"] = (
            _optional_utc(probe.get("attempted_at")) if isinstance(probe, dict) else None
        )

    return {
        "format": USAGE_SNAPSHOT_FORMAT,
        "evaluated_at": evaluated_at,
        "agents": agents,
    }


def _refuse_scratch_checkout(directory: Path, ops: win32.Win32Ops) -> None:
    try:
        ops.lstat(directory / ".git")
    except FileNotFoundError:
        return
    raise PortulaError(f"quota: batch scratch cannot use a Git checkout at {directory}")


def _directory_identity(directory: str | Path) -> tuple[int, int]:
    info = os.stat(directory)
    if not info.st_ino:
        raise PortulaError(f"quota: cannot verify the filesystem identity of {directory}")
    return info.st_dev, info.st_ino


def _batch_scratch_root(cwd: Path | None, env: Mapping[str, str], ops: win32.Win32Ops) -> Path:
    # cmd.exe can discard a UNC current directory and start in the Windows directory.
    if any(key.upper() == "TEMP" and ntpath.normcase(value).startswith("\\\\") for key, value in env.items()):
        raise PortulaError("quota: TEMP uses a UNC or device path; use a local TEMP for batch commands")
    raw = ops.known_folder("LOCALAPPDATA") or ""
    windows_path = PureWindowsPath(raw)
    if (
        len(windows_path.drive) != 2 or not windows_path.is_absolute() or len(windows_path.parts) < 2
        or ".." in windows_path.parts or "\0" in raw
        or ops.drive_type(windows_path.anchor) != win32.DRIVE_FIXED
    ):
        raise PortulaError("quota: Windows Local AppData must be on a fixed local drive for batch commands")

    ancestors = [Path(str(directory)) for directory in (*reversed(windows_path.parents), windows_path)]
    if ops.volume_root is None or _directory_identity(ancestors[0]) != _directory_identity(
        ops.volume_root(windows_path.anchor)
    ):
        raise PortulaError("quota: the Local AppData drive letter must identify a volume root")
    parent = ancestors[-1]
    root = parent / "portula-quota"
    start_dirs = (Path.cwd(),) if cwd is None else (cwd, Path.cwd())
    start_ids = {_directory_identity(start) for start in start_dirs}
    if _directory_identity(parent) in start_ids:
        raise PortulaError("quota: batch scratch cannot use the current directory")
    win32.check_scratch_ancestors(ancestors, ops=ops)
    for directory in ancestors:
        _refuse_scratch_checkout(directory, ops)
    try:
        ops.mkdir(root)
    except FileExistsError:
        pass  # Concurrent launches can share a verified root.
    win32.check_private(root, ops=ops)
    if _directory_identity(root) in start_ids:
        raise PortulaError("quota: batch scratch cannot use the current directory")
    _refuse_scratch_checkout(root, ops)
    return root


@contextmanager
def _quota_launch(
    argv: list[str], cwd: Path | None, env: Mapping[str, str]
) -> Iterator[tuple[list[str], Path | None]]:
    """Give each Windows batch command an initially empty private working directory."""
    if not is_batch_file(argv[0]):
        yield argv, cwd
        return

    command = _refuse_altered_arguments([ntpath.abspath(argv[0]), *argv[1:]])
    with ExitStack() as stack:
        try:
            ops = win32.get_ops()
            root = _batch_scratch_root(cwd, env, ops)
            working_dir = root / uuid.uuid4().hex
            ops.mkdir(working_dir)
            stack.callback(shutil.rmtree, working_dir, ignore_errors=True)
            win32.check_private(working_dir, ops=ops)
        except (OSError, PortulaError) as exc:
            raise PortulaError(f"quota: cannot prepare a working directory for {argv[0]!r}: {exc}") from exc
        yield command, working_dir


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
        with _quota_launch(argv, cwd, run_env) as (command, working_dir):
            proc = subprocess.run(
                command,
                cwd=working_dir,
                env=run_env,
                # Never the caller's terminal: a supervisor asks while a host owns its keyboard.
                stdin=subprocess.DEVNULL,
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


def _window_reset_passed(info: Mapping[str, object], window: str, now_dt: datetime) -> bool:
    reset_at = info[f"{window}_reset_at"]
    return reset_at is not None and now_dt >= parse_iso_datetime(reset_at)


def _keep_known_usage(
    snapshot: Mapping[str, object], earlier: Mapping[str, object] | None, now_dt: datetime
) -> None:
    """Give a window that lost its percentage, but not its reset time, the one seen before.

    agroute stops printing an old percentage after a failed probe. Within one window usage
    only grows, so the earlier figure remains a lower bound until that window resets. A
    window marked ``allowed`` is left unknown: a refusal that the provider lifts early looks
    like that, and its old 100% would report a host with access as exhausted.
    """
    if earlier is None:
        return
    for host, info in snapshot["agents"].items():
        before = earlier["agents"].get(host)
        if before is None:
            continue
        for window in _WINDOWS:
            used, reset_at = f"{window}_used_pct", f"{window}_reset_at"
            if (
                info[used] is None
                and info[f"{window}_status"] != "allowed"
                and info[reset_at] is not None
                and info[reset_at] == before[reset_at]  # the same window, not its successor
                and before[used] is not None
                and not _window_reset_passed(info, window, now_dt)
            ):
                info[used] = before[used]
                info[f"{window}_observed_at"] = before[f"{window}_observed_at"]
        for group, pool in (info["pools"] or {}).items():
            for window, shown in pool.items():
                seen = (before["pools"] or {}).get(group, {}).get(window)
                if (
                    seen is not None
                    and shown["used_pct"] is None
                    and shown["status"] != "allowed"
                    and shown["reset_at"] is not None
                    and shown["reset_at"] == seen["reset_at"]
                    and seen["used_pct"] is not None
                    and now_dt < parse_iso_datetime(shown["reset_at"])
                ):
                    shown["used_pct"] = seen["used_pct"]
                    info["restored"] = True
        _set_headroom(info)


def _outdated_evidence(
    info: Mapping[str, object],
    before: Mapping[str, object] | None,
    *,
    now_dt: datetime,
    stale_after: float,
) -> list[tuple[str, str | None, str | None]]:
    """Why one host's evidence needs a probe, as ``(reason, window, reset_at)``.

    *before* is the host in the caller's previous snapshot: ``agr usage show`` prints a
    window that has reset as empty, so only an earlier read says when that happened.
    """
    if info["enabled"] is not True:  # agroute probes enabled hosts only
        return []
    outdated: list[tuple[str, str | None, str | None]] = []
    dated: list[tuple[str | None, object]] = [
        (window, info[f"{window}_observed_at"])
        for window in _WINDOWS
        if info[f"{window}_used_pct"] is not None
    ]
    has_figures = bool(dated)
    if not has_figures:
        if info["rate_limited"]:  # a refusal is evidence, without any percentage
            dated = [(None, info["updated_at"])]
        else:
            outdated.append(("missing", None, None))
    for window, observed_at in dated:
        if observed_at is None:
            outdated.append(("missing", window, None))
        elif (now_dt - parse_iso_datetime(observed_at)).total_seconds() > stale_after:
            outdated.append(("stale", window, None))
    for window in _WINDOWS:
        used = info[f"{window}_used_pct"]
        reset_at = info[f"{window}_reset_at"]
        observed_at = info[f"{window}_observed_at"]
        blank = used is None and reset_at is None and observed_at is None
        if blank and before is not None:
            reset_at = before[f"{window}_reset_at"]
        if reset_at is not None and now_dt >= parse_iso_datetime(reset_at):
            outdated.append(("window_reset", window, reset_at))
        # A dated window with no figure and no reset time is one the provider reports empty.
        elif has_figures and used is None and (blank or info[f"{window}_reset_at"] is not None):
            outdated.append(("missing", window, None))
    return outdated


def _already_attempted(
    info: Mapping[str, object],
    reset_at: str | None,
    *,
    last_probe_at: str | None,
    now_dt: datetime,
    stale_after: float,
) -> bool:
    """Whether a probe within one staleness bound already tried to replace this evidence."""
    attempts = [
        attempt
        for attempt in (
            parse_iso_datetime(value)
            for value in (info["probe_attempted_at"], last_probe_at)
            if value is not None
        )
        if attempt <= now_dt
    ]
    if not attempts or (now_dt - max(attempts)).total_seconds() >= stale_after:
        return False
    # A window that reset after the attempt has news that the attempt could not report.
    return reset_at is None or max(attempts) >= parse_iso_datetime(reset_at)


def _end_probe(proc: subprocess.Popen) -> None:
    """Ask agr to end what it started, then kill what is left of its process group."""
    proc.terminate()
    with suppress(subprocess.TimeoutExpired):
        proc.wait(timeout=_PROBE_END_GRACE_SECONDS)
    killpg = getattr(os, "killpg", None)
    if killpg is None:
        proc.kill()
    else:
        with suppress(ProcessLookupError, PermissionError):
            killpg(proc.pid, signal.SIGKILL)
    with suppress(subprocess.TimeoutExpired):
        proc.wait(timeout=_PROBE_END_GRACE_SECONDS)


def _run_probe(
    argv: list[str], *, cwd: Path | None, env: Mapping[str, str], timeout: float
) -> tuple[str, str] | None:
    """Run the probe away from the terminal; return ``None``, or why it did not succeed."""
    # A file, not a pipe: what the probe leaves behind cannot keep this call waiting.
    with tempfile.TemporaryFile() as errors:
        try:
            proc = subprocess.Popen(
                argv,
                cwd=cwd,
                env=dict(env),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=errors,
                start_new_session=True,
            )
        except OSError as exc:
            return "probe_failed", f"quota: failed to execute {argv[0]!r}: {exc}"
        try:
            code = proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            return "probe_timeout", f"quota: command {argv[0]!r} timed out after {timeout:g}s"
        finally:
            if proc.returncode is None:  # timed out, or the caller was interrupted
                _end_probe(proc)
        if code == 0:
            return None
        errors.seek(0)
        detail = errors.read()[-2000:].decode("utf-8", "replace").strip() or "no error output"
        return "probe_failed", f"quota: command {argv[0]!r} failed (exit {code}): {detail}"


def refresh_usage_snapshot(
    coord: CoordConfig,
    *,
    config_dir: Path | None = None,
    cwd: Path | None = None,
    env: Mapping[str, str] | None = None,
    now: str | None = None,
    last_probe_at: str | None = None,
    previous: Mapping[str, object] | None = None,
    snapshot_timeout: float = 30.0,
) -> dict[str, object]:
    """Return ``{"snapshot": ..., "refresh": ...}``, probing first when evidence is outdated.

    ``snapshot`` is ``None`` only when there is no usable snapshot source: ``[coord].quota_cmd``
    is ``[]``, or it is unset and ``agr`` is absent or refused as an unsafe batch-file path.
    An optional probe that is unavailable is reported in ``refresh``, never raised.
    A snapshot command that fails raises ``PortulaError``, as in :func:`fetch_usage_snapshot`.

    ``refresh`` holds ``outcome`` (``fresh``, ``refreshed`` or ``skipped``), ``reason`` and
    ``detail`` for a skip, the ``triggers`` found, and ``attempted_at`` when this call ran the
    probe. Pass that time back as ``last_probe_at``, so that a probe that could not record
    its own attempt is not repeated at once.

    Pass the ``snapshot`` of the last result back as ``previous``. ``agr`` erases the reset
    time of a window that has reset, and the percentage of an old window after a failed
    probe; *previous* dates the first and, for the same unexpired window not marked
    ``allowed``, restores the second.

    At most one probe runs, for ``coord.quota_probe_timeout_seconds`` plus a short time to
    end it, between at most two snapshot reads of ``snapshot_timeout`` each.
    """
    now_iso = utc_now(now)
    now_dt = parse_iso_datetime(now_iso)
    env_map = os.environ if env is None else env
    remembered = (
        None if last_probe_at is None else parse_iso_utc(last_probe_at, field="last_probe_at")
    )
    if previous is not None and not isinstance(previous.get("agents"), dict):
        raise PortulaError("quota: invalid previous usage snapshot")
    triggers: list[dict[str, object]] = []

    def result(
        snapshot: dict[str, object] | None,
        outcome: str,
        reason: str | None = None,
        detail: str | None = None,
        attempted_at: str | None = None,
    ) -> dict[str, object]:
        return {
            "snapshot": snapshot,
            "refresh": {
                "outcome": outcome,
                "reason": reason,
                "detail": detail,
                "triggers": triggers,
                "attempted_at": attempted_at,
            },
        }

    if not coord.quota_cmd:
        try:
            agr = resolve_quota_cmd(coord, env=env_map)[0]  # the probe runs the same program
        except PortulaError as exc:
            if coord.quota_cmd is not None:
                missing = "quota_disabled"
            elif isinstance(exc, _AgrNotFound):
                missing = "agr_not_found"
            else:
                missing = "agr_refused"  # found, but a batch file that cmd.exe would not run as written
            return result(None, "skipped", missing, str(exc))

    def read(earlier: Mapping[str, object] | None) -> dict[str, object]:
        fetched = fetch_usage_snapshot(
            coord, config_dir=config_dir, cwd=cwd, env=env_map, timeout=snapshot_timeout
        )
        _keep_known_usage(fetched, earlier, now_dt)
        return fetched

    snapshot = read(previous)
    stale_after = float(coord.quota_stale_after_seconds)
    due = False
    for host, info in snapshot["agents"].items():
        before = None if previous is None else previous["agents"].get(host)
        for reason, window, reset_at in _outdated_evidence(
            info, before, now_dt=now_dt, stale_after=stale_after
        ):
            triggers.append({"host": host, "reason": reason, "window": window})
            due = due or not _already_attempted(
                info,
                reset_at,
                last_probe_at=remembered,
                now_dt=now_dt,
                stale_after=stale_after,
            )

    if coord.quota_cmd is not None:
        return result(
            snapshot,
            "skipped",
            "custom_quota_cmd",
            "quota: [coord].quota_cmd is configured, so portula does not probe",
        )
    if not triggers:
        return result(snapshot, "fresh")
    if not due:
        return result(
            snapshot,
            "skipped",
            "recently_attempted",
            f"quota: already probed within the last {stale_after:g}s",
        )

    try:
        with _quota_launch([agr, *DEFAULT_PROBE_CMD[1:]], cwd, env_map) as (command, working_dir):
            failure = _run_probe(
                command, cwd=working_dir, env=env_map, timeout=float(coord.quota_probe_timeout_seconds),
            )
    except PortulaError as exc:
        failure = ("probe_failed", str(exc))
    # Read again even after a failure: agroute keeps what the probe reached before it.
    try:
        snapshot = read(snapshot)
    except PortulaError as exc:
        failure = failure or ("snapshot_reread_failed", str(exc))
    if failure is not None:
        return result(snapshot, "skipped", *failure, attempted_at=now_iso)
    return result(snapshot, "refreshed", attempted_at=now_iso)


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
    return reasons + _host_refusals(info)


def _quota_back_at(info: Mapping[str, object], now_dt: datetime) -> tuple[bool, str | None]:
    """Whether *info* is refused for quota, and when that ends, if agroute reports a time."""
    times: list[str | None] = []
    if info["rate_limited"] or info["cooldown_until"] is not None:
        times.append(info["cooldown_until"])
    # A pool becomes usable after its last full window resets; any alternative pool is enough.
    for pools in (info.get("pools"), info.get("tier_pools")):
        if not isinstance(pools, Mapping) or not pools:
            continue
        ends: list[str | None] = []
        for pool in pools.values():
            full = [
                w["reset_at"]
                for w in pool.values()
                if w["used_pct"] is not None and w["used_pct"] >= w["limit_pct"]
            ]
            if not full:
                ends = []
                break
            ends.append(None if None in full else max(full, key=parse_iso_datetime))
        if ends:
            dated = [end for end in ends if end is not None]
            times.append(min(dated, key=parse_iso_datetime) if dated else None)
    if not times:
        return False, None
    if None in times:
        return True, None
    back_at = max(times, key=parse_iso_datetime)
    return True, back_at if parse_iso_datetime(back_at) > now_dt else None


def _describe_wait(
    snapshot: Mapping[str, object],
    *,
    active_host: str | None,
    now_dt: datetime,
    unstartable: Mapping[str, str] | None,
) -> dict[str, object]:
    """Which hosts could take over once their quota is back, the first one first."""
    agents = snapshot["agents"]
    hosts: list[dict[str, object]] = []
    for host in HOSTS:
        info = agents.get(host)
        if host == active_host or info is None or not info["enabled"] or host in (unstartable or {}):
            continue
        blocked, back_at = _quota_back_at(info, now_dt)
        if blocked:
            hosts.append({"host": host, "resets_at": back_at})
    hosts.sort(
        key=lambda h: (h["resets_at"] is None, parse_iso_datetime(h["resets_at"]) if h["resets_at"] else now_dt)
    )
    named = [
        f"{h['host']} (resets {h['resets_at']})" if h["resets_at"] else f"{h['host']} (reset time unknown)"
        for h in hosts
    ]
    return {
        "hosts": hosts,
        "next_reset_at": hosts[0]["resets_at"] if hosts else None,
        "summary": f"waiting for {' or '.join(named)}" if named else "waiting: no other host can be used",
    }


def _config_notices(coord: CoordConfig) -> list[str]:
    """Say that a percentage set in portula.toml does not decide where agroute reports its limits."""
    if not coord.explicit_percentages:
        return []
    return [
        f"[coord] {' and '.join(coord.explicit_percentages)} not used: agroute reports its host limits, "
        "which decide; set max_session_used_pct, max_weekly_used_pct and host_reserve_pct in agroute instead"
    ]


def _full_limit_notices(host: str, info: Mapping[str, object]) -> list[str]:
    """Say that a host limit of 100% leaves nothing in reserve."""
    windows = _counted_pool(info)[0] or next(iter(info["pools"].values()))
    full = [name for name, window in windows.items() if window["limit_pct"] >= 100.0]
    if not full:
        return []
    return [
        f"agroute's host limit for {host} is 100% ({', '.join(full)}), so portula cannot leave before "
        "that quota is used up; lower the cutoff or set host_reserve_pct in agroute to keep a reserve"
    ]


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
    rule = _rule(active_info)
    active_reasons.extend(_host_refusals(active_info))
    active_low_credit = bool(active_reasons)

    if rule == RULE_HOST_LIMIT:
        if not active_low_credit:
            active_reasons.append(_room_text(active_info))
    elif active_headroom is not None and active_headroom <= coord.low_headroom_pct:
        active_low_credit = True
        active_reasons.append(
            f"effective headroom {active_headroom:g}% <= low_headroom_pct {coord.low_headroom_pct:g}%"
        )
    if not active_low_credit:
        if rule == RULE_PERCENTAGES and active_headroom is not None:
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
            by_agroute = _rule(info) == RULE_HOST_LIMIT
            # agroute's own verdict is among the hard reasons: no second percentage here.
            meets_hysteresis = by_agroute or (
                headroom is not None and headroom >= coord.min_target_headroom_pct
            )
            if by_agroute:
                if not hard_reasons:
                    reasons.append(_room_text(info))
            elif not meets_hysteresis:
                if headroom is None:
                    reasons.append("unknown headroom (no reported session_5h or weekly_7d usage)")
                else:
                    reasons.append(
                        f"effective headroom {headroom:g}% < min_target_headroom_pct "
                        f"{coord.min_target_headroom_pct:g}%"
                    )

            prio = _priority_rank(host, coord.host_priority)
            if not hard_reasons and meets_hysteresis:
                eligible_target = True
                score_headroom = -headroom if headroom is not None else 1.0  # unknown comes last
                strict_candidates.append((score_headroom, prio, host))
                forced_candidates.append((0, score_headroom, prio, host))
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
            "rule": _rule(info),
            "host_limit_pct": (
                {name: window["limit_pct"] for name, window in _counted_pool(info)[0].items()}
                if info["pools"] is not None
                else None
            ),
            "eligible_as_handoff_target": eligible_target,
            "reasons": reasons,
        }

    if force:
        forced_candidates.sort()
        ranked_targets = [host for _, _, _, host in forced_candidates]
    else:
        strict_candidates.sort()
        ranked_targets = [host for _, _, host in strict_candidates]

    waiting: dict[str, object] | None = None
    notices: list[str] = []
    if rule == RULE_HOST_LIMIT:
        notices = _config_notices(coord) + _full_limit_notices(norm_active, active_info)
        if active_low_credit and not ranked_targets:
            waiting = _describe_wait(
                snapshot, active_host=norm_active, now_dt=now_dt, unstartable=unstartable
            )

    if not force and not active_low_credit:
        decision = "healthy"
        should_handoff = False
        recommended_target: str | None = None
    elif not force and cooldown_active and waiting is None:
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
        "rule": rule,
        "waiting": waiting,
        "notices": notices,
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


def evaluate_hard_exhaustion(
    snapshot: Mapping[str, object],
    *,
    active_host: str,
    coord: CoordConfig,
    now: str | None = None,
    unstartable: Mapping[str, str] | None = None,
) -> dict[str, object]:
    """Report whether the active host has nothing left, and which hosts could take over.

    The active host is exhausted when a ``session_5h`` or ``weekly_7d`` window that has not
    reset is at 100%, or when it is rate-limited. Unknown usage is never exhaustion.
    ``eligible_targets`` follow ``host_priority``; ``recommended_target`` is the first of
    them when the active host is exhausted, else ``None``. Cooldown is not applied. As in
    ``evaluate_handoff``, no host that *unstartable* gives a reason for is a target, and where
    agroute reports its limits its verdict on the target is the whole rule.
    """
    norm_active = normalize_host(active_host, field="active_host")
    now_iso = utc_now(now)
    now_dt = parse_iso_datetime(now_iso)
    agents = snapshot.get("agents")
    if not isinstance(agents, dict):
        raise PortulaError("quota: invalid parsed usage snapshot")

    reasons: list[dict[str, object]] = []
    hosts_report: dict[str, dict[str, object]] = {}
    targets: list[str] = []
    for host in HOSTS:
        info = agents.get(host)
        headroom: float | None = None
        refusals: list[str] = []
        if info is None:
            refusals.append("missing from usage snapshot")
        else:
            current = {
                window: info[f"{window}_used_pct"]
                for window in _WINDOWS
                if info[f"{window}_used_pct"] is not None
                and not _window_reset_passed(info, window, now_dt)
            }
            if info["pools"] is not None:
                headroom = _counted_pool(info, now_dt)[1]
            elif current:
                headroom = round(100.0 - max(current.values()), 6)
            if host == norm_active:
                reasons = [
                    {
                        "code": f"{window}_exhausted",
                        "window": window,
                        "used_pct": used,
                        "reset_at": info[f"{window}_reset_at"],
                    }
                    for window, used in current.items()
                    if used >= 100.0
                ]
                if info["rate_limited"]:
                    reasons.append(
                        {"code": "rate_limited", "cooldown_until": info["cooldown_until"]}
                    )
                refusals = [str(reason["code"]) for reason in reasons]
            else:
                refusals = _hard_availability_reasons(info, (unstartable or {}).get(host))
                if info["pools"] is not None:
                    pass  # agroute's own verdict, above, is the whole rule
                elif headroom is None:
                    refusals.append("unknown headroom (no current session_5h or weekly_7d usage)")
                elif headroom <= 0.0:  # also with min_target_headroom_pct = 0
                    refusals.append("effective headroom 0%")
                elif headroom < coord.min_target_headroom_pct:
                    refusals.append(
                        f"effective headroom {headroom:g}% < min_target_headroom_pct "
                        f"{coord.min_target_headroom_pct:g}%"
                    )
                if not refusals:
                    targets.append(host)
        hosts_report[host] = {
            "present": info is not None,
            "active": host == norm_active,
            "eligible_as_failover_target": host in targets,
            "effective_headroom_pct": headroom,
            "rule": _rule(info) if info is not None else None,
            "reasons": refusals,
        }

    targets.sort(key=lambda host: _priority_rank(host, coord.host_priority))
    active_info = agents.get(norm_active)
    rule = _rule(active_info) if active_info is not None else None
    return {
        "evaluated_at": now_iso,
        "snapshot_evaluated_at": snapshot.get("evaluated_at"),
        "active_host": norm_active,
        "rule": rule,
        "waiting": (
            _describe_wait(snapshot, active_host=norm_active, now_dt=now_dt, unstartable=unstartable)
            if reasons and not targets and rule == RULE_HOST_LIMIT
            else None
        ),
        "exhausted": bool(reasons),
        "reasons": reasons,
        "min_target_headroom_pct": coord.min_target_headroom_pct,
        "eligible_targets": targets,
        "recommended_target": targets[0] if reasons and targets else None,
        "hosts": hosts_report,
    }


def select_initial_host(
    snapshot: Mapping[str, object],
    *,
    coord: CoordConfig,
    now: str | None = None,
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
        if _rule(info) == RULE_HOST_LIMIT:  # allowed by agroute: known room first
            tier, score = (2, 0.0) if headroom is None else (0, -headroom)
        elif headroom is not None and headroom >= coord.min_target_headroom_pct:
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
        if any(_rule(info) == RULE_HOST_LIMIT for info in agents.values()):
            wait = _describe_wait(
                snapshot, active_host=None, now_dt=parse_iso_datetime(utc_now(now)), unstartable=unstartable
            )
            details = f"{details}; {wait['summary']}"
        raise PortulaError(
            f"coord: no healthy host available from quota snapshot ({details}); "
            "pass --host explicitly to override"
        )

    ranked.sort()
    chosen = ranked[0][3]
    summary = {
        "selected_host": chosen,
        "effective_headroom_pct": agents[chosen]["effective_headroom_pct"],
        "rule": _rule(agents[chosen]),
        "notices": _config_notices(coord) if agents[chosen]["pools"] is not None else [],
        "exclusions": exclusions,
    }
    return chosen, summary


__all__ = [
    "DEFAULT_PROBE_CMD",
    "DEFAULT_QUOTA_CMD",
    "RULE_HOST_LIMIT",
    "RULE_PERCENTAGES",
    "USAGE_SNAPSHOT_FORMAT",
    "evaluate_handoff",
    "evaluate_hard_exhaustion",
    "fetch_usage_snapshot",
    "parse_usage_snapshot",
    "refresh_usage_snapshot",
    "resolve_quota_cmd",
    "select_initial_host",
]
