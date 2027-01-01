"""The user's optional ``portula.toml`` with strict schema validation."""

from collections.abc import Mapping
from dataclasses import dataclass, field
import math
import os
from pathlib import Path
import tomllib

from . import win32
from .files import refuse_symlink
from .state import LOCK_TIMEOUT, StateRoots, expand_home, resolve_roots, user_directory
from .validation import PortulaError, has_control_chars, normalize_host

CONFIG_FILENAME = "portula.toml"
PYPROJECT_FILENAME = "pyproject.toml"
_TOP_LEVEL_KEYS = frozenset({"state_dir", "coord"})
_COORD_KEYS = frozenset(
    {
        "quota_cmd",
        "host_priority",
        "low_headroom_pct",
        "min_target_headroom_pct",
        "cooldown_seconds",
        "handoff_grace_seconds",
        "handoff_terminate_seconds",
        "quota_stale_after_seconds",
        "quota_probe_timeout_seconds",
        "quota_check_seconds",
        "failover_min_interval_seconds",
    }
)
_MAX_QUOTA_SECONDS = 86400
DEFAULT_QUOTA_STALE_AFTER_SECONDS = 600
DEFAULT_QUOTA_PROBE_TIMEOUT_SECONDS = 60
# How often the supervisor of a running host asks whether that host has any quota left, and how
# long it waits after one failover before it makes another. The first bounds how long an exhausted
# host sits in the pane; the second, how often two hosts that both turn out empty can swap.
DEFAULT_QUOTA_CHECK_SECONDS = 60
MIN_QUOTA_CHECK_SECONDS = 1
DEFAULT_FAILOVER_MIN_INTERVAL_SECONDS = 1800
DEFAULT_HOST_PRIORITY: tuple[str, ...] = ("agy", "claude", "codex")
# How long a host whose baton has moved may go on before `portula coord` asks it to leave, and how
# long it then has to leave before it is killed. Both are bounded, so that a switch always ends.
DEFAULT_HANDOFF_GRACE_SECONDS = 5.0
DEFAULT_HANDOFF_TERMINATE_SECONDS = 5.0
MAX_HANDOFF_SECONDS = 60.0
MIN_HANDOFF_TERMINATE_SECONDS = 0.1


@dataclass(frozen=True)
class CoordConfig:
    """Coordinator launcher, automatic low-credit handoff and quota refresh settings."""

    quota_cmd: tuple[str, ...] | None = None
    host_priority: tuple[str, ...] = DEFAULT_HOST_PRIORITY
    low_headroom_pct: float = 10.0
    min_target_headroom_pct: float = 25.0
    cooldown_seconds: int | float = 1800
    handoff_grace_seconds: float = DEFAULT_HANDOFF_GRACE_SECONDS
    handoff_terminate_seconds: float = DEFAULT_HANDOFF_TERMINATE_SECONDS
    quota_stale_after_seconds: int | float = DEFAULT_QUOTA_STALE_AFTER_SECONDS
    quota_probe_timeout_seconds: int | float = DEFAULT_QUOTA_PROBE_TIMEOUT_SECONDS
    quota_check_seconds: int | float = DEFAULT_QUOTA_CHECK_SECONDS
    failover_min_interval_seconds: int | float = DEFAULT_FAILOVER_MIN_INTERVAL_SECONDS
    # The percentages that the file sets itself, so that portula can say when they do not decide.
    explicit_percentages: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, object]:
        return {
            "quota_cmd": list(self.quota_cmd) if self.quota_cmd is not None else None,
            "host_priority": list(self.host_priority),
            "low_headroom_pct": self.low_headroom_pct,
            "min_target_headroom_pct": self.min_target_headroom_pct,
            "cooldown_seconds": self.cooldown_seconds,
            "handoff_grace_seconds": self.handoff_grace_seconds,
            "handoff_terminate_seconds": self.handoff_terminate_seconds,
            "quota_stale_after_seconds": self.quota_stale_after_seconds,
            "quota_probe_timeout_seconds": self.quota_probe_timeout_seconds,
            "quota_check_seconds": self.quota_check_seconds,
            "failover_min_interval_seconds": self.failover_min_interval_seconds,
        }


