"""Org-hierarchy snapshot, filtering, CLI operations, and terminal/mobile/chat renderers."""

from __future__ import annotations

from collections.abc import Collection, Mapping, Sequence
from contextlib import suppress
from datetime import datetime, timezone
from html import escape as escape_html
import json
import uuid

from . import process
from .coord import _HOST_SESSION_ENV_VARS
from .ledger import TERMINAL_ORG_STATUSES, role_tier
from .store import BatonSnapshot, BatonStore, _detail_project, _project_scope_from_org_nodes
from .validation import (
    ORG_NODE_STATUSES,
    ORG_REGISTER_FIBER_KINDS,
    SHORT_ROLES,
    PortulaError,
    has_control_chars,
    normalize_baton_name,
    normalize_fiber_kind,
    normalize_generation,
    normalize_host,
    normalize_identifier,
    normalize_label,
    normalize_node_id,
    normalize_org_format,
    normalize_org_status,
    normalize_pid,
    normalize_project,
    normalize_role,
    parse_iso_datetime,
    utc_now,
)

DEFAULT_MOBILE_WIDTH = 40
MIN_MOBILE_WIDTH = 28

STATUS_GLYPHS: Mapping[str, str] = {
    "active": "●",
    "waiting": "◐",
    "done": "✓",
    "failed": "✕",
    "released": "○",
}

MOBILE_ROLE_SHORT: Mapping[str, str] = SHORT_ROLES

_MERMAID_ESCAPES: tuple[tuple[str, str], ...] = (
    ("#", "#35;"),
    ('"', "#quot;"),
    ("[", "#91;"),
    ("]", "#93;"),
    ("(", "#40;"),
    (")", "#41;"),
    ("{", "#123;"),
    ("}", "#125;"),
    ("<", "#60;"),
    (">", "#62;"),
    ("|", "#124;"),
    ("`", "#96;"),
)


def format_age(seconds: int) -> str:
    """Format an elapsed duration in seconds as a compact human-readable token."""
    clamped = max(0, int(seconds))
    if clamped < 60:
        return f"{clamped}s"
    if clamped < 3600:
        return f"{clamped // 60}m"
    if clamped < 86400:
        return f"{clamped // 3600}h"
    return f"{clamped // 86400}d"


def validate_mobile_width(width: int | None) -> int:
    """Return the validated mobile viewport width (default 40, minimum 28)."""
    resolved = DEFAULT_MOBILE_WIDTH if width is None else width
    if isinstance(resolved, bool) or not isinstance(resolved, int) or resolved < MIN_MOBILE_WIDTH:
        raise PortulaError(f"org: --width must be an integer >= {MIN_MOBILE_WIDTH}")
    return resolved


def _parse_stored_timestamp(value: object, *, field: str = "created_at") -> datetime:
    """Parse a stored ISO-8601 timestamp into an aware UTC ``datetime``, treating naive values as UTC."""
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
        return parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def build_org_view(
    store: BatonStore,
    *,
    baton: str | None = None,
    project: str | None = None,
    include_all: bool = False,
    include_probes: bool = False,
    now: str | None = None,
    snapshot: BatonSnapshot | None = None,
) -> dict[str, object]:
    """Build a strictly read-only ``portula-org-v1`` hierarchy snapshot from *store*.

    With *snapshot*, the store is not read again: several views then share one moment.
    """
    norm_baton = normalize_baton_name(baton, field="--baton") if baton is not None else None
    norm_project = normalize_project(project, field="--project") if project is not None else None
    ref_dt = parse_iso_datetime(utc_now(now))
    snap = snapshot if snapshot is not None else store.snapshot()
    batons_by_name = {str(b["name"]): b for b in snap.coordinator_batons}

    enriched: dict[str, dict[str, object]] = {}
    created_dt_by_id: dict[str, datetime] = {}
    for raw in snap.org_nodes:
        nid = str(raw["node_id"])
        baton_name = str(raw["baton"]) if raw.get("baton") is not None else None
        backing = (
            batons_by_name.get(baton_name)
            if raw.get("source") == "baton" and baton_name is not None and nid == f"baton:{baton_name}"
            else None
        )
        created_dt = _parse_stored_timestamp(raw["created_at"], field="created_at")
        created_dt_by_id[nid] = created_dt
        age_secs = max(0, int((ref_dt - created_dt).total_seconds()))
        enriched[nid] = {
            **raw,
            "generation": int(backing["generation"]) if backing is not None else None,
            "baton_status": str(backing["status"]) if backing is not None else None,
            "age_seconds": age_secs,
            "age": format_age(age_secs),
        }

    # Resolve parent links inside the full node universe, breaking any unexpected cycle
    # iteratively in O(N) while preserving legitimate children attached to cycle members.
    color: dict[str, int] = {}
    on_cycle: set[str] = set()
    for start in enriched:
        if start in color:
            continue
        path: list[str] = []
        pos: dict[str, int] = {}
        cur: str | None = start
        while cur is not None and cur not in color:
            pos[cur] = len(path)
            path.append(cur)
            color[cur] = 1
            nxt = enriched[cur].get("parent_node_id")
            cur = str(nxt) if nxt is not None and str(nxt) in enriched else None
        if cur is not None and cur in pos:
            on_cycle.update(path[pos[cur] :])
        for visited_id in path:
            color[visited_id] = 2

    parent_of: dict[str, str | None] = {}
    children_of: dict[str, list[str]] = {nid: [] for nid in enriched}
    for nid, node in enriched.items():
        raw_parent = node.get("parent_node_id")
        cand = str(raw_parent) if raw_parent is not None and str(raw_parent) in enriched else None
        parent_of[nid] = None if (cand is None or nid in on_cycle) else cand

    for nid in enriched:
        p = parent_of[nid]
        if p is not None:
            children_of[p].append(nid)

    # Anchor each project to its earliest recorded node across the full store snapshot
    # (including done/released predecessors) and each unlabelled subtree to its oldest descendant.
    project_origin: dict[str, datetime] = {}
    for nid, node in enriched.items():
        proj = node.get("project")
        if proj is not None:
            proj_str = str(proj)
            ts = created_dt_by_id[nid]
            prev = project_origin.get(proj_str)
            if prev is None or ts < prev:
                project_origin[proj_str] = ts

    subtree_origin: dict[str, datetime] = {}
    for start in enriched:
        if start in subtree_origin:
            continue
        post_stack: list[tuple[str, bool]] = [(start, False)]
        while post_stack:
            curr, expanded = post_stack.pop()
            if curr in subtree_origin:
                continue
            if expanded:
                oldest = created_dt_by_id[curr]
                for cid in children_of[curr]:
                    child_oldest = subtree_origin[cid]
                    if child_oldest < oldest:
                        oldest = child_oldest
                subtree_origin[curr] = oldest
            else:
                post_stack.append((curr, True))
                for cid in children_of[curr]:
                    if cid not in subtree_origin:
                        post_stack.append((cid, False))

    def sibling_sort_key(nid: str, parent_id: str | None) -> tuple[datetime, str, datetime, str]:
        node = enriched[nid]
        proj = node.get("project")
        parent_proj = enriched[parent_id].get("project") if parent_id is not None else None
        created_dt = created_dt_by_id[nid]
        if proj is not None and proj != parent_proj:
            proj_str = str(proj)
            return (project_origin[proj_str], proj_str, created_dt, nid)
        origin = subtree_origin[nid] if proj is None else created_dt
        return (origin, "", created_dt, nid)

    for p, child_ids in children_of.items():
        child_ids.sort(key=lambda cid, parent_id=p: sibling_sort_key(cid, parent_id))

    # Stage 1: optional --baton scoping.
    if norm_baton is not None:
        baton_root_id = f"baton:{norm_baton}"
        scoped: set[str] = set()
        seeds = [
            nid
            for nid, node in enriched.items()
            if nid == baton_root_id or node.get("baton") == norm_baton
        ]

        # Include all descendants of every seed (including child batons under baton:<norm_baton>).
        stack = list(seeds)
        while stack:
            curr = stack.pop()
            if curr in scoped:
                continue
            scoped.add(curr)
            stack.extend(children_of.get(curr, []))

        # For seeds outside baton:<norm_baton>'s subtree (e.g., baton-tagged nodes when no baton:<norm_baton>
        # root exists), include ancestors up to their root, stopping at baton:<norm_baton>.
        for seed in seeds:
            if seed == baton_root_id:
                continue
            anc = parent_of.get(seed)
            chain: list[str] = []
            while anc is not None and anc != baton_root_id:
                chain.append(anc)
                anc = parent_of.get(anc)
            if anc == baton_root_id:
                scoped.update(chain)
                scoped.add(baton_root_id)
            elif baton_root_id not in enriched:
                scoped.update(chain)
    else:
        scoped = set(enriched)

    # Stage 2: project, probe, and lifecycle filtering. Ancestors provide context
    # only for matching live nodes (or matching historical nodes with --all).
    if include_all and norm_project is None:
        kept = set(scoped)
    else:
        kept = set()
        for nid in scoped:
            node = enriched[nid]
            if norm_project is not None and node.get("project") != norm_project:
                continue
            if not include_all and not include_probes and node.get("fiber_kind") == "probe":
                continue
            is_live = node["status"] in ("active", "waiting") or node.get("baton_status") in (
                "pending_launch",
                "active",
            )
            if not include_all and not is_live:
                continue
            cur_id: str | None = nid
            while cur_id is not None and cur_id in scoped and cur_id not in kept:
                kept.add(cur_id)
                cur_id = parent_of.get(cur_id)

    # Build filtered forest in deterministic stable project / chronological pre-order.
    kept_parent: dict[str, str | None] = {
        nid: (parent_of[nid] if parent_of[nid] in kept else None) for nid in kept
    }
    kept_children: dict[str, list[str]] = {nid: [] for nid in kept}
    root_ids: list[str] = []
    for nid in kept:
        p = kept_parent[nid]
        if p is None:
            root_ids.append(nid)
        else:
            kept_children[p].append(nid)
    root_ids.sort(key=lambda rid: sibling_sort_key(rid, None))
    for p, child_ids in kept_children.items():
        child_ids.sort(key=lambda cid, parent_id=p: sibling_sort_key(cid, parent_id))

    flat_nodes: list[dict[str, object]] = []
    roots: list[dict[str, object]] = []
    walk_stack: list[tuple[str, int, list[dict[str, object]]]] = [
        (rid, 0, roots) for rid in reversed(root_ids)
    ]
    while walk_stack:
        curr_id, depth, target_list = walk_stack.pop()
        base = dict(enriched[curr_id])
        flat_nodes.append({**base, "depth": depth})
        child_list: list[dict[str, object]] = []
        target_list.append({**base, "children": child_list})
        for cid in reversed(kept_children[curr_id]):
            walk_stack.append((cid, depth + 1, child_list))

    counts: dict[str, int] = {"total": len(flat_nodes)}
    for st in ORG_NODE_STATUSES:
        counts[st] = sum(1 for n in flat_nodes if n["status"] == st)

    return {
        "format": "portula-org-v1",
        "capture_root": str(store.roots.capture_root),
        "state_root": str(store.roots.state_root),
        "include_all": include_all,
        "include_probes": include_probes,
        "baton": norm_baton,
        "project": norm_project,
        "counts": counts,
        "nodes": flat_nodes,
        "roots": roots,
    }


