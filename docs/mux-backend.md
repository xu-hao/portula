# The multiplexer boundary

## Objective and tradeoffs

The multiplexer boundary aims to minimize tmux subprocesses per read-only TUI poll,
measured in subprocess calls, while refusing reuse and stop when a session cannot be
identified as the requested baton's own. For four batons, one batch listing replaces
up to eight individual probe calls. The tradeoff is that the batch listing has less
ownership evidence for an untagged legacy session than a single probe, which can
inspect the pane's process. Mutating commands therefore use the single-session path.

The design assumes:

1. A state root names one private tmux socket. For example, two batons under one
   state root share one server but have distinct session names.
2. A session's `@portula-baton` or older `@portula-workstream` tag identifies its
   baton. For example, `ops` is tagged as UTF-8 hex `6f7073`.
3. tmux's session ID still identifies the observed session when a stop command
   follows its probe. For example, a stop uses `$1`, not the reusable name
   `portula-ops`.

## From a baton name to an observation

`MuxBackend` is the protocol for target resolution, a single `probe`, a batch
`list_states` (`list` remains as an alias), detached `start`, `attach_plan` and `attach`, `update_status`, and `stop`.
The protocol's `MuxTarget`, `MuxInstance`, and `MuxProbe` are frozen data classes:
the first names a destination, the second records an observed session ID and
ownership, and the third records one of `absent`, `alive`, `dead`, or `unknown`.
For example, an owned live `$1` session produces an `alive` probe with instance
`($1, dead=False, owned=True)`. A live session tagged for another baton produces
`unknown`; its diagnostic becomes the existing coordinator error. A missing tmux
executable makes target resolution fail before baton or session mutation.

`TmuxBackend` resolves `tmux` from the caller's `PATH` and uses
`tmux -L portula-<hash> -f <state-root>/tmux.conf`. It first considers the
current session name. For names that had a different 0.1.0 spelling, it selects
the old name only when the old session is provably owned. A single probe asks
`has-session` first because `display-message` can succeed with empty output for
a missing target on a populated server. If the session exists, it then asks
`display-message` for its dead flag, ID, pane PID, and tag. An untagged legacy
session falls back to checking that pane's command for the requested baton.

The query cost of a single probe is one tmux call when absent and two when
present. A batch listing makes one `list-sessions` call for any positive number
of batons, and zero when given no batons or when tmux is unavailable. Thus four
present batons take one call in the TUI versus eight calls if probed separately.
The batch result has no session IDs, so its `MuxProbe.instance` is empty.
These counts and states are checked in `tests/test_mux_backend.py`.

## Worked decisions

| Input | Observation | Decision |
| --- | --- | --- |
| `ops` has no session | `absent` after one `has-session` call | A coordinator may start a detached session after its baton checks and lock. A read-only TUI only displays `absent`. |
| `ops` has owned live `$1` | `alive` after two calls | Reattach to that session; do not start another. |
| `ops` has an owned dead pane | `dead` after two calls | Under the start lock, stop by `$1`, then start a replacement. |
| `portula-ops` is tagged for another baton | `unknown` | Refuse reuse and stop; the TUI displays `—`. |
| `tmux` is absent from `PATH` | No probe during resolution | Refuse `coord` and `attach`; a TUI batch displays `—`. |
| `attach --print-command` | A plan only | Return the same CLI JSON and command without starting or attaching. |
| `list` receives no baton names | No tmux call | Keep the empty TUI snapshot empty. |

The coordinator prepares tmux's config and writes its private environment
snapshot before calling the backend. A direct backend start prepares the config
itself. The backend sends `new-session` and the baton tag as one
tmux command sequence. `_coord-run` retains the `--tmux-socket` and
`--tmux-session` arguments, and the coordinator consumes the snapshot in its
pane. The backend's attach plan keeps a bare `tmux` executable name for display;
actual execution uses the resolved executable and strips inherited `TMUX` and
`TMUX_PANE`. Cyclic attaches are refused as described in
[the attachment report](tmux-attachment.md). The `@portula-org` right-hand
pane binding (`Ctrl+] o`) and split-orientation toggle (`Ctrl+] Space`, flipping
between `even-vertical` and `even-horizontal` at ~45% for `@portula-org` while
preserving active pane focus and acting as a no-op with one pane or no org pane)
remain in the generated tmux configuration and refresh on `portula attach`.