@dataclass(frozen=True)
class Config:
    """Resolved portula configuration and filesystem roots."""

    roots: StateRoots
    config_path: Path | None = None
    state_dir: str | None = None
    coord: CoordConfig = field(default_factory=CoordConfig)
    # A repository's configuration file, which 0.1.0 read and portula now ignores.
    ignored_config_path: Path | None = None

    def to_dict(self) -> dict[str, object]:
        return {
            "format": "portula-config-v1",
            "config_path": str(self.config_path) if self.config_path is not None else None,
            "ignored_config_path": (
                str(self.ignored_config_path) if self.ignored_config_path is not None else None
            ),
            "capture_root": str(self.roots.capture_root),
            "state_root": str(self.roots.state_root),
            "state_dir": self.state_dir,
            "coord": self.coord.to_dict(),
        }


def _parse_pct(value: object, *, key: str, path: Path) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise PortulaError(f"config: coord.{key} in {path} must be a number in [0, 100]")
    num = float(value)
    if num < 0.0 or num > 100.0:
        raise PortulaError(f"config: coord.{key} in {path} must be between 0 and 100 (got {value!r})")
    return num


def _parse_seconds(value: object, *, key: str, path: Path, low: float) -> float:
    if (
        isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value)
        or not low <= value <= MAX_HANDOFF_SECONDS
    ):
        raise PortulaError(
            f"config: coord.{key} in {path} must be a number of seconds from {low:g} to "
            f"{MAX_HANDOFF_SECONDS:g} (got {value!r})"
        )
    return float(value)


def _parse_quota_seconds(value: object, *, key: str, path: Path) -> int | float:
    """A positive, finite wait: zero would probe on every call, and an unbounded one would hang."""
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not 0 < value <= _MAX_QUOTA_SECONDS
    ):
        raise PortulaError(
            f"config: coord.{key} in {path} must be a number of seconds above 0 "
            f"and at most {_MAX_QUOTA_SECONDS} (got {value!r})"
        )
    return value


def _parse_bounded_seconds(value: object, *, key: str, path: Path, low: float) -> int | float:
    """A wait between *low* and a day: the supervisor repeats it for as long as a host runs."""
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not low <= value <= _MAX_QUOTA_SECONDS
    ):
        raise PortulaError(
            f"config: coord.{key} in {path} must be a number of seconds from {low:g} to "
            f"{_MAX_QUOTA_SECONDS} (got {value!r})"
        )
    return value


