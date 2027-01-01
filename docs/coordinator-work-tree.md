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

## Checker-detection trials

**Evidence objective.** Measure whether the shared public ownership checker returns the expected verdict for seeded tracker and org-event exports. This is checker detection: it tests the checker against constructed states and does not count whether a revision's `org register` or `org update` command admitted or refused a transition. An accepted check must exit 0 and return its expected structured result. A refusal must exit 1, leave stdout empty, leave the event export unchanged, and write exactly one stderr line beginning `portula: `; traceback and exception-class output is a failure, not enforcement. Each trial records the tracker tree as `tracker.json` and the ordered runtime org export as `events.json`; these inputs stay separate. The trial also reads `portula org tree`, then checks the exports with `portula org check-ownership`.

**Tradeoff.** Each case runs 32 times, which takes longer than a single deterministic check. The 80% lower-bound gate gives the suite room for a small number of fixture variations to fail. The reported fractions measure seeded checker fixtures; they do not estimate dispatch behavior or live-host reliability.

For $x$ successful checks in $n$ trials, the observed pass fraction is $\hat p=x/n$. A 95% Wilson score interval is obtained by solving the binomial score inequality $|\hat p-p| \le z\sqrt{p(1-p)/n}$ for the unknown pass rate $p$, using $z=1.96$. Its center and half-width are

$$
m=\frac{\hat p+z^2/(2n)}{1+z^2/n}, \qquad
h=\frac{z}{1+z^2/n}\sqrt{\frac{\hat p(1-\hat p)}{n}+\frac{z^2}{4n^2}}.
$$

The derivation starts with one trial: $x=0$ has probability $1-p$ and $x=1$ has probability $p$, which sum to 1. For $n$ trials, the Wilson score inequality asks which candidate values of $p$ place the observed fraction within $z$ standard errors; squaring and collecting terms gives $(n+z^2)p^2-(2n\hat p+z^2)p+n\hat p^2\le0$. Its two roots are $m-h$ and $m+h$. The $z^2/(2n)$ term moves the center away from an extreme sample, and the $1+z^2/n$ denominator scales that correction. The square root has the binomial sampling variance plus the finite-sample term $z^2/(4n^2)$; without the latter, an all-pass sample has zero width and falsely claims certainty. For example, the uncorrected 32/32 estimate would be [100%, 100%], while Wilson gives [89.3%, 100%]. Under independent trials with one shared pass rate, a 95% interval has about 95% coverage over repeated samples; it is not a 95% posterior probability after seeing one result.

The assumptions for this trial evidence are:

1. Every case has one fixed expected verdict and all 32 trials run without skips.
2. Both comparison arms use the same case definitions, trial count and seed ranges.
3. Seed changes preserve the active tracker tree and runtime event order; only inactive descendants and JSON collection order vary.

The interval is $[m-h,m+h]$, clipped to $[0,1]$. The correction terms keep an all-fail or all-pass sample from claiming certainty: for 0/1, the interval is [0%, 79.3%], and for 32/32 it is [89.3%, 100%]. These values were computed with `pytest-probability` 0.3.1's Wilson implementation. A case passes its rate gate only when the entire interval is above 80%.

The seed for case ordinal $j$ and run ordinal $r$ is `20270101 + 1000*j + r`, with cases ordered C1–C8, N1–N5, X1–X8 and $r$ from 0 through 31. The seed selects zero to three inactive tracker tickets and shuffles tracker JSON key order and active-list order. This varies irrelevant ancestry and serialization details while keeping the active work tree and runtime event order fixed. `--prob-seed=20270101` separately makes the plugin's aggregate resampling repeatable.