## The Zellij backend on native Windows

`select_mux_backend(platform)` returns `ZellijBackend` for `win32` and `TmuxBackend`
for every other platform, including MSYS2 and Cygwin. It defaults to `sys.platform`.
An explicit `win32` selection uses Windows executable lookup and prints PowerShell
attach commands on any host. Each platform requires its selected backend. On
Windows the objectives are zero reuse or stop
operations on unverified sessions and zero launch records discarded while a
session may still be live. The version check adds one `zellij --version` subprocess
per `coord` or `attach`. Ambiguous observations can delay cleanup and replacement.

The backend assumes:

1. `zellij.exe` on `PATH` behaves as Zellij 0.44.0 documents its command line,
   and a pane keeps the name portula gave it whatever its program prints.
2. Only portula writes inside `<state-root>/zellij/`.
3. A session name that ends in a hash of the state root and baton name is not
   chosen by anything else.
4. Zellij uses the contract-version-1 discovery directory and supplies its IPC
   identity to the coordinator pane on releases that generate session IDs.

### The version gate

`resolve_target` looks up `zellij.exe` on the caller's `PATH` with the Windows
search rules of `resolve_win_executable`, restricted to the `.EXE` extension, so a
`zellij.cmd` shim, a POSIX script, the current folder, and any `tmux` are never
used. It then parses the first `major.minor.patch` in `zellij --version` and
compares it as a tuple of integers with `(0, 44, 0)`. Tuple comparison matters:
`0.100.0` is newer than `0.44.0` although the string sorts lower, and `0.9.12` is
older although `9 > 4` as characters. A missing executable, an unreadable version,
and an older version each raise an error that names `zellij.exe >= 0.44.0` and
`PATH`. Exactly `0.46.0` is refused as well: it opens a floating setup screen
that takes the keys and blocks the org chart's split, and only 0.46.1 added the
`show_setup_screen` option that the generated configuration sets to `false`. Its
error recommends 0.44.x, 0.45.x, or 0.46.1 or newer. `portula coord` resolves its target before it creates the store or commits
a baton, so a refused start leaves no state directory behind.

| `zellij --version` | Parsed | Decision |
| --- | --- | --- |
| not on `PATH` | none | Refuse; nothing is created |
| `zellij 0.43.1` | `(0, 43, 1)` | Refuse: older than `(0, 44, 0)` |
| `zellij 0.9.12` | `(0, 9, 12)` | Refuse |
| `zellij 0.44.0` | `(0, 44, 0)` | Accept |
| `zellij 0.45.1` | `(0, 45, 1)` | Accept |
| `zellij 0.46.0` | `(0, 46, 0)` | Refuse: its setup screen cannot be turned off |
| `zellij 0.46.1` | `(0, 46, 1)` | Accept |
| `zellij 0.100.0-rc1` | `(0, 100, 0)` | Accept |
| `something else` | none | Refuse: no version reported |

### Names, files, and ownership

The session for baton `ops` is `portula-ops-<hash>`: the baton name with unsafe
characters replaced and cut to 24 characters, then the first 12 hex digits of the
SHA-256 of the resolved state root, a NUL, and the baton name. The hash makes the
name deterministic, different for two state roots, and never a prefix of another
baton's name; listings are compared by exact equality. Each session has its own
folder `<state-root>/zellij/<session>/` with three files, each written atomically
through `atomic_write`, which refuses symbolic links and, on Windows, junctions
and other reparse points in every path prefix:

- `config.kdl` sets `session_serialization false`, so Zellij saves nothing to
  resurrect, sets `show_setup_screen false`, and replaces every default key
  binding.
- `layout.kdl` defines a `default_tab_template` with the one-line borderless
  `zellij:tab-bar`, the coordinator's pane with its command, and two
  `exact_panes=3` `swap_tiled_layout` blocks (`top-bottom` and `side-by-side`).
- `launch.json` is the launch record: the baton name in hex, the session name,
  the resolved state root, and a SHA-256 binding of the three.

Every command runs with `ZELLIJ_SOCKET_DIR` set to `<state-root>/zellij/sock`
and with the caller's `ZELLIJ`, `ZELLIJ_SESSION_NAME`, `ZELLIJ_PANE_ID`,
`ZELLIJ_CONFIG_DIR`, and `ZELLIJ_CONFIG_FILE` removed, so a caller that sits in
its own Zellij cannot redirect it.

