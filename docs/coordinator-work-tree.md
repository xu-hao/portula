# How coordinators follow the work tree

## The invariant

A work unit is a ticket or an epic. Tracker ancestry is preserved: every parent and child link stays in the work tree. Only a redundant coordination hop is short-circuited. Runtime ownership is separate: it records which coordinator manages a unit and which worker or reviewer is registered under which session. Re-parenting changes runtime ownership; it does not move a ticket or epic in the tracker.

**Objective function.** Minimize $E$, the number of active `epic-coordinator` sessions, subject to exactly one runtime owner per active scope, preserved tracker ancestry, and exactly one required `project-coordinator` for each project beneath an active portfolio. $E$ is counted in coordinator sessions. A single active epic child gives $E=0$ at that parent; an epic plus an independent ticket gives $E=1$; when that ticket completes, $E$ returns to 0. These are coordinator counts, not measured speed or throughput.

**Tradeoff.** A dedicated epic coordinator adds one session at an independent branch point, giving that branch a single owner. Short-circuiting a sole epic removes the extra session and its communication hop. The rule does not claim a measured latency or throughput gain; its measurable output is the coordinator count while each active scope keeps one owner.

**Terms and assumptions.** An *active immediate child* is a ticket or epic whose tracker parent is exactly the current node and whose work is active; descendants do not add to the parent's count. For example, if project P has active child epic A and A has tickets A1 and A2, P has 1 immediate child, not 3. *Ancestry* is the tracker parent/child tree. *Ownership* is the runtime manager relation in the org rows. A *short circuit* assigns a sole epic to its parent coordinator while preserving its tracker parent and in-flight session identities. The rule assumes that the tracker reports the correct type, parent and active status, and that live org rows report the current runtime parent and status. The tracker tree and org event log are separate inputs.

A separately tracked ticket or epic counts once under its immediate parent, while a scope amendment to an existing ticket adds zero work units.

At a parent N, let $C_N$ be its active immediate children and $G_N$ the epic children in $C_N$. If $C_N$ is empty, no epic coordinator is needed. If $C_N$ has one epic child, the existing coordinator carries it and $E_N=0$. If there are two or more children and $G_N$ is nonempty, each epic child gets one epic coordinator, so $E_N=|G_N|$; ticket children stay directly under N's coordinator. If all children are tickets, $E_N=0$. Apply the same count recursively at each parent. For the nested example below, P's children A and B give $E_P=1$, while A's sole child S gives $E_A=0$ until A3 becomes active; then $E_A=1$.

The portfolio boundary is unconditional: a portfolio sends each distinct project to that project's project coordinator. It never sends work straight to a leaf worker or reviewer, and repository identity alone never makes two goals one project.

Fictional example used below: the project is **Release 2.4**. It contains epic **A, Chart navigation** (ticket A1 arrow keys, ticket A2 zoom levels), and the unrelated ticket **B, Fix the typo in the release help text**.

## Legend

- Solid arrow `-->`: contains. It is the tracker ancestry. It is unlabelled and appears only in work-tree panels.
- Dashed arrow `-.->` with a label: manages or dispatches. It is the runtime ownership and appears only in ownership panels.
- Square box: a ticket or a worker. Double-square box `[[ ]]`: a coordinator. Stadium box `([ ])`: an epic.
- The same ID (for example `A`, `A1`, `WB`) names the same unit in every panel.

## Panel 1: the work tree (solid, contains)

```mermaid
flowchart TB
  P["Project: Release 2.4"] --> A(["Epic A: Chart navigation"])
  P --> B["Ticket B: Fix the typo in the release help text"]
  A --> A1["Ticket A1: Arrow keys"]
  A --> A2["Ticket A2: Zoom levels"]
```

Worked example 0 (the preserved tree): P contains epic A and independent ticket B. A contains tickets A1 and A2. These four tracker links remain in place through every ownership panel below; the runtime panels do not redefine them.

## Panel 2: ownership with only A (dashed, manages)

```mermaid
flowchart TB
  PF["Portfolio coordinator"] -.->|"hands project work to"| PC[["Project coordinator: Release 2.4"]]
  PC -.->|"covers A directly, no epic coordinator"| A(["Epic A: Chart navigation"])
  PC -.->|"dispatches"| WA1["Worker: A1"]
  PC -.->|"dispatches"| WA2["Worker: A2"]
  WA1 -.->|"independent review"| RA1["Reviewer: A1"]
  WA2 -.->|"independent review"| RA2["Reviewer: A2"]
```

