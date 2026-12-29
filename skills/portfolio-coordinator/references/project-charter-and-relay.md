# Project charter, child brief, and relay patterns

This reference pairs with [portfolio-coordinator](../SKILL.md) and
[coordinator-handoff](../../coordinator-handoff/SKILL.md) inside a managed
`portula coord` portfolio session (`PORTULA_COORD_MANAGED=1`,
`PORTULA_ROLE=portfolio-coordinator`).

## 1. Clarify-or-go intake and Project Charter template

Start with a short, 1-turn read-only intake check of known repository/tracker
context (`README.md`, `AGENTS.md` / `CLAUDE.md`, `git status` / recent commits,
open issues/PRs) plus `portula org --json`. Reuse known facts; delegate any
multi-file research or investigation requiring multiple turns to a background
session and use its findings to finish intake.

A project is one cohesive feature, improvement, or fix, not a repository. The
rows below run in order against the same portfolio, with two repositories,
`billing-api` and `sdk`.

Live projects include active, waiting, and paused projects, and their scopes must
be disjoint. A paused project retains ownership even though its session subtree
is marked done. Before widening a charter, check every other live charter for
overlap. Transfer scope and tickets by recording the narrowed donor charter
before widening the recipient; for a merge, stop the superseded project and
record the transfer. Merely pausing a project never frees its scope.

| Owner prompt | Intake behavior |
| --- | --- |
| Broad or underspecified (*"let's work on `billing-api` — ship usage billing"*) | Skim `billing-api`, surface what already exists (for example, metering schema vs. missing invoice webhook), ask only the 1–3 unsettled product/policy questions, and confirm the compact charter for project `usage-billing` before launching. |
| Specific and actionable (*"fix the 429 retry header drop in `sdk` and land it"*) | Skim `sdk` to locate the tracker/code context, state the locked charter for `retry-headers` in 2–4 lines, launch its background `project-coordinator` immediately, and end the turn. |
| Overlaps a running project (*"also add `Retry-After` jitter tests to `sdk`"*) | Same retry behavior, so do **not** spawn a second `project-coordinator`; amend `retry-headers`' charter in the portfolio registry and forward the addition to its running coordinator. |
| Disjoint work in a busy repository (*"add cursor pagination to `sdk`'s list calls"*) | No shared ticket or behavior with `retry-headers`: launch a second coordinator, `sdk-pagination`, in `sdk`. Each ticket gets its own worktree. |
| One change across repositories (*"carry a trace ID from `sdk` requests into `billing-api`'s logs"*) | One cohesive feature: launch a single `request-tracing` coordinator that owns the work in both repositories. |
| Straddles two projects (*"resume a list cursor after a retried call"*) | Overlaps both `retry-headers` and `sdk-pagination`: ask the owner to merge the projects or define disjoint scopes and ticket ownership. Stop the superseded project for a merge, or narrow the donor before widening the recipient; pausing alone does not resolve overlap. Launch and forward nothing meanwhile. |

### Compact Project Charter format

```markdown
**Project Charter — `<project>`** (`<repo-dir>`[, `<repo-dir>` …])
- **Goal:** <one cohesive feature, improvement, or fix, in one sentence>
- **Done when:** <concrete acceptance criteria: tests/gate green, PR(s) reviewed and landed, docs/changelog updated>
- **Scope & tickets:** <behavior or contract this project owns, and its tickets>; out of scope: <explicit boundaries>
- **Repositories & constraints:** edit only the listed repositories, only within this scope; follow each one's `AGENTS.md`
- **Live-approval gates:** ask owner per operation before any release, package upload, or live/production change
```

## 2. Self-contained `project-coordinator` brief template

Pass a self-contained brief when spawning each project's single background
`project-coordinator`. Live projects have disjoint scopes, so the child needs
only its own charter: whatever falls outside it goes back to the portfolio.

