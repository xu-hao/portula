"""Read-only comparison of tracker ancestry and a complete org event export."""

from collections import Counter, defaultdict
import json
from pathlib import Path

from .validation import PortulaError


def read_object(path: Path) -> dict:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise PortulaError(f"cannot read {path.name}: {exc}") from exc
    if not isinstance(value, dict):
        raise PortulaError(f"{path.name}: expected a JSON object")
    return value


def id_map(tracker, key, *, allow_null=False):
    values = tracker.get(key)
    if not isinstance(values, dict) or any(
        not node or not ((isinstance(value, str) and value) or (allow_null and value is None))
        for node, value in values.items()
    ):
        raise PortulaError(f"tracker: invalid {key} mapping")
    return values


def tracker_tree(tracker):
    parents = id_map(tracker, "parents", allow_null=True)
    kinds = id_map(tracker, "kinds")
    previous = id_map(tracker, "previous_parents", allow_null=True)
    active = tracker.get("active")
    if not isinstance(active, list) or not all(isinstance(unit, str) and unit in parents for unit in active):
        raise PortulaError("tracker: active must list known units")
    active = set(active)
    if parents.keys() != kinds.keys():
        raise PortulaError("tracker: parents and kinds must describe the same units")
    for unit, parent in previous.items():
        if unit not in parents or parents[unit] != parent:
            raise PortulaError(f"{unit}: tracker parent changed from {parent} to {parents.get(unit)}")
    for unit, parent in parents.items():
        kind = kinds[unit]
        if kind not in ("project", "epic", "ticket") or (parent is None) != (kind == "project"):
            raise PortulaError(f"{unit}: invalid tracker kind or root")
        if parent is not None and parent not in parents:
            raise PortulaError(f"{unit}: unknown tracker parent {parent}")
        if unit in active and parent is not None and parent not in active:
            raise PortulaError(f"{unit}: tracker parent {parent} is inactive")

    # Parents must precede their children when ownership is propagated down the tree.
    children = defaultdict(list)
    for unit, parent in parents.items():
        children[parent].append(unit)
    order = list(children[None])
    for unit in order:
        order.extend(children[unit])
    if len(order) != len(parents):
        raise PortulaError("tracker: cycle in ancestry")
    counts = Counter(parents[unit] for unit in active)
    dedicated = {u for u in active if kinds[u] == "epic" and counts[parents[u]] >= 2}
    return parents, kinds, [u for u in order if u in active], dedicated


def replay(ledger, checkpoint):
    events = ledger.get("events")
    if ledger.get("format") != "portula-ledger-v1" or not isinstance(events, list):
        raise PortulaError("events: expected an org events --json export")
    if type(checkpoint) is not int or not 0 <= checkpoint <= len(events):
        raise PortulaError("tracker: checkpoint must be a sequence number in the export")
    if ledger.get("head_seq") != len(events):
        raise PortulaError("events: supply the complete unfiltered ledger")
    rows, before, changes = {}, {}, []
    for seq, event in enumerate(events, start=1):
        if not isinstance(event, dict) or event.get("seq") != seq:
            raise PortulaError("events: missing or unordered sequence number")
        node = event.get("node_id")
        if node is not None and event.get("to_role") is not None:
            for key in ("node_id", "to_role", "to_status", "fiber_id"):
                if not isinstance(event.get(key), str):
                    raise PortulaError(f"event {seq}: invalid {key}")
            parent = event.get("to_parent_node_id")
            if "to_parent_node_id" not in event or (parent is not None and not isinstance(parent, str)):
                raise PortulaError(f"event {seq}: invalid parent")
            rows[node] = event
            if seq > checkpoint:
                changes.append(event)
        if seq == checkpoint:
            before = rows.copy()
    return rows, before, changes


def live(event):
    return event.get("to_status") in {"active", "waiting"}


def live_assignments(rows, bindings, active, kinds, portfolio):
    """Group live, correctly typed rows by their explicit semantic scope."""
    by_role = defaultdict(lambda: defaultdict(list))
    for node, event in sorted(rows.items()):
        if not live(event):
            continue
        role = event["to_role"]
        parent = event["to_parent_node_id"]
        if parent == portfolio and role != "project-coordinator":
            raise PortulaError(f"{node}: portfolio may dispatch only a project coordinator")
        if node not in bindings:
            if parent == portfolio or parent in bindings:
                raise PortulaError(f"{node}: missing tracker binding")
            continue
        unit = bindings[node]
        if not live(rows.get(parent, {})):
            raise PortulaError(f"{node}: parent {parent} is not live")
        if unit not in active:
            raise PortulaError(f"{node}: scope {unit} is inactive")
        expected_kind = {"project-coordinator": "project", "epic-coordinator": "epic",
                         "leaf-worker": "ticket", "reviewer": "ticket"}.get(role)
        if kinds[unit] != expected_kind:
            if role == "epic-coordinator":
                raise PortulaError(f"{unit}: {kinds[unit]} has epic coordinator {node}")
            raise PortulaError(f"{unit}: {role} cannot own a {kinds[unit]}")
        by_role[role][unit].append(node)

    for role, scopes in by_role.items():
        for unit, nodes in scopes.items():
            if len(nodes) > 1:
                raise PortulaError(f"{unit}: multiple {role.replace('-', ' ')}s {', '.join(nodes)}")
    return by_role


