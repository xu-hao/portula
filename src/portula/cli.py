"""Command-line interface for the ``portula`` coordinator runtime.

Every command but ``portula tui`` imports the standard library only.
"""

import argparse
from collections.abc import Mapping, Sequence
import json
import math
import os
from pathlib import Path
import sys
from typing import TextIO

from . import __version__, mux
from .config import Config, load_config
from .coord import (
    coord_attach,
    coord_start,
    handoff_check,
    handoff_execute,
    handoff_release,
    load_env_snapshot,
    old_store_notices,
    pane_owned_env,
    resolve_baton_name,
    run_coord_loop,
)
from .files import refuse_symlink
from .hooks import HOOK_EVENTS, run_hook
from .mux import TMUX_BACKEND, ZELLIJ_ORG_COMMAND
from .org import (
    build_org_audit,
    build_org_events_view,
    build_org_view,
    format_org_node_result_text,
    org_done,
    org_register,
    org_update,
    render_org_audit,
    render_org_events,
    render_org_markdown,
    render_org_mermaid,
    render_org_mobile,
    render_org_tree,
    resolve_org_output_format,
    validate_mobile_width,
)
from .quota import RULE_HOST_LIMIT
from .state import expand_home
from .store import BatonStore
from .work_tree import check_ownership
from .validation import (
    COORDINATOR_ROLES,
    DEFAULT_BATON_NAME,
    HOSTS,
    ORG_FORMATS,
    ORG_NODE_STATUSES,
    ORG_OUTCOMES,
    ORG_REGISTER_FIBER_KINDS,
    ROLES,
    PortulaError,
    normalize_baton_name,
)

_NAME_HELP = f"Baton name (default: this coordinator's own, else {DEFAULT_BATON_NAME})."


def _make_common_parent() -> argparse.ArgumentParser:
    parent = argparse.ArgumentParser(add_help=False)
    parent.add_argument(
        "--config",
        dest="config",
        default=argparse.SUPPRESS,
        metavar="PATH",
        help="Use this portula.toml (or pyproject.toml with [tool.portula]) instead of the user's.",
    )
    parent.add_argument(
        "--state-dir",
        dest="state_dir",
        default=argparse.SUPPRESS,
        metavar="PATH",
        help="Override the state directory (default: ${XDG_STATE_HOME:-~/.local/state}/portula).",
    )
    parent.add_argument(
        "--now",
        dest="now",
        default=argparse.SUPPRESS,
        metavar="ISO_UTC",
        help="Override current UTC timestamp (ISO-8601 with timezone).",
    )
    parent.add_argument(
        "--json",
        dest="as_json",
        action="store_true",
        default=argparse.SUPPRESS,
        help="Emit machine-readable JSON on stdout.",
    )
    return parent


def _make_org_tree_parent() -> argparse.ArgumentParser:
    parent = argparse.ArgumentParser(add_help=False)
    parent.add_argument(
        "--baton",
        dest="baton",
        default=argparse.SUPPRESS,
        help="Scope the org hierarchy to this baton's subtree.",
    )
    parent.add_argument(
        "--project",
        default=argparse.SUPPRESS,
        metavar="PROJECT",
        help="Filter by project, keeping connecting ancestors within the baton scope.",
    )
    parent.add_argument(
        "--all",
        dest="include_all",
        action="store_true",
        default=argparse.SUPPRESS,
        help="Include finished and released nodes alongside active and waiting ones.",
    )
    parent.add_argument(
        "--probes",
        dest="include_probes",
        action="store_true",
        default=argparse.SUPPRESS,
        help="Include stateless probe fibers alongside delegated nodes.",
    )
    parent.add_argument(
        "--format",
        dest="org_format",
        choices=ORG_FORMATS,
        default=argparse.SUPPRESS,
        help="Output renderer (tree for terminals; mobile, markdown, or mermaid for chat/Claude Mobile; json).",
    )
    parent.add_argument(
        "--width",
        dest="width",
        type=int,
        default=argparse.SUPPRESS,
        metavar="COLS",
        help="Maximum line width for --format mobile (default: 40, minimum: 28).",
    )
    return parent