A session is the baton's own when it is listed under exactly that name, the
ownership fields in the launch record match those recomputed for the target, and, if it has
terminal panes, at least one is titled exactly `portula-coord:<session>` or
`portula-org:<session>`, the names the layout and the org key give their panes.
Only the title is compared. A pane's command is never read, because it holds the
host's prompt and the repository's path, which may contain any text: a prompt
that mentions `portula-org:<session>`, or a repository under a folder named
`_org-pane`, leaves the coordinator's pane the coordinator's pane. A
probe costs one `list-sessions` call when the session is absent and two calls,
adding `action list-panes --json --state --command`, when it is present.
When the listing omits the exact name, portula checks
`<state-root>/zellij/sock/contract_version_1/<ipc_name>`. The launch record
stores the display name for 0.44 and 0.45. Starting with the supported 0.46
releases, the coordinator pane records the `ZELLIJ_SESSION_ID` that its server
supplies. This can also be the display name if Zellij fell back to name-based
registration. The snapshot excludes the caller’s ID so it cannot replace the
pane’s own ID. If the pane never recorded its identity, or an older launch
record lacks it, an omitted session stays `unknown`. On Unix this is the socket
Zellij uses to contact the server. On Windows it is a discovery marker, a file
holding the server's process ID. Zellij 0.44.0 can remove an unreadable marker
while the server's named pipe, the endpoint clients use to talk to that server,
is still live. For a missing marker on Windows, portula checks the pipe by
prefixing the marker path with `\\.\pipe\`. It also checks the
`-reply` endpoint used by paired pipes. Each `WaitNamedPipeW` call requests a
1 ms wait and opens no connection. A successful wait or error 121
(`ERROR_SEM_TIMEOUT`, the pipe had no available instance during the wait)
counts as present. Error 2 (`ERROR_FILE_NOT_FOUND`) counts as missing. Any
other error preserves uncertainty, including error 5 (`ERROR_ACCESS_DENIED`).

| Observation | State | Decision |
| --- | --- | --- |
| Name omitted and Unix socket missing | `absent` | May clean up and start |
| Name omitted but socket or marker remains or cannot be checked | `unknown` | Keep the launch record and refuse replacement |
| Windows name omitted, marker missing, pipe available or busy | `unknown` | Keep the launch record and refuse replacement |
| Windows name omitted, marker missing, pipe check denied | `unknown` | Keep the launch record and report the error |
| Windows name omitted, marker and pipe both missing | `absent` | May clean up and start, including on a first launch |
| Listed, record matches, coordinator pane running | `alive` | Reattach; never start another |
| Listed, record matches, coordinator pane gone or exited | `dead` | Stop it, then start a replacement |
| Listed as exited (a saved entry) | `dead` | Stop deletes the entry |
| Listed, no matching launch record | `unknown` | Refuse reuse and stop |
| Listed, record matches, only unrelated panes | `unknown` | Refuse reuse and stop |
| Listed, panes cannot be read | `unknown` | Refuse to start a second session; stop is still allowed |
| `portula-ops-<hash>x` listed | `absent` | Another session; not touched |

### Lifecycle

On Linux the complete socket pathname is
`<state-root>/zellij/sock/contract_version_1/<ipc_name>`. Count its filesystem
bytes, including separators. A Linux pathname socket needs a terminating zero
in its 108-byte address field, leaving 107 bytes for the path. A local bind
probe accepted 104 and 107 bytes and rejected 108 and 120. With Zellij 0.44.0
on Linux, sessions at both accepted lengths started, reported a live pane, and
stopped. At the two longer lengths portula reports the measured byte count and
limit before launching. A shorter state directory leaves more room for the
session name. The 0.44.0 display name for baton `ops` is 24 ASCII bytes
(8 for `portula-`, 3 for `ops`, 1 separator and 12 hash digits). In 0.46.2
the generated ID is 12 hexadecimal digits. With a 92-byte directory prefix
including its final separator, the old layout needs 116 bytes and the new one
needs 104. Preflight uses the detected version. If the session index fails and
Zellij falls back to a longer display name, the launch itself may fail.
The boundary cases run in `tests/test_zellij_backend.py`.
Native Windows and macOS were not run. The Windows socket limit is unknown.
The pathname length check applies only when using the Linux Zellij backend.

`start` writes the three files, then runs
`zellij --config-dir <dir> --config <config.kdl> --layout <layout.kdl> attach
--create-background <session>`. This one command gets the null device as its
input and a temporary file in the session's folder as its output, never a pipe:
Zellij 0.44.0 to 0.45.1 on Windows start the server with the client's own
handles, so a pipe would stay open for the session's lifetime and reading it to
its end would never return. The last 4096 bytes of the file become the error
text, and the file is removed (by `stop` if a server still holds it open). The
start then polls `list-panes` every 0.1 seconds until the coordinator's pane
appears. After 15 seconds without one it kills the session and uses the same
absence checks as `stop` before removing the three files. If the session survives,
the files stay so that a retry still recognizes and stops it. `attach` first requires an owned session,
refuses to run from inside that same session, rewrites `config.kdl` so that a
session from an earlier release gets current keys, and runs
`attach <session>` with the terminal's own input and output. The print-only plan
is one PowerShell line that clears the inherited selectors, sets
`ZELLIJ_SOCKET_DIR`, and calls the executable with every argument in single
quotes (a `'` inside is doubled). `update_status` renames the coordinator's tab
with `action rename-tab --tab-id <id>`; the tab bar then shows the baton, role,
repository, generation, host, an optional `saved chat not reopened` note, and the
key hints. `stop` checks ownership again and runs `kill-session <session>`.
The polling deadline is 10 seconds after that command returns. If a listing
shows a saved entry, portula deletes it and lists again to confirm absence.
Each command has its own 30-second timeout, including the post-delete listing,
so an in-flight command can carry the operation past the polling deadline.
Zellij reports an empty listing with exit code 1 and the diagnostic
`No active zellij sessions found.`. Before removing the three files, portula
also needs the Unix socket or both the Windows marker and pipe to be missing. With Zellij
0.44.0 on Linux, removing access to one live socket produced the empty-list
diagnostic. Portula kept the launch record. A retry after restoring access
stopped the session. In the injected Windows regression, one ignored kill was
followed by a listing that removed the marker and omitted the session. The
live pipe kept the result `unknown`, kept the same launch record, and blocked
replacement. Once the pipe and session were gone, a retry started the next
baton generation. A failed listing also leaves ownership
intact and surfaces the error. If a kill from inside the pane ends its caller,
the files survive until a subsequent stop confirms absence or a new launch
writes them. Other sessions' folders, the socket folder, and the rest of the
state root are left alone.

