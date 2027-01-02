# CLI, state, and hooks

`portula` is a Python 3.11+ package (console command `portula`). Its core CLI and
hooks use the standard library only; its one runtime dependency, Textual, is imported
only by [`portula tui`](#interactive-view-portula-tui). It needs Linux and `tmux`, or
[native Windows](#native-windows) and Zellij. Where this page says tmux without mentioning
Windows, it describes Linux.

## Durable state

This section gives the Linux paths and permissions. On Windows the store is
`%LOCALAPPDATA%\portula\portula.sqlite3`; see [native Windows](#native-windows).

portula keeps one SQLite store for the user, at
`${XDG_STATE_HOME:-~/.local/state}/portula/portula.sqlite3`. It holds every
baton, whatever repository it was started in, so a baton name means the same baton in
every folder. An empty or relative `XDG_STATE_HOME` is ignored, and `~`
is always the caller's `HOME`; without an absolute `HOME`, portula asks for
`--state-dir`.

Override the state root with `--state-dir PATH`, `PORTULA_STATE_DIR`, or `state_dir`
in the configuration (precedence: CLI flag > environment variable > configuration >
default). A different state root is a separate set of batons with its own tmux
server.

The state root is created with mode `0700` and every file in it with `0600`. portula
refuses, without changing anything:

- a symlink at the state root, in any folder above it, or at one of its files (if a
  folder such as `~/.local/state` is a symlink, name the real one with `--state-dir` or
  `PORTULA_STATE_DIR`);
- a state root that another user owns, or that its group or others can write to (run
  `chmod 700` on it if its contents are yours);
- an unrelated non-empty directory, or a database without portula's `store.json`.

First use serializes on `store.lock`, so several processes can create the store at
once. A command that cannot get that lock within 30 seconds exits with an error.
Read-only commands such as `portula status` never create a missing store.

A damaged baton record is listed by `portula status` under `damaged_batons` and
stops only commands for that baton. To recover it, run
`portula coord --name NAME --force-new` in the folder the baton should use from
now on. That replaces the damaged record, ends the baton's tmux session if there is
one, and continues after the last generation in the handoff log, so an earlier
coordinator cannot act on the new baton. No other baton changes.

The store holds these tables:

- `coordinator_baton`: one row per baton (`name`, `role`, `generation`, `host`, `session_id`,
  `launch_mode`, `status`, `pending_prompt`, `reason`, `previous_host`,
  `previous_session_id`, `last_handoff_at`, `created_at`, `updated_at`, `start_dir`,
  `start_repository`, `parent_name`).
- `coordinator_handoffs`: the append-only handoff log of every `start`, `manual`,
  `low-credit`, `quota-exhausted`, and `attach-override` transition. A store from before
  `quota-exhausted` gains it, with every row kept, the first time a command writes to it.
- `sessions`: coordinator and delegated sessions recorded by the `session-start` hook (`host`,
  `session_id`, `role`, `status`, `baton_holder`), used to check who may hand off or
  release a baton and to release the outgoing coordinator's row on handoff. The
  [roles](#the-four-layers) are `portfolio-coordinator`, `project-coordinator`,
  `epic-coordinator`, `leaf-worker`, and `reviewer`. `baton_holder` is `1` only for a
  coordinator that `portula coord` started: a delegated `project-coordinator` or
  `epic-coordinator` has the same role as such a baton, but never holds one. A baton leaving a coordinator session
  (handoff, release, or `--force-new` override) also records when in an internal
  `baton_released_at` column, which `portula status` does not show. See
  [stores from earlier releases](#stores-from-earlier-releases) for older databases.
- `org_nodes`: the cycle-free multi-layer hierarchy of batons
  (`baton:<name>`, `source = 'baton'`; no other node may use that prefix), hook-discovered subagents and delegated
  sessions (`source = 'hook'`), and nodes registered explicitly through `portula org`
  (`source = 'cli'`), recording `node_id`, `parent_node_id`, `baton`, nullable `project`, `role`,
  `host`, `session_id`, `agent_id`, `pid`, `label`, `status` (`active`, `waiting`,
  `done`, `failed`, `released`), `created_at`, `updated_at`, `finished_at`, `fiber_id`, and
  `fiber_kind` (`baton`, `delegated`, or `probe`).
- `org_outcomes`: how the project ended at a finished node (`node_id`, `outcome`,
  `finished_at`, `recorded_at`), written by `org done --outcome` and `org update --outcome`.
  It is a table of its own, which the first write adds to an older store, so that an older
  installed `portula` goes on reading and writing the store and ignores it. See
  [how a project's ending is recorded](#how-a-projects-ending-is-recorded).
- `policy_epochs`, `fiber_counter`, `ledger_events`, `ledger_claims`, and `ledger_outcomes`:
  the append-only causal event log (`BEFORE UPDATE` / `BEFORE DELETE` SQLite triggers abort
  mutation), monotonic `fib-<counter>-<hex8>` fiber allocator, policy-epoch snapshots, write-time
  `(S x S) \ T` conformance grading (`allowed` vs `violation`), and calibration claim/outcome
  scoring. Existing pre-upgrade stores are migrated atomically on the first write transaction
  via `genesis.backfill` (`source = 'migration'`) with zero row loss; read-only commands never
  create or mutate the database. See
  [How the causal ledger tracks lineage, conformance, and audit residuals](causal-ledger.md)
  for the formal model, `/proc` env-leak derivation, worked scenarios, and limits.

### The four layers

Work is coordinated in up to four layers, and each layer above the last can hold a baton:

| Layer | Role | Scope |
| --- | --- | --- |
| 1 | `portfolio-coordinator` | All of an owner's projects: the front door. |
| 2 | `project-coordinator` | One semantic project: a cohesive feature, improvement, or fix, in one repository or across several. |
| 3 | `epic-coordinator` | One epic of a project. |
| 4 | `leaf-worker`, `reviewer` | One ticket, or its review. These never hold a baton. |

A project is defined by its intent, not by a repository. Under an active portfolio,
each project always has exactly one `project-coordinator`, so no ticket or behavior
should have two. Disjoint
projects can run side by side in one repository, and one project can span several,
with each worker routed and gated in the repository it edits.
The `portfolio-coordinator` skill applies the work-tree ownership rule. The store
rejects a leaf-worker or reviewer registered directly under an active portfolio, but
it does not read tracker ancestry or decide when an epic coordinator is needed. See
[the coordinator work-tree report](coordinator-work-tree.md) and
[Project Charter and relay patterns](https://github.com/xu-hao/portula/blob/main/skills/portfolio-coordinator/references/project-charter-and-relay.md).

Most owners need one baton, the global `portfolio`. The portfolio delegates each
distinct project only to that project's `project-coordinator`. The owning
`project-coordinator` applies the immediate-child rule and launches any required
`epic-coordinator`; it dispatches ticket workers and reviewers for its own scope.
The portfolio never launches an epic coordinator, leaf worker or reviewer. Start
another baton only for a coordinator that needs its own tmux session and its own
handoffs between hosts.

The portfolio's direct registration uses the project-coordinator role:

<!-- portfolio-direct-registration -->
```sh
portula org register --role project-coordinator --id project:release-24 --parent baton:portfolio --project release-24 --label "release-24: deliver the goal" --json
```

### Project coordinators launched from the portfolio

In a `portula coord` session (`PORTULA_COORD_MANAGED=1`), the `portfolio-coordinator` skill
launches a project coordinator only from a resolved plan. For a CLI plan, it uses the exact
`invocation.argv` for the planned `agr exec` command, or the host's headless CLI when agroute
is unavailable, and launches it as a detached background CLI process by default. For a
native plan it uses the exact `fallback.argv` only when the plan supplies one. A resolved
native plan without a CLI fallback uses its exact `invocation.parameters`. A host CLI with no
plan is not a route. On Linux, a detached CLI process gets its own session and process group,
so it keeps running when the coordinator TUI exits or the baton moves to another host. The
detached CLI launch uses `setsid` and `flock`; on Windows the skill uses a native subagent,
which stops with the TUI.

If a Windows host is ended after the grace window, `TerminateJobObject` ends every member
of its job even while the member's original launcher is alive. A child created with
`CREATE_BREAKAWAY_FROM_JOB` is outside the job and can survive if the surrounding job policy
permits breakaway; no current Windows detached CLI launch requests that flag. When the host
leaves by itself, the loop ends nothing below it (see
[the baton protocol](baton-protocol.md#limits)). The launch sets `PORTULA_ROLE=project-coordinator`,
`PORTULA_PARENT_NODE=baton:<name>`, `PORTULA_PROJECT`, `PORTULA_LABEL` and a fresh
`PORTULA_PROJECT_LAUNCH_ID`, and removes the
pane's `PORTULA_COORD_MANAGED`, `PORTULA_BATON_*`, `PORTULA_HOST` and `PORTULA_SESSION_ID`
along with the hosts' conversation IDs, so the process does not pose as the portfolio's
session.

The detached launch needs Linux with util-linux `setsid` and `flock`. If those are
unavailable, use a native launch only when the resolved plan supplies exact native
parameters; otherwise stop and show the owner the routing error. A native subagent
stops with the TUI. For a native Claude project, the portfolio registers the project
using the root session ID and returned agent ID. For Antigravity it uses the child's
conversation ID. Verify the role, live parent,
project slug and host identity in `portula org --project PROJECT --json` before
dispatch. See the [native registration examples](https://github.com/xu-hao/portula/blob/main/skills/portfolio-coordinator/references/project-charter-and-relay.md#native-subagent-fallback).

The skill supplies the launch template. For detached Linux CLI assignments the
coordinator enrolls its live routes for automatic recovery. See the
[mechanism and failure cases](detached-coordinators.md#recovering-an-interrupted-assignment).

### portula recover

The skill’s normal `detach agr exec` invocation enrolls projects and workers and arms the watcher.
The optional node argument defaults to the recorded descendant of the live launch.
Run from the launch checkout with the same private state directory and approved
routing environment. After registration and route attachment:

```sh
portula recover track "$node" --task "$ticket" --pid "$launch_pid" --route "$route" \
  --checkpoint "$checkpoint" --registry "$registry" --watch
```

The routed launcher requires the live charter before starting. Immediately before launch,
record `org_node_id: null` with the approved route as the `agr-route` handle.
Confirm the exact org ID on receipt. Include a row for every enrolled task, including the charter itself,
under `tasks` keyed by the exact `--task` value. Each must explicitly set
`pending_question` to null after the owner has answered or when no question is pending. Missing or disputed evidence stops recovery.
New bindings require `--registry "$registry"` to bind the live private JSON portfolio registry.
Each project entry under `projects` records `org_node_id`, `status` and
`pending_question` (null when settled). Portula reads the entry and nested
charter before delivery. `--pending-question TEXT` persists a local hold across
checkpoint edits. Clear it on the same live binding with `--answered` only after
the actual ruling and update of the owning ticket, charter and org status.
Use a stable charter or ticket identifier. Include worktree, head, open reviews,
retained checks and landing IDs and outstanding decisions in the checkpoint.
The normal skill launcher binds projects and delegated CLI workers itself.
On every exact verified resume the watcher adopts the fresh worker generation and
keeps watching for a further interruption. Repeated scans of the same generation
preserve the saved receipt. Use the stable checkpoint for retained work. Put a
pending question, permission gate or owner hold in the checkpoint before exit,
even when the org row has not yet moved to waiting.
Repeat `track` with the same binding to update it. Keep prompts and secrets out
of the checkpoint. Use the PID of the detached launch group leader, which
may differ from the hook's PID. `--watch` arms a detached Linux poller in the
same store. Supported routes expose the worker process through `agr show` and
accept `agr send`. Native handles require coordinator reconciliation.

- `portula recover arm` restores a missing watcher. Managed coordinator startup
  also does this. `scan` checks now, including rows that still say active.
  `watch` runs the same scan immediately and continues polling in the foreground.
- `portula recover status` prints the registry as JSON keyed by org ID.
  `portula recover wait` is a background notification for the owning chat.
  It returns one unreported dispatch or blockage. Re-arm it after each event.
- `portula recover stop NODE` removes a binding. Run it before stopping the
  worker. Mark owner questions and approval waits as waiting before exit,
  and finish completed, stopped or paused rows with their outcome.
- After a handback, verify delivery and current ownership, reconcile any
  unconfirmed dispatch, stop the old binding and track the verified live
  assignment with a fresh checkpoint. For an unavailable route the designated
  coordinator runs normal eligible successor selection. A blocked delivery
  requires the stated safe trigger and reconciliation first.

### Batons, names, roles, and start folders

A baton stands for one coordinator: whoever holds it coordinates, and only one session
does at a time. It can span repositories, and several batons can run side by side, each
with its own tmux session.

- **Name.** `--name NAME` selects a baton from any folder, inside or outside a
  repository. Names are case-sensitive and match exactly. Without `--name`, a command
  inside a coordinator acts on that coordinator's own baton; anywhere else, in every
  folder, it acts on the global baton `portfolio`.
- **Role.** A baton keeps its role across handoffs. `portula coord --role ROLE` sets it for
  a new baton. Without `--role`, a baton without `--parent` is a `portfolio-coordinator`,
  one under a portfolio baton is a `project-coordinator`, and one under a project or epic
  baton is an `epic-coordinator`. Under a parent that is not recorded (yet), it is a
  `project-coordinator`.
- **Start folder.** `portula coord` records the folder it starts a new baton from. The
  coordinator and every successor start there, wherever `attach`, `coord`, or `handoff`
  is run from. Only a new baton (after a release, or with `--force-new`) changes it.
- **Missing start folder.** If the folder was deleted, moved, replaced by a symlink, or
  was a worktree that has been removed, starting a session and handing off exit with an
  error and change nothing; portula never picks another folder. Restore the folder, or
  run `portula coord --name NAME --force-new` in the folder to use from now on.
  Attaching to a session that is still running, `--check`, and `--release` keep working.

### Stores from earlier releases

0.1.0 and 0.2.0 called a baton a workstream and had one coordinator role,
`workstream-coordinator`. portula reads their databases as they are, and rewrites them in
place, in one transaction, the first time a command changes something. No row is lost:

- each workstream becomes the baton of the same name. It is a `portfolio-coordinator`,
  or a `project-coordinator` if it has a parent;
- coordinator sessions become baton holders with their baton's role, and released ones
  stay released.

An older portula cannot use the store after that, so update portula everywhere it runs.

The name of a repository no longer selects its baton: use `portula attach --name app` for
one that 0.2.0 named after the repository `app`. A coordinator that 0.1.0 or 0.2.0 started
keeps running and can be attached to, but it does not know the new names, so it cannot
hand off or release its baton, and its pane cannot start a successor. In a plain terminal,
run `portula coord --name NAME --host HOST --force-new` in the folder to use from now on,
which replaces the old session, or `portula handoff --release --name NAME`.

### State from portula 0.1.0

portula 0.1.0 kept a store in each repository (`<git-common-dir>/portula/`) or folder
(`.portula/`). It is not imported, changed, or deleted: portula reads a temporary private
copy of its database, so no file in it changes. A folder without a store in it is ignored. While such a store in the
current repository still holds an open baton, `coord`, `attach`, `handoff`, and
`status` print a note with the command that releases it:

```sh
portula handoff --release --name default --state-dir <git-common-dir>/portula
```

Run it in a plain terminal, exit the old coordinator, and start a new one with
`portula coord`. A 0.1.0 store that you name with `--state-dir`, `PORTULA_STATE_DIR`, or
`state_dir` can still be used. Its batons have no start folder, so starting a session
for one needs `--force-new`.

### State from agrein

portula ignores coordinator state written by agrein 0.8.0 and earlier
(`<git-common-dir>/agrein/topology.sqlite3` or `.agrein/`). It never reads, imports,
changes, or deletes that store, and its tmux sockets (`portula-<hash>`) never collide
with agrein's. To move a running agrein coordinator, finish or release it with
`agrein handoff --release`, then start a new baton with `portula coord`, which
starts at generation 1.

## Configuration: `portula.toml`

Settings come from one file, because a baton does not belong to one repository:

1. the file given with `--config PATH`, if any (a `pyproject.toml` path reads its
   `[tool.portula]` table);
2. otherwise the user's `${XDG_CONFIG_HOME:-~/.config}/portula/portula.toml`
   (`%APPDATA%\portula\portula.toml` on Windows), if it exists;
3. otherwise the defaults below.

Files are never merged. A repository's `portula.toml` or `[tool.portula]` table, which
0.1.0 read, is no longer read: `coord`, `handoff`, and `config show` say so when they
find one. Move its settings to the user's file, or pass it with `--config`. A symlink in
place of the user's file is refused.

```toml
# Optional override (relative paths resolve from the configuration file's directory).
# state_dir = "/path/to/state"

[coord]
# Quota override (omit to use `agr usage show --json`; set `[]` to
# disable; relative paths resolve from the configuration file's directory).
# quota_cmd = ["agr", "usage", "show", "--json"]
host_priority = ["agy", "claude", "codex"]
# Used only when the quota command does not report agroute's limits. Otherwise set
# max_session_used_pct, max_weekly_used_pct and host_reserve_pct in agroute.
low_headroom_pct = 10.0
min_target_headroom_pct = 25.0
cooldown_seconds = 1800
# After a handoff or release: seconds the outgoing host may finish by itself (0 to 60),
# then seconds it has to leave after SIGTERM before it is killed (0.1 to 60).
handoff_grace_seconds = 5.0
handoff_terminate_seconds = 5.0
# Live quota refresh (see "Live refresh and hard exhaustion" below).
quota_stale_after_seconds = 600
quota_probe_timeout_seconds = 60
# Failover of an exhausted host by the pane (see "Failover by the supervisor" below):
# seconds between two looks at the quota (1 to 86400), and seconds before the same
# baton may be failed over again (0 to 86400).
quota_check_seconds = 60
failover_min_interval_seconds = 1800
```

In a `pyproject.toml` given with `--config` the same keys live under `[tool.portula]` and
`[tool.portula.coord]`. Unknown keys, invalid types, duplicate `host_priority`
entries, out-of-range percentages (`[0, 100]`), negative cooldowns, handoff bounds
outside their ranges, refresh times that are not above `0` and at most `86400`
seconds, and failover times outside their ranges fail closed.

## Commands

All commands accept `--config PATH`, `--state-dir PATH`, `--now ISO_UTC`, and `--json`:

- `portula status [--json]` — summarize every baton (its role, `parent=<name>` when
  linked, and start folder), active and historical sessions,
  handoff count, and active/total `org_nodes` count without creating files. `--json`
  also has `org_nodes`, `damaged_batons`, and `notices` (the notes printed on
  stderr).
- `portula config show [--json]` — show the resolved configuration path, any
  repository file that is ignored, the state root, and the `[coord]` settings.
- `portula coord [--host {agy,claude,codex}] [--name NAME] [--role ROLE] [--parent BATON] [--prompt TEXT] [--no-attach] [--force-new] [--json]` —
  start or re-attach the coordinator of one baton, `portfolio` by default (see
  [names and roles](#batons-names-roles-and-start-folders)), inside its isolated tmux session. Requires `tmux` (an accepted
  [`zellij.exe`](#native-windows) on Windows), agroute
  (`agr`) and howhard (`howhard`) on `PATH`. Run `gardenia host setup` or see the
  [quickstart](quickstart.md). The companion check precedes host selection,
  baton changes and tmux access even for `--host`, `--force-new` and reattachment.
  Portfolio dispatch uses both installed skills from a participating project Git
  checkout, and each worker is routed from the repository it edits.
  The agrein workflow skills remain optional. Portula stores its state separately.
  `--parent BATON` links a new or `--force-new` baton under a parent
  baton, refusing self-parenting and cycles across `parent_name` links, and `--role`
  sets its role. Re-attaches when an active or pending baton exists
  (refusing a conflicting `--host`, `--prompt`, `--parent`, or `--role` unless `--force-new` is
  passed); otherwise selects the explicit `--host` or the healthiest host from
  `[coord].quota_cmd`, checks the host executable exists (on Windows, that it is not
  only a [batch file](#hosts-on-windows)), and records a
  `coordinator_baton` row, its synchronized `baton:<name>` `org_nodes` row, and a
  `coordinator_handoffs` entry. It then starts the detached tmux session
  (killing any session left by a replaced or released baton) and attaches this
  terminal. Of several concurrent calls for one baton, one starts it and the others
  re-attach. `--no-attach` starts the session detached and prints the tmux attach
  command.
- `portula org [tree] [--baton NAME] [--project PROJECT] [--probes] [--all] [--format {tree,mobile,markdown,mermaid,json}] [--width COLS] [--json]` —
  render the coordinator and worker hierarchy without creating a missing store. By
  default shows `active` and `waiting` non-`probe` nodes (plus any ancestor needed to connect a
  live descendant to its root); `--probes` includes stateless `probe` fibers (`fiber_kind = 'probe'`),
  `--all` includes `done`, `failed`, `released`, and `probe` nodes, and `--baton NAME` scopes
  to that baton's subtree. `--format tree`
  (default) renders a terminal tree (`├─ ` / `└─ `); `mobile` renders a narrow
  multi-line card tree (`--width COLS`, default `40`, minimum `28`) so fenced code
  blocks on mobile chat screens such as Claude Mobile never wrap horizontally;
  `markdown` renders a nested Markdown list for proportional-font chat UIs; `mermaid`
  emits a `flowchart TD` diagram with escaped node labels and status `classDef`
  styles; `json` (also selected by `--json`) emits `portula-org-v1` (with `fiber_id` and
  `fiber_kind` on each node and `include_probes` in the header). `--project PROJECT`
  selects matching nodes and their connecting ancestors, within `--baton` when supplied.
  Every text renderer shows `project=<name>` when assigned; mobile cards truncate it
  to fit `--width`. See [project assignment and filtering](#project-assignment-and-filtering).
- `portula org register --role ROLE [--id NODE_ID] [--parent NODE_ID] [--baton NAME] [--project PROJECT] [--host {agy,claude,codex}] [--session-id ID] [--agent-id ID] [--pid PID] [--label TEXT] [--status {active,waiting,done,failed,released}] [--kind {delegated,probe}] [--json]` —
  register or update an explicit node (`source = 'cli'`), inferring omitted `--host`,
  `--session-id`, `--parent` (`PORTULA_PARENT_NODE`, else `baton:<name>` when
  managed), and `--baton` from the environment. `--kind` sets `fiber_kind` (`delegated`
  by default, or `probe` for stateless read-only probes). `--project` defaults to `PORTULA_PROJECT`;
  with neither, an existing project is preserved, otherwise the parent's project is inherited.
  The store checks the effective parent's role and status on registration and on changes
  to role or parent. An active or waiting portfolio row with any ID rejects direct
  leaf workers and reviewers before a row or event is written.
  Reconciling an existing node without `--pid` preserves any hook-discovered `pid`.
  Invalid project flags or environment values fail the command without changing the node.
  When a native helper subagent hook arrives with `agent_type` / `typeName` / `subagent_type`
  matching `research`, `explore`, or `plan` (case-insensitive) and no explicit delegated
  `PORTULA_ROLE`, it is classified as `fiber_kind = 'probe'`.
- `portula org update NODE_ID [--status STATUS] [--label TEXT] [--parent NODE_ID | --clear-parent] [--role ROLE] [--baton NAME] [--project PROJECT | --clear-project] [--outcome OUTCOME] [--json]` and
  `portula org done NODE_ID [--failed] [--label TEXT] [--outcome OUTCOME] [--recursive] [--json]` — update attributes on
  an existing org node (cycle-checking `--parent`, and setting `finished_at` on
  `done`, `failed`, or `released` while clearing it if moved back to `active` or
  `waiting`) or mark a delegated node `done` / `failed`. With `--recursive`, `org done`
  atomically marks `NODE_ID` (applying `--label` only to `NODE_ID`) and every `active` or
  `waiting` non-`baton` descendant in its subtree `done` (or `failed`), guarding against
  cycles, preserving already-terminal descendants (`done`, `failed`, `released`) and their
  labels/timestamps, leaving any `source = 'baton'` child baton and its subtree untouched,
  and reporting `recursive` and `updated_node_ids` in `portula-org-node-v1`.
  `--outcome {completed,stopped,paused,handed-over}` records
  [how the project ended](#how-a-projects-ending-is-recorded) at `NODE_ID` itself, never on
  its descendants. `org done` refuses it together with `--failed`. `org update` records it on a
  node that is `done` or `released` after the update, a released baton's included, and leaves
  `finished_at` as it is unless `--status` finishes the node anew; it refuses a node that has
  no `finished_at`. Both JSON formats
  have each node's current `outcome` (or `null`); the text formats do not show it.
  `org update --project` assigns a project, while `--clear-project` clears it; combining
  them is an error. Reparenting a node with no project inherits its new parent's project
  unless that update explicitly sets or clears the project. Existing assignments and
  hook-discovered `pid` values survive updates and reparenting. Both JSON formats include
  each node's nullable `project`;
  `portula-org-v1` also includes the requested project filter (or `null`).
- `portula org events [--baton NAME] [--project PROJECT] [--node NODE_ID] [--fiber FIBER_ID] [--since-seq N] [--limit K] [--violations] [--json]` —
  read the append-only `ledger_events` stream strictly read-only without creating a
  missing store or mutating a legacy database (missing or pre-ledger stores return
  `events: []` and `head_seq: 0`). `--since-seq N` (integer `>= 0`) returns events
  with `seq > N` ordered by `seq ASC`, while `head_seq` always reports the global
  maximum sequence number in `ledger_events` (or `0` when empty). `--project PROJECT`
  matches events belonging to nodes/fibers assigned to that project or carrying
  `detail_json.project == PROJECT`; `--violations` keeps only `conformance = 'violation'`
  events; `--limit K` (integer `>= 1`) applies after all filters. `--json` emits
  `portula-ledger-v1` (`capture_root`, `state_root`, `head_seq`, `filters`, and `events`).
  Text mode prints a readable stream showing sequence numbers, timestamps, event types,
  triggers, transitions, conformance/anomaly codes, provenance (`/proc`, `env`,
  `raw_agent_type`, `launch_origin`), and `step_wall_seconds`. See
  [How the causal ledger tracks lineage, conformance, and audit residuals](causal-ledger.md)
  for the transition relation, anomaly precedence, and residual formulas.
- `portula org check-ownership --tracker TRACKER.json --events EVENTS.json [--json]` —
  check a portfolio's tracker snapshot against a complete `org events --json` export
  without opening a store. Exit 0 reports the checked ownership, including a visible
  pending transfer. Exit 1 identifies an inconsistent input or ownership violation.
  JSON output maps dedicated epic scopes to coordinator IDs in `epics`, active
  scopes to managing node IDs in `owners`, and blocked workers to destination
  scopes in `pending`. See the [input format and worked examples](coordinator-work-tree.md#verification-and-limits).
- `portula org audit [--baton NAME] [--project PROJECT] [--generation N] [--json]` —
  run a strictly read-only supervisory sensory audit without creating a missing store
  or mutating any row (even when detecting dead PIDs). Scope filters `--baton`,
  `--project`, and `--generation` (integer `>= 1`) consistently restrict nodes, events,
  handoffs, and claims (`--project` matches nodes/events assigned to that project and
  baton handoffs only for `source = 'baton'` nodes assigned to that project;
  `--generation` matches rows with `baton_generation = N`, baton records/handoffs at
  generation `N`, and claims/outcomes belonging to generation `N`, while preserving each
  fiber's preceding host, role, tier, and status context when attributing scoped step
  intervals). `--json` emits `portula-audit-v1` with three sections:
  - `structure_residuals`: `total_events`, `allowed_events`, `violation_events`,
    `violation_rate`, `by_anomaly_code`, and `stale_dead_pid` (`count` and `nodes`
    listing scoped `active`/`waiting` nodes with non-null `pid` whose OS process is no
    longer alive according to `process.is_pid_alive`, without modifying `org_nodes` or
    appending events).
  - `cost_residuals`: `active_seconds` and `waiting_seconds` aggregated from
    `step_wall_seconds` across total, `by_tier`, `by_role`, and `by_host` (attributing
    each interval to its prior/from state, role, tier, and host), `terminal_outcomes`
    (`done`, `failed`, `released`, `total`), and `handoffs` (`total`, `low_credit`,
    `low_credit_rate` = `low_credit / total` or `0.0` when zero, and `by_trigger`).
  - `calibration_residuals`: `total_claims`, `scored_claims`, `pending_claims`, `cal`
    (`mean |residual|`, `null` when zero scored claims), `bias` (`mean residual`,
    `null` when zero scored claims), `flips`, and `flip_rate` (`0.0` when zero scored
    claims).
- `portula tui [--baton NAME] [--refresh-interval SECONDS]` — browse the org
  chart and the batons in an [interactive view](#interactive-view-portula-tui)
  that reads the store every `--refresh-interval` seconds (default `1`, any number
  above `0`) and never creates or changes it. `--baton NAME` starts with the view
  scoped to that baton's subtree. It has no `--json`: use `portula org --json` or
  `portula status --json`.
- `portula attach [--name NAME] [--no-loop] [--print-command] [--json]` —
  attach to the baton's tmux session, recreating it from the persisted
  active or pending baton when it is not running. `--no-loop` applies when the
  session is recreated: the pane exits after the current TUI instead of switching
  across handoffs. `--print-command` prints
  `tmux -L <socket> attach-session -t =<session>` (the `=` makes tmux match the
  session name exactly, never a longer name it is a prefix of), or on Windows one
  PowerShell line that attaches to the Zellij session; `--json` also
  includes the host command the pane runs. Neither launches anything.
- `portula handoff (--check | --release | --to {agy,claude,codex} | --auto) [--name NAME] [--prompt TEXT | --prompt-file PATH] [--reason TEXT] [--expected-generation N] [--resume-session-id ID] [--pre-create] [--force] [--json]` —
  evaluate quota, cooldown, and hysteresis (`--check`, read-only), release the
  active baton cleanly (`--release`), or atomically transfer the baton (`--to`
  manually with no quota dependency, or `--auto` on low credit).
- `portula hook {session-start,pre-invocation} [--host {agy,claude,codex}]` — read a
  host hook payload on stdin and print host-native JSON (see below).

Errors print `portula: <message>` on stderr and exit `1`. Notes print
`portula: note: <message>` on stderr and do not change the exit status.

## Project assignment and filtering

The objective is to minimize repeated project assignments when building an org subtree,
measured in explicit assignments per new node, while preserving any assignment already
recorded. In a root → epic → worker chain, supplying `--project portula` on the root
lets both later registrations inherit it: one explicit assignment instead of three.
The tradeoff is stable membership rather than automatic propagation: changing the root's
project does not relabel existing descendants. This section describes the mechanism used
by the store, CLI and hooks.

The mechanism assumes:

1. The caller links each child to its intended parent. An unknown parent contributes no project.
2. A recorded project represents a deliberate assignment, even if it was originally inherited.
3. A new coordinator baton needs its own context; a caller's project is not that context.

A **project identifier** is a case-sensitive, non-empty printable string of at most
128 characters, with no whitespace or control characters, including at the ends.
`portula` and `Portula` therefore identify different projects. Identifiers need not be
repository names or paths. A **nullable field** can be SQL `NULL` (JSON `null`), meaning
unassigned; an empty string is invalid. The store adds the nullable column and
`idx_org_nodes_project` index on the first write to an older database, inside the same
transaction as that write. Read-only commands expose `project: null` without migrating
or rewriting those stores, including synthesized baton nodes.

**Inheritance** means copying the direct parent's stored project when writing a child;
it is not a live lookup during display. The store chooses the child's project in this order:

1. Use an explicitly supplied project. For registration, the CLI first uses `--project`,
   then `PORTULA_PROJECT`; hooks ignore an invalid environment value and continue.
2. Otherwise retain a non-null existing project, including when a repeated helper hook
   preserves a CLI-refined parent, role and label.
3. Otherwise copy the effective parent's project in the same SQLite write transaction.
   The effective parent is the parent actually retained or assigned by that write.
4. If there is no assigned parent, retain `null`. Store callers can disable inheritance
   with `inherit_parent_project=False`; explicit and existing projects still win.

An update uses `--project` or `--clear-project` when supplied. Otherwise it retains the
existing value, inheriting only when an unassigned node is explicitly reparented.
The following worked scenarios are expected outcomes, recomputed by the project tests:

| Operation | Existing project | Parent's project | Result |
| --- | --- | --- | --- |
| Register a new child without project flags or environment | `null` | `portula` | `portula` |
| Register a new grandchild under that child | `null` | `portula` | `portula` |
| Register with `PORTULA_PROJECT=docs` | `null` | `portula` | `docs` |
| Register with `--project cli` and `PORTULA_PROJECT=docs` | `null` | `portula` | `cli` |
| Repeat registration or reparent an assigned node | `portula` | `docs` | `portula` |
| Reparent an unassigned node | `null` | `docs` | `docs` |
| Reparent with `--clear-project` | `portula` | `docs` | `null` |
| Update only the label on an unassigned node | `null` | `docs` | `null` |
| Start a coordinator from a session with `PORTULA_PROJECT=docs` | — | — | Project absent from the coordinator environment |

Inheritance must not overwrite an assigned project, run on label-only updates, cascade
from an edited parent to existing descendants, or run during a read. A cleared project
is unassigned rather than permanently excluded: a later registration, helper hook or
reparent can inherit again. Repeated native helper hooks ignore assignment markers
inherited from the parent session: a `PORTULA_PARENT_NODE` outside the parent's subtree,
or, with no parent marker, a role and label that still match the parent's. In the second
case its `PORTULA_PROJECT` is ignored too, so after a parent's project changes from
`portula` to `docs`, an earlier helper keeps `portula` and its parent and role edits,
while a new helper gets `docs`. An explicit project supplied for the helper itself counts as an
assignment marker alongside a parent or label. `PORTULA_PROJECT` alone does not grant
a role or baton ownership. `portula coord` strips it, including when an existing tmux
server starts a fresh pane, and its canonical exported variables never include it.

Project filtering selects nodes by exact stored identifier and lifecycle (active or
waiting by default, all statuses with `--all`), then keeps their connecting ancestors.
An ancestor may have a different project or be finished: it explains the path to a
match. It cannot make a finished project visible without `--all`. Descendants explicitly
assigned to a different project are excluded unless they connect another matching node.
With `--baton`, both matching nodes and their retained ancestors stay within that baton's
scope. A missing match yields an empty forest and creates no store. This trades extra
context rows for a readable hierarchy; counts include that context. The project index
is maintained for stored lookups; rendering still reads the full snapshot to recover
ancestry, so the index does not make a large org chart constant-time.

**Stable project ordering:** both `portula org` and `portula tui` keep each project pinned
to the earliest `created_at` recorded for that project across the full store snapshot
(including `done` and `released` predecessors). When a `project-coordinator` switches hosts
or continues in a replacement row, its project stays in its original position ahead of
younger projects instead of jumping to the end. Siblings within the same project still
order chronologically by their own `created_at` (normalized as UTC ISO-8601 timestamps).
For unlabelled (`project: null`) continuations, each node is anchored to the earliest
`created_at` across itself and its descendants, so reparented older workers keep an
unlabelled coordinator anchored in place as well.

The assumptions above have limits. A missing parent leaves the child unassigned;
creating that parent later does not backfill the child until a later eligible write.
`portula coord` creates baton nodes unassigned, even below a baton that has a project;
assign one with `org update baton:<name> --project`, and later children inherit it.
Stale launch environments cannot infer an owner's intended reassignment, so use
`org update --project` to correct membership. There is no automatic descendant rewrite.
Without `PORTULA_PARENT_NODE`, changing the parent's role or label as well makes its old
launch values look like the helper's own, and the next helper hook applies them.
The identifier bound limits stored input, but project names are labels rather than an
authorization boundary or a repository identity guarantee. Mobile widths bound output
line length and may hide the end of a long identifier; JSON retains the complete value.
This deterministic copying rule has no failure-rate, timing or statistical model;
event ordering is serialized by the store transaction, and there are no rounding decisions.

To verify these scenarios, migration rollback, environment isolation and renderer bounds,
run this from a source checkout installed with the `test` extra:

```sh
python -m pytest -q tests/test_org_hierarchy.py tests/test_hooks.py tests/test_store_migration.py tests/test_coord_handoff.py -k project
```

## How a project's ending is recorded

`done` says that a session is over, not why: the coordinator of a project that met its charter,
of one the owner stopped or paused, and of one that moved to another session are all `done`.
The coordinator that closes a session therefore records an **outcome**, one of four words:

| Outcome | The project | Decides the project's state |
| --- | --- | --- |
| `completed` | met its charter | yes |
| `stopped` | was ended by the owner before that | yes |
| `paused` | is parked and can be resumed | yes |
| `handed-over` | goes on in another session | no: it ends one session only |

The objective is to never show a project as completed that is not, at the cost of sometimes not
showing one that is: the errors in that direction are repaired with one `org update --outcome`
per project. Nothing reads label text. The rules assume that:

1. whoever closes a project records its outcome on a coordinator session of that project;
2. the sessions of one project have the same `project`, themselves or through an ancestor;
3. the clocks that wrote `created_at` and `finished_at` agree, as on one computer.

**An outcome belongs to one finish.** Its record keeps the `finished_at` of the node, and it
counts only while the node is `done` or `released` with exactly that `finished_at`. A node that
finished at 10:00 as `completed`, started again at 11:00, and finished at 12:00 has no outcome
until one is recorded for 12:00. This holds too when an older `portula`, which does not know the
table, starts or finishes the node: that write changes `finished_at`, and so voids the record.

**A node's project** is its own `project`, else that of its nearest ancestor that has one.
Tagging a coordinator thus places its whole subtree.

**A project's state** comes from its coordinator sessions: its `project-coordinator` nodes or,
if it has none, its nodes without an ancestor in the same project. What an epic or a worker
records decides nothing, and neither does its failure: a project with a failed worker is
completed if its coordinator says so. The first rule that applies gives the state:

1. A node of the project, whatever its role, is `active` or `waiting`: **running**.
2. No coordinator session failed or has a record, even a voided one, other than
   `handed-over`: **no recorded outcome**.
3. The latest finish decides among the sessions that failed, that have an outcome
   other than `handed-over`, or that had one and ran again since (**restarted**). At the same
   instant, anything else wins over `completed`.
4. If that is `completed`, but a node of the project was created after it, or a coordinator
   session without a current outcome finished after it: **restarted**. A session closed as
   `handed-over` after the completion changes nothing, if it was created before.

For example, with `a` and `b` as coordinator sessions of one project (`tests/test_completed_view.py`
checks these and more):

| What happened | State | Why |
| --- | --- | --- |
| `a` 9:00–10:00 `handed-over`, `b` 10:00–11:00 `completed` | completed 11:00, took 2h | the handover decides nothing |
| `a` 9:00–10:00 `completed`, its worker runs until 12:00 | running, then completed 10:00 | the worker was created before 10:00 |
| `a` 9:00–10:00 `paused`, `b` 11:00–12:00 `completed` | completed 12:00 | the latest finish decides |
| `a` 9:00–10:00 `completed`, `b` 11:00–12:00 `handed-over` | restarted | `b` was created after 10:00 |
| `a` 9:00–10:00 `completed`, runs again 11:00–12:00, no new outcome | restarted | the record is of the 10:00 finish |
| `a` 9:00–10:00 `handed-over`, `b` 10:00–11:00 `completed`, `a` runs again 12:00–13:00, no new outcome | restarted | `a` finished after 11:00 and does not say how |
| `a` 9:00–12:00, no outcome, `b` 10:00–11:00 `completed` | running, then restarted | the same |
| `a` 9:00–12:00 `handed-over`, `b` 10:00–11:00 `completed` | running, then completed 11:00 | `a` was only left open |
| `a` 9:00–10:00 `completed`, `b` 9:00–11:00 failed | failed | the failure is later |
| a worker of `a` failed at 11:00, `a` 9:00–12:00 `completed` | completed 12:00 | a worker decides nothing |
| `a` 9:00–10:00, no outcome or `handed-over` only | no recorded outcome | nobody said how it ended |

To correct sessions that finished before outcomes were recorded, find them with
`portula org --all` and update each coordinator session of the project. Put the outcome on the
one that finished **last**, and `handed-over` on the others: after the completion, a session
without an outcome makes the project "restarted".

```sh
portula org update claude:first-session --project usage-billing --outcome handed-over
portula org update codex:last-session --project usage-billing --outcome completed
```

Close a session that was left open when its project completed with `--outcome handed-over`
too, or record that afterwards with `org update`; the project then stays completed. If the
session did more work on the project, record how the project ended on it instead.

Limits:

- An outcome is what a coordinator said; portula does not check it. A wrong one stays until
  someone records another.
- A short session of the project that starts after its completion, even a helper, makes it
  "restarted" until the project's outcome is recorded on that session too.
- Two coordinator sessions of one project with different `project` values are two projects.

## Interactive view: `portula tui`

`portula tui` runs in any terminal, and `Ctrl+] o` opens it beside a running coordinator
(see [isolated tmux session](#isolated-tmux-session)). It shows three tables, each with a detail pane for the selected row and a
status line with the state root, the open and total batons, any damaged batons,
and the time of the last read. It reads the store and asks tmux for its sessions off
the keyboard loop, one read at a time, so the view stays responsive; rows change in
place, and the cursor and scroll position stay where they are. It works from 80
columns up.

- **Org chart** (shown first): one row per org node in tree order, with `├─ `, `└─ `,
  and `│  ` leading to each node under its parent (tightening tree indentation and
  omitting redundant host prefixes when narrow so deep nested identifiers remain
  readable), from a portfolio coordinator down to leaf workers and reviewers, parent
  and child batons included. Columns: `STATE`, `PROJECT`, `ROLE`, `HOST`, `BATON`,
  `GEN` (the baton's generation), `NODE`, `LABEL`, and `AGE`. Embedded UUIDs and long
  hex segments in `NODE` are compacted in table rows (keeping short human IDs intact)
  while `BATON` and `GEN` stay compact so `PROJECT` and `LABEL` receive the primary
  horizontal width budget from 80 columns up. As in `portula org`, only `active` and
  `waiting` non-`probe` nodes and the ancestors that connect them are shown until
  probes (`P`) or history (`h`) are turned on, and a compact `!` prefix marks `STATE`
  for any node whose current fiber has a `conformance = 'violation'` event or whose
  `active`/`waiting` `pid` is no longer alive (preserving `PROJECT` and `LABEL` widths
  from 80 columns up). Projects stay pinned to their original birth order across host switches and
  continuations (with depth-safe iterative traversal across arbitrarily deep history).
  The scrollable detail pane (`[` / `]` or mouse wheel) shows the full uncompacted node
  ID, role, status, source (`baton`, `hook`, or `cli`), project, baton, generation, PID,
  host, session, agent, label, timestamps, full parent ID, child count, and compact
  ancestor lineage, plus the `portula attach --name NAME` command for an open baton.
  It opens on the top-level projects: see
  [expanding and collapsing the tree](#expanding-and-collapsing-the-tree).
- **Batons**: one row per baton. Columns: `STATE` (`active`, `pending_launch`,
  `released`, or `damaged`), `BATON`, `ROLE`, `PARENT`, `HOST`, `GEN`, `TMUX` (`alive`,
  `dead`, `absent`, or `—` when tmux cannot tell or the session belongs to something
  else; the column is named `ZELLIJ` on Windows), `FOLDER` (the start folder), `SWAPS` (handoffs since the baton started),
  and `AGE`. The detail pane has the baton's state, role, start folder, tmux socket and
  session, attach command, and latest handoff.
- **Projects**: one row per project across all states (running projects first, then paused,
  stopped, failed, restarted, completed, and unrecorded projects newest first), whatever the
  number of coordinator sessions it had. See [projects view](#projects-view).

| Key | Action |
| --- | --- |
| `v`, `Tab` | Switch between the org chart, the batons, and the projects. |
| `Enter` | Everything about the selected row, kept current while open: a node with its full ID, project, PID (and dead-PID warning when stale), ancestors, direct children, baton, and chronological fiber timeline (`seq`, timestamp, transition, `/proc` vs `env` provenance, conformance/anomaly, `step_wall_seconds`); a baton with its whole handoff log, oldest first; a project with all its coordinator sessions and their outcomes. |
| `Space` | Trees (the org chart and the projects view): expand or collapse the selected node. |
| `Right` | Trees: expand a collapsed node, or go to the first child of an expanded one. |
| `Left` | Trees: collapse an expanded node, or go to the parent of a collapsed node or a leaf. |
| `E` | Trees: expand every node. |
| `C` | Trees: collapse back to the projects, as at startup. |
| `Shift+Left`, `Shift+Right` | Trees: scroll sideways when the terminal is too narrow for every column. In the batons table, `Left` and `Right` do that. |
| `[`, `]` | Scroll the detail pane up or down. |
| `h` | Show or hide history: `done`, `failed`, and `released` nodes (plus `probe` fibers), and released batons. The projects view always includes it. |
| `P` | Show or hide stateless `probe` fibers (`[probes]` appears in the header while enabled). |
| `b` | Filter by baton (its subtree, as `portula org --baton`). |
| `p` | Filter the org chart and the projects view by project (choices rebuilt from the current store snapshot; keeps matching nodes and their connecting ancestors, as `portula org --project`). |
| `f` | Filter by role; matching nodes of the org chart keep the ancestors that connect them. |
| `o` | Filter by host. |
| `m` | Preview the org chart as `portula org --format mobile` and `--format mermaid` print it for the current baton, project, and history filters, to read or copy into a chat. |
| `r` | Read the store now. |
| `?` | List the keys. |
| `q` | Quit. |

In a filter picker, type to narrow the choices, press `Tab` to reach the list, `Enter`
to apply, and `Esc` to keep the current filter; typing `all` reaches the first entry,
which lifts the filter.

### Expanding and collapsing the tree

The org chart opens as an overview: which projects exist, and how much runs below each.
In `NODE`, `▼` marks a node whose children are shown, and `▶` a collapsed node, followed by
the number of nodes it hides at every level below it. A leaf, which has no children in the
view, has no marker. For example, a portfolio baton has three projects; `pj:alpha` has one
epic with a worker and a reviewer, `pj:beta` has one worker, and `pj:gamma` has nothing yet:

```text
▼ baton:portfolio
├─ ▶3 pj:alpha        3 = the epic + its worker + its reviewer
├─ ▶1 pj:beta
└─ pj:gamma
```

- **Startup rule:** a node starts collapsed if it is directly below a root of the view (a
  top-level project), and expanded at every other depth, whatever its role. Expanding
  `pj:alpha` for the first time therefore shows its whole subtree at once. A root is a node
  without a parent in the view, so with `--baton NAME` it is that baton, and the nodes
  directly below it start collapsed. The rule uses the depth at which the view first shows
  a node: one that started collapsed under a baton filter stays collapsed after the filter
  is lifted, even deep inside a project. `C` starts over from the depths in the current view.
- **New nodes** follow the same rule when they first appear. A new project is collapsed. A
  new worker below `pj:alpha` stays hidden, and `▶3` becomes `▶4`; below an expanded
  node, it is shown. `pj:gamma` becomes `▶1` with its first child. A node that you did not
  expand or collapse yourself follows the rule again when it gets another parent.
- **What is kept:** the state of every node and the selected row stay through the periodic
  read, a resize, a switch to another view, and the filters and history, until you quit.
  Collapsing a node keeps the state of the nodes inside it.
- **Selection:** when the selected row becomes hidden inside a collapsed node, the selection
  moves to that node. A filter that leaves the selected row out altogether moves it to a
  remaining row, and lifting the filter does not move it back.
- **Filters do not expand anything.** A match inside a collapsed node is counted there, and
  the count covers only the nodes that pass the filters: with the role filter on
  `reviewer`, `pj:alpha` shows `▶2` (the reviewer and the epic that connects it). Press
  `E` to see the matches.

Collapsing changes only which rows this table shows. The header still counts the active and
waiting nodes inside collapsed ones, and the `m` preview and `portula org` still print the
whole chart. A `!` in `STATE` belongs to its own row, so a collapsed node does not
show that a node inside it has one; press `E` to look for them, or use
`portula org events --violations` and `portula org audit`.

### Projects view

The third view shows every project across all states without requiring `h`. It opens collapsed,
with one row per project, whose columns are `STATE`, `PROJECT / NODE`, `FINISHED` (UTC, or `—`
while running), `TOOK` (elapsed time while running, or from the project's first node to its
finish), `LABEL` (of the session that decided it), and `ROLE`:

```text
STATE      PROJECT / NODE     FINISHED         TOOK LABEL
active     ▶17 search-index   —                31d  search-index: rebuild the search …
no outcome ▶17 theme-tokens   2026-11-26 08:30 23h  theme-tokens: one source for the…
restarted  ▶42 rate-limits    2026-11-23 16:30 1d   rate-limits: per-tenant rate lim…
no outcome ▶25 audit-log      2026-11-17 16:30 1d   audit-log: append-only audit log
failed     ▶33 invoice-pdf    2026-11-15 00:30 1d   invoice-pdf: render invoices as …
paused     ▶17 cursor-pagina… 2026-11-11 08:30 23h  cursor-pagination: cursor pagina…
stopped    ▶25 trace-export   2026-11-08 16:30 1d   trace-export: export request tra…
completed  ▶33 retry-headers  2026-11-06 00:30 1d   retry-headers: keep Retry-After …
completed  ▶34 usage-billing  2026-11-03 08:30 1d   usage-billing: ship usage-based …
—          ▶3 (no project)    —                —    —
```

- **What is listed:** first the running projects (`active` or `waiting`), sorted by most recent
  activity. Next all non-running projects (`paused`, `stopped`, `failed`, `restarted`,
  `completed`, and `no outcome`), sorted by most recent finish. Last, in one group, the
  finished nodes without a project and the ancestors that connect them.
  [How a project's ending is recorded](#how-a-projects-ending-is-recorded) has the state rules.
- **Folding** works as [above](#expanding-and-collapsing-the-tree), with one difference: here
  each project is a root, and the projects are what starts collapsed, and so do the
  coordinator sessions in the group without a project. `▶33` counts every
  coordinator, epic, worker, and reviewer of the project. The two trees keep their expanded
  nodes and their selected row separately.
- **Header:** the number of running projects and of completed ones, among those that have a
  node that passes the filters. `(+2 untagged)` after it counts running project coordinators
  without a project, whose projects cannot be told apart.
- **Filters** by baton, project, role, and host choose rows as in the org chart. They never
  change a state: with a baton filter, a project that runs under another baton is still shown
  as running.
- The detail pane of a project names the session that decided it (with elapsed time for running
  projects), and for a project without an outcome, the command that records one.
- In a terminal narrower than 80 columns, `FINISHED` has the date alone, and `ROLE` may need
  `Shift+Right`.

Without Textual (for example after `pip install --no-deps portula`), `portula tui`
prints what is missing, names `portula org` as the scriptable view, and exits `2`.
Every other command works without it.

## Single-baton coordinator and automatic handoff

[How the baton protocol keeps one coordinator](baton-protocol.md) explains the rules below and
their limits.

A successor may be another vendor's program. The `coordinator-handoff` skill therefore keeps
handoff state on tracker tickets and in this store, never on a provider-internal board, and
writes literal URLs, `owner/repo#N` references and plain paths rather than `[label](target)`
or `file://` links. A handoff stops no detached
[project coordinator](#project-coordinators-launched-from-the-portfolio).

Running `claude`, `codex`, or `agy` directly continues to work normally with
manual handoffs. When you opt into `portula coord`, `portula.sqlite3` tracks each baton in `coordinator_baton`
alongside an append-only `coordinator_handoffs` audit log. All baton writes run
inside `BEGIN IMMEDIATE` with compare-and-swap on `expected_generation` (and
caller `(host, session_id)` validation) so concurrent handoffs fail closed
without split-brain. An agent session that the coordinator started cannot hand off or
release the baton, although it inherits the coordinator's environment. Neither can any
other process that has this environment but does not run in the coordinator's pane, such
as an agent that was detached from it, or a session of a Codex background server that the
coordinator's child started. Agents are recognized by program name, with the limit
described under [session hooks](#session-hooks). The coordinator
still can after `/clear`, and a plain terminal always can. If a host runs its tools in a
sandbox that hides other processes, portula cannot see which session runs the command and
goes by the environment and the session ID alone.

### Isolated tmux session

The [multiplexer boundary](mux-backend.md) explains target resolution, session
ownership, batch probes, and how the coordinator uses the tmux backend. On Windows, read
[native Windows](#native-windows) instead of this section.

`portula coord` and `portula attach` run every coordinator TUI inside a dedicated
tmux server, never your own:

- **Socket:** `tmux -L portula-<hash>`, where `<hash>` is the first 12 hex digits
  of the SHA-256 of the resolved state root, so the user has one server with one
  session per baton. Sessions are named `portula-<name>`. In a name with
  characters other than letters, digits, `_`, and `-`, those become `_` and `+<hash>` is
  added, so two batons never share a session name. Each session also records its
  baton in the tmux option `@portula-baton`; portula never attaches to, reuses,
  or kills a session that was not started for the same baton, and reports it instead.
- **Config:** `<state-root>/tmux.conf`, rewritten atomically on each launch
  (symlinks are refused; `~/.tmux.conf` is never read or written). It sets
  `tmux-256color` with RGB, extended keys (CSI u where tmux supports it), passthrough,
  focus events, clipboard, mouse, a 10 ms escape time, and 50 000 lines of
  history.
- **Session starts:** `portula coord` and `portula attach` that need to start a
  session take an exclusive lock on `<state-root>/coord-start.<session>.lock` (mode
  `0600`, symlinks refused, never deleted), so only one caller per baton starts a
  session at a time and other batons never wait. A caller that cannot get the lock within 20 seconds exits
  with an error naming the file; retry it once the other call has finished.
  Attaching to a session that is already running does not take the lock.
- **Keys**. The prefix table contains only `Ctrl+] d` to detach, `Ctrl+] Ctrl+]`
  to send a literal `Ctrl+]`, `Ctrl+] o` to toggle
  [`portula tui`](#interactive-view-portula-tui) in a right-hand split pane (~45%
  width, never floating) while keeping focus in the coordinator chat pane, `Ctrl+] Space`
  to toggle an open org-chart split between side-by-side and top/bottom without
  moving focus (a safe no-op when only one pane or no org pane is open), and `Ctrl+] Left`,
  `Ctrl+] Right`, and `Ctrl+] ;` to move focus between the panes (mouse clicks
  also work, and `Ctrl+] ;` switches panes in either orientation). Press `q` inside
  the org pane (or `Ctrl+] o` from either pane) to close it; reopening with `Ctrl+] o`
  starts side-by-side by default. Without Textual the split pane shows `portula org` until you press
  Enter. The org pane stays open across `portula handoff` generation switches and
  closes together with the session on permanent exit or release. Pane mouse
  support stays enabled. Status-bar right-click and wheel bindings are disabled.
  Attaching reloads these bindings on a server started by an earlier Portula
  version.
- **Nested attachment**. `portula coord` and `portula attach` work from another
  tmux session, including one on the same server. They refuse attachment from
  the destination session or from a session the destination already displays
  through nested clients. Use `portula coord --no-attach` or
  `portula attach --print-command` to inspect the session from its own pane.
  See [how Portula checks tmux attachments](tmux-attachment.md).
- **Status bar:** a top bar shows
  `[portula coord] baton:<name> · <role> · <folder> · gen:<N> · <host>` (the role is
  shortened, as in `portfolio-coord`, and the folder is the start folder's repository or
  worktree) and `org: Ctrl+] o · layout: Ctrl+] Space · detach: Ctrl+] d`, updated each time the pane launches a host. `#` and `%`
  in repository or baton names are escaped, so they render literally
  instead of expanding as tmux formats or dates.
- **Environment:** the pane receives the environment of the `portula coord` or
  `portula attach` call that starts its session (except `TMUX`, `TMUX_PANE`,
  `TERM*`, and host session IDs), even when the tmux server is
  already running, so `claude`, `codex`, and `agy` resolve from the same `PATH`.
  It is handed over in a private (`0600`) file in the state root, which the pane
  deletes as it starts; values are never passed as tmux arguments, where other
  local users could read them.

The pane runs the internal `portula _coord-run` loop, which supervises the host as a
child process in the foreground of the pane. While the host runs, the loop reads
`coordinator_baton` every 0.5 seconds. Once `baton.generation > attached_generation`
or `status == 'released'`, nobody has to type `/exit`: the host gets
`handoff_grace_seconds` (default 5) to finish its output and leave by itself, then
on Linux and macOS `SIGTERM` is sent to its process group, followed by `SIGKILL` after
`handoff_terminate_seconds` (default 5). On Windows, the supervisor starts the host
suspended, assigns it to a job object, then resumes it; after the grace window the job
ends together, regardless of whether a child's launcher is still alive. A deliberate
detached child can survive by starting with `CREATE_BREAKAWAY_FROM_JOB`. The current
detached CLI launch template is POSIX-only. The POSIX loop then restores the terminal;
Windows does not restore console mode after ending the job. An unchanged baton never ends
a host, a failed read of the baton is retried at the next poll, and `--no-loop` attachments
are not ended at all.
Each attachment in the `--json` result of the loop says how it ended:
`"ended": "self-exit"` or `"ended": "supervisor-terminated"`. `SIGINT` sent to the
loop is passed on to the host; `SIGTERM` and `SIGHUP` end the host with the loop, so
it is never left behind. [The baton protocol](baton-protocol.md)
derives the bounds and their limits.

When a host has exited, the loop
re-reads `coordinator_baton`: if `baton.generation > attached_generation` and
`status != 'released'`, it updates the status bar, transitions
`pending_launch -> active` (clearing `pending_prompt`), and launches the successor
host in the same pane, whether or not a terminal is attached. If the generation
did not change (`/exit` without a handoff) or the baton was released, the loop
exits `0` and the tmux session closes, returning an attached terminal to its
shell. A later `portula attach` recreates the session from the persisted baton.
If the loop fails (for example, a host executable disappears), the pane shows
the error and waits for Enter before closing.

### Failover by the supervisor

A host at a hard limit cannot run `portula handoff`. The pane loop therefore also looks
at the quota, every `quota_check_seconds` (default 60) while a host runs, through the live
refresh described under "Live refresh and hard exhaustion" below. The refresh can take two
minutes, so it runs beside the 0.5-second read of the baton and never delays a handoff
or release. When the active host is hard-exhausted (a `session_5h` or `weekly_7d` window
at 100% that has not reset, or `rate_limited`) and another host is an eligible target
whose program is on the pane's `PATH` (on Windows as a native `.exe`), the loop:

1. writes a recovery prompt from the store alone: the baton (name, role, generation,
   hosts, start folder), the active and waiting org nodes under it, and its latest
   ledger events. The same store gives the same text byte for byte, at most 8000
   characters of plain text. References, labels and paths are printed exactly as
   recorded, with their spaces and tabs; what does not fit is left out as a whole line
   and never shortened. It tells the successor that it resumes after quota exhaustion
   and has to reconcile the tickets first;
2. hands the baton to the first eligible target in `host_priority` order with the
   trigger `quota-exhausted`, expecting the generation that the host was attached
   under; and
3. ends the exhausted host as after any handoff, but without the grace window, and
   launches the successor in the same pane.

The loop does **not** fail over:

- a host that is only low (no window at 100%) or whose usage is unknown. Leaving
  early stays the job of `portula handoff --auto`. When that found no host under its host
  limit, the loop makes the requested handoff later (see
  [waiting for a host](#waiting-for-a-host));
- while an org node under the baton is in `waiting` status (a pending owner approval).
  The status bar says `<host> out of quota: failover paused, <node> is waiting` until
  the node leaves that status, for example with `portula org update NODE --status active`;
- without an eligible target. The baton stays, the status bar says
  `<host> out of quota: no host can take over`, or with agroute's limits
  `<host> out of quota: waiting for <other> (resets <time>)`, and every later check asks again;
- when a handoff or release reached the store first. The loop's write is refused with a
  generation conflict, and it follows the baton as after any handoff;
- within `failover_min_interval_seconds` (default 1800) of the last `quota-exhausted`
  handoff of the same baton, read from the handoff log. `0` turns the wait off;
- from a quota check that was started for the holder before: a result that arrives
  after the baton moved is dropped, and a new check is started for the new holder;
- for a `--no-loop` attachment, which has no successor.

Quota stays optional. Without `agr` on `PATH` and without `quota_cmd`, with
`quota_cmd = []`, or when the quota command fails, the check is skipped and the session
runs as before; the next check tries again.

A quota check that is still running when the pane closes is not ended with it: the
snapshot command and the probe, which runs in a session of its own, end by their own
timeouts, at most 124 seconds later with the defaults.

The host owns the screen while it runs, so the loop keeps what it has to say (one line
per skipped check, pause, or failover; a reason is said once for each time that a host
holds the baton) and writes it to the pane as `[portula coord] ...` lines when that host
has left. The `--json` result carries the same lines as `supervisor.log`, and each
attachment says in `stopped_for` why its host had to go: `"quota-exhausted"` (also when
the host left by itself after the failover), `"handoff"`, `"released"`, or `null` when
the host left with the baton still its own. The failover and its reason are also in the
handoff log (`portula status`, `portula org events`, `portula org audit`, and the history
of `portula tui`). [The baton protocol](baton-protocol.md#failing-over-when-the-holder-has-no-quota-left)
derives the rules, the timing, and the limits.

### Native Windows

On native Windows, `portula coord` and `portula attach` run each coordinator in an isolated
Zellij session. The commands, the handoff rules, and the pane loop described above are the
same. These parts differ:

- **Zellij versions.** portula accepts a native `zellij.exe` on `PATH` that is 0.44.0 or
  newer, except 0.46.0, whose floating setup screen cannot be turned off. 0.44.x, 0.45.x, and
  0.46.1 pass. A `zellij.cmd` shim or a `zellij.exe` in the current folder is not used. If
  the check fails, `coord` and `attach` exit with an error, and `coord` has created no state.
- **No fallback.** portula never uses tmux, WSL, or a foreground coordinator on Windows, and
  it has no `--no-mux` option. Python inside WSL is Linux and uses tmux there; Python from
  MSYS2 or Cygwin that does not report `win32` as its platform also uses tmux.
- **State and configuration.** The state root is `%LOCALAPPDATA%\portula` and the user's
  configuration is `%APPDATA%\portula\portula.toml`. If a variable is missing or not an
  absolute path, portula asks Windows for the folder. `--state-dir`, `PORTULA_STATE_DIR`,
  `state_dir`, and `--config` work as on Linux. Instead of checking modes, portula refuses a
  state root that another account owns or can access, and it refuses junctions and other
  reparse points as it does symlinks. See
  [Windows private files and locking](windows-files.md).
- **Sessions.** Each baton has a session named `portula-<name>-<hash>`. Its generated
  configuration is in `<state-root>\zellij\<session>\`, and your own Zellij configuration
  and sessions are not touched. The tab title shows the status that the tmux status bar shows.
- **JSON.** `coord` and `attach` describe the session under `mux`, with
  `"backend": "zellij"`, instead of under `tmux`. New batons have `launch_mode = "zellij"`.
- **Programs.** Hosts, `agr`, and `howhard` are looked up on `PATH` only, never in the current
  folder.

The live org chart opens as a tiled pane to the right of the coordinator, about 45% wide. It
is never a floating pane, and a second one never stays open.

| Keys | Action |
| --- | --- |
| `Ctrl+] o` | Open the org chart side-by-side; press it again from either pane to close it. The focus stays in, or returns to, the coordinator. |
| `Ctrl+] Space` | Toggle an open org-chart split between side-by-side and top/bottom (safe no-op when only the coordinator pane is open). |
| `Ctrl+] Left`, `Ctrl+] Right` | Move the focus to the pane on that side. |
| `Ctrl+] ;` | Move the focus to the other pane (in either split orientation). |
| `q` | In the org chart: close it. |
| `Ctrl+] d` | Detach; the coordinator and an open org chart keep running. |
| `Ctrl+] Ctrl+]` | Send `Ctrl+]` to the host. |
| `Ctrl+] Esc` | Cancel after `Ctrl+]`. |

An open chart survives a handoff, which restarts only the host in the coordinator's pane. It
closes with the session when the host exits without a handoff. After
`portula handoff --release`, the loop ends the host within seconds and closes both; only
with `portula attach --no-loop` do they stay open until the host exits by itself.
Without Textual the pane prints `portula org` and closes when you press Enter.

**Known limits:**

- Windows CI exercises the wheel, synthetic console detach and reattach, handoff, and
  release on Windows Server 2025 with Zellij 0.46.2 and stand-in hosts. The
  [Windows report](windows-and-mux-backend.md#what-still-needs-a-run-on-windows) lists the
  remaining desktop and real-host checks.
- Zellij releases newer than 0.46.2 are accepted without having been tried.
- If Zellij refuses to resize the new pane, the org chart keeps half the width. Pressing
  `Ctrl+] o` several times within a moment can leave no chart or a very narrow one.
  A Zellij session started by an earlier release before `layout.kdl` defined swap layouts
  gets the `Ctrl+] Space` binding on `portula attach`, while the custom side-by-side /
  top-bottom swap layouts apply when the session is recreated.
- After `Ctrl+]`, a key that portula does not bind, such as a capital letter or punctuation,
  is swallowed, and portula keeps waiting for one of its keys. Press `Esc` to get out.
- portula refuses to attach from inside the same session, but it does not detect a longer
  loop of nested sessions. See [how Portula checks tmux attachments](tmux-attachment.md).
- The text forms of `portula org` contain characters that some Windows code pages lack. When
  the output goes to a pipe or a file in such a code page, the command fails with
  `UnicodeEncodeError`. Set `$env:PYTHONUTF8 = "1"` first, or use `--json`, which is plain ASCII.
  [Issue #84](https://github.com/xu-hao/portula/issues/84) tracks this.
- If a host starts through a launcher that is itself a host process, portula can take the
  coordinator for a nested agent, which gets no role and cannot hand off. See
  [Windows process identity](win32-process.md#limits-and-safeguards).

[The Zellij backend](mux-backend.md#the-zellij-backend-on-native-windows) explains the version
gate, session ownership, start and stop, and the remaining limits.

### Exported environment and host mechanics

Coordinator TUIs receive `PORTULA_COORD_MANAGED=1`, `PORTULA_BATON_NAME`,
`PORTULA_BATON_ROLE`, `PORTULA_BATON_GENERATION`, `PORTULA_ROLE` (the baton's role),
`PORTULA_STATE_DIR`, and `PORTULA_HOST`, and never the `PORTULA_PARENT_NODE`,
`PORTULA_LABEL`, or `PORTULA_PROJECT` of the session that ran `portula coord`. With these set, `portula hook session-start`
appends `portula coord: managed coordinator baton=<name> generation=<N>
host=<host>` to the session summary (plus concise conversational front-door guidance
when the managed baton's role is `portfolio-coordinator`) and, for Claude Code, emits the
one-line `portula coord: managed coordinator baton=...` banner as a visible top-level
`systemMessage`. Every baton launches with
`launch_mode = "tmux"` (`"zellij"` on Windows), except successors pre-created with `codex-queue` or
`agy-ls`.

- **Claude Code (`claude`):** launches with
  `claude --session-id <uuid> -n "portula coord (<name> · gen <N>)" [prompt]`
  and later resumes with `claude --resume <uuid> -n ...`, so the prompt box and
  the `/resume` picker show the managed coordinator. `--pre-create` is a no-op
  for Claude (`pre_created = false`) because the pane launches it directly.
- **Codex (`codex`):** launches via `codex --no-daemon [prompt]` or resumes an existing
  session via `codex resume --no-daemon <session_id> [prompt]`. When an active baton has
  no recorded ID and no pending prompt, recreating its pane opens `codex resume --no-daemon`
  so you can choose the coordinator conversation. This covers an exit before the trusted
  session-start hook records the ID. After its hook records your choice, later attaches
  resume that exact conversation. New generations (`--force-new` included) and pending
  prompts without an ID start fresh. See the
  [conversation recovery rule](baton-protocol.md#recovering-the-coordinators-conversation).
  By default Codex terminals share one background server, which runs the hooks and tools of all of them
  with the environment of the terminal that started it. A coordinator there could get
  another baton's environment, and portula could not tell it from other sessions.
  portula looks for the option in `codex --help` at each launch and leaves it out for an
  older Codex without it. `--pre-create` uses `codex queue`, which needs the shared
  server, so it is skipped (`pre_created = false`) and the pane delivers the prompt
  itself. Only for a Codex without `--no-daemon` does `--pre-create` with
  `--resume-session-id` run
  `codex queue --thread <session_id> --message <prompt> --resume`.
- **Antigravity (`agy`):** launches interactively via `agy -i=<prompt>` (or
  `agy`) and re-attaches via `agy -r <session_id>` (appending `-i=<prompt>`
  when delivering a pending prompt). With `--pre-create` when
  `ANTIGRAVITY_LS_ADDRESS` and `ANTIGRAVITY_CSRF_TOKEN` are set in the
  environment, creates the conversation over local HTTP using stdlib
  `urllib.request` (`ConversationService.CreateConversation`).

### Hosts on Windows

Install `claude`, `codex`, and `agy` as native `.exe` programs. Windows runs a `.cmd` or
`.bat` through `cmd.exe`, which could cut the coordinator's prompt at a newline or run
parts of it as commands, so portula never starts a host that way:

- A native `.exe` in any `PATH` folder is used, even when a `.cmd` of the same host
  is in an earlier folder.
- If only a batch file is found, `portula coord`, `portula attach`, and
  `portula handoff --to` fail with an error that names it, before the store or baton
  changes. The pending prompt stays on the baton. A running session is left alone, but
  one whose coordinator has already exited may be cleaned up before the error.
- Automatic host selection skips such a host, also with `--force`, and gives the
  reason under `hosts` or in the error.

Windows allows a batch `agr` or custom `[coord].quota_cmd` when its path and
arguments pass the checks for characters interpreted by `cmd.exe`. Each invocation
runs in a fresh, initially empty, user-only directory under `portula-quota` in
Local AppData. If portula cannot prepare and verify that directory, the command
does not run. See the [Windows report](windows-and-mux-backend.md#what-still-needs-a-run-on-windows).

### Conversations

`portula attach` resumes the coordinator's own conversation on all three hosts. The
`session-start` hook records the session ID of the conversation that the launched coordinator
is in, as one compare-and-swap that applies only while the baton is open with the same generation and
host; the generation does not change. After `/clear`, `/new`, or a
resume of another conversation in the same host process, the latest one is recorded and the
conversation it replaces is released from `sessions`. Helper agents never change it: Claude
Code marks a subagent's hooks with `agent_id` (`agent_type` alone does not, since
`claude --agent` sets it for the main session), Antigravity sends
`rootConversationId` equal to `conversationId` only for a top-level conversation (CLI 1.5.22
and later), and Codex gives a subagent's hooks the parent session ID. A late hook of an
earlier generation, and a session started by the coordinator never change the baton. A
conversation that another open baton holds, or held in its handoff log, is not recorded for this
baton either, and the check runs in the same write transaction. That is the one rule:
a baton's conversations are its own while it is open, and free again once it is released.
The hook then gives no role and exports nothing for the session; it shows one line, such as
`portula: this conversation belongs to baton 'ops', so baton 'other' keeps its own.`
`portula handoff --resume-session-id` refuses such a conversation before anything changes: the
message names the ID and the other baton. Choose another conversation, or leave the option
out to start a new one. A handoff or release never changes the row of a conversation that an open
baton holds, even when the caller's session ID is that conversation. Returning to a conversation
this baton held keeps working, including one released by `/clear` or `/new`, and one it
handed off and got back.

Attach resumes the recorded conversation with `claude --resume`, `codex resume --no-daemon`, or `agy
-r`. If Claude Code or Codex exits with status 1 at once, the saved conversation could not be
reopened. Attach then keeps it on the baton, starts one new conversation with the same pending
prompt, and prints `[portula coord] saved conversation <id> could not be reopened; starting a new
<host> conversation` in the pane. While that conversation runs, the status bar shows `saved chat not
reopened`: the hosts clear the pane when they start, so the status bar is the lasting sign. The new
conversation replaces the saved one on the baton only once it has really started, so a replacement
that also fails at once leaves the saved one there. For Codex the saved one stays until the hook
records a new conversation, which Codex runs only at the first prompt; a replacement closed before
that does not lose it, and the next attach tries the saved one again. A conversation that the hook
records meanwhile is never overwritten. A handoff or release that lands while the resume is failing
is followed instead, with no replacement. A resume that runs for more than 10 seconds before it
fails is not replaced, and a replacement is never retried. Antigravity starts a new conversation
silently when the saved one cannot be reopened, so attach cannot see that case.

Until the Codex plugin hook is trusted (see [session hooks](#session-hooks)), no Codex
conversation ID is recorded. Recreating an active baton with no ID and no pending prompt
opens Codex's resume picker; choose the coordinator conversation. New launches and pending
prompts without an ID stay fresh. A trusted hook records your choice for later attaches;
see the [recovery decision](baton-protocol.md#recovering-the-coordinators-conversation).
Antigravity sends `rootConversationId` only from CLI 1.5.22 on. An older one gets the role,
but its conversation is not recorded on the baton, so `portula attach` starts a new
conversation.

For a handoff without `--prompt`, `--prompt-file`, or `--resume-session-id`, the
successor receives the immediately outgoing holder's host and exact session ID as
reference data. It uses its own permitted read-only history access to consult that
conversation, checks current project state, and keeps pending approvals pending.
Portula never reads host history. If the source ID or history is unavailable, the
successor says so and continues from recorded state without guessing a chat. The
same rule applies to manual, automatic, queued, and hard-quota transfers; an
explicit prompt or destination resume keeps its original behavior. See the
[continuation protocol](handoff-continuity.md).

### Quota evaluation

The quota override changes only how portula fetches snapshots. Setting
`quota_cmd = []` disables snapshots and prevents implicit host selection.
Neither setting waives the companion check for `coord`. Explicit `portula coord --host`
and `portula handoff --to` never invoke a quota command. When `--auto`, `--check`,
or implicit host selection runs, `portula` invokes `[coord].quota_cmd` (or
`agr usage show --json` by default) and strictly validates
`agroute-usage-snapshot-v1`. For `--auto` and `--check` the command runs in the
baton's start folder, so the answer does not depend on where you run portula; if that
folder is gone, and when `portula coord` chooses a host for a new baton, it runs in the
current folder. On Windows, a batch quota command always uses the private scratch
directory described under [hosts on Windows](#hosts-on-windows). Use absolute
paths for project files because relative paths resolve inside that empty directory.

- **agroute's host limit decides** when the snapshot has agroute's `quota_limits`. The host
  limit is the cutoff minus the host reserve, for example 95% - 5% = 90% used, or less when
  agroute's dollar reserve is worth more. `effective_headroom_pct` is the smallest
  "host limit minus used" over the reported windows: at 84% used it is 6.
  - The active host is low-credit exactly when `eligible_as_host_native` is `false`.
  - Another host is an eligible target exactly when agroute allows it: `enabled` is `true`,
    `rate_limited` is `false`, `cooldown_until` is `null`, and `eligible_as_host_native` is
    `true`. With a limit of 90%, 89.9% used is accepted and 90% is not. `--force` does not
    change this.
  - A host limit of 100% leaves no reserve; `handoff --check` prints a `note:` line about it.
- **portula's percentages decide** when the snapshot has no such limits (an older agroute, or
  another `quota_cmd`). `effective_headroom_pct` is then `min(100 - used_pct)`; the active host
  is also low-credit at `effective_headroom_pct <= low_headroom_pct`, and a target also needs
  `effective_headroom_pct >= min_target_headroom_pct`, which `--force` waives.
- Under either rule targets are ranked by highest headroom, then `host_priority`, and a host
  that is only a batch file (see [hosts on Windows](#hosts-on-windows)) is never one. The
  first host of a new baton is chosen by the same rule.
- The output names the rule: `rule` in JSON (`agroute_host_limit` or `portula_percentages`,
  also for each host) and a `rule:` line in text. If the configuration sets
  `low_headroom_pct` or `min_target_headroom_pct` while agroute's limits decide, `notices`
  and a `note:` line say that they are not used and what to set in agroute instead. The text
  compares headroom with `low_headroom_pct` only when `portula_percentages` decides; with
  agroute's limits, headroom is explained against the host limit.
- `--auto` enforces `cooldown_seconds` against `last_handoff_at`, which `--force` bypasses.
  When there is no eligible target, `--auto` returns a structured `no_eligible_target` result
  without releasing the active baton.

[Leaving early](quota-exhaustion.md#leaving-early-agroutes-host-limit) derives the rule, with
worked numbers and the cases where it must not trigger.

#### Waiting for a host

With agroute's limits, `no_eligible_target` means that portula waits. `waiting` in the JSON
result, a `waiting:` line, and the status bar name the hosts whose quota comes back, the first
one first, and when, if agroute reports the time (`next_reset_at`). A model-tier refusal is
included, and its reset time is shown when agroute reports it:

```text
waiting: agroute allows neither codex nor another host now; portula keeps the baton on codex, waiting for claude (resets 2026-12-16T10:00:00Z)
```

`handoff --check` is read-only; it does not keep a request. When `waiting` is set and
`handoff_requested` is `false`, run `handoff --auto --reason TEXT` (adding
`--prompt-file PATH` when you have an explicit successor prompt) to register one.
It keeps the optional prompt and reason in `handoff-request-<hash>.json` in the state
folder (`handoff_requested` is then `true`, there and in `--check`). If agroute refuses the
active host and `--auto` cannot hand off because the cooldown is active, it also keeps or
replaces the request and reports `handoff_requested: true`.

The request is bound to the active baton generation and the reset time of the limiting active
window. It is dropped when that reset passes, when the active host becomes allowed again, or
by any handoff, release or new baton. A current request with `"reset_at": null` stays loadable
and cannot expire by time alone, while portula drops a legacy request missing the `reset_at`
key on first read after upgrade because its age is unknown.

A running pane loop checks again every `quota_check_seconds` and makes the handoff, with
trigger `low-credit`, as soon as agroute allows a host, the cooldown has passed and no org
node under the baton is `waiting`. A closed pane looks again after
`portula attach`; an attachment started with `--no-loop` does not. `--pre-create`
is not kept. An explicit `--resume-session-id` cannot be queued before a target
is selected: `--auto` returns an error and leaves the request unchanged; retry
when a target is available. If the active host becomes hard-exhausted while a pending
request has no prompt, the pane uses the normal failover path and sends its recovery prompt.

A later `--auto` replaces the request. It is dropped when the active host is under its limit
again, and by any handoff, release or new baton. To cancel it, delete the file.

#### Live refresh and hard exhaustion

`portula.quota` has two functions for a coordinator supervisor. The pane loop of
`portula coord` calls them for its [failover](#failover-by-the-supervisor);
`handoff --check` and `handoff --auto` do not, and behave as described above.
[How portula decides that a host has nothing left](quota-exhaustion.md) derives the
rules, with worked cases and limits.

- `refresh_usage_snapshot` reads a snapshot as above. An enabled host's evidence is
  outdated when it was measured more than `quota_stale_after_seconds` ago, when a window's
  `reset_at` has passed, or when it is missing. A window without a percentage counts as
  missing, which is how `agr usage show` prints one that has reset, unless the provider
  reported it empty. Then portula runs `agr usage probe --json`, found on `PATH` like the
  default quota command, and reads the snapshot again. A probe that agroute recorded, or that
  the caller made, within `quota_stale_after_seconds` is not repeated. The probe gets no
  input and is ended after `quota_probe_timeout_seconds` (on Linux and macOS with its process
  group).
- A caller passes its last snapshot back as `previous`. It dates a reset that `agr` has since
  blanked, so that an earlier probe does not delay the next one, and it restores the
  percentage that `agr` drops from an old, unexpired window after a failed probe. A window that
  `agr` marks `allowed` is not restored, so that a lifted refusal does not stay at 100%.
- With `quota_cmd` set, portula never probes, even if it names the default command. A skip
  or failed probe is reported with its reason and does not raise. With no snapshot source at
  all (`agr` absent, or `quota_cmd = []`) no snapshot is returned. A quota command that
  fails is still an error.
- An unavailable default `agr` reports `agr_not_found` when the executable lookup finds
  nothing, or `agr_refused` when it finds a Windows batch-file path that `cmd.exe` would
  alter. The reason and detail preserve that lookup's result if `PATH` changes afterward;
  a later refresh searches again.
- `evaluate_hard_exhaustion` reports the active host as exhausted when its `session_5h` or
  `weekly_7d` window is at 100% used and has not reset, or when it is `rate_limited`. Unknown
  usage and low but nonzero headroom are not exhaustion. An eligible target passes the
  availability rules above (the batch-file rule only when the caller gives the refused hosts
  as `unstartable`), without agroute's limits also has known headroom above 0% and at least
  `min_target_headroom_pct`, and is ordered by `host_priority` (not by headroom). It does not
  apply `cooldown_seconds`.

## Session hooks

The plugin registers `portula hook session-start` for Claude Code and Codex
(`hooks/hooks.json`) and `session-start` plus `pre-invocation` for Antigravity
(`hooks.json`). There are no tool-call hooks.

- **`session-start`** acts on two kinds of session and records them in `sessions`:
  - *Coordinators*, which only `portula coord` creates: the session runs in the host
    process that `portula coord` launched for an open baton of the same generation and
    host, or an open baton names its session ID. The hook finds that process by going up
    from its own in `/proc`, so a new session in the same process (`/clear` in Claude
    Code, `/new` in Codex) is still the coordinator, and an agent that the coordinator
    starts is not, whichever of them starts first. Agents are told apart by the program
    names `claude`, `codex`, and `agy`, which has a limit: an agent started through a
    launcher that runs it under another name can be taken for the coordinator, and a host
    that starts a worker process under its own name can be taken for such an agent, so
    that the coordinator gets no role and cannot hand off. A plain terminal still can.
    The hook also records the coordinator's own conversation on the baton, so `portula attach`
    resumes it (see [conversations](#conversations)). The hook
    returns `portula: role=<role>;
    portula coord: managed coordinator baton=<name> generation=<N> host=<host>` as
    session context (appending concise front-door `portfolio-coordinator` guidance when the
    managed baton's role is `portfolio-coordinator`, while keeping Claude Code's visible
    top-level `systemMessage` to the one-line `portula coord: managed coordinator ...`
    banner). A coordinator resumed after its baton left it (it handed off, released, or
    was overridden) is no longer one, unless it was handed the baton again.
  - *Delegated sessions*, started with `PORTULA_ROLE` set to `project-coordinator`,
    `epic-coordinator`, `leaf-worker`, or `reviewer`. The hook
    returns `portula: role=<role>` and upserts `<host>:<session_id>` in `org_nodes`
    (linking it to `PORTULA_PARENT_NODE` when set, or to `baton:<PORTULA_BATON_NAME>`
    when inherited from an open baton, with `PORTULA_LABEL` as its label and
    `PORTULA_PROJECT` as its project, otherwise inheriting the parent's project). Invalid
    project environment values are ignored so the hook can still record the node.
    For a detached project coordinator the first session counts: a later conversation that only
    inherited its launch values creates no org row, while a helper that arrives first takes the
    coordinator's place until corrected. A coordinator added by `org register` counts as the first.
    See [the rules, their limits and the correction](detached-coordinators.md#the-first-session-counts).
    Before registering the session, the hook also walks `/proc/<pid>/stat` parent PIDs
    via `ancestor_pids()` strictly above the current host CLI process (unwrapping any
    hook wrapper shell so a same-process `/clear` or `/new` conversation is never
    mistaken for a nested subprocess, and stopping cleanly at PID 1, cycles, missing or
    unreadable entries, or depth 64) and selects the nearest live ancestor — skipping zombie or dead
    process states via `is_pid_alive()` as well as finished/non-live `org_nodes` rows —
    among `active` or `waiting` non-`baton` `org_nodes` with a recorded `pid`:
    - When `PORTULA_PARENT_NODE` names the nearest live tracked ancestor itself, the child
      keeps that parent along with its requested `PORTULA_ROLE`, `PORTULA_LABEL`, and
      `PORTULA_PROJECT` (or inherits the ancestor's project).
    - When the child's verified parent claim (`PORTULA_PARENT_NODE` or a managed open baton
      verified via `managed_baton()` checks on `PORTULA_COORD_MANAGED`,
      `PORTULA_BATON_NAME`, `PORTULA_BATON_GENERATION`, and `PORTULA_HOST` — an absent or
      rejected claim never matches a parentless ancestor, and an unmanaged,
      wrong-generation, or wrong-host `PORTULA_BATON_NAME` still links non-leak
      registration to `baton:<name>`) and
      `PORTULA_ROLE` passively match that live non-`baton` ancestor's own
      `(parent_node_id, role)` instead of naming the ancestor, the hook repairs the
      leaked environment automatically: it writes `sessions` and `org_nodes` atomically
      in one transaction (so a conflict such as a parent cycle rolls back both and leaves
      retries intact), attaches the child under the ancestor, overrides its effective role
      to `leaf-worker` across `org_nodes`, `sessions`, the hook context output (and
      Antigravity `pre-invocation`), and `CLAUDE_ENV_FILE` (also emitting corrected
      `PORTULA_PARENT_NODE`, `unset PORTULA_LABEL`, and consistent `PORTULA_PROJECT`),
      surfaces leak-repair provenance (`inherited_env_leak`, `proc_ancestor_node_id`,
      `env_claimed_parent_id`, `env_claimed_role`) in the `session-start` hook output,
      clears the inherited parent `PORTULA_LABEL` (including to `NULL` on an existing
      `org_nodes` row), and preserves a valid `PORTULA_PROJECT` distinct from the
      ancestor's current `project` (otherwise inheriting the ancestor's current
      `project`, including `None`, even when replacing a stale project on an existing
      `org_nodes` row).
    The Windows process helpers use Toolhelp snapshots and verified creation times;
    see [Windows process identity and launch origin](win32-process.md) for the
    inspection contract, injected tests, and architecture/access limits.
    A recorded delegated role is never promoted, and cannot hand off or release a
    baton. `portfolio-coordinator` is never delegated. A session that a coordinator starts
    inherits that coordinator's own `PORTULA_ROLE`, so to delegate the same role (an epic
    coordinator under an epic baton), also set `PORTULA_LABEL`, `PORTULA_PARENT_NODE`, or `PORTULA_PROJECT`.
  - *Tracked helper subagents* (`agent_id` on Claude Code, or `parentConversationId` /
    `rootConversationId != conversationId` on Antigravity) when `portula.sqlite3`
    already exists and the payload links to a tracked parent (`PORTULA_PARENT_NODE`,
    `parentConversationId`, `rootConversationId`, parent `session_id`, or active
    managed baton): the hook records the child in `org_nodes` (`source = 'hook'`,
    `status = 'active'`, role from a valid delegated `PORTULA_ROLE` or `agent_type`
    else `leaf-worker`, label from `PORTULA_LABEL` or `agent_type`, project from
    `PORTULA_PROJECT` or the parent) and still prints
    `{}` without modifying `coordinator_baton`, `sessions`, or `CLAUDE_ENV_FILE`.
    For a native helper, the hook first looks up the live parent by Claude
    session ID or Antigravity parent conversation ID, falling back to the root
    conversation ID. When the parent is a delegated session, its inherited
    `PORTULA_PARENT_NODE`, `PORTULA_ROLE`, `PORTULA_LABEL` and `PORTULA_PROJECT`
    belong to that session. The helper starts under it with its own `agent_type` or
    the default `leaf-worker` role. Repeat hooks without a new explicit assignment
    preserve the recorded parent, role, label and project, including `portula org
    update` edits. Setting `PORTULA_PARENT_NODE` to the matched parent itself
    preserves the worker's explicit role, label and project. Only a descendant can
    replace that parent through `PORTULA_PARENT_NODE`. After a project moves, the
    worker inherits its recorded parent's current baton on refresh.
    For a returning native project coordinator, an explicit `PORTULA_LABEL`
    takes precedence. Otherwise the host agent type fills only a missing label.
    Use `portula org update NODE --label TEXT` to change a recorded label.
    See [project labels on replay](baton-protocol.md#project-labels-on-replay).
    A helper whose initial role would be a leaf or reviewer directly under a live
    portfolio gets `{}` and no row. Native Claude workers share the portfolio session
    ID, so the project coordinator registers its worker with
    `org register --host claude --session-id ID --agent-id ID --role leaf-worker --parent PROJECT_NODE`.
    For an existing worker, use `org update WORKER_NODE --parent PROJECT_NODE`.
    Verify the link with `portula org --json` before recursive cleanup.
    Repeat hooks without explicit overrides (including when the worker passively inherits
    the parent's own `PORTULA_PARENT_NODE`) preserve that link without reparenting the
    worker back up to the baton.
    See the native helper examples in the [baton protocol](baton-protocol.md).
    Untracked helper payloads never create a missing store or record nodes.

  Any other session is ordinary: it is not recorded, gets no context, and never creates
  the store. For Claude Code and Codex the hook appends `PORTULA_SESSION_ID`, and
  `PORTULA_ROLE` if the session is delegated or runs in its baton's pane, to `CLAUDE_ENV_FILE` when the host provides
  one, so that `portula handoff` can refuse a session that does not hold the baton.
- **`pre-invocation`** (Antigravity only) re-injects the same context on the first
  invocation of a turn for known sessions, at most once per change, tracking what it
  sent in `<artifact-dir>/scratch/.portula_hook_state.json`.

Codex runs a plugin's hooks only after you trust them: open `/hooks` in Codex and
approve portula's, again after an update changes them. Until then a Codex coordinator
runs and can hand off, but it is not told its role, baton, or generation, its
session is not recorded in `portula status`. If it exits with no recorded ID or pending
prompt, `portula attach` opens Codex's resume picker so you can choose its conversation.
The trusted hook records the selected ID for later attaches.

Each of a hook's two waits, for portula's store lock and for SQLite's busy timeout, is at most
2 seconds. When one runs out, the hook changes nothing and prints `{}`.

The host is taken from `--host` or inferred from the payload, the recorded
sessions, and the environment. Hooks fail open: malformed input or any error prints
`{}` and exits `0`.