| Case | Trial seeds | Before #132 | After #132 |
|---|---:|---:|---:|
| C1 | 20270101–20270132 | 32/32 [89.3%, 100%] | 32/32 [89.3%, 100%] |
| C2 | 20271101–20271132 | 32/32 [89.3%, 100%] | 32/32 [89.3%, 100%] |
| C3 | 20272101–20272132 | 32/32 [89.3%, 100%] | 32/32 [89.3%, 100%] |
| C4 | 20273101–20273132 | 32/32 [89.3%, 100%] | 32/32 [89.3%, 100%] |
| C5 | 20274101–20274132 | 32/32 [89.3%, 100%] | 32/32 [89.3%, 100%] |
| C6 | 20275101–20275132 | 32/32 [89.3%, 100%] | 32/32 [89.3%, 100%] |
| C7 | 20276101–20276132 | 32/32 [89.3%, 100%] | 32/32 [89.3%, 100%] |
| C8 | 20277101–20277132 | 32/32 [89.3%, 100%] | 32/32 [89.3%, 100%] |
| N1 | 20278101–20278132 | 32/32 [89.3%, 100%] | 32/32 [89.3%, 100%] |
| N2 | 20279101–20279132 | 32/32 [89.3%, 100%] | 32/32 [89.3%, 100%] |
| N3 | 20280101–20280132 | 32/32 [89.3%, 100%] | 32/32 [89.3%, 100%] |
| N4 | 20281101–20281132 | 32/32 [89.3%, 100%] | 32/32 [89.3%, 100%] |
| N5 | 20282101–20282132 | 32/32 [89.3%, 100%] | 32/32 [89.3%, 100%] |
| X1 | 20283101–20283132 | 32/32 [89.3%, 100%] | 32/32 [89.3%, 100%] |
| X2 | 20284101–20284132 | 32/32 [89.3%, 100%] | 32/32 [89.3%, 100%] |
| X3 | 20285101–20285132 | 32/32 [89.3%, 100%] | 32/32 [89.3%, 100%] |
| X4 | 20286101–20286132 | 32/32 [89.3%, 100%] | 32/32 [89.3%, 100%] |
| X5 | 20287101–20287132 | 32/32 [89.3%, 100%] | 32/32 [89.3%, 100%] |
| X6 | 20288101–20288132 | 32/32 [89.3%, 100%] | 32/32 [89.3%, 100%] |
| X7 | 20289101–20289132 | 32/32 [89.3%, 100%] | 32/32 [89.3%, 100%] |
| X8 | 20290101–20290132 | 32/32 [89.3%, 100%] | 32/32 [89.3%, 100%] |

The before arm uses source revision `073184970cf7e27d0aa2954142401f8f384a58f1` for public org operations that construct each disposable ledger. It issues `portula org register`, `update` and `done`, checks `portula org tree --json`, and exports the ordered ledger with `portula org events --json`; tracker ancestry remains a separate generated input. The after arm uses public org operations from `origin/main` at `96c4092586c101d3a25fac6264a3f61894ceb7ac`. Both arms pass those tracker and event exports to the same public `portula org check-ownership --tracker tracker.json --events events.json --json` command from that after checkout. The checker reads only those files. For X7, the trial also requires its source arm's public registration outcome in a separate disposable store: the before source admits the direct leaf-worker registration, and the after source refuses it. A separate synthetic export edit checks the ownership checker. The before examples include C2 seed 20271101 passing with `epics={"A":"EA"}`, and X5 seed 20287101 failing with `portula: A: multiple epic coordinators EA, EA2`. The repeated harness uses synthetic Claude host/session/agent identifiers only as org data. It launches no host process and makes no model calls.

Both source arms returned 672/672 expected checker verdicts [99.4%, 100%]. The X1–X8 counterexamples were detected 256/256 times per arm [98.5%, 100%], and the C1–C8 plus N1–N5 controls were accepted 416/416 times per arm [99.1%, 100%]. Each arm's pytest run reported 693 passed; the probability summary covers the 672 seeded executions across 21 cases. These aggregate intervals use the same 95% Wilson score calculation defined above. They summarize repeated fixture outcomes; they do not turn the shared checker result into evidence about which transition a revision chose.

