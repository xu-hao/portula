"""Errors, canonical enums, and strict input normalization for portula."""

from collections.abc import Mapping
from datetime import datetime, timezone

COORDINATOR_ROLES: tuple[str, ...] = (
    "portfolio-coordinator",
    "project-coordinator",
    "epic-coordinator",
)
DELEGATED_ROLES: tuple[str, ...] = (
    "project-coordinator",
    "epic-coordinator",
    "leaf-worker",
    "reviewer",
)
ROLES: tuple[str, ...] = (
    "portfolio-coordinator",
    "project-coordinator",
    "epic-coordinator",
    "leaf-worker",
    "reviewer",
)
# For a phone screen, a narrow column, or the status bar.
SHORT_ROLES: Mapping[str, str] = {
    "portfolio-coordinator": "portfolio-coord",
    "project-coordinator": "project-coord",
    "epic-coordinator": "epic-coord",
    "leaf-worker": "leaf-worker",
    "reviewer": "reviewer",
}
DEFAULT_BATON_NAME = "portfolio"
DEFAULT_BATON_ROLE = "portfolio-coordinator"
HOSTS: tuple[str, ...] = ("codex", "claude", "agy")
SESSION_STATUSES: tuple[str, ...] = ("active", "released")
BATON_STATUSES: tuple[str, ...] = ("pending_launch", "active", "released")
BATON_LAUNCH_MODES: tuple[str, ...] = ("tmux", "zellij", "agy-ls", "codex-queue")
HANDOFF_TRIGGERS: tuple[str, ...] = ("start", "manual", "low-credit", "attach-override", "quota-exhausted")
# What may move an open baton to another host: its holder, or the supervisor of a holder without quota.
TRANSFER_TRIGGERS: tuple[str, ...] = ("manual", "low-credit", "quota-exhausted")
ORG_NODE_STATUSES: tuple[str, ...] = ("active", "waiting", "done", "failed", "released")
# How the work of a finished coordinator node ended; `done` alone does not tell these apart.
ORG_OUTCOMES: tuple[str, ...] = ("completed", "stopped", "paused", "handed-over")
ORG_NODE_SOURCES: tuple[str, ...] = ("baton", "hook", "cli")
ORG_FORMATS: tuple[str, ...] = ("tree", "mobile", "markdown", "mermaid", "json")
FIBER_KINDS: tuple[str, ...] = ("baton", "delegated", "probe")
ORG_REGISTER_FIBER_KINDS: tuple[str, ...] = ("delegated", "probe")
PROBE_AGENT_TYPES: frozenset[str] = frozenset({"research", "explore", "plan"})


class PortulaError(Exception):
    """Raised when configuration, state, baton, or CLI input fails validation."""


def has_control_chars(text: str) -> bool:
    """Return True if *text* contains ASCII control characters."""
    return any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in text)


def normalize_role(
    value: object,
    *,
    allowed: tuple[str, ...] = ROLES,
    field: str = "role",
) -> str:
    """Normalize a role name (accepting underscore aliases) to canonical hyphen form."""
    if not isinstance(value, str):
        raise PortulaError(f"{field}: expected a string role name")
    normalized = value.strip().lower().replace("_", "-")
    if normalized not in allowed:
        choices = ", ".join(allowed)
        raise PortulaError(f"{field}: invalid role {value!r} (expected one of: {choices})")
    return normalized


def default_baton_role(*, parent_role: str | None, has_parent: bool) -> str:
    """Return the role of a baton started without one: one layer below its parent's."""
    if not has_parent:
        return DEFAULT_BATON_ROLE
    if parent_role in ("project-coordinator", "epic-coordinator"):
        return "epic-coordinator"
    return "project-coordinator"


def normalize_host(value: object, *, field: str = "host") -> str:
    """Validate and normalize a canonical host identifier."""
    if not isinstance(value, str):
        raise PortulaError(f"{field}: expected a string host name")
    normalized = value.strip().lower()
    if normalized not in HOSTS:
        choices = ", ".join(HOSTS)
        raise PortulaError(f"{field}: invalid host {value!r} (expected one of: {choices})")
    return normalized




def normalize_identifier(value: object, *, field: str, max_len: int = 512) -> str:
    """Validate a non-empty opaque identifier without control characters."""
    if not isinstance(value, str):
        raise PortulaError(f"{field}: expected a non-empty string")
    text = value.strip()
    if not text or len(text) > max_len:
        raise PortulaError(f"{field}: expected a non-empty string (<= {max_len} chars)")
    if not text.isprintable() or has_control_chars(value):
        raise PortulaError(f"{field}: must not contain control characters")
    return text