The batch `list_states` makes one listing call plus one pane query per owned
live session, and zero calls for an empty list. A missing or failing
`zellij.exe` makes every state `unknown`, which the TUI shows as `—`; the batch
never raises.

### Keys and the right-hand org chart

Zellij has no prefix key. The session therefore stays in Zellij's `locked` mode,
in which the only bound key is `Ctrl+]`; every other key, `Ctrl+o` included,
reaches the host. `Ctrl+]` enters a mode that holds portula's keys, and each of
them returns to `locked`. `Ctrl+]` is bound twice, as `"Ctrl ]"` and as the byte
`"\u{1d}"`: a terminal with the kitty keyboard protocol reports the first, and
every other terminal sends the second, which `"Ctrl ]"` alone does not match.
Zellij has no binding for "any other key", so the letters, digits, `Enter`,
`Tab`, `Backspace`, `Up`, and `Down` are bound to leave the mode without
doing anything, as an unbound key after the tmux prefix does:

| Keys | Action |
| --- | --- |
| `Ctrl+] d` | `Detach`: the session, the coordinator, and an open org chart keep running |
| `Ctrl+] o` | Toggle the org chart in a tiled pane on the right |
| `Ctrl+] Space` | `NextSwapLayout`: toggle an open org-chart split between side-by-side and top/bottom (safe no-op when only the coordinator pane is open) |
| `Ctrl+] Left`, `Ctrl+] Right` | Move the focus to the pane on that side |
| `Ctrl+] ;` | Move the focus to the other pane |
| `Ctrl+] Ctrl+]` | Send `Ctrl+]` to the pane |
| `Ctrl+] Esc` | Cancel |