Mutation checks exercise the enforcement boundary. With the public writer guard removed from a scratch after source, the paired probe observed `ADMITTED` where `REFUSED` was expected for the four forbidden operations; four seeds per operation produced 16 mismatches and a failing probe. With that guard removed for X7, the separate public registration attempt returned exit 0 and X7 failed with `expected REFUSED, observed ADMITTED`. With the duplicate-epic-coordinator checker guard disabled, X5 returned checker exit 0 where a CLI refusal was expected, so the X5 trial failed. An injected `RuntimeError` returned exit 1 with a Python traceback; both the probe and checker scorer marked that as an unexpected failure and failed the trial. A refused checker call must use Portula's single-line stderr response; process failure is never evidence of enforcement.

## Transition-enforcement probe

**Scoring rule.** For each public CLI mutation, `ADMITTED` means exit status 0, a changed `org events --json` export, and the requested role and parent in the structured node result. `REFUSED` means exit status 1, empty stdout, an unchanged event export, and exactly one stderr line beginning `portula: `. A traceback, exception-class text, or another nonzero result is `UNEXPECTED_FAILURE`, which fails the probe. The CLI prefix and stream identify the CLI's handled refusal response while allowing its detail wording to change.

**Objective.** Measure the seeded admission or refusal rate for the portfolio-parent rule, using one isolated store per attempt and the same public CLI command arguments in both revisions. Each operation is repeated 32 times with the same seeds across the before and after arms. The event exports before and after each command are saved as full JSON objects in the probe's JSONL output.

**Coverage and limits.** Four guard cases exercise leaf-worker registration, reviewer registration, re-parenting an existing leaf-worker, and changing an existing direct project-coordinator to leaf-worker. A correct project-coordinator registration is the must-admit control. A missing-node update is a must-refuse CLI control for the outcome classifier; it is not counted as evidence for the portfolio guard. Each case balances eight attempts across each combination of active or waiting portfolio status and default `PF` or custom `portfolio-custom` ID. These cases test direct children. They do not estimate live-host reliability, and the repeated seeded attempts share one implementation rather than independent production samples.

In the table, `A` is admitted and `R` is refused. Each category reports its count and 95% Wilson interval; for example, `A 32/32 [89.3%, 100%]` means every attempt was admitted, while the complementary `R 0/32 [0%, 10.7%]` remains a finite-sample interval rather than a claim of impossibility.

| Public CLI transition | Before #132 | After #132 |
|---|---|---|
| Register leaf-worker under portfolio | A 32/32 [89.3%, 100%]; R 0/32 [0%, 10.7%] | A 0/32 [0%, 10.7%]; R 32/32 [89.3%, 100%] |
| Register reviewer under portfolio | A 32/32 [89.3%, 100%]; R 0/32 [0%, 10.7%] | A 0/32 [0%, 10.7%]; R 32/32 [89.3%, 100%] |
| Re-parent existing leaf-worker under portfolio | A 32/32 [89.3%, 100%]; R 0/32 [0%, 10.7%] | A 0/32 [0%, 10.7%]; R 32/32 [89.3%, 100%] |
| Change direct project-coordinator role to leaf-worker | A 32/32 [89.3%, 100%]; R 0/32 [0%, 10.7%] | A 0/32 [0%, 10.7%]; R 32/32 [89.3%, 100%] |
| Register project-coordinator under portfolio (correct control) | A 32/32 [89.3%, 100%]; R 0/32 [0%, 10.7%] | A 32/32 [89.3%, 100%]; R 0/32 [0%, 10.7%] |
| Update unknown node (refusal control; not guard evidence) | A 0/32 [0%, 10.7%]; R 32/32 [89.3%, 100%] | A 0/32 [0%, 10.7%]; R 32/32 [89.3%, 100%] |

