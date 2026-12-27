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

### Project Charter
- Goal: <goal>
- Done when: <acceptance criteria>
- Constraints: follow `<repo-dir>/AGENTS.md` (and optional `agrein` / `agroute` skills if installed; otherwise execute/delegate directly with isolated worktrees, tests, and repository gate commands).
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

Export the child hierarchy environment on every `project-coordinator` launch so
`portula hook session-start` attaches the session under `baton:<name>` in
`org_nodes` without touching `coordinator_baton`:

```sh
PORTULA_ROLE=project-coordinator
PORTULA_PARENT_NODE="baton:${PORTULA_BATON_NAME:-portfolio}"
PORTULA_LABEL="<project>: <goal>"
```

- **Optional `agroute` (`agr exec` / `agr send`):**
  - Launch asynchronously in the background with those `PORTULA_*` variables set
    in the command environment and record the route ID and child `org_nodes`
    `node_id` (`<host>:<session_id>`).
  - Relay owner rulings back with `agr send <route_id> "<owner decision>"` in
    the background.
- **Host-native background subagents:**
  - **Claude Code and Antigravity:** spawn a background subagent rooted at
    `<repo-dir>` with the self-contained brief above. `portula hook session-start`
    auto-registers tracked subagents in `org_nodes` (using
    `PORTULA_ROLE=project-coordinator` and `PORTULA_LABEL="<project>: <goal>"`
    when environment passthrough is available, or refine the registered row via
    `portula org update <node_id> --role project-coordinator --label "<project>: <goal>"`).
  - **Codex:** Codex native subagent hooks reuse the parent `session_id` and do
    not auto-register a separate `org_nodes` row, so register the project node
    explicitly via `portula org register --role project-coordinator --id
    project:<project> --parent "baton:${PORTULA_BATON_NAME:-portfolio}" --host
    codex --label "<project>: <goal>"`.
  - End your turn right away; the host wakes `portfolio-coordinator`
    automatically when the background subagent asks a question or completes.
- **Detached background host CLI without `agroute`:**
  - Start the background CLI job inside `<repo-dir>` with `PORTULA_ROLE`,
    `PORTULA_PARENT_NODE`, and `PORTULA_LABEL` exported (if the child runner has
    no `session-start` hook enabled, register `project:<project>` via
    `portula org register --role project-coordinator --id project:<project>
    --parent "baton:${PORTULA_BATON_NAME:-portfolio}" --label "<project>: <goal>"`).
  - Under an interactive Codex coordinator running with Codex's shared server,
    resolve `<portfolio_thread_id>` before dispatch (from `CODEX_THREAD_ID`,
    `PORTULA_SESSION_ID`, or `portula status --json`) and export
    `PORTULA_PARENT_SESSION_ID="<portfolio_thread_id>"` into the child
    environment (or interpolate `<portfolio_thread_id>` into the child brief) so
    the detached job can wake the portfolio thread directly on question or
    completion via:
    ```sh
    codex queue --thread "$PORTULA_PARENT_SESSION_ID" \
      --message "[<project>] <question, blocker, or completion summary>" \
      --resume
    ```
    When Codex runs with `--no-daemon` (portula's default where supported) or
    under Claude Code / Antigravity background tasks, let the background command
    exit with its concise question or completion report so the host's
    background-task completion notification wakes the portfolio turn, then
    resume the child conversation (`claude --resume`, `codex resume
    --no-daemon`, or `agy -r`) once the owner answers.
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
