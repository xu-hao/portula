"""Move a baton from the supervisor when the host that holds it has no quota left.

A host at a hard limit cannot run ``portula handoff``: it cannot run anything. The loop that
supervises it therefore looks at the usage snapshot from time to time and, when the host is
exhausted and another one can take over, hands the baton on itself and writes the successor
a prompt from what the store recorded.
"""

from collections.abc import Callable, Mapping, Sequence
import contextlib
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path
import shlex
import sqlite3
import threading
import time
from typing import TextIO

from .config import Config
from .process import find_executable
from .quota import evaluate_hard_exhaustion, refresh_usage_snapshot
from .store import BatonStore
from .validation import PortulaError, format_timestamp, parse_iso_datetime, utc_now

TRIGGER = "quota-exhausted"
# The prompt is one argument of the successor's command line: small enough for any host, and
# for a first read. What does not fit is left out as a whole line, never shortened, and is in
# the store, which the prompt says how to read.
RECOVERY_PROMPT_MAX_CHARS = 8000
RECOVERY_PROMPT_MAX_NODES = 40
RECOVERY_PROMPT_MAX_EVENTS = 12
# The events get at most a quarter, so that the longest ones still leave room for the nodes.
RECOVERY_EVENTS_MAX_CHARS = 2000
# Where `str.splitlines` ends a line, and NUL: all that is ever taken out of a recorded value.
_LINE_BREAKS = dict.fromkeys(map(ord, "\n\r\v\f\x1c\x1d\x1e\x85\u2028\u2029\x00"))
_LIVE_STATUSES = ("active", "waiting")
# A different error each time would otherwise fill the log of a pane that runs for weeks.
_MAX_DISTINCT_ERRORS = 16
_REFRESH_FAILURES = ("probe_failed", "probe_timeout", "snapshot_reread_failed")
_BATON_MOVED = ("generation conflict", "no active coordinator baton")


def nodes_under_baton(org_nodes: Sequence[Mapping[str, object]], name: str) -> list[dict[str, object]]:
    """The live nodes below baton *name*, in the order given: those that name it, and all below them.

    The baton's own node is not one of them, and neither is a ``probe``, which no coordinator waits for.
    """
    root = f"baton:{name}"
    children: dict[str, list[str]] = {}
    for node in org_nodes:
        if node["parent_node_id"] is not None:
            children.setdefault(str(node["parent_node_id"]), []).append(str(node["node_id"]))
    under: set[str] = set()
    stack = [str(node["node_id"]) for node in org_nodes if node["node_id"] == root or node["baton"] == name]
    while stack:
        current = stack.pop()
        if current not in under:
            under.add(current)
            stack.extend(children.get(current, ()))
    return [
        dict(node)
        for node in org_nodes
        if node["node_id"] in under
        and node["node_id"] != root
        and node["status"] in _LIVE_STATUSES
        and node["fiber_kind"] != "probe"
    ]


def _one_line(value: object) -> str:
    """*value* as it was recorded, without the characters that would end its line."""
    return str(value).translate(_LINE_BREAKS)