Together, the four forbidden transitions were admitted 128/128 times before #132 [97.1%, 100%] and refused 128/128 times after #132 [97.1%, 100%]. The project-coordinator control was admitted 32/32 times in each revision [89.3%, 100%]. The unknown-node refusal control was refused 32/32 times in each revision [89.3%, 100%]. There were no unexpected failures in 384 attempts.

These samples give exact public command lines and statuses. Before #132, the active-portfolio leaf-worker registration was admitted and changed the event export:

```sh
python -m portula org register --id probe-register-leaf-worker-20270101 --role leaf-worker --project P --parent PF --host claude --session-id session-probe-register-leaf-worker-20270101 --agent-id agent-probe-register-leaf-worker-20270101 --json  # exit 0, ADMITTED
```

The before revision's refusal control used an unknown node and left the export unchanged:

```sh
python -m portula org update missing-20275101 --parent PF --json  # exit 1, REFUSED
```

After #132, the correct project-coordinator control was admitted:

```sh
python -m portula org register --id probe-register-project-coordinator-20274101 --role project-coordinator --project P --parent PF --host claude --session-id session-probe-register-project-coordinator-20274101 --json  # exit 0, ADMITTED
```

The same leaf-worker registration command was refused by `origin/main` with an unchanged export. Its own CLI response was exit 1, empty stdout, and this stderr line:

```sh
python -m portula org register --id probe-register-leaf-worker-20270101 --role leaf-worker --project P --parent PF --host claude --session-id session-probe-register-leaf-worker-20270101 --agent-id agent-probe-register-leaf-worker-20270101 --json  # exit 1, REFUSED
```

```text
portula: org: portfolio coordinator may dispatch only to project-coordinator; cannot assign leaf-worker directly to 'PF' (active)
```

Run the paired probe with `python tests/portfolio_transition_probe.py BEFORE_ROOT AFTER_ROOT --scratch SCRATCH --exports SCRATCH/transition-exports.jsonl`. The JSONL records each seed, command, exit status, and full before/after event export. Both trial tools resolve their scratch directory before creating disposable state, so a symlinked temporary directory still gives the CLI a state path without symlink ancestors. The probe runs Linux only in this verification; it was not run on Windows or macOS.

The owner-scoped checker matrix remains C1–C8, N1–N5 and X1–X8. N0 is the initial nested state, not a transition; it remains covered by deterministic snapshot tests but is not counted as a repeated checker trial. The deterministic suite also checks the N0 count row against the public ownership checker.

Run each checker arm with the same command and its explicit source and checker roots. The before arm sets `PORTULA_TRIAL_SOURCE` to the `073184970cf7e27d0aa2954142401f8f384a58f1` checkout, `PORTULA_TRIAL_CHECKER` to the `96c4092586c101d3a25fac6264a3f61894ceb7ac` checkout, and `PORTULA_TRIAL_X7_TRANSITION=ADMITTED`; the after arm sets both source and checker to the `origin/main` checkout and `PORTULA_TRIAL_X7_TRANSITION=REFUSED`. Each arm runs `python -m pytest -q tests/bench_portfolio_dispatch.py --prob-runs=32 --prob-method=wilson --prob-confidence=0.95 --prob-seed=20270101`. X7 checks the public registration transition in an isolated store and separately checks its synthetic event-export counterexample. `pytest-probability` is included in the test and development extras only; it is not a runtime dependency. The harness and diagrams were not rendered in a browser. The paired before/after checker verification reported here was run on Linux. The Windows workflow excludes the repeated checker matrix from its time-limited suite and continues to run the deterministic dispatch and ownership tests. The Linux gate runs all 672 seeded trials and 21 probability gates. No macOS verification is reported.

Run `python -m pytest -q tests/test_work_tree.py tests/test_portfolio_dispatch.py`
to exercise deterministic controls C1–C8, N0–N5 and X1–X8. The fixtures export org events, with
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
