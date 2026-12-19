# Quickstart

## Install

Install the CLI from PyPI:

```sh
python3 -m pip install portula
portula --version
```

`tmux` and at least one of `claude`, `codex`, or `agy` must be on `PATH`.

Optionally install the plugin so sessions learn their coordinator role and baton
state at session start, and so the coordinator has the `coordinator-handoff` skill.
Register the GitHub repository (or a checkout path) with the host's own plugin
commands, for example:

```sh
# Codex
codex plugin marketplace add xu-hao/portula
codex plugin add portula@portula
```

Codex runs the plugin's hook only after you trust it: start `codex`, open `/hooks`, and
approve it. Until then a Codex coordinator is not told its role at session start, and `portula attach`
starts a new Codex conversation instead of resuming its own.

```sh
# Claude Code
claude plugin marketplace add xu-hao/portula
claude plugin install portula@portula
```

```sh
# Antigravity
agy plugin install https://github.com/xu-hao/portula
```

Install only into a host you are authorized to configure; the plugin never copies
files into other projects.

## Start a coordinator

From a repository:

```sh
portula coord --host claude --prompt "Coordinate the open release tickets."
```

A top status bar shows `[portula coord] ws:<workstream> · <folder> · gen:<N> · <host>`.
Press `Ctrl+] d` to detach and run `portula attach` to return. `/exit` without a
handoff closes the session and returns you to your shell; `portula attach` resumes
the baton holder later, in the conversation it was in (see
[conversations](cli.md#conversations)).

Without `--host`, `portula coord` asks the configured quota command (by default
`agr usage show --json` from the optional agroute router) for the healthiest host.

## Name a workstream

Without a name, the workstream is called after the repository. To give it a name, or to
start one outside a repository, pass `--workstream`:

```sh
portula coord --workstream billing --host claude
portula attach --workstream billing   # from any repository or folder
```

A name means the same workstream in every folder, so one workstream can cover several
repositories. Its coordinator, and every host that takes over, starts in the folder where
you first ran `portula coord`. Different workstreams run side by side and never affect
each other.

## Hand off

Inside the coordinator, hand the baton to another host and exit the TUI:

```sh
portula handoff --to codex --prompt "Continue from the latest ticket comment."
```

The pane relaunches the successor in place, even while detached. With a quota
command available, `portula handoff --check` reports whether the active host is
low on credit and `portula handoff --auto` transfers the baton only when it is.
When the workstream is finished, run `portula handoff --release`.

`portula status` shows every workstream's baton and start folder from any folder. See
[CLI, state, and hooks](cli.md) for the full reference.