def render_recovery_prompt(
    baton: Mapping[str, object],
    nodes: Sequence[Mapping[str, object]],
    events: Sequence[Mapping[str, object]],
    *,
    to_host: str,
) -> str:
    """Write the prompt for the successor of *baton* on *to_host* from store rows alone.

    The same rows give the same text, byte for byte: it holds no time of its own and nothing
    from the usage snapshot. *nodes* are the live nodes under the baton and *events* its ledger
    events, both oldest first. Paths, labels and references are printed as they were recorded;
    one that does not fit in ``RECOVERY_PROMPT_MAX_CHARS`` is left out whole.
    """
    name = str(baton["name"])
    old, new = int(baton["generation"]), int(baton["generation"]) + 1
    head = [
        f"You now hold portula baton {name} (role {baton['role']}, generation {new}) on {to_host}.",
        f"The holder before you, {baton['host']} (generation {old}), ran out of quota and could not hand "
        "off, so portula coord moved the baton itself (trigger quota-exhausted). It left no handoff "
        "notes for this switch.",
        "",
        "First reconcile live tracker state: read the owning tickets and their latest comments, and "
        "check every node below against its own ticket or run folder, before you start, repeat or stop "
        "anything. Trust the trackers over this summary, which holds only what the portula store "
        "recorded. Then go on with the baton's work under the rules of its role.",
        "",
        "Baton",
        f"- name: {name}",
        f"- role: {baton['role']}",
        f"- generation: {new} (was {old})",
        f"- host: {to_host} (was {baton['host']})",
    ]
    quoted = shlex.quote(name)
    tail = [
        "",
        "The complete, live views:",
        f"  portula org --baton {quoted}",
        f"  portula org events --baton {quoted}",
    ]
    details: list[str] = []
    event_lines: list[str] = []
    node_lines = []
    for node in nodes:
        fields = [
            node["node_id"], node["role"], node["status"], node["host"] or "-",
            f"project={node['project'] or '-'}", f"parent={node['parent_node_id'] or '-'}",
            node["label"] or "-",
        ]
        node_lines.append(f"- {_one_line(' | '.join(str(field) for field in fields))}")

    def part(title: str, total: int, shown: Sequence[str], which: str) -> list[str]:
        if total == 0:
            return ["", f"{title} (0):", "- none recorded"]
        if not shown:
            return ["", f"{title} ({total}, none shown for lack of room):"]
        some = "" if len(shown) == total else f", the {which} {len(shown)} shown"
        return ["", f"{title} ({total}{some}):", *shown]

    def text(count: int) -> str:
        return "\n".join([
            *head, *details,
            *part("Nodes under this baton that are active or waiting", len(node_lines), node_lines[:count], "first"),
            *part("Latest ledger events of this baton", len(events), event_lines, "last"),
            *tail,
        ])

    def fits() -> bool:
        return len(text(0)) <= RECOVERY_PROMPT_MAX_CHARS

    # First what says where the baton's work is. A path is printed whole or not at all: a
    # shortened one would send the successor to a folder that does not exist.
    recorded = [
        ("start folder", baton["start_dir"] or None, "not recorded"),
        ("start repository", baton.get("start_repository") or None, None),
        ("parent baton", baton.get("parent_name") or None, None),
        ("previous session", f"{baton['host']}:{baton['session_id']}" if baton["session_id"] else None, None),
    ]
    for title, value, absent in recorded:
        if value is None:
            if absent is not None:
                details.append(f"- {title}: {absent}")
            continue
        added = [f"- {title}: {_one_line(value)}"]
        if _one_line(value) != str(value):
            added.append("  (line breaks were removed from this path; portula status --json prints it as recorded)")
        details.extend(added)
        if not fits():
            del details[-len(added):]
            details.append(
                f"- {title}: too long to print here ({len(str(value))} characters); portula status --json prints it"
            )

    # Then the latest events, the newest first to be kept, in at most their share of the room.
    for event in reversed(events[-RECOVERY_PROMPT_MAX_EVENTS:]):
        parts = [f"#{event['seq']}", str(event["recorded_at"]), str(event["event_type"]), f"trigger={event['trigger']}"]
        if event["node_id"] is not None:
            parts.append(f"node={event['node_id']}")
        if event["to_status"] is not None:
            before = f"{event['from_status']}->" if event["from_status"] is not None else ""
            parts.append(f"status={before}{event['to_status']}")
        if event["host"] is not None:
            parts.append(f"host={event['host']}")
        event_lines.insert(0, f"- {_one_line(' '.join(parts))}")
        if sum(len(line) + 1 for line in event_lines) > RECOVERY_EVENTS_MAX_CHARS or not fits():
            del event_lines[0]
            break

    # The nodes get the rest, oldest first, until the next one would not fit.
    count = min(len(node_lines), RECOVERY_PROMPT_MAX_NODES)
    while count > 0 and len(text(count)) > RECOVERY_PROMPT_MAX_CHARS:
        count -= 1
    # Without a node, an event or a long value this is far below the bound: the store takes no
    # name of more than 128 characters. The cut is for a store that portula did not write.
    return text(count)[:RECOVERY_PROMPT_MAX_CHARS]


