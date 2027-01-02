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
Parent portfolio node: <portfolio_node_id> (baton:<baton-name> for a managed portfolio)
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

### Work-tree ownership invariant
- A work unit is a ticket or an epic. Preserve tracker ancestry; runtime ownership is
  separate. Under an active portfolio, exactly one project-coordinator is required for
  each project, and the portfolio dispatches only to it.
- At each parent, count active immediate children only. One epic child is carried directly
  by the parent coordinator. With two or more active children including epics, give each
  epic exactly one coordinator registered under the nearest coordinator above it, and
  dispatch ticket children directly from their parent coordinator. All-ticket children
  are dispatched directly. A standalone project ticket never gets an epic-coordinator.
- Re-evaluate only the affected parent when independent work arrives. An amendment inside
  an epic stays with its owner and is not a new work unit. A sole remaining epic is
  short-circuited to its parent coordinator without changing tracker ancestry.
- Re-parent in-flight workers and reviewers by their existing identities. Never re-launch,
  duplicate dispatch, or restart them. Replayed events, waits and resumes recompute one
  owner per scope from tracker ancestry plus live org rows.
- If quota blocks a move, put the pending transfer on the affected org row and do not
  dispatch a second worker. If routing is unavailable or quota is exhausted, show the
  owner the error and stop; never override quota, bypass the plan, or run `agr config trust`.
- A distinct project, including a different goal in one repository, goes through the
  portfolio to its own project-coordinator. A standalone session without a portfolio keeps
  direct leaf routing. Use a transport relay only when its coordinator explicitly asks
  for one and the host forbids nested delegation.
- Counts: A alone = 0 epic-coordinators; A plus standalone B = 1 for A and 0 for B; a
  second real epic = 2, one per epic; standalone tickets only = 0.
- Read the [coordinator work-tree report](../../../docs/coordinator-work-tree.md) for
  worked diagrams, nested transitions and counterexamples.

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
- Resolve the owner for each work unit from the immediate-child rule. Use the
  project-coordinator for project-level tickets and a sole epic it carries; use an
  epic-coordinator for tickets beneath an epic that has its own coordinator. Register a
  new epic-coordinator under the nearest coordinator above that epic. Register a reviewer
  under the worker it reviews. Never pass a portfolio baton as a worker or reviewer parent.
- Rows attached under the resolved `<owner_node_id>` inherit that parent's project;
  children inherit in turn. Omit redundant `PORTULA_PROJECT` / `--project` unless
  overriding membership. Reparenting an unassigned worker also inherits the new parent's
  project. Existing assignments persist; changing your project's tag does not retag
  existing descendants.
- For each CLI worker, export `PORTULA_ROLE="<sub-worker-role>"`,
  `PORTULA_PARENT_NODE="<owner_node_id>"` and `PORTULA_LABEL="<sub-worker-task>"` in the
  resolved `agr exec` launch using the shared `detach` function below.
  Set `child_role`, `owner_node`, `child_label`, `task`, `checkpoint` and a distinct
  private run directory per delegated worker before calling it.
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
  `<owner_node_id>` with the parent's stored project.
  Run `portula org update <worker_node_id> --role <sub-worker-role> --label "<sub-worker-task>"`.
  Repeat hooks with only inherited values preserve the role, label, project and any updated parent.
  If the host omits parent identity, inspect `portula org --json` and repair the parent with
  `--parent "<owner_node_id>"` or register a missing row.
- For a native Claude Code project (`claude:<portfolio_sid>:<proj_agent_id>`),
  worker hooks report the root `session_id` and the worker's `agent_id` without
  a `parent_agent_id`. When the hook can identify only the portfolio, it leaves a new worker
  unregistered. If Claude allows only one subagent level, return the worker brief to its owning coordinator for
  routed dispatch when that coordinator can launch it. Do not add a transport relay unless
  the coordinator explicitly asks for one and the host forbids nested delegation. Whoever
  launches the worker must set its owner to `<owner_node_id>`: run
  `portula org update <worker_node_id> --parent "<owner_node_id>" --role <sub-worker-role> --label "<sub-worker-task>"`
  for an existing row, or `portula org register --parent "<owner_node_id>" --host claude --session-id "<portfolio_sid>" --agent-id "<worker_agent_id>" --role <sub-worker-role> --label "<sub-worker-task>"`
  if the row is missing.
  Verify the worker's parent in `portula org --json` before relying on
  `portula org done <project_node_id> --recursive`. Repeat hooks with only the
  root session and no explicit override preserve this assignment.