In Zellij, `layout.kdl` wraps the tab in `default_tab_template` (preserving the
one-line `borderless=true` `zellij:tab-bar` plugin pane across layout swaps) and
defines two `swap_tiled_layout` blocks constrained to `exact_panes=3` (the
`tab-bar` plugin pane plus the coordinator and org panes): `top-bottom`
(`split_direction="horizontal"`, 55%/45%) first, then `side-by-side`
(`split_direction="vertical"`, 55%/45%). With only the coordinator pane open
(2 total panes including `tab-bar`), neither swap layout matches, so
`Ctrl+] Space` is a safe no-op and returns to `locked` mode. With the org pane
open side-by-side, the first `Ctrl+] Space` switches immediately to `top-bottom`
and the next switches back to `side-by-side`.

Zellij 0.44 can neither run a key's command without opening a pane nor open a
tiled pane without focusing it, and only floating panes take a width. So
`Ctrl+] o` always opens a pane to the right (`direction "Right"`,
`close_on_exit true`) that runs the internal `portula _org-pane`, and that
command decides what the key meant:

1. It lists the session's panes. If another org pane is open, it closes that
   pane and exits; its own pane closes with it. The chart is now off.
2. Otherwise it shrinks its own pane by one resize step, from the default half
   of the width to about 45%, returns the focus to the coordinator on the left,
   and runs `portula tui --state-dir <root>`.
3. `q` ends `portula tui` with status 0 and the pane closes. If Textual is not
   installed, `portula tui` exits with 2; the pane then prints `portula org` and
   waits for Enter.

