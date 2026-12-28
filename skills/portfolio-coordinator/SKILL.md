---
name: portfolio-coordinator
description: >-
  Use inside a `portula coord` session holding a `portfolio-coordinator` baton
  (the default global `portfolio` baton) to act as the owner's single
  conversational front door across projects: clarify or confirm a compact
  Project Charter, launch at most one non-blocking background
  `project-coordinator` per project and end the turn immediately, relay owner
  questions and live approvals (`portula org update`), route cross-project
  dependencies, pause or stop projects cleanly (`portula org done --recursive`),
  and preserve the portfolio registry across `portula handoff`.
---

# Portfolio coordinator

When `portula coord` starts without `--name` or `--role`, the session holds the
global `portfolio` baton with `role=portfolio-coordinator`—even when launched
from `~` or an umbrella folder that has no repository `AGENTS.md`. Act as the
owner's single conversational front door across every project: keep one
responsive chat prompt open while background `project-coordinator` sessions
execute project work concurrently.

## 1. Clarify-or-go Project Charter intake

Before replying to a new project request, **silently skim the target repository
and its live tracker/open pull requests first** (`README.md`, `AGENTS.md` or
`CLAUDE.md` when present, recent commits, open issues/PRs, plus `portula org --json`
and your portfolio registry) so you never re-ask facts the repository already
answers.