def _finish_time(node: Mapping[str, object]) -> datetime:
    value = node.get("finished_at") or node["updated_at"]
    return _parse_stored_timestamp(value, field="finished_at")


def _project_ending(
    nodes: Sequence[Mapping[str, object]],
    sessions: Sequence[Mapping[str, object]],
    lapsed: Collection[str],
) -> tuple[str, Mapping[str, object]]:
    """How a project stands, and the coordinator session that decides it.

    ``running`` while any node lives, else the latest ``completed``, ``stopped``, ``paused`` or
    ``failed`` among *sessions*. ``restarted``: work went on after that without a new outcome, in
    a node created later or in a session that finished later and does not say how.
    ``unrecorded``: no session has any of these. A handover ends a session, never the project.
    """
    latest = max(sessions, key=lambda node: (_finish_time(node), str(node["node_id"])))
    if any(node["status"] in ("active", "waiting") for node in nodes):
        return "running", latest
    verdicts: list[tuple[datetime, bool, str, str, Mapping[str, object]]] = []
    for node in sessions:
        node_id = str(node["node_id"])
        if node["status"] == "failed":
            verdict = "failed"
        elif node_id in lapsed:
            verdict = "restarted"
        elif node["outcome"] in (None, "handed-over"):
            continue
        else:
            verdict = str(node["outcome"])
        # At the same instant, anything else wins over "completed".
        verdicts.append((_finish_time(node), verdict != "completed", node_id, verdict, node))
    if not verdicts:
        return "unrecorded", latest
    finished, _other, _node_id, state, decisive = max(verdicts, key=lambda entry: entry[:3])
    if state == "completed" and (
        any(_parse_stored_timestamp(node["created_at"]) > finished for node in nodes)
        or any(node["outcome"] is None and _finish_time(node) > finished for node in sessions)
    ):
        state = "restarted"
    return state, decisive


