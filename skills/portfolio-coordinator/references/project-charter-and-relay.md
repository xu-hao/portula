# Project charter, child brief, and relay patterns

This reference pairs with [portfolio-coordinator](../SKILL.md) and
[coordinator-handoff](../../coordinator-handoff/SKILL.md) inside a managed
`portula coord` portfolio session (`PORTULA_COORD_MANAGED=1`,
`PORTULA_ROLE=portfolio-coordinator`).

## 1. Clarify-or-go intake and Project Charter template

Always run a fast read-only check of the target repository (`README.md`,
`AGENTS.md` / `CLAUDE.md`, `git status` / recent commits, open tracker issues
and PRs) plus `portula org --json` before speaking.

| Owner prompt | Intake behavior |
| --- | --- |
| Broad or underspecified (*"let's work on `billing-api` — ship usage billing"*) | Skim `billing-api`, surface what already exists (for example, metering schema vs. missing invoice webhook), ask only the 1–3 unsettled product/policy questions, and confirm the compact charter before launching. |
| Specific and actionable (*"fix the 429 retry header drop in `sdk` and land it"*) | Skim `sdk` to locate the tracker/code context, state the locked charter in 2–4 lines, launch `sdk`'s background `project-coordinator` immediately, and end the turn. |
| Project already active (*"also add `Retry-After` jitter tests to `sdk`"*) | Do **not** spawn a second `project-coordinator`; amend `sdk`'s charter in the portfolio registry and forward the addition to `sdk`'s running `project-coordinator`. |

### Compact Project Charter format

```markdown
**Project Charter — `<project>`** (`<repo-dir>`)
- **Goal:** <one-sentence outcome>
- **Done when:** <concrete acceptance criteria: tests/gate green, PR(s) reviewed and landed, docs/changelog updated>
- **Scope & constraints:** strictly inside `<repo-dir>`; follow repository `AGENTS.md`; <any explicit out-of-scope boundaries>
- **Live-approval gates:** ask owner per operation before any release, package upload, or live/production change
```

## 2. Self-contained `project-coordinator` brief template

Pass a self-contained brief when spawning each project's single background
`project-coordinator`:

```markdown
Role: project-coordinator
Project: <project>
Project scope: <repo-dir> (strictly confine all edits, worktrees, issues, and PRs to this project; never edit sibling repositories)
Parent baton node: baton:<baton-name>
Project node ID: <project_node_id> (if unknown, resolve with `portula org --json` before dispatch)

### Worker registration
- Whether launched natively or by CLI, confirm your project row exists before dispatch.
  If missing or ambiguous, resolve it with the portfolio coordinator first.
- Give each worker its own role (epic-coordinator, leaf-worker or reviewer).
  Never pass your project-coordinator role or the baton parent to a worker.
- For each CLI worker, export `PORTULA_ROLE="<sub-worker-role>"`, `PORTULA_PARENT_NODE="<project_node_id>"`
  and `PORTULA_LABEL="<sub-worker-task>"` in the command wrapping `agr exec`.
- Native workers (`Agent`, `swarm`, `invoke_subagent`, `spawn_agent`) inherit the parent process
  environment. These tools take no per-call `env` map. When the Claude Code or Antigravity
  hook identifies the live delegated CLI parent, it ignores inherited `PORTULA_PARENT_NODE`,
  `PORTULA_ROLE` and `PORTULA_LABEL` and places the worker under `<project_node_id>`.
  Run `portula org update <worker_node_id> --role <sub-worker-role> --label "<sub-worker-task>"`.
  Repeat hooks with only inherited values preserve the role, label and any updated parent.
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
- Constraints: follow `<repo-dir>/AGENTS.md`. Use agroute and howhard for delegation in this repository. The agrein workflow skills are optional.
- Live-approval gates: pause and escalate before any release, package upload, or live/production mutation.

### Operating Contract
1. Drive autonomously from intake through implementation, verification, review, and landing until **Done when** is met.
2. Emit no periodic status noise. Return or wake `portfolio-coordinator` ONLY when:
   - an unsettled product/UX/policy ruling cannot be derived from the charter or repository;
   - an operation requires per-operation live owner approval;
   - a cross-project bug or dependency requires changes in another project outside `<repo-dir>`;
   - an unrecoverable external blocker halts progress; or
   - the Project Charter is complete (summarize landed PRs/commits and any follow-up notes).
```

## 3. Non-blocking background launch & wakeup recipes

Start in the project's Git checkout with `cd <repo-dir>`, even when the
portfolio launched from a non-Git parent folder. Prepare the self-contained
brief above before planning. For a Codex shared-server portfolio, resolve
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

For either background mode, save the route, handle and project row’s
`org_nodes` ID as `<project_node_id>`. Include the ID in the brief if known.
Otherwise the child can find it with `portula org --json`. Use the recorded ID
(for example `project:<project>`, `agy:<conv_id>` or `claude:agent:<agent_id>`).