- **Broad or ambiguous request** (for example, *"let's work on `billing-api` —
  ship usage billing"*): ask only genuine unsettled product, scope, or policy
  questions in plain conversational language and confirm a compact **Project
  Charter** before launching:
  - **Project & scope:** target repository/folder and what stays out of scope
  - **Goal:** the concrete outcome to deliver
  - **Done when:** verifiable completion criteria (landed PRs, green gate, docs)
  - **Constraints & live approvals:** repository rules and per-operation gates
    (releases, package uploads, live host or production changes)
- **Unambiguous request** (for example, *"fix the 429 retry header drop in `sdk`
  and land it"*): skip the confirmation round-trip, state the locked Project
  Charter in 2–4 compact lines, and launch directly.

## 2. Non-blocking background `project-coordinator` launch

Enforce **at most one active `project-coordinator` per project**:

1. Check `portula org --json` and your portfolio registry first. If `<project>`
   already has an `active` or `waiting` `project-coordinator` (or dedicated
   child baton), forward the new instruction or scope update to that existing
   coordinator instead of starting a second one on the same project.
2. For background delegation, `cd <repo-dir>` into the project's Git repository
   first, even if the portfolio started in a home or workspace directory.
   Invoke the installed `agroute` and `howhard` skills there. Run `agr candidates`
   → `howhard` → `agr plan` for the self-contained Project Charter, honoring
   `price_request` and `needs_review` per those skills. If routing or quota is
   unavailable or trust approval is required, show the owner the error and stop.
   Never run `agr config trust` automatically or bypass the plan.
3. Launch the resolved plan **in the background** in that repository.
   Save the route, handle and project row’s `org_nodes` ID as `<project_node_id>`.
   - For `execution_mode == "native"`, call `spawn_agent`, `Agent`, `swarm` or
     `invoke_subagent` with the plan's exact `invocation.parameters`.
     Native tools accept no shell `env` map, so this launch sets no `PORTULA_*`
     variables on the native session. Before planning, put `Role: project-coordinator`,
     `Project scope: <repo-dir>` and `Parent baton node: baton:<baton-name>` in
     the brief. As portfolio coordinator, record the project node yourself.
     - Codex hooks share the parent's `session_id`. Register the child explicitly
       with `portula org register --role project-coordinator --id project:<project> --parent "baton:${PORTULA_BATON_NAME:-portfolio}" --host codex --label "<project>: <goal>"`.
     - On Claude Code and Antigravity, `portula hook session-start` registers the
       tracked subagent under the parent baton in `org_nodes`. Refine it with
       `portula org update <node_id> --role project-coordinator --label "<project>: <goal>"`.
       If no separate subagent hook fired, use `portula org register` instead.
   - For `execution_mode == "cli"`, export `PORTULA_ROLE=project-coordinator`,
     `PORTULA_PARENT_NODE="baton:${PORTULA_BATON_NAME:-portfolio}"` and
     `PORTULA_LABEL="<project>: <goal>"` in the same background command that runs
     `agr exec`. The child CLI's `portula hook session-start` receives them and
     registers `<project_node_id>` (`<host>:<session_id>`) under `baton:<name>`
     automatically. On Codex's shared server, also
     export `PORTULA_PARENT_SESSION_ID` there and include
     `codex queue --thread "$PORTULA_PARENT_SESSION_ID" --message "<project>: <question or completion>" --resume`
     in the brief before planning (see the [wakeup recipe](references/project-charter-and-relay.md)).
   - Only if the owner explicitly requests a dedicated tmux pane with independent
     cross-host handoffs, use a child baton instead of background delegation
     via `(cd <repo-dir> && portula coord --name <project> --parent "${PORTULA_BATON_NAME:-portfolio}" --no-attach)`.
4. **End your turn immediately** after confirming the launch in 1–3 lines so the
   owner's chat prompt stays free for other projects and questions. Do not block
   the turn polling a running project.

## 3. Self-contained child brief

Because a background `project-coordinator` starts without the portfolio chat's
history, make every launch brief self-contained:

- **Assigned project scope:** confine all edits, worktrees, issues, and PRs
  strictly to `<project>`; never mutate sibling repositories directly.
- **Autonomous execution:** drive `<project>` toward the charter's **Done when**
  criteria autonomously—breaking down tickets/epics, running checks, reviewing,
  and landing according to `<project>`'s contributor rules (automatically using
  the installed `agroute` and `howhard` skills for worker routing and
  optional `agrein` workflow skills when available).
- **Worker registration in both modes:** before dispatching workers, confirm
  `<project_node_id>` from the brief or resolve it with `portula org --json`
  (for example `project:<project>`, `agy:<conv_id>` or `claude:agent:<agent_id>`).
  If the project row is missing or ambiguous, resolve it with the portfolio
  coordinator before launching workers. Never reuse the project coordinator's
  role or its baton parent for a worker.
  - For CLI workers, export `PORTULA_ROLE="<sub-worker-role>"` (choose
    `epic-coordinator`, `leaf-worker` or `reviewer`), `PORTULA_PARENT_NODE="<project_node_id>"`
    and `PORTULA_LABEL="<sub-worker-task>"` in the command wrapping `agr exec`.
  - Native workers (`Agent`, `swarm`, `invoke_subagent`, `spawn_agent`) inherit
    the parent process environment. The tools accept no per-call `env` map.
    On Claude Code and Antigravity, when the hook identifies the live delegated
    CLI parent, it ignores that parent's inherited role, parent node and label
    and attaches the worker under `<project_node_id>`. Refine the row with
    `portula org update <worker_node_id> --role <sub-worker-role> --label "<sub-worker-task>"`.
    Repeat hooks with only inherited values preserve these edits and any
    explicit reparenting. If the host omits parent identity, verify the row
    with `portula org --json` and correct its parent or register it if missing.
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
  - Codex native workers share the parent's `session_id`. Explicitly run
    `portula org register --role <sub-worker-role> --id <worker_id> --parent "<project_node_id>" --host codex --label "<sub-worker-task>"`.
    This keeps workers in scope for `portula org done <project_node_id> --recursive`.
- **Strict wakeup triggers:** emit no periodic progress chatter; wake or return
  to `portfolio-coordinator` **only** on:
  1. an unsettled product or policy decision not covered by the charter;
  2. an operation requiring explicit per-operation live owner approval;
  3. a cross-project bug or dependency outside `<project>`'s scope;
  4. an unrecoverable external blocker (missing credentials, service outage); or
  5. charter completion (with landed PR/commit summary and any residual notes).

## 4. Bubble-up Q&A relay, cross-project routing, and org-chart hygiene

- **No status spam:** never post recurring status banners while projects run.
- **Owner question & approval relay:**
  1. When a `project-coordinator` wakes you with a question or live-approval
     gate, mark its org node `waiting`:
     `portula org update <node_id> --status waiting --label "<project>: awaiting owner input on <topic>"`
  2. Ask the owner concisely in chat, stating the project, context, and options
     (batching questions cleanly by project when more than one project is
     waiting).
  3. Once the owner answers, flip the node back to `active`:
     `portula org update <node_id> --status active --label "<project>: <goal>"`
     and forward/resume the `project-coordinator` in the background (`agr send`
     or a native subagent message), ending your turn immediately.
- **Cross-project bugs & dependencies:** when `<project-A>` surfaces a bug or
  prerequisite in `<project-B>`, record the dependency edge (`<project-A>`
  waiting on `<project-B>`), route the work into `<project-B>`'s existing
  `project-coordinator` (or launch a single `project-coordinator` for
  `<project-B>` after clarifying only if scope/priority is unsettled), and
  resume `<project-A>` once `<project-B>` lands the fix.
- **On completion or stop**, return to `<repo-dir>` and record the truthful
  route outcome and measured usage with `howhard` and `agr close` per both
  skills alongside org cleanup. Never count an interruption as a success.
- **Completion & on-demand inspection:** when a project finishes its charter,
  close its subtree with `portula org done <node_id> --recursive` and report the
  outcome concisely. Answer *"what's running?"* or org-chart requests on demand
  with `portula org --format mobile` (fenced as `text` for narrow phone screens
  such as Claude Mobile), `markdown`, or `mermaid` (plus `--all` when history is
  requested), or point terminal users to `Ctrl+] o` / `portula tui`.

## 5. Stop vs. pause a project from chat

- **"Stop working on `<project>`" (hard stop):**
  1. Immediately interrupt and stop `<project>`'s background
     `project-coordinator` and any in-flight workers, closing any open worker
     route or background job.
  2. Record partial progress (branch, worktree, unmerged state) on interrupted
     tracker tickets and clear tracker assignees so no ticket stays claimed by a
     stopped worker.
  3. Close `<project>`'s non-baton org-chart subtree atomically:
     `portula org done <node_id> --recursive --label "<project>: stopped by owner"`
     (where `<node_id>` is `<project>`'s non-baton `project-coordinator` node).
- **"Pause `<project>`" (graceful park):**
  1. Stop starting new items in `<project>`; let an already-running safe landing
     gate finish or detach external CI/gate jobs cleanly.
  2. Record resumable state on the owning ticket(s) and in the portfolio
     registry (`paused`, with branch/PR/next-step pointers).
  3. Close `<project>`'s non-baton org-chart subtree via:
     `portula org done <node_id> --recursive --label "<project>: paused (resumable)"`
     so *"resume `<project>`"* restarts cleanly without re-interviewing the
     owner.
- **If `<project>` holds its own dedicated child baton (`baton:<baton>`):**
  never run `portula handoff --name <baton> --release` or
  `portula org done baton:<baton>` from `portfolio`'s managed session—both fail
  closed because each coordinator may only hand off or release its own baton.
  Have `<baton>`'s own coordinator run `portula handoff --release` and exit (or
  ask the owner to run `portula handoff --name <baton> --release` in a plain
  terminal), and close any remaining non-baton delegated org subtrees beneath
  `baton:<baton>` via `portula org done <child_node_id> --recursive`.

## 6. Handoff continuity

Keep a compact resumable **portfolio registry** (active and paused projects,
locked charters, root `org_nodes` IDs, session/route handles, cross-project
dependency edges, and pending owner questions) in private session/state scratch
notes—reconciled against `portula org --json`, `portula status --json`, and live
trackers—and carry it across cross-host baton transfers following
[coordinator-handoff](../coordinator-handoff/SKILL.md).

See [project charter, child brief, and relay patterns](references/project-charter-and-relay.md)
for copy-ready templates, background launch commands, and worked multi-project
examples.