- Native Antigravity projects expose `parentConversationId` on worker hooks,
  so workers attach automatically under the live `agy:<proj_conv_id>` row.
- Codex native hooks share the parent's session ID. Register each worker explicitly with
  `portula org register --role <sub-worker-role> --id <worker_id> --parent "<owner_node_id>" --host codex --label "<sub-worker-task>"`.
  This lets `portula org done <project_node_id> --recursive` close the entire project subtree.
- Leave `--outcome` out when you close a worker's row: it says how the whole project ended, and
  the portfolio coordinator records it on the project row.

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

### If you run as a detached CLI process
Nobody reads your replies as they arrive, and what runs inside your process ends with it.
These rules override "End the turn after dispatch".
- On a wake trigger above, record it where any host can read it before you end your turn:
  `portula org update <project_node_id> --status waiting --label "<project>: awaiting owner input on <topic>"`
  (not on completion) and a comment on the owning ticket with the question or summary.
- A one-shot session ends with its turn, and its native workers end with it: end your turn only
  when your workers have finished or their resumable state is on their tickets.
- In comments and messages, write literal URLs, `owner/repo#N` refs and raw paths, never
  `[label](target)` links or `file://` URIs. Keep state on tickets and in the portula store.
```

## 3. Non-blocking background launch & wakeup recipes

Start in a participating project Git checkout with `cd <launch-repo-dir>`, even
when the portfolio launched from a non-Git parent folder. For a project spanning
several repositories, choose the one carrying the primary change; the
coordinator's workers are still routed in the repository each one edits. Prepare
the self-contained brief above before planning.

Invoke the installed `agroute` and `howhard` skills in that checkout. Follow
`agr candidates` → `howhard` → `agr plan`, respecting `price_request` and
`needs_review` as instructed by the skills. Report unavailable routing, exhausted
quota or a trust prompt directly to the owner and stop. Never approve trust
automatically with `agr config trust`, and with agroute installed never launch an
unrouted child.

For either kind of launch below, save the route, handle, `<launch-repo-dir>` and
project row’s `org_nodes` ID as `<project_node_id>`; run `agr send` and
`agr close` for that route from that repository. Include the ID in the brief if
known.
Otherwise the child can find it with `portula org --json`. Use the recorded ID
(for example `project:<project>`, `agy:<conv_id>` or `claude:<portfolio_sid>:<project_agent_id>`).

### Choose the resolved plan invocation

| Resolved plan | Portfolio launch |
| --- | --- |
| CLI plan | Use exact `invocation.argv`; in a managed session, pass it to the detached template. |
| Native plan with `fallback.argv` | Use only the exact plan-provided `fallback.argv` for a CLI launch. |
| Native plan without a CLI fallback | Call the native tool with exact `invocation.parameters`. |
| No resolved plan, refused plan, quota exhaustion, or trust approval required | Stop and show the owner the error. |

A host's headless CLI is not a route by itself. A CLI route exists only when the
resolved plan supplies `invocation.argv` or `fallback.argv`. When the plan selects a
native tool without a CLI fallback, the exact native parameters are the launch.
Never synthesize a host command to replace a missing plan value.

**Lifetime caveat of a resolved native plan:** a native subagent runs inside the
launching TUI's process. It stops when that TUI exits, including the exit and
relaunch of a handoff, so keep its resumable state on the ticket. A detached CLI
process has its own session and process group, so it keeps running.

### Detached launch template

Use this helper for every routed detached CLI assignment. Pass the stable charter
or ticket as `task` and the latest handoff, retained job IDs and owner gates as
`checkpoint`. For delegated workers set `child_role`, `owner_node` and
`child_label` to the planned role, actual coordinator ID and ticket label.
Use a new private run folder per assignment. The launcher enrolls immediately
after session registration. Treat an enrollment failure as an existing launch
requiring reconciliation, never authorization to launch another.


`$dir` is the project's **run folder**: private, outside every repository and
outside any host's session scratch, for example
`${XDG_STATE_HOME:-$HOME/.local/state}/portula-coordinator/<project>`. Shell
functions do not survive between tool calls, so set `project`, `goal` and `dir`,
paste the block and call it with the exact CLI argv from the resolved plan, all as
a single command run from `<launch-repo-dir>`. `detach` locks the run folder while
it works and refuses while the PID recorded there is alive, so one run folder never
has two coordinators, even from two calls at once.

```sh detached-launch
# Run "$@" as the project's own coordinator: with its registration variables, and
# without the identity this pane exported, which belongs to the portfolio baton.
as_project() {
  env -u PORTULA_COORD_MANAGED -u PORTULA_BATON_NAME -u PORTULA_BATON_ROLE \
      -u PORTULA_BATON_GENERATION -u PORTULA_HOST -u PORTULA_SESSION_ID \
      -u PORTULA_PROJECT_LAUNCH_ID \
      -u CLAUDE_SESSION_ID -u CODEX_THREAD_ID \
      -u AGY_CONVERSATION_ID -u ANTIGRAVITY_CONVERSATION_ID \
      PORTULA_ROLE="${child_role:-project-coordinator}" \
      PORTULA_PARENT_NODE="${owner_node:-baton:${PORTULA_BATON_NAME:-portfolio}}" \
      PORTULA_PROJECT="$project" PORTULA_LABEL="${child_label:-$project: $goal}" \
      "$@"
}

