# How project coordinators outlive the portfolio TUI

This report explains how the `portfolio-coordinator` skill starts a `project-coordinator` so that
it keeps running when the coordinator TUI exits or the baton moves to another host, and what a
handoff message must contain for any host to use it. It is for engineers who use a shell but have
not had to think about how Linux groups processes. The commands are in the skill's
[launch reference](https://github.com/xu-hao/portula/blob/main/skills/portfolio-coordinator/references/project-charter-and-relay.md).

The launch template starts the process. The [recovery commands](cli.md#portula-recover)
supervise enrolled routed assignments. The owning coordinator handles fresh routing.

## Objective and tradeoffs

**Objective:** for each direct launch, minimize `D + F`, both measured as counts per launch. `D` is
the number of extra active direct owner rows for the same launch key beyond one; `F` is the number
of known, legitimate sessions denied their stored coordinator role when they resume. The target
is 0 while explicitly delegated children and real successors still register. With one coordinator
and one later inherited helper, that is 1 direct row and 0 extra rows or denied resumes. **The
first session counts:** a helper that arrives first is recorded in the coordinator's place until
[corrected](#correcting-a-helper-that-arrived-first), because launch values alone cannot prove
which conversation is intended, so this objective does not prove the first conversation is the
right one. A **launch key** is the tuple (`launch ID, parent, project, label`);
for example, `("u2", "pf:x", "alpha", "alpha:goal")` names one assignment. A **claim** maps that
key to the first session that registers. A **TUI** (terminal user interface) is the full-screen
chat program of a host: Codex, Claude Code, or Antigravity. A **project coordinator** is the agent
that runs one project for the portfolio chat.

A **native subagent** is a worker that the host runs as part of itself (`spawn_agent`, `Agent`, or
`swarm`), so portula cannot keep it alive once that host exits. A portfolio chat with 2 projects on
native subagents can lose 2 of 2 at a handoff that exits its TUI. Launched as **detached**
processes, which have no tie to the TUI, it loses 0 of 2.

**What it gives up:**

| Cost | Size |
| --- | --- |
| Legacy notification watcher polls the process | Wake-up up to 30 s late; 120 checks an hour per coordinator |
| A launch that starts nothing is reported only after a wait | About 5 s (50 checks, 0.1 s apart) |
| Nothing stops a coordinator automatically | 1 explicit command per coordinator |
| The coordinator is **headless**: no person can answer its prompts | A permission prompt goes unanswered |
| Registration goes to the first conversation that arrives with a launch's values | A helper that arrives first takes the place of 1 coordinator until 2 commands correct it |
| A resumed, completed legacy coordinator keeps its launch claim | A successor with the same four values waits for 1 explicit `portula org done` |

**Assumptions:**

1. Linux with util-linux `setsid` and `flock`, and a kernel UUID source at `/proc/sys/kernel/random/uuid`.
2. A TUI ends by exiting, by a terminal hangup, or by signals to its process group or its
   descendants, not by killing everything in its control group.
3. The launch command runs outside any sandbox that ends its children with the command or cuts off
   their network.
4. The portfolio and its coordinators run as one user, on one machine, with one portula store.
5. The host CLI can finish its work headless, with the permissions the owner configured.
6. Whatever adopts an orphaned process collects it when it exits, as PID 1 normally does.
7. The launcher passes its environment to the host. The intended coordinator must arrive before
   a helper to claim the launch first; portula does not bind a launch to a host conversation.
8. All hook processes for one launch write to the same portula SQLite store, so its write
   transaction serializes competing claims.

## From one background command to a detached launch

Take the smallest case: one TUI, and one worker that it starts from a shell tool. A running program
is a **process**, named by a number, its **PID** (say 4211). Each process records its **parent**,
the process that started it; the worker's parent is the shell, whose parent is the TUI, so the
worker is a **descendant** of the TUI. Processes are also gathered into **process groups**, each
named by a **PGID**: a TUI with PID 4200 and the 3 commands it started plainly all have PGID 4200.
A **session** is a set of process groups that can share one terminal.

A **signal** is a numbered message that the kernel delivers to a process. `SIGHUP` (signal 1) says
that the terminal hung up, `SIGTERM` (15) asks a process to stop and can be handled, and `SIGKILL`
(9) ends it at once and cannot be ignored.

So a TUI can take the worker with it in three ways: its terminal hangs up (`SIGHUP` to the group),
its whole group is killed, or whatever ends it walks the parent records and kills every descendant.
Each launch below was tried against each ending:

| Launch | SIGHUP to the TUI's group | SIGKILL to the TUI's group | SIGKILL to every TUI descendant |
| --- | --- | --- | --- |
| `cmd &` | dies | dies | dies |
| `nohup cmd &` | survives | dies | dies |
| `setsid cmd &` | survives | survives | dies |
| `setsid -f cmd` | survives | survives | survives |

- `cmd &` only stops the shell from waiting. The worker stays in the TUI's group, so all three reach
  it. This is the simplest launch, and it survives 0 of 3.
- `nohup` makes the worker ignore `SIGHUP`. `SIGKILL` cannot be ignored.
- `setsid` gives the worker a new session and process group, so group signals miss it. Its parent is
  still the shell, so a walk of the descendants finds it.
- `setsid -f` forks first and lets `setsid` exit at once. The kernel **reparents** the orphaned
  worker, giving it a new parent: PID 1 or another designated reaper. No walk from the TUI reaches
  it. This is the launch the template uses, and the only one that survives 3 of 3.

The test that recomputes these 12 outcomes puts a shell in the TUI's place.

## The rest of the launch

The template's `detach` function starts the host like this:

```sh
as_project setsid -f sh -c '
  read -r PORTULA_PROJECT_LAUNCH_ID </proc/sys/kernel/random/uuid &&
  export PORTULA_PROJECT_LAUNCH_ID &&
  echo "$$" >"$1" && shift && exec "$@"
' sh "$dir/pid" "$@" \
  </dev/null >>"$dir/launch.log" 2>&1 9>&-
```

`$dir` is the project's **run folder**, private and outside every repository. Each part answers one
failure:

| Part | Why it is there | What goes wrong without it |
| --- | --- | --- |
| `PORTULA_PROJECT_LAUNCH_ID` | A fresh **UUID**, the launch identifier, lets 2 launches use the same project assignment | The older 4-variable environment gives both launches the same assignment |
| `sh -c 'echo "$$" >"$1" && shift && exec "$@"'` | The child writes its own PID, then `exec` turns that same process into the host | With `setsid -f` the shell never learns the PID, so there is nothing to watch or stop |
| `</dev/null` | The coordinator has no one to read from | It keeps the launching command's input and can wait on it |
| `>>"$dir/launch.log" 2>&1` | Output goes to a file | A host that reads the command's output through a pipe waits for the coordinator to exit: a child that runs 3 s holds the call for 3 s |
| `chmod 700 "$dir"` | The run folder holds the brief and the logs, and may exist already | Other users may read them; a `umask 077` instead would pass to the coordinator and make every file it writes private |
| `command -v` for the host, `setsid` and `flock` | A missing program is named before anything starts | The child writes its PID before `exec` finds the host, so a host that is not installed is reported as launched |
| `flock -n 9` on `$dir/lock` | Checking for a coordinator and starting one must happen as one step | 2 calls at the same moment both find none and start 2 coordinators |
| `9>&-` | The lock belongs to the launch, not to the coordinator | Anything the coordinator leaves running would keep the run folder locked |
| The check with `kill -0` | A run folder whose coordinator still runs is left alone | A successor that relaunches each project starts a second coordinator, and 2 agents may take one ticket |
| `rm -f "$dir/pid"` | A PID left by an earlier run says nothing about this launch | A launch that started nothing reports success |
| The wait of 50 steps of 0.1 s | The PID file appears shortly after `setsid` returns | The next command may find no PID |

`kill -0` sends no signal; it only reports whether a process with that PID can be signalled.

## Identity: what the coordinator must not inherit

A process starts with a copy of its parent's **environment variables**, named settings such as
`PORTULA_HOST=agy`. `portula coord` exports up to 8 of them into the portfolio's pane, and a host or
its hook adds the conversation's ID to the shells of its tools. Copied into a coordinator, they
describe the portfolio's session, not the new one. The template's `as_project` therefore removes them and sets
the four registration variables. For a portfolio on Antigravity with baton `ops` and conversation
`front-door`:

| Variable | Pane exports it | Detached coordinator gets | Why |
| --- | --- | --- | --- |
| `PORTULA_COORD_MANAGED` | yes | removed | It is not the program in the pane |
| `PORTULA_BATON_NAME` | yes | removed | The baton belongs to the portfolio |
| `PORTULA_BATON_ROLE` | yes | removed | The same |
| `PORTULA_BATON_GENERATION` | yes | removed | It marks the pane's claim on the baton |
| `PORTULA_ROLE` | yes | set to `project-coordinator` | Its own role |
| `PORTULA_STATE_DIR` | yes | kept | It must write to the same store |
| `PORTULA_HOST` | yes | removed | Its host may differ |
| `PORTULA_SESSION_ID` | yes | removed | That conversation is the portfolio's |
| `PORTULA_PARENT_NODE` | no | set to `baton:ops` | Places it under the portfolio in the org chart |
| `PORTULA_PROJECT` | no | set to `retry-headers` | Its project |
| `PORTULA_LABEL` | no | set to `retry-headers: Keep Retry-After on 429 retries` | What a person reads in the org chart |
| `PORTULA_PROJECT_LAUNCH_ID` | no | set to a fresh UUID by `detach` | Separates successive launches with the same assignment |
| `CLAUDE_SESSION_ID` | no | removed | Another conversation's ID |
| `CODEX_THREAD_ID` | no | removed | The same |
| `AGY_CONVERSATION_ID` | no | removed | The same |
| `ANTIGRAVITY_CONVERSATION_ID` | no | removed | The same |

The cost of getting this wrong is visible in the org chart. When `portula org register` is given no
ID, it names the row `<host>:<session ID>`. Workers that inherit the same two values get the same
name, and each overwrites the one before:

| Registering worker | Workers started | Org rows |
| --- | --- | --- |
| inherits the pane's host and session ID | 2 | 1 |
| has them removed | 2 | 2 |

Without those values the name is `<role>:<random>`, so both rows stay. Separately, `portula handoff`
refuses a caller whose `PORTULA_ROLE` differs from the baton's role (see
[the baton protocol](baton-protocol.md)).

## Registration, liveness, and replies

The coordinator's `session-start` hook reads the four registration variables and the launch ID.
It records `<host>:<its session ID>` with role `project-coordinator` under `baton:ops`. The baton
still names conversation `front-door`, so it still has 1 holder. If no hook runs, the template's
`register_detached` adds the row `project:retry-headers` with the recorded PID.

### The first session counts

Every process below the coordinator inherits its variables, so a second host session that one of
them starts looks like another launch. For a `project-coordinator` session that `portula coord`
does not manage and that has a parent, project and label, the store keeps a **claim**: the
**launch key** (parent, project, label and launch ID) mapped to the first conversation that
registered with it. The check and the registration are one SQLite write transaction, so of 2
hooks with 1 key, 1 adds a row and 1 adds 0 rows.

The smallest arbitration has 2 arrivals and no existing claim. Session A writes the key and its
row together; Session B then sees A's claim and adds no direct coordinator row. If the order is
reversed, B owns the key instead. These are exact state transitions, not a probability estimate:

| Event | Claim owner | Direct coordinator rows |
| --- | --- | --- |
| Before either hook | none | 0 |
| A's transaction commits | A | 1 |
| B arrives with the same key | A | 1 |

The transaction prevents two simultaneous hooks from both observing an empty key. Without that
single transaction, both could observe an empty key and leave 2 direct rows instead of 1
(`D=1`). It cannot tell whether the first conversation is the intended coordinator; the documented
correction is the recovery path when a helper wins.

| A session that carries the same values arrives | With the same launch ID | With the older 4 variables (**legacy** values) |
| --- | --- | --- |
| While the coordinator is `active` or `waiting` | Not recorded | Not recorded |
| After it is `done` | Not recorded | Recorded as the **successor**, the next coordinator of the project |
| After it is `done`, in a process below the coordinator's | Not recorded | Not recorded |
| After the finished coordinator was resumed with these values | Not recorded | Not recorded |
| After `org done` explicitly closes that resumed coordinator, outside its process tree | Not recorded | Recorded as the successor |

`detach` sets a fresh launch ID, so its successors always register. Legacy values come from a
manual launcher, or from `as_project` when `agr send` resumes a coordinator. A manual launcher
can set `PORTULA_PROJECT_LAUNCH_ID` to a fresh UUID per launch, which is exact where the legacy
rules are inferences: a finished coordinator's helper and its successor carry the same 4 values,
and only process ancestry or a resume tells them apart.

A coordinator row added by `portula org register` (the template's `register_detached`, or a Codex
coordinator, which does not register itself) counts as the first one, with or without a launch
ID. It matches on parent and project, and on a label that it has or once had, or on no label.
Running rows count; finished ones count only for processes below their recorded PID. The store
learns such a row's launch ID only when a session arrives with it while the row is running, so
after `done` a detached process that was never seen is recorded.

A session that changes the values on purpose is not held to the claim:

- A non-baton parent already recorded as a project or epic coordinator, or as a worker, is an
  explicit ordinary delegation. Its children bypass the launch claim. For example, a coordinator
  plus 2 children that each set `PORTULA_PARENT_NODE=claude:coordinator` produce 3 rows; both
  children can resume and receive `project-coordinator` role context. The root launch's claim does
  not suppress either child. This is covered by
  `tests/test_hooks.py::test_two_delegated_project_coordinator_siblings_can_both_resume`.
- With a launch ID, a different role, parent, project or label is the caller's own change.
  A CLI child assigned a leaf or reviewer role must also name its owning node when
  the inherited parent still points at the portfolio. The live portfolio refuses the
  direct child. Retrying with the project coordinator as parent records the assignment.
- On Linux, a worker that changes only the label below a tracked coordinator is still recognized
  as a leaked environment: it becomes a `leaf-worker` under that coordinator, without a label.

Resuming a recorded conversation keeps its row as it is, finished or not, and checks ownership in
the same transaction used for registration. Ordinary delegated children use the exception above,
so one sibling's resume does not claim the shared launch assignment or suppress another sibling.
Without that exemption, the first child resume would claim the shared key and the second child's
resume would return `{}`, making `F=1` for a valid delegated sibling.
For legacy values, resuming a finished coordinator sets the claim's **held** flag (`held=1`): the
claim stays with that conversation until `org done` explicitly closes it again. A resume by an
earlier coordinator cannot replace a later generation's held claim. A different known conversation
that no longer owns its launch ID gets no role context or host environment export on resume; the
corrected owner continues to get its role. Once the held owner is explicitly closed, a successor
outside the old coordinator's process tree can register with the same legacy values.

The two-generation case is reproducible with
`tests/test_hooks.py::test_resuming_an_older_legacy_coordinator_preserves_the_newer_held_claim`.
Here `held=1` means that a completed session has resumed and reserves the launch key, and each
coordinator row is one project coordinator recorded in `org_nodes`:

| Event | Claim owner | Held | Coordinator rows |
| --- | --- | --- | --- |
| A starts and completes | A | 0 | 1 |
| B starts as A's legacy successor and completes | B | 0 | 2 |
| B resumes | B | 1 | 2 |
| A resumes and is explicitly closed again | B | 1 | 2 |
| Another helper arrives after A closes | B | 1 | 2 |
| B is explicitly closed, then successor C starts | C | 0 | 3 |

This scenario has one claim key and three coordinator rows at the end. Closing A changes no claim
owned by B, so the helper still adds 0 rows. Closing B releases B's hold, so C adds 1 row. Run
`python -m pytest -q tests/test_hooks.py -k resuming_an_older_legacy_coordinator_preserves_the_newer_held_claim`
to check those counts and transitions.

An explicit correction also works when the intended coordinator already has a known, finished
session row. For example, coordinator C first finishes under UUID `u1`; helper H later claims
UUID `u2`; after H is closed, `org register` adds C's exact host, session ID, parent, project and
label as an active CLI row. C's next resume can transfer `u2` from the closed helper because the
same transaction verifies the closed owner and the full matching row. The result is 2 rows (H
done, C active), and a later helper adds 0. A mismatched row or an unrelated held claim is not
transferred. This path is covered by
`tests/test_hooks.py::test_an_already_known_coordinator_can_resume_after_a_matching_launch_correction`.

### Correcting a helper that arrived first

The helper's row is then the coordinator, and the intended coordinator's hook added nothing.
Close the wrong row and register the right session, with its session ID (from the host's JSON
output in `$dir/launch.log`) and the launch's parent, project and label:

```sh
portula org done claude:<helper session> && portula org register --role project-coordinator \
  --id claude:<session> --host claude --session-id <session> --parent baton:ops \
  --project retry-headers --label "retry-headers: Keep Retry-After on 429 retries"
```

The project then has 2 rows: the helper is `done` and the coordinator is `active`. When the
registered coordinator's hook runs with the same launch ID, the store transfers the claim
from the closed helper to that session and supplies its coordinator role. This works without
process ancestry. Later sessions with the same values add 0. If the original helper resumes with
that launch ID after the transfer, its hook returns `{}` and writes no role export; the corrected
coordinator remains the owner and its ordinary resumes still return the coordinator role. The
regression is `tests/test_hooks.py::test_a_transferred_launch_claim_rejects_the_original_helper_on_resume`.

Antigravity also runs `PreInvocation` after `SessionStart`. It performs the same ownership check
before building an injection digest or writing
`artifactDirectoryPath/scratch/.portula_hook_state.json`. After H has been displaced, its resumed
`SessionStart` and `PreInvocation` (`invocationNum=0`) both return `{}`; no coordinator role or
injection-state file is produced. The corrected owner still receives its role. See
`tests/test_hooks.py::test_antigravity_pre_invocation_suppresses_a_displaced_launch_owner`.

There is no probability threshold, retry count, or capacity limit in this decision: the key is
matched exactly and the transaction order decides the first owner. The claim must not run for an
ordinary session with no valid coordinator role, parent, project and label, or for a coordinator
already managed by `portula coord`. Antigravity invocations with `invocationNum=1` also return
before this check and before state-file writes.

| Sequence, 1 project | Coordinator rows | Active |
| --- | --- | --- |
| Coordinator, then a helper | 1 | 1 |
| Coordinator, marked done, then a helper with its launch ID | 1 | 0 |
| A helper first, then the coordinator | 1 (the helper's) | 1 |
| The same, after the 2 commands above | 2 | 1 |
| The corrected coordinator resumes with the same launch ID | 2 | 1 |
| A known coordinator resumes after the matching UUID correction | 2 | 1 |
| `org register` row, then a session with the same values | 1 | 1 |
| Coordinator, then 2 workers that name it as parent | 3 | 3 |
| Coordinator, then 2 explicitly delegated coordinator children | 3 | 3 |
| Coordinator, marked done, then a successor with the legacy values | 2 | 1 |
| Coordinator, marked done and resumed with the legacy values, then a helper | 1 | 0 |
| The resumed coordinator is marked done again, then a successor uses the legacy values | 2 | 1 |

## Recovering an interrupted assignment

Every task requires an explicit row under the matching charter's `tasks` with a
`pending_question` field. Omitted data carries no permission to resume.
A structured hold survives later checkpoint updates. The standard routed launcher
requires the private JSON registry before it starts a child. The watcher reads the
current assignment and its
ancestors' project and charter `pending_question` values both at exit and after
route checks. Each must be clear. A missing registry, absent question field or disputed owner prevents
delivery. A recorded hold wins over an old `active` org row. Plain checkpoint
wording such as `pending question` also suppresses delivery. The fallback cannot
understand every language. Preserve the structured registry when answering.


The routed `detach` template requires the private JSON registry before starting,
then registers projects and workers before returning. Unknown owner evidence
never grants automatic continuation.
It waits for the exact session hook beneath the live launcher, then verifies the
route before installing the detached watch. A missing hook or uncertain launch
requires inspection of the existing route. A checkpoint that records an owner
question, permission gate or pause parks recovery even on an active row. The
wording check is conservative and cannot parse every possible tracker comment.
Record deliberate waits on the row itself and keep the project charter current.


The objective is to minimize unattended time in seconds per unfinished task subject
to at most one recovery dispatch per recorded interruption. A durable **claim**
reserves that dispatch. If delivery is uncertain, preserving the claim may leave
the task idle indefinitely. This trades automatic retries for duplicate prevention.

The assumptions are:

1. The portfolio and descendants share one private Linux store, PID namespace,
   boot identity and trusted launch environment.
2. A coordinator enrolls the actual routed launch while it runs, checkpoints
   changes and records intentional exits before stopping. The ticket remains the
   authority on ownership, approval and work done.
3. The route reports its worker identity and supports exact delivery. The
   host's quota and original authorization still allow that route.

### From a recorded exit to one handback

Start with one task, one route and one launch. An org row states intent. A PID
names a process only until its number is reused. Save the boot identifier and
process start ticks (the kernel clock count at creation) with that PID. Match the
full worker record from the route and require the worker to belong to that launch.
The registry in `recovery.json` carries the task, node, scope, conversation,
checkout, checkpoint, launch claim and route across a change of pane.

The detached watcher scans on entry, then sleeps 5 seconds between passes. With
zero scan cost this gives 3,600 / 5 = 720 intervals an hour. An exit just after
a poll waits up to one interval **plus** scan and scheduling time. A slow
route inspection delays later jobs. Startup re-arms a missing watcher. If all
watchers die while the portfolio is away, the next startup or scan is required.
The legacy shell watcher only notifies the current pane.

On exit, check the current task and ancestor statuses, route, worker identity and
competing owners. Walk up to the nearest tracked living coordinator. Send it the
checkpoint, including retained work and outstanding gates. With no such route,
use the recorded conversation through its own eligible route. The receiving
coordinator reconciles the tracker, jobs, worktree and review before acting.
Fresh selection goes through the normal coordinator routing skills and their
trust, quota and approval gates. No host chat is selected by recency.

Two scans can see one exit. A **file lock** gives one scanner exclusive access at
a time. The first atomically records `dispatching` before delivery. The second
then sees zero unclaimed exits, even after a restart. The total is 1 + 0 = 1
delivery attempt. A crash between saving and sending can instead produce zero
deliveries. Inspect the route before reassigning an uncertain claim.

| Starting evidence | Durable result | Delivery attempts |
| --- | --- | --- |
| Empty registry or quiet, identical process | No intervention | 0 |
| Exited worker, living registered coordinator | Coordinator receives the existing check ID | 1 |
| Portfolio away, coordinator gone, exact session eligible | Same conversation resumed | 1 |
| Two verified launch generations each exit | Same route rearmed automatically | 2 total |
| Two simultaneous scans then two restarts | First receipt retained | 1 total |
| Waiting, paused, stopped or completed | Parked or removed | 0 |
| Exhausted quota or pending review | Blocked until eligibility is verified | 0 |
| Send failed after possible receipt | Inspect delivery before rearming | 1 total |

`portula recover wait` wakes the owning host task once for an event. Status retains
the reason and next action. Repeated hooks retain the same assignment. The
coordinator updates the checkpoint as work advances.
After an acknowledged exact resume, verify the same conversation and route, a
new worker and the returned launcher generation. Keep the watch armed for this
generation. If that process dies a second time, the two distinct exits allow two
deliveries, one per exit, with a fresh owner, approval and quota check each time.
There is no automatic retry of a blocked or uncertain result. A fresh route requires its own
verified enrollment. A tracker-only change, lost session, stale checkpoint,
inaccessible route or different machine cannot be inferred safely. A process
that hangs while still alive needs separate diagnosis. The registry and lock
protect cooperating local callers. A concurrent external launch outside the
protocol or a machine-wide failure has no exactly-once guarantee.

Recompute the scenarios with `python -m pytest -q tests/test_detached_launch.py`.
The fake routes exercise real local process exits, simultaneous CLI calls, delayed
startup and delivery failure without provider traffic.

`stop_detached` sends `SIGTERM` to the coordinator's process group. A kernel can give a finished
process's number to a new one, so it first compares two ages: if the process that has the number
started more than 5 s after the PID file was written, it is another one and is left alone.

Use the run folder's `pid` file for these liveness checks. The org row stays `active` after a crash,
and the hook's `pid` may identify the caller or a wrapper that has already exited. To
send a reply, the portfolio uses `agr send` when the optional agroute is installed, which reaches a
running worker or resumes a finished one. Otherwise it waits for the process to exit and resumes the
conversation with the host's own resume option, again through `detach`.

## Handoff text another host can use

A surviving process is not enough: the successor must also be able to use what its predecessor
wrote, and it may be another vendor's program. Two rules apply to every handoff prompt and message:

1. **Shared surfaces only.** State goes on the owning tracker tickets and in the portula store. A
   **provider-internal board**, a task list, memory, or notification channel inside one vendor's
   product, cannot be read from another host, so none of what is written there arrives.
2. **Literal targets.** Write full URLs, `owner/repo#N` tracker references, and plain filesystem
   paths, never `[label](target)` links, `file://` URIs, or editor-only URI schemes.

| Written as | What a successor on another host gets |
| --- | --- |
| `https://tracker.example.com/example-org/widgets/issues/41` | An address it can fetch and a person can copy |
| `example-org/widgets#41` | 1 ticket, whichever repository the successor starts in |
| `#41` | A different ticket in each repository: with 3 repositories, 3 candidates |
| `[the ticket](https://tracker.example.com/example-org/widgets/issues/41)` | Rendered, it may show only the label; copied as text, the address comes wrapped in brackets |
| `file:///srv/widgets/report.md` | Opens only in a program that handles the scheme; `/srv/widgets/report.md` works anywhere on that machine |

## Scenarios

| Scenario | Inputs | What happens |
| --- | --- | --- |
| Steady operation | Managed session, 2 projects | 2 detached coordinators, 2 org rows under the portfolio's baton, 1 shared recovery watcher; the chat stays free |
| Handoff to another host | The baton moves while 2 run | Both keep their PIDs; the detached watcher persists and the successor launches 0 coordinators |
| TUI killed without warning | `SIGKILL` to its process group | The detached coordinator runs on; a plain background child dies |
| Cold start | No run folder, empty registry | `detach` creates the folder, the child writes its PID, its hook creates the org row |
| Owner answers after it finished | Row `waiting`, process gone | The reply resumes the conversation, and the new PID goes into the run folder |
| Must **not** launch: one already runs | The PID in the run folder is alive | `detach` refuses and leaves it alone |
| Must **not** launch: another launch is under way | A second `detach` while the first holds `$dir/lock` | It refuses, so 2 calls start 1 coordinator |
| Must **not** stop: the number was reused | A PID file 1 h old, a process 1 s old | `stop_detached` leaves it alone |
| Must **not** launch: routing says no | Refused plan, exhausted quota, or a trust prompt | Nothing starts, detached or native; the owner is told |
| Must **not** detach: no managed session or no CLI route | `PORTULA_COORD_MANAGED` unset, or no host CLI | Native subagent, with its lifetime stated and its state kept on the ticket |
| Sandboxed launch | The command runs in a private PID namespace | The process is gone at the check after launch; launch outside the sandbox or fall back |
| Stop | The owner stops a project | Its turn or process group is ended first, then its org subtree is closed |
| Recovery after a crash | Row `active`, PID gone | 1 resume or relaunch from the ticket's state |

There is no noise or flake rate to settle: no decision here rests on a measured statistic.

## Limits

How each assumption can fail:

1. **Missing launch prerequisites:** `detach` names a missing program. If the kernel UUID source
   cannot be read, the launch stops before writing its PID and the launcher reports that nothing started.
   The skill uses a native subagent on platforms without the Linux launch tools.
2. **The whole control group is killed:** `setsid` does not leave the **control group**, the set of
   processes that a service manager tracks together, so stopping that service takes the coordinator
   along. A TUI that registers itself as a **subreaper** also gets its orphans back, so a walk of its
   descendants finds the coordinator again. portula prevents neither; the state on the ticket is what
   survives.
3. **Sandboxes:** the coordinator keeps the launching command's restrictions. The check after launch
   finds a process that ended with the command, but not one left without a network; only its log
   shows that.
4. **Two stores or machines:** a coordinator with another `PORTULA_STATE_DIR` is missing from the
   org chart. The template keeps the variable.
5. **Headless permissions:** work that needs a permission nobody configured stalls or fails. The
   skill never adds permission-bypass flags; the question goes to the owner.
6. **Orphans nobody collects:** in a container whose PID 1 never waits for them, a finished
   coordinator stays a **zombie**, a process that has exited but is still listed. `kill -0` sees it.
   Both the launcher and legacy watcher check process state and the routed watcher checks
   state with the bound worker. A zombie alone cannot prove recovery is authorized.
7. **A helper hooks first:** it is recorded as the coordinator and the real one is not. Nothing
   detects this; read `portula org` after a launch and [correct it](#correcting-a-helper-that-arrived-first).
   The first-session rule protects only against sessions that arrive after the coordinator.

The claim has further gaps:

- **A legacy helper that outlives its coordinator's process tree.** After `done`, one that is not
  below the coordinator's recorded PID (a detached process, or no readable ancestry) is taken for a
  successor, and the project shows as running again. Close its row with `portula org done`.
- **A successor after a resume.** Once a finished coordinator was resumed with legacy values, the
  launch claim stays held for that conversation until explicitly closed again. `portula org done`
  is the normal release; a successor with the same legacy values is not recorded while the hold
  remains. If the resumed coordinator must stay open, use a fresh launch ID for the successor or
  add it with `portula org register`.
- **A dead `org register` row.** While it is `active`, it keeps a new coordinator with the same
  values out of the chart. Close it, or let `register_detached` update it.
- **Rows from an earlier portula.** A duplicate that already exists stays until closed.

Other limits:

- **It is an instruction, not code.** An agent that does not follow the skill launches as it likes,
  and nothing in portula stops it.
- **PID reuse.** After a coordinator exits, the kernel can give its number to another process, once
  the counter passes `/proc/sys/kernel/pid_max` and starts over. `detach` then refuses and
  `watch_detached` keeps waiting. `stop_detached` leaves such a process alone, but a wall clock that
  is stepped after the PID file was written can mislead its comparison, so look with `ps` when in
  doubt.
- **Stopping reaches one process group.** A helper that started its own session survives
  `stop_detached`.
- **No live steering without agroute.** A running coordinator can be answered only after it exits.
- **An untracked legacy watcher nobody arms again.** An untracked coordinator finishes, and no one is told until someone reads
  the ticket or `portula org`.
- **Other inherited markers.** The template removes the session variables that portula reads. Hosts
  set further markers in their tool shells, `CLAUDECODE` for one, and how each host treats an
  inherited marker is not tested here.
- **Stand-in hosts.** The detached-launch template, sibling-resume regression, known-session
  correction, and Antigravity pre-invocation ownership check were exercised with synthetic hooks
  and stand-in programs on Linux. This revision was not run on Windows or macOS; in particular,
  no Windows run verified these new regressions, the POSIX detached launcher, or Linux process
  ancestry. Real host CLIs and live agroute launches were also outside this verification.

## Checking this report

```sh
python -m pytest -q tests/test_detached_launch.py tests/test_hooks.py
```

These tests run the skill's template against real processes and check the registration outcomes
through the CLI. The launch tests need Linux.
