"""Command-line interface for the stdlib-only ``portula`` coordinator runtime."""

import argparse
from collections.abc import Mapping, Sequence
import json
import os
from pathlib import Path
import sys
from typing import TextIO

from . import __version__
from .config import Config, load_config
from .coord import (
    coord_attach,
    coord_start,
    handoff_check,
    handoff_execute,
    handoff_release,
    load_env_snapshot,
    old_store_notices,
    resolve_tmux_target,
    resolve_workstream,
    run_coord_loop,
)
from .files import refuse_symlink
from .hooks import HOOK_EVENTS, run_hook
from .state import expand_home
from .store import BatonStore
from .validation import HOSTS, PortulaError

_WORKSTREAM_HELP = "Workstream name (default: this coordinator's own, else the repository's name)."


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

    # portula coord
    coord_parser = subparsers.add_parser(
        "coord",
        parents=[common],
        help="Start or re-attach a single-baton coordinator in an isolated tmux session (tmux required).",
    )
    coord_parser.add_argument("--host", choices=HOSTS, default=None, help="Explicit host to launch.")
    coord_parser.add_argument(
        "--workstream",
        default=None,
        help=_WORKSTREAM_HELP,
    )
    coord_parser.add_argument("--prompt", default=None, help="Optional initial prompt for a new baton.")
    coord_parser.add_argument(
        "--no-attach",
        action="store_true",
        default=False,
        help="Start the coordinator tmux session detached without attaching this terminal.",
    )
    coord_parser.add_argument(
        "--force-new",
        action="store_true",
        default=False,
        help="Override any existing active/pending baton for this workstream.",
    )

    # portula attach
    attach_parser = subparsers.add_parser(
        "attach",
        parents=[common],
        help="Attach to the coordinator tmux session, recreating it from the persisted baton if needed.",
    )
    attach_parser.add_argument(
        "--workstream",
        default=None,
        help=_WORKSTREAM_HELP,
    )
    attach_parser.add_argument(
        "--no-loop",
        action="store_true",
        default=False,
        help="When (re)creating the tmux session, exit after the current TUI instead of switching across handoffs.",
    )
    attach_parser.add_argument(
        "--print-command",
        action="store_true",
        default=False,
        help="Print the resolved `tmux -L <socket> attach-session -t =<session>` command without launching.",
    )

    # portula _coord-run (internal: the coordinator loop executed inside the tmux pane)
    coord_run_parser = subparsers.add_parser("_coord-run", parents=[common])
    coord_run_parser.add_argument("--workstream", default=None)
    coord_run_parser.add_argument("--no-loop", action="store_true", default=False)
    coord_run_parser.add_argument("--tmux-socket", default=None)
    coord_run_parser.add_argument("--tmux-session", default=None)
    coord_run_parser.add_argument("--cwd", default=None)
    coord_run_parser.add_argument("--env-file", default=None)

    # portula handoff
    handoff_parser = subparsers.add_parser(
        "handoff",
        parents=[common],
        help="Check quota thresholds, transfer the coordinator baton, or release a workstream.",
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
        help="Release the active coordinator baton when finishing a workstream.",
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
        "--workstream",
        default=None,
        help=_WORKSTREAM_HELP,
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
            f"  low_headroom_pct = {config.coord.low_headroom_pct}",
            f"  min_target_headroom_pct = {config.coord.min_target_headroom_pct}",
            f"  cooldown_seconds = {config.coord.cooldown_seconds}",
        ]
    )
    return "\n".join(lines) + "\n"


def _format_session_text(session: Mapping[str, object]) -> str:
    return f"{session['host']}:{session['session_id']} role={session['role']} status={session['status']}\n"


def _format_baton_text(baton: Mapping[str, object]) -> str:
    bits = [
        f"{baton['workstream']}",
        f"gen={baton['generation']}",
        f"host={baton['host']}",
        f"status={baton['status']}",
        f"mode={baton['launch_mode']}",
    ]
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
    damaged = status["damaged_workstreams"]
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
        lines.append(f"damaged_workstreams ({len(damaged)}):")
        lines.extend(f"  {d['error']}" for d in damaged)
    lines.append(f"active_sessions ({len(active_sessions)}):")
    if active_sessions:
        for s in active_sessions:
            lines.append("  " + _format_session_text(s).rstrip())
    else:
        lines.append("  (none)")
    lines.append(f"historical_sessions: {len(historical_sessions)}")
    lines.append(f"handoffs: {len(handoffs)}")
    return "\n".join(lines) + "\n"