- **`execution_mode == "native"`** Call Codex `spawn_agent`, Claude Code `Agent`
  or Antigravity `swarm` / `invoke_subagent` with the exact `invocation.parameters`.
  Native tools accept no shell `env` map, so the launch sets no `PORTULA_*`
  variables on the native session. The brief carries the role, project scope
  and parent baton. The portfolio coordinator records the project row and
  uses native messages for replies.
  - On Codex, hooks share the parent's `session_id`. The portfolio coordinator runs
    `portula org register --role project-coordinator --id project:<project> --parent "baton:${PORTULA_BATON_NAME:-portfolio}" --host codex --label "<project>: <goal>"`.
  - On Claude Code and Antigravity, `portula hook session-start` registers the
    tracked subagent under the parent baton in `org_nodes`. The portfolio coordinator
    runs `portula org update <node_id> --role project-coordinator --label "<project>: <goal>"`.
    If no separate hook fired, use `portula org register --role project-coordinator --id project:<project> --parent "baton:${PORTULA_BATON_NAME:-portfolio}" --host <host> --label "<project>: <goal>"`.
- **`execution_mode == "cli"`** Run the planned `agr exec` asynchronously inside
  `<repo-dir>`. In the same background command, export the following variables
  before executing the plan so the child CLI's `portula hook session-start`
  receives them directly and automatically registers `<project_node_id>`
  (`<host>:<session_id>`) under `baton:<name>`.

  ```sh
  export PORTULA_ROLE=project-coordinator
  export PORTULA_PARENT_NODE="baton:${PORTULA_BATON_NAME:-portfolio}"
  export PORTULA_LABEL="<project>: <goal>"
  ```

  Include the shared-server parent session ID above when applicable.
  Relay decisions with `agr send <route_id> "<owner decision>"` in the background.
  For Codex with `--no-daemon`, let background task completion wake the portfolio turn.
- **Dedicated child baton (opt-in only):**
  - Run `(cd <repo-dir> && portula coord --name <project> --parent
    "${PORTULA_BATON_NAME:-portfolio}" --no-attach)` from `<project>`'s
    directory (so `start_dir` records `<repo-dir>`) only when the owner
    explicitly wants a separate child tmux pane with its own independent
    cross-host baton handoffs.

## 4. Bubble-up Q&A, cross-project relay, and pause/stop hygiene

### Owner question & approval lifecycle

1. **Child pauses on a question:**
   ```sh
   portula org update <node_id> \
     --status waiting \
     --label "<project>: awaiting owner ruling on <topic>"
   ```
2. **Batch concisely in chat:** if both `billing-api` and `sdk` have pending
   questions, present one grouped turn:
   - **`billing-api`** — *Prorate mid-cycle plan upgrades immediately or on the
     next invoice? (Recommended: next invoice, matching existing downgrade behavior.)*
   - **`sdk`** — *Ready to tag `v1.4.2` after PR #88 landed; approve release tag?*
3. **Resume immediately after owner reply:**
   ```sh
   portula org update <node_id> \
     --status active \
     --label "<project>: <goal>"
   ```
   Forward each ruling to its `project-coordinator` in the background and end
   the turn.

### Cross-project dependency relay (`billing-api` -> `sdk`)

When `billing-api`'s `project-coordinator` discovers that `sdk` strips an
idempotency header needed by `billing-api`:

1. Keep `billing-api`'s `project-coordinator` strictly inside `billing-api` (mark
   its node `waiting` with `--label "billing-api: waiting on sdk header fix"` if
   blocked, or let it continue unblocked `billing-api` tickets).
2. Check whether `sdk` already has an active `project-coordinator`:
   - **Yes:** send the concrete reproduction and required contract to `sdk`'s
     existing `project-coordinator`.
   - **No:** launch one background `project-coordinator` for `sdk` with a
     focused charter (asking the owner first only if changing `sdk` carries an
     unsettled breaking/policy choice).
3. Record `billing-api -> sdk` in the portfolio registry. When `sdk` lands the
   fix, forward the commit/PR/version to `billing-api`'s `project-coordinator`
   and flip `billing-api` back to `active`.

When a routed project completes or stops, record its actual outcome and
measured usage in `<repo-dir>` using `howhard` and `agr close` per the installed
skills. Close its non-baton subtree with `portula org done <node_id> --recursive`.

### Stop vs. pause subtree cleanup (`portula org done --recursive`)

Closing a project's root `org_nodes` row alone would leave any child
`epic-coordinator`, `leaf-worker`, or `reviewer` rows appearing `active` in
`portula org` and `portula tui`. Always close the whole non-baton subtree
atomically with `--recursive`:

```sh
# Hard stop ("Stop working on billing-api"):
# 1. Interrupt background project-coordinator + in-flight workers and close worker routes.
# 2. Post partial state on interrupted tickets and clear tracker assignees.
# 3. Finish the entire active/waiting org subtree in one transaction:
portula org done <node_id> --recursive --label "billing-api: stopped by owner"

# Graceful pause ("Pause billing-api"):
# 1. Stop starting new items; let a running safe landing gate finish or detach external CI.
# 2. Save resumable ticket comments + portfolio registry pointer.
# 3. Finish the active/waiting org subtree while keeping the paused charter resumable:
portula org done <node_id> --recursive --label "billing-api: paused (resumable)"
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
    "billing-api": {
      "repo_dir": "<workspace>/billing-api",
      "status": "waiting_owner",
      "org_node_id": "claude:proj-billing-01",
      "handle": {"kind": "claude-session", "id": "proj-billing-01"},
      "charter": {
        "goal": "Ship usage-based invoice line items",
        "done_when": "Metering aggregator + webhook PRs landed with green gate",
        "approval_gates": ["production migration", "release tag"]
      },
      "depends_on": ["sdk"],
      "pending_question": "Prorate mid-cycle plan upgrades immediately or on next invoice?"
    },
    "sdk": {
      "repo_dir": "<workspace>/sdk",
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
