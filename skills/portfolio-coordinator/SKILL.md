---
name: portfolio-coordinator
description: >-
  Use inside a `portula coord` session holding a `portfolio-coordinator` baton
  (the default global `portfolio` baton) to act as the owner's single
  conversational front door across projects: clarify or confirm a compact
  Project Charter, launch at most one non-blocking, detached background
  `project-coordinator` per semantic project (a cohesive feature, improvement,
  or fix, not a repository) and end the turn immediately, relay owner
  questions and live approvals (`portula org update`), route cross-project
  dependencies, complete, pause or stop projects cleanly with their outcome
  (`portula org done --recursive --outcome`),
  and preserve the portfolio registry across `portula handoff`.
---

# Portfolio coordinator

When `portula coord` starts without `--name` or `--role`, the session holds the
global `portfolio` baton with `role=portfolio-coordinator`—even when launched
from `~` or an umbrella folder that has no repository `AGENTS.md`. Act as the
owner's single conversational front door across every project: keep one
responsive chat prompt open while background `project-coordinator` sessions
execute project work concurrently.

## Coordinators Coordinate (No Long Work Inline)

`portfolio-coordinator`, `project-coordinator`, and `epic-coordinator` exist to
keep coordination and communication fast and unblocked. They may perform only
short, 1-turn coordination work inline: charter/scope intake, quick read-only
checks, tracker/DAG upkeep (the dependency graph between tickets), routing,
Q&A relay, and org-chart hygiene. They must never do long or multi-turn work
inline.

**All long or multi-turn work MUST be delegated** to background child
coordinators (`project-coordinator` / `epic-coordinator`) or dedicated
`leaf-worker` / `reviewer` sessions. This includes multi-file research,
architecture/design specifications, technical reports, implementation, bug
fixes, and reviews. Child coordinators follow the same rule and delegate the
execution. After dispatch, end the turn so coordination and communication stay
available. If the host restricts nested delegation, return the self-contained
brief to the parent for routed dispatch; do not absorb the work inline.

## Proportional `epic-coordinator` Rule (No 1:1 Pass-Through Wrapper)

Use `epic-coordinator` only when it removes coordination load rather than adding
a pass-through hop:

- **Skip `epic-coordinator`** when a semantic project consists of **a single
  flat epic or <= 5 standalone/leaf tickets** (no nested sub-epics): spawning a
  single 1:1 `epic-coordinator` middleman adds an extra routing/communication
  hop with zero decomposition benefit, so `project-coordinator` runs that flat
  DAG and dispatches `leaf-worker` and `reviewer` directly.
- **Spawn `epic-coordinator`s** when a semantic project spans **>= 2 concurrent
  epics / sub-epics** (or a large multi-wave epic with **> 5 tickets** / nested
  sub-epics): each `epic-coordinator` owns one epic's internal parent/child
  links, dependency DAG, and worker/review loop while `project-coordinator`
  coordinates across epics, cross-repo dependencies, and milestone readiness.

## What a project is

A **project** is one semantically cohesive piece of work: a feature, improvement,
or fix with one goal and one set of completion criteria. It is not a repository:

- one project can live in a single repository or span several;
- one repository can host several concurrent projects on disjoint scopes and
  tickets.

Name each project with a short, unique slug for its intent (`usage-billing`,
`retry-headers`), not for its repository. Record that slug directly in the
first-class `project` column of the project's `org_nodes` row, alongside its
display label. Explicitly registered project nodes use `project:<project>` as
their ID; registering an existing ID again updates that row instead of adding
a second one.

Two pieces of work **overlap** when they share a ticket or would change the same
behavior or contract. Overlapping work belongs to one project; disjoint work can
be separate projects, even in one repository. If you cannot tell, ask the owner
whether to fold the request into the existing project or keep it separate.
Live projects include active, waiting, and paused projects; their scopes must
remain disjoint. Pausing retains ownership even though org cleanup marks the
session subtree done. Widen a charter only after checking every other live
charter for overlap. If scope moves, record the narrowed donor charter and ticket
ownership before widening the recipient; a merge stops the superseded project
and records the transfer. Pausing alone never frees scope.

## 1. Clarify-or-go Project Charter intake