# An unreaped exit still accepts signal zero. Verify the process state before waiting.
detached_alive() {
  pid=$(cat "$dir/pid" 2>/dev/null) || return 1
  kill -0 "$pid" 2>/dev/null || return 1
  state=$(ps -o stat= -p "$pid" 2>/dev/null) || return 0
  case "$state" in Z*|X*) return 1;; *) return 0;; esac
}

# Start "$@" detached: a session and process group of its own, not a child of this
# shell, no terminal, output in $dir/launch.log, its PID (also its group ID) in $dir/pid.
detach() (
  for tool in "$1" setsid flock; do
    command -v "$tool" >/dev/null || { echo "detach: no $tool on PATH" >&2; exit 1; }
  done
  route=
  if [ "${1##*/}" = agr ]; then
    [ -n "${registry:-}" ] && [ -r "$registry" ] || {
      echo "detach: supply the private portfolio registry and current owner status" >&2
      exit 2
    }
    for arg in "$@"; do case "$arg" in route-*) route=$arg;; esac; done
    [ -n "$route" ] && [ -n "${task:-}" ] && [ -n "${checkpoint:-}" ] || {
      echo "detach: give the resolved route, task and checkpoint before launch" >&2
      exit 2
    }
  fi
  # Only the owner may enter the run folder; the coordinator keeps your umask.
  mkdir -p "$dir" && chmod 700 "$dir" || exit 1
  # One launch at a time from this folder, so that check and start cannot interleave.
  exec 9>"$dir/lock"
  flock -n 9 || { echo "detach: another launch is using $dir" >&2; exit 1; }
  if detached_alive; then
    echo "detach: a coordinator already runs from $dir; reply to it or stop it" >&2
    exit 1
  fi
  rm -f "$dir/pid" || exit 1
  # 9>&- keeps the lock with this launch: the coordinator does not inherit it.
  as_project setsid -f sh -c '
    read -r PORTULA_PROJECT_LAUNCH_ID </proc/sys/kernel/random/uuid &&
    export PORTULA_PROJECT_LAUNCH_ID &&
    echo "$$" >"$1" && shift && exec "$@"
  ' sh "$dir/pid" "$@" \
    </dev/null >>"$dir/launch.log" 2>&1 9>&-
  for _ in $(seq 50); do
    if [ -s "$dir/pid" ]; then
      [ -n "$route" ] || exit 0
      portula recover track --pid "$(cat "$dir/pid")" --task "$task" --route "$route" \
        --checkpoint "$checkpoint" --pending-question "${pending_question:-}" \
        --registry "$registry" --watch 9>&- || {
        echo "detach: inspect the existing launch and route; do not launch a duplicate" >&2
        exit 1
      }
      exit 0
    fi
    sleep 0.1
  done
  echo "detach: nothing started; see $dir/launch.log" >&2
  exit 1
)

# Add the org row when the child's session-start hook did not. $1 is the child's host.
register_detached() {
  as_project portula org register --role project-coordinator --id "project:$project" \
    --host "$1" --pid "$(cat "$dir/pid")" --label "$project: $goal"
}