def build_recovery_prompt(store: BatonStore, *, name: str, to_host: str) -> str:
    """Read baton *name*, its live nodes and its ledger events at one moment, and write the prompt."""
    snapshot, events = store.read_snapshot_with_events()
    baton = next((b for b in snapshot.coordinator_batons if b["name"] == name), None)
    if baton is None or baton["status"] == "released":
        raise PortulaError(f"failover: no active coordinator baton for {name!r}")
    return render_recovery_prompt(
        baton,
        nodes_under_baton(snapshot.org_nodes, name),
        [event for event in events if event["baton"] == name],
        to_host=to_host,
    )


def exhaustion_reason(evaluation: Mapping[str, object]) -> str:
    """Say in one line why the active host of *evaluation* has nothing left."""
    parts = []
    for reason in evaluation["reasons"]:
        if reason["code"] == "rate_limited":
            until = reason["cooldown_until"]
            parts.append("rate-limited" + (f" until {until}" if until else ""))
        else:
            until = reason["reset_at"]
            parts.append(f"{reason['window']} at {reason['used_pct']:g}%" + (f" until {until}" if until else ""))
    return f"{evaluation['active_host']} has no quota left: {'; '.join(parts)}"


@dataclass(frozen=True)
class Decision:
    """What the supervisor does about one evaluation, and what it says about it.

    ``action`` is ``none`` (the host is not exhausted), ``paused`` (a node under the baton waits
    for the owner), ``no-target`` (no other host can take over), ``held`` (the last failover is
    too recent) or ``failover`` (to ``target``). ``note`` is for the status bar and ``message``
    for the log.
    """

    action: str
    target: str | None = None
    note: str | None = None
    message: str | None = None


def decide(
    evaluation: Mapping[str, object],
    *,
    waiting: Sequence[Mapping[str, object]],
    startable: Callable[[str], bool],
    last_failover_at: str | None,
    now: str,
    min_interval_seconds: float,
) -> Decision:
    """Decide on a failover from a hard-exhaustion *evaluation* and what the store says.

    *waiting* are the nodes under the baton in ``waiting`` status, *startable* says whether a
    host's program can be started here, and *last_failover_at* is when the supervisor last moved
    this baton. A host that is only low is never moved: its *evaluation* is not exhausted.
    """
    if not evaluation["exhausted"]:
        return Decision("none")
    host = evaluation["active_host"]
    lead = f"{host} out of quota"
    if waiting:
        first = waiting[0]
        note = f"{lead}: failover paused, {first['node_id']} is waiting"
        label = f" ({first['label']})" if first["label"] else ""
        more = f" and {len(waiting) - 1} more" if len(waiting) > 1 else ""
        return Decision(
            "paused", note=note,
            message=f"{note}{label}{more}; it goes on once no node under the baton waits for the owner",
        )
    usable = [target for target in evaluation["eligible_targets"] if startable(target)]
    if not usable:
        refusals = []
        for other, report in evaluation["hosts"].items():
            if other != host:
                why = report["reasons"] or ["its program was not found on PATH"]
                refusals.append(f"{other}: {', '.join(str(reason) for reason in why)}")
        note = f"{lead}: no host can take over"
        return Decision(
            "no-target", note=note,
            message=f"{note} ({'; '.join(refusals)}); the baton stays, and the next check asks again",
        )
    if last_failover_at is not None:
        allowed = parse_iso_datetime(last_failover_at) + timedelta(seconds=float(min_interval_seconds))
        if parse_iso_datetime(now) < allowed:
            note = f"{lead}: the next failover is not before {format_timestamp(allowed)}"
            return Decision(
                "held", note=note,
                message=f"{note} (failover_min_interval_seconds = {min_interval_seconds:g} "
                f"after the one at {last_failover_at})",
            )
    return Decision("failover", target=usable[0])


class _Refresh:
    """One refresh of the usage snapshot on a thread of its own: it can take two minutes."""

    def __init__(self, holder: tuple[str, str, int], call: Callable[[], dict[str, object]]) -> None:
        self.holder = holder  # the baton, host and generation that it was started for
        self.done = threading.Event()
        self.result: dict[str, object] | None = None
        self.error: str | None = None
        self._call = call
        # A daemon: a pane that closes does not wait for a quota command.
        threading.Thread(target=self._run, name="portula-quota-refresh", daemon=True).start()

    def _run(self) -> None:
        try:
            self.result = self._call()
        except Exception as exc:  # whatever goes wrong with quota is never the session's problem
            self.error = str(exc) or type(exc).__name__
        finally:
            self.done.set()