```markdown
Role: project-coordinator
Project: <project>
Project scope: <behavior and tickets this project owns> (confine all edits, worktrees, issues, and PRs to this scope; other projects may be live in the same repository)
Repositories: <repo-dir>[, <repo-dir> …]
Parent baton node: baton:<baton-name>
Project node ID: <project_node_id> (if unknown, resolve with `portula org --json` before dispatch)

### Coordinators Coordinate (No Long Work Inline)
- portfolio-coordinator, project-coordinator, and epic-coordinator exist to keep coordination
  and communication fast and unblocked. Only short, 1-turn coordination work stays inline:
  charter/scope intake, quick read-only checks, tracker/DAG upkeep, routing, Q&A relay,
  and org-chart hygiene. Never perform long or multi-turn work inline.
- All long or multi-turn work MUST be delegated to background child coordinators
  (project-coordinator / epic-coordinator) or dedicated leaf-worker / reviewer sessions.
  This includes multi-file research, architecture/design specifications, technical reports,
  implementation, bug fixes, and reviews. Child coordinators delegate execution too.
- End the turn after dispatch. If nested delegation is unavailable, return a self-contained
  brief to the parent for routed dispatch; do not take the long work inline.

### Proportional epic-coordinator Rule (No 1:1 Pass-Through Wrapper)
- **Skip `epic-coordinator`** when this project is a single flat epic or <= 5 standalone/leaf
  tickets (no nested sub-epics): spawning a single 1:1 `epic-coordinator` middleman adds an
  extra routing/communication hop with zero decomposition benefit, so run that flat DAG and
  dispatch `leaf-worker` and `reviewer` directly.
- **Spawn `epic-coordinator`s** when this project spans >= 2 concurrent epics / sub-epics
  (or a large multi-wave epic with > 5 tickets / nested sub-epics): each `epic-coordinator`
  owns one epic's internal parent/child links, dependency DAG, and worker/review loop while
  `project-coordinator` coordinates across epics, cross-repo dependencies, and milestone
  readiness.

### Tickets, worker routing and gates
- One worktree per ticket. Assign the ticket before starting and name <project> in the claim
  comment; never start a ticket that is someone else's.
- Give each worker one repository. `cd` into the <repo-dir> it edits, then run `agr candidates`
  -> `howhard` -> `agr plan` there, so `.git/agroute` and `.git/howhard` bind to the
  repository being changed. Run that repository's gates, and close the route and record its
  outcome from there.
- Across repositories, land a prerequisite before the change that needs it.

### Worker registration
- Whether launched natively or by CLI, confirm your project row exists and carries
  `project=<project>` in its first-class `org_nodes.project` field before dispatch.
  If missing or ambiguous, resolve it with the portfolio coordinator first.
- Give each worker its own role (epic-coordinator, leaf-worker or reviewer).
  Never pass your project-coordinator role or the baton parent to a worker.
- New epic-coordinator, leaf-worker and reviewer rows attached under `<project_node_id>`
  inherit its project automatically; their children inherit in turn. Omit redundant
  `PORTULA_PROJECT` / `--project` unless overriding membership. Reparenting an unassigned
  worker also inherits the new parent's project. Existing assignments persist;
  changing your project's tag does not retag existing descendants.
- For each CLI worker, export `PORTULA_ROLE="<sub-worker-role>"`, `PORTULA_PARENT_NODE="<project_node_id>"`
  and `PORTULA_LABEL="<sub-worker-task>"` in the command wrapping `agr exec`.
- For a nested CLI subprocess passively inheriting `PORTULA_ROLE`, `PORTULA_PARENT_NODE`
  and `PORTULA_LABEL`, the session-start hook uses `/proc` ancestry to find the nearest
  live tracked non-baton ancestor. When the claimed parent and role match that ancestor's
  own assignment, it repairs the leak: the child attaches under the ancestor as
  `leaf-worker` and its inherited label is cleared. A valid `PORTULA_PROJECT` distinct
  from the ancestor's current project is preserved; unset, invalid or matching values
  inherit the current parent project, including `null`. Explicitly naming the ancestor
  itself as `PORTULA_PARENT_NODE` keeps the child's requested role, label and project.
- Native workers (`Agent`, `swarm`, `invoke_subagent`, `spawn_agent`) inherit the parent process
  environment. These tools take no per-call `env` map. When the Claude Code or Antigravity
  hook identifies the live delegated CLI parent, it ignores inherited `PORTULA_PARENT_NODE`,
  `PORTULA_ROLE`, `PORTULA_LABEL` and `PORTULA_PROJECT` and places the worker under
  `<project_node_id>` with the parent's stored project.
  Run `portula org update <worker_node_id> --role <sub-worker-role> --label "<sub-worker-task>"`.
  Repeat hooks with only inherited values preserve the role, label, project and any updated parent.
  If the host omits parent identity, inspect `portula org --json` and repair the parent with
  `--parent "<project_node_id>"` or register a missing row.
- For a native Claude Code project (`claude:<portfolio_sid>:<proj_agent_id>`),
  worker hooks report the root `session_id` and the worker's `agent_id` without
  a `parent_agent_id`. Workers initially appear under `baton:<name>`. If Claude
  allows only one subagent level, return the worker brief to the portfolio
  coordinator for routed dispatch. Whoever launches the worker must run
  `portula org update <worker_node_id> --parent "<project_node_id>" --role <sub-worker-role> --label "<sub-worker-task>"`
  or, if the row is missing, `portula org register --parent "<project_node_id>" --id <worker_node_id> --host claude --role <sub-worker-role> --label "<sub-worker-task>"`.
  Verify the worker's parent in `portula org --json` before relying on
  `portula org done <project_node_id> --recursive`. Repeat hooks with only the
  root session and no explicit override preserve this assignment.
- Native Antigravity projects expose `parentConversationId` on worker hooks,
  so workers attach automatically under the live `agy:<proj_conv_id>` row.
- Codex native hooks share the parent's session ID. Register each worker explicitly with
  `portula org register --role <sub-worker-role> --id <worker_id> --parent "<project_node_id>" --host codex --label "<sub-worker-task>"`.
  This lets `portula org done <project_node_id> --recursive` close the entire project subtree.

### Project Charter
- Goal: <goal>
- Done when: <acceptance criteria>
- Constraints: follow `<repo-dir>/AGENTS.md` in each listed repository. Use agroute and howhard for delegation there. The agrein workflow skills are optional.
- Live-approval gates: pause and escalate before any release, package upload, or live/production mutation.

### Operating Contract
1. Coordinate autonomously until **Done when** is met: maintain tickets and dispatch
   background sessions for research, design, implementation, verification, review, and
   landing under each repository's rules. Apply the delegation rule above at every layer.
2. Emit no periodic status noise. Return or wake `portfolio-coordinator` ONLY when:
   - an unsettled product/UX/policy ruling cannot be derived from the charter or repository;
   - an operation requires per-operation live owner approval;
   - a bug or prerequisite falls inside another live project's scope (active, waiting, or paused), or otherwise
     outside this charter (including an unlisted repository);
   - an unrecoverable external blocker halts progress; or
   - the Project Charter is complete (summarize landed PRs/commits and any follow-up notes).
```

