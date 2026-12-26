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
approve it. Until then a Codex coordinator is not told its role at session start, and
`portula attach` starts a new Codex conversation instead of resuming its own.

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
[CLI, state, and hooks](cli.md)).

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
each other, or link into a parent/child hierarchy with `--parent`:

```sh
portula coord --workstream billing-api --parent billing --host codex
```

## Inspect the org chart (terminal, live view, and mobile chat)

View the live multi-layer coordinator and worker hierarchy from any folder:

```sh
portula org                        # terminal tree (active and waiting nodes)
portula org --all                  # include done, failed, and released nodes
portula org --format mobile        # <= 40-column cards for Claude Mobile fenced blocks
portula org --format markdown      # nested Markdown list for proportional-font chat
portula org --format mermaid       # Mermaid flowchart TD diagram
```

Browse the same hierarchy and every workstream's baton in a live terminal view:

```sh
portula tui                        # org chart; v or Tab switches to the batons
portula tui --workstream billing   # start scoped to one workstream's subtree
```

`Enter` opens everything about the selected row, `h` shows finished and released
history, `w`, `f`, and `o` filter by workstream, role, and host, `m` previews the
mobile and Mermaid renderings, and `?` lists the keys. The view only reads.

Explicit layers above or below a workstream (such as `portfolio-coordinator`,
`project-coordinator`, `epic-coordinator`, `leaf-worker`, or `reviewer`) can also be
registered and closed through `portula org register`, `portula org update`, and
`portula org done`.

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
