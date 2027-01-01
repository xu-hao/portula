# Automatic low-credit coordinator handoff

When you want hands-free cross-host coordinator continuity without running
three live coordinators at once, start your coordinator terminal through
`portula coord` (or re-attach later with `portula attach`). `portula coord` requires
`tmux`: it runs the coordinator TUI inside an isolated tmux server
(`tmux -L portula-<hash>`) whose top status bar shows
`[portula coord] baton:<name> · <role> · <folder> · gen:<N> · <host>`. `Ctrl+] o`
toggles the live org chart in a right-hand split pane (`Ctrl+] Left` /
`Ctrl+] Right` / `Ctrl+] ;` or mouse clicks switch focus), and `Ctrl+] d` detaches. Running `claude`, `codex`, or `agy` directly continues to work with
manual handoffs.

## Single-baton model and environment

`portula` tracks each coordinator baton in the user's `<state_root>/portula.sqlite3`.
A baton can span repositories: `--name NAME` means the same one from any folder. Without
it a coordinator's commands act on its own baton, and every other command on the global
baton `portfolio`. A baton's role is `portfolio-coordinator`, `project-coordinator`, or
`epic-coordinator`; leaf workers and reviewers never hold one:

- `coordinator_baton`: holds `(name, role, generation, host, session_id, launch_mode, status, pending_prompt, reason, previous_host, previous_session_id, last_handoff_at, created_at, updated_at, start_dir, start_repository, parent_name)`.
  Every holder starts in `start_dir`, the folder `portula coord` was first run from.
- `coordinator_handoffs`: append-only audit log of every `start`, `manual`,
  `low-credit`, `quota-exhausted`, and `attach-override` transition.

Every baton mutation uses `BEGIN IMMEDIATE` and compare-and-swap on
`expected_generation` (plus caller host/session verification) so concurrent
handoffs fail closed without split-brain.

The tmux pane exports these variables into each coordinator TUI it launches:

- `PORTULA_COORD_MANAGED=1`
- `PORTULA_BATON_NAME=<name>`
- `PORTULA_BATON_ROLE=<role>`
- `PORTULA_BATON_GENERATION=<generation>`
- `PORTULA_ROLE=<role>`
- `PORTULA_STATE_DIR=<state_root>`
- `PORTULA_HOST=<host>`
- `PORTULA_SESSION_ID=<session_id>` once the host session is known

At session start the `portula hook session-start` summary names the managed
baton, its role, generation, and host (shown as a visible message in Claude Code).

## Turn-boundary check, host limit, and cooldown

At clean turn boundaries inside a managed coordinator (`PORTULA_COORD_MANAGED=1`),
run a read-only check:

```sh
portula handoff --check --json
```

`portula` invokes the configured `[coord].quota_cmd` (defaulting to
`agr usage show --json` from agroute,
`quota_cmd = []` disables it) and parses its `agroute-usage-snapshot-v1` output:

- **Low-credit trigger:** the active host is low-credit when agroute says that it has
  reached its host limit (`eligible_as_host_native` is `false`). The host limit is the cutoff
  minus the host reserve, for example 95% - 5% = 90% used, and `effective_headroom_pct` is
  the smallest "host limit minus used" over the reported windows.
- **Target:** another host is eligible exactly when agroute allows it: `enabled` is `true`,
  `rate_limited` is `false`, `cooldown_until` is `null`, and `eligible_as_host_native` is
  `true`. There is no margin. Eligible targets rank by highest headroom, then
  `host_priority` (default `["agy", "claude", "codex"]`).
- **Fallback:** when the snapshot has no agroute limits (`"rule": "portula_percentages"`),
  headroom is measured to 100%, the active host is also low-credit at
  `<= low_headroom_pct` (default `10.0`), and a target also needs
  `>= min_target_headroom_pct` (default `25.0`).
- **Cooldown:** automatic handoffs require at least `cooldown_seconds` (default
  `1800`s / 30 min) since `last_handoff_at` to avoid ping-ponging. Pass
  `--force` only on an explicit owner request to bypass the cooldown and the fallback's
  target percentage. It never selects a host that agroute refuses.