def _format_coord_text(result: Mapping[str, object]) -> str:
    baton = result.get("baton")
    if not result["attached"]:
        assert isinstance(baton, Mapping)
        plan = result["attach_plan"]
        tmux = result["tmux"]
        assert isinstance(plan, Mapping) and isinstance(tmux, Mapping)
        state = "started" if tmux.get("started") else "already running"
        return "\n".join(
            [
                f"baton: {_format_baton_text(baton).rstrip()}",
                f"action: {result['action']}",
                f"tmux_session: {tmux['session']} (socket {tmux['socket']}, {state})",
                f"host_command: {plan['command']}",
                f"attach_command: {tmux['attach_command']}",
                f"attach: {result['attach_hint']}",
            ]
        ) + "\n"
    return _format_attach_exit_text(result)


def _format_attach_exit_text(result: Mapping[str, object]) -> str:
    baton = result.get("baton")
    hint = result.get("attach_hint")
    if baton is None or baton["status"] == "released":
        return f"Coordinator baton for workstream {result['workstream']!r} is released.\n"
    running = "running" if result.get("session_running") else "stopped"
    return (
        f"Coordinator baton for workstream {result['workstream']!r} remains {baton['status']} on "
        f"{baton['host']} (gen={baton['generation']}; tmux session {running}). Re-attach with: {hint}\n"
    )


def _format_handoff_check_text(result: Mapping[str, object]) -> str:
    lines = [
        f"workstream: {result['workstream']} (gen={result['generation']}, host={result['active_host']})",
        f"decision: {result['decision']} (should_handoff={str(result['should_handoff']).lower()})",
        f"recommended_target: {result['recommended_target'] or '(none)'}",
        f"cooldown_remaining_seconds: {result['cooldown_remaining_seconds']}",
        "hosts:",
    ]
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
        return (
            f"No handoff performed ({result['status']}); baton remains active on "
            f"{baton['host']} (workstream={result['workstream']}, gen={baton['generation']}).\n"
        )
    lines = [str(result["instructions"])]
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
                env_map = load_env_snapshot(Path(args.env_file), env_map)
            if args.cwd is not None:
                try:
                    os.chdir(args.cwd)
                except OSError as exc:
                    raise PortulaError(f"_coord-run: cannot enter {args.cwd}: {exc}") from exc
                env_map = {**env_map, "PWD": args.cwd}
                cwd = Path(args.cwd)
        start_dir = cwd if cwd is not None else _working_directory(env_map)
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
        store = BatonStore(config.roots)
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

        if args.command == "status":
            status = {**store.status(), "notices": notices}
            if args.as_json:
                _write_json(out_stream, status)
            else:
                out_stream.write(_format_status_text(status))
            return 0

        workstream = resolve_workstream(
            args.workstream, store=store, config=config, env=env_map, action=args.command
        )
        if args.command == "coord":
            result = coord_start(
                store=store,
                config=config,
                workstream=workstream,
                host=args.host,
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
                workstream=workstream.name,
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
            if args.tmux_socket is not None and args.tmux_session is not None:
                tmux_target = resolve_tmux_target(
                    state_root=config.roots.state_root,
                    workstream=workstream.name,
                    env=env_map,
                    action="_coord-run",
                )
                if (tmux_target.socket, tmux_target.session) != (args.tmux_socket, args.tmux_session):
                    raise PortulaError("_coord-run: tmux socket/session do not match the state root")
            result = run_coord_loop(
                store=store,
                config=config,
                workstream=workstream.name,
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
                    workstream=workstream.name,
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
                    workstream=workstream.name,
                    expected_generation=args.expected_generation,
                    reason=args.reason,
                    env=env_map,
                    now=args.now,
                )
                if args.as_json:
                    _write_json(out_stream, result)
                else:
                    out_stream.write(
                        f"Released coordinator baton for workstream {result['workstream']!r} "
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
                workstream=workstream.name,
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
        if args.command == "_coord-run" and args.tmux_socket is not None and in_stream.isatty():
            # Keep the managed pane open so the failure is readable before tmux closes it.
            err_stream.write("Press Enter to close this portula coord pane.\n")
            err_stream.flush()
            in_stream.readline()
        return 1