def build_parser() -> argparse.ArgumentParser:
    """Build the ``portula`` top-level argument parser."""
    common = _make_common_parent()
    parser = argparse.ArgumentParser(
        prog="portula",
        description="Keep one agent coordinator going across Codex, Claude Code, and Antigravity.",
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"portula {__version__}",
    )
    parser.add_argument("--config", default=None, metavar="PATH", help=argparse.SUPPRESS)
    parser.add_argument("--state-dir", default=None, metavar="PATH", help=argparse.SUPPRESS)
    parser.add_argument("--now", default=None, metavar="ISO_UTC", help=argparse.SUPPRESS)
    parser.add_argument("--json", dest="as_json", action="store_true", default=False, help=argparse.SUPPRESS)

    subparsers = parser.add_subparsers(dest="command", required=True)

    # portula config show
    config_parser = subparsers.add_parser(
        "config",
        parents=[common],
        help="Inspect the resolved portula configuration.",
    )
    config_sub = config_parser.add_subparsers(dest="config_command", required=True)
    config_sub.add_parser(
        "show",
        parents=[common],
        help="Show the resolved state directory and [coord] settings.",
    )

    # portula status
    subparsers.add_parser(
        "status",
        parents=[common],
        help="Summarize coordinator sessions, batons, and the handoff log.",
    )

    recovery = subparsers.add_parser("recover", parents=[common], help="Reconcile detached assignments.")
    operations = recovery.add_subparsers(dest="operation", required=True)
    track = operations.add_parser("track", parents=[common], help="Bind a live assignment to its authorized route.")
    track.add_argument("node", nargs="?", help="Delegate ID, or resolve the launch hook by ancestry.")
    track.add_argument("--route", required=True)
    track.add_argument("--pid", required=True, type=int)
    track.add_argument("--task", required=True)
    track.add_argument("--checkpoint", required=True)
    track.add_argument("--registry", help="Private portfolio JSON containing this project's charter.")
    ruling = track.add_mutually_exclusive_group()
    ruling.add_argument("--pending-question", help="Persist the unanswered owner question.")
    ruling.add_argument("--answered", action="store_true", help="Record an explicit ruling on this pending question.")
    track.add_argument("--watch", action="store_true", help="Start a detached exit watcher.")
    for operation in ("scan", "watch", "status", "arm", "wait"):
        operations.add_parser(operation, parents=[common])
    stop = operations.add_parser("stop", parents=[common])
    stop.add_argument("node")

    # portula coord
    coord_parser = subparsers.add_parser(
        "coord",
        parents=[common],
        help="Start or re-attach a single-baton coordinator in an isolated session (needs tmux, or Zellij on Windows).",
    )
    coord_parser.add_argument("--host", choices=HOSTS, default=None, help="Explicit host to launch.")
    coord_parser.add_argument(
        "--name",
        default=None,
        help=_NAME_HELP,
    )
    coord_parser.add_argument(
        "--parent",
        default=None,
        metavar="BATON",
        help="Optional parent baton name in a multi-layer hierarchy.",
    )
    coord_parser.add_argument(
        "--role",
        default=None,
        help="Role of a new baton (" + ", ".join(COORDINATOR_ROLES) + "); default: "
        "portfolio-coordinator, or one layer below --parent.",
    )
    coord_parser.add_argument("--prompt", default=None, help="Optional initial prompt for a new baton.")
    coord_parser.add_argument(
        "--no-attach",
        action="store_true",
        default=False,
        help="Start the coordinator's tmux or Zellij session detached without attaching this terminal.",
    )
    coord_parser.add_argument(
        "--force-new",
        action="store_true",
        default=False,
        help="Override any existing active/pending baton of this name.",
    )

    # portula attach
    attach_parser = subparsers.add_parser(
        "attach",
        parents=[common],
        help="Attach to the coordinator's tmux session (Zellij on Windows), recreating it from the persisted baton if needed.",
    )
    attach_parser.add_argument(
        "--name",
        default=None,
        help=_NAME_HELP,
    )
    attach_parser.add_argument(
        "--no-loop",
        action="store_true",
        default=False,
        help="When (re)creating the tmux or Zellij session, exit after the current TUI instead of switching across handoffs.",
    )
    attach_parser.add_argument(
        "--print-command",
        action="store_true",
        default=False,
        help=(
            "Print the resolved attach command (`tmux -L <socket> attach-session -t =<session>`, or a "
            "PowerShell line for Zellij on Windows) without launching."
        ),
    )

    # portula _coord-run (internal: the coordinator loop executed inside the tmux pane)
    coord_run_parser = subparsers.add_parser("_coord-run", parents=[common])
    coord_run_parser.add_argument("--name", default=None)
    coord_run_parser.add_argument("--no-loop", action="store_true", default=False)
    coord_run_parser.add_argument("--tmux-socket", default=None)
    coord_run_parser.add_argument("--tmux-session", default=None)
    coord_run_parser.add_argument("--mux-backend", choices=("tmux", "zellij"), default=None)
    coord_run_parser.add_argument("--mux-session", default=None)
    coord_run_parser.add_argument("--cwd", default=None)
    coord_run_parser.add_argument("--env-file", default=None)

    # portula _org-pane (internal: the org-chart pane `Ctrl+] o` opens in a Zellij session)
    org_pane_parser = subparsers.add_parser(ZELLIJ_ORG_COMMAND, parents=[common])
    org_pane_parser.add_argument("--mux-session", required=True)

    # portula handoff
    handoff_parser = subparsers.add_parser(
        "handoff",
        parents=[common],
        help="Check quota thresholds, transfer the coordinator baton, or release it.",
    )
    handoff_mode = handoff_parser.add_mutually_exclusive_group(required=True)
    handoff_mode.add_argument(
        "--check",
        action="store_true",
        default=False,
        help="Run a read-only quota, hysteresis, and cooldown check.",
    )
    handoff_mode.add_argument(
        "--release",
        action="store_true",
        default=False,
        help="Release the active coordinator baton when its work is finished.",
    )
    handoff_mode.add_argument(
        "--to",
        choices=HOSTS,
        default=None,
        help="Explicitly transfer the baton to this host (no quota dependency).",
    )
    handoff_mode.add_argument(
        "--auto",
        action="store_true",
        default=False,
        help="Automatically transfer the baton when active host credit is low and a target meets hysteresis.",
    )
    handoff_parser.add_argument(
        "--name",
        default=None,
        help=_NAME_HELP,
    )
    prompt_group = handoff_parser.add_mutually_exclusive_group()
    prompt_group.add_argument("--prompt", default=None, help="Short successor prompt text.")
    prompt_group.add_argument(
        "--prompt-file",
        default=None,
        metavar="PATH",
        help="Read the short successor prompt from a UTF-8 file.",
    )
    handoff_parser.add_argument("--reason", default=None, help="Human-readable handoff or release reason.")
    handoff_parser.add_argument(
        "--expected-generation",
        type=int,
        default=None,
        metavar="N",
        help="Compare-and-swap expected baton generation.",
    )
    handoff_parser.add_argument(
        "--resume-session-id",
        default=None,
        metavar="ID",
        help="Existing target session/thread ID to resume or queue onto.",
    )
    handoff_parser.add_argument(
        "--pre-create",
        action="store_true",
        default=False,
        help="Pre-create or wake the target session before exiting when supported by the target host.",
    )
    handoff_parser.add_argument(
        "--force",
        action="store_true",
        default=False,
        help="Bypass cooldown and hysteresis thresholds on --auto / --check.",
    )

    # portula org [tree|register|update|done]
    org_tree_common = _make_org_tree_parent()
    org_parser = subparsers.add_parser(
        "org",
        parents=[common, org_tree_common],
        help="Inspect or update the multi-layer coordinator and worker org hierarchy.",
    )
    org_parser.set_defaults(
        org_command=None,
        baton=None,
        project=None,
        include_all=False,
        include_probes=False,
        org_format=None,
        width=None,
    )
    org_sub = org_parser.add_subparsers(dest="org_command", required=False)
    org_sub.add_parser(
        "tree",
        parents=[common, org_tree_common],
        help="Render the coordinator and worker org chart (terminal tree, mobile card, markdown, mermaid, or JSON).",
    )

    org_register_parser = org_sub.add_parser(
        "register",
        parents=[common],
        help="Register or update an explicit coordinator or worker node in org_nodes.",
    )
    org_register_parser.add_argument(
        "--role",
        required=True,
        help="Node role (" + ", ".join(ROLES) + ").",
    )
    org_register_parser.add_argument("--id", dest="node_id", default=None, metavar="NODE_ID", help="Explicit node ID.")
    org_register_parser.add_argument(
        "--parent",
        dest="parent_node_id",
        default=None,
        metavar="NODE_ID",
        help="Parent node ID (default: PORTULA_PARENT_NODE, else baton:<name> when managed).",
    )
    org_register_parser.add_argument(
        "--baton",
        dest="baton",
        default=argparse.SUPPRESS,
        help="Associated baton name (inherited from parent or environment when omitted).",
    )
    org_register_parser.add_argument("--host", choices=HOSTS, default=None, help="Host client identifier.")
    org_register_parser.add_argument("--session-id", dest="session_id", default=None, metavar="ID", help="Host session ID.")
    org_register_parser.add_argument("--agent-id", dest="agent_id", default=None, metavar="ID", help="Subagent ID.")
    org_register_parser.add_argument("--pid", type=int, default=None, metavar="PID", help="OS process ID.")
    org_register_parser.add_argument("--label", default=None, metavar="TEXT", help="Human-readable task or ticket label.")
    org_register_parser.add_argument(
        "--project",
        default=argparse.SUPPRESS,
        metavar="PROJECT",
        help="Project identifier (default: PORTULA_PROJECT, else inherit the parent's project).",
    )
    org_register_parser.add_argument(
        "--status",
        choices=ORG_NODE_STATUSES,
        default="active",
        help="Initial node status (default: active).",
    )
    org_register_parser.add_argument(
        "--kind",
        dest="fiber_kind",
        choices=ORG_REGISTER_FIBER_KINDS,
        default=None,
        help="Fiber kind (delegated or probe; default: delegated).",
    )

    org_update_parser = org_sub.add_parser(
        "update",
        parents=[common],
        help="Update status, label, parent, role, baton, or project on an existing org node.",
    )
    org_update_parser.add_argument("node_id", metavar="NODE_ID", help="Existing org node ID to update.")
    org_update_parser.add_argument("--status", choices=ORG_NODE_STATUSES, default=None, help="Updated node status.")
    org_update_parser.add_argument("--label", default=None, metavar="TEXT", help="Updated human-readable label.")
    org_parent_group = org_update_parser.add_mutually_exclusive_group()
    org_parent_group.add_argument(
        "--parent",
        dest="parent_node_id",
        default=None,
        metavar="NODE_ID",
        help="New parent node ID (cycle-checked).",
    )
    org_parent_group.add_argument(
        "--clear-parent",
        action="store_true",
        default=False,
        help="Detach this node from its parent so it becomes a top-level root.",
    )
    org_update_parser.add_argument("--role", default=None, help="Updated role (" + ", ".join(ROLES) + ").")
    org_update_parser.add_argument(
        "--baton",
        dest="baton",
        default=argparse.SUPPRESS,
        help="Updated baton name.",
    )
    org_project_group = org_update_parser.add_mutually_exclusive_group()
    org_project_group.add_argument(
        "--project", default=argparse.SUPPRESS, metavar="PROJECT", help="Updated project identifier.",
    )
    org_project_group.add_argument(
        "--clear-project", action="store_true", help="Clear this node's project assignment.",
    )
    org_update_parser.add_argument(
        "--outcome",
        choices=ORG_OUTCOMES,
        default=None,
        help="How the project ended at this finished coordinator node, whose finish time stays.",
    )

    org_done_parser = org_sub.add_parser(
        "done",
        parents=[common],
        help="Mark an existing delegated org node (and optional subtree) done or failed.",
    )
    org_done_parser.add_argument("node_id", metavar="NODE_ID", help="Existing org node ID to finish.")
    org_done_parser.add_argument(
        "--failed",
        action="store_true",
        default=False,
        help="Mark the node (and any recursively finished descendants) as failed instead of done.",
    )
    org_done_parser.add_argument("--label", default=None, metavar="TEXT", help="Optional final label.")
    org_done_parser.add_argument(
        "--outcome",
        choices=ORG_OUTCOMES,
        default=None,
        help="How the project ended at this coordinator node (not recorded on its descendants).",
    )
    org_done_parser.add_argument(
        "--recursive",
        action="store_true",
        default=False,
        help="Also finish active and waiting non-baton descendant nodes in this subtree.",
    )

    org_events_parser = org_sub.add_parser(
        "events",
        parents=[common],
        help="Read the append-only causal ledger event stream without modifying the store.",
    )
    org_events_parser.add_argument("--baton", default=None, help="Filter by baton name.")
    org_events_parser.add_argument("--project", default=None, metavar="PROJECT", help="Filter by project.")
    org_events_parser.add_argument("--node", dest="node_id", default=None, metavar="NODE_ID", help="Filter by node ID.")
    org_events_parser.add_argument("--fiber", dest="fiber_id", default=None, metavar="FIBER_ID", help="Filter by fiber ID.")
    org_events_parser.add_argument(
        "--since-seq", dest="since_seq", type=int, default=None, metavar="N",
        help="Return events strictly after sequence number N (non-negative integer).",
    )
    org_events_parser.add_argument(
        "--limit", dest="limit", type=int, default=None, metavar="K",
        help="Return at most K matching events (integer >= 1).",
    )
    org_events_parser.add_argument(
        "--violations", action="store_true", default=False,
        help="Include only events with conformance = 'violation'.",
    )

    ownership = org_sub.add_parser(
        "check-ownership", parents=[common], help="Compare tracker ancestry with an org event export."
    )
    ownership.add_argument("--tracker", required=True, metavar="PATH", help="Tracker snapshot JSON.")
    ownership.add_argument("--events", required=True, metavar="PATH", help="Complete org events --json export.")

    org_audit_parser = org_sub.add_parser(
        "audit",
        parents=[common],
        help="Summarize structure, cost, and calibration residuals without modifying the store.",
    )
    org_audit_parser.add_argument("--baton", default=None, help="Scope audit to this baton.")
    org_audit_parser.add_argument("--project", default=None, metavar="PROJECT", help="Scope audit to this project.")
    org_audit_parser.add_argument(
        "--generation", dest="generation", type=int, default=None, metavar="N",
        help="Scope audit to baton generation N (integer >= 1).",
    )

    # portula tui
    tui_parser = subparsers.add_parser(
        "tui",
        parents=[common],
        help="Browse the live org chart and the coordinator batons in an interactive terminal view.",
    )
    tui_parser.add_argument(
        "--baton",
        default=None,
        help="Start with the view scoped to this baton's subtree.",
    )
    tui_parser.add_argument(
        "--refresh-interval",
        type=float,
        default=1.0,
        metavar="SECONDS",
        help="Seconds between reads of the store (default: 1).",
    )

    # portula hook
    hook_parser = subparsers.add_parser(
        "hook",
        parents=[common],
        help="Read a host session-start or pre-invocation hook payload from stdin and emit host-native JSON.",
    )
    hook_parser.add_argument(
        "hook_event",
        choices=HOOK_EVENTS,
        metavar="EVENT",
        help="Lifecycle hook event (" + ", ".join(HOOK_EVENTS) + ").",
    )
    hook_parser.add_argument(
        "--host",
        choices=HOSTS,
        default=None,
        help="Host agent identifier (inferred from payload when omitted).",
    )

    return parser