## 3. Non-blocking background launch & wakeup recipes

Start in a participating project Git checkout with `cd <launch-repo-dir>`, even
when the portfolio launched from a non-Git parent folder. For a project spanning
several repositories, choose the one carrying the primary change; the
coordinator's workers are still routed in the repository each one edits. Prepare
the self-contained brief above before planning. For a Codex shared-server
portfolio, resolve
the portfolio thread from `CODEX_THREAD_ID`, `PORTULA_SESSION_ID` or
`portula status --json`. Export `PORTULA_PARENT_SESSION_ID="<portfolio_thread_id>"`
for CLI children and include this wakeup on questions or completion in the brief.

```sh
codex queue --thread "$PORTULA_PARENT_SESSION_ID" --message "<project>: <question or completion>" --resume
```

Invoke the installed `agroute` and `howhard` skills in that checkout. Follow
`agr candidates` → `howhard` → `agr plan`, respecting `price_request` and
`needs_review` as instructed by the skills. Report unavailable routing, exhausted
quota or a trust prompt directly to the owner and stop. Never approve trust
automatically with `agr config trust` or launch an unrouted child.

For either background mode, save the route, handle, `<launch-repo-dir>` and
project row’s `org_nodes` ID as `<project_node_id>`; run `agr send` and
`agr close` for that route from that repository. Include the ID in the brief if
known.
Otherwise the child can find it with `portula org --json`. Use the recorded ID
(for example `project:<project>`, `agy:<conv_id>` or `claude:agent:<agent_id>`).