def build_project_view(
    store: BatonStore,
    *,
    baton: str | None = None,
    now: str | None = None,
    snapshot: BatonSnapshot | None = None,
) -> list[dict[str, object]]:
    """Every project of the store as one group, whatever the number of its coordinator sessions.

    A node without a project belongs to its nearest ancestor's. Each group has the ``project``, its
    ``state`` (see ``_project_ending``), the deciding ``session``, ``created_at``, ``finished_at``
    and ``took`` (from the first node to that session's finish), all its ``sessions``, and its
    ``nodes`` in tree order, whose ``depth`` starts at 1 below the project. Completed projects
    come first, then unrecorded ones, each newest finish first. The last group, with ``project``
    and ``state`` ``None``, has the finished nodes of no project with the ancestors that connect
    them, and in ``live`` its running project coordinators. *baton* limits the nodes, not the states.
    """
    snap = snapshot if snapshot is not None else store.snapshot()

    def chart(scope: str | None) -> list[dict[str, object]]:
        view = build_org_view(store, baton=scope, include_all=True, now=now, snapshot=snap)
        nodes = view["nodes"]
        assert isinstance(nodes, list)
        return nodes

    scoped = {str(node["node_id"]) for node in chart(baton)} if baton is not None else None
    whole: dict[str | None, list[dict[str, object]]] = {}
    tops: dict[str | None, list[dict[str, object]]] = {}
    shown: dict[str | None, list[dict[str, object]]] = {}
    # The nodes from the root to the current one: project, and depth in its group if it is shown.
    path: list[tuple[str | None, int]] = []
    for node in chart(None):
        del path[int(node["depth"]) :]
        own = node.get("project")
        project = str(own) if own is not None else path[-1][0] if path else None
        whole.setdefault(project, []).append(node)
        if all(above != project for above, _depth in reversed(path)):
            tops.setdefault(project, []).append(node)
        depth = 0
        if scoped is None or str(node["node_id"]) in scoped:
            depth = 1 + next((d for above, d in reversed(path) if above == project and d), 0)
            shown.setdefault(project, []).append({**node, "depth": depth})
        path.append((project, depth))

    groups: list[dict[str, object]] = []
    for project, nodes in shown.items():
        if project is None:
            continue
        members = whole[project]
        # A worker's outcome says nothing about the project; one without a project coordinator is
        # judged by the nodes at its top.
        sessions = [n for n in members if n["role"] == "project-coordinator"] or tops[project]
        state, session = _project_ending(members, sessions, snap.lapsed_outcomes)
        created = min(members, key=lambda n: _parse_stored_timestamp(n["created_at"]))["created_at"]
        took = _finish_time(session) - _parse_stored_timestamp(created)
        groups.append(
            {
                "project": project,
                "state": state,
                "session": session,
                "sessions": sessions,
                "created_at": created,
                "finished_at": session.get("finished_at"),
                "took": format_age(int(took.total_seconds())),
                "nodes": nodes,
            }
        )
    order = {"completed": 0, "unrecorded": 1}
    groups.sort(key=lambda group: str(group["project"]))
    groups.sort(key=lambda group: _finish_time(group["session"]), reverse=True)  # type: ignore[arg-type]
    groups.sort(key=lambda group: order.get(str(group["state"]), 2))

    loose = shown.get(None, [])
    kept: list[dict[str, object]] = []
    wanted = 0  # a node at a lower depth than this connects one that is kept
    for node in reversed(loose):
        depth = int(node["depth"])
        if node["status"] not in ("active", "waiting") or depth < wanted:
            kept.append(node)
            wanted = depth
    live = [
        node
        for node in loose
        if node["role"] == "project-coordinator" and node["status"] in ("active", "waiting")
    ]
    if kept or live:
        groups.append(
            {"project": None, "state": None, "nodes": kept[::-1], "live": live}
        )
    return groups


def _clean_single_line(text: object) -> str:
    return " ".join(str(text).split())


def _truncate(text: str, budget: int) -> str:
    if budget <= 0:
        return ""
    if len(text) <= budget:
        return text
    if budget == 1:
        return "…"
    return text[: budget - 1] + "…"


def render_org_tree(view: Mapping[str, object]) -> str:
    """Render the single-line-per-node ``tree`` format using ``├─ `` and ``└─ `` connectors."""
    roots = view["roots"]
    include_all = bool(view["include_all"])
    assert isinstance(roots, list)
    if not roots:
        return "(no org nodes)\n" if include_all else "(no active org nodes)\n"

    lines: list[str] = []
    stack: list[tuple[Mapping[str, object], str, str]] = []
    for root in reversed(roots):
        assert isinstance(root, Mapping)
        stack.append((root, "", ""))

    while stack:
        node, prefix, connector = stack.pop()
        glyph = STATUS_GLYPHS.get(str(node["status"]), "•")
        bits = [f"{prefix}{connector}{glyph} {node['node_id']}", f"role={node['role']}"]
        if node.get("project") is not None:
            bits.append(f"project={node['project']}")
        if node.get("host"):
            bits.append(f"host={node['host']}")
        if node.get("generation") is not None:
            bits.append(f"gen={node['generation']}")
        bits.append(f"status={node['status']}")
        bits.append(f"age={node['age']}")
        if node.get("label"):
            clean_lbl = _clean_single_line(node["label"]).replace('"', "'")
            bits.append(f'label="{clean_lbl}"')
        lines.append(" ".join(bits))

        children = node.get("children")
        assert isinstance(children, list)
        if connector == "":
            child_prefix = ""
        elif connector == "├─ ":
            child_prefix = prefix + "│  "
        else:
            child_prefix = prefix + "   "
        for idx in range(len(children) - 1, -1, -1):
            child = children[idx]
            assert isinstance(child, Mapping)
            is_last = idx == len(children) - 1
            stack.append((child, child_prefix, "└─ " if is_last else "├─ "))

    return "\n".join(lines) + "\n"