Worked example 1 (why no epic coordinator): Release 2.4 has one active work unit, epic A. The project coordinator can carry it alone, so a coordinator for A would be a redundant hop. The coordinator count is 0. The tracker still shows A1 and A2 under A.

## Panel 3: ownership after B arrives (dashed, manages)

```mermaid
flowchart TB
  PF["Portfolio coordinator"] -.->|"hands project work to"| PC[["Project coordinator: Release 2.4"]]
  PC -.->|"one dedicated coordinator for A"| EA[["Epic coordinator: A"]]
  EA -.->|"manages"| A(["Epic A: Chart navigation"])
  EA -.->|"dispatches (re-parented, not relaunched)"| WA1["Worker: A1"]
  EA -.->|"dispatches (re-parented, not relaunched)"| WA2["Worker: A2"]
  WA1 -.->|"independent review, unchanged"| RA1["Reviewer: A1"]
  WA2 -.->|"independent review, unchanged"| RA2["Reviewer: A2"]
  PC -.->|"dispatches B directly"| WB["Worker: B"]
  WB -.->|"independent review"| RB["Reviewer: B"]
```

Worked example 2 (why the change): B is an independent ticket in the same release. The project now has two active children, and one of them is an epic. A gets exactly one dedicated coordinator, EA, registered under PC. B is dispatched directly by PC with its own reviewer, and creates no epic. Workers WA1 and WA2 keep their running sessions and their reviews. They are re-parented from PC to EA, and nothing is relaunched. The coordinator count changes from 0 to 1.

## Panel 4: ownership when B is the only other work and finishes

```mermaid
flowchart TB
  PF["Portfolio coordinator"] -.->|"hands project work to"| PC[["Project coordinator: Release 2.4"]]
  PC -.->|"covers A directly again, short circuit"| A(["Epic A: Chart navigation"])
  PC -.->|"dispatches (re-parented)"| WA1["Worker: A1"]
  PC -.->|"dispatches (re-parented)"| WA2["Worker: A2"]
  WA1 -.->|"independent review, unchanged"| RA1["Reviewer: A1"]
  WA2 -.->|"independent review, unchanged"| RA2["Reviewer: A2"]
```

Worked example 3 (when ownership changes back): B's pull request merges. A is again the only active child of the release, so EA is redundant. It is short-circuited: PC takes over A, and the sessions WA1 and WA2 are re-parented to PC with their reviews intact. The coordinator count changes from 1 to 0. The tracker is unchanged.

## Nested example: A has one child epic S with descendants

Work tree, shown at its final state after step N2 (the tracker never flattens this):

```mermaid
flowchart TB
  P["Project: Release 2.4"] --> A(["Epic A: Chart navigation"])
  P --> B["Ticket B: Fix the typo in the release help text"]
  A --> S(["Epic S: Zoom levels"])
  S --> S1["Ticket S1: Zoom in and out keys"]
  S1 --> S1a["Ticket S1a: Key repeat"]
  S --> S2["Ticket S2: Zoom reset"]
  S --> S3["Ticket S3: Zoom limits"]
  A --> A3["Ticket A3: Pan with the mouse"]
```

Worked example N0 (nested ancestry): at the project, inactive B does not count, leaving A as one active epic child. At A, inactive A3 does not count and S is one immediate epic child. S has four descendant tickets (S1, S1a, S2 and S3), but those descendants do not increase A's immediate-child count. A3 becomes active at N2.

Ownership after B arrives and A has only S as its epic child: the recursive rule applies at each branch point. At the project, A and B are two active children, so A gets EA. Inside A, S is the only active epic child, so EA carries S directly. No coordinator is created for S.

```mermaid
flowchart TB
  PC[["Project coordinator: Release 2.4"]] -.->|"one dedicated coordinator for A"| EA[["Epic coordinator: A"]]
  EA -.->|"covers S directly, short circuit"| S(["Epic S: Zoom levels"])
  PC -.->|"dispatches B directly"| WB["Worker: B"]
  EA -.->|"dispatches"| WS1["Worker: S1"]
  EA -.->|"dispatches"| WS2["Worker: S2"]
  EA -.->|"dispatches"| WS3["Worker: S3"]
```

Worked example N1: B becomes active beside A. The project has two active immediate children, so exactly one epic coordinator, EA, manages A. A still has only S as an active immediate child, so EA carries S directly. Workers WS1, WS2 and WS3 move under EA without being relaunched.