def check_identity_continuity(scope, node, role, original, current):
    """Fail closed when an in-flight owner lacks identity evidence at checkpoint."""
    required = ["host", "session_id"]
    if role in ("leaf-worker", "reviewer") and original.get("host") == "claude":
        required.append("agent_id")
    missing = [field for field in required if not original.get(field)]
    role_name = role.replace("-", " ") if role.endswith("coordinator") else role
    if missing:
        raise PortulaError(
            f"{scope}: in-flight {role_name} identity indeterminate: "
            f"checkpoint missing {', '.join(missing)}"
        )
    if any(original.get(field) != current.get(field) for field in ("host", "session_id", "agent_id")):
        raise PortulaError(f"{scope}: lost in-flight {role} {node}")


def check_continuity(before, changes, rows, bindings, active, kinds, dedicated):
    # A handoff concerns sessions already in flight at its checkpoint. A new ticket
    # may acquire its first worker afterwards, including when an old ticket becomes an epic.
    before_projects = {
        bindings[node]: node for node, event in before.items()
        if bindings.get(node) in active and kinds[bindings[node]] == "project"
        and live(event) and event["to_role"] == "project-coordinator"
    }
    final_projects = {
        bindings[node]: node for node, event in rows.items()
        if bindings.get(node) in active and kinds[bindings[node]] == "project"
        and live(event) and event["to_role"] == "project-coordinator"
    }
    for scope, original_node in before_projects.items():
        final_node = final_projects.get(scope)
        if final_node != original_node:
            if final_node is None:
                raise PortulaError(f"{scope}: lost in-flight project coordinator {original_node}")
            raise PortulaError(
                f"{scope}: in-flight project coordinator changed from {original_node} to {final_node}"
            )
        for event in changes:
            if event["node_id"] == original_node:
                if not live(event) or event["to_role"] != "project-coordinator":
                    raise PortulaError(f"{scope}: lost in-flight project-coordinator {original_node}")
                check_identity_continuity(
                    scope, original_node, "project-coordinator", before[original_node], event
                )
        check_identity_continuity(
            scope, original_node, "project-coordinator", before[original_node], rows[original_node]
        )

    before_epics = {
        bindings[node]: node for node, event in before.items()
        if bindings.get(node) in dedicated and live(event) and event["to_role"] == "epic-coordinator"
    }
    final_epics = {
        bindings[node]: node for node, event in rows.items()
        if bindings.get(node) in dedicated and live(event) and event["to_role"] == "epic-coordinator"
    }
    for scope, original_node in before_epics.items():
        final_node = final_epics.get(scope)
        if final_node != original_node:
            if final_node is None:
                raise PortulaError(f"{scope}: lost in-flight epic coordinator {original_node}")
            raise PortulaError(
                f"{scope}: in-flight epic coordinator changed from {original_node} to {final_node}"
            )
        for event in changes:
            if event["node_id"] == original_node:
                if not live(event) or event["to_role"] != "epic-coordinator":
                    raise PortulaError(f"{scope}: lost in-flight epic coordinator {original_node}")
                check_identity_continuity(
                    scope, original_node, "epic-coordinator", before[original_node], event
                )
        check_identity_continuity(
            scope, original_node, "epic-coordinator", before[original_node], rows[original_node]
        )

    protected = {
        node: event for node, event in before.items()
        if bindings.get(node) in active and kinds[bindings[node]] == "ticket"
        and live(event) and event["to_role"] in ("leaf-worker", "reviewer")
    }
    by_assignment = {(event["to_role"], bindings[node]): node for node, event in protected.items()}
    for event in changes:
        node = event["node_id"]
        role = event["to_role"]
        original_node = by_assignment.get((role, bindings.get(node)))
        if original_node and event.get("event_type") == "fiber.fork":
            raise PortulaError(f"{original_node}: in-flight {role} was relaunched")
    for event in changes:
        node = event["node_id"]
        if node not in protected:
            continue
        original = protected[node]
        role = original["to_role"]
        if (not live(event) or event["fiber_id"] != original["fiber_id"]
                or event["to_role"] != role):
            raise PortulaError(f"{node}: lost in-flight {role}")
        check_identity_continuity(node, node, role, original, event)
    for node, original in protected.items():
        current = rows[node]
        role = original["to_role"]
        if (not live(current) or current["fiber_id"] != original["fiber_id"]
                or current["to_role"] != role):
            raise PortulaError(f"{node}: lost in-flight {role}")
        check_identity_continuity(node, node, role, original, current)


