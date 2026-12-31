# How the causal ledger tracks lineage, conformance, and audit residuals

This report explains how portula records every coordinator and worker transition in an
append-only SQLite causal ledger, detects passively inherited `PORTULA_*` environment
leaks through Linux `/proc`, grades state transitions against the allowed four-layer
transition relation, and computes read-only structure, cost, and calibration residuals.
It is written for engineers familiar with SQL and Unix processes who want to recompute
any audit number by hand and know where the model stops. For command flags and schema
reference, see [CLI, state, and hooks](cli.md); for single-holder baton safety, see
[How the baton protocol keeps one coordinator](baton-protocol.md).

## Objective, tradeoffs, and assumptions

**Objectives** (the four quantities the mechanism optimizes, in concrete units):

1. **Longitudinal causal auditability:** capture 100% of committed baton and org-node
   state transitions (0 lost committed transitions) with globally fresh execution
   identities and explicit causal links (`cause_seq`) between triggering and cascaded
   events.
2. **Write-time structural conformance grading:** classify every committed transition in
   the same atomic SQLite write transaction against the allowed transition rules, mapping
   disallowed transitions to one of 9 canonical anomaly codes.
3. **Materialized current-state table for hierarchy queries:** keep `org_nodes` as a
   materialized current-state table so `portula org` reads current `org_nodes`,
   `sessions`, `coordinator_baton`, and `coordinator_handoffs` rows via
   `read_snapshot_from_conn` without replaying the full `ledger_events` history to
   reconstruct parent, role, or status state. Reading current rows still scales linearly
   with row count (not constant time); `tui.read_snapshot` calls
   `read_snapshot_with_events` (which also scans `ledger_events` history for violation
   badges and event views), and `untouched=True` reads additionally copy
   `portula.sqlite3` and its `-wal`/`-journal` sidecars before opening.
4. **Zero mutation during read-only inspection:** `portula org events`,
   `portula org audit`, and `portula tui` leave the state directory, database file, and
   `-wal`/`-shm` sidecars byte-for-byte unchanged (0 bytes modified on disk, 0
   directories created on a missing store).

**What it trades away:**

- **Storage and write work for historical fidelity:** every `org_nodes` or baton write
  appends 1 row to `ledger_events` (2 rows on `baton.release`, which also appends a
  linked `fiber.retire`, and 1 row for the root plus 1 row per live descendant on
  `portula org done --recursive`—for example, 3 rows when retiring a project with 2
  live descendants), plus a `policy_epochs` check per write transaction. Upgrading a
  pre-ledger store with 3 existing rows writes 3 `genesis.backfill` rows atomically on
  the first write. Plain `UPSERT` on `org_nodes` avoids those rows but permanently
  overwrites prior roles, parents, timestamps, and handoff provenance.
- **Permissive recording over fail-closed blocking:** `grade_transition` records
  structural anomalies as `conformance = 'violation'` instead of aborting the agent's
  session, and `portula hook session-start` fails open (returning `{}`) if the store
  stays locked past `HOOK_LOCK_TIMEOUT = 2.0` seconds. A bad environment variable or
  transient lock contention never blocks an agent turn, at the cost of requiring audit or
  TUI inspection (`!` badges, `portula org events --violations`, `portula org audit`) to
  spot and remediate drift.
- **Temporary snapshot copy I/O for non-mutating WAL reads:** `untouched=True` reads copy
  `portula.sqlite3` and its `-wal`/`-journal` sidecars into a private temporary directory
  before opening SQLite. That adds copy work linear in database size on each read, in
  exchange for observing uncheckpointed WAL writes without creating or modifying `-shm`
  or `-wal` files in the live state directory.