def _write_json(stream: TextIO, payload: Mapping[str, object]) -> None:
    stream.write(json.dumps(payload, indent=2, sort_keys=True) + "\n")


def _format_config_text(config: Config) -> str:
    data = config.to_dict()
    lines = [
        f"config_path: {data['config_path'] or '(none)'}",
        f"ignored_config_path: {data['ignored_config_path'] or '(none)'}",
        f"capture_root: {data['capture_root']}",
        f"state_root: {data['state_root']}",
    ]
    if config.coord.quota_cmd is None:
        quota_display = "(auto-detect: agr usage show --json)"
    elif len(config.coord.quota_cmd) == 0:
        quota_display = "[] (disabled)"
    else:
        quota_display = json.dumps(list(config.coord.quota_cmd))
    lines.extend(
        [
            "coord:",
            f"  quota_cmd = {quota_display}",
            f"  host_priority = {', '.join(config.coord.host_priority)}",
            f"  low_headroom_pct = {config.coord.low_headroom_pct} (only without agroute's limits)",
            f"  min_target_headroom_pct = {config.coord.min_target_headroom_pct} (only without agroute's limits)",
            f"  cooldown_seconds = {config.coord.cooldown_seconds}",
            f"  handoff_grace_seconds = {config.coord.handoff_grace_seconds}",
            f"  handoff_terminate_seconds = {config.coord.handoff_terminate_seconds}",
            f"  quota_stale_after_seconds = {config.coord.quota_stale_after_seconds}",
            f"  quota_probe_timeout_seconds = {config.coord.quota_probe_timeout_seconds}",
            f"  quota_check_seconds = {config.coord.quota_check_seconds}",
            f"  failover_min_interval_seconds = {config.coord.failover_min_interval_seconds}",
        ]
    )
    return "\n".join(lines) + "\n"


