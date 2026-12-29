# How the baton protocol keeps one coordinator

This report explains the rule that decides who may hold, hand off, or release a baton,
and which role a session gets. It is for engineers who know SQL and processes but not
distributed coordination. The command reference is in [CLI, state, and hooks](cli.md).

## Admission before a start or reattachment

The startup objective is zero baton changes and zero tmux calls when a required
routing tool is missing. This trades availability for a consistent prerequisite
across all `coord` paths. A preflight is a check before work begins. Here it
looks for executable files on the caller's `PATH` without launching either tool.

| Request | Executables found | Decision |
| --- | --- | --- |
| First start without a host | Only `agr` | Stop before requesting a quota snapshot |
| Explicit host or replacement | Only `howhard` | Stop before creating or replacing a row |
| Reattach to an existing baton | Only `agr` | Leave the existing row and pane alone |
| First start with both tools and snapshots disabled | Both | Require an explicit host |

The last case separates admission from host selection. An explicit host skips
the snapshot. It cannot supply a missing executable. The check cannot prove
that either tool works, that its skill is installed, or that the repository
is trusted. The portfolio coordinator must still obtain a plan inside the
project checkout and stop on a routing, trust or quota error.

## Objective and tradeoffs

**Objective:** for each baton, keep the number of sessions recorded as its holder at most
1, whatever runs at the same time. A *baton* is a row in `coordinator_baton`; its *holder*
is the one session that may coordinate. Two holders would be a **split brain**: both
believe they decide, and 2 coordinators may start the same ticket twice.

**What it gives up:** availability. When portula cannot tell that a caller holds the
baton, it refuses (it **fails closed**), so an honest caller is sometimes refused and has
to use a plain terminal. A holder that crashes also keeps the baton until someone acts:
there is no timeout, so recovery takes 1 manual command, not 0.

**Assumptions:**

1. All commands use one store on one machine, with working file locks.
2. Processes of one user may be mistaken, but do not attack each other.
3. A host reports its session IDs truthfully, and different conversations have different IDs.
4. The programs are called `claude`, `codex`, and `agy`.

## From two terminals to a generation number

Take the smallest case: a baton on Claude, and two terminals that hand it off at once, A to
Antigravity and B to Codex. Each reads the baton, decides, and writes. If both read before
either writes, a plain write accepts both: B silently replaces the successor A just chose.

Every baton therefore has a **generation**, a counter that starts at 1 and grows by 1 with
each handoff. A writer says which generation it read, and the write applies only if that is
still the current one. This is **compare-and-swap** (CAS): change a value only if it is
still what you last saw. If A and B both read generation 1, the first write makes it 2, and
the other expects 1, finds 2, and is refused.

Reading and writing must also not be interleaved. SQLite's `BEGIN IMMEDIATE` takes the
single write lock before the check, which makes the check and the write **atomic**: no other
writer can act between them. Without it, two checks could both pass before either write.

| Writers that all read generation 1 | Accepted | Refused | Final generation |
| --- | --- | --- | --- |
| 1 | 1 | 0 | 2 |
| 2 | 1 | 1 | 2 |
| 8 | 1 | 7 | 2 |
| 2, without the generation check | 2 | 0 | 3 |

This part is exact: it follows from the lock and the counter, not from timing.

## Who is the holder?

CAS orders the writers but does not say who may write. Four signals do, and none is enough
alone:

- **Role** (`PORTULA_ROLE`). Every process a coordinator starts inherits it. A project
  baton and a delegated project coordinator both say `project-coordinator`, so 2 sessions
  can match where only 1 holds the baton.
