# portula

portula keeps one agent coordinator going across Codex, Claude Code, and
Antigravity. It runs the coordinator TUI in an isolated tmux server, gives each
coordinator a baton that one session holds at a time, and hands off to another
host by relaunching it in the same pane with a short successor prompt. With the
optional agroute router installed, it picks the host from the router's quota
snapshot and can hand off automatically when the active host runs low.

- Python 3.11+ package and console command `portula` with a **stdlib-only** core CLI
  and hooks; one private SQLite store for the user, so one global
  `portfolio` coordinator serves every folder, project and epic coordinators can hold
  batons of their own below it (portfolio → project → epic → leaf worker or reviewer),
  and `portula org` renders the live coordinator and worker org chart for desktop
  terminals and mobile/web chat clients (including Claude Mobile).
- **`portula tui`**, an interactive, read-only terminal view of that org chart and of
  every baton, refreshed as they change. `Ctrl+] o` opens it over a running
  coordinator. It is the one command that uses
  [Textual](https://textual.textualize.io/), which is installed with portula.
- **Plugin** for all three hosts with a `session-start` hook (plus Antigravity
  `pre-invocation`) that tells a session its role and baton state while recording
  tracked subagents and delegated sessions in the org chart, and one skill,
  `coordinator-handoff`, for low-credit handoff at clean turn boundaries.
- Works on its own. agrein's workflow skills and the agroute router are optional
  companions. Needs Linux and `tmux`.

## Quick start

```sh
python3 -m pip install portula
portula coord --host claude --prompt "Coordinate the open release tickets."   # from any folder
# inside the coordinator, when it is time to switch hosts:
portula handoff --to codex --prompt "Continue from the latest ticket comment."
```

Without `--name`, every command means the one global `portfolio` baton, whatever folder it
runs in. Give a project or an epic a coordinator with its own session and handoffs like
this:

```sh
portula coord --name billing --parent portfolio --host codex      # a project-coordinator
portula coord --name billing-api --parent billing --host claude   # an epic-coordinator
```

Open the live org chart over the coordinator with `Ctrl+] o` (`q` closes it), detach with
`Ctrl+] d`, return with `portula attach [--name NAME]`, inspect every baton with
`portula status`, and view the coordinator and worker hierarchy with `portula org`
(or `portula org --format mobile` / `markdown` / `mermaid` inside a remote chat
session). `portula tui` shows the same hierarchy and the batons live in a terminal. With a quota command available, `portula handoff --check` and
`portula handoff --auto` decide from host headroom, hysteresis, and cooldown.

portula keeps its own state in `${XDG_STATE_HOME:-~/.local/state}/portula/`. It does not
import state from [portula 0.1.0](docs/cli.md#state-from-portula-010) or
[agrein](docs/cli.md#state-from-agrein).

## Documentation

- [Quickstart](docs/quickstart.md)
- [CLI, state, and hooks](docs/cli.md)
- [How the baton protocol keeps one coordinator](docs/baton-protocol.md)
- [Contributing](docs/contributing.md)
- [Changelog](CHANGELOG.md)

## License

MIT. See [LICENSE](LICENSE).