def _format_session_text(session: Mapping[str, object]) -> str:
    return f"{session['host']}:{session['session_id']} role={session['role']} status={session['status']}\n"


def _format_baton_text(baton: Mapping[str, object]) -> str:
    bits = [
        f"{baton['name']}",
        f"role={baton['role']}",
        f"gen={baton['generation']}",
        f"host={baton['host']}",
        f"status={baton['status']}",
        f"mode={baton['launch_mode']}",
    ]
    if baton.get("parent_name"):
        bits.append(f"parent={baton['parent_name']}")
    if baton["session_id"]:
        bits.append(f"session={baton['session_id']}")
    if baton["pending_prompt"]:
        bits.append("pending_prompt=yes")
    if baton["start_dir"]:
        bits.append(f"start_dir={baton['start_dir']}")
    return " ".join(bits) + "\n"


def _format_status_text(status: Mapping[str, object]) -> str:
    active_sessions = status["active_sessions"]
    historical_sessions = status["historical_sessions"]
    batons = status["coordinator_batons"]
    handoffs = status["handoffs"]
    damaged = status["damaged_batons"]
    assert isinstance(active_sessions, list)
    assert isinstance(historical_sessions, list)
    assert isinstance(batons, list)
    assert isinstance(handoffs, list)
    assert isinstance(damaged, list)

    lines = [
        f"capture_root: {status['capture_root']}",
        f"state_root: {status['state_root']}",
        f"coordinator_batons ({len(batons)}):",
    ]
    if batons:
        for b in batons:
            lines.append("  " + _format_baton_text(b).rstrip())
    else:
        lines.append("  (none)")
    if damaged:
        lines.append(f"damaged_batons ({len(damaged)}):")
        lines.extend(f"  {d['error']}" for d in damaged)
    lines.append(f"active_sessions ({len(active_sessions)}):")
    if active_sessions:
        for s in active_sessions:
            lines.append("  " + _format_session_text(s).rstrip())
    else:
        lines.append("  (none)")
    lines.append(f"historical_sessions: {len(historical_sessions)}")
    lines.append(f"handoffs: {len(handoffs)}")
    org_nodes = status.get("org_nodes", [])
    assert isinstance(org_nodes, list)
    active_org = sum(1 for n in org_nodes if isinstance(n, Mapping) and n.get("status") == "active")
    lines.append(f"org_nodes: {active_org} active, {len(org_nodes)} total")
    return "\n".join(lines) + "\n"