- **No eligible target:** `portula handoff --auto` returns
  `"status": "no_eligible_target"` and leaves the active baton untouched. With agroute's
  limits portula waits. `handoff --check` is read-only, so when `waiting` is set and
  `handoff_requested` is `false`, post the current ticket state and run
  `portula handoff --auto --prompt-file <path> --reason "<summary>"` to register the
  request. If agroute's host-limit rule reports `cooldown_active` without a request, run it
  too. It keeps the prompt; a later `--auto` replaces it, including when an eligible target
  is available but the handoff is still in cooldown. The status bar names a host
  and its next reset when known. A running pane loop checks again and hands off once its
  quota and cooldown checks allow it. Keep tickets current while the request waits. In
  the percentage fallback, no request is kept: check again at a later turn boundary. A
  request expires when the active host's limiting window resets; without a reported reset
  time it cannot expire by time alone. If that host becomes exhausted and the request has no
  prompt, the pane uses the recovery prompt.

Explicit `--host` on `portula coord` and `--to <host>` on `portula handoff` skip
snapshot evaluation. Every `portula coord` still requires agroute (`agr`) and
howhard (`howhard`) on `PATH`. Run `gardenia host setup` to install the companions.
Portfolio routing requires their installed skills in each participating project
Git checkout.
The agrein workflow is optional and portula keeps its own isolated state.

## Owner-gate and session-bound safety

Never run `portula handoff --auto` while:

- an unsettled product/policy ruling or per-operation live approval is open; or
- a session-bound command unsafe to cut off midway (such as a release upload or
  irreversible migration) is still running.

Wait until the ruling, approval, or critical command resolves, and transfer
only at a clean turn boundary.

## Host launch, pre-create, and switch vs. exit

| Host | Launch in the pane | Optional `--pre-create` | Manual exit outside a supervised session |
| --- | --- | --- | --- |
| `claude` | `claude --session-id <uuid> -n "portula coord (<name> · gen <N>)" [prompt]` / `claude --resume <uuid> -n ...` | None needed (`pre_created = false`); the pane launches Claude directly | `/exit` or `Ctrl+D` |
| `codex` | `codex --no-daemon [prompt]` / `codex resume --no-daemon <session_id> [prompt]` | None (`pre_created = false`); the pane delivers the prompt. Only a Codex without `--no-daemon` uses `codex queue --thread <id> --message <prompt> --resume` when `--resume-session-id` is given | `/exit` or `Ctrl+D` |
| `agy` | `agy -i=<prompt>` / `agy -r <session_id>` | `ConversationService.CreateConversation` when `ANTIGRAVITY_LS_ADDRESS` and `ANTIGRAVITY_CSRF_TOKEN` are set | `/exit` or `Ctrl+D` |

The pane's loop supervises the TUI. After a handoff or release it ends the TUI by
itself: a short grace window (`handoff_grace_seconds`), then `SIGTERM`, then
`SIGKILL` after `handoff_terminate_seconds`. Nobody types `/exit`; the manual exit
in the table is the fallback outside a supervised session (for example
`portula attach --no-loop`). When the pane's quota check finds the active host
hard-exhausted, the loop hands the baton off itself (trigger `quota-exhausted`,
recovery prompt from the store) unless an org node under the baton is `waiting`.

When the native TUI has exited, the coordinator loop in the tmux pane re-reads
`coordinator_baton`:

- if `baton.generation > attached_generation` and `status != 'released'`, it
  updates the status bar, transitions `pending_launch -> active` (clearing
  `pending_prompt`), and launches the successor host in the same pane, whether
  or not a terminal is attached;
- if `baton.generation == attached_generation` (`/exit` without a handoff), it
  exits `0`, the tmux session closes, and the terminal returns to its shell;
  `portula attach` later recreates the session and resumes the baton holder;