- **Managed environment** (`PORTULA_COORD_MANAGED=1` with the baton's name). This is
  inherited too, so portula also walks up `/proc`, the kernel's list of processes, to see
  whether the caller runs in the host that `portula coord` launched.
- **Session ID.** It tells conversations apart, but a plain terminal has none.
- **`baton_holder`** in `sessions`: `1` for a session that `portula coord` made a holder,
  `0` for a delegated one. A `0` never becomes `1`. That check is made inside the write
  transaction, so a hook that read the row earlier cannot promote it.

The table is for a `project-coordinator` baton `ops`, generation 1, held by Claude session
`holder`. Each row runs `portula handoff --name ops --release`.

| Caller | Result |
| --- | --- |
| A plain terminal | accepted |
| Session `holder` | accepted |
| Another session, `other` | refused |
| Role `leaf-worker`, no session ID | refused |
| Role `project-coordinator`, no session ID | refused |
| Session `holder`, but recorded with `baton_holder = 0` | refused |
| A plain terminal that expects generation 7 | refused |

Omitting `baton_holder` would accept the sixth row. Omitting the managed check would accept
the fifth. When a baton leaves a session, only rows with `baton_holder = 1` are marked
released, so a delegated session keeps working even if a baton names its ID.

## Which role does a session get?

A new baton is one layer below its parent, unless `--role` says otherwise. The lowest
coordinator layer stays where it is, because workers and reviewers never hold a baton.

| Parent baton | Role of the new baton |
| --- | --- |
| none | `portfolio-coordinator` |
| `portfolio-coordinator` | `project-coordinator` |
| `project-coordinator` | `epic-coordinator` |
| `epic-coordinator` | `epic-coordinator` |
| named, but not recorded | `project-coordinator` |

A helper inherits its coordinator's `PORTULA_ROLE`. Taking that at face value would record
every reviewer below a project baton as a `project-coordinator`. The inherited value
therefore counts only if it differs from the baton's role, or if `PORTULA_LABEL`,
`PORTULA_PARENT_NODE` or `PORTULA_PROJECT` came with it, which a coordinator's pane never
exports. The table is for helpers of type `reviewer` below a `project-coordinator` baton.

| `PORTULA_ROLE` | `PORTULA_LABEL` | Recorded role |
| --- | --- | --- |
| `project-coordinator` | — | `reviewer` |
| `epic-coordinator` | — | `epic-coordinator` |
| `project-coordinator` | `Epic 3` | `project-coordinator` |

## Native helpers of delegated sessions

The goal is to keep every worker reachable from its project during recursive
cleanup. A delegated CLI runs under a baton but has its own org row. Its native
helpers inherit the CLI environment. If a helper copies the CLI's parent field,
both rows become siblings and closing the project leaves the worker active.

For example, a portfolio launches a billing project, which starts one native
worker. The hook matches the live project using the Claude session ID or the
Antigravity parent conversation ID, trying the root conversation if needed.
The project's launch environment stays fixed even if its parent or `project`
field changes. If `PORTULA_PARENT_NODE` names the matched project itself, the
hook keeps the worker's explicit role, label and `PORTULA_PROJECT`. For example,
a worker naming `agy:billing` can request the `reviewer` role and the label
`review task`.

To change the parent, the proposed node must be a strict descendant of the
project. Following one or more parent links must reach the project, as it
does for a billing epic one link below it. The walk stops at a missing row
or a repeated ID. A value outside the subtree, such as the old portfolio
baton, causes the hook to ignore all four inherited fields: parent, role, label
and `project`.

Without `PORTULA_PARENT_NODE`, a role and label that still match the delegated
session's row mark the environment as that session's own, and the hook ignores
its `PORTULA_PROJECT` too: `portula org update --project` changes the row, not
the CLI's environment. After that command changes the billing row's `project`
from `billing` to `payments`, a repeat hook leaves an earlier worker's edits
alone and a new worker gets `payments`.

| Event | Worker parent | Worker role | Active workers after project cleanup |
| --- | --- | --- | --- |
| First hook with inherited project values and no agent type | Billing project | `leaf-worker` | 0 |
| Move the worker under a billing epic and repeat the hook | Billing epic | `reviewer` after role update | 0 |

The tradeoff is that a repeated agent type alone cannot revise this assignment.
Use `portula org update` for a deliberate change. With no new worker override,
the store keeps the existing parent, role, label and project in the same write
transaction that refreshes the row. This also protects an edit made after parent lookup.
The worker takes its recorded parent's current baton when available.

A native Claude project and its worker share a root session ID. Without a
parent agent ID, both initially appear under the baton. Move the worker under
the project with `portula org update --parent` and verify with `portula org --json`.
A repeated hook that sees only the baton and no explicit assignment keeps
this more specific link. A worker still directly under the baton follows the
original baton rules. Codex needs explicit worker registration.

## Scenarios

| Scenario | What happens |
| --- | --- |
| Normal handoff | Generation 1 becomes 2, and the pane launches the successor. |
| Two handoffs at once | One is accepted. The other gets a generation conflict and changes nothing. |
| No store yet | `portula coord` creates generation 1. Hooks and `status` create nothing. |
| The holder crashes | The baton stays with it. `portula attach` resumes it, or `--force-new` replaces it. |
| A released baton is started again | The generation keeps growing, so an old writer still conflicts. |
| **Must not act:** a delegated session is resumed in the pane | It keeps its own role, and the baton and its row do not change. |
| **Must not act:** a helper starts below a coordinator | It gets a node in the org chart and never the baton. |

## Limits

| Assumption | How it fails | What bounds the damage |
| --- | --- | --- |
| One machine, working locks | On a network file system with broken locks, two writers can both pass the check. | Nothing. Keep the state folder on a local disk. |
| No attackers | A process of the same user can clear its environment and pass as a plain terminal. | Nothing prevents it; the handoff log shows that the baton moved. |
| Known program names | An agent under another name can be taken for the coordinator. | Its writes still need the current generation. |
| Visible processes | A sandbox can hide `/proc`. | portula then relies on the environment and session ID. |
| Callers act at once | B may read *after* A's handoff, and then moves the baton on to generation 3. | This is allowed. `--expected-generation 1` refuses it. |

The protocol limits who is *recorded* as holder. It does not stop an old holder that keeps
typing, so a coordinator exits after it hands off.

## Checking this report

`python -m pytest tests/test_baton_protocol_report.py` runs the implementation and compares
it with the tables of writers, callers, new batons, and helper roles above.
