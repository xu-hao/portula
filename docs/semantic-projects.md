# How work is split among project coordinators

A `portfolio-coordinator` splits an owner's requests into **projects** and runs one
`project-coordinator` for each. This report explains where the boundaries go, why they
follow the meaning of the work and not the repository, and when the rule fails.

The rule is a policy that the `portfolio-coordinator` skill asks an agent to apply.
portula's code does not implement or enforce it. Only the org chart behavior in
[the last table](#what-the-org-chart-records) is code, and tests check it.

## Objective and tradeoffs

**Objective function** (the quantity to make as large as possible): the number of
initiatives that can progress at the same time, counted in running project coordinators,
subject to one hard constraint: **no ticket or behavior has two live owners**. A *live*
project is one that is `active`, `waiting` on an answer, or paused.

**Tradeoffs:**

- A repository boundary keeps two coordinators out of the same files mechanically. A
  semantic boundary does not: two disjoint projects in one repository can still edit one
  file.
- Each extra coordinator is another agent session that spends host quota. Two disjoint
  initiatives in one repository cost two coordinators where a per-repository rule costs one.
- Deciding what overlaps takes judgment, and sometimes a question to the owner.

**Assumptions:**

1. The portfolio can tell, before work starts, what a request would change.
2. One session at a time admits projects: the holder of the portfolio baton.
3. Every live project is in the portfolio registry.
4. A coordinator and its workers stay inside the charter they were given.
5. Each repository's landing gate checks a change against the current main branch.

## Terms

A project has one **semantically cohesive** outcome: its parts belong together because
they serve the same feature, improvement, or fix. Adding a header in `sdk` and logging it
in `billing-api` is 1 outcome in 2 repositories. A retry fix and list pagination are
2 outcomes in 1 repository.

The **owned scope** of project `p`, written `S(p)`, is the set of tickets and behaviors
it may change. For a project `retry-headers` in `sdk`,
`S = {ticket 21, retry behavior}`, a set of 2 items.

Two scopes **overlap** when their **intersection** `∩`, the items in both, is not empty.
`∅` is the empty set. `{ticket 21, retry behavior} ∩ {retry behavior}` has 1 item, so they
overlap. `{ticket 21, retry behavior} ∩ {ticket 30, pagination}` is `∅`, so they do not.

An **invariant** is a statement that stays true after every step. Here it is: for any two
different live projects `p` and `q`, `S(p) ∩ S(q) = ∅`. With 4 live projects that is
6 pairs, all empty.

A **relay** is a message that goes from one coordinator to another through the portfolio:
1 wake of the portfolio and 1 message onward.

## Derivation

### The smallest case

Take 2 pieces of work. Each pair is in one repository or two, and overlaps or not:

| Repositories | Scopes | One coordinator per repository | One per semantic project |
| --- | --- | --- | --- |
| Same | Disjoint | 1: the second waits or is mixed into the first | 2 |
| Same | Overlap | 1 | 1 |
| Different | Disjoint | 2 | 2 |
| Different | Overlap (one feature) | 2, with a relay for every dependency | 1 |

The two rules agree on 2 of the 4 cases. In the other 2, counting repositories gets the
answer wrong: it serializes unrelated work in the first row and splits one feature in the
last. In the semantic column the repository column has no effect.

### Admitting a new request

For a new request `r`, let `H` be the set of live projects whose scope overlaps `S(r)`,
and `|H|` the number of them.

| `\|H\|` | Action | Why the invariant still holds |
| --- | --- | --- |
| 0 | Launch a new project with scope `S(r)` | `S(r)` meets no other scope |
| 1 | Add `r` to that project `p` (resume it if paused) | Only `p` grows, and `r` meets no one else |
| 2 or more | Launch nothing; ask the owner | Either choice would leave `r` overlapping another project |

Starting from no projects, rows 1 and 2 keep the invariant after every step, so it holds
for any number of requests. This is exact **if** the scopes are right. They are estimates
made before the work, which is why the next rule exists.

The third row matters. With `retry-headers` (retry behavior) and `sdk-pagination`
(pagination) both live, the request "resume a list cursor after a retried call" overlaps
both, so `|H| = 2`. The owner picks which project takes it, or pauses one and widens the
other.

### A need discovered mid-flight

A coordinator that finds it needs a change `n` does it only if `n` is inside its charter.
Otherwise it wakes the portfolio, which looks for the owner of `n`:

| Owner of `n` | Action |
| --- | --- |
| A live project `q` | Record `p` waiting on `q`, and relay the need to `q` (resume `q` if paused) |
| Nobody; `n` is part of `p`'s feature or fix | Widen `p`'s charter and tell its coordinator |
| Nobody; `n` is separate work | Launch a project for `n`, and record `p` waiting on it |

The coordinator needs no list of other projects: scopes are disjoint, so anything another
project owns is already outside its own charter.

### Routing follows the edited repository

One project may span repositories, but agroute and howhard keep their state under each
repository's Git directory. So a cross-repository coordinator plans and gates each worker
inside the repository that worker edits. Its own route lives in the checkout it was
launched from, which the registry records. A project over 2 repositories with 1 worker in
each therefore has routes in 2 stores.

## Scenarios

Two repositories, `billing-api` and `sdk`, admitted in this order:

| Step | Event | `\|H\|` | Result | Live projects after |
| --- | --- | --- | --- | --- |
| 1 | Cold start: "ship usage billing" | 0 | Clarify, then launch `usage-billing` | 1 |
| 2 | "fix the dropped 429 retry header in `sdk`" | 0 | Launch `retry-headers` | 2 |
| 3 | "add jitter tests to those retries" | 1 | Forward to `retry-headers` | 2 |
| 4 | "add cursor pagination to `sdk`" | 0 | Launch `sdk-pagination`, a second project in `sdk` | 3 |
| 5 | "carry a trace ID from `sdk` into `billing-api` logs" | 0 | Launch 1 `request-tracing` over both repositories | 4 |
| 6 | "resume a list cursor after a retried call" | 2 | Ask the owner | 4 |
| 7 | `usage-billing` finds `sdk` drops an idempotency header on retry | — | Relay to `retry-headers` | 4 |

A repository-bound rule could run at most 2 coordinators here, one per repository, and
would have to split `request-tracing` into 2 halves.

**Stop, pause, and recovery.** Stopping `sdk-pagination` closes only its own org subtree
and clears only its own ticket assignees; `retry-headers` keeps running in `sdk`. A later
pagination request has `|H| = 0` and starts fresh. A *paused* project still owns its
scope, so an overlapping request resumes it.

**When the rule must not act:**

- An addition to a live scope must not start a second coordinator.
- One cohesive feature must not get one coordinator per repository.
- A request with `|H| = 2` must not be launched or forwarded on a guess.
- A prerequisite outside the charter must not be patched in place, even when it is in the
  same repository.
- "What's running?" admits nothing.

## Limits

| Reality gap | What goes wrong | What bounds it |
| --- | --- | --- |
| Nothing enforces the invariant: the store has no scope field | A misjudged or skipped check starts 2 owners of 1 behavior | The portfolio checks `portula org --json` and its registry before each launch; each ticket has an assignee. The worst case is conflicting or duplicate pull requests |
| Sessions share one tracker account, so assignee alone does not name the owner | A second coordinator takes a claimed ticket for its own | The claim comment names the project; nothing makes it atomic |
| Disjoint behaviors share a file or a contract | Merge conflicts, or changes that pass alone and break together | A worktree per ticket and the repository's gate; only what the gate tests is caught |
| Admission is bypassed: a coordinator started by hand | Its scope is invisible to the check | Nothing |
| Cross-repository landings are not atomic | The first lands and the second fails | Land prerequisites first; the order is the coordinator's judgment |
| A scope grows with each addition | One project absorbs adjacent work and becomes a queue | The charter's "Done when" and the owner; no size limit |
| More disjoint projects than quota supports | Launches or workers cannot be routed | agroute's quota filter; the portfolio reports it and stops |

## What the org chart records

portula's org chart has node IDs, parents, roles, and statuses, and **no repository or
scope**. That is why one project can have workers in several repositories, and also why
project IDs must be unique. `portula org register` with an existing ID updates that row.
So two projects both named after their repository, `project:sdk`, collapse into one row,
and closing "the first" closes the other's workers too.

In each case below a portfolio has 1 project or 2, then runs
`portula org done <first project> --recursive`. Counts exclude the baton's own row.

| Case | Project rows | Rows closed | Rows still active |
| --- | --- | --- | --- |
| 2 projects in one repository, own IDs, 2 workers each | 2 | 3 | 3 |
| 2 projects in one repository, both `project:sdk`, 2 workers each | 1 | 5 | 0 |
| 1 project over 2 repositories, 1 worker in each | 1 | 3 | 0 |

## Verification

`python -m pytest tests/test_semantic_projects_report.py` runs each row of the last table
through the `portula` CLI in a temporary repository and state store. The other tables
state the policy; they are not produced by code.

See [project charter and relay patterns](https://github.com/xu-hao/portula/blob/main/skills/portfolio-coordinator/references/project-charter-and-relay.md)
for the templates a portfolio coordinator uses.
