# portula

portula keeps one agent coordinator going across Codex, Claude Code, and
Antigravity. It runs the coordinator TUI in an isolated tmux server, holds a single
baton per workstream so only one coordinator is active, and hands off to another
host by relaunching it in the same pane with a short successor prompt. With the
optional agroute router installed, it picks the host from the router's quota
snapshot and can hand off automatically when the active host runs low.

- **Stdlib-only** Python 3.11+ package and console command `portula`; SQLite state
  shared by a repository's worktrees.
- **Plugin** for all three hosts with a `session-start` hook (plus Antigravity
  `pre-invocation`) that tells a session its role and baton state, and one skill,
  `coordinator-handoff`, for low-credit handoff at clean turn boundaries.
- Works on its own. agrein's workflow skills and the agroute router are optional
  companions. Needs Linux and `tmux`.

## Quick start

```sh
python3 -m pip install .            # not yet on PyPI
portula coord --host claude --prompt "Coordinate the open release tickets."
# inside the coordinator, when it is time to switch hosts:
portula handoff --to codex --prompt "Continue from the latest ticket comment."
```

Detach with `Ctrl+] d`, return with `portula attach`, and inspect every workstream
with `portula status`. With a quota command available, `portula handoff --check`
and `portula handoff --auto` decide from host headroom, hysteresis, and cooldown.

portula keeps its own state and ignores coordinator state written by agrein; see
[the CLI reference](docs/cli.md#state-from-agrein).

## Documentation

- [Quickstart](docs/quickstart.md)
- [CLI, state, and hooks](docs/cli.md)
- [Contributing](docs/contributing.md)
- [Changelog](CHANGELOG.md)

## License

MIT. See [LICENSE](LICENSE).