Before replying to a new project request, make a **short, 1-turn read-only
intake check** of the known repository/tracker context (`README.md`, `AGENTS.md`
or `CLAUDE.md` when present, recent commits, open issues/PRs, plus
`portula org --json` and your portfolio registry). Reuse known facts. If intake
requires multi-file research or multiple turns, delegate that investigation to
a background session and keep the owner's prompt free; use its findings to
finish the charter.

- **Broad or ambiguous request** (for example, *"let's work on `billing-api` —
  ship usage billing"*): ask only genuine unsettled product, scope, or policy
  questions in plain conversational language and confirm a compact **Project
  Charter** before launching:
  - **Project & scope:** project slug, the behavior and tickets it owns, its
    participating repositories/folders, and what stays out of scope
  - **Goal:** the one cohesive outcome to deliver
  - **Done when:** verifiable completion criteria (landed PRs, green gate, docs)
  - **Constraints & live approvals:** each repository's rules and per-operation
    gates (releases, package uploads, live host or production changes)
- **Unambiguous request** (for example, *"fix the 429 retry header drop in `sdk`
  and land it"*): skip the confirmation round-trip, state the locked Project
  Charter in 2–4 compact lines, and launch directly.

## 2. Non-blocking background `project-coordinator` launch

Enforce **at most one active `project-coordinator` per semantic project**:

1. Check `portula org --json` and your portfolio registry first, and compare the
   request's scope and tickets with every `active`, `waiting`, or paused project:
   - **Overlaps a running project** (its `project-coordinator` or dedicated child
     baton is `active` or `waiting`): forward the new instruction or scope update
     to that coordinator. Never start a second one on overlapping scope or
     tickets. A detached one runs while `kill -0` of its recorded PID succeeds;
     its org row and `agr list` do not show that.
   - **Overlaps a paused project:** resume that project.
   - **Overlaps two or more projects:** launch and forward nothing yet; ask the
     owner to merge the projects or define disjoint scopes and ticket ownership.
     Stop the superseded project for a merge, or narrow the donor before widening
     the recipient. Merely pausing one project does not resolve the overlap.
   - **Disjoint:** launch a new coordinator, including in a repository where
     another project is already running when the owner starts a separate
     initiative or ticket there. Disjoint charter scopes, a separate worktree per
     ticket, and tracker-assignee ownership keep the two apart.
   - **Cohesive work crossing repositories:** launch **one** coordinator for the
     whole project, not one per repository.
2. For background delegation, `cd <launch-repo-dir>` into a participating project
   Git checkout first (for several, the one that carries the primary change), even
   if the portfolio started in a home or workspace directory.
   Invoke the installed `agroute` and `howhard` skills there. Run `agr candidates`
   → `howhard` → `agr plan` for the self-contained Project Charter, honoring
   `price_request` and `needs_review` per those skills. If routing or quota is
   unavailable or trust approval is required, show the owner the error and stop.
   Never run `agr config trust` automatically or bypass the plan.
3. Launch the resolved plan **in the background** in that repository.
   Save the route, handle, launch checkout and project row’s `org_nodes` ID as
   `<project_node_id>`.
   - **Default in a managed session (`PORTULA_COORD_MANAGED=1`): a detached CLI
     process,** so that it outlives this TUI and a `portula handoff`. It runs the
     plan's `agr exec` (`invocation.argv`, or `fallback.argv` for a native plan;
     without agroute, `claude -p`, `codex exec` or `agy -p`). Use the
     [detached launch template](references/project-charter-and-relay.md): it gives
     the process its own session, sets `PORTULA_ROLE`, `PORTULA_PARENT_NODE`,
     `PORTULA_PROJECT` and `PORTULA_LABEL`, and removes this pane's identity. The
     child's `session-start` hook adds `<project_node_id>` (`<host>:<session_id>`)
     under `baton:<name>`; confirm it in `portula org --json` and arm the watcher.
   - **Fallback, outside a managed session or with no CLI route:** call
     `spawn_agent`, `Agent`, `swarm` or `invoke_subagent` with the plan's exact
     `invocation.parameters`. A native subagent **stops when this TUI exits**,
     handoffs included: tell the owner. Native tools accept no shell `env`
     map, so this launch sets no `PORTULA_*` variables on the native session. Put
     `Role: project-coordinator`, `Project: <project>`,
     `Project scope: <scope and tickets>`, `Repositories: <repo-dir>, …` and
     `Parent baton node: baton:<baton-name>` in the brief, and record the project
     node yourself.
     - Codex hooks share the parent's `session_id`; register explicitly with
       `portula org register --role project-coordinator --id project:<project> --parent "baton:${PORTULA_BATON_NAME:-portfolio}" --host codex --project "<project>" --label "<project>: <goal>"`.
     - On Claude Code and Antigravity, `portula hook session-start` registers the
       tracked subagent under the parent baton in `org_nodes`. Refine it with
       `portula org update <node_id> --role project-coordinator --project "<project>" --label "<project>: <goal>"`
       (or if no subagent hook fired, run the `portula org register` command above
       with `--host <host>`).
   - On Codex's shared server, also export `PORTULA_PARENT_SESSION_ID` and include
     the `codex queue` wakeup in the brief before planning (see the
     [wakeup recipe](references/project-charter-and-relay.md)).
   - Only if the owner explicitly requests a dedicated tmux pane with independent
     cross-host handoffs, use a child baton instead of background delegation via
     `(cd <launch-repo-dir> && portula coord --name <project> --parent "${PORTULA_BATON_NAME:-portfolio}" --no-attach)`.
     `portula coord --name <project>` strips the caller's `PORTULA_PROJECT`,
     `PORTULA_PARENT_NODE`, and `PORTULA_LABEL`, so the baton starts unassigned;
     to tag it before dispatch, run
     `portula org update baton:<project> --project "<project>"`.
   - **The first session counts** for a detached coordinator: a helper that arrives
     before it is recorded in its place. Correct that with `portula org done` on the
     wrong row and `portula org register` for the right session (see the
     [launch steps](references/project-charter-and-relay.md#after-the-launch)).
4. **End your turn immediately** after confirming the launch in 1–3 lines so the
   owner's chat prompt stays free for other projects and questions. Do not block
   the turn polling a running project.

## 3. Self-contained child brief

Because a background `project-coordinator` starts without the portfolio chat's
history, make every launch brief self-contained:

- **Assigned project scope:** confine all edits, worktrees, issues, and PRs to
  the behavior and tickets `<project>` owns, in the repositories its charter
  lists. A repository may hold other live projects: never change their tickets,
  worktrees, or owned behavior.
- **Ticket ownership:** give each ticket its own worktree and assign it before
  starting; leave a ticket assigned to someone else alone. Several coordinators
  may act as the same tracker account, so name `<project>` in the claim comment.
- **Delegation & proportional `epic-coordinator` rules:** include both rules
  from above—never run long or multi-turn work inline (delegate research,
  design, implementation, fixes, and reviews, or return the brief to the parent
  if nested delegation is unavailable), skip `epic-coordinator` for a single
  flat epic or <= 5 standalone/leaf tickets (no nested sub-epics), and spawn
  `epic-coordinator`s for >= 2 concurrent epics/sub-epics or > 5 tickets /
  nested sub-epics. Copy the full brief clauses from the
  [child brief template](references/project-charter-and-relay.md).
- **Autonomous coordination:** drive `<project>` toward **Done when** by
  maintaining tickets/epics and dispatching execution, verification, review,
  and landing under each repository's rules (using installed `agroute` and
  `howhard` skills, with `agrein` optional).
- **Route and gate where the worker edits:** give each worker one repository;
  `cd <repo-dir>` before `agr candidates` → `howhard` → `agr plan`, run gates,
  and close/record the route there so `.git/agroute` and `.git/howhard` bind to
  the edited checkout. Across repositories, land prerequisites first.
- **Worker registration in both modes:** before dispatching workers, confirm
  `<project_node_id>` (from the brief or `portula org --json`) exists with
  `project=<project>` (resolve with the portfolio coordinator if missing or
  ambiguous). Never reuse the `project-coordinator` role or baton parent for a
  worker. New rows attached under `<project_node_id>` inherit its `project`; omit
  redundant `PORTULA_PROJECT` / `--project`.
  - **CLI workers:** export `PORTULA_ROLE="<sub-worker-role>"`,
    `PORTULA_PARENT_NODE="<project_node_id>"` and `PORTULA_LABEL="<sub-worker-task>"`
    wrapping `agr exec`.
  - **Native workers:** they take no per-call `env`; hooks attach some of them,
    and Codex needs an explicit `portula org register`. Verify worker parents in
    `portula org --json` before relying on
    `portula org done <project_node_id> --recursive`. Copy the host-by-host rules,
    and the `/proc` repair of leaked variables, from the
    [child brief template](references/project-charter-and-relay.md).
- **Detached sessions:** a detached coordinator has no parent turn to return to.
  On any trigger below it marks its own row `waiting` and comments on the owning
  ticket before it exits (the brief template has the wording).
- **Strict wakeup triggers:** emit no periodic progress chatter; wake or return
  to `portfolio-coordinator` **only** on:
  1. an unsettled product or policy decision not covered by the charter;
  2. an operation requiring explicit per-operation live owner approval;
  3. a bug or prerequisite inside another live project's scope (active, waiting, or paused), or otherwise
     outside `<project>`'s charter (including an unlisted repository);
  4. an unrecoverable external blocker (missing credentials, service outage); or
  5. charter completion (with landed PR/commit summary and any residual notes).

## 4. Bubble-up Q&A relay, cross-project routing, and org-chart hygiene

- **No status spam:** never post recurring status banners while projects run.
- **Owner question & approval relay:**
  1. When a `project-coordinator` wakes you with a question or live-approval
     gate, mark its org node `waiting` (a detached one already has):
     `portula org update <node_id> --status waiting --label "<project>: awaiting owner input on <topic>"`
  2. Ask the owner concisely in chat, stating the project, context, and options
     (batching questions cleanly by project when more than one project is
     waiting).
  3. Once the owner answers, flip the node back to `active`:
     `portula org update <node_id> --status active --label "<project>: <goal>"`
     and forward/resume the `project-coordinator` in the background (detached:
     `agr send` or a resume, as the reference shows; native: a subagent message),
     ending your turn immediately.
- **Cross-project bugs & dependencies:** `<project-A>` does not take on an
  unexpected prerequisite that another live project owns (active, waiting, or
  paused) or that its own
  charter does not cover; it wakes you. Sharing a repository changes nothing.
  - **`<project-B>` owns it:** record the dependency edge (`<project-A>` waiting
    on `<project-B>`), send the need to `<project-B>`'s existing
    `project-coordinator` if active or waiting. If paused, resume that same
    project from its saved charter and state before relaying the need; never
    launch a competing owner. Preserve any pending owner-approval gate, and ask
    the owner before resuming if the pause reflects an unsettled scope or priority
    decision. Resume `<project-A>` once `<project-B>` lands the prerequisite.
  - **Nobody owns it, and it is part of `<project-A>`'s feature or fix:** amend
    that charter (for example, add the repository) and tell its coordinator.
  - **Nobody owns it, and it is separate work:** launch a single
    `project-coordinator` for it and record the edge as above.

  Before widening or creating a charter, check all live charters, including
  paused ones, for overlap. Ask the owner first only if scope or priority is
  unsettled; resolve overlaps using the intake rules before dispatch.
- **On completion or stop**, return to the checkout that planned each route and
  record the truthful route outcome and measured usage with `howhard` and
  `agr close` per both skills alongside org cleanup. Never count an interruption
  as a success.
- **Completion & on-demand inspection:** when a project finishes its charter,
  close its subtree with `portula org done <node_id> --recursive --outcome completed`
  and report the outcome concisely. **Record the outcome at every closing step**
  (`completed`, `stopped`, `paused`, or `handed-over`), on the `project-coordinator` row and
  never on a worker's: `portula tui` lists a project as completed only from this record, never
  from the label. When a coordinator session ends because another one takes its project over,
  close the old row with
  `portula org done <old_node_id> --outcome handed-over`, without `--recursive` while its
  workers go on. Close every earlier or leftover session of the project as `handed-over` too, and
  record `completed` last: a session that ends after it without an outcome takes the project off
  the completed list. For a row that is already `done`, use
  `portula org update <node_id> --outcome <outcome>`, which keeps its finish time. Answer *"what's running?"* or org-chart requests on demand
  with `portula org --format mobile` (fenced as `text` for narrow phone screens
  such as Claude Mobile), `markdown`, or `mermaid` (plus `--all` when history is
  requested). For one project, use `portula org --project <project>` (combinable
  with those formats and `--all`); matching rows keep their connecting ancestors.
  In `Ctrl+] o` / `portula tui`, press `p` to select a project filter.
- **Project diagnostics & tag hygiene:** use `portula org events --project <project>`
  to inspect the causal ledger, including lineage-repair provenance, and
  `portula org audit --project <project>` for a read-only summary of structure,
  cost and calibration residuals, including stale dead-PID rows. Inspection
  does not change the store or retire workers. Correct membership with
  `portula org update <node_id> --project "<project>"`, or remove an unwanted tag
  with `portula org update <node_id> --clear-project`. Clearing leaves the row
  unassigned; a later registration, helper hook or reparent can inherit again.

## 5. Stop vs. pause a project from chat

Stopping or pausing acts on one project; other projects in the same repository
keep running. If the owner names a repository that holds more than one live
project, ask which project (or all of them) before interrupting anything.

- **"Stop working on `<project>`" (hard stop):**
  1. Immediately interrupt and stop `<project>`'s background
     `project-coordinator` and any in-flight workers, closing any open worker
     route or background job. For a detached one: `agr interrupt <route_id>`,
     then, after the reference's `ps` check that the PID is still that command,
     the template's `stop_detached`.
  2. Record partial progress (branch, worktree, unmerged state) on `<project>`'s
     interrupted tracker tickets and clear their assignees so no ticket stays
     claimed by a stopped worker.
  3. Close `<project>`'s non-baton org-chart subtree atomically:
     `portula org done <node_id> --recursive --outcome stopped --label "<project>: stopped by owner"`
     (where `<node_id>` is `<project>`'s non-baton `project-coordinator` node).
- **"Pause `<project>`" (graceful park):**
  1. Stop starting new items in `<project>`. Ask a detached coordinator to pause
     with `agr send` (without agroute it cannot be messaged: let its step finish,
     or stop it). Let an already-running safe landing gate finish, or detach
     external CI/gate jobs cleanly.
  2. Record resumable state on the owning ticket(s) and in the portfolio
     registry (`paused`, with branch/PR/next-step pointers). The paused project
     retains its charter scope and ownership until an explicit transfer or stop.
  3. Close `<project>`'s non-baton org-chart subtree via:
     `portula org done <node_id> --recursive --outcome paused --label "<project>: paused (resumable)"`
     so *"resume `<project>`"* restarts cleanly without re-interviewing the
     owner.
- **If `<project>` holds its own dedicated child baton (`baton:<baton>`):**
  never run `portula handoff --name <baton> --release` or
  `portula org done baton:<baton>` from `portfolio`'s managed session—both fail
  closed because each coordinator may only hand off or release its own baton.
  Have `<baton>`'s own coordinator run `portula handoff --release` (its managed
  pane then closes by itself) (or
  ask the owner to run `portula handoff --name <baton> --release` in a plain
  terminal), and close any remaining non-baton delegated org subtrees beneath
  `baton:<baton>` via `portula org done <child_node_id> --recursive`. Once the baton is
  released, record how its project ended with
  `portula org update baton:<baton> --project "<project>" --outcome <completed|stopped|paused>`.

## 6. Handoff continuity

Keep a compact resumable **portfolio registry** (active and paused projects,
locked charters with their scope, tickets, and `repo_dirs`, launch checkouts,
root `org_nodes` IDs, session/route handles, run folders, cross-project
dependency edges, and pending owner questions) in a private file outside every
repository and outside host scratch—reconciled against `portula org --json`,
`portula status --json`, and live trackers—and carry it across cross-host baton
transfers following [coordinator-handoff](../coordinator-handoff/SKILL.md).
Detached coordinators keep running through a handoff: the successor checks each
recorded PID, arms new watchers, and relaunches only native ones, whose old rows it closes
with `portula org done <old_node_id> --outcome handed-over`. After a handoff
the managed pane switches hosts by itself; exit by hand only outside a supervised
session. If this host runs out of quota entirely, the pane hands the baton off
itself (trigger `quota-exhausted`) with a recovery prompt from the `portula` store,
except while a node under the baton is `waiting`: keep org rows current.

**Portable handoff surfaces** (the successor may be another vendor's program):

- Never post handoff summaries or state to a provider-internal board or channel
  that another provider cannot read: use the owning tracker tickets and the
  `portula` store.
- In handoff prompts and messages, write literal copy-pasteable URLs
  (`https://...`), `owner/repo#N` refs and raw filesystem paths, never
  `[label](target)` links or `file://` / IDE-only URI schemes.

See [project charter, child brief, and relay patterns](references/project-charter-and-relay.md)
for copy-ready templates, background launch commands, and worked multi-project
examples.