def _parse_coord(raw: object, path: Path) -> CoordConfig:
    if not isinstance(raw, dict):
        raise PortulaError(f"config: [coord] in {path} must be a TOML table")
    unknown = sorted(set(raw) - _COORD_KEYS)
    if unknown:
        raise PortulaError(f"config: unknown [coord] key(s) in {path}: {', '.join(unknown)}")

    quota_cmd: tuple[str, ...] | None = None
    if "quota_cmd" in raw:
        val = raw["quota_cmd"]
        if not isinstance(val, list):
            raise PortulaError(f"config: coord.quota_cmd in {path} must be a list of strings")
        parsed_cmd: list[str] = []
        for idx, item in enumerate(val):
            if not isinstance(item, str) or not item.strip() or has_control_chars(item):
                raise PortulaError(
                    f"config: coord.quota_cmd[{idx}] in {path} must be a non-empty string without control characters"
                )
            parsed_cmd.append(item)
        quota_cmd = tuple(parsed_cmd)

    host_priority = DEFAULT_HOST_PRIORITY
    if "host_priority" in raw:
        val = raw["host_priority"]
        if not isinstance(val, list) or not val:
            raise PortulaError(
                f"config: coord.host_priority in {path} must be a non-empty list of valid host names"
            )
        seen: set[str] = set()
        hosts_list: list[str] = []
        for idx, item in enumerate(val):
            norm = normalize_host(item, field=f"config: coord.host_priority[{idx}] in {path}")
            if norm in seen:
                raise PortulaError(
                    f"config: duplicate host {norm!r} in coord.host_priority of {path}"
                )
            seen.add(norm)
            hosts_list.append(norm)
        host_priority = tuple(hosts_list)

    low_headroom_pct = (
        _parse_pct(raw["low_headroom_pct"], key="low_headroom_pct", path=path)
        if "low_headroom_pct" in raw
        else 10.0
    )
    min_target_headroom_pct = (
        _parse_pct(raw["min_target_headroom_pct"], key="min_target_headroom_pct", path=path)
        if "min_target_headroom_pct" in raw
        else 25.0
    )

    cooldown_seconds: int | float = 1800
    if "cooldown_seconds" in raw:
        val = raw["cooldown_seconds"]
        if isinstance(val, bool) or not isinstance(val, (int, float)) or not math.isfinite(val) or val < 0:
            raise PortulaError(
                f"config: coord.cooldown_seconds in {path} must be a non-negative number"
            )
        cooldown_seconds = val

    handoff_grace_seconds = (
        _parse_seconds(raw["handoff_grace_seconds"], key="handoff_grace_seconds", path=path, low=0.0)
        if "handoff_grace_seconds" in raw
        else DEFAULT_HANDOFF_GRACE_SECONDS
    )
    handoff_terminate_seconds = (
        _parse_seconds(
            raw["handoff_terminate_seconds"], key="handoff_terminate_seconds", path=path,
            low=MIN_HANDOFF_TERMINATE_SECONDS,
        )
        if "handoff_terminate_seconds" in raw
        else DEFAULT_HANDOFF_TERMINATE_SECONDS
    )
    refresh_seconds = {
        key: _parse_quota_seconds(raw[key], key=key, path=path)
        for key in ("quota_stale_after_seconds", "quota_probe_timeout_seconds")
        if key in raw
    }
    for key, low in (("quota_check_seconds", MIN_QUOTA_CHECK_SECONDS), ("failover_min_interval_seconds", 0)):
        if key in raw:
            refresh_seconds[key] = _parse_bounded_seconds(raw[key], key=key, path=path, low=low)

    return CoordConfig(
        quota_cmd=quota_cmd,
        host_priority=host_priority,
        low_headroom_pct=low_headroom_pct,
        min_target_headroom_pct=min_target_headroom_pct,
        cooldown_seconds=cooldown_seconds,
        handoff_grace_seconds=handoff_grace_seconds,
        handoff_terminate_seconds=handoff_terminate_seconds,
        explicit_percentages=tuple(
            key for key in ("low_headroom_pct", "min_target_headroom_pct") if key in raw
        ),
        **refresh_seconds,
    )


def _read_toml(path: Path) -> dict[str, object]:
    try:
        raw_text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeError) as exc:
        raise PortulaError(f"config: cannot read {path}: {exc}") from exc
    try:
        data = tomllib.loads(raw_text)
    except tomllib.TOMLDecodeError as exc:
        raise PortulaError(f"config: invalid TOML in {path}: {exc}") from exc
    return data


def _pyproject_table(path: Path) -> dict[str, object] | None:
    """Return ``[tool.portula]`` from a ``pyproject.toml``, or ``None`` when absent."""
    tool = _read_toml(path).get("tool")
    if tool is None:
        return None
    if not isinstance(tool, dict):
        raise PortulaError(f"config: [tool] in {path} must be a TOML table")
    table = tool.get("portula")
    if table is None:
        return None
    if not isinstance(table, dict):
        raise PortulaError(f"config: [tool.portula] in {path} must be a TOML table")
    return table


def _parse_config_table(
    data: Mapping[str, object], path: Path, *, label: str, env: Mapping[str, str]
) -> tuple[str | None, Path | None, CoordConfig]:
    unknown_top = sorted(set(data) - _TOP_LEVEL_KEYS)
    if unknown_top:
        raise PortulaError(f"config: unknown {label} key(s) in {path}: {', '.join(unknown_top)}")

    state_dir_raw: str | None = None
    state_dir_path: Path | None = None
    if "state_dir" in data:
        value = data["state_dir"]
        if not isinstance(value, str) or not value.strip() or has_control_chars(value):
            raise PortulaError(f"config: state_dir in {path} must be a non-empty string")
        state_dir_raw = value.strip()
        state_dir_path = path.parent / expand_home(state_dir_raw, env)

    coord = _parse_coord(data["coord"], path) if "coord" in data else CoordConfig()
    return state_dir_raw, state_dir_path, coord