# Return when the coordinator exits. Run as the host's background task to be woken.
# With no PID to watch it fails, so that a missing setting is not read as an exit.
watch_detached() {
  [ -s "${dir:?set dir to the run folder}/pid" ] || { echo "watch_detached: no PID in $dir/pid" >&2; return 2; }
  while detached_alive; do sleep 30; done
}

# Stop the coordinator and everything still in its process group. A process that
# started after $dir/pid was written only has the same number, so it is left alone.
stop_detached() {
  pid=$(cat "${dir:?set dir to the run folder}/pid") || return
  if [ -e "/proc/$pid" ]; then
    age=$(ps -o etimes= -p "$pid" | tr -d ' ')
    written=$(($(date +%s) - $(stat -c %Y "$dir/pid")))
    [ -n "$age" ] && [ "$((written - age))" -le 5 ] ||
      { echo "stop_detached: PID $pid may be another process now; check it with ps" >&2; return 1; }
  fi
  kill -s TERM -- "-$pid"
}
```

| Resolved plan field | Pass to the detached template |
| --- | --- |
| CLI plan | Exact `invocation.argv` |
| Native plan with a CLI fallback | Exact `fallback.argv` |

With agroute, plan with `--prompt-file "$dir/brief.md"`: `agr exec` with no `--`
runs the route's stored worker command, brief included. Keep any `--config`,
`--state-dir` or `--no-user-config` flags of the planned argv. A headless session
cannot answer a permission prompt: rely on the permissions the owner configured
and never add permission-bypass flags yourself.

### After the launch

1. **It started:** `ps -o pid=,pgid=,sid=,args= -p "$(cat "$dir/pid")"` prints one
   number three times. If it is gone, read `$dir/launch.log` and `$dir/worker.err`.
   A host that sandboxes commands passes the sandbox to the child (no network, or a
   private PID namespace that ends with the command): ask the owner to approve a
   permitted launch or return to plan resolution. Use native parameters only when
   the resolved plan supplies them.
2. **It registered:** `portula org --json` shows a `project-coordinator` row for
   `<project>` under `baton:<name>`, which its `session-start` hook adds from the four
   registration variables. With no hook (plugin not installed or not trusted), call
   `register_detached <host>`.
   **The first session counts:** the first conversation that arrives with these values is the
   coordinator, and only later ones are kept out. If the row names a helper session instead,
   close it and register the coordinator's own session (ID from `$dir/launch.log`):
   `portula org done <host>:<helper> && portula org register --role project-coordinator --id <host>:<session> --host <host> --session-id <session> --parent "baton:<name>" --project "<project>" --label "<project>: <goal>"`.
3. **Record and watch:** follow the procedure below before ending the turn.

### Record and recover

For routed recovery the private JSON portfolio registry below is mandatory.
Before launch, reserve the project with `status: active`, `org_node_id: null` and
an `agr-route` handle containing the full planned route ID. Record the real
`org_node_id` after the launch receipt. For a delegated ticket keep that project
ID. **Every task**, including the project's own charter task, must have a row
in `tasks` keyed by its stable task ID. Supply `pending_question: null` explicitly
on that row only after checking its owner thread. A missing row or field is a hold.
Ensure the charter explicitly records `pending_question: null` only after
checking the owner thread and ticket. Missing, blank, uncertain or obsolete
authority never clears a wait. Preserve any open question before ending a turn. Set `registry` to its absolute
path and `pending_question` from the current charter or task before every launch.
Write changes atomically. Record owner questions with `--pending-question` on the
same live binding **before** a wait. A checkpoint refresh cannot clear a hold.
After a real ruling update the registry and checkpoint, clear the org wait and
pass `--answered` on that same live binding.

Before launch use `task=<stable-ticket-or-charter>` and
`checkpoint="<worktree, head, retained checks and decisions>"`. For delegated CLI
workers also set `owner_node`, `child_role`, `child_label` and a private `dir`
per assignment. Invoke `detach` with the exact resolved argv. It records and arms
automatically, including delegated CLI children. Check the receipt and never
repeat a launch when registration is uncertain.

Apply this at **every** coordinator level to detached `agr exec` projects,
epics, workers and reviews. In the recorded launch checkout, while the process
runs, verify the tracker claim, current project, exact org session, route and PID.
Use the stable tracker task ID (project charter ID for a coordinator). Save the
run folder, checkout, contact and handle in the registry. From the launch shell:

```sh
portula recover track "$node_id" --task "$task" --route "$route_id" \
  --pid "$(cat "$dir/pid")" --checkpoint "$checkpoint" --registry "$registry" --watch
