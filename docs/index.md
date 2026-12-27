# portula

portula keeps one agent coordinator going across Codex, Claude Code, and
Antigravity. It runs the coordinator TUI in an isolated tmux server, gives each
coordinator a baton that one session holds at a time, and hands off to another
host by relaunching it in the same pane with a short successor prompt. With the
optional agroute router installed, it picks the host from the router's quota
snapshot and can hand off automatically when the active host runs low.

portula is a Python 3.11+ package with SQLite state, a session-start hook, and two
skills (`portfolio-coordinator` for conversational multi-project orchestration from a
single chat and `coordinator-handoff` for low-credit baton transfers), packaged as a
plugin for all three hosts. Its CLI and hooks use the standard library only; the
interactive `portula tui` view alone uses Textual. It needs Linux and `tmux`. It works on
its own; agrein's workflow skills and the agroute router are optional companions.

```{toctree}
:maxdepth: 2

quickstart
cli
baton-protocol
contributing
changelog
```

Source and license: [xu-hao/portula](https://github.com/xu-hao/portula).