def check_ownership(tracker_path: Path, events_path: Path) -> dict:
    tracker = read_object(tracker_path)
    parents, kinds, order, dedicated = tracker_tree(tracker)
    active = set(order)
    bindings = id_map(tracker, "bindings")
    if not set(bindings.values()) <= kinds.keys():
        raise PortulaError("tracker: binding names an unknown scope")
    for node, old_unit in id_map(tracker, "previous_bindings").items():
        if bindings.get(node) != old_unit:
            raise PortulaError(f"{node}: tracker binding changed from {old_unit} to {bindings.get(node)}")
    rows, before, changes = replay(read_object(events_path), tracker.get("checkpoint"))
    missing = bindings.keys() - rows.keys()
    if missing:
        raise PortulaError(f"tracker: bound nodes absent from ledger: {', '.join(sorted(missing))}")
    portfolio = tracker.get("portfolio")
    if not isinstance(portfolio, str) or not live(rows.get(portfolio, {})) or (
        rows[portfolio]["to_role"] != "portfolio-coordinator"
    ):
        raise PortulaError("tracker: expected a live portfolio coordinator")

    by_role = live_assignments(rows, bindings, active, kinds, portfolio)
    epics = {unit: nodes[0] for unit, nodes in by_role["epic-coordinator"].items()}
    redundant = epics.keys() - dedicated
    for unit in sorted(redundant):
        if not live(before.get(epics[unit], {})):
            raise PortulaError(f"{unit}: redundant epic coordinator {epics[unit]}")

    check_continuity(before, changes, rows, bindings, active, kinds, dedicated)
    owners, target_scope, pending = {}, {}, {}
    for unit in order:
        parent = parents[unit]
        if parent is None:
            projects = by_role["project-coordinator"].get(unit)
            if not projects or rows[projects[0]]["to_parent_node_id"] != portfolio:
                raise PortulaError(f"{unit}: expected one project coordinator under {portfolio}")
            target_scope[unit] = unit
            owners[unit] = projects[0]
            continue
        target_scope[unit] = unit if unit in dedicated else target_scope[parent]
        owner = owners[parent]
        if unit in epics:
            coordinator = epics[unit]
            if rows[coordinator]["to_parent_node_id"] != owner:
                raise PortulaError(f"{coordinator}: expected parent {owner}")
            owners[unit] = coordinator
        else:
            owners[unit] = owner

    for unit in order:
        workers = by_role["leaf-worker"].get(unit, [])
        reviewers = by_role["reviewer"].get(unit, [])
        if not workers and not reviewers:
            continue  # Tracker work may be queued before its first dispatch.
        if not workers or not reviewers or rows[reviewers[0]]["to_parent_node_id"] != workers[0]:
            raise PortulaError(f"{unit}: expected one independent reviewer under its worker")
        node = workers[0]
        parent_node = rows[node]["to_parent_node_id"]
        target = target_scope[unit]
        target_node = owners[target] if kinds[target] == "project" else epics.get(target)
        if parent_node == target_node:
            owners[unit] = parent_node
            continue

        # While a route is blocked the original coordinator must still be live,
        # own a tracker ancestor, and carry the very same worker as at the checkpoint.
        ancestor = parents[unit]
        while ancestor is not None and ancestor != bindings.get(parent_node):
            ancestor = parents[ancestor]
        labels = (f"transfer pending to {target} (quota exhausted)",
                  f"transfer pending to {target} (routing unavailable)")
        if (ancestor is None or rows[parent_node]["to_role"] not in ("project-coordinator", "epic-coordinator")
                or rows[node].get("label") not in labels or not live(before.get(node, {}))
                or before[node]["to_parent_node_id"] != parent_node):
            raise PortulaError(f"{node}: expected owner for {target} or a visible pending transfer")
        owners[unit] = parent_node
        pending[node] = target

    retained = {bindings[rows[node]["to_parent_node_id"]] for node in pending}
    for unit in sorted(redundant - retained):
        raise PortulaError(f"{unit}: redundant epic coordinator {epics[unit]}")
    for unit in sorted(dedicated - epics.keys() - set(pending.values())):
        raise PortulaError(f"{unit}: missing dedicated epic coordinator")
    return {"epics": epics, "owners": owners, "pending": pending}