```mermaid
flowchart TB
  PC[["Project coordinator: Release 2.4"]] -.->|"one dedicated coordinator for A"| EA[["Epic coordinator: A"]]
  EA -.->|"dedicated coordinator for S"| ES[["Epic coordinator: S"]]
  ES -.->|"dispatches (re-parented)"| WS1["Worker: S1"]
  ES -.->|"dispatches (re-parented)"| WS2["Worker: S2"]
  ES -.->|"dispatches (re-parented)"| WS3["Worker: S3"]
  EA -.->|"dispatches A3 directly"| WA3["Worker: A3"]
  PC -.->|"dispatches B directly"| WB["Worker: B"]
```

Worked example 4 (nested expansion): ticket A3 arrives under A while S is still active. Inside A there are now two active children: the epic S and the ticket A3. S gets its own coordinator ES, registered under EA, and A3 is dispatched directly by EA. The workers WS1, WS2 and WS3 are re-parented from EA to ES. The ancestry is unchanged. The coordinator count changes from 1 to 2.

Worked example 5 (resume): the session is resumed. Owners are recomputed from the tracker ancestry and the live org rows, and the coordinator count stays at 2. Workers WS1, WS2, WS3 and WA3 keep their session identities. Nothing is registered a second time.

Worked example 6 (closing): S completes, so ES is closed and the count goes from 2 to 1. Later B's pull request merges. A is now the only active child of the release, so EA is short-circuited: PC takes over A3 and the count goes from 1 to 0.

## Coordinator counts

| Step | Event | Epic coordinators | Change |
|---|---|---|---|
| 0 | Release 2.4 has epic A only | 0 | none |
| 1 | Ticket B opens | 1 (EA) | +1 |
| 2 | Workers A1 and A2 keep running, with their reviews | 1 | none, no relaunch |
| 3 | B's pull request merges while A is active | 0 | −1 (short circuit) |
| N0 | Nested: release has A, A has only S | 0 | none |
| N1 | Ticket B opens | 1 (EA covers S) | +1 |
| N2 | Ticket A3 opens under A | 2 (EA, ES) | +1 |
| N3 | Session is resumed | 2 | none, same workers |
| N4 | S completes | 1 (EA) | −1 |
| N5 | B's pull request merges | 0 | −1 (short circuit; A3 re-parented to PC) |

## Controls (deterministic, and repeated in the trial harness)

- C1 A alone: 0 epic coordinators; A's workers are dispatched by PC.
- C2 A plus independent B: exactly 1 epic coordinator, for A only; B is dispatched directly.
- C3 B completes while A is active: the count returns to 0, and A's workers are re-parented without relaunch.
- C4 B grows into a second real epic: 2 epic coordinators, one per epic.
- C5 Standalone tickets only: 0 epic coordinators whatever their number.
- C6 Resume, replay or wait: the same required coordinator identities and the
  same recorded host/session/agent identities for in-flight workers and reviewers;
  no duplicate coordinator.
- C7 Quota blocks a move: the pending transfer stays visible, and no second dispatch is made.
- C8 Distinct project in the same repository: routed through the portfolio; this project's owners do not change.
- N1 to N5: the nested steps above, with the counts in the table.

## Counterexamples (forbidden states)

- X1 A standalone ticket with its own epic coordinator.
- X2 A single flat epic with a relay coordinator between PC and A.
- X3 Flattening the tracker, for example moving A2 out of A to avoid a coordinator.
- X4 Relaunching A1 or A2 when EA is created or closed.
- X5 Two coordinators owning the same epic.
- X6 Counting descendant leaves for the threshold: the nested epic S has 4 descendant tickets, but at the level of A it counts as 1 immediate unit.
- X7 The portfolio dispatching a worker or reviewer itself.
- X8 Reusing a done project because it has a similar name, where its org row is not live.

## Project boundary

The portfolio coordinator hands project work to the project coordinator only. It never dispatches a worker or reviewer. Every diagram starts from PF and then PC, and the project coordinator is always present when a portfolio exists.

The write guard reads the actual parent row in the same transaction as the write.
For example, if `pf:other` has role `portfolio-coordinator` and status `active`
or `waiting`, registering a leaf or reviewer beneath it, or moving one there,
adds zero events. A project coordinator can register its own workers immediately.

A native launch separates observing a host identity from assigning its charter.
For Claude session `root` and agent `proj-a`, an ordinary `general-purpose` hook
under the portfolio adds zero rows. The portfolio registers one project coordinator
with that identity and verifies `claude:root:proj-a` under the portfolio in the
org view before the project dispatches its first ticket. Antigravity uses the
child conversation ID, giving `agy:proj-a` for the same example. A Claude worker
whose hook reports only the shared root needs explicit registration under its
project. The tracker parent never changes in these steps. The public CLI regression
`tests/test_org_hierarchy.py::test_native_project_bootstrap_and_worker_dispatch`
runs the skill's bootstrap commands for both hosts.