class FailoverWatch:
    """What the supervisor of one pane knows about quota, across the hosts that it runs.

    :meth:`poll` is called from the supervisor's poll of the baton and never waits for the
    quota command: it starts a refresh, or takes the result of one that has finished. What it
    has to say is kept until :meth:`flush`, because the host owns the screen meanwhile.
    """

    def __init__(
        self,
        *,
        store: BatonStore,
        config: Config,
        name: str,
        env: Mapping[str, str],
        launch_mode: str,
        now: str | None = None,
        notify: Callable[[Mapping[str, object], str | None], None] | None = None,
        unstartable: Callable[[], Mapping[str, str]] | None = None,
    ) -> None:
        """*unstartable* gives the hosts that this machine cannot start, each with the reason."""
        self._store = store
        self._config = config
        self._name = name
        self._env = env
        self._launch_mode = launch_mode
        self._now = now
        self._notify = notify
        self._unstartable = unstartable
        self.log: list[str] = []
        self._unwritten: list[str] = []
        self._refresh: _Refresh | None = None
        self._next_check = 0.0
        self._previous: dict[str, object] | None = None
        self._last_probe_at: str | None = None
        self._said_once: set[str] = set()
        self._held: str | None = None
        self._note: str | None = None
        self._moved_from: set[int] = set()
        self._holder: tuple[str, str, int] | None = None

    def failed_over(self, generation: int) -> bool:
        """Whether this watch moved the baton away from the host attached under *generation*."""
        return generation in self._moved_from

    def flush(self, stream: TextIO | None) -> None:
        """Write what was said since the last call, now that no host owns the screen.

        A pane whose terminal is gone cannot be written to. That must not fail the loop, which
        has a signal to answer or a baton to follow: the lines stay in :attr:`log`.
        """
        lines, self._unwritten = self._unwritten, []
        if stream is not None:
            with contextlib.suppress(OSError, ValueError):  # ValueError: the stream was closed
                for line in lines:
                    stream.write(f"[portula coord] {line}\n")
                stream.flush()

    def poll(self, baton: Mapping[str, object], *, cwd: Path) -> None:
        """Look once, for the host that holds *baton* and runs in *cwd*.

        A refresh belongs to the holder that it was started for: the baton, the host and the
        generation. One that ends under another holder is dropped unread, and the next poll
        starts one for the holder of now. What was shown or held back for the holder before
        is forgotten with it. Only the last snapshot and the time of the last probe go on to
        the next holder: they are readings of every host's usage, and each holder is evaluated
        afresh from a snapshot that was read for it.
        """
        holder = (self._name, str(baton["host"]), int(baton["generation"]))
        if holder != self._holder:
            self._holder, self._held, self._note = holder, None, None
        refresh = self._refresh
        if refresh is None:
            if time.monotonic() >= self._next_check:
                coord = self._config.coord
                config_dir = self._config.config_path.parent if self._config.config_path is not None else None
                previous, last_probe_at = self._previous, self._last_probe_at
                self._refresh = _Refresh(
                    holder,
                    lambda: refresh_usage_snapshot(
                        coord, config_dir=config_dir, cwd=cwd, env=self._env, now=self._now,
                        last_probe_at=last_probe_at, previous=previous,
                    ),
                )
            return
        if not refresh.done.is_set():
            return
        self._refresh = None
        if refresh.holder != holder:
            return
        self._next_check = time.monotonic() + float(self._config.coord.quota_check_seconds)
        try:
            self._act(baton, refresh, cwd)
        except (PortulaError, sqlite3.Error, OSError) as exc:
            self._skip(str(exc))
        except Exception as exc:  # a fault in the check must never end the host that it watches
            self._say_once(f"failover check failed: {type(exc).__name__}: {exc}")

    def _say(self, line: str) -> None:
        self.log.append(line)
        self._unwritten.append(line)

    def _say_once(self, line: str) -> None:
        if line not in self._said_once and len(self._said_once) < _MAX_DISTINCT_ERRORS:
            self._said_once.add(line)
            self._say(line)

    def _skip(self, detail: object) -> None:
        self._say_once(f"quota check skipped: {detail}")

    def _show(self, baton: Mapping[str, object], note: str | None) -> None:
        if note != self._note:
            self._note = note
            if self._notify is not None:
                self._notify(baton, note)

    def _act(self, baton: Mapping[str, object], refresh: _Refresh, cwd: Path) -> None:
        if refresh.error is not None:
            self._skip(refresh.error)
            return
        assert refresh.result is not None
        snapshot, report = refresh.result["snapshot"], refresh.result["refresh"]
        if report["attempted_at"] is not None:
            self._last_probe_at = str(report["attempted_at"])
        if snapshot is None:
            self._skip(report["detail"])
            return
        self._previous = snapshot
        if report["reason"] in _REFRESH_FAILURES:
            self._say_once(f"quota probe failed, so the snapshot may be old: {report['detail']}")

        host, generation = str(baton["host"]), int(baton["generation"])
        now = utc_now(self._now)
        evaluation = evaluate_hard_exhaustion(
            snapshot, active_host=host, coord=self._config.coord, now=now,
            unstartable=self._unstartable() if self._unstartable is not None else None,
        )
        waiting: list[dict[str, object]] = []
        last_failover_at: str | None = None
        if evaluation["exhausted"]:
            stored = self._store.snapshot()
            current = next((b for b in stored.coordinator_batons if b["name"] == self._name), None)
            if current is None or current["status"] == "released" or int(current["generation"]) != generation:
                return  # a handoff or a release got there first: the supervisor's poll follows it
            waiting = [n for n in nodes_under_baton(stored.org_nodes, self._name) if n["status"] == "waiting"]
            moves = [str(h["created_at"]) for h in stored.handoffs if h["name"] == self._name and h["trigger"] == TRIGGER]
            last_failover_at = max(moves, key=parse_iso_datetime, default=None)
        path = self._env.get("PATH")
        decision = decide(
            evaluation,
            waiting=waiting,
            startable=lambda target: find_executable(target, path=path) is not None,
            last_failover_at=last_failover_at,
            now=now,
            min_interval_seconds=float(self._config.coord.failover_min_interval_seconds),
        )
        if decision.action != "failover":
            if decision.message != self._held:
                self._held = decision.message
                if decision.message is not None:
                    self._say(decision.message)
            self._show(baton, decision.note)
            return

        assert decision.target is not None
        if not cwd.is_dir():
            raise PortulaError(f"failover: the start folder of baton {self._name!r} is gone: {cwd}")
        reason = exhaustion_reason(evaluation)
        prompt = build_recovery_prompt(self._store, name=self._name, to_host=decision.target)
        try:
            moved, _, _ = self._store.handoff_baton(
                name=self._name, to_host=decision.target, launch_mode=self._launch_mode,
                pending_prompt=prompt, trigger=TRIGGER, reason=reason,
                expected_generation=generation, now=self._now,
            )
        except PortulaError as exc:
            if not any(text in str(exc) for text in _BATON_MOVED):
                raise
            # Never a second move: whoever wrote first decides where the baton is.
            self._say(f"baton {self._name!r} moved first, so the failover to {decision.target} was dropped ({exc})")
            return
        self._moved_from.add(generation)
        self._held = None
        self._note = None
        self._say(
            f"failed over baton {self._name!r} (gen {generation} -> {moved['generation']}): "
            f"{host} -> {decision.target}; {reason}"
        )


__all__ = [
    "RECOVERY_EVENTS_MAX_CHARS",
    "RECOVERY_PROMPT_MAX_CHARS",
    "RECOVERY_PROMPT_MAX_EVENTS",
    "RECOVERY_PROMPT_MAX_NODES",
    "TRIGGER",
    "Decision",
    "FailoverWatch",
    "build_recovery_prompt",
    "decide",
    "exhaustion_reason",
    "nodes_under_baton",
    "render_recovery_prompt",
]
