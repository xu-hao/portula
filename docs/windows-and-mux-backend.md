# How portula keeps one coordinator session on tmux and on Windows

This report explains four mechanisms that decide together whether portula may start,
reuse, or stop a coordinator on a machine: the multiplexer backend, the private state
folder, the choice of the host program, and the walk up the process tree. It is for engineers who know processes and files
but not Windows internals. The reference pages are [the multiplexer
boundary](mux-backend.md), [private files](windows-files.md), and [process
identity](win32-process.md); the rule for who holds a baton is in [the baton
protocol](baton-protocol.md).

The [Windows workflow](https://github.com/xu-hao/portula/actions/workflows/windows.yml)
runs the suite and native checks on x64 Windows Server 2025, build 10.0.26100,
using Python 3.11.9 and 3.15.3 with the installed wheel and Zellij 0.46.2.
The native jobs exercise the coordinator lifecycle with synthetic console input,
permissions with two local accounts, a real junction, and a lock held by a
process that is terminated. The setup log records the exact Python patch versions.
Linux tests continue to exercise injected Zellij, Windows API and clock responses.
Earlier Linux integration runs used Zellij 0.44.0, 0.45.1, 0.46.1 and 0.46.2 with
stand-in hosts. The [Windows checks below](#what-still-needs-a-run-on-windows)
describe the scope of the native job and the remaining limits.

## Objective and tradeoffs

**Objective:** the number of times portula acts on something it cannot prove is its own
should be 0. Acting means reusing or stopping a session, trusting a state folder, or
calling a process the coordinator. The number of prompts that another program may read as
commands should be 0 too. Git discovery and batch-file quota checks should implicitly
select 0 programs from the coordinator's start folder.

**What it gives up:** availability. A probe that proves nothing answers `unknown`, and a
folder with an unfamiliar permission is refused, even when both are fine. That costs a
person 1 manual step. The Windows path also costs 1 extra `zellij --version` call for each
`coord` or `attach`, and a second one inside the pane when a session starts. A new session has
15 seconds to show its coordinator. The start command before that and the last listing can add
up to 30 seconds each. Each Windows batch quota launch needs 1 temporary working directory
under a verified local scratch root. Batch commands that rely on the project working directory
need an explicit file path.

**Assumptions:**

1. Processes of one user may be mistaken, but do not attack each other.
2. Everything that writes portula's state takes its lock first and never deletes the lock file.
3. A parent process was created no later than its child.
4. `zellij.exe` keeps the command line and the pane titles that 0.44.0 documents.
5. The user trusts the executable directories in `PATH`, the system temporary folder
   and the quota command they installed or configured.

These are the values in the code that the examples below use.

| Constant | Value | Meaning |
| --- | --- | --- |
| `mux.ZELLIJ_MIN_VERSION` | `(0, 44, 0)` | Oldest accepted Zellij |
| `mux.ZELLIJ_REFUSED_VERSIONS` | `((0, 46, 0),)` | Newer, but refused |
| `mux.ZELLIJ_READY_TIMEOUT` | `15.0` | Seconds a new session has to show its coordinator |
| `mux.ZELLIJ_STOP_TIMEOUT` | `10.0` | Seconds a killed session has to disappear |
| `mux._ZELLIJ_POLL` | `0.1` | Seconds between two looks at a session that starts or stops |
| `mux._ZELLIJ_COMMAND_TIMEOUT` | `30.0` | Seconds after which most Zellij commands are stopped |
| `win32.FILE_ATTRIBUTE_REPARSE_POINT` | `0x400` | Marks a file or folder that can redirect |
| `win32.PRIVATE_ACCESS` | `0xF00D01FF` | Rights nobody else may have |
| `win32.LOCK_POLL` | `0.05` | Seconds between two attempts at a lock |
| `win32.REPLACE_TIMEOUT` | `1.0` | Seconds to retry replacing a file in use |
| `process._MAX_WIN_CMDLINE_BYTES` | `65534` | Longest Windows command line, in bytes |
| `state.LOCK_TIMEOUT` | `30.0` | Seconds a command waits for the store |
| `coord.SESSION_START_LOCK_TIMEOUT` | `20.0` | Seconds a start waits for another start |
| `supervise.SUPERVISOR_POLL_SECONDS` | `0.5` | Seconds between two looks at the baton while a host runs |
| `config.DEFAULT_HANDOFF_GRACE_SECONDS` | `5.0` | Seconds an outgoing host has to leave by itself |
| `supervise._KILL_WAIT_SECONDS` | `10.0` | Seconds a killed host has to disappear |

## One contract, two multiplexers

A **terminal multiplexer** keeps programs running when their window closes and lets a
terminal attach to them again. portula needs one so that a coordinator outlives the terminal
it was started in. `MuxBackend` is the contract, `TmuxBackend` fulfils it on Linux and macOS,
and `ZellijBackend` on native Windows. `sys.platform` alone decides: `win32` gets Zellij and
everything else gets tmux. Neither falls back to the other, because a fallback could start a
second coordinator that the first multiplexer cannot see.

| Operation | `TmuxBackend` | `ZellijBackend` |
| --- | --- | --- |
| `resolve_target` | Find `tmux` | Find `zellij.exe` and check its version |
| `probe` | Look at one session | The same, and compare the launch record |
| `list_states` | Look at all batons in one listing | One listing, then the panes of each live session it owns |
| `start` | Create and tag the session in one command | Write 3 files, create the session, wait for its pane |
| `attach_plan` | The arguments to attach | The same |
| `attach_command` | One line for a POSIX shell | One line for PowerShell |
| `attach` | Refuse a cycle, then attach | Check ownership again, then attach |
| `update_status` | Set the status line | Rename the coordinator's tab |
| `stop` | Kill by session ID | Kill by name, confirm, remove the files |
| `socket_label` | Name of the private socket | Path of the private socket folder |
| `session_label` | `portula-ops` | `portula-ops-<hash>` |

Every look costs calls to the multiplexer, which matters for `portula tui`, because it looks
again and again.

| What is looked at | tmux calls | Zellij calls |
| --- | --- | --- |
| 1 baton without a session | 1 | 1 |
| 1 baton with its own session | 2 | 2 |
| 1 baton whose session is not its own | 2 | 1 |
| 4 running batons at once | 1 | 5 |
| 0 batons at once | 0 | 0 |

A probe answers with one of 4 states. `absent` allows a start, `alive` a reattachment, and
`dead` a stop followed by a start. `unknown` allows no start. Folding `unknown` into
`absent` would let portula start a second coordinator when Zellij does not answer in time.

### The version gate

portula takes the first `major.minor.patch` that `zellij --version` prints and compares it as
three integers, not as text: as text, `0.100.0` sorts before `0.44.0`, although it is newer.
0.46.0 passes the minimum but opens a floating setup screen that takes the keys and that no
option turns off. 0.46.1 added the option, so exactly one version is excluded.

| Reported version | Compared as | Decision |
| --- | --- | --- |
| `zellij 0.9.12` | `(0, 9, 12)` | refused |
| `zellij 0.43.1` | `(0, 43, 1)` | refused |
| `zellij 0.44.0` | `(0, 44, 0)` | accepted |
| `zellij 0.45.1` | `(0, 45, 1)` | accepted |
| `zellij 0.46.0` | `(0, 46, 0)` | refused |
| `zellij 0.46.1` | `(0, 46, 1)` | accepted |
| `zellij 0.100.0-rc1` | `(0, 100, 0)` | accepted |
| `something else` | — | refused |

The gate runs before the store exists, so a missing or refused `zellij.exe` leaves 0 files and
0 batons behind. A `zellij.cmd`, a `tmux` on `PATH`, and a `zellij.exe` in the current folder
do not count as Zellij.

### Isolated names and configuration

Your own Zellij sessions must stay out of reach. Each session therefore gets its own
configuration and a private socket folder, and portula removes the `ZELLIJ` variables it
inherited. The configuration turns off saved sessions and all of Zellij's own keys.

The session name ends in the first 12 hexadecimal digits of a **SHA-256** hash, a fixed-size
fingerprint, of the state folder and the baton name. The same input always gives the same
name, so no list of names has to be stored.

| Baton | State folder | Session |
| --- | --- | --- |
| `ops` | `/srv/portula` | `portula-ops-948892ef6763` |
| `ops` | `/srv/other` | `portula-ops-8a8a16f6a46f` |
| `team.ops` | `/srv/portula` | `portula-team_ops-d05ae9abf8cd` |

Without the hash, `team.ops` and `team_ops` would share a name, because `.` is replaced by
`_`. Twelve digits are 48 bits. By the **birthday bound**, n(n − 1)/2 pairs divided by 2^48,
1000 batons collide with a probability of about 1.8e-9.

### Whose session is it?

A name is a claim, not a proof. A Zellij session is the baton's own when 3 things hold:

1. It is listed under *exactly* that name. A longer name with the same start is another session.
2. The **launch record** `launch.json` in the state folder has the ownership fields portula computes
   for this baton.
3. If it has terminal panes, one of them is titled exactly `portula-coord:<session>` or
   `portula-org:<session>`.

The title is compared, never the command. A command contains the prompt and the repository's
path, so a search for `portula-org:` in it would mistake a coordinator whose prompt mentions
that text for an org chart.

| What the probe finds | State | Own session? |
| --- | --- | --- |
| No session | `absent` | — |
| Only a session with a longer name | `absent` | — |
| The coordinator's pane | `alive` | yes |
| Only the org chart's pane | `dead` | yes |
| The coordinator's pane, but no launch record | `unknown` | no |
| Only a pane titled `vim` | `unknown` | no |
| Panes that cannot be listed | `unknown` | yes |

The last row refuses a start but allows a stop: the record proves whose session it is, and
only whether its coordinator runs is open. tmux needs no record, because portula stores a tag
in the session itself.

### Starting without pipes

A **pipe** carries a child's output to its parent, and reading it ends only when every process
that holds its other end has closed it. Zellij 0.44.0 to 0.45.1 on Windows start their server
with the client's own handles. A captured `zellij attach --create-background` would therefore
return when the *session* ends, perhaps days later. portula gives this one command the null
device and a temporary file, which has no end to wait for.

A successful start command does not prove that the coordinator runs, so portula lists the
panes every 0.1 seconds until one has the coordinator's title.

| Coordinator's pane appears | Waits | Seconds elapsed | Result |
| --- | --- | --- | --- |
| At the first listing | 0 | 0.0 | started |
| At the third listing | 2 | 0.2 | started |
| Never | 151 | 15.1 | stopped |
| Never, and each listing takes 2 seconds | 7 | 16.7 | stopped |

The budget is a deadline, so the time inside calls counts: in the last row, 8 listings use 16
of the 16.7 seconds. It is checked only between calls and cannot interrupt one. The third row
waits 151 times and not 150 because 0.1 has no exact binary form: on the test
clock, 150 of them add up to slightly less than 15. If the session cannot be stopped either,
its 3 files stay. Without them the retry could not recognize the session, and it would be
`unknown` for good.

### The org chart on the right

`Ctrl+] o` shows the org chart beside the chat. It is a **split**, two panes that share the
window, and not a floating pane, which lies on top. A floating chart would hide the
conversation and could not stay open while you type.

tmux opens the split at 45% and leaves the focus alone. Zellij can do neither for a split, so
the new pane decides what the key meant. If a chart is already open, it closes that chart and
itself. Otherwise it narrows itself by one step, returns the focus to the left, and shows the
chart.

| Presses of the key | Org charts open |
| --- | --- |
| 0 | 0 |
| 1 | 1 |
| 2 | 0 |
| 3 | 1 |

### Handoff and teardown

A handoff replaces the host *inside* the coordinator's pane. The loop that runs there watches the
baton while the host runs. When the baton was handed off or released, the old host has a few
seconds to leave by itself, and then the loop ends it; [the baton protocol](baton-protocol.md)
explains the time limits. The pane, its session, and the org chart beside it are not restarted, so
after a switch from generation 1 to 2 the chart is still the same pane. The session ends in one of
3 ways:

- **The host exits without a successor.** The loop then stops its own session.
- **The baton was released.** `portula handoff --release` itself changes only the baton. The loop
  notices, ends the host if it does not leave by itself, and then stops the session, which closes
  the chart and removes the files. Nobody has to type `/exit`.
- **A new start replaces it.** `portula coord --force-new` stops a session that still runs, and
  so does a `portula coord` after a release.

A pane started with `--no-loop` does not end its host after a handoff or a release. When that host
exits after a release, the session is stopped as above. When it exits after a handoff, no successor
starts in the pane, and portula does not stop the session.

`stop` checks ownership, kills the session by its exact name, and removes its files
only after confirming absence. If the listing omits the display name, portula
checks the recorded IPC name. For 0.44 and 0.45 this is the display name. For
supported 0.46 releases the coordinator records the name Zellij passed into its
pane, normally a 12-digit hexadecimal ID. A missing identity, remaining marker,
live request or reply pipe, or inconclusive pipe check keeps the launch record.
On Linux the preflight measures the version-specific socket path.
Windows pipe names and wait results were exercised through injected Win32 calls on Linux. On Windows, host-exit cleanup waits for the replacement start lock to be released
before stopping the session. Other start/stop interleavings, PowerShell attachment
and the Windows socket limit remain unverified. macOS was not run. Each command, including the listing
after deletion of a saved session, can take up to 30 seconds. If the kill ends the
loop in its own pane, a later stop can confirm absence and clean up. See the
[Zellij backend lifecycle](mux-backend.md#lifecycle).

## Private state on Windows

On Linux, a folder with mode `700` is private. Windows has no such number, so the same
question takes 3 checks: does the path lead where it says, who owns it, and who may use it?

### Paths that lead elsewhere

A **reparse point** is a file or folder that tells Windows to continue somewhere else.
Symbolic links are one kind. **Junctions**, links between folders, are another, and Python's
`is_symlink` does not report them. All kinds have bit `0x400` set in their attributes, so
portula tests that bit and not a list of kinds.

| Attributes | With `0x400` | Decision |
| --- | --- | --- |
| `0x10` (folder) | `0x0` | accepted |
| `0x20` (file) | `0x0` | accepted |
| `0x410` (junction) | `0x400` | refused |
| `0x420` (symbolic link to a file) | `0x400` | refused |

Every folder on the way is tested, before `..` is resolved. In `C:\work\link\..\state`,
resolving first would give `C:\work\state` and hide that the path went through `link`. A path
that does not exist yet passes. One that cannot be inspected does not.

### Owner and permissions

A **SID** is the identifier of a Windows user or group, such as `S-1-1-0` for everyone. A
**DACL** is the list of permissions on an object, and each entry grants or denies one SID a
set of rights, encoded as the bits of a **mask**. The current user must own the object, and no
entry may grant another SID a right in `0xF00D01FF`. That constant covers reading, writing,
deleting, and changing permissions or owner. It leaves out the right to read the permission
list (`0x20000`) and to wait for the object (`0x100000`), which disclose no content.

| Grant to another SID | Mask | With `0xF00D01FF` | Decision |
| --- | --- | --- | --- |
| Read data | `0x1` | `0x1` | refused |
| Read and execute | `0x1200A9` | `0xA9` | refused |
| Full control | `0x1F01FF` | `0xD01FF` | refused |
| Read permissions and wait | `0x120000` | `0x0` | accepted |

By hand, for the second row: `0x1200A9` is `0x120000` plus `0xA9`. The first part has no bit
in common with the constant and the second lies inside it, so `0xA9` remains.

A **null** DACL means that everyone may do everything, and is refused. An *empty* one grants
nothing to anyone, and is private. Denials are ignored: subtracting them could only make an
unsafe object look safe. The Windows system account gets no exception, so a folder with the
permissions that Windows usually hands down, full control for that account included, is
refused. portula creates its own folders with 1 entry, for you, which new files inherit. It
checks an existing folder but never rewrites its permissions.

### Locks and the first writer

Every command locks the first byte of `store.lock` with `LockFileEx`. Readers share the lock
and a writer needs it alone. Windows could wait inside the call without a limit, so portula
asks for an immediate answer and tries again: after a refusal it sleeps for the smaller of
0.05 seconds and the time left.

| Held by | Request | Budget | Attempts | Sleeps | Result |
| --- | --- | --- | --- | --- | --- |
| nobody | writer | 0 | 1 | — | acquired |
| reader | reader | 0 | 1 | — | acquired |
| reader | writer | 0.12 | 4 | 0.05, 0.05, 0.02 | timeout |
| writer | reader | 0.12 | 4 | 0.05, 0.05, 0.02 | timeout |

A reader must not create anything, so before the first write there is no file to lock. It
reads without one and then looks again. If the lock file has appeared, a **first writer** was
at work at the same time, and the result, or the error, is thrown away.

| Lock file before | Lock file after | Passes | Result used |
| --- | --- | --- | --- |
| absent | absent | 1 | first |
| absent | present | 2 | second |
| present | present | 1 | first |

The second pass holds the lock, so 2 passes are the maximum for 1 lock file. The proof needs
assumption 2: if someone deleted the lock file, "still absent" would prove nothing. Two first
writers are ordered too. Both may open or create the file, but only one gets the lock. Two
that create the same *folder* are not: the loser finds it there, and checks it like any other.

## Starting the host without `cmd.exe`

A host such as `claude` gets the successor prompt as an argument. On Windows, npm installs a
**batch file** for it, `claude.cmd`, a list of commands. Windows does not run a `.cmd` or `.bat`
itself. It starts the old command interpreter, `cmd.exe`, which reads the whole command line
again by its own rules.

The aim here is that a prompt arrives unchanged or the host does not start, so portula **fails
closed**: it refuses a batch file. The cost is that someone who installed only `claude.cmd` must
install the native `claude.exe` first. The alternative, quoting for `cmd.exe` as well, would
have to survive a second reading when the batch file passes its arguments on.

### What would happen to a prompt

Arguments are normally quoted for the program that receives them: a space puts the argument in
double quotes, and a quote inside it becomes `\"`. `cmd.exe` does not know `\"`. For it, *every*
quote switches between inside and outside. Outside, `&` starts a new command, unless a `^`
before it takes away its meaning. A `^` does the same to a quote, which then does not switch.
`%NAME%` is replaced by the value of that variable on both sides. No prompt below contains `^`.

| Prompt | Command line | `&` or `%` acts? |
| --- | --- | --- |
| `fix & ship` | `claude.cmd "fix & ship"` | no |
| `fix&ship` | `claude.cmd fix&ship` | yes |
| `say "fix & ship"` | `claude.cmd "say \"fix & ship\""` | yes |
| `show %PATH%` | `claude.cmd "show %PATH%"` | yes |

Count the quotes in the third row. The one before `say` switches to inside, the one before `fix`
back to outside. The `&` therefore ends the first command, and `ship` would be started as a
second one. A newline is worse: it ends the command wherever it stands, and a successor prompt
usually has several lines. This follows from the rules of `cmd.exe`. It was not reproduced on
Windows.

### What is looked up, and when

`find_executable` first looks for `claude.exe` in *every* folder of `PATH`, and only then for the
other endings. `is_batch_file` judges what it found by the ending of its name.

| Files on `PATH`, in order | Found | Host starts? |
| --- | --- | --- |
| `C:\Shims\claude.cmd`, `C:\Native\claude.exe` | `C:\Native\claude.exe` | yes |
| `C:\Shims\claude.cmd` | `C:\Shims\claude.cmd` | no |
| `C:\Shims\claude.bat` | `C:\Shims\claude.bat` | no |
| nothing | — | no |

The check comes before the baton, its generation, or its prompt changes, and is repeated because
`PATH` can change in between:

1. **Choosing a host.** Without `--host` or `--to`, a host with only a batch file is skipped,
   even with `--force`, and the reason is reported.
2. **`portula coord`.** The check comes before the store is created and before `--force-new`
   replaces a baton.
3. **`portula handoff --to`.** It comes before a conversation is created for the successor and
   before the generation grows.
4. **A start for an open baton.** It comes before the new session is created. An old session
   whose coordinator has exited is stopped first, so a refusal can cost an org chart that was
   still open in it.
5. **The loop in the pane.** It comes before the pending prompt is cleared, so `portula attach`
   can still deliver the prompt once `claude.exe` is there.

### When a batch file is allowed

`agr` gets fixed arguments. The loop uses `usage show --json` to read quota and
`usage probe --json` to refresh it. The user may set another command as `[coord].quota_cmd`.
A batch file may run if `cmd_exe_would_alter` finds zero control characters and none of the
following characters in its path or arguments.

`&` `|` `<` `>` `^` `%` `!` `"`

| System | Command | Decision |
| --- | --- | --- |
| Windows | `agr.cmd usage show --json` | allowed |
| Windows | `agr.cmd usage probe --json` | allowed |
| Windows | `C:\R&D\agr.cmd usage show --json` | refused |
| Windows | `agr.cmd usage a&b` | refused |
| Windows | `agr.exe usage a&b` | allowed |
| Linux | `agr.cmd usage a&b` | allowed |

The **working directory** is the folder Windows gives to the running command as its
current directory. A batch file may ask `cmd.exe` to start a program by name. The goal
is 0 implicit launches from the checkout. With 1 `node.exe` in the start folder and 0
programs in the prepared directory, the configured `PATH` can still supply Node to an
npm `agr.cmd` shim. Portula trades availability for that guarantee. A batch launch
requires a verified local directory and can fail on a redirected or shared profile.
Custom batch commands can use absolute paths to project files. Native quota executables
keep the caller-selected working directory. [Windows command search](https://learn.microsoft.com/en-us/windows/win32/api/processenv/nf-processenv-needcurrentdirectoryforexepatha)

1. Portula checks for a **UNC path**, a Windows network path such as
   `\\server\share\temp`. `cmd.exe` can discard a UNC working directory and use the Windows
   directory. A UNC or device path in `TEMP` prevents the batch launch. Portula asks Windows
   for the Local AppData known folder and requires a drive-letter path on a fixed local drive.
   `GetDriveTypeW` returns `3` for a fixed drive and `4` for a network drive, even when the
   network drive has a drive letter. [Windows drive types](https://learn.microsoft.com/en-us/windows/win32/api/fileapi/nf-fileapi-getdrivetypew)
   A substituted drive can also return `3` while hiding the ancestors above its target.
   Portula requests the volume GUID path, a drive-letter-independent name for the volume
   root. The drive root and GUID root must have the same filesystem identity (device and
   file identifier). If the lookup fails or the identifiers differ, the walk stops before
   accepting any permissions. [Volume mount point lookup](https://learn.microsoft.com/en-us/windows/win32/api/fileapi/nf-fileapi-getvolumenameforvolumemountpointw)
2. Portula checks every ancestor from the volume root through Local AppData. The
   **discretionary access control list** (DACL) describes which Windows identities may
   access an object. A grant of `0x40` (`FILE_DELETE_CHILD`) can let another user delete
   a child even if its own DACL is private. The checks therefore require trusted owners
   and rule out permissions that let other users replace an ancestor. The volume root
   may grant `0x4` (`FILE_ADD_SUBDIRECTORY`) for creating unrelated siblings. Portula
   also refuses reparse points (filesystem entries that can redirect a path) and scratch
   under a Git checkout. The trusted identities for ancestor owners are the current user,
   Windows System, the built-in Administrators group, and the Windows TrustedInstaller
   service. TrustedInstaller commonly owns the system volume root; trusting its owner SID
   does not exempt its DACL grants from the checks. Other identities' grants remain limited
   to the same read/traverse rights, plus `0x4` at the volume root. [Windows file access rights](https://learn.microsoft.com/en-us/windows/win32/fileio/file-access-rights-constants)
3. On the first invocation, Portula creates `portula-quota` under Local AppData with a
   user-only DACL. It compares both Local AppData and the scratch root with the process
   and coordinator start folders by filesystem identity. An 8.3 short name or a junction
   can spell the same directory differently and still match. It checks the root on every invocation, then creates and verifies a fresh,
   initially empty user-only working directory under it. A simple read uses 1 directory. A
   refresh that needs a probe uses 3 directories, for show, probe, and show again. After each
   invocation Portula tries to remove the directory. A later launch starts with a fresh one.

| Scenario | Batch launches |
| --- | --- |
| Local `TEMP`, verified Local AppData, quota refresh needs a probe | 3, each in its own directory |
| TrustedInstaller owns the volume root, with only read/traverse and `0x4` granted to other users | 1 for a single read, if all other checks pass |
| TrustedInstaller owns the volume root, but another user has `0x40` there | 0 |
| A substituted drive hides even 1 ancestor, or a start-folder alias identifies the scratch root | 0 |
| Local AppData is the current folder, or grants another user permission to create a subdirectory | 0 |
| An ancestor grants another user `FILE_DELETE_CHILD`, even with a private leaf | 0 |
| `TEMP` is UNC, even with a local scratch candidate | 0 |

There is no failure counter or history. Correcting the location or permissions lets the
next invocation check the path again. Portula assumes a trusted Windows installation,
trusted configured `PATH` entries and batch contents, and stable permissions against
other accounts. Existing privileged processes and processes of the same user are outside
the protection offered by the DACL checks.

Linux and macOS have no `cmd.exe`, so there the name of a file means nothing and the first
`claude` on `PATH` is used as before.

## Which process is above me?

An environment is inherited by every child, so it cannot tell the coordinator from an agent
that the coordinator started. The chain of parent processes can.

### Reused process IDs

A **PID** is a number that the system gives to a process and reuses after its end. On Linux a
process whose parent dies gets a new parent, so the recorded parent is alive. Windows keeps
the old number. It may by now belong to a stranger.

A **creation time** tells them apart. Windows records it in ticks of 100 nanoseconds. A parent
must not be newer than its child: a process created at tick 31 cannot have started one that
was created at tick 30. Equal times pass. All times are read again after the walk, and the
chain is cut at the first one that changed.

| Chain, as PID:creation time | Accepted PIDs |
| --- | --- |
| `300:30 → 200:20 → 100:10 → 0` | `300, 200, 100` |
| `300:30 → 200:30 → 100:10 → 0` | `300, 200, 100` |
| `300:30 → 200:31 → 100:10 → 0` | `300` |
| `300:30 → 200:20 → 300` | `300, 200` |

Checking only the PID would accept all of the third chain. A PID that was reused after the
child started belongs to a newer process, so a reuse stays hidden only within the same tick or
if the clock was set back.

### Reading a command line

On Linux, `/proc/<pid>/cmdline` holds the arguments of a process, each ended by a zero byte.
Windows stores 1 string for the whole command line in the **PEB**, the process environment
block, inside the memory of the process. portula follows 2 pointers to it, reads it, and lets
Windows split it into arguments. The string is **UTF-16**, 2 bytes for most characters. These
are the sizes for the same arguments:

| Arguments | As a Windows string | Linux bytes | Windows bytes |
| --- | --- | --- | --- |
| `codex.exe`, `resume` | `codex.exe resume` | 17 | 32 |
| `codex.exe`, `two words` | `codex.exe "two words"` | 20 | 42 |
| `codex.exe`, `λ😀` | `codex.exe λ😀` | 17 | 26 |

For the first row, Linux stores 9 + 1 + 6 + 1 = 17 bytes. The Windows string has
9 + 1 + 6 = 16 characters of 2 bytes, which is 32.

The two agree in what portula needs, an exact list of arguments or an empty list when it
cannot be read. They differ in 4 ways:

- Windows can report a *trailing empty argument*. The Linux reader drops it.
- The string's length field allows at most 65534 bytes. A longer claim is refused.
- The layout of the PEB depends on the processor. portula reads only a process of its own
  kind, x86 or x64, and any other gives an empty list.
- A process may rewrite its own command line. On Windows portula therefore also asks the
  system for the program file, and a native host must match by *that* name.

### From a chain to an answer

portula walks up to the loop that runs the baton, `_coord-run --name ops`, and counts the
agent hosts below it. One host is the coordinator, and a second was started by the first.

| Processes above the caller | Origin |
| --- | --- |
| `codex.exe → loop ops → 0` | `launched` |
| `powershell.exe → codex.exe → loop ops → 0` | `launched` |
| `claude.exe → powershell.exe → codex.exe → loop ops → 0` | `nested` |
| `codex.exe → node.exe codex.js → loop ops → 0` | `launched` |
| `codex.exe → loop other → 0` | `outside` |
| `powershell.exe → explorer.exe → 0` | `outside` |
| `powershell.exe → explorer.exe → gone` | `unknown` |
| `codex.exe → loop ops → gone` | `launched` |

The fourth row is one session: a script that starts the real program of the same name
directly. Linux recognizes such a pair by its terminal group, which Windows does not have.

`gone` is a parent that has already ended. Below it, "no loop above me" is not proven, so the
answer is `unknown`. The last row shows that a gap *above* the loop does no harm. `portula handoff`
refuses `nested` and `outside`, but not `unknown`, because a sandbox may hide the processes
of an honest coordinator.

### Ending the host on Windows

The loop also uses the chain in the other direction. A successor starts only when the old host is
gone. After a handoff or release, the host first has the grace window to leave by itself. If it
does, the loop ends nothing below it, on every system: after a handoff, what the host started can
go on beside the successor. After a release there is no successor, and the loop then stops the
session, which may also end processes that still use its pane. Only a host that stays is ended,
together with what is still below it.

| Host after the baton has left | Recorded as | Windows job action |
| --- | --- | --- |
| leaves within the grace window | `self-exit` | no job termination |
| stays | `supervisor-terminated` | terminate job |

Linux and macOS end a host that stays with process groups and signals, which [the baton
protocol](baton-protocol.md) explains. On Windows portula does not start the host in a process
group of its own, so it has no signal that would reach only the host. The Windows supervisor
instead creates a per-host **job object**, a kernel container that tracks its member processes
even after parent links change. The host starts with `CREATE_SUSPENDED`; portula assigns it to
the job and resumes its primary thread only after assignment. This prevents the host from
creating an untracked child before the job is in place.

The job enables `JOB_OBJECT_LIMIT_BREAKAWAY_OK`. A child created with
`CREATE_BREAKAWAY_FROM_JOB` is outside this job; `TerminateJobObject` ends every other member.
With host PID 456, ordinary child PID 457, and breakaway worker PID 458, the call ends 2
processes and leaves 1 worker. The worker survives even while its launcher is still alive.
Without the creation flag it inherits the job and ends with the host. The Windows stand-in
test requests this flag for its intentionally detached worker.

When the baton is read promptly, the normal path with the defaults takes about 0.5 + 5 = 5.5
seconds from handoff to job termination. A read may wait for the store, and one that fails is
repeated 0.5 seconds later. The host gets no further warning, and `handoff_terminate_seconds`
has no effect on Windows. If the kernel does not report the host gone after termination, the
loop waits up to 10 more seconds and fails instead of starting a second host beside it. Windows
does not restore console mode after killing the job. If `TerminateJobObject` itself fails, the
loop reports the error without starting a successor; job members may remain because the job
does not use kill-on-close.

The PID-tree helper still checks process creation times, but host supervision no longer calls it.
That walk could lose a detached worker when the worker's launcher remained alive; job membership
does not depend on that live parent chain. A host that exits by itself does not call
`TerminateJobObject`, so children can continue beside the successor as they do on POSIX.

The Windows detached CLI launch template is not implemented yet. The host job provides the
Win32 breakaway contract for a deliberate detached child. GitHub Actions run `53099983797`,
associated with PR head `9a48f4c723765c36a1169994fa6985d07a3f2d24`, passed native jobs
`164430588227` (Windows / Python 3.11) and `164430588193` (Windows / Python 3.15). Both
checked out PR merge commit `df95ac82dffef99e64e14d69bf17f3088015b103` and passed
`test_supervisor_spares_a_detached_worker_while_its_launcher_is_alive`; the test exercises
normal job assignment, resume and termination while a detached stand-in survives. That run
predates the cleanup-failure changes in this revision. The follow-up Actions run
  `53105438558` is associated with fixed code head `8d63f4c59032874111e1917847cc43b78f6cde04`
  and checked out merge commit `d00484a5378d123111869d6a7d35b930666f3c74`. Native jobs
  `164447471608` (Python 3.11) and `164447471303` (Python 3.15) passed the detached-worker
  regression. Suite jobs `164447471615` and `164447471659` passed the two injected cleanup
  tests. Nested-job assignment refusal, native `TerminateJobObject` failure, breakaway under an
  outer job's restrictions, and a Windows detached CLI launch remain untested.

## Scenarios

| Scenario | What happens |
| --- | --- |
| First start on Windows | Version gate, host check, store, start lock, 3 files, session, pane. Any failure stops the rest. |
| Two starts at once | One takes the start lock. The other waits up to 20 seconds, then finds `alive` and starts nothing. |
| The coordinator's pane dies, the chart stays open | The probe says `dead`. The next `coord` stops the session and starts a new one. |
| A pane is killed before it read its environment | Its snapshot file stays. The next start for that session deletes it under the start lock, so the new coordinator never gets the old environment. |
| A scanner holds a file that portula replaces | The replacement is retried for up to 1 second. Access denied is not retried, since waiting does not help. |
| Zellij is removed while a baton is active | `coord` and `attach` refuse. `portula tui` shows `—` and goes on. |
| The baton is released while the host runs | The host leaves, or the loop ends it after the grace window. Then the loop stops the session. The chart closes with it. |
| `claude.cmd` is all there is | The start or handoff is refused. The baton, its generation, and its prompt stay. |
| **Must not act:** `claude.exe` comes after `claude.cmd` on `PATH` | The `.exe` is started, and nothing is refused. |
| **Must not act:** another session has a similar name | It is not listed under the exact name, so it is neither reused nor stopped. |
| **Must not act:** a read before the first write | No folder, lock file, or store is created. |
| **Must not act:** a parent's PID belongs to a newer process | The walk stops below it, whatever that process is called. |
| **Must not act:** the baton has not changed, or cannot be read | The loop leaves the host alone and looks again after 0.5 seconds. |
| **Must not act:** the host leaves by itself in the grace window | The loop ends nothing below it. A worker that should have stopped can go on beside the successor. |
| **Must not act:** an older process has the host's PID as its parent | It is not ended, and neither is anything below it. |
| **Must not act:** an existing folder has other users' permissions | It is refused and left as it is. |

None of these keeps a history. After a failure, the next command starts from a new observation.

## Limits

| Assumption | How it fails | What bounds the damage |
| --- | --- | --- |
| No attackers | A process of the same user can write a launch record or rename itself to `codex.exe`. | Nothing. None of this separates one user's processes. |
| Zellij behaves as documented | A later release can start and take no keys, as 0.46.0 did, and still read as `alive`. | Nothing detects it. Only known versions are refused. |
| The listing is readable | An unexpected error leaves session state unknown. | Stop preserves the launch record until absence is confirmed. |
| A name stays with its session | A client outside portula can replace a session during a stop. | Portula serializes its own starts and host-exit stops with the per-baton lock and rechecks the generation before killing. |
| The socket pathname fits | Linux pathname sockets accept up to 107 bytes. The Windows limit is unknown. | The Linux Zellij backend checks the encoded path before launch. See the [measurements](mux-backend.md#lifecycle). |
| The key is pressed once | Two presses within a moment can close each other's chart. | The coordinator's pane is not touched. Press again. |
| Parents are still running | A desktop whose first process has ended answers `unknown` where Linux says `outside`. | `handoff` then relies on role, session ID, and generation. Whether it should refuse is open in [#86](https://github.com/xu-hao/portula/issues/86). |
| A program's name tells what it is | An `.exe` that itself starts a batch file with its arguments passes the check. | Nothing detects it. |
| A batch file stays in its working directory | A user-installed batch file can change directory or name an executable explicitly. | Portula controls the initial directory. The batch file and the programs on its `PATH` run with the user's permissions. |
| The scratch path can be verified on a fixed local drive | Local AppData is shared, missing, redirected or in a checkout, or `TEMP` is UNC. | Portula reports the failure and skips that batch launch. |
| A batch command releases the working directory | Windows can prevent removing a directory still in use. | Cleanup is best effort and every launch uses a fresh directory. |
| The clock is not set back | A real parent looks newer than its child. | The chain gets shorter, and the origin `unknown`. If the loop ends the host, such a child is spared. |
| One look finds everything below the host | When the loop ends a host on Windows, a process started after that look, or one that cannot be opened, is not ended. | The host itself is ended in any case, or the loop fails after 10 seconds instead of starting a second one. The rest goes on. |
| An ended host leaves the console usable | On Windows the loop does not restore the console after it ended a host. | Nothing. The next host may find modes switched on that the old one left. |
| Folders do not change while they are checked | A parent folder replaced between the check and its use redirects the path. | The lock file is checked again once it is open. Nothing covers the other paths fully. |
| Calls return | The budgets include the time spent in calls, but cannot interrupt a call that hangs. | The time limits of Zellij commands below. A file call has no limit. |

| Zellij command | Stopped after |
| --- | --- |
| `--version` | 10 seconds |
| Every other one whose output portula reads, and the start command | 30 seconds |
| `attach` | no limit |

### What still needs a run on Windows

The Windows workflow uses an installed wheel, verified Zellij 0.46.2, and native
console executables standing in for the hosts and routing tools. A native test
observes only values it supplied, such as a marker carried into the host
environment. The process inspection code reads the command line from the PEB
and derives origin from the live parent chain.

| Area | Automated check on Windows | Desktop or release check still needed |
| --- | --- | --- |
| ConPTY and keys | An attached pseudo-console client detaches twice while the same coordinator stays alive. | Physical `Ctrl+]` delivery in Windows Terminal and in the older console. Screen layout, resizing, colors and the org chart split. |
| Supervisor cleanup | Run `53099983797` passed the detached-worker test in Windows/Python 3.11 job `164430588227` and Windows/Python 3.15 job `164430588193`, associated with PR head `9a48f4c723765c36a1169994fa6985d07a3f2d24` and checking out merge commit `df95ac82dffef99e64e14d69bf17f3088015b103`. Follow-up run `53105438558` at code head `8d63f4c59032874111e1917847cc43b78f6cde04` passed native jobs `164447471608` and `164447471303` plus suite jobs `164447471615` and `164447471659`; both suite logs show the cleanup tests passing. | Nested-job assignment refusal, native `TerminateJobObject` failure, outer-job breakaway restrictions, and a Windows detached CLI launch. |
| Permissions | Inspect the state folder and an inheriting file for a single user ACE. A temporary second local user can read a control file and is denied access to the private folder and file. The [#105](https://github.com/xu-hao/portula/issues/105) check sets the token's default owner to Administrators and verifies that a SQLite file receives that owner. The [#107](https://github.com/xu-hao/portula/issues/107) check closes the last SQLite connection just before the write-ahead log's ACL is inspected, reproducing its disappearance at a known point. | Other file systems, account policies and profile layouts. |
| Reparse points | Create a directory junction and confirm the installed CLI refuses state through it. | Reparse tags used by file-sync providers. |
| Locks | One process holds a byte-range lock, a second process times out, and the second process acquires it after Windows terminates the first. | Long-running contention workloads. |
| Ending a host | Switch hosts, check the outgoing host and its child are gone, and verify the successor has a console. A detached-worker regression covers [#92](https://github.com/xu-hao/portula/issues/92). | Real hosts and their helpers. |
| Process inspection | Read a native stand-in's process identity and command line. A descendant of the hosted process reports its launched origin. Managed hook subprocesses use the installed wheel even if `PYTHONPATH` points to a different copy. | Origin from interactive desktop and launcher combinations. |
| Zellij | Start without attaching, reattach, release and stop. Separate cases exercise the start lock, failed listing, and a Windows socket path longer than 107 characters for [#85](https://github.com/xu-hao/portula/issues/85). | Limits of longer paths and other Zellij versions on Windows. |
| Batch files and executable lookup | Refuse a real `claude.cmd`. Quota checks use the volume GUID root with its trailing backslash when verifying private scratch. The [#88](https://github.com/xu-hao/portula/issues/88) native cases ran Git from `PATH` despite a repository-local `git.exe` sentinel, and ran a batch `agr.cmd` with a repository-local program sentinel from a private profile folder with its ACL on the runner. | npm installer shims finding Node, real hosts, additional profile layouts, substituted drives, and junctions on a real volume. macOS was not run for this change. |

See [Contributing](contributing.md#windows) for run commands and the location of
the verdicts. A test with an expected failure includes its issue number in the job
output. Unexpected passes fail the job so the issue and its marker can be reviewed.

## Checking this report

`python -m pytest tests/test_windows_report.py` runs the implementation and compares it with
the table of constants, the tables of calls and time limits, and the tables of versions, names,
probes, starts, key presses, attributes, grants, locks, passes, batch files, chains, command
lines, origins, and the ends of hosts and processes. Of the table of operations it checks only the names. It does
not check the running text, the scenarios, or the limits. Handoff and teardown are tested in
`tests/test_zellij_backend.py`, the loop in `tests/test_coord_supervisor.py`, and what a refused
batch file leaves unchanged in `tests/test_windows_batch_hosts.py`. Run
`python -m pytest -q tests/test_windows_batch_hosts.py` to check the batch launch table. The tests
record working directories for the handoff check and all 3 quota refresh launches and confirm
that unsafe ancestors and UNC `TEMP` produce 0 launches.
`tests/test_win32_files.py` checks the two Git discovery calls when `git.exe` is
on `PATH` and zero calls when only `git.cmd` is available there.