```

Enroll only routes approved for automatic continuation. For a new cost,
unsettled permission or owner question keep the assignment waiting.
The template runs this step itself with the real launch PID. Update the
checkpoint when ownership, worktree, branch/head, PR, reviewer, check or landing
IDs change. Include all inherited waits and approval boundaries. Run
`portula recover stop "$node_id"` **before** deliberate termination, transfer or
retirement. Mark waiting, parked or terminal rows before exit. A pending gate
keeps its job ID; a coordinator may need to continue monitoring it.

Run `portula recover arm`, `portula recover scan` and `portula recover status` on
entry and every handoff, even when the org says active. Schedule
`portula recover wait` in the host's background immediately and after each report.
Treat a blocked event as a one-time handback to the nearest living coordinator.
Automatically **act** on unavailable exact sessions through the normal successor
procedure below without waiting for the owner. Uncertain receipts require proof
before any transfer. The detached watcher handles exit without the chat. If startup finds a missing
watcher it scans immediately. Use one foreground wake-up per portfolio. Report a
block once with its reason and safe next trigger.

On a handback, first compare the task, parent chain, route, exact session and
process with the latest checkpoint, ticket comments, worktree, retained reviews,
check and landing requests. Preserve the current assignee and work already in
flight. Verify any resumed PID and session before refreshing the run folder's PID
and updating the run folder. A verified resume is already armed. Never replay the launch or submit a second gate.

If the exact route cannot continue, hand the same scope to the nearest living
coordinator automatically. The project coordinator owns leaves. The portfolio
only replaces a project coordinator. Confirm the old owner is gone and delivery
is settled, then use the normal fresh eligible plan from the same checkout and
project with the saved brief and checkpoint. Retire the previous binding before
tracking its successor. Transfer existing descendants without restarting them.
If exhausted, denied, awaiting payment or trust, or evidence conflicts, hold for
the named change. Never invent launch arguments, waive approval or retry on a
timer. Native handles and registrations without a verified route need their
owner's host-specific liveness and routing checks.

### Wake-ups, replies and liveness

- Use the legacy `watch_detached` for an untracked launch only. For a tracked
  one, confirm identity through `portula recover status` and `agr show`; an active
  org row, old PID or silent log alone cannot authorize a second owner.
- On a wake-up, read its org row (`waiting` means a question), the owning ticket's
  latest comment and the end of its output.
- Reply through the recorded route with `as_project agr send <route_id> "<ruling>"`.
  It reaches the running worker or resumes a finished one. When the result says
  `"mode": "resumed"`, write its `exec_pid` to `$dir/pid` and watch again. If the
  recorded route is unavailable, stop and show the owner the error; do not construct
  a direct host CLI resume command.

### Codex shared server

On a Codex that has no `--no-daemon`, the portfolio can also be woken by its thread.
Resolve the thread from `CODEX_THREAD_ID`, `PORTULA_SESSION_ID` or
`portula status --json`, export `PORTULA_PARENT_SESSION_ID="<portfolio_thread_id>"`
in the launch command, and put this wakeup on questions or completion in the brief.
The child runs it only while `portula status --json` still shows that session ID on
the baton: after a handoff the old thread must not be woken.

```sh
codex queue --thread "$PORTULA_PARENT_SESSION_ID" --message "<project>: <question or completion>" --resume
```

### Native subagent fallback

Call Codex `spawn_agent`, Claude Code `Agent` or Antigravity `swarm` /
`invoke_subagent` only when the resolved plan selects a native tool, and pass its exact
`invocation.parameters`. Native tools accept no
shell `env` map, so the launch sets no `PORTULA_*` variables on the native session.
The brief carries the role, project scope, repositories and actual parent portfolio node ID. The
portfolio coordinator records the project row with `project=<project>` in its
first-class `project` column and uses native messages for replies.

- On Codex, hooks share the parent's `session_id`. The portfolio coordinator runs
  `portula org register --role project-coordinator --id project:<project> --parent "<portfolio_node_id>" --host codex --project "<project>" --label "<project>: <goal>"`.

On Claude Code and Antigravity an ordinary native hook can identify the host session
but cannot infer the project charter from the payload. If it would create a leaf
directly under the live portfolio, it returns `{}` and writes no row. For the
project you just launched, run `org register` with its actual host identity.
This creates the missing project row or reconciles the same ID if the hook recorded it.

For example, a Claude portfolio with session ID `root` launches project agent
`proj-a` for billing. Substitute the actual portfolio node ID, root session ID,
returned agent ID, project and label in these commands.

```sh native-claude-project
portula org register --parent baton:portfolio --host claude --session-id root --agent-id proj-a --role project-coordinator --project billing --label "billing: ship billing" --json
portula org --project billing --json
```

For Antigravity, use the child's own conversation ID (`proj-a` in this example).

```sh native-agy-project
portula org register --parent baton:portfolio --host agy --session-id proj-a --role project-coordinator --project billing --label "billing: ship billing" --json
portula org --project billing --json
```

Before any ticket dispatch, the portfolio and its project coordinator must confirm
the active project row in the org view. Check the node ID (`claude:root:proj-a` or
`agy:proj-a` here), host identity fields, parent portfolio ID, role and project slug.
Supply that verified node ID in the child brief or a follow-up native message.
If the launch handle or the row cannot be matched, pause dispatch and resolve the identity.

### Dedicated child baton (opt-in only)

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

1. **Record the question durably:** the project coordinator puts the complete
   question and its choices on the owning ticket, then marks its project row
   `waiting`. A direct message to the portfolio is only an extra wake-up; it
   does not replace either record. This preserves the question if a host holds
   or expires the message, the portfolio chat is away, or a handoff occurs.
   The portfolio checks project rows for `waiting` regularly while projects
   run, including when it has received no direct message.
2. **Child pauses on a question:**
   ```sh
   portula org update <node_id> \
     --status waiting \
     --label "<project>: awaiting owner ruling on <topic>"
   ```
3. **Batch concisely in chat:** if both `usage-billing` and `retry-headers` have
   pending questions, present one grouped turn:
   - **`usage-billing`** — *Prorate mid-cycle plan upgrades immediately or on the
     next invoice? (Recommended: next invoice, matching existing downgrade behavior.)*
   - **`retry-headers`** — *Ready to tag `v1.4.2` after PR #88 landed; approve release tag?*
4. **Resume immediately after owner reply:** record the ruling on the ticket,
   update the row to `active`, and relay the ruling to the project coordinator.
   ```sh
   portula org update <node_id> \
     --status active \
     --label "<project>: <goal>"
   ```
   Forward each ruling to its `project-coordinator` in the background and end
   the turn. Never change a host's message-delivery or approval settings unless
   the owner explicitly asks; delivery of a message is not the owner's approval.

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
route from the repository that planned it. Close its non-baton subtree with
`portula org done <node_id> --recursive --outcome completed` (or `stopped`).

### Record how the project ended (`--outcome`)

`done` is the status of every closed session, so each closing step also records the outcome.
`portula tui` lists a project as completed only from this record; the label is for people.

| Closing step | Command |
| --- | --- |
| The charter is met | `portula org done <node_id> --recursive --outcome completed --label "<project>: <result>"` |
| The owner stops it | `portula org done <node_id> --recursive --outcome stopped --label "<project>: stopped by owner"` |
| The owner pauses it | `portula org done <node_id> --recursive --outcome paused --label "<project>: paused (resumable)"` |
| Another session takes it over | `portula org done <old_node_id> --outcome handed-over` (no `--recursive` while its workers go on) |
| An earlier or leftover session is still open | `portula org done <old_node_id> --recursive --outcome handed-over` |
| It failed | `portula org done <node_id> --recursive --failed` (takes no `--outcome`) |
| A dedicated child baton was released | `portula org update baton:<baton> --project "<project>" --outcome <outcome>` |

- Record it on the `project-coordinator` row; `--recursive` gives descendants none, and one on a
  worker decides nothing.
- A row that starts again loses its outcome: record a new one when it ends, and before that,
  start no helper `project-coordinator` for a completed project.
- Close earlier and leftover sessions first and record `completed` last. One that ends after the
  completion without an outcome makes the project "restarted"; `handed-over` on it, also
  afterwards, keeps the project completed.
- To add what is missing on a row that has already finished, use
  `portula org update <node_id> --project "<project>" --outcome <outcome>`, which keeps its
  finish time. Of several sessions, the one that finished last takes the project's outcome, and
  the earlier ones `handed-over`.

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
#    Detached: first check that the PID is still that command, with
#    `ps -o args= -p "$(cat "$dir/pid")"`. Then `agr interrupt <route_id>` ends its turn and
#    the template's `stop_detached` ends its process group (it also leaves alone a process
#    that only took over the number). Stop separately any worker in a session of its own.
# 2. Post partial state on this project's interrupted tickets and clear their assignees.
# 3. Finish the entire active/waiting org subtree in one transaction:
portula org done <node_id> --recursive --outcome stopped --label "usage-billing: stopped by owner"

# Graceful pause ("Pause usage-billing"):
# 1. Stop starting new items; let a running safe landing gate finish or detach external CI.
#    Detached: `as_project agr send <route_id> "Pause: finish the step in flight, record
#    resumable state, end your turn."`, then wait for its watcher. Without agroute a
#    running coordinator cannot be messaged: let it finish its step, or stop it.
# 2. Save resumable ticket comments + portfolio registry pointer; retain charter ownership.
# 3. Finish the active/waiting org subtree while keeping the paused charter resumable:
portula org done <node_id> --recursive --outcome paused --label "usage-billing: paused (resumable)"
```

`--recursive` marks `<node_id>` and every `active` or `waiting` non-`baton`
descendant `done` (applying `--label` and `--outcome` only to `<node_id>` itself, preserving
already-terminal descendants and their timestamps/labels, and leaving any
separate `source = 'baton'` child baton and its subtree untouched).

If a project was started as a dedicated child baton (`baton:<baton>`), never run
`portula handoff --name <baton> --release` or `portula org done baton:<baton>`
from `portfolio`'s managed session (both fail closed because each coordinator
may only hand off or release its own baton). Have `<baton>`'s own coordinator
run `portula handoff --release` (its managed pane then closes by itself)—or ask the owner to run
`portula handoff --name <baton> --release` in a plain terminal—and close any
remaining non-baton delegated org subtrees beneath `baton:<baton>` via
`portula org done <child_node_id> --recursive`.

## 5. Resumable portfolio registry across `portula handoff`

Maintain a compact JSON or Markdown registry in a private file outside every
repository and outside any host's session scratch, such as
`${XDG_STATE_HOME:-$HOME/.local/state}/portula-coordinator/portfolio.json`, so that a
successor on another provider can read it. Reconcile it against `portula org --json`:

```json
{
  "baton": "portfolio",
  "projects": {
    "usage-billing": {
      "scope": "Usage-based invoice line items: metering aggregation and invoice webhook",
      "repo_dirs": ["<workspace>/billing-api"],
      "launch_repo_dir": "<workspace>/billing-api",
      "tickets": ["example-org/billing-api#12", "example-org/billing-api#13"],
      "status": "waiting_owner",
      "org_node_id": "claude:proj-billing-01",
      "handle": {"kind": "agr-route", "id": "route-0123456789ab"},
      "run_dir": "<home>/.local/state/portula-coordinator/usage-billing",
      "charter": {
        "goal": "Ship usage-based invoice line items",
        "done_when": "Metering aggregator + webhook PRs landed with green gate",
        "approval_gates": ["production migration", "release tag"]
      },
      "depends_on": ["retry-headers"],
      "pending_question": "Prorate mid-cycle plan upgrades immediately or on next invoice?",
      "tasks": {"usage-billing": {"pending_question": "When should upgrades take effect?"}}
    },
    "retry-headers": {
      "scope": "429 retry handling: Retry-After and idempotency headers",
      "repo_dirs": ["<workspace>/sdk"],
      "launch_repo_dir": "<workspace>/sdk",
      "tickets": ["example-org/sdk#21"],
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
      "tickets": ["example-org/sdk#24", "example-org/billing-api#15"],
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
open), follow [coordinator-handoff](../../coordinator-handoff/SKILL.md). Detached
coordinators keep running through it. Keep all state on the owning tickets and in the
portula store, never only in a provider's private board, task list or memory, and write
a short successor prompt with literal URLs, `owner/repo#N` refs and raw paths, never
`[label](target)` links or `file://` URIs:

```text
Take over the portfolio. Registry: <home>/.local/state/portula-coordinator/portfolio.json
Open owner question: example-org/billing-api#13,
https://tracker.example.com/example-org/billing-api/issues/13
Reconcile all detached rows with the record and recover procedure, including exited PIDs.
```