def normalize_host_session_id(value: object, *, field: str, max_len: int = 512) -> str:
    """Validate a host session or attach ID passed to host CLIs (no leading ``-`` or whitespace)."""
    text = normalize_identifier(value, field=field, max_len=max_len)
    if text.startswith("-"):
        raise PortulaError(f"{field}: must not start with '-' (got {value!r})")
    if any(ch.isspace() for ch in text):
        raise PortulaError(f"{field}: must not contain whitespace (got {value!r})")
    return text




def normalize_baton_name(value: object, *, field: str = "name") -> str:
    """Validate a coordinator baton name (non-empty, no whitespace or control chars)."""
    if not isinstance(value, str):
        raise PortulaError(f"{field}: expected a non-empty baton name")
    text = value.strip()
    if not text or len(text) > 128:
        raise PortulaError(f"{field}: expected a non-empty baton name (<= 128 chars)")
    if not text.isprintable() or has_control_chars(value) or any(ch.isspace() for ch in text):
        raise PortulaError(
            f"{field}: baton name {value!r} must not contain whitespace or control characters"
        )
    return text


def normalize_launch_mode(value: object, *, field: str = "launch_mode") -> str:
    """Validate a coordinator baton launch mode."""
    if not isinstance(value, str):
        raise PortulaError(f"{field}: expected a string launch mode")
    normalized = value.strip().lower()
    if normalized not in BATON_LAUNCH_MODES:
        choices = ", ".join(BATON_LAUNCH_MODES)
        raise PortulaError(f"{field}: invalid launch mode {value!r} (expected one of: {choices})")
    return normalized


def normalize_handoff_trigger(value: object, *, field: str = "trigger") -> str:
    """Validate a coordinator handoff audit trigger."""
    if not isinstance(value, str):
        raise PortulaError(f"{field}: expected a string handoff trigger")
    normalized = value.strip().lower()
    if normalized not in HANDOFF_TRIGGERS:
        choices = ", ".join(HANDOFF_TRIGGERS)
        raise PortulaError(f"{field}: invalid trigger {value!r} (expected one of: {choices})")
    return normalized


def normalize_prompt(value: object, *, field: str = "prompt", max_len: int = 65536) -> str:
    """Validate a non-empty prompt allowing newlines/tabs while rejecting other control chars."""
    if not isinstance(value, str):
        raise PortulaError(f"{field}: expected a non-empty prompt string")
    if any((ord(ch) < 0x20 and ch not in ("\n", "\r", "\t")) or ord(ch) == 0x7F for ch in value):
        raise PortulaError(f"{field}: must not contain non-whitespace control characters")
    text = value.strip()
    if not text or len(text) > max_len:
        raise PortulaError(f"{field}: expected a non-empty prompt string (<= {max_len} chars)")
    return text


def normalize_reason(value: object, *, field: str = "reason", max_len: int = 1024) -> str:
    """Validate an optional human-readable handoff or baton reason."""
    return normalize_identifier(value, field=field, max_len=max_len)


def normalize_node_id(value: object, *, field: str = "node_id", max_len: int = 576) -> str:
    """Validate an org-hierarchy node identifier (non-empty, printable, no whitespace)."""
    text = normalize_identifier(value, field=field, max_len=max_len)
    if any(ch.isspace() for ch in text):
        raise PortulaError(f"{field}: node ID {value!r} must not contain whitespace")
    return text


def normalize_label(value: object, *, field: str = "label", max_len: int = 512) -> str:
    """Validate a single-line human-readable label for an org node."""
    return normalize_identifier(value, field=field, max_len=max_len)


def normalize_project(value: object, *, field: str = "project", max_len: int = 128) -> str:
    """Validate a non-empty, printable project identifier without whitespace."""
    if not isinstance(value, str) or not value or len(value) > max_len:
        raise PortulaError(f"{field}: expected a non-empty project identifier (<= {max_len} chars)")
    if not value.isprintable() or has_control_chars(value) or any(ch.isspace() for ch in value):
        raise PortulaError(f"{field}: project identifier must not contain whitespace or control characters")
    return value