- **`execution_mode == "native"`** Call Codex `spawn_agent`, Claude Code `Agent`
  or Antigravity `swarm` / `invoke_subagent` with the exact `invocation.parameters`.
  Native tools accept no shell `env` map, so the launch sets no `PORTULA_*`
  variables on the native session. The brief carries the role, project scope,
  repositories and parent baton. The portfolio coordinator records the project
  row with `project=<project>` in its first-class `project` column and uses
  native messages for replies.
  - On Codex, hooks share the parent's `session_id`. The portfolio coordinator runs
    `portula org register --role project-coordinator --id project:<project> --parent "baton:${PORTULA_BATON_NAME:-portfolio}" --host codex --project "<project>" --label "<project>: <goal>"`.
  - On Claude Code and Antigravity, `portula hook session-start` registers the
    tracked subagent under the parent baton in `org_nodes`. The portfolio coordinator
    runs `portula org update <node_id> --role project-coordinator --project "<project>" --label "<project>: <goal>"`.
    If no separate hook fired, use `portula org register --role project-coordinator --id project:<project> --parent "baton:${PORTULA_BATON_NAME:-portfolio}" --host <host> --project "<project>" --label "<project>: <goal>"`.
- **`execution_mode == "cli"`** Run the planned `agr exec` asynchronously inside
  `<launch-repo-dir>`. In the same background command, export the following variables
  before executing the plan so the child CLI's `portula hook session-start`
  receives them directly and automatically registers `<project_node_id>`
  (`<host>:<session_id>`) under `baton:<name>`.

  ```sh
  export PORTULA_ROLE=project-coordinator
  export PORTULA_PROJECT="<project>"
  export PORTULA_PARENT_NODE="baton:${PORTULA_BATON_NAME:-portfolio}"
  export PORTULA_LABEL="<project>: <goal>"
  ```

  Include the shared-server parent session ID above when applicable.
  Relay decisions with `agr send <route_id> "<owner decision>"` in the background.
  For Codex with `--no-daemon`, let background task completion wake the portfolio turn.
- **Dedicated child baton (opt-in only):**
  - Run `(cd <launch-repo-dir> && portula coord --name <project> --parent
    "${PORTULA_BATON_NAME:-portfolio}" --no-attach)` (so `start_dir` records
    `<launch-repo-dir>`) only when the owner explicitly wants a separate child
    tmux pane with its own independent cross-host baton handoffs.
  - `portula coord --name <project>` strips the caller's `PORTULA_PROJECT`,
    `PORTULA_PARENT_NODE` and `PORTULA_LABEL` from new baton panes. The baton
    starts unassigned; run `portula org update baton:<project> --project "<project>"`
    before dispatching children that should inherit its project.

## 4. Bubble-up Q&A, cross-project relay, and pause/stop hygiene

### Project inspection and ledger diagnostics

Use the stored project identifier to inspect one project's work on demand:

```sh
portula org --project <project>
portula org events --project <project>
portula org audit --project <project>
portula tui
```

`org --project` keeps matching rows and their connecting ancestors; combine it
with `--format mobile`, `markdown` or `mermaid` for chat, and `--all` for history.
In the TUI, press `p` to choose a project filter from the current snapshot.
`org events` shows the causal ledger and lineage-repair provenance; `org audit`
summarizes structure, cost and calibration residuals, including stale dead-PID
rows. These diagnostics only read the store; they do not retire stale workers.