## Verification and limits

Export the complete ledger with `portula org events --json > events.json`.
Run `portula org check-ownership --tracker tracker.json --events events.json --json` at a
settled dispatch or a documented routing stop. The checker derives the required
epic owners from the tracker, then replays org events in sequence to recover actual
parents, roles, statuses and fiber IDs. Explicit bindings connect org node IDs to
tracker units. This lets two projects in one checkout retain separate owners.

The tracker input below describes a project P with a single queued ticket B and one
project coordinator PC. Its matching ledger needs a live PC under the named portfolio.
The verdict contains zero epic coordinators and gives PC as the owner for P and B.

```json
{
  "portfolio": "baton:portfolio",
  "parents": {"P": null, "B": "P"},
  "kinds": {"P": "project", "B": "ticket"},
  "active": ["P", "B"],
  "bindings": {"PC": "P"},
  "previous_parents": {},
  "previous_bindings": {},
  "checkpoint": 0
}
```

Include all active project roots and their active ancestors. Bind each dispatched
worker and independent reviewer to the same ticket. Queued tickets can have no
sessions yet. For a handoff, save the tracker parent map, org-to-tracker bindings and the ledger's
`head_seq` before the move. Supply them as `previous_parents`, `previous_bindings` and `checkpoint`
alongside the current tracker. At N2, the checker compares the pre-move WS1,
WS2 and WS3 identities with the final rows and checks for replacement forks
during the move. Every project coordinator live at the checkpoint must remain
the same row for its project; a project does not short-circuit its coordinator.
For every currently dedicated epic with a live coordinator at the checkpoint,
the checker also requires that same coordinator row to remain live. In-flight
coordinators require a recorded host and session ID. In-flight workers and
reviewers keep their fiber ID, role, host and session ID; a Claude worker or
reviewer also requires an agent ID because Claude subagents can share one root
session. If a required field is missing at the checkpoint, the checker reports
identity as indeterminate and fails closed. A transfer
blocked by quota keeps the original worker under its live coordinator. Its row
label records `transfer pending to S (quota exhausted)`,
where S is the destination tracker scope. Use `(routing unavailable)` for a route
failure. The verdict lists each pending worker and destination.

The checker trusts the supplied tracker identities, bindings and checkpoint. It
cannot reconstruct an identity omitted from an older checkpoint. Such a
checkpoint remains readable, but an in-flight coordinator with no host or
session ID, or an in-flight Claude worker or reviewer with no agent ID, now
returns an indeterminate error. To resume, inspect the complete org event export
and confirm the still-running identity with its host; reconcile the same org row
with its known host, session ID and, for Claude workers or reviewers, agent ID;
then save a fresh tracker checkpoint at that event's `head_seq`. Keep the
existing node binding and do not treat moving the checkpoint alone as evidence.
If the old identity cannot be confirmed, stop and resolve the ambiguous owner
before resuming. The checker cannot certify a tracker's accuracy, inspect a
running host or launch a replacement. A scope that no longer requires an epic
coordinator can still short-circuit to its parent coordinator.
A tracker outage, unavailable route or exhausted quota requires the coordinator
to stop and show the owner the error.

Run `python -m pytest -q tests/test_work_tree.py tests/test_portfolio_dispatch.py`
to exercise C1–C8, N0–N5 and X1–X8. The fixtures export real org events, with
modified exports for forbidden parent links that a current writer can refuse.
The report checker verifies Mermaid structure and stable IDs. To compare a
count row with a particular export, run
`python scripts/check-mermaid-diagrams.py docs/coordinator-work-tree.md --step N2 --tracker tracker.json --events events.json`
with the N2 snapshots. The ten rows are checked against their corresponding
exports in the test suite.

Windows run 53093292184 at reviewed head `1ee66bd2` passed native and suite jobs
on Python 3.11 and 3.15 with Zellij 0.46.2. Both
`test_c6_resume_keeps_epic_coordinator_identity` and
`test_c6_resume_keeps_claude_agent_identity_for_in_flight_worker` passed in the
Python 3.11 and 3.15 suite jobs.
Windows run [53108778837](https://github.com/xu-hao/portula/actions/runs/53108778837)
at head `2cf08833` passed native and suite jobs on Python 3.11 and 3.15. The round-6
project-coordinator continuity and indeterminate-identity regressions passed in
both suite jobs; each reported 1,469 passed and 357 skipped. macOS was not run.
Coverage excludes visual browser rendering of the Mermaid diagrams and real host
or live quota sessions on all platforms.