With zero org panes a press leaves one; with one, a press leaves zero. A second
chart is never stacked, and nothing floats. The org pane is a sibling of the
coordinator's pane, so a handoff, which restarts only the host inside the
coordinator's pane, does not touch it. After `portula handoff --release` the
coordinator loop notices the release and
[ends the host within seconds](baton-protocol.md#ending-the-host-whose-baton-has-left);
only with `portula attach --no-loop` do the session, the org chart, and the session's
files stay until the host exits by itself. When the host has ended after a release, or
exited without a handoff (`/exit`), the loop stops the session with the exact-name
`kill-session` above, which closes the org pane too. The files are removed after
confirmed absence. If stop fails, the loop releases the lock and `_coord-run`
prints the diagnostic and exits with status 1. In an interactive pane it first
waits for Enter so the diagnostic can be read.

### Coordinator wiring

`_coord-run` receives `--mux-backend zellij --mux-session <session>` and checks
the session against the state root; the tmux flags `--tmux-socket` and
`--tmux-session` are unchanged. Batons started in a Zellij pane record
`launch_mode = "zellij"`. A store created before this mode existed has a `CHECK`
constraint that rejects it, and SQLite cannot alter a constraint, so the first
write moves every `coordinator_baton` row into a table with the current
constraint inside the same transaction; reads never change the file. On Windows
the per-baton session-start lock is an exclusive `LockFileEx` lock on byte 0 of
the same never-unlinked lock file, with the same 20 second timeout. JSON results
carry the session under `mux` (with `backend: "zellij"`) on Windows and under
`tmux`, unchanged, on POSIX.

### Host programs and batch files

The host in the pane gets the successor prompt as an argument. The objective here is
that a prompt reaches the host unchanged or the host does not start: zero prompts
through `cmd.exe`. The cost is that a host installed only as a script, as npm
does with `claude.cmd`, is refused until its native `.exe` is installed.

A *batch file* is a `.cmd` or `.bat`. Windows does not run one itself: it starts
`cmd.exe`, which reads the whole command line again under its own rules. Outside double
quotes, `&` and `|` separate commands and `^` escapes the next character. Inside or
outside them, `%PATH%` is replaced by the variable's value and a newline ends the command.

An argument with a space is passed in double quotes, so the `&` in the prompt
`fix it & del notes.txt` does nothing. A quote inside the prompt undoes that. The
prompt `say "fix & del notes.txt"` is passed as

```text
"say \"fix & del notes.txt\""
```

The backslash marks an inner quote for the C runtime, but `cmd.exe` does not know that
rule: every `"` switches quoting on or off. The first turns it on and the second, before
`fix`, turns it off, so the `&` is outside quotes and `del notes.txt` begins a second
command.

On `win32`, `find_executable` therefore looks for `<host>.exe` in every `PATH` folder
first and only then in `PATHEXT` order. If what it finds is a batch file, portula
refuses with an error that names the file and asks for the native `.exe`:

| `PATH` holds, in order | Decision for `claude` |
| --- | --- |
| `C:\Shims\claude.cmd`, `C:\Native\claude.exe` | Run `C:\Native\claude.exe` |
| `C:\Shims\claude.cmd` only | Refuse, naming `C:\Shims\claude.cmd` |
| neither | The existing "not found on PATH" error |
| anything, on Linux or macOS | Unchanged: the first `claude` on `PATH` |

The check runs before anything would be lost:

| Command | When it refuses | What stays as it was |
| --- | --- | --- |
| `portula coord`, new or `--force-new` | Before the store is created or a baton written | No state directory; an open baton keeps its generation and prompt |
| `portula coord` or `portula attach` on an open baton | Before a session starts | The baton and its pending prompt. A running session is re-attached without this check; one whose coordinator has exited is stopped before the refusal |
| `portula handoff --to` | Before a pre-create or the handoff is committed | The baton stays with its holder |
| `portula handoff --auto`, `--check`, and `coord` without `--host` | The host is skipped and the error above is its reason; `--force` does not override this | With no other host, `no_eligible_target`, or an error from `coord` |
| The host loop in the pane, also when it starts a successor after a handoff | Before the pending prompt is cleared | The prompt. The pane shows the error and waits for Enter; once it is closed and the `.exe` is there, the next `portula attach` delivers the prompt |

The other programs portula starts on Windows follow the same rule:

| Program | Text from outside in its arguments | Rule |
| --- | --- | --- |
| `codex --help`, `codex queue` | The prompt, for `queue` | Refused as a batch file, like the host |
| `zellij.exe` | Folder names; the tab title, with the repository name | Only a `.exe` is ever looked up |
| Pane commands | Folder names | They run `sys.executable`, the native Python |
| `agr` | None: always `usage show --json` or `usage probe --json` | An allowed batch file starts in a fresh private directory under the verified Portula scratch root |
| `[coord].quota_cmd` | Only what the user configured | A batch file needs the same scratch root and is refused if its path or an argument contains a character listed below |
| `howhard` | Never started, only looked up | A batch file is allowed |
| `git` | The repository path | Finds `git.exe` on `PATH` and starts it by absolute path |

Those characters are `&`, `|`, `<`, `>`, `^`, `%`, `!`, `"`, and control characters.
`tests/test_windows_batch_hosts.py` asserts the lookup, each refusal with the state
before and after it, the prompt example above, and the rule for `agr` and `quota_cmd`.

The scratch root is `portula-quota` in Windows' Local AppData known folder on a fixed local
drive. The drive letter must identify the volume root. A substituted drive
pointing into a subdirectory fails this check. Portula compares the current and scratch
directories by filesystem identity, including short names and junction aliases. Portula verifies the root and its ancestors and refuses to use a Git checkout or the
current directory. It refuses batch launches when it cannot verify those permissions or when
`TEMP` is a UNC network path. `cmd.exe` can discard a UNC working directory. See the
[Windows batch launch report](windows-and-mux-backend.md#when-a-batch-file-is-allowed).
Windows TrustedInstaller is accepted as an ancestor owner; its ownership does not relax
the restrictions on ACL grants.

## Limits

On Windows, the installed CLI reports the repository root when started in a
child folder containing a sentinel `git.exe`. The sentinel stays unused.
A batch `agr.cmd` obtains a quota snapshot from a helper on `PATH` while a
repository-local helper stays unused. This case uses private scratch under a
disposable profile folder with the runner's ACL. A separate case refuses
`claude.cmd` before creating state. Another places `agr.cmd` in a path
containing `&` and checks that refresh reports `agr_refused`.
Real hosts, npm installer shims finding Node, additional profile layouts,
substituted drives and junctions in the scratch path still need native coverage.
macOS was not run for this change.

Only the file name is judged, so a
native `.exe` that itself starts a batch file with its arguments (as some shim
generators produce) is not detected, and nothing bounds that case. A handoff judges the
`PATH` of the terminal that runs it; if the pane has another `PATH`, the check in the
host loop still stops the launch and keeps the prompt. By then the baton has moved, so
the outgoing host has already left or been ended by the pane, as after [any
handoff](baton-protocol.md#ending-the-host-whose-baton-has-left). On Windows it does not restore the console mode of a host it
ended, so that error can be hard to read, and `Enter` may not close the pane (not verified). Only a
handoff to `codex` with `--pre-create` checks that the host is installed; for the others
a missing one is reported in the pane. Linux tests also exercise injected process launches.

The Zellij backend has been exercised through an injected command runner
(`tests/test_zellij_backend.py`) and tested on Linux builds of Zellij 0.44.0, 0.45.1,
0.46.1 and 0.46.2 with stand-in hosts. Windows CI exercises the installed wheel's
coordinator lifecycle with Zellij 0.46.2 and stand-ins on Windows Server 2025. See
the [Windows report](windows-and-mux-backend.md#what-still-needs-a-run-on-windows)
for the remaining checks. A difference in a real
build is not always a clean failure: the 0.46 setup screen left a session that
started and read `alive` while its keys did nothing, which is why 0.46.0 is
refused and the option is set. A later release can change behavior in the same
way, and nothing here detects that. The org pane's width relies on one resize
step being about 5% of the width; if Zellij refuses the resize, the pane stays
at half. The focus moves to the new pane for a moment before it returns. Presses
within that moment race: two can close each other's panes, leaving none, and
three about 0.1 seconds apart have left one chart far narrower than 45%.
Punctuation, capitals, and `Ctrl` combinations other than `Ctrl+]` are not bound
after the prefix: such a key is swallowed and the key mode stays on until `Esc`
or a bound key, and nothing on screen shows the mode. Because Zellij loads
`layout.kdl` only when a session is created, sessions started before
`swap_tiled_layout` was added pick up the `Ctrl+] Space` binding on `portula attach`
but only gain the custom `top-bottom` / `side-by-side` swap layouts when
recreated; closing an org pane while in the `side-by-side` swap layout and
reopening it with `Ctrl+] o` can also take one extra `Ctrl+] Space` before
flipping to `top-bottom` because Zellij marks a resized layout damaged.
Ownership rests on the
launch record, which any process running as the same user can write; the socket
folder and hashed name bound accidents, not a same-user adversary. Zellij kills a
session by name, and the launch record is the same for every start of a baton, so
a session re-created under the name between the ownership check and the kill
would be killed. tmux does not have this gap: it kills by a session ID that is
never reused. Both replacement and host-exit cleanup take the same
per-baton start lock. Under that lock, the exiting loop reads the baton again.
If the host for generation 1 exits after a handoff to generation 2 and that
baton is still released, the loop stops the session and its org pane. If the
baton has a newer active generation, the loop skips the kill to protect a
replacement. An external Zellij client can still replace a session without
taking portula's lock. The check for an omitted session assumes Zellij's
contract-version-1 discovery path. Windows pipe naming and wait results were
tested through injected Win32 calls on Linux. On Windows, host-exit cleanup waits for the replacement start lock to be released
before stopping the session. Other start/stop interleavings, PowerShell attachment
and the Windows socket limit remain unverified. macOS was not run. The printed PowerShell attach line leaves
`ZELLIJ_SOCKET_DIR` set, and the inherited Zellij variables cleared, in the shell
that runs it.

The protocol isolates multiplexer behavior behind two implementations. The batch
listing treats an untagged session with a matching legacy
name as owned because the one listing does not include a pane PID; commands
that reuse or stop it still use the stronger single probe. Status updates rely
on the coordinator's previously resolved target and do not make a fresh
ownership probe. A session can exit
between two probe calls, in which case the probe reports `absent`. A server can
change between a probe and an attach; there is no transaction spanning those
tmux commands. The attach cycle check also reads a snapshot of panes and
clients, so concurrent changes can make it stale. The private socket,
ownership check, session-ID stop, and per-baton start lock bound these races,
but cannot make an external tmux server fully transactional.
There is no configured limit on the number of batons in a batch; tmux output
and parsing memory grow with the number of sessions. There is no history or
statistical threshold: a dead pane is reported on the next poll and a healthy
replacement on the poll after it starts. An empty store is the cold start.

Run the focused checks with
`python -m pytest -q tests/test_mux_backend.py tests/test_zellij_backend.py
tests/test_win32_files.py tests/test_windows_batch_hosts.py tests/test_coord_tmux.py tests/test_coord_handoff.py
tests/test_conversation_resume.py tests/test_tui.py`. The version table, probe
states, call counts, timeouts, and key bindings above are asserted in
`tests/test_zellij_backend.py`.