Correct a node's membership with
`portula org update <node_id> --project "<project>"`, or clear an unwanted tag
with `portula org update <node_id> --clear-project`. Clearing leaves it
unassigned, so a later registration, helper hook or reparent can inherit again.
Neither operation rewrites existing descendants' project assignments. Verify
the actual parent links before recursive cleanup; project filters are views,
while `org done --recursive` follows the node subtree.

### Owner question & approval lifecycle

1. **Child pauses on a question:**
   ```sh
   portula org update <node_id> \
     --status waiting \
     --label "<project>: awaiting owner ruling on <topic>"
   ```
2. **Batch concisely in chat:** if both `usage-billing` and `retry-headers` have
   pending questions, present one grouped turn:
   - **`usage-billing`** — *Prorate mid-cycle plan upgrades immediately or on the
     next invoice? (Recommended: next invoice, matching existing downgrade behavior.)*
   - **`retry-headers`** — *Ready to tag `v1.4.2` after PR #88 landed; approve release tag?*
3. **Resume immediately after owner reply:**
   ```sh
   portula org update <node_id> \
     --status active \
     --label "<project>: <goal>"
   ```
   Forward each ruling to its `project-coordinator` in the background and end
   the turn.

### Cross-project dependency relay (`usage-billing` -> `retry-headers`)

`usage-billing`'s `project-coordinator` discovers that `sdk` strips an
idempotency header that its billing calls need. Header handling on retries
belongs to the live `retry-headers` project, which may be active, waiting, or
paused.

1. Keep `usage-billing` inside its charter: it does not patch `sdk` (mark its
   node `waiting` with `--label "usage-billing: waiting on retry-headers"` if
   blocked, or let it continue unblocked tickets).
2. In the portfolio, find who owns the behavior:

   | Owner of the prerequisite | Action |
   | --- | --- |
   | An active or waiting project (`retry-headers` here) | Send the reproduction and required contract to its existing `project-coordinator`; preserve any pending owner-approval gate. |
   | A paused project | Resume that same project from its saved charter and state, then relay the need; never launch a competing owner. Preserve any pending owner-approval gate. Ask the owner before resuming if the pause reflects an unsettled scope or priority decision. |
   | Nobody, and it is part of `usage-billing`'s feature | Amend that charter to add the `sdk` scope and repository, and tell its coordinator, which routes the `sdk` worker inside `sdk`. |
   | Nobody, and it is separate work | Launch one background `project-coordinator` with a focused charter. |

   Before widening or creating a charter, check all live charters, including
   paused ones, for overlap; resolve any overlap using the intake rules. Ask the
   owner first only if scope or priority is unsettled, including a breaking or
   policy choice.
3. Record `usage-billing -> retry-headers` in the portfolio registry. When the
   fix lands, forward the commit/PR/version to `usage-billing`'s
   `project-coordinator` and flip it back to `active`.

The same relay applies when both projects work in one repository: the boundary
is the owned scope, not the checkout.

When a routed project completes or stops, record its actual outcome and
measured usage using `howhard` and `agr close` per the installed skills, each
route from the repository that planned it. Close its non-baton subtree with `portula org done <node_id> --recursive`.

### Stop vs. pause subtree cleanup (`portula org done --recursive`)

Closing a project's root `org_nodes` row alone would leave any child
`epic-coordinator`, `leaf-worker`, or `reviewer` rows appearing `active` in
`portula org` and `portula tui`. Always close the whole non-baton subtree
atomically with `--recursive`:

Each command closes one project's subtree; other projects in the same repository
keep running.

```sh
# Hard stop ("Stop working on usage-billing"):
# 1. Interrupt background project-coordinator + in-flight workers and close worker routes.
# 2. Post partial state on this project's interrupted tickets and clear their assignees.
# 3. Finish the entire active/waiting org subtree in one transaction:
portula org done <node_id> --recursive --label "usage-billing: stopped by owner"

# Graceful pause ("Pause usage-billing"):
# 1. Stop starting new items; let a running safe landing gate finish or detach external CI.
# 2. Save resumable ticket comments + portfolio registry pointer; retain charter ownership.
# 3. Finish the active/waiting org subtree while keeping the paused charter resumable:
portula org done <node_id> --recursive --label "usage-billing: paused (resumable)"
```

