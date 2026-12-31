# How project coordinators outlive the portfolio TUI

This report explains how the `portfolio-coordinator` skill starts a `project-coordinator` so that
it keeps running when the coordinator TUI exits or the baton moves to another host, and what a
handoff message must contain for any host to use it. It is for engineers who use a shell but have
not had to think about how Linux groups processes. The commands are in the skill's
[launch reference](https://github.com/xu-hao/portula/blob/main/skills/portfolio-coordinator/references/project-charter-and-relay.md).

The launch is a short shell template that an agent runs because the skill tells it to. portula's
Python code starts and supervises nothing here; it records the org chart.

## Objective and tradeoffs

**Objective:** make the number of running project coordinators that stop because the portfolio's
TUI exited, or because the baton moved, equal to 0, while 0 of them becomes a holder of the
portfolio's baton. Each detached launch should also add 0 duplicate coordinator rows when a
helper copies its environment. A **TUI** (terminal user interface) is the full-screen chat program of a host:
Codex, Claude Code, or Antigravity. A **project coordinator** is the agent that runs one project
for the portfolio chat.

A **native subagent** is a worker that the host runs as part of itself (`spawn_agent`, `Agent`, or
`swarm`), so portula cannot keep it alive once that host exits. A portfolio chat with 2 projects on
native subagents can lose 2 of 2 at a handoff that exits its TUI. Launched as **detached**
processes, which have no tie to the TUI, it loses 0 of 2.

**What it gives up:**

| Cost | Size |
| --- | --- |
| No built-in completion notice, so a watcher polls the process | Wake-up up to 30 s late; 120 checks an hour per coordinator |
| A launch that starts nothing is reported only after a wait | About 5 s (50 checks, 0.1 s apart) |
| Nothing stops a coordinator automatically | 1 explicit command per coordinator |
| The coordinator is **headless**: no person can answer its prompts | A permission prompt goes unanswered |
| Registration remembers which conversation first used a launch assignment | A start and a later resume through `detach` retain 2 claims for 1 coordinator row |

**Assumptions:**

1. Linux with util-linux `setsid` and `flock`, and a kernel UUID source at `/proc/sys/kernel/random/uuid`.
2. A TUI ends by exiting, by a terminal hangup, or by signals to its process group or its
   descendants, not by killing everything in its control group.
3. The launch command runs outside any sandbox that ends its children with the command or cuts off
   their network.
4. The portfolio and its coordinators run as one user, on one machine, with one portula store.
5. The host CLI can finish its work headless, with the permissions the owner configured.
6. Whatever adopts an orphaned process collects it when it exits, as PID 1 normally does.
7. The launcher passes its environment to the host, and the coordinator's session-start hook
   runs before a helper opens a separate conversation using the same launch assignment.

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

For an unmanaged `project-coordinator` with an explicit parent, project, and label, the
**launch key** is the combination of those 3 assignment values and the launch ID. The store
keeps a **claim**, which maps that key to the first host and conversation to register it.
SQLite checks and records the claim in the same write transaction as the session and org row.
With 2 hooks carrying the same key, the first write records 1 claim and 1 coordinator row.
When the second hook presents a different conversation, it creates 0 rows. The store retains
the claim after completion and after edits to the org row. A failed registration rolls its
claim back with the row so a retry can use the key.

Changing the role, parent, or label supplies new delegation information. A full assignment
with a launch ID keeps those overrides even if the new process descends from a coordinator.
The hook can still use process lineage to repair a worker row explicitly registered by
`portula org register` before that worker's host starts.

Resuming the same conversation keeps its recorded org state and binds a fresh launch key to
it when `detach` is used. A successor with a fresh UUID can register with exactly the same
assignment as its predecessor. A manual launcher can do the same by setting
`PORTULA_PROJECT_LAUNCH_ID` to a fresh UUID for each launch and passing it to the host along with
the four assignment variables.

With the older four-variable environment, the key uses an empty launch ID. When no claim
exists yet, a stored coordinator conversation with the same parent, project, and label
supplies the claim. This also works for completed rows. A fresh conversation with the same
legacy assignment is indistinguishable from a helper carrying its copy, so a manual
successor needs its own launch ID.

| Hook sequence | Coordinator rows for the project | Active coordinator rows |
| --- | --- | --- |
| First launch, then a helper with its launch assignment | 1 | 1 |
| Coordinator marked completed, then a helper with its launch assignment | 1 | 0 |
| A second launch resumes the first conversation, then a helper copies the second launch's assignment | 1 | 1 |
| The first coordinator is completed and a successor starts with a fresh launch ID | 2 | 1 |

Nothing tells the portfolio that a detached process finished. `watch_detached` checks the PID every
30 s and returns when it is gone; the host runs it as a background task, whose end wakes the chat.
The watcher belongs to the TUI and dies with it. The coordinator does not, so after a handoff the
successor reads the run folders from the portfolio registry and arms new watchers. A background
task is a new shell, so it needs the whole template and `dir` again; with no PID to watch,
`watch_detached` fails rather than returns, because returning would read as an exit. The 30 s is a
round choice, not a derived one: a shorter interval notices an exit sooner and checks more often.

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
| Steady operation | Managed session, 2 projects | 2 detached coordinators, 2 org rows under the portfolio's baton, 2 watchers; the chat stays free |
| Handoff to another host | The baton moves while 2 run | Both keep their PIDs; both watchers end with the old TUI; the successor arms 2 and launches 0 |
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
   coordinator stays a **zombie**, a process that has exited but is still listed. `kill -0` counts it
   as running, so `detach` refuses and `watch_detached` never returns. `ps` shows its state as `Z`;
   remove `$dir/pid` after that look.
7. **A helper hooks first:** the claim goes to the first registering conversation. It cannot
   establish which process the launcher intended. A host that drops the launch ID falls back to
   legacy matching. For pre-upgrade rows that were edited before a claim existed, the old
   assignment may be unavailable. Existing duplicate rows must be closed explicitly.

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
- **A watcher nobody arms again.** The coordinator finishes, and no one is told until someone reads
  the ticket or `portula org`.
- **Other inherited markers.** The template removes the session variables that portula reads. Hosts
  set further markers in their tool shells, `CLAUDECODE` for one, and how each host treats an
  inherited marker is not tested here.
- **Stand-in hosts.** The tests run the template with stand-in programs on Linux. The
  registration checks were run on Linux. Windows and macOS, real host CLIs, and live agroute
  launches were outside this verification.

## Checking this report

```sh
python -m pytest -q tests/test_detached_launch.py tests/test_hooks.py
```

These tests run the skill's template against real processes and check the registration outcomes
through the CLI. The launch tests need Linux.