def normalize_org_status(value: object, *, field: str = "status") -> str:
    """Validate an ``org_nodes.status`` lifecycle value."""
    if not isinstance(value, str):
        raise PortulaError(f"{field}: expected a string org node status")
    normalized = value.strip().lower()
    if normalized not in ORG_NODE_STATUSES:
        choices = ", ".join(ORG_NODE_STATUSES)
        raise PortulaError(f"{field}: invalid status {value!r} (expected one of: {choices})")
    return normalized


def normalize_org_outcome(value: object, *, field: str = "--outcome") -> str:
    """Validate how the work of a finished org node ended."""
    if not isinstance(value, str):
        raise PortulaError(f"{field}: expected a string outcome")
    normalized = value.strip().lower()
    if normalized not in ORG_OUTCOMES:
        choices = ", ".join(ORG_OUTCOMES)
        raise PortulaError(f"{field}: invalid outcome {value!r} (expected one of: {choices})")
    return normalized


def normalize_org_source(value: object, *, field: str = "source") -> str:
    """Validate an ``org_nodes.source`` provenance value."""
    if not isinstance(value, str):
        raise PortulaError(f"{field}: expected a string org node source")
    normalized = value.strip().lower()
    if normalized not in ORG_NODE_SOURCES:
        choices = ", ".join(ORG_NODE_SOURCES)
        raise PortulaError(f"{field}: invalid source {value!r} (expected one of: {choices})")
    return normalized


def normalize_fiber_kind(
    value: object,
    *,
    allowed: tuple[str, ...] = FIBER_KINDS,
    field: str = "fiber_kind",
) -> str:
    """Validate and normalize an ``org_nodes.fiber_kind`` value."""
    if not isinstance(value, str):
        raise PortulaError(f"{field}: expected a string fiber kind")
    normalized = value.strip().lower()
    if normalized not in allowed:
        choices = ", ".join(allowed)
        raise PortulaError(f"{field}: invalid fiber kind {value!r} (expected one of: {choices})")
    return normalized


def normalize_org_format(value: object, *, field: str = "--format") -> str:
    """Validate a ``portula org`` output renderer format."""
    if not isinstance(value, str):
        raise PortulaError(f"{field}: expected a string org output format")
    normalized = value.strip().lower()
    if normalized not in ORG_FORMATS:
        choices = ", ".join(ORG_FORMATS)
        raise PortulaError(f"{field}: invalid format {value!r} (expected one of: {choices})")
    return normalized


def normalize_pid(value: object, *, field: str = "--pid") -> int:
    """Validate a strictly positive OS process identifier."""
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise PortulaError(f"{field}: expected an integer PID >= 1")
    return value


def normalize_generation(value: object, *, field: str = "expected_generation") -> int:
    """Validate a strictly positive baton generation integer."""
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise PortulaError(f"{field}: expected an integer >= 1")
    return value


def format_timestamp(value: datetime) -> str:
    """Format a UTC instant, retaining microseconds when present."""
    return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def later_timestamp(first: str, second: str) -> str:
    """Compare instants, including whole-second timestamps from existing stores."""
    return max(first, second, key=datetime.fromisoformat)


def parse_iso_datetime(value: object, *, field: str = "timestamp") -> datetime:
    """Parse an ISO-8601 timestamp with timezone into an aware UTC ``datetime``."""
    if not isinstance(value, str) or not value.strip():
        raise PortulaError(f"{field}: expected an ISO-8601 UTC timestamp string")
    text = value.strip()
    if has_control_chars(text):
        raise PortulaError(f"{field}: must not contain control characters")
    iso_text = text[:-1] + "+00:00" if text.endswith(("Z", "z")) else text
    try:
        parsed = datetime.fromisoformat(iso_text)
    except ValueError as exc:
        raise PortulaError(f"{field}: invalid ISO-8601 timestamp {value!r}") from exc
    if parsed.tzinfo is None:
        raise PortulaError(f"{field}: timestamp {value!r} must include a timezone offset or 'Z'")
    return parsed.astimezone(timezone.utc)


def parse_iso_utc(value: object, *, field: str = "timestamp") -> str:
    """Parse an ISO-8601 timestamp with timezone and normalize to UTC ``...Z``."""
    return format_timestamp(parse_iso_datetime(value, field=field))


def utc_now(now_override: str | None = None) -> str:
    """Return the current UTC ISO-8601 timestamp, or validate *now_override*."""
    if now_override is not None:
        return parse_iso_utc(now_override, field="--now")
    return format_timestamp(datetime.now(timezone.utc))