`--recursive` marks `<node_id>` and every `active` or `waiting` non-`baton`
descendant `done` (applying `--label` only to `<node_id>` itself, preserving
already-terminal descendants and their timestamps/labels, and leaving any
separate `source = 'baton'` child baton and its subtree untouched).

If a project was started as a dedicated child baton (`baton:<baton>`), never run
`portula handoff --name <baton> --release` or `portula org done baton:<baton>`
from `portfolio`'s managed session (both fail closed because each coordinator
may only hand off or release its own baton). Have `<baton>`'s own coordinator
run `portula handoff --release` and exit—or ask the owner to run
`portula handoff --name <baton> --release` in a plain terminal—and close any
remaining non-baton delegated org subtrees beneath `baton:<baton>` via
`portula org done <child_node_id> --recursive`.

## 5. Resumable portfolio registry across `portula handoff`

Maintain a compact JSON or Markdown registry in private session/state scratch
space (never in tracked repository files), reconciled against `portula org --json`:

```json
{
  "baton": "portfolio",
  "projects": {
    "usage-billing": {
      "scope": "Usage-based invoice line items: metering aggregation and invoice webhook",
      "repo_dirs": ["<workspace>/billing-api"],
      "launch_repo_dir": "<workspace>/billing-api",
      "tickets": ["billing-api#12", "billing-api#13"],
      "status": "waiting_owner",
      "org_node_id": "claude:proj-billing-01",
      "handle": {"kind": "claude-session", "id": "proj-billing-01"},
      "charter": {
        "goal": "Ship usage-based invoice line items",
        "done_when": "Metering aggregator + webhook PRs landed with green gate",
        "approval_gates": ["production migration", "release tag"]
      },
      "depends_on": ["retry-headers"],
      "pending_question": "Prorate mid-cycle plan upgrades immediately or on next invoice?"
    },
    "retry-headers": {
      "scope": "429 retry handling: Retry-After and idempotency headers",
      "repo_dirs": ["<workspace>/sdk"],
      "launch_repo_dir": "<workspace>/sdk",
      "tickets": ["sdk#21"],
      "status": "active",
      "org_node_id": "codex:proj-sdk-02",
      "handle": {"kind": "codex-thread", "id": "proj-sdk-02"},
      "charter": {
        "goal": "Preserve Retry-After and idempotency headers on 429 retries",
        "done_when": "Fix + regression test PR landed on main",
        "approval_gates": ["package publish"]
      },
      "depends_on": [],
      "pending_question": null
    },
    "request-tracing": {
      "scope": "Trace ID from sdk requests into billing-api logs",
      "repo_dirs": ["<workspace>/sdk", "<workspace>/billing-api"],
      "launch_repo_dir": "<workspace>/sdk",
      "tickets": ["sdk#24", "billing-api#15"],
      "status": "active",
      "org_node_id": "claude:proj-trace-03",
      "handle": {"kind": "claude-session", "id": "proj-trace-03"},
      "charter": {
        "goal": "Carry one trace ID from sdk calls into billing-api logs",
        "done_when": "sdk header PR and billing-api logging PR both landed",
        "approval_gates": ["package publish"]
      },
      "depends_on": [],
      "pending_question": null
    }
  }
}
```

When `portula handoff --check --json` recommends a cross-host handoff at a clean
turn boundary (with no unsettled owner question or unsafe session-bound command
open), follow [coordinator-handoff](../../coordinator-handoff/SKILL.md): write a
short successor prompt pointing to the portfolio registry file, active
`org_nodes` IDs (`portula org --json`), and any detached background handles so
the incoming host resumes portfolio supervision without losing a project.
