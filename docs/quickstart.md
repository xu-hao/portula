# Quickstart

## Install

portula has not been released to PyPI yet. Install the CLI from a checkout:

```sh
python3 -m pip install .
portula --version
```

`tmux` and at least one of `claude`, `codex`, or `agy` must be on `PATH`.

Optionally install the plugin so sessions learn their coordinator role and baton
state at session start, and so the coordinator has the `coordinator-handoff` skill.
Register the checkout path with the host's own plugin commands, for example:

```sh
# Codex
codex plugin marketplace add /path/to/portula
codex plugin add portula@portula
```

```sh
# Claude Code
claude plugin marketplace add /path/to/portula
claude plugin install portula@portula
```

```sh
# Antigravity
agy plugin install /path/to/portula
```

Install only into a host you are authorized to configure; the plugin never copies
files into other projects.

## Start a coordinator

From a repository:

```sh
portula coord --host claude --prompt "Coordinate the open release tickets."
```

A top status bar shows `[portula coord] <repo> · ws:<workstream> · gen:<N> · <host>`.
Press `Ctrl+] d` to detach and run `portula attach` to return. `/exit` without a
handoff closes the session and returns you to your shell; `portula attach` resumes
the baton holder later.

Without `--host`, `portula coord` asks the configured quota command (by default
`agr usage show --json` from the optional agroute router) for the healthiest host.

## Hand off

Inside the coordinator, hand the baton to another host and exit the TUI:

```sh
portula handoff --to codex --prompt "Continue from the latest ticket comment."
```

The pane relaunches the successor in place, even while detached. With a quota
command available, `portula handoff --check` reports whether the active host is
low on credit and `portula handoff --auto` transfers the baton only when it is.
When the workstream is finished, run `portula handoff --release`.

`portula status` shows every workstream's baton and the handoff log. See
[CLI, state, and hooks](cli.md) for the full reference.
