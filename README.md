# portula

portula keeps one agent coordinator going across Codex, Claude Code, and
Antigravity. It runs the coordinator TUI in an isolated tmux server (an isolated
Zellij session on native Windows), gives each coordinator a baton that one session holds at a time, and hands off to another
host by relaunching it in the same pane with a short successor prompt. By default
it picks the host from agroute's quota snapshot and can hand off automatically
when the active host runs low.

- Python 3.11+ package and console command `portula` with a **stdlib-only** core CLI
  and hooks; one private SQLite store for the user, so one global
  `portfolio` coordinator serves every folder, project and epic coordinators can hold
  batons of their own below it (portfolio → project → epic → leaf worker or reviewer),
  and `portula org` renders the live coordinator and worker org chart for desktop
  terminals and mobile/web chat clients (including Claude Mobile).
- **`portula tui`**, an interactive, read-only terminal view of that org chart and of
  every baton, refreshed as they change. `Ctrl+] o` toggles it in a right-hand
  split pane, never a floating one, beside a running coordinator, and `Ctrl+] Space`
  flips an open split between side-by-side and top/bottom. It is the one command that uses
  [Textual](https://textual.textualize.io/), which is installed with portula.
- **Plugin** for all three hosts with a `session-start` hook (plus Antigravity
  `pre-invocation`) that tells a session its role and baton state while recording
  tracked subagents and delegated sessions in the org chart, and two skills:
  `portfolio-coordinator` (conversational single-chat front door that clarifies
  Project Charters, runs one background `project-coordinator` per semantic project, relays
  questions/approvals, and pauses or stops project subtrees) and
  `coordinator-handoff` (low-credit handoff at clean turn boundaries).
- Requires Linux and `tmux`, or native Windows and a native `zellij.exe` 0.44.0 or
  newer except 0.46.0 (see [Windows](#windows)). Every `portula coord` invocation checks for agroute
  (`agr`) and howhard (`howhard`) on `PATH`, including reattachment and explicit
  `--host`. Enable both companion skills in the host. Portfolio routing runs
  in a participating project Git checkout, and each worker is routed in the repository
  it edits. The agrein workflow skills are optional.

## Quick start

Follow the [Linux install guide](docs/install-linux.md) or [Windows install guide](docs/install-windows.md) for complete setup.

```sh
python3 -m pip install portula
gardenia host setup                            # or install both CLIs and skills manually (see Quickstart)
portula coord                                  # from any folder: opens your conversational portfolio chat
```

Talk to that single `portfolio-coordinator` chat across all your projects—for example,
*"let's work on `billing-api` — ship usage billing"* (it skims the repo/tracker, confirms
a compact Project Charter, launches a background `project-coordinator` that survives
the chat's exit or a host switch, and frees your prompt right away) or
*"fix the 429 retry header drop in `sdk` and land it"* (it states the charter and
launches immediately). Background project coordinators wake the chat only
for unsettled decisions, live approvals, cross-project dependencies, blockers, or
completion, and you can say *"pause `usage-billing`"* or *"stop working on `usage-billing`"*
at any time.

A project is one cohesive feature, improvement, or fix, not a repository: it can span
repositories, and one repository can host several disjoint projects at once. See
[Project Charter and relay patterns](skills/portfolio-coordinator/references/project-charter-and-relay.md).

**Coordinators Coordinate (No Long Work Inline):** `portfolio-coordinator`,
`project-coordinator`, and `epic-coordinator` keep coordination and communication
fast and unblocked. They may do short, 1-turn coordination work inline:
charter/scope intake, quick read-only checks, tracker/DAG upkeep, routing, Q&A
relay, and org-chart hygiene. They must never do long or multi-turn work inline.
All such work, including multi-file research, architecture/design specifications,
technical reports, implementation, bug fixes, and reviews, must be delegated to
background child coordinators (`project-coordinator` / `epic-coordinator`) or
dedicated `leaf-worker` / `reviewer` sessions. Child coordinators follow the same
rule and delegate execution so communication stays available.

Pass `--host` or `--prompt` when you want to pin the starting host or seed an opening
instruction, and switch hosts cleanly inside the coordinator with `portula handoff`:

```sh
portula coord --host claude --prompt "Coordinate the open release tickets."
# inside the coordinator, when it is time to switch hosts:
portula handoff --to codex --prompt "Continue from the latest ticket comment."
```

Without `--name`, every command means the one global `portfolio` baton, whatever folder it
runs in. When a project or an epic needs a separate tmux pane and its own cross-host
handoffs, give it a named child baton:

```sh
portula coord --name billing --parent portfolio --host codex      # a project-coordinator
portula coord --name billing-api --parent billing --host claude   # an epic-coordinator
```

Open or close the live org chart in a right-hand split pane with `Ctrl+] o`, flip an open
split between side-by-side and top/bottom with `Ctrl+] Space`
(`Ctrl+] Left` / `Ctrl+] Right` / `Ctrl+] ;` or mouse clicks move focus; `q` closes it), detach with
`Ctrl+] d`, return with `portula attach [--name NAME]`, inspect every baton with
`portula status`, and view or close the coordinator and worker hierarchy with `portula org`
(including `portula org --format mobile` / `markdown` / `mermaid` inside a remote chat
session and `portula org done <node_id> --recursive --outcome completed` for whole project subtrees).
`portula tui` shows the same hierarchy, the batons, and the completed projects live in a terminal. With a quota
command available, `portula handoff --check` and `portula handoff --auto` decide from host
headroom to agroute's host limit and a cooldown, and wait when no host is under its limit.

portula keeps its own state in `${XDG_STATE_HOME:-~/.local/state}/portula/`
(`%LOCALAPPDATA%\portula` on Windows). It does not
import state from [portula 0.1.0](docs/cli.md#state-from-portula-010) or
[agrein](docs/cli.md#state-from-agrein).

## Windows

On native Windows, portula runs each coordinator in [Zellij](https://zellij.dev/) instead
of tmux. `portula coord` and `portula attach` accept `zellij.exe` 0.44.0 or newer, but not
0.46.0, whose floating setup screen cannot be turned off. If no such version is on `PATH`,
they stop with an error before creating any state. There is no fallback to tmux, WSL, or a
foreground coordinator, and no `--no-mux` option.

| | Linux | Native Windows |
| --- | --- | --- |
| State | `${XDG_STATE_HOME:-~/.local/state}/portula/` | `%LOCALAPPDATA%\portula` |
| Configuration | `${XDG_CONFIG_HOME:-~/.config}/portula/portula.toml` | `%APPDATA%\portula\portula.toml` |
| Sessions | private tmux server | private Zellij sessions |

The `Ctrl+]` keys are the same on both. Windows CI runs the installed wheel with Zellij
0.46.2 and stand-in hosts on Windows Server 2025. The
[Windows report](docs/windows-and-mux-backend.md#what-still-needs-a-run-on-windows) lists the
automated checks and what still needs a real host or desktop session.

## Documentation

- Install: [Linux](docs/install-linux.md) | [Windows](docs/install-windows.md)
- [Quickstart](docs/quickstart.md)
- [CLI, state, and hooks](docs/cli.md)
- [How the baton protocol keeps one coordinator](docs/baton-protocol.md)
- [How project coordinators outlive the portfolio TUI](docs/detached-coordinators.md)
- [How the causal ledger tracks lineage, conformance, and audit residuals](docs/causal-ledger.md)
- [How the multiplexer backend resolves and controls sessions](docs/mux-backend.md)
- [Contributing](docs/contributing.md)
- [Changelog](CHANGELOG.md)

## License

MIT. See [LICENSE](LICENSE).