def _format_rule_lines(decided: Mapping[str, object]) -> list[str]:
    """Say which rule decided, and what a reader could otherwise miss about it."""
    rule = (
        "agroute's host limit (cutoff minus host reserve)"
        if decided["rule"] == RULE_HOST_LIMIT
        else "portula's own percentages (low_headroom_pct, min_target_headroom_pct): "
        "the quota command reports no agroute limits"
    )
    notices = decided["notices"]
    assert isinstance(notices, list)
    return [f"rule: {rule}", *(f"note: {notice}" for notice in notices)]


def _format_coord_text(result: Mapping[str, object]) -> str:
    baton = result.get("baton")
    if not result["attached"]:
        assert isinstance(baton, Mapping)
        plan = result["attach_plan"]
        tmux = result.get("tmux", result.get("mux"))
        assert isinstance(plan, Mapping) and isinstance(tmux, Mapping)
        state = "started" if tmux.get("started") else "already running"
        session = (
            f"tmux_session: {tmux['session']} (socket {tmux['socket']}, {state})"
            if "tmux" in result
            else f"zellij_session: {tmux['session']} (socket folder {tmux['socket_dir']}, {state})"
        )
        return "\n".join(
            [
                f"baton: {_format_baton_text(baton).rstrip()}",
                f"action: {result['action']}",
                session,
                f"host_command: {plan['command']}",
                f"attach_command: {tmux['attach_command']}",
                f"attach: {result['attach_hint']}",
                *(_format_rule_lines(result["quota_selection"]) if result["quota_selection"] else ()),
            ]
        ) + "\n"
    return _format_attach_exit_text(result)


def _format_attach_exit_text(result: Mapping[str, object]) -> str:
    baton = result.get("baton")
    hint = result.get("attach_hint")
    if baton is None or baton["status"] == "released":
        return f"Coordinator baton {result['name']!r} is released.\n"
    running = "running" if result.get("session_running") else "stopped"
    return (
        f"Coordinator baton {result['name']!r} remains {baton['status']} on "
        f"{baton['host']} (gen={baton['generation']}; {'zellij' if 'mux' in result else 'tmux'} "
        f"session {running}). Re-attach with: {hint}\n"
    )


def _format_wait(check: Mapping[str, object]) -> str:
    waiting = check["waiting"]
    assert isinstance(waiting, Mapping)
    return (
        f"agroute allows neither {check['active_host']} nor another host now; "
        f"portula keeps the baton on {check['active_host']}, {waiting['summary']}"
    )