def render_org_mobile(view: Mapping[str, object], *, width: int = DEFAULT_MOBILE_WIDTH) -> str:
    """Render a compact multi-line vertical org chart guaranteed to fit ``len(line) <= width``."""
    max_cols = validate_mobile_width(width)
    roots = view["roots"]
    include_all = bool(view["include_all"])
    assert isinstance(roots, list)
    if not roots:
        empty_msg = "(no org nodes)" if include_all else "(no active org nodes)"
        return _truncate(empty_msg, max_cols) + "\n"

    lines: list[str] = []
    # Leave at least 16 columns for card content even on deeply nested hierarchies.
    max_indent_levels = max(2, (max_cols - 16) // 2)

    def render_prefix(has_more_stack: list[bool]) -> str:
        visible = has_more_stack[: max(0, max_indent_levels - 1)]
        return "".join("│ " if more else "  " for more in visible)

    for r_idx, root in enumerate(roots):
        assert isinstance(root, Mapping)
        if r_idx > 0:
            lines.append("")
        stack: list[tuple[Mapping[str, object], list[bool], bool, bool]] = [(root, [], True, False)]
        while stack:
            node, anc_more, is_root, has_next = stack.pop()
            glyph = STATUS_GLYPHS.get(str(node["status"]), "•")
            children = node.get("children")
            assert isinstance(children, list)
            has_children = len(children) > 0

            if is_root:
                head_prefix = f"{glyph} "
                cont_base = ""
            else:
                stem = render_prefix(anc_more)
                branch = "├─" if has_next else "└─"
                head_prefix = f"{stem}{branch}{glyph} "
                cont_base = render_prefix([*anc_more, has_next])

            body_prefix = cont_base + ("│ " if has_children else "  ")
            if len(body_prefix) > max_cols - 12:
                body_prefix = body_prefix[: max(0, max_cols - 12)]

            host = str(node["host"]) if node.get("host") else None
            gen = node.get("generation")
            if host and gen is not None:
                tag = f"[{host}·g{gen}]"
            elif host:
                tag = f"[{host}]"
            elif gen is not None:
                tag = f"[g{gen}]"
            else:
                tag = ""

            display_id = str(node["node_id"])
            avail1 = max_cols - len(head_prefix)
            if tag and len(tag) + 3 <= avail1:
                id_budget = avail1 - 1 - len(tag)
                line1 = f"{head_prefix}{_truncate(display_id, id_budget)} {tag}"
            else:
                line1 = _truncate(f"{head_prefix}{display_id}", max_cols)
            lines.append(_truncate(line1, max_cols))

            short_role = MOBILE_ROLE_SHORT.get(str(node["role"]), str(node["role"]))
            meta = f"{short_role} · {node['status']} · {node['age']}"
            avail2 = max_cols - len(body_prefix)
            line2 = f"{body_prefix}{_truncate(meta, avail2)}" if avail2 >= 8 else _truncate(meta, max_cols)
            lines.append(_truncate(line2, max_cols))

            if node.get("project") is not None:
                project_line = f"project={node['project']}"
                lines.append(body_prefix + _truncate(project_line, max_cols - len(body_prefix)))

            if node.get("label"):
                clean_lbl = _clean_single_line(node["label"]).replace('"', "'")
                avail3 = max_cols - len(body_prefix)
                if avail3 >= 4:
                    line3 = f'{body_prefix}"{_truncate(clean_lbl, avail3 - 2)}"'
                else:
                    line3 = _truncate(f'"{clean_lbl}"', max_cols)
                lines.append(_truncate(line3, max_cols))

            next_anc = anc_more if is_root else [*anc_more, has_next]
            for idx in range(len(children) - 1, -1, -1):
                child = children[idx]
                assert isinstance(child, Mapping)
                stack.append((child, next_anc, False, idx < len(children) - 1))

    return "\n".join(lines) + "\n"


def _escape_markdown_inline(text: str) -> str:
    escaped = text.replace("\\", "\\\\")
    for ch in ("`", "*", "_", "[", "]"):
        escaped = escaped.replace(ch, f"\\{ch}")
    return escaped


def render_org_markdown(view: Mapping[str, object]) -> str:
    """Render a nested Markdown bullet list suitable for proportional-font chat clients."""
    roots = view["roots"]
    include_all = bool(view["include_all"])
    assert isinstance(roots, list)
    if not roots:
        return "*(no org nodes)*\n" if include_all else "*(no active org nodes)*\n"

    lines: list[str] = []
    stack: list[tuple[Mapping[str, object], int]] = []
    for root in reversed(roots):
        assert isinstance(root, Mapping)
        stack.append((root, 0))

    while stack:
        node, depth = stack.pop()
        indent = "  " * depth
        glyph = STATUS_GLYPHS.get(str(node["status"]), "•")
        nid = _escape_markdown_inline(str(node["node_id"]))
        parts = [f"`{node['role']}`"]
        if node.get("project") is not None:
            parts.append(_escape_markdown_inline(escape_html(f"project={node['project']}", quote=False)))
        if node.get("host"):
            parts.append(f"host `{node['host']}`")
        if node.get("generation") is not None:
            parts.append(f"gen {node['generation']}")
        parts.append(f"**{node['status']}**")
        parts.append(str(node["age"]))
        line = f"{indent}- {glyph} **{nid}** — " + " · ".join(parts)
        if node.get("label"):
            clean_lbl = _escape_markdown_inline(_clean_single_line(node["label"]))
            line += f' — *"{clean_lbl}"*'
        lines.append(line)

        children = node.get("children")
        assert isinstance(children, list)
        for child in reversed(children):
            assert isinstance(child, Mapping)
            stack.append((child, depth + 1))

    return "\n".join(lines) + "\n"


def escape_mermaid_text(text: object) -> str:
    """Escape arbitrary text so it is safe inside a Mermaid double-quoted node label."""
    cleaned = _clean_single_line(text)
    for raw_ch, entity in _MERMAID_ESCAPES:
        cleaned = cleaned.replace(raw_ch, entity)
    return cleaned


def render_org_mermaid(view: Mapping[str, object]) -> str:
    """Render a valid ``flowchart TD`` Mermaid org chart with status styling."""
    roots = view["roots"]
    include_all = bool(view["include_all"])
    assert isinstance(roots, list)
    lines = [
        "flowchart TD",
        "  classDef active fill:#dcfce7,stroke:#15803d,color:#14532d",
        "  classDef waiting fill:#fef9c3,stroke:#a16207,color:#713f12",
        "  classDef done fill:#e0f2fe,stroke:#0369a1,color:#0c4a6e",
        "  classDef failed fill:#fee2e2,stroke:#b91c1c,color:#7f1d1d",
        "  classDef released fill:#f3f4f6,stroke:#6b7280,color:#374151",
    ]
    if not roots:
        empty_label = "No org nodes" if include_all else "No active org nodes"
        lines.append("  classDef empty fill:#f9fafb,stroke:#9ca3af,color:#4b5563")
        lines.append(f'  empty0["{empty_label}"]')
        lines.append("  class empty0 empty")
        return "\n".join(lines) + "\n"

    aliases: dict[str, str] = {}
    edges: list[tuple[str, str]] = []
    classes: list[tuple[str, str]] = []
    stack: list[tuple[Mapping[str, object], str | None]] = []
    for root in reversed(roots):
        assert isinstance(root, Mapping)
        stack.append((root, None))

    while stack:
        node, parent_alias = stack.pop()
        nid = str(node["node_id"])
        alias = f"n{len(aliases)}"
        aliases[nid] = alias

        meta_bits = [str(node["role"])]
        if node.get("project") is not None:
            meta_bits.append(f"project={node['project']}")
        if node.get("host"):
            meta_bits.append(str(node["host"]))
        if node.get("generation") is not None:
            meta_bits.append(f"gen {node['generation']}")
        meta_bits.append(str(node["status"]))
        meta_bits.append(str(node["age"]))

        label_lines = [
            escape_mermaid_text(nid),
            escape_mermaid_text(" · ".join(meta_bits)),
        ]
        if node.get("label"):
            label_lines.append(escape_mermaid_text(node["label"]))
        joined = "<br/>".join(label_lines)
        lines.append(f'  {alias}["{joined}"]')

        if parent_alias is not None:
            edges.append((parent_alias, alias))
        status_name = str(node["status"])
        if status_name in ORG_NODE_STATUSES:
            classes.append((alias, status_name))

        children = node.get("children")
        assert isinstance(children, list)
        for child in reversed(children):
            assert isinstance(child, Mapping)
            stack.append((child, alias))

    for src, dst in edges:
        lines.append(f"  {src} --> {dst}")
    for alias, cls in classes:
        lines.append(f"  class {alias} {cls}")

    return "\n".join(lines) + "\n"


def _infer_caller_host_and_session(env: Mapping[str, str]) -> tuple[str | None, str | None]:
    raw_host = (env.get("PORTULA_HOST") or "").strip()
    caller_host = normalize_host(raw_host, field="PORTULA_HOST") if raw_host else None
    raw_sid = (env.get("PORTULA_SESSION_ID") or "").strip()
    caller_sid = (
        normalize_identifier(raw_sid, field="PORTULA_SESSION_ID", max_len=256)
        if raw_sid
        else None
    )
    for var, inferred_host in _HOST_SESSION_ENV_VARS:
        val = (env.get(var) or "").strip()
        if not val:
            continue
        if caller_host is None:
            caller_host = inferred_host
            if caller_sid is None:
                caller_sid = normalize_identifier(val, field=var, max_len=256)
            break
        if caller_host == inferred_host and caller_sid is None:
            caller_sid = normalize_identifier(val, field=var, max_len=256)
            break
    return caller_host, caller_sid


def org_register(
    store: BatonStore,
    *,
    role: str,
    node_id: str | None = None,
    parent_node_id: str | None = None,
    baton: str | None = None,
    project: str | None = None,
    host: str | None = None,
    session_id: str | None = None,
    agent_id: str | None = None,
    pid: int | None = None,
    label: str | None = None,
    status: str = "active",
    fiber_kind: str | None = None,
    env: Mapping[str, str],
    now: str | None = None,
) -> dict[str, object]:
    """Register or update an explicit ``source='cli'`` org node with environment inference."""
    norm_role = normalize_role(role, field="--role")
    norm_status = normalize_org_status(status, field="--status")
    norm_kind = (
        normalize_fiber_kind(fiber_kind, allowed=ORG_REGISTER_FIBER_KINDS, field="--kind")
        if fiber_kind is not None
        else None
    )
    norm_agent_id = (
        normalize_node_id(agent_id, field="--agent-id", max_len=256)
        if agent_id is not None
        else None
    )
    norm_pid = normalize_pid(pid, field="--pid") if pid is not None else None
    norm_label = normalize_label(label, field="--label") if label is not None else None

    env_host, env_sid = _infer_caller_host_and_session(env)
    eff_host = normalize_host(host, field="--host") if host is not None else env_host
    if session_id is not None:
        eff_sid: str | None = normalize_identifier(session_id, field="--session-id", max_len=256)
    elif host is None or env_host == eff_host:
        eff_sid = env_sid
    else:
        eff_sid = None

    if node_id is not None:
        eff_id = normalize_node_id(node_id, field="--id")
    elif eff_host and eff_sid and not any(ch.isspace() for ch in eff_sid) and norm_agent_id:
        eff_id = f"{eff_host}:{eff_sid}:{norm_agent_id}"
    elif eff_host and eff_sid and not any(ch.isspace() for ch in eff_sid):
        eff_id = f"{eff_host}:{eff_sid}"
    else:
        eff_id = f"{norm_role}:{uuid.uuid4().hex[:8]}"

    if parent_node_id is not None:
        eff_parent: str | None = normalize_node_id(parent_node_id, field="--parent")
    else:
        raw_env_parent = (env.get("PORTULA_PARENT_NODE") or "").strip()
        raw_env_baton = (env.get("PORTULA_BATON_NAME") or "").strip()
        if raw_env_parent:
            cand_parent = normalize_node_id(raw_env_parent, field="PORTULA_PARENT_NODE")
            eff_parent = cand_parent if cand_parent != eff_id else None
        elif env.get("PORTULA_COORD_MANAGED") == "1" and raw_env_baton:
            cand_parent = f"baton:{normalize_baton_name(raw_env_baton, field='PORTULA_BATON_NAME')}"
            eff_parent = cand_parent if cand_parent != eff_id else None
        else:
            eff_parent = None

    eff_baton = normalize_baton_name(baton, field="--baton") if baton is not None else None
    if eff_baton is None and eff_parent is None:
        with suppress(PortulaError):
            eff_baton = normalize_baton_name(env.get("PORTULA_BATON_NAME"))

    if project is not None:
        eff_project = normalize_project(project, field="--project")
    elif "PORTULA_PROJECT" in env:
        eff_project = normalize_project(env["PORTULA_PROJECT"], field="PORTULA_PROJECT")
    else:
        eff_project = None

    node = store.upsert_org_node(
        node_id=eff_id,
        role=norm_role,
        source="cli",
        parent_node_id=eff_parent,
        inherit_parent_baton=baton is None,
        baton=eff_baton,
        project=eff_project,
        inherit_parent_project=True,
        host=eff_host,
        session_id=eff_sid,
        agent_id=norm_agent_id,
        pid=norm_pid,
        label=norm_label,
        status=norm_status,
        fiber_kind=norm_kind,
        now=now,
    )
    return {
        "format": "portula-org-node-v1",
        "action": "registered",
        "node": node,
    }


def org_update(
    store: BatonStore,
    *,
    node_id: str,
    status: str | None = None,
    label: str | None = None,
    parent_node_id: str | None = None,
    clear_parent: bool = False,
    role: str | None = None,
    baton: str | None = None,
    project: str | None = None,
    clear_project: bool = False,
    outcome: str | None = None,
    now: str | None = None,
) -> dict[str, object]:
    """Update an existing org node and return ``portula-org-node-v1``."""
    node = store.update_org_node(
        node_id,
        status=status,
        label=label,
        parent_node_id=parent_node_id,
        clear_parent=clear_parent,
        role=role,
        baton=baton,
        project=project,
        clear_project=clear_project,
        outcome=outcome,
        now=now,
    )
    return {
        "format": "portula-org-node-v1",
        "action": "updated",
        "node": node,
    }


def org_done(
    store: BatonStore,
    *,
    node_id: str,
    failed: bool = False,
    label: str | None = None,
    recursive: bool = False,
    outcome: str | None = None,
    now: str | None = None,
) -> dict[str, object]:
    """Mark an existing org node (and optional subtree) ``done`` or ``failed`` and return ``portula-org-node-v1``."""
    node, updated_node_ids = store.finish_org_node(
        node_id,
        failed=failed,
        label=label,
        recursive=recursive,
        outcome=outcome,
        now=now,
    )
    return {
        "format": "portula-org-node-v1",
        "action": "done",
        "node": node,
        "recursive": bool(recursive),
        "updated_node_ids": updated_node_ids,
    }


def resolve_org_output_format(org_format: str | None, *, as_json: bool) -> str:
    """Resolve ``--format`` and ``--json``, failing closed on conflicting format requests."""
    norm_fmt = normalize_org_format(org_format) if org_format is not None else None
    if as_json:
        if norm_fmt is not None and norm_fmt != "json":
            raise PortulaError(f"org: cannot combine --json with --format {norm_fmt}")
        return "json"
    return norm_fmt if norm_fmt is not None else "tree"


def format_org_node_result_text(result: Mapping[str, object]) -> str:
    """Format a human-readable confirmation line for ``org register``, ``update``, or ``done``."""
    node = result["node"]
    assert isinstance(node, Mapping)
    bits = [
        f"org node {node['node_id']}",
        f"action={result['action']}",
        f"role={node['role']}",
        f"status={node['status']}",
    ]
    if node.get("outcome"):
        bits.append(f"outcome={node['outcome']}")
    if node.get("parent_node_id"):
        bits.append(f"parent={node['parent_node_id']}")
    if node.get("baton"):
        bits.append(f"baton={node['baton']}")
    if node.get("project") is not None:
        bits.append(f"project={node['project']}")
    if node.get("host"):
        bits.append(f"host={node['host']}")
    if node.get("label"):
        bits.append(f"label={_clean_single_line(node['label'])!r}")
    updated_ids = result.get("updated_node_ids")
    if isinstance(updated_ids, list) and len(updated_ids) > 1:
        bits.append(f"updated={len(updated_ids)}")
    return " ".join(bits) + "\n"


def _format_step_seconds(value: object) -> str | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return f"{float(value):g}s"


def build_org_events_view(
    store: BatonStore,
    *,
    baton: str | None = None,
    project: str | None = None,
    node_id: str | None = None,
    fiber_id: str | None = None,
    since_seq: int | None = None,
    limit: int | None = None,
    violations: bool = False,
) -> dict[str, object]:
    """Build a strictly read-only ``portula-ledger-v1`` event stream view from *store*."""
    norm_baton = normalize_baton_name(baton, field="--baton") if baton is not None else None
    norm_project = normalize_project(project, field="--project") if project is not None else None
    norm_node = normalize_node_id(node_id, field="--node") if node_id is not None else None
    norm_fiber = normalize_node_id(fiber_id, field="--fiber", max_len=128) if fiber_id is not None else None
    if since_seq is not None and (
        isinstance(since_seq, bool) or not isinstance(since_seq, int) or since_seq < 0
    ):
        raise PortulaError("--since-seq: expected an integer >= 0")
    if limit is not None and (
        isinstance(limit, bool) or not isinstance(limit, int) or limit < 1
    ):
        raise PortulaError("--limit: expected an integer >= 1")

    head_seq, events = store.read_ledger_events_snapshot(
        baton=norm_baton,
        project=norm_project,
        node_id=norm_node,
        fiber_id=norm_fiber,
        conformance="violation" if violations else None,
        since_seq=since_seq,
        limit=limit,
    )
    return {
        "format": "portula-ledger-v1",
        "capture_root": str(store.roots.capture_root),
        "state_root": str(store.roots.state_root),
        "head_seq": head_seq,
        "filters": {
            "baton": norm_baton,
            "project": norm_project,
            "node": norm_node,
            "fiber": norm_fiber,
            "since_seq": since_seq,
            "limit": limit,
            "violations": bool(violations),
        },
        "events": events,
    }


def render_org_events(view: Mapping[str, object]) -> str:
    """Render a readable text stream for ``portula org events``."""
    events = view["events"]
    head_seq = int(view["head_seq"])  # type: ignore[arg-type]
    assert isinstance(events, list)
    if not events:
        if head_seq == 0:
            return "(no ledger events)\n"
        return f"head_seq={head_seq} shown=0\n(no matching ledger events)\n"

    lines = [f"head_seq={head_seq} shown={len(events)}"]
    for ev in events:
        assert isinstance(ev, Mapping)
        node_display = ev.get("node_id") if ev.get("node_id") is not None else "—"
        bits = [
            f"#{ev['seq']}",
            str(ev["recorded_at"]),
            str(ev["event_type"]),
            f"trigger={ev['trigger']}",
            f"fiber={ev['fiber_id']}",
            f"node={node_display}",
        ]
        if ev.get("from_status") is not None or ev.get("to_status") is not None:
            from_st = ev.get("from_status") if ev.get("from_status") is not None else "—"
            to_st = ev.get("to_status") if ev.get("to_status") is not None else "—"
            bits.append(f"status={from_st}->{to_st}")
        if ev.get("to_role") is not None:
            bits.append(f"role={ev['to_role']}")
        if ev.get("tier") is not None:
            bits.append(f"tier={ev['tier']}")
        if ev.get("conformance") == "violation":
            code = ev.get("anomaly_code") or "unknown"
            bits.append(f"[VIOLATION:{code}]")
        else:
            bits.append("allowed")
        if ev.get("proc_ancestor_node_id") is not None:
            bits.append(f"proc={ev['proc_ancestor_node_id']}")
        if ev.get("env_claimed_parent_id") is not None or ev.get("env_claimed_role") is not None:
            env_p = ev.get("env_claimed_parent_id") if ev.get("env_claimed_parent_id") is not None else "—"
            env_r = ev.get("env_claimed_role") if ev.get("env_claimed_role") is not None else "—"
            bits.append(f"env={env_p}:{env_r}")
        if ev.get("raw_agent_type") is not None:
            bits.append(f"raw_agent_type={ev['raw_agent_type']}")
        if ev.get("launch_origin") is not None:
            bits.append(f"origin={ev['launch_origin']}")
        wall = _format_step_seconds(ev.get("step_wall_seconds"))
        if wall is not None:
            bits.append(f"wall={wall}")
        lines.append(" ".join(bits))
    return "\n".join(lines) + "\n"


def _add_duration_bucket(
    buckets: dict[str, dict[str, float]], key: str, field: str, seconds: float
) -> None:
    entry = buckets.setdefault(key, {"active_seconds": 0.0, "waiting_seconds": 0.0})
    entry[field] += seconds


def _parse_detail_dict(detail_json: object) -> Mapping[str, object] | None:
    if not isinstance(detail_json, str) or not detail_json:
        return None
    try:
        parsed = json.loads(detail_json)
    except ValueError:
        return None
    return parsed if isinstance(parsed, Mapping) else None


def _detail_from_host(detail_json: object) -> str | None:
    parsed = _parse_detail_dict(detail_json)
    if parsed is None:
        return None
    for key in ("from_host", "previous_host"):
        val = parsed.get(key)
        if isinstance(val, str) and val:
            return val
    return None


def _detail_baton_generation(detail_json: object) -> int | None:
    parsed = _parse_detail_dict(detail_json)
    if parsed is None:
        return None
    gen = parsed.get("baton_generation")
    if isinstance(gen, int) and not isinstance(gen, bool) and gen >= 1:
        return gen
    return None


def _safe_parse_utc(value: object) -> datetime | None:
    try:
        return parse_iso_datetime(value)
    except PortulaError:
        return None


def _build_fiber_generation_windows(
    all_events: Sequence[Mapping[str, object]],
) -> tuple[dict[str, list[tuple[datetime, int]]], set[str]]:
    """Build ordered ``(start_utc, generation)`` transition windows per ``fiber_id``."""
    windows: dict[str, list[tuple[datetime, int]]] = {}
    first_is_backfill: set[str] = set()
    seen_fibers: set[str] = set()
    for ev in all_events:
        fid = str(ev["fiber_id"])
        if fid not in seen_fibers:
            seen_fibers.add(fid)
            if ev.get("event_type") == "genesis.backfill":
                first_is_backfill.add(fid)
        gen = ev.get("baton_generation")
        if not (isinstance(gen, int) and not isinstance(gen, bool) and gen >= 1):
            continue
        ts = _safe_parse_utc(ev.get("recorded_at"))
        if ts is None:
            continue
        entries = windows.setdefault(fid, [])
        if not entries or entries[-1][1] != gen:
            entries.append((ts, gen))
    return windows, first_is_backfill


def _claim_baton_generation(
    claim: Mapping[str, object],
    fiber_windows: Mapping[str, list[tuple[datetime, int]]],
    first_is_backfill: set[str],
) -> int | None:
    """Resolve the baton generation *claim* belongs to, or ``None`` if unattributed."""
    explicit = _detail_baton_generation(claim.get("detail_json"))
    if explicit is not None:
        return explicit
    fid = str(claim["fiber_id"])
    entries = fiber_windows.get(fid)
    if not entries:
        return None
    created_at = _safe_parse_utc(claim.get("created_at"))
    if created_at is None:
        return None
    resolved: int | None = None
    for start_ts, gen in entries:
        if start_ts <= created_at:
            resolved = gen
        else:
            break
    if resolved is None and fid in first_is_backfill:
        return entries[0][1]
    return resolved


def build_org_audit(
    store: BatonStore,
    *,
    baton: str | None = None,
    project: str | None = None,
    generation: int | None = None,
) -> dict[str, object]:
    """Build a strictly read-only ``portula-audit-v1`` sensory audit summary from *store*."""
    norm_baton = normalize_baton_name(baton, field="--baton") if baton is not None else None
    norm_project = normalize_project(project, field="--project") if project is not None else None
    norm_generation = (
        normalize_generation(generation, field="--generation")
        if generation is not None
        else None
    )

    bundle = store.read_audit_snapshot()
    snap = bundle["snapshot"]
    all_events = bundle["events"]
    all_claims = bundle["claims"]
    all_outcomes = bundle["outcomes"]
    assert isinstance(snap, BatonSnapshot)
    assert isinstance(all_events, list)
    assert isinstance(all_claims, list)
    assert isinstance(all_outcomes, list)

    all_nodes = {str(n["node_id"]): n for n in snap.org_nodes}
    baton_gens = {str(b["name"]): int(b["generation"]) for b in snap.coordinator_batons}
    proj_node_ids: set[str] = set()
    proj_fiber_ids: set[str] = set()
    if norm_project is not None:
        proj_node_ids, proj_fiber_ids = _project_scope_from_org_nodes(snap.org_nodes, norm_project)

    # Scope org_nodes first without generation to determine project-owned batons consistently.
    base_nodes: list[dict[str, object]] = []
    for node in snap.org_nodes:
        nid = str(node["node_id"])
        if norm_baton is not None and node.get("baton") != norm_baton and nid != f"baton:{norm_baton}":
            continue
        if norm_project is not None and nid not in proj_node_ids:
            continue
        base_nodes.append(node)

    if norm_project is not None:
        scoped_baton_names = {
            str(n["baton"])
            for n in base_nodes
            if n.get("source") == "baton" and n.get("baton") is not None
        }
    elif norm_baton is not None:
        scoped_baton_names = {norm_baton}
    else:
        scoped_baton_names = {str(b["name"]) for b in snap.coordinator_batons} | {
            str(h["name"]) for h in snap.handoffs
        }

    if norm_generation is not None:
        scoped_nodes = [
            node
            for node in base_nodes
            if node.get("source") == "baton"
            and node.get("baton") is not None
            and baton_gens.get(str(node["baton"])) == norm_generation
        ]
    else:
        scoped_nodes = base_nodes

    scoped_events: list[dict[str, object]] = []
    for ev in all_events:
        if norm_baton is not None and ev.get("baton") != norm_baton:
            continue
        if norm_project is not None:
            nid = ev.get("node_id")
            if not (
                (nid is not None and str(nid) in proj_node_ids)
                or str(ev["fiber_id"]) in proj_fiber_ids
                or _detail_project(ev.get("detail_json")) == norm_project
            ):
                continue
        if norm_generation is not None and ev.get("baton_generation") != norm_generation:
            continue
        scoped_events.append(ev)

    scoped_handoffs = [
        h
        for h in snap.handoffs
        if str(h["name"]) in scoped_baton_names
        and (norm_generation is None or h.get("generation") == norm_generation)
    ]

    scoped_node_ids = {str(n["node_id"]) for n in scoped_nodes} | {
        str(e["node_id"]) for e in scoped_events if e.get("node_id") is not None
    }
    scoped_fiber_ids = {
        str(n["fiber_id"]) for n in scoped_nodes if n.get("fiber_id") is not None
    } | {str(e["fiber_id"]) for e in scoped_events if e.get("fiber_id") is not None}

    has_any_filter = (
        norm_baton is not None or norm_project is not None or norm_generation is not None
    )
    if not has_any_filter:
        scoped_claims = list(all_claims)
    else:
        fiber_windows: dict[str, list[tuple[datetime, int]]] = {}
        first_is_backfill: set[str] = set()
        if norm_generation is not None:
            fiber_windows, first_is_backfill = _build_fiber_generation_windows(all_events)
        scoped_claims = []
        for claim in all_claims:
            cid_node = claim.get("node_id")
            cid_fiber = str(claim["fiber_id"])
            if norm_project is not None:
                c_proj = claim.get("project")
                if c_proj is not None:
                    if c_proj != norm_project:
                        continue
                elif not (
                    (cid_node is not None and str(cid_node) in proj_node_ids)
                    or cid_fiber in proj_fiber_ids
                ):
                    continue
            if norm_baton is not None or norm_generation is not None:
                if not (
                    (cid_node is not None and str(cid_node) in scoped_node_ids)
                    or cid_fiber in scoped_fiber_ids
                ):
                    continue
            if norm_generation is not None:
                if (
                    _claim_baton_generation(claim, fiber_windows, first_is_backfill)
                    != norm_generation
                ):
                    continue
            scoped_claims.append(claim)

    scoped_claim_ids = {str(c["claim_id"]) for c in scoped_claims}
    scoped_outcomes = [o for o in all_outcomes if str(o["claim_id"]) in scoped_claim_ids]

    # 1. Structure residuals.
    total_events = len(scoped_events)
    allowed_events = sum(1 for ev in scoped_events if ev.get("conformance") == "allowed")
    violation_events = sum(1 for ev in scoped_events if ev.get("conformance") == "violation")
    by_anomaly_code: dict[str, int] = {}
    for ev in scoped_events:
        if ev.get("conformance") == "violation" and ev.get("anomaly_code") is not None:
            code = str(ev["anomaly_code"])
            by_anomaly_code[code] = by_anomaly_code.get(code, 0) + 1

    dead_pid_nodes: list[dict[str, object]] = []
    for node in sorted(scoped_nodes, key=lambda n: str(n["node_id"])):
        raw_pid = node.get("pid")
        if node.get("status") not in ("active", "waiting"):
            continue
        if type(raw_pid) is not int or raw_pid < 1:
            continue
        if not process.is_pid_alive(raw_pid):
            dead_pid_nodes.append(
                {
                    "node_id": node["node_id"],
                    "fiber_id": node.get("fiber_id"),
                    "pid": raw_pid,
                    "status": node["status"],
                    "role": node["role"],
                    "host": node.get("host"),
                    "label": node.get("label"),
                    "project": node.get("project"),
                }
            )

    # 2. Cost residuals.
    # Walk unfiltered per-fiber history first so filtered views (such as --generation) preserve
    # the preceding status, role, tier, and host before attributing scoped step intervals.
    scoped_event_seqs = {int(ev["seq"]) for ev in scoped_events}
    events_by_fiber: dict[str, list[dict[str, object]]] = {}
    for ev in all_events:
        events_by_fiber.setdefault(str(ev["fiber_id"]), []).append(ev)

    total_active_seconds = 0.0
    total_waiting_seconds = 0.0
    by_tier: dict[str, dict[str, float]] = {}
    by_role: dict[str, dict[str, float]] = {}
    by_host: dict[str, dict[str, float]] = {}
    for fiber_events in events_by_fiber.values():
        prev_status: str | None = None
        prev_role: str | None = None
        prev_tier: int | None = None
        prev_host: str | None = None
        for ev in fiber_events:
            raw_step = ev.get("step_wall_seconds")
            node = all_nodes.get(str(ev["node_id"])) if ev.get("node_id") is not None else None
            if (
                int(ev["seq"]) in scoped_event_seqs
                and isinstance(raw_step, (int, float))
                and not isinstance(raw_step, bool)
                and raw_step >= 0.0
            ):
                effective_from = (
                    ev.get("from_status") if ev.get("from_status") is not None else prev_status
                )
                if effective_from in ("active", "waiting"):
                    step = float(raw_step)
                    bucket_field = (
                        "active_seconds" if effective_from == "active" else "waiting_seconds"
                    )
                    if effective_from == "active":
                        total_active_seconds += step
                    else:
                        total_waiting_seconds += step
                    eff_role = (
                        ev.get("from_role")
                        or prev_role
                        or ev.get("to_role")
                        or (node.get("role") if node is not None else None)
                    )
                    eff_kind = str(
                        ev.get("fiber_kind")
                        or (node.get("fiber_kind") if node is not None else "delegated")
                    )
                    if ev.get("from_role") is not None:
                        eff_tier = role_tier(str(ev["from_role"]), fiber_kind=eff_kind)
                    elif prev_tier is not None:
                        eff_tier = prev_tier
                    else:
                        eff_tier = role_tier(
                            str(eff_role) if eff_role is not None else None, fiber_kind=eff_kind
                        )
                    if eff_tier is None and ev.get("tier") is not None:
                        eff_tier = int(ev["tier"])
                    eff_host = (
                        prev_host
                        or _detail_from_host(ev.get("detail_json"))
                        or ev.get("host")
                        or (node.get("host") if node is not None else None)
                    )
                    _add_duration_bucket(
                        by_tier, str(eff_tier) if eff_tier is not None else "unknown", bucket_field, step
                    )
                    _add_duration_bucket(
                        by_role, str(eff_role) if eff_role is not None else "unknown", bucket_field, step
                    )
                    _add_duration_bucket(
                        by_host, str(eff_host) if eff_host is not None else "unknown", bucket_field, step
                    )
            if ev.get("to_status") is not None:
                prev_status = str(ev["to_status"])
            if ev.get("to_role") is not None:
                prev_role = str(ev["to_role"])
            if ev.get("tier") is not None:
                prev_tier = int(ev["tier"])
            elif prev_role is not None:
                prev_tier = role_tier(
                    prev_role, fiber_kind=str(ev.get("fiber_kind") or "delegated")
                )
            if ev.get("host") is not None:
                prev_host = str(ev["host"])

    terminal_counts = {st: 0 for st in ("done", "failed", "released")}
    for node in scoped_nodes:
        st = str(node["status"])
        if st in TERMINAL_ORG_STATUSES:
            terminal_counts[st] += 1

    by_trigger: dict[str, int] = {}
    for h in scoped_handoffs:
        trig = str(h.get("trigger") or "unknown")
        by_trigger[trig] = by_trigger.get(trig, 0) + 1
    total_handoffs = len(scoped_handoffs)
    low_credit_handoffs = by_trigger.get("low-credit", 0)

    # 3. Calibration residuals.
    total_claims = len(scoped_claims)
    scored_claims = len(scoped_outcomes)
    pending_claims = total_claims - scored_claims
    if scored_claims > 0:
        cal = sum(float(o["calibration_error"]) for o in scoped_outcomes) / scored_claims
        bias = sum(float(o["residual"]) for o in scoped_outcomes) / scored_claims
        flips = sum(int(o["flip"]) for o in scoped_outcomes)
        flip_rate = flips / scored_claims
    else:
        cal = None
        bias = None
        flips = 0
        flip_rate = 0.0

    return {
        "format": "portula-audit-v1",
        "capture_root": str(store.roots.capture_root),
        "state_root": str(store.roots.state_root),
        "filters": {
            "baton": norm_baton,
            "project": norm_project,
            "generation": norm_generation,
        },
        "structure_residuals": {
            "total_events": total_events,
            "allowed_events": allowed_events,
            "violation_events": violation_events,
            "violation_rate": (violation_events / total_events) if total_events > 0 else 0.0,
            "by_anomaly_code": dict(sorted(by_anomaly_code.items())),
            "stale_dead_pid": {
                "count": len(dead_pid_nodes),
                "nodes": dead_pid_nodes,
            },
        },
        "cost_residuals": {
            "active_seconds": total_active_seconds,
            "waiting_seconds": total_waiting_seconds,
            "by_tier": dict(sorted(by_tier.items())),
            "by_role": dict(sorted(by_role.items())),
            "by_host": dict(sorted(by_host.items())),
            "terminal_outcomes": {
                **terminal_counts,
                "total": sum(terminal_counts.values()),
            },
            "handoffs": {
                "total": total_handoffs,
                "low_credit": low_credit_handoffs,
                "low_credit_rate": (low_credit_handoffs / total_handoffs) if total_handoffs > 0 else 0.0,
                "by_trigger": dict(sorted(by_trigger.items())),
            },
        },
        "calibration_residuals": {
            "total_claims": total_claims,
            "scored_claims": scored_claims,
            "pending_claims": pending_claims,
            "cal": cal,
            "bias": bias,
            "flips": flips,
            "flip_rate": flip_rate,
        },
    }


def _format_duration_breakdown(label: str, buckets: Mapping[str, Mapping[str, float]]) -> str:
    if not buckets:
        return f"  {label}: (none)"
    parts = [
        f"{key}(active={vals['active_seconds']:g}s,waiting={vals['waiting_seconds']:g}s)"
        for key, vals in buckets.items()
    ]
    return f"  {label}: " + " ".join(parts)


def render_org_audit(audit: Mapping[str, object]) -> str:
    """Render a scannable text summary for ``portula org audit``."""
    struct = audit["structure_residuals"]
    cost = audit["cost_residuals"]
    cal = audit["calibration_residuals"]
    assert isinstance(struct, Mapping) and isinstance(cost, Mapping) and isinstance(cal, Mapping)

    anomalies = struct["by_anomaly_code"]
    stale = struct["stale_dead_pid"]
    term = cost["terminal_outcomes"]
    handoffs = cost["handoffs"]
    assert (
        isinstance(anomalies, Mapping)
        and isinstance(stale, Mapping)
        and isinstance(term, Mapping)
        and isinstance(handoffs, Mapping)
    )
    anomaly_str = ", ".join(f"{k}={v}" for k, v in anomalies.items()) if anomalies else "(none)"
    lines = [
        "portula org audit",
        (
            f"structure_residuals: total={struct['total_events']} allowed={struct['allowed_events']} "
            f"violation={struct['violation_events']} rate={float(struct['violation_rate']) * 100:.1f}%"
        ),
        f"  anomalies: {anomaly_str}",
        f"  stale_dead_pid: {stale['count']}",
    ]
    dead_nodes = stale["nodes"]
    assert isinstance(dead_nodes, list)
    for node in dead_nodes:
        assert isinstance(node, Mapping)
        bits = [
            f"    {node['node_id']}",
            f"pid={node['pid']}",
            f"status={node['status']}",
            f"role={node['role']}",
        ]
        if node.get("host") is not None:
            bits.append(f"host={node['host']}")
        if node.get("project") is not None:
            bits.append(f"project={node['project']}")
        if node.get("label"):
            bits.append(f'label="{_clean_single_line(node["label"])}"')
        lines.append(" ".join(bits))

    lines.append(
        f"cost_residuals: active={float(cost['active_seconds']):g}s waiting={float(cost['waiting_seconds']):g}s"
    )
    lines.append(_format_duration_breakdown("by_tier", cost["by_tier"]))  # type: ignore[arg-type]
    lines.append(_format_duration_breakdown("by_role", cost["by_role"]))  # type: ignore[arg-type]
    lines.append(_format_duration_breakdown("by_host", cost["by_host"]))  # type: ignore[arg-type]
    lines.append(
        f"  terminal_outcomes: done={term['done']} failed={term['failed']} "
        f"released={term['released']} (total={term['total']})"
    )
    lines.append(
        f"  handoffs: total={handoffs['total']} low_credit={handoffs['low_credit']} "
        f"rate={float(handoffs['low_credit_rate']) * 100:.1f}%"
    )
    cal_str = "—" if cal["cal"] is None else f"{float(cal['cal']):.4f}"
    bias_str = "—" if cal["bias"] is None else f"{float(cal['bias']):+.4f}"
    lines.append(
        f"calibration_residuals: scored={cal['scored_claims']} pending={cal['pending_claims']} "
        f"cal={cal_str} bias={bias_str} flips={cal['flips']} "
        f"(rate={float(cal['flip_rate']) * 100:.1f}%)"
    )
    return "\n".join(lines) + "\n"


__all__ = [
    "DEFAULT_MOBILE_WIDTH",
    "MIN_MOBILE_WIDTH",
    "MOBILE_ROLE_SHORT",
    "STATUS_GLYPHS",
    "build_org_audit",
    "build_org_events_view",
    "build_org_view",
    "build_project_view",
    "escape_mermaid_text",
    "format_age",
    "format_org_node_result_text",
    "org_done",
    "org_register",
    "org_update",
    "render_org_audit",
    "render_org_events",
    "render_org_markdown",
    "render_org_mermaid",
    "render_org_mobile",
    "render_org_tree",
    "resolve_org_output_format",
    "validate_mobile_width",
]