def _parse_config_file(
    path: Path, env: Mapping[str, str]
) -> tuple[str | None, Path | None, CoordConfig]:
    """Parse ``portula.toml`` (the whole document) or a ``pyproject.toml`` ``[tool.portula]``."""
    if path.name == PYPROJECT_FILENAME:
        table = _pyproject_table(path)
        if table is None:
            raise PortulaError(f"config: {path} has no [tool.portula] table")
        return _parse_config_table(table, path, label="[tool.portula]", env=env)
    return _parse_config_table(_read_toml(path), path, label="top-level", env=env)


def _regular_file(path: Path) -> bool:
    """Return whether a default config candidate exists, refusing symlinks and non-files."""
    if win32.is_windows():
        refuse_symlink(path, label="config")
    if not (path.exists() or path.is_symlink()):
        return False
    refuse_symlink(path, label="config")
    if not path.is_file():
        raise PortulaError(f"config: expected a regular file: {path}")
    return True


def user_config_path(env: Mapping[str, str]) -> Path:
    """Return the user's configuration file, whether or not it exists."""
    return user_directory(env, "XDG_CONFIG_HOME", ".config") / CONFIG_FILENAME


def _find_user_config(env: Mapping[str, str]) -> Path | None:
    try:
        path = user_config_path(env)
    except PortulaError:  # POSIX permits --state-dir without HOME; Windows reports AppData errors.
        if win32.is_windows():
            raise
        return None
    return path.resolve() if _regular_file(path) else None


def _find_repository_config(root: Path) -> Path | None:
    """Return the file 0.1.0 would have read in *root*; it is only reported, so never fail on it."""
    for name in (CONFIG_FILENAME, PYPROJECT_FILENAME):
        path = root / name
        try:
            if _regular_file(path) and (name == CONFIG_FILENAME or _pyproject_table(path) is not None):
                return path
        except (PortulaError, OSError):
            continue
    return None


def repository_state_dir(config: Config, env: Mapping[str, str]) -> Path | None:
    """Return the ``state_dir`` that the ignored repository file sets, where 0.1.0 kept its store."""
    if config.ignored_config_path is None:
        return None
    try:
        return _parse_config_file(config.ignored_config_path, env)[1]
    except PortulaError:
        return None


def load_config(
    start_dir: Path | str | None = None,
    *,
    config_path: Path | str | None = None,
    state_dir: Path | str | None = None,
    env: Mapping[str, str] | None = None,
    lock_timeout: float = LOCK_TIMEOUT,
) -> Config:
    """Load the optional configuration and resolve the validated state root."""
    env_map = os.environ if env is None else env
    caller_cwd = Path(start_dir) if start_dir is not None else Path.cwd()

    resolved_config_path: Path | None = None
    if config_path is not None:
        raw_cfg = str(config_path).strip()
        if not raw_cfg:
            raise PortulaError("config: --config must be a non-empty path")
        candidate = caller_cwd / expand_home(raw_cfg, env_map)
        refuse_symlink(candidate, label="config")
        if not candidate.exists():
            raise PortulaError(f"config: file not found: {candidate}")
        if not candidate.is_file():
            raise PortulaError(f"config: expected a regular file: {candidate}")
        resolved_config_path = candidate.resolve()
    else:
        resolved_config_path = _find_user_config(env_map)

    state_dir_raw: str | None = None
    config_state_dir: Path | None = None
    coord = CoordConfig()
    if resolved_config_path is not None:
        state_dir_raw, config_state_dir, coord = _parse_config_file(resolved_config_path, env_map)

    roots = resolve_roots(
        start_dir=caller_cwd,
        state_dir=state_dir,
        config_state_dir=config_state_dir,
        env=env_map,
        lock_timeout=lock_timeout,
    )
    ignored = _find_repository_config(roots.capture_root)
    if ignored is not None and ignored.resolve() == resolved_config_path:
        ignored = None
    return Config(
        roots=roots,
        config_path=resolved_config_path,
        state_dir=state_dir_raw,
        coord=coord,
        ignored_config_path=ignored,
    )