def _format_handoff_check_text(result: Mapping[str, object]) -> str:
    lines = [
        f"baton: {result['name']} (gen={result['generation']}, host={result['active_host']})",
        f"decision: {result['decision']} (should_handoff={str(result['should_handoff']).lower()})",
        f"recommended_target: {result['recommended_target'] or '(none)'}",
        f"cooldown_remaining_seconds: {result['cooldown_remaining_seconds']}",
        *_format_rule_lines(result),
    ]
    if result["waiting"] is not None:
        lines.append(f"waiting: {_format_wait(result)}")
    lines.append("hosts:")
    hosts = result["hosts"]
    assert isinstance(hosts, Mapping)
    for host, info in hosts.items():
        assert isinstance(info, Mapping)
        headroom = (
            f"{info['effective_headroom_pct']}%"
            if info.get("effective_headroom_pct") is not None
            else "unknown"
        )
        role_tag = " [active]" if info.get("active") else (
            " [eligible]" if info.get("eligible_as_handoff_target") else ""
        )
        reasons = "; ".join(str(r) for r in info.get("reasons", []))
        lines.append(f"  {host}{role_tag}: headroom={headroom} ({reasons})")
    return "\n".join(lines) + "\n"


def _format_handoff_result_text(result: Mapping[str, object]) -> str:
    if not result["handed_off"]:
        baton = result["baton"]
        assert isinstance(baton, Mapping)
        lines = [
            f"No handoff performed ({result['status']}); baton remains active on "
            f"{baton['host']} (baton={result['name']}, gen={baton['generation']})."
        ]
        check = result["check"]
        assert isinstance(check, Mapping)
        if check["waiting"] is not None:
            lines.append(f"waiting: {_format_wait(check)}")
        if result["handoff_requested"]:
            lines.append(
                f"The request is kept. If the baton's pane loop is running, it looks again every "
                f"{result['check_again_seconds']:g} s and hands off by itself when its quota and cooldown checks allow it."
            )
        return "\n".join([*lines, *_format_rule_lines(check)]) + "\n"
    lines = [str(result["instructions"])]
    if result["check"] is not None:
        lines.extend(_format_rule_lines(result["check"]))
    if result.get("pre_create_skipped_reason"):
        lines.append(f"note: {result['pre_create_skipped_reason']}")
    return "\n".join(lines) + "\n"


def _read_prompt_file(raw_path: str, cwd: Path, env: Mapping[str, str]) -> str:
    text_path = raw_path.strip()
    if not text_path:
        raise PortulaError("--prompt-file: expected a non-empty path")
    candidate = cwd / expand_home(text_path, env)
    refuse_symlink(candidate, label="prompt-file")
    if not candidate.exists():
        raise PortulaError(f"--prompt-file: file not found: {candidate}")
    if not candidate.is_file():
        raise PortulaError(f"--prompt-file: expected a regular file: {candidate}")
    try:
        return candidate.read_text(encoding="utf-8")
    except (OSError, UnicodeError) as exc:
        raise PortulaError(f"--prompt-file: cannot read {candidate}: {exc}") from exc


def _working_directory(env: Mapping[str, str]) -> Path:
    """Keep the shell's logical cwd when it identifies the actual directory."""
    try:
        physical = Path.cwd()
    except OSError as exc:
        raise PortulaError(f"the current folder no longer exists or cannot be read: {exc}") from exc
    logical = Path(env.get("PWD", ""))
    if logical.is_absolute():
        try:
            if logical.samefile(physical):
                return logical
        except OSError:
            pass
    return physical