- if `status == 'released'` (after `portula handoff --release`), it exits `0` and
  the session closes.

## What survives a switch

The outgoing TUI exits, so only work that does not depend on it continues.
`portula` itself stops no worker or job.

| Started by the outgoing coordinator | After the switch |
| --- | --- |
| A detached CLI `project-coordinator`, with its own session and process group | Keeps running; the successor checks its PID and arms a new watcher |
| A native subagent (`spawn_agent`, `Agent`, `swarm`) | Stops with the TUI; the successor continues from the ticket |
| A background command or CLI worker left in the TUI's process group | Can be stopped with the TUI; launch it detached if it must continue |
| A CI job on the forge | Keeps running; follow it from the ticket |

The detached launch is part of the
[portfolio-coordinator references](../../portfolio-coordinator/references/project-charter-and-relay.md).

## Portable handoff surfaces

The successor reads shared surfaces and literal text only.

| Not this | This |
| --- | --- |
| A note on the outgoing provider's own board, task list or memory | A comment on the owning tracker ticket |
| `[the pull request](https://tracker.example.com/example-org/widgets/pull/57)` | `https://tracker.example.com/example-org/widgets/pull/57` |
| `#41` | `example-org/widgets#41` |
| `file:///srv/widgets/notes.txt`, or an editor's own URI scheme | `/srv/widgets/notes.txt` |

## Worked cross-host baton handoff (`agy` to `claude`)

A `portula coord` session (`name=billing`, `role=project-coordinator`, `generation=1`) is running on
`agy` coordinating ticket `example-org/widgets#41` (check skill links in the plugin payload), with
CI job `ci-7f3a` for its pull request still running.

### 1. Turn-boundary quota check

At a clean turn boundary, the coordinator runs `portula handoff --check --json`:

```json
{
  "format": "portula-handoff-check-v1",
  "name": "billing",
  "generation": 1,
  "active_host": "agy",
  "active_low_credit": true,
  "decision": "handoff_recommended",
  "should_handoff": true,
  "recommended_target": "claude",
  "cooldown_remaining_seconds": 0.0
}
```

No owner ruling or live approval is pending, and `ci-7f3a` keeps running without
this session.

### 2. Post full state on the owning ticket

The outgoing coordinator posts a complete handoff comment on
https://tracker.example.com/example-org/widgets/issues/41 recording the
branch, head SHA, pull request, the running CI job and how to follow it, the
worktree and scratch paths, verified versus inferred findings, and ordered next
steps.

### 3. Write the short successor prompt and transfer the baton

Write only a short pointer prompt to a scratch file such as `handoff-prompt.txt`:

```text
Take over example-org/widgets#41 as project-coordinator. Read the latest handoff
comment first: https://tracker.example.com/example-org/widgets/issues/41
CI job https://ci.example.com/jobs/ci-7f3a is still running; merge if it passes,
or fix and push. Follow AGENTS.md; ask the owner before any release.
```

Invoke `portula handoff --auto`:

```sh
portula handoff --auto \
  --prompt-file handoff-prompt.txt \
  --reason "agy weekly headroom at 8%" \
  --json
```

`portula` verifies generation `1` via compare-and-swap, advances
`coordinator_baton` to generation `2` (`host = "claude"`, `launch_mode = "tmux"`,
`status = "pending_launch"`, with the successor prompt as `pending_prompt`),
appends a `low-credit` row to `coordinator_handoffs`, and releases the outgoing
`agy` coordinator row in `sessions` (if the session-start hook recorded it)
while leaving delegated workers' rows and external jobs untouched.

### 4. Close the outgoing turn and switch

The outgoing `agy` coordinator finishes with a concise message naming the new
baton holder (`claude`, generation `2`). The tmux pane detects generation `2 > 1`,
ends the `agy` TUI after the grace window, updates the status bar to
`gen:2 · claude`, transitions the baton to `active`, and launches
`claude --session-id <uuid> -n "portula coord (billing · gen 2)" "<successor prompt>"`
in the same pane.
