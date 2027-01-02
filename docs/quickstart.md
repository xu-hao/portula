# Quickstart

## Install

Follow the [Linux install guide](install-linux.md) or the [Windows install guide](install-windows.md), then continue below.

## Start a conversational portfolio chat

From any folder—including `~` or an umbrella workspace root without a repository
`AGENTS.md`—start the global `portfolio` coordinator:

```sh
portula coord
```

`portula coord` opens one conversational `portfolio-coordinator` chat across all your
projects (picking the healthiest host via the configured quota command when `--host` is
omitted, or taking an explicit `--host` and optional `--prompt` such as
`portula coord --host claude --prompt "Coordinate the open release tickets."`):

- **Clarify or go:** ask for a broad goal (*"let's work on `billing-api` — ship usage
  billing"*) and it silently skims the repository and tracker first, asks only unsettled
  product/policy questions, and confirms a compact **Project Charter** before launching.
  Give an unambiguous request (*"fix the 429 retry header drop in `sdk` and land it"*) and
  it states the locked charter briefly and launches immediately.
- **Projects, not repositories:** a project is one cohesive feature, improvement, or fix.
  It may span repositories (*"carry a trace ID from `sdk` requests into `billing-api`'s
  logs"* is one project), and one repository may hold several disjoint projects at once
  (cursor pagination in `sdk` while the retry fix is still running). See
  [Project Charter and relay patterns](https://github.com/xu-hao/portula/blob/main/skills/portfolio-coordinator/references/project-charter-and-relay.md).
- **Responsive single chat:** it delegates to exactly one background `project-coordinator`
  per semantic project and ends its turn right away so you can steer several projects
  concurrently from one prompt. Inside `portula coord` each one is by default a detached
  CLI process (the planned `agr exec`, or the host's headless CLI without agroute),
  registered with `PORTULA_ROLE=project-coordinator`,
  `PORTULA_PARENT_NODE=baton:portfolio`, `PORTULA_PROJECT="<project>"` and
  `PORTULA_LABEL="<project>: <goal>"`, so it keeps running when the chat's TUI exits or
  moves to another host. The detached launch needs Linux with util-linux `setsid` and
  `flock`; where those or a CLI route are missing it is a native subagent, which stops with
  the TUI. See
  [how project coordinators outlive the portfolio TUI](detached-coordinators.md).
- **Coordinators Coordinate (No Long Work Inline):** `portfolio-coordinator`,
  `project-coordinator`, and `epic-coordinator` keep coordination and communication
  fast and unblocked. Only short, 1-turn coordination work stays inline:
  charter/scope intake, quick read-only checks, tracker/DAG upkeep, routing, Q&A
  relay, and org-chart hygiene. They must never do long or multi-turn work inline.
  All such work, including multi-file research, architecture/design specifications,
  technical reports, implementation, bug fixes, and reviews, must be delegated to
  background child coordinators (`project-coordinator` / `epic-coordinator`) or
  dedicated `leaf-worker` / `reviewer` sessions. Child coordinators delegate
  execution too, ending the turn after dispatch to keep communication available.
- **Work-tree ownership:** under the portfolio, every project gets one required
  `project-coordinator`; the portfolio dispatches only to it. Keep ticket and epic ancestry
  intact. At each parent count active immediate children only: a sole epic is carried by
  its parent coordinator, while each epic among two or more active children gets one
  `epic-coordinator`; ticket children are dispatched directly. Standalone tickets never
  get an epic coordinator. Re-parent active workers by identity without relaunch when a
  branch appears or short-circuits. If routing or quota is unavailable, show the owner the
  error and stop. See the [coordinator work-tree report](coordinator-work-tree.md) for
  counts, nested examples, handoffs and counterexamples.
- **Quiet execution, bubble-up Q&A, and pause/stop:** background projects emit no
  recurring status spam; they wake the chat only on unsettled decisions, per-operation
  live approvals, cross-project bugs/dependencies, external blockers, or completion. Say
  *"what's running?"* to inspect the org chart in chat, *"pause `usage-billing`"* to park a
  project gracefully with resumable state, or *"stop working on `usage-billing`"* to halt
  in-flight workers, clear interrupted ticket assignees, and close its org subtree
  (`portula org done <node_id> --recursive`).

A top status bar shows `[portula coord] baton:<name> · <role> · <folder> · gen:<N> · <host>`.
Press `Ctrl+] o` to toggle the live org chart in a right-hand split pane, never a floating one,
and `Ctrl+] Space` to flip an open split between side-by-side and top/bottom
(`Ctrl+] Left` / `Ctrl+] Right` / `Ctrl+] ;` or mouse clicks switch focus; `q`
closes it), and `Ctrl+] d` to detach. The chart stays open across handoffs and closes with
the session. Run `portula attach` in any folder to return. `/exit` without a
handoff closes the session and returns you to your shell; `portula attach` resumes
the baton holder later, in the conversation it was in (see
[CLI, state, and hooks](cli.md)).

## One portfolio, or several batons

Without a name, `portula coord`, `attach`, and `handoff` act on one global baton called
`portfolio`, from every folder. Its `portfolio-coordinator` is the front door for all your
projects, and it can delegate project coordinators, epic coordinators, leaf workers, and
reviewers as ordinary agent sessions.

Give a coordinator its own baton when it needs its own session and handoffs. Link it
under another baton with `--parent`, which also makes it one layer lower:

```sh
portula coord --name billing --parent portfolio --host codex      # a project-coordinator
portula coord --name billing-api --parent billing --host claude   # an epic-coordinator
portula attach --name billing                                     # from any folder
```

`--role` chooses another coordinator role. A name means the same baton in every folder,
and one baton can cover several repositories. Its coordinator, and every host that takes
over, starts in the folder where you first ran `portula coord`. Different batons run side
by side and never affect each other.

## Inspect the org chart (terminal, live view, and mobile chat)

View the live multi-layer coordinator and worker hierarchy from any folder:

```sh
portula org                        # terminal tree (active and waiting nodes)
portula org --all                  # include done, failed, and released nodes
portula org --format mobile        # <= 40-column cards for Claude Mobile fenced blocks
portula org --format markdown      # nested Markdown list for proportional-font chat
portula org --format mermaid       # Mermaid flowchart TD diagram
```

Browse the same hierarchy and every baton in a live terminal view:

```sh
portula tui                        # org chart; v or Tab: batons, projects
portula tui --baton billing        # start scoped to one baton's subtree
```

The org chart opens on the top-level projects: `Space` expands or collapses the selected
one, and `E` and `C` expand or collapse them all. `Enter` opens everything about the
selected row, `h` shows finished and released
history, `b`, `f`, and `o` filter by baton, role, and host, `m` previews the
mobile and Mermaid renderings, and `?` lists the keys. The view only reads.

Press `v` twice for the projects view, which shows every project across all states without
requiring `h` (running projects first, then paused, stopped, failed, restarted, completed, and
unrecorded projects newest first). Record a project's ending on its coordinator with:

```sh
portula org done <node_id> --recursive --outcome completed   # or stopped, paused, handed-over
```

Explicit layers above or below a baton (such as `project-coordinator`,
`epic-coordinator`, `leaf-worker`, or `reviewer`) can also be
registered and closed through `portula org register`, `portula org update`, and
`portula org done` (passing `--recursive` to close an entire active/waiting project or
epic subtree at once).

## Hand off

Inside the coordinator, hand the baton to another host:

```sh
portula handoff --to codex --prompt "Continue from the latest ticket comment."
```

Omit `--prompt` to have the successor consult the immediately outgoing holder's
exact conversation through its permitted read-only history access. If that
history is unavailable, it reports the gap and checks recorded project state.

Nobody has to type `/exit`: within a few seconds the pane closes the outgoing TUI
(after a short grace window for its last output) and launches the successor in
place, even while detached. Background workers that were started detached keep
running. With a quota
command available, `portula handoff --check` reports whether the active host is
low on credit and `portula handoff --auto` transfers the baton only when it is.
When the work is finished, run `portula handoff --release`.

A host that has run out of quota cannot hand off at all. With a quota command
available, the pane notices that within a few minutes, moves the baton to another
host that has room (trigger `quota-exhausted`), and starts it in place with a
recovery prompt written from the portula store. It holds off while a node under the
baton is `waiting` for you, and the status bar then says so. See
[Failover by the supervisor](cli.md#failover-by-the-supervisor).

On Linux, enroll each live detached route with [portula recover track](cli.md#portula-recover)
and `--watch`. Its exit watcher survives handoff. On return, run `portula recover arm`,
`portula recover scan` and `portula recover status` before dispatching. Verify the
existing checkpoint and retained checks even when the org row is still active. The successor may be another vendor's program, so
keep state on tracker tickets and in the portula store, never on a provider-internal
board, and write literal URLs, `owner/repo#N` references and plain paths, not
`[label](target)` or `file://` links.

`portula status` shows every baton and its start folder from any folder. See
[CLI, state, and hooks](cli.md) for the full reference.
