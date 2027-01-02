# portula

portula keeps one agent coordinator going across Codex, Claude Code, and
Antigravity. It runs the coordinator TUI in an isolated tmux server (an isolated
Zellij session on native Windows), gives each coordinator a baton that one session holds at a time, and hands off to another
host by relaunching it in the same pane with a short successor prompt. By default
it picks the host from agroute's quota snapshot and can hand off automatically
when the active host runs low.

portula is a Python 3.11+ package with SQLite state, a session-start hook, and two
skills (`portfolio-coordinator` for conversational multi-project orchestration from a
single chat and `coordinator-handoff` for low-credit baton transfers), packaged as a
plugin for all three hosts. Its CLI and hooks use the standard library only; the
interactive `portula tui` view alone uses Textual. It needs Linux and `tmux`, or
[native Windows](cli.md#native-windows) and Zellij. `portula coord`
requires agroute (`agr`) and howhard (`howhard`) on `PATH`. Portfolio dispatch
uses their installed skills from the project's Git directory. Run `gardenia host setup`
or follow the [Linux install guide](install-linux.md) or [Windows install guide](install-windows.md), then the [quickstart](quickstart.md). The agrein workflow skills are optional.
Portula keeps its own SQLite store separate from all companions.

```{toctree}
:maxdepth: 2

install-linux
install-windows
quickstart
cli
baton-protocol
handoff-continuity
detached-coordinators
coordinator-work-tree
quota-exhaustion
causal-ledger
mux-backend
windows-and-mux-backend
windows-files
win32-process
tmux-attachment
contributing
changelog
```

Source and license: [xu-hao/portula](https://github.com/xu-hao/portula).