def main(
    argv: Sequence[str] | None = None,
    *,
    stdin: TextIO | None = None,
    stdout: TextIO | None = None,
    stderr: TextIO | None = None,
    env: Mapping[str, str] | None = None,
    cwd: Path | None = None,
) -> int:
    """Execute the ``portula`` CLI and return a POSIX exit status."""
    in_stream = sys.stdin if stdin is None else stdin
    out_stream = sys.stdout if stdout is None else stdout
    err_stream = sys.stderr if stderr is None else stderr
    env_map = os.environ if env is None else env

    parser = build_parser()
    try:
        args = parser.parse_args(list(argv) if argv is not None else None)
    except SystemExit as exc:
        code = exc.code
        return int(code) if isinstance(code, int) else 1

    try:
        if args.command == "_coord-run":
            # Before anything reads the environment or the working directory.
            if args.env_file is not None:
                env_map = load_env_snapshot(
                    Path(args.env_file), env_map, owned=pane_owned_env(args.mux_backend)
                )
            if args.cwd is not None:
                try:
                    os.chdir(args.cwd)
                except OSError as exc:
                    raise PortulaError(f"_coord-run: cannot enter {args.cwd}: {exc}") from exc
                env_map = {**env_map, "PWD": args.cwd}
                cwd = Path(args.cwd)
        start_dir = cwd if cwd is not None else _working_directory(env_map)
        if args.command == "org" and args.org_command == "check-ownership":
            result = check_ownership(start_dir / args.tracker, start_dir / args.events)
            if args.as_json:
                _write_json(out_stream, result)
            else:
                out_stream.write(f"Ownership verified: {len(result['epics'])} epic coordinators, "
                                 f"{len(result['pending'])} pending transfers.\n")
            return 0

        if args.command == "hook":
            raw_stdin = in_stream.read()
            out_payload = run_hook(
                args.hook_event,
                raw_stdin,
                host=args.host,
                config_path=args.config,
                state_dir=args.state_dir,
                now=args.now,
                cwd=start_dir,
                env=env_map,
            )
            _write_json(out_stream, out_payload)
            return 0

        config = load_config(
            start_dir=start_dir,
            config_path=args.config,
            state_dir=args.state_dir,
            env=env_map,
        )
        untouched = (
            args.command == "tui"
            or (args.command == "org" and args.org_command in ("events", "audit"))
        )
        store = BatonStore(config.roots, untouched=untouched, coord=config.coord)
        notices: list[str] = []
        if args.command in ("status", "coord", "attach", "handoff"):
            notices.extend(old_store_notices(config, env=env_map))
        if config.ignored_config_path is not None and args.config is None and args.command in (
            "config", "coord", "handoff",
        ):
            notices.append(
                f"{config.ignored_config_path} is not read: settings come from the user's "
                "portula.toml, or from the file given with --config"
            )
        for notice in notices:
            err_stream.write(f"portula: note: {notice}\n")

        if args.command == "config" and args.config_command == "show":
            if args.as_json:
                _write_json(out_stream, config.to_dict())
            else:
                out_stream.write(_format_config_text(config))
            return 0

        if args.command == "recover":
            from .recovery import recover
            recover(store, args, start_dir, env_map, out_stream)
            return 0

        if args.command == "status":
            status = {**store.status(), "notices": notices}
            if args.as_json:
                _write_json(out_stream, status)
            else:
                out_stream.write(_format_status_text(status))
            return 0

        if args.command == "org":
            subcmd = args.org_command
            if subcmd in (None, "tree"):
                fmt = resolve_org_output_format(args.org_format, as_json=args.as_json)
                width = validate_mobile_width(args.width) if (fmt == "mobile" or args.width is not None) else 40
                view = build_org_view(
                    store,
                    baton=args.baton,
                    project=args.project,
                    include_all=bool(args.include_all),
                    include_probes=bool(args.include_probes),
                    now=args.now,
                )
                if fmt == "json":
                    _write_json(out_stream, view)
                elif fmt == "tree":
                    out_stream.write(render_org_tree(view))
                elif fmt == "mobile":
                    out_stream.write(render_org_mobile(view, width=width))
                elif fmt == "markdown":
                    out_stream.write(render_org_markdown(view))
                elif fmt == "mermaid":
                    out_stream.write(render_org_mermaid(view))
                return 0

            if subcmd == "register":
                reg_result = org_register(
                    store,
                    role=args.role,
                    node_id=args.node_id,
                    parent_node_id=args.parent_node_id,
                    baton=args.baton,
                    project=args.project,
                    host=args.host,
                    session_id=args.session_id,
                    agent_id=args.agent_id,
                    pid=args.pid,
                    label=args.label,
                    status=args.status,
                    fiber_kind=args.fiber_kind,
                    env=env_map,
                    now=args.now,
                )
                if args.as_json:
                    _write_json(out_stream, reg_result)
                else:
                    out_stream.write(format_org_node_result_text(reg_result))
                return 0

            if subcmd == "update":
                upd_result = org_update(
                    store,
                    node_id=args.node_id,
                    status=args.status,
                    label=args.label,
                    parent_node_id=args.parent_node_id,
                    clear_parent=args.clear_parent,
                    role=args.role,
                    baton=args.baton,
                    project=args.project,
                    clear_project=args.clear_project,
                    outcome=args.outcome,
                    now=args.now,
                )
                if args.as_json:
                    _write_json(out_stream, upd_result)
                else:
                    out_stream.write(format_org_node_result_text(upd_result))
                return 0

            if subcmd == "done":
                done_result = org_done(
                    store,
                    node_id=args.node_id,
                    failed=args.failed,
                    label=args.label,
                    recursive=args.recursive,
                    outcome=args.outcome,
                    now=args.now,
                )
                if args.as_json:
                    _write_json(out_stream, done_result)
                else:
                    out_stream.write(format_org_node_result_text(done_result))
                return 0

            if subcmd == "events":
                events_view = build_org_events_view(
                    store,
                    baton=args.baton,
                    project=args.project,
                    node_id=args.node_id,
                    fiber_id=args.fiber_id,
                    since_seq=args.since_seq,
                    limit=args.limit,
                    violations=bool(args.violations),
                )
                if args.as_json:
                    _write_json(out_stream, events_view)
                else:
                    out_stream.write(render_org_events(events_view))
                return 0

            if subcmd == "audit":
                audit_view = build_org_audit(
                    store,
                    baton=args.baton,
                    project=args.project,
                    generation=args.generation,
                )
                if args.as_json:
                    _write_json(out_stream, audit_view)
                else:
                    out_stream.write(render_org_audit(audit_view))
                return 0

            raise PortulaError(f"unhandled org subcommand: {subcmd}")

        if args.command == "tui":
            if args.as_json:
                raise PortulaError(
                    "tui: the interactive view has no --json; use `portula org --json` or "
                    "`portula status --json`"
                )
            if not (math.isfinite(args.refresh_interval) and args.refresh_interval > 0):
                raise PortulaError("tui: --refresh-interval must be a number of seconds above 0")
            scope = (
                normalize_baton_name(args.baton, field="--baton")
                if args.baton is not None
                else None
            )
            # Textual is imported here only, so that no other command needs it.
            from . import tui

            return tui.run(
                store,
                env=env_map,
                baton=scope,
                refresh_interval=args.refresh_interval,
                now=args.now,
                stream=err_stream,
            )

        if args.command == ZELLIJ_ORG_COMMAND:
            return mux.ZELLIJ_BACKEND.org_pane(
                state_root=config.roots.state_root,
                session=args.mux_session,
                env=env_map,
                stdin=in_stream,
                stdout=out_stream,
            )

        name = resolve_baton_name(args.name, env=env_map)
        if args.command == "coord":
            result = coord_start(
                store=store,
                config=config,
                name=name,
                host=args.host,
                role=args.role,
                parent=args.parent,
                prompt=args.prompt,
                no_attach=args.no_attach,
                force_new=args.force_new,
                cwd=start_dir,
                env=env_map,
                now=args.now,
            )
            if args.as_json:
                _write_json(out_stream, result)
            else:
                out_stream.write(_format_coord_text(result))
            return 0

        if args.command == "attach":
            result = coord_attach(
                store=store,
                config=config,
                name=name,
                no_loop=args.no_loop,
                print_only=args.as_json or args.print_command,
                env=env_map,
            )
            if args.as_json:
                _write_json(out_stream, result)
            elif args.print_command:
                out_stream.write(f"{result['command']}\n")
            else:
                out_stream.write(_format_attach_exit_text(result))
            return 0

        if args.command == "_coord-run":
            tmux_target = None
            if args.mux_backend == "zellij":
                if args.mux_session is None:
                    raise PortulaError("_coord-run: --mux-backend zellij needs --mux-session")
                tmux_target = mux.ZELLIJ_BACKEND.resolve_target(
                    state_root=config.roots.state_root,
                    name=name,
                    env=env_map,
                    action="_coord-run",
                )
                if tmux_target.session != args.mux_session:
                    raise PortulaError("_coord-run: zellij session does not match the state root")
                mux.ZELLIJ_BACKEND.record_pane_identity(tmux_target, env_map)
            elif args.tmux_socket is not None and args.tmux_session is not None:
                tmux_target = TMUX_BACKEND.resolve_target(
                    state_root=config.roots.state_root,
                    name=name,
                    env=env_map,
                    action="_coord-run",
                )
                if (tmux_target.socket, tmux_target.session) != (args.tmux_socket, args.tmux_session):
                    raise PortulaError("_coord-run: tmux socket/session do not match the state root")
            result = run_coord_loop(
                store=store,
                config=config,
                name=name,
                env=env_map,
                loop=not args.no_loop,
                now=args.now,
                status_stream=err_stream,
                tmux_target=tmux_target,
            )
            if args.as_json:
                _write_json(out_stream, result)
            return 0

        if args.command == "handoff":
            if args.check:
                if any(
                    (
                        args.prompt is not None,
                        args.prompt_file is not None,
                        args.reason is not None,
                        args.resume_session_id is not None,
                        args.pre_create,
                    )
                ):
                    raise PortulaError(
                        "handoff --check: --prompt, --prompt-file, --reason, "
                        "--resume-session-id, and --pre-create are not allowed with --check"
                    )
                result = handoff_check(
                    store=store,
                    config=config,
                    name=name,
                    expected_generation=args.expected_generation,
                    force=args.force,
                    cwd=start_dir,
                    env=env_map,
                    now=args.now,
                )
                if args.as_json:
                    _write_json(out_stream, result)
                else:
                    out_stream.write(_format_handoff_check_text(result))
                return 0

            if args.release:
                if any(
                    (
                        args.prompt is not None,
                        args.prompt_file is not None,
                        args.resume_session_id is not None,
                        args.pre_create,
                        args.force,
                    )
                ):
                    raise PortulaError(
                        "handoff --release: --prompt, --prompt-file, --resume-session-id, "
                        "--pre-create, and --force are not allowed with --release"
                    )
                result = handoff_release(
                    store=store,
                    name=name,
                    expected_generation=args.expected_generation,
                    reason=args.reason,
                    env=env_map,
                    now=args.now,
                )
                if args.as_json:
                    _write_json(out_stream, result)
                else:
                    out_stream.write(
                        f"Released coordinator baton {result['name']!r} "
                        f"(gen={result['baton']['generation']}).\n"
                    )
                return 0

            prompt_text = (
                _read_prompt_file(args.prompt_file, start_dir, env_map)
                if args.prompt_file is not None
                else args.prompt
            )
            result = handoff_execute(
                store=store,
                config=config,
                name=name,
                to_host=args.to,
                auto=args.auto,
                prompt=prompt_text,
                reason=args.reason,
                expected_generation=args.expected_generation,
                resume_session_id=args.resume_session_id,
                pre_create=args.pre_create,
                force=args.force,
                cwd=start_dir,
                env=env_map,
                now=args.now,
            )
            if args.as_json:
                _write_json(out_stream, result)
            else:
                out_stream.write(_format_handoff_result_text(result))
            return 0

        raise PortulaError(f"unhandled command: {args.command}")
    except PortulaError as exc:
        err_stream.write(f"portula: {exc}\n")
        managed_pane = args.command == "_coord-run" and (
            args.tmux_socket is not None or args.mux_backend is not None
        )
        if managed_pane and in_stream.isatty():
            # Keep the managed pane open so the failure is readable before it closes.
            err_stream.write("Press Enter to close this portula coord pane.\n")
            err_stream.flush()
            in_stream.readline()
        return 1