**Assumptions** (revisited one by one in [Limits and safeguards](#limits-and-safeguards)):

1. All commands share one local Linux store with working `flock` locks and a readable
   `/proc` filesystem in one PID namespace.
2. Wall-clock timestamps (`recorded_at`) move forward in UTC; backward steps are clamped
   to 0.0 s rather than reconstructed.
3. Agent hosts invoke `portula hook session-start` with truthful session identifiers and
   distinct subagent markers (`agent_id` on Claude Code, `parentConversationId` or
   `rootConversationId` on Antigravity) when launching tracked helpers.
4. A nested subprocess that intends to claim a new delegated role sets
   `PORTULA_PARENT_NODE` (or changes `PORTULA_ROLE`) explicitly; leaving the parent's
   `PORTULA_*` variables untouched signals passive inheritance.
5. Claims in `ledger_claims` measure binary task success (1 only for terminal status
   `done`, and 0 for `failed` or `released`) and either carry
   `detail_json["baton_generation"]` or are recorded strictly after any prior baton
   handoff timestamp.
6. Append-only `ledger_events` growth remains within local disk capacity; portula
   enforces no automatic pruning or retention bound.

## Vocabulary, storage model, and inline numbers

Every formal term below maps directly to a column, table, or function in
`src/portula/ledger.py`, `src/portula/process.py`, `src/portula/store.py`,
`src/portula/hooks.py`, and `src/portula/org.py`.

- **Causal fiber (`fiber_id`):** a monotonic, globally fresh execution identifier of the
  form `fib-<counter>-<hex8>` (allocated by `format_fiber_id` from `fiber_counter.next_seq`,
  starting at 1, plus 8 lowercase hex characters—for example, `fib-1-a1b2c3d4`).
  A `node_id` such as `baton:ops` can be reused when a released baton starts again, but
  its `fiber_id` is never recycled: restarting baton `ops` after release moves from
  `fib-1-...` to `fib-2-...`.
- **Fiber kind (`fiber_kind`):** one of three values—`baton` (a coordinator baton's
  lifecycle), `delegated` (a delegated coordinator, `leaf-worker`, or `reviewer`), or
  `probe` (a stateless read-only subagent). A helper hook with `agent_type`, `typeName`,
  or `subagent_type` in `PROBE_AGENT_TYPES = {"research", "explore", "plan"}`
  (case-insensitive) and no explicit delegated `PORTULA_ROLE` is classified as `probe`
  (or via `portula org register --kind probe`). Probes always occupy tier 3, are hidden
  from default `portula org` and `portula tui`, and appear with `--probes`, `--all`, or
  the TUI `P` toggle.
- **Causal pointer (`cause_seq`):** a nullable foreign key to an earlier
  `ledger_events.seq` linking a derived event to its trigger. When `baton.release` lands
  at `#5`, the companion `fiber.retire` at `#6` carries `cause_seq = 5`. When
  `portula org done proj:billing --recursive` retires `proj:billing` at `#8` and cascades
  to 2 live descendants (`epic:1` and `w:wait`), both `cascade_done` retirements carry
  `cause_seq = 8`.
- **Append-only immutability:** two SQLite triggers—`trg_ledger_events_no_update`
  (`BEFORE UPDATE`) and `trg_ledger_events_no_delete` (`BEFORE DELETE`)—execute
  `SELECT RAISE(ABORT, 'ledger_events is append-only')`. On a store with 1 event,
  running `UPDATE` or `DELETE` raises `sqlite3.DatabaseError` and leaves 1 row intact.
- **Policy epoch (`policy_epochs`):** a configuration snapshot keyed by a deterministic
  64-character SHA-256 hex digest (`compute_policy_config_sha256`) of canonical JSON
  over `portula_version`, `host_priority`, `low_headroom_pct`, `min_target_headroom_pct`,
  and `cooldown_seconds`. Repeated writes under unchanged config reuse `epoch_id = 1`;
  raising `low_headroom_pct` from `10.0` to `15.0` changes the digest and appends
  `epoch_id = 2`.
- **Deterministic `genesis.backfill`:** on the first write transaction to a pre-ledger
  store, `_backfill_ledger_events_in_tx` orders rows lacking `fiber_id` topologically
  (`source = 'baton'` roots first, then non-baton parents before children, breaking any
  unexpected cycle by `(created_at, node_id)`), allocates deterministic
  `fib-<counter>-<sha256[:8]>` IDs seeded by `f"genesis.backfill:{node_id}:{counter}"`,
  and appends `event_type = 'genesis.backfill'`, `source = 'migration'`,
  `trigger = 'migration.genesis_backfill'`, `conformance = 'allowed'`,
  `step_wall_seconds = NULL`. A 3-row pre-ledger database produces 3 backfill events
  (`#1..#3`) before the triggering write lands as `#4`.
- **Four-tier hierarchy ($0 \dots 3$) and allowed edges ($E_{\text{allow}}$):**
  `ROLE_TIERS` assigns an integer layer from 0 (top) to 3 (leaf) to each role, and
  `role_tier(role, fiber_kind="probe")` always returns 3. Out of $4 \times 4 = 16$
  ordered pairs $(u, v) \in \{0, 1, 2, 3\}^2$—where $u$ is the parent tier and $v$ is the
  child tier—only 4 parent-to-child edges are in `ALLOWED_LAYER_EDGES`:

$$
E_{\text{allow}} = \{(0, 1),\; (1, 2),\; (1, 3),\; (2, 3)\}
$$

  For example, $(u, v) = (1, 3)$ (`project-coordinator` $\to$ `leaf-worker`) is in
  $E_{\text{allow}}$ (`allowed`), whereas $(0, 3)$ (`portfolio-coordinator` $\to$
  `leaf-worker`) is not in $E_{\text{allow}}$ (`layer_skip_fork`).

| Role | Tier | Allowed child tiers |
| --- | --- | --- |
| `portfolio-coordinator` | 0 | 1 |
| `project-coordinator` | 1 | 2, 3 |
| `epic-coordinator` | 2 | 3 |
| `leaf-worker` | 3 | none |
| `reviewer` | 3 | none |
| `probe` (`fiber_kind`) | 3 | none |

- **Transition relation $T \subseteq S \times S$ and residual $(S \times S) \setminus T$:**
  let $S$ be the set of valid org-node and baton states (status, role, tier, parent, and
  provenance), and let $T \subseteq S \times S$ be the subset of ordered state pairs
  $(s_{\text{prev}}, s_{\text{next}})$ permitted by portula's transition rules. A
  transition $(s_{\text{prev}}, s_{\text{next}}) \in T$ receives `conformance = 'allowed'`
  (`residual_kind = NULL`, `anomaly_code = NULL`)—for example, retiring an active
  `leaf-worker` (`active -> done`). Any transition in the complement
  $(S \times S) \setminus T$ receives `conformance = 'violation'`,
  `residual_kind = 'structure'`, and one of the 9 strings in `ANOMALY_CODES`—for
  example, setting a `done` worker back to `active` (`terminal_resurrection`).

## Derivations from the smallest cases

### 1. `/proc` lineage and passive `PORTULA_*` env-leak detection (2-process case)

Suppose a tracked `project-coordinator` $A$ (`claude:proj-billing`, PID 200,
`parent_node_id = "baton:portfolio"`, `project = "billing-api"`,
`label = "billing-api: ship usage billing"`) spawns a worker CLI $B$ (`codex:child-1`,
PID 300) without clearing or updating its inherited `PORTULA_*` environment variables.
If portula trusted `PORTULA_ROLE` and `PORTULA_PARENT_NODE` at face value, $B$ would
register as a duplicate sibling `project-coordinator` directly under `baton:portfolio`
(2 project coordinators for `billing-api` instead of 1).

To resolve real process ancestry without external dependencies, `src/portula/process.py`
reads Linux `/proc/<pid>/stat` directly:

1. `_read_proc_stat(pid)` locates the **last** closing parenthesis using
   `raw.rpartition(b")")` so command names containing spaces or nested parentheses (such
   as `weird (nested)`) still parse cleanly, then extracts the single-letter process
   `state` and parent PID `ppid`.
2. `is_pid_alive(pid)` returns `True` if and only if `pid >= 1`, `_read_proc_stat(pid)`
   succeeds, and `state` is not in `{"Z", "X", "x"}` (skipping zombie and dead processes).
3. `ancestor_pids(start_pid, max_depth=64)` walks `pid -> ppid` upward, tracking a `seen`
   set and stopping cleanly on `pid <= 1`, a parent cycle, a missing or unreadable `/proc`
   entry, or depth 64.
4. `_hook_caller_pid(host)` starts from `os.getppid()`. If that parent's `argv[0]`
   basename is a hook wrapper shell in `{"sh", "bash", "dash", "zsh"}` and its parent
   matches `host`, it unwraps to that host CLI's PID. `_nearest_live_proc_ancestors` then
   walks `ancestor_pids(start_pid=current_cli_pid)[1:]`—strictly **above** the current
   host CLI—and returns the live non-`baton` `org_nodes` group at the nearest live
   ancestor PID.

Next, `_resolve_env_claimed_parent` computes the leak-eligible parent claim $p_{\text{env}}$:
it accepts `PORTULA_PARENT_NODE` or a baton verified by `managed_baton()`
(`PORTULA_COORD_MANAGED=1` plus matching baton name, generation, and host). An unmanaged
open `PORTULA_BATON_NAME` still supplies `reg_parent = "baton:<name>"` for normal
registration, but leaves $p_{\text{env}} = \text{None}$.

Let $A$ be the ancestor selected by `_select_proc_ancestor` and $r_{\text{env}}$ be the
delegated `PORTULA_ROLE`. When the hook uses ancestry to decide whether to repair an
assignment, `resolve_delegated_lineage` classifies it as a passive environment leak if all
six terms hold:

$$
\text{is\_leak} \iff
(A \ne \text{None})
\land (A.\text{source} \ne \text{"baton"})
\land (p_{\text{env}} \ne \text{None})
\land (p_{\text{env}} \ne A.\text{node\_id})
\land (p_{\text{env}} = A.\text{parent\_node\_id})
\land (r_{\text{env}} = A.\text{role})
$$

An already claimed [detached project launch assignment](detached-coordinators.md#registration-liveness-and-replies)
creates zero rows or registration events when a later conversation copies it. The claim check
also applies when Linux ancestry is unavailable. A launch ID lets a full assignment retain
explicit overrides even under a tracked ancestor. An explicitly registered CLI worker can
still be repaired through ancestry. When $\text{is\_leak}$ is true and the hook can register
the session, `hooks._handle_session_start` repairs the child in one atomic transaction
(`store.register_delegated_session`):

- `role` is demoted to `leaf-worker` in `sessions`, `org_nodes`, hook context output, and
  `CLAUDE_ENV_FILE`;
- `parent_node_id` is attached to $A.\text{node\_id}$ and `baton` inherits $A.\text{baton}$;
- `label` is cleared (`clear_label=True`, emitting `unset PORTULA_LABEL` in
  `CLAUDE_ENV_FILE`);
- `project` preserves a valid `PORTULA_PROJECT` only when it differs from $A.\text{project}$,
  otherwise inheriting $A.\text{project}$ (including `None`, with
  `replace_project_from_parent=True`);
- hook context includes `portula env-leak repair: inherited_env_leak=true ...`, and
  `ledger_events` records `conformance = 'violation'`, `anomaly_code = 'inherited_env_leak'`,
  `proc_ancestor_node_id`, `env_claimed_parent_id`, and `env_claimed_role`.

**What breaks if individual guards are omitted:**

- *Omitting `[1:]` or shell unwrapping (`_hook_caller_pid`):* a same-PID `/clear` or
  `/new` session inside PID 200 (even through `/bin/sh -c`) matches PID 200's own row
  as its parent and falsely demotes the project coordinator to `leaf-worker` (1 false
  demotion instead of 0).
- *Omitting $p_{\text{env}} \ne \text{None}$:* a parentless ancestor
  ($A.\text{parent\_node\_id} = \text{None}$) matches an unset claim (`None == None`),
  producing 1 false leak on an unmanaged `PORTULA_BATON_NAME` launch instead of 0.
- *Omitting $p_{\text{env}} \ne A.\text{node\_id}$ or $p_{\text{env}} = A.\text{parent\_node\_id}$:*
  an explicit child delegation naming $A$ (`PORTULA_PARENT_NODE = claude:proj-billing`)
  would be treated as a leak and lose its explicit role and label.
- *Omitting `is_pid_alive` (`Z`/`X`/`x` filter):* a zombie ancestor at PID 200 would
  still capture a child instead of being skipped (1 stale hijack instead of 0).

This classification is exact given `/proc` and the snapshot. Every row below is executed
through `portula hook session-start` against a live store with `claude:proj-billing` at
PID 200 (`project = billing-api`, `label = "billing-api: ship usage billing"`):

| Case | /proc ancestor PID | Claimed parent | Claimed role | Leak? | Recorded role | Recorded parent | Recorded project | Recorded label |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| Passive env leak (inherited) | 200 (state `S`) | `baton:portfolio` | `project-coordinator` | yes | `leaf-worker` | `claude:proj-billing` | `billing-api` | none |
| Passive env leak + distinct project | 200 (state `S`) | `baton:portfolio` | `project-coordinator` | yes | `leaf-worker` | `claude:proj-billing` | `sdk` | none |
| Explicit child naming ancestor | 200 (state `S`) | `claude:proj-billing` | `epic-coordinator` | no | `epic-coordinator` | `claude:proj-billing` | `billing-api` | `Epic 1` |
| Same-PID /clear via sh wrapper | 200 (self) | `baton:portfolio` | `project-coordinator` | no | `project-coordinator` | `baton:portfolio` | `billing-api` | `billing-api: ship usage billing` |
| Zombie ancestor (state Z) skipped | 200 (state `Z`) | `baton:portfolio` | `project-coordinator` | no | `project-coordinator` | `baton:portfolio` | `billing-api` | `billing-api: ship usage billing` |
| Unmanaged PORTULA_BATON_NAME, parentless ancestor | 200 (state `S`) | none | `project-coordinator` | no | `project-coordinator` | `baton:portfolio` | `billing-api` | `billing-api: ship usage billing` |

### 2. Conformance grading $(S \times S) \setminus T$ and precedence order

Take the smallest 2-node graph: one parent node $u$ and one child node $v$. Every
committed transition passes through `ledger.grade_transition`, which is exact and
deterministic. It evaluates 8 ordered rules covering all 9 codes in `ANOMALY_CODES`:

1. `hook_lock_timeout=True` $\to$ `missed_hook_lock_timeout`.
2. `event_type == "genesis.backfill"` $\to$ `allowed` (short-circuits before structural
   rules so pre-upgrade topologies backfill cleanly).
3. `inherited_env_leak=True` $\to$ `inherited_env_leak`.
4. `event_type == "baton.override"` or `trigger == "attach-override"` $\to$
   `out_of_band_baton_override`.
5. `from_status in {"done", "failed", "released"}`, `to_status` non-terminal, and
   `event_type != "baton.start"` $\to$ `terminal_resurrection`.
6. Parent-edge rules (whenever `to_parent_node_id` is non-null on `fiber.fork`,
   `fiber.reparent`, `baton.start`, or a `fiber.reconcile` that changed parent):
   - missing parent or terminal `parent_status` $\to$ `orphan_or_retired_parent`;
   - `fiber_kind != "baton"` and (`parent_role in {"leaf-worker", "reviewer"}` or
     `parent_fiber_kind == "probe"`) $\to$ `recursive_leaf_delegation`;
   - `fiber_kind != "baton"` and `(parent_tier, child_tier)` $\notin E_{\text{allow}}$
     $\to$ `layer_skip_fork`.
7. `event_type == "fiber.reparent"`, `source == "cli"`, `from_parent_node_id is not None`,
   and `to_parent_node_id != from_parent_node_id` $\to$ `out_of_band_reparent`.
8. `pending_native_role=True` $\to$ `pending_native_role`.
9. Otherwise $\to$ `allowed`.

**What breaks if guards or ordering change:**

- *Omitting `event_type != "baton.start"` in rule 5:* restarting a released baton moves
  `released -> active` and would emit 1 spurious `terminal_resurrection` violation per
  restart instead of 0.
- *Checking `layer_skip_fork` before `recursive_leaf_delegation` in rule 6:* because
  $(3, 3) \notin E_{\text{allow}}$, a `leaf-worker` spawning a `leaf-worker` would
  collapse into `layer_skip_fork` instead of recording the specific
  `recursive_leaf_delegation` violation.
- *Omitting `from_parent_node_id is not None` in rule 7:* attaching an initially
  unparented node to a project coordinator (`None -> proj:billing`) would emit 1 false
  `out_of_band_reparent` violation instead of 0.

The smallest-case transition matrix below covers every allowed edge class and all 9
`ANOMALY_CODES`:

| Transition | Event type | Source | Parent -> child | Conformance | Anomaly code |
| --- | --- | --- | --- | --- | --- |
| 0 -> 1 delegation | `fiber.fork` | `cli` | `portfolio-coordinator -> project-coordinator` | `allowed` | — |
| 1 -> 2 delegation | `fiber.fork` | `cli` | `project-coordinator -> epic-coordinator` | `allowed` | — |
| 1 -> 3 delegation | `fiber.fork` | `cli` | `project-coordinator -> leaf-worker` | `allowed` | — |
| 2 -> 3 delegation | `fiber.fork` | `cli` | `epic-coordinator -> reviewer` | `allowed` | — |
| Initial attach from None | `fiber.reparent` | `cli` | `none -> project-coordinator` | `allowed` | — |
| Restart released baton | `baton.start` | `baton` | `released -> active` | `allowed` | — |
| Migration backfill | `genesis.backfill` | `migration` | `pre-upgrade row` | `allowed` | — |
| Portfolio forks leaf (0 -> 3) | `fiber.fork` | `cli` | `portfolio-coordinator -> leaf-worker` | `violation` | `layer_skip_fork` |
| Leaf forks worker (3 -> 3) | `fiber.fork` | `cli` | `leaf-worker -> leaf-worker` | `violation` | `recursive_leaf_delegation` |
| Passive env leak via /proc | `fiber.fork` | `hook` | `project-coordinator -> leaf-worker (repaired)` | `violation` | `inherited_env_leak` |
| Done worker set active | `fiber.status` | `cli` | `done -> active` | `violation` | `terminal_resurrection` |
| CLI moves parent A -> B | `fiber.reparent` | `cli` | `proj:a -> proj:b` | `violation` | `out_of_band_reparent` |
| Force-new active baton | `baton.override` | `baton` | `active -> pending_launch` | `violation` | `out_of_band_baton_override` |
| Fork under missing/done parent | `fiber.fork` | `cli` | `done parent -> leaf-worker` | `violation` | `orphan_or_retired_parent` |
| Unknown native subagent type | `fiber.fork` | `hook` | `project-coordinator -> general-purpose` | `violation` | `pending_native_role` |
| Hook lock timeout (>2.0s) | `fiber.reconcile` | `hook` | `contended store` | `violation` | `missed_hook_lock_timeout` |

When two anomaly triggers occur on the same transition, the first matching rule wins:

| Simultaneous conditions | Winning conformance | Winning anomaly code |
| --- | --- | --- |
| `hook_lock_timeout` + `genesis.backfill` | `violation` | `missed_hook_lock_timeout` |
| `genesis.backfill` + `inherited_env_leak` | `allowed` | — |
| `inherited_env_leak` + `layer_skip_fork` | `violation` | `inherited_env_leak` |
| `baton.override` + `terminal_resurrection` | `violation` | `out_of_band_baton_override` |
| `terminal_resurrection` + `out_of_band_reparent` | `violation` | `terminal_resurrection` |
| `orphan_or_retired_parent` + `recursive_leaf_delegation` | `violation` | `orphan_or_retired_parent` |
| `recursive_leaf_delegation` + `layer_skip_fork` (3 -> 3) | `violation` | `recursive_leaf_delegation` |
| `layer_skip_fork` + `out_of_band_reparent` (CLI reparent to tier 0) | `violation` | `layer_skip_fork` |
| `out_of_band_reparent` + `pending_native_role` | `violation` | `out_of_band_reparent` |

### 3. Residual decomposition: structure, cost, and calibration

`portula org audit` (`org.build_org_audit`) decomposes observable ledger history into
three orthogonal residual families, all computed read-only from one atomic snapshot.

#### Structure residuals

Let $N_{\text{events}}$ be the number of scoped events in `ledger_events` and
$N_{\text{violation}}$ be the number of those events with `conformance = 'violation'`:

$$
\text{violation\_rate} =
\begin{cases}
\dfrac{N_{\text{violation}}}{N_{\text{events}}} & \text{if } N_{\text{events}} > 0, \\
0.0 & \text{if } N_{\text{events}} = 0.
\end{cases}
$$

For example, in a scope with $N_{\text{events}} = 4$ events and
$N_{\text{violation}} = 1$ violation, $\text{violation\_rate} = 1 / 4 = 0.25$ (and
when $N_{\text{events}} = 0$, $\text{violation\_rate} = 0.0$).

Alongside `by_anomaly_code`, `build_org_audit` checks every scoped `active` or `waiting`
node with a positive integer `pid` via `process.is_pid_alive(pid)` and reports dead or
zombie processes under `stale_dead_pid` without mutating `org_nodes` or appending events.

#### Cost residuals and unfiltered predecessor replay

For consecutive events $e_{i-1}, e_i$ on the same `fiber_id` at UTC timestamps
$t_{i-1}, t_i$, let $\Delta t_i$ be the elapsed wall-clock seconds recorded by
`compute_step_wall_seconds`:

$$
\Delta t_i = \max(0.0,\; t_i - t_{i-1})
$$

For example, advancing from `10:00:00Z` to `10:01:00Z` gives
$\Delta t_1 = \max(0.0, 60.0) = 60.0\text{ s}$, whereas a 5 s clock step-back from
`10:00:10Z` to `10:00:05Z` clamps to $\Delta t_1 = \max(0.0, -5.0) = 0.0\text{ s}$.
The initial event on a fiber (and every `genesis.backfill` event) has
$\Delta t_0 = \text{None}$.

When aggregating `active_seconds` and `waiting_seconds` across total, `by_tier`,
`by_role`, and `by_host`, `build_org_audit` walks the **unfiltered** chronological event
history of each `fiber_id` first, updating running `(prev_status, prev_role, prev_tier, prev_host)`
from every event's `to_*` fields. Whenever an event $e_i$ falls inside the caller's scope
filter (such as `--generation N`) and has $\Delta t_i \ge 0$, let $s_{\text{from}}$ be
`e_i.from_status` if present, else `prev_status`:

- if $s_{\text{from}} = \text{"active"}$, add $\Delta t_i$ to `active_seconds`;
- if $s_{\text{from}} = \text{"waiting"}$, add $\Delta t_i$ to `waiting_seconds`;
- any other status (`pending_launch`, `done`, `failed`, `released`) contributes $0.0\text{ s}$.

Each interval $\Delta t_i$ is attributed to the **predecessor's** `(role, tier, host)`
(`prev_host` / `from_host`, `from_role` / `prev_role`, and its tier).

**What breaks without unfiltered predecessor replay:** consider baton `ops` running
active on `claude` (gen 1) for 60.0 s, handing off via `low-credit` to `codex`
(gen 2, which sits in `pending_launch` for 15.0 s—excluded—then runs active
for 45.0 s), handing off manually to `agy` (gen 3, `pending_launch` for
10.0 s—excluded—then active for 30.0 s), and releasing. Because the
gen-2 `baton.handoff` row carries `baton_generation = 2`, `host = "codex"`, and
`step_wall_seconds = 60.0`, filtering events before walking history would drop `prev_host = "claude"`
and misattribute 60.0 s of `claude` execution to `codex` (a 60.0 s error
on both hosts). Unfiltered replay keeps the exact pre-handoff host, role, and tier—even
across a `baton.override` (`ovr`) that moves from `claude` tier 0 (50.0 s) to
`codex` tier 1 (20.0 s).

Let $H_{\text{total}}$ be the total number of scoped `coordinator_handoffs` rows (which
include `start`, `manual`, `low-credit`, `quota-exhausted`, and `attach-override`) and $H_{\text{low-credit}}$
be the count with `trigger = 'low-credit'`:

$$
\text{low\_credit\_rate} =
\begin{cases}
\dfrac{H_{\text{low-credit}}}{H_{\text{total}}} & \text{if } H_{\text{total}} > 0, \\
0.0 & \text{if } H_{\text{total}} = 0.
\end{cases}
$$

For example, 1 `low-credit` handoff out of 3 total handoffs gives
$\text{low\_credit\_rate} = 1 / 3 = 0.3333$.

| Scope | Active (s) | Waiting (s) | By host (active s) | Low-credit handoffs | Low-credit rate |
| --- | --- | --- | --- | --- | --- |
| baton `ops` (all generations) | 135.0 | 0.0 | agy: 30.0, claude: 60.0, codex: 45.0 | 1 / 3 | 0.3333 |
| baton `ops`, `--generation 1` | 0.0 | 0.0 | none | 0 / 1 | 0.0000 |
| baton `ops`, `--generation 2` | 60.0 | 0.0 | claude: 60.0 | 1 / 1 | 1.0000 |
| baton `ops`, `--generation 3` | 75.0 | 0.0 | agy: 30.0, codex: 45.0 | 0 / 1 | 0.0000 |
| project `billing-api` (`worker:tax`) | 30.0 | 15.0 | codex: 30.0 | 0 / 0 | 0.0000 |
| baton `ovr`, `--generation 2` | 70.0 | 0.0 | claude: 50.0, codex: 20.0 | 0 / 1 | 0.0000 |

Notice the `worker:tax` row (20 s active $\to$ 15 s waiting $\to$
10 s active $\to$ `done` = 30.0 s active, 15.0 s waiting) and
`baton ovr, --generation 2` (which also preserves `by_tier`: tier 0 = 50.0 s,
tier 1 = 20.0 s).

#### Calibration residuals and generation isolation

When a fiber retires with terminal status
$s_{\text{actual}} \in \{\text{"done"}, \text{"failed"}, \text{"released"}\}$,
`_score_claims_on_retire_in_tx` scores every unscored `ledger_claims` row for that
`fiber_id` in the same SQLite transaction (`score_claim_outcome`). Each claim $j$
carries a predicted success probability $p_j = p_{\text{success},j} \in [0, 1]$ recorded
at registration, and produces four per-claim quantities:

- $y_j$: realized binary outcome (`1` if $s_{\text{actual}} = \text{"done"}$, `0` for
  `"failed"` or `"released"`).
- $r_j = y_j - p_j$: signed residual (actual outcome minus predicted probability).
- $e_j = \lvert r_j \rvert$: absolute calibration error for claim $j$.
- $\mathbb{I}[\text{cond}]$: indicator function, equal to `1` when `cond` is true and
  `0` when false.
- $f_j = \mathbb{I}[(p_j \ge 0.5) \ne (y_j = 1)]$: flip indicator (`1` when the
  predicted binary side $p_j \ge 0.5$ disagrees with the realized outcome $y_j = 1$,
  else `0`).

$$
y_j =
\begin{cases}
1 & \text{if } s_{\text{actual}} = \text{"done"}, \\
0 & \text{otherwise},
\end{cases}
\qquad
r_j = y_j - p_j,
\qquad
e_j = \lvert r_j \rvert,
\qquad
f_j = \mathbb{I}\!\left[(p_j \ge 0.5) \ne (y_j = 1)\right]
$$

Over $m > 0$ scored claims in scope, `build_org_audit` aggregates:

- `cal`: mean absolute calibration error across the $m$ claims;
- `bias` ($\overline{r}$): mean signed residual ($\overline{r} < 0$ indicates
  overconfidence, $\overline{r} > 0$ indicates underconfidence);
- `flips` and `flip_rate`: total flip count and fraction of scored claims that flipped
  (`cal = None`, `bias = None`, `flips = 0`, `flip_rate = 0.0` when $m = 0$).

$$
\text{cal} = \frac{1}{m}\sum_{j=1}^m e_j,
\qquad
\text{bias} = \overline{r} = \frac{1}{m}\sum_{j=1}^m r_j,
\qquad
\text{flips} = \sum_{j=1}^m f_j,
\qquad
\text{flip\_rate} = \frac{\text{flips}}{m}
$$

**Worked 2-claim substitution ($m = 2$):**

1. *Positive non-flip case (`clm-done`):* $p_1 = 0.80 \ge 0.5$ (predicts success) and
   $s_{\text{actual}} = \text{"done"}$ ($y_1 = 1$), so $r_1 = 1 - 0.80 = +0.20$,
   $e_1 = \lvert +0.20 \rvert = 0.20$, and
   $f_1 = \mathbb{I}[\text{True} \ne \text{True}] = 0$.
2. *Boundary flip case (`clm-edge`):* because the decision threshold is $p_j \ge 0.5$, a
   boundary claim at $p_2 = 0.50$ predicts success; if $s_{\text{actual}} = \text{"failed"}$
   ($y_2 = 0$), then $r_2 = 0 - 0.50 = -0.50$, $e_2 = \lvert -0.50 \rvert = 0.50$, and
   $f_2 = \mathbb{I}[\text{True} \ne \text{False}] = 1$.
3. *Aggregate ($m = 2$):* $\text{cal} = (0.20 + 0.50) / 2 = 0.3500$,
   $\text{bias} = (+0.20 - 0.50) / 2 = -0.1500$ (overconfident), $\text{flips} = 0 + 1 = 1$,
   and $\text{flip\_rate} = 1 / 2 = 0.5000$.

Because one persistent baton fiber spans multiple handoff generations before release,
`store.register_claim` stamps `detail_json["baton_generation"]` on open `source = 'baton'`
nodes. When auditing `--generation N`, `_claim_baton_generation` uses that stamped field
first and falls back for legacy claims to chronological `(start_ts, gen)` windows built
from unfiltered `ledger_events` (`start_ts <= created_at`, falling back to the first
window if the fiber began with `genesis.backfill`). Omitting generation scoping would mix
gen-1, gen-2, and gen-3 baton claims into every generation's audit (`total_claims = 3`
instead of 1).

| Claim | `p_success` | Actual status | `y` | Residual `r` | Abs error | Flip |
| --- | --- | --- | --- | --- | --- | --- |
| `clm-done` (`billing-api`) | 0.80 | `done` | 1 | +0.20 | 0.20 | 0 |
| `clm-fail` (`billing-api`) | 0.70 | `failed` | 0 | -0.70 | 0.70 | 1 |
| `clm-edge` (threshold p = 0.50) | 0.50 | `failed` | 0 | -0.50 | 0.50 | 1 |
| `clm-gen1` (baton `ops`, gen 1) | 0.80 | `released` | 0 | -0.80 | 0.80 | 1 |
| `clm-gen2` (baton `ops`, gen 2) | 0.40 | `released` | 0 | -0.40 | 0.40 | 0 |
| `clm-gen3` (baton `ops`, gen 3) | 0.90 | `released` | 0 | -0.90 | 0.90 | 1 |

Aggregating those scored claims (plus 1 unscored pending claim in `sdk`) produces:

| Calibration scope | Scored | Pending | `cal` | `bias` | Flips | Flip rate |
| --- | --- | --- | --- | --- | --- | --- |
| `sdk` (unscored pending claim) | 0 | 1 | — | — | 0 | 0.0000 |
| `billing-api` (`clm-done` + `clm-fail`) | 2 | 0 | 0.4500 | -0.2500 | 1 | 0.5000 |
| `billing-api` + threshold edge (p = 0.50) | 3 | 0 | 0.4667 | -0.3333 | 2 | 0.6667 |
| `ops` `--generation 1` | 1 | 0 | 0.8000 | -0.8000 | 1 | 1.0000 |
| `ops` `--generation 2` | 1 | 0 | 0.4000 | -0.4000 | 0 | 0.0000 |
| `ops` `--generation 3` | 1 | 0 | 0.9000 | -0.9000 | 1 | 1.0000 |
| `ops` (all 3 generations) | 3 | 0 | 0.7000 | -0.7000 | 2 | 0.6667 |

## Worked scenarios and corner cases

Every row below is executed end-to-end against live `BatonStore`, `hooks`, `org`, and
CLI entrypoints:

| Scenario | Visible nodes (default) | Visible nodes (`--probes` / `--all`) | Ledger events | Violations | Key invariant |
| --- | --- | --- | --- | --- | --- |
| Healthy 4-layer delegation | 5 | 5 | 5 | 0 | All 4 tiers (`0->1->2->3`) allowed; `billing-api` inherited |
| Passive env leak repaired | 3 | 3 | 3 | 1 | Demoted to `leaf-worker` under PID ancestor; label cleared |
| Hook-before-update CLI reconcile | 1 | 1 | 2 | 0 | Hook `pid=320` preserved via `COALESCE`; same `fiber_id` |
| Stateless probe vs unknown helper | 3 | 4 | 4 | 1 | `Explore` (`probe`, allowed) hidden until `--probes`; unknown gets `pending_native_role` |
| Recursive subtree retirement | 2 | 6 | 10 | 0 | `updated=3`, 2 `cascade_done` with `cause_seq`; failed sibling and child baton untouched |
| Cold start: missing store | 0 | 0 | 0 | 0 | `org events`/`audit` create 0 directories or files |
| Cold start: pre-ledger WAL backfill | 3 | 4 | 4 | 0 | Reads leave WAL/SHM byte-identical; first write emits 3 `genesis.backfill` + 1 `fiber.fork` |
| Must not activate: untracked session | 0 | 0 | 0 | 0 | Ordinary session hook returns `{}` and writes 0 rows |

Walkthrough notes for the subtle corner cases:

- **Hook-before-update race & repeated helper hooks:** when `session-start` records a
  delegated worker with `pid = 320` and a later `portula org register` or `org update`
  omits `--pid`, SQLite's `COALESCE(?, pid)` preserves `320` and appends `fiber.reconcile`
  on the existing `fiber_id`. For native subagent hooks that repeat after `org update`,
  `keep_existing_assignment=True` re-reads the refined `parent_node_id`, `role`, `label`,
  `project`, and `fiber_kind` inside the write transaction so a late hook cannot undo CLI
  edits.
- **Cold start & uncheckpointed WAL reads:** on a pre-ledger WAL database with
  uncheckpointed `-wal` and `-shm` sidecars, opening `mode=ro` directly would create or
  modify `-shm`. Because `read_ledger_events_snapshot`, `read_audit_snapshot`, and
  `read_snapshot_with_events` use `_connect_readonly(untouched=True)`, they copy the
  database and its journals into a temporary directory, read uncheckpointed rows cleanly,
  and leave every inode, file size, mtime, and sidecar in the live store untouched.
- **Must not activate:** three cases stay quiet by design—(1) an ordinary session with
  no baton and no delegated `PORTULA_ROLE` returns `{}` and creates no store or rows;
  (2) an explicit child delegation setting `PORTULA_PARENT_NODE` to its live `/proc`
  ancestor keeps its requested role, label, and project with `inherited_env_leak = False`;
  and (3) a same-PID `/clear` or `/new` conversation unwraps any hook shell and excludes
  its own PID via `[1:]`, avoiding false demotion.

### Comparison with the simplest alternative

The simplest alternative to an in-database SQLite causal ledger is keeping plain `UPSERT`
on `org_nodes` and appending JSON lines to an external `events.jsonl` file.

| Property | Atomic SQLite ledger (portula) | Plain `UPSERT` + external JSONL |
| --- | --- | --- |
| Crash and rollback atomicity | Single `BEGIN IMMEDIATE` WAL commit; failed checks roll back both `org_nodes` and `ledger_events` | Two-phase drift: DB commit can succeed while JSONL write drops or leaves a torn line |
| Write-time grading accuracy | Parent status, role, tier, and prior `recorded_at` are read in the same write lock | Must re-scan JSONL or risk reading stale parent state across concurrent hooks |
| Read-only WAL inspection | `untouched=True` private copy reads consistent snapshot across all tables with 0 live sidecar mutations | Readers can observe a newer `org_nodes` row than the JSONL tail (or partial line) |
| Filtered cost & calibration queries | Indexed lookups on `(fiber_id, seq)`, `(baton, seq)`, `(conformance, anomaly_code, seq)` | Full sequential scan and in-memory join on every `org events` or `org audit` |
| Immutability enforcement | `BEFORE UPDATE` / `BEFORE DELETE` SQLite triggers abort mutation inside the engine | Plain file offers no engine-level write protection |

## Limits and safeguards

Each row maps back to the numbered assumptions in
[Objective, tradeoffs, and assumptions](#objective-tradeoffs-and-assumptions):

| Assumption / reality gap | What goes wrong | Safeguard and worst case remaining |
| --- | --- | --- |
| Missing host subagent hooks or shared session IDs (Assumption 3) | Hosts that do not fire `session-start` for nested workers—or Codex subagents sharing the parent's `session_id`—cannot be separated automatically | Explicit `portula org register` CLI registration and Claude/Antigravity native helper hooks (`agent_id`, `parentConversationId`); nothing detects an unhooked process automatically |
| PID-isolated containers or sandboxes hiding `/proc` (Assumptions 1, 4) | `ancestor_pids()` returns `[]` or stops at container PID 1, so passive `PORTULA_*` leaks register as sibling nodes instead of demoting | `ancestor_pids()` fails closed cleanly (`[]`, max depth 64, cycle-safe) and explicit `PORTULA_PARENT_NODE` still links nodes; nothing recovers hidden host PIDs across PID namespaces |
| Store lock contention past 2.0 s (`HOOK_LOCK_TIMEOUT`) (Assumption 1) | `run_hook` fails open and returns `{}` so the agent turn proceeds without role injection or node registration | Best-effort 0.05 s follow-up calls `record_hook_lock_timeout` (`missed_hook_lock_timeout`); if the lock persists past 0.05 s, even the anomaly event is dropped |
| `SIGKILL` or hard crash leaving stale `active`/`waiting` nodes (Assumptions 1, 3) | The crashed process never runs `org done`, so `org_nodes` stays live and wall time keeps accruing until reconciled | Read-time `process.is_pid_alive()` flags dead/zombie (`Z`/`X`/`x`) PIDs in `org audit` (`stale_dead_pid`) and with `!` badges + warning lines in `portula tui`; OS PID reuse by an unrelated process can still mask a dead worker because start time is not checked |
| Backward wall-clock jumps / NTP step-backs (Assumption 2) | Elapsed time during a backward step is undercounted | `compute_step_wall_seconds` clamps $\Delta t_i = \max(0.0, t_i - t_{i-1})$ so durations never go negative or violate SQLite `CHECK` constraints; lost wall time is not reconstructed |
| Legacy claims without `detail_json["baton_generation"]` and timestamp ties (Assumption 5) | `_claim_baton_generation` falls back to `start_ts <= created_at`: a claim created at the exact handoff timestamp is attributed to the new generation, and a non-backfill claim created before the first generation event returns `None` | `store.register_claim` stamps `detail_json["baton_generation"]` automatically on open `source = 'baton'` nodes; legacy rows without that key have no finer tie-breaker |
| Unbounded append-only store growth (Assumption 6) | `ledger_events` grows monotonically with every transition, increasing disk footprint and the byte size copied by `untouched=True` reads | **None in the current release** (`BEFORE DELETE` triggers prevent in-place pruning); archive or rotate the state directory out-of-band if the SQLite file grows too large |

## Checking this report

Recompute every table, classification, residual formula, and invariant in this report
against the live implementation:

```sh
python -m pytest tests/test_causal_ledger_report.py
```

Build the HTML documentation with warnings as errors (and rendered MyST dollar math):

```sh
python -m sphinx -W --keep-going -b html docs docs/_build/html
```
