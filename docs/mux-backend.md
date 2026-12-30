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
pane binding remains in the generated tmux configuration.

## The Zellij backend on native Windows

`select_mux_backend(platform)` returns the one multiplexer a platform uses:
`ZellijBackend` when `sys.platform` is `win32`, and `TmuxBackend` everywhere else,
MSYS2 and Cygwin Python included. Neither falls back to the other, and there is no
foreground mode. On Windows the objective is the same as above, refusing reuse and
stop of a session that is not provably the baton's own, with one more term: never
create state for a coordinator that cannot start. The cost is one extra
`zellij --version` subprocess per `coord` or `attach` command.

The backend assumes:

1. `zellij.exe` on `PATH` behaves as Zellij 0.44.0 documents its command line.
2. Only portula writes inside `<state-root>/zellij/`.
3. A session name that ends in a hash of the state root and baton name is not
   chosen by anything else.

### The version gate

`resolve_target` looks up `zellij.exe` on the caller's `PATH` with the Windows
search rules of `resolve_win_executable`, restricted to the `.EXE` extension, so a
`zellij.cmd` shim, a POSIX script, the current folder, and any `tmux` are never
used. It then parses the first `major.minor.patch` in `zellij --version` and
compares it as a tuple of integers with `(0, 44, 0)`. Tuple comparison matters:
`0.100.0` is newer than `0.44.0` although the string sorts lower, and `0.9.12` is
older although `9 > 4` as characters. A missing executable, an unreadable version,
and an older version each raise an error that names `zellij.exe >= 0.44.0` and
`PATH`. `portula coord` resolves its target before it creates the store or commits
a baton, so a refused start leaves no state directory behind.

| `zellij --version` | Parsed | Decision |
| --- | --- | --- |
| not on `PATH` | none | Refuse; nothing is created |
| `zellij 0.43.1` | `(0, 43, 1)` | Refuse: older than `(0, 44, 0)` |
| `zellij 0.9.12` | `(0, 9, 12)` | Refuse |
| `zellij 0.44.0` | `(0, 44, 0)` | Accept |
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
  resurrect, and replaces every default key binding.
- `layout.kdl` holds a one-line tab bar and the coordinator's pane with its
  command.
- `launch.json` is the launch record: the baton name in hex, the session name,
  the resolved state root, and a SHA-256 binding of the three.

Every command runs with `ZELLIJ_SOCKET_DIR` set to `<state-root>/zellij/sock`
and with the caller's `ZELLIJ`, `ZELLIJ_SESSION_NAME`, `ZELLIJ_PANE_ID`,
`ZELLIJ_CONFIG_DIR`, and `ZELLIJ_CONFIG_FILE` removed, so a caller that sits in
its own Zellij cannot redirect it.

A session is the baton's own when it is listed under exactly that name, the
launch record on disk equals the one recomputed for the target, and, if it has
terminal panes, at least one carries the session name in its title or command. A
probe costs one `list-sessions` call when the session is absent and two calls,
adding `action list-panes --json --state --command`, when it is present.

| Observation | State | Decision |
| --- | --- | --- |
| Name not listed | `absent` | May start |
| Listed, record matches, coordinator pane running | `alive` | Reattach; never start another |
| Listed, record matches, coordinator pane gone or exited | `dead` | Stop it, then start a replacement |
| Listed as exited (a saved entry) | `dead` | Stop deletes the entry |
| Listed, no matching launch record | `unknown` | Refuse reuse and stop |
| Listed, record matches, only unrelated panes | `unknown` | Refuse reuse and stop |
| Listed, panes cannot be read | `unknown` | Refuse to start a second session; stop is still allowed |
| `portula-ops-<hash>x` listed | `absent` | Another session; not touched |

### Lifecycle

`start` writes the three files, then runs
`zellij --config-dir <dir> --config <config.kdl> --layout <layout.kdl> attach
--create-background <session>`. It polls `list-panes` every 0.1 seconds until the
coordinator's pane appears. After 15 seconds without one it kills the session,
removes the three files, and raises. `attach` first requires an owned session,
refuses to run from inside that same session, rewrites `config.kdl` so that a
session from an earlier release gets current keys, and runs
`attach <session>` with the terminal's own input and output. The print-only plan
is one PowerShell line that clears the inherited selectors, sets
`ZELLIJ_SOCKET_DIR`, and calls the executable with every argument in single
quotes (a `'` inside is doubled). `update_status` renames the coordinator's tab
with `action rename-tab --tab-id <id>`; the tab bar then shows the baton, role,
repository, generation, host, an optional `saved chat not reopened` note, and the
key hints. `stop` checks ownership again, runs `kill-session <session>`, polls
the listing for up to 10 seconds until the name is gone (deleting a saved entry
if one is left), and only then removes that session's three files. Other
sessions' folders, the socket folder, and the rest of the state root are not
touched.

The batch `list_states` makes one listing call plus one pane query per owned
live session, and zero calls for an empty list. A missing or failing
`zellij.exe` makes every state `unknown`, which the TUI shows as `—`; the batch
never raises.

### Keys and the right-hand org chart

Zellij has no prefix key. The session therefore stays in Zellij's `locked` mode,
in which the only bound key is `Ctrl+]`; every other key, `Ctrl+o` included,
reaches the host. `Ctrl+]` enters a mode that holds portula's keys, and each of
them returns to `locked`:

| Keys | Action |
| --- | --- |
| `Ctrl+] d` | `Detach`: the session, the coordinator, and an open org chart keep running |
| `Ctrl+] o` | Toggle the org chart in a tiled pane on the right |
| `Ctrl+] Left`, `Ctrl+] Right` | Move the focus to the pane on that side |
| `Ctrl+] ;` | Move the focus to the other pane |
| `Ctrl+] Ctrl+]` | Send `Ctrl+]` to the pane |
| `Ctrl+] Esc` | Cancel |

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
coordinator's pane, does not touch it. On a permanent exit (`/exit` without a
handoff, or `portula handoff --release`) the coordinator loop stops the session
with the exact-name `kill-session` above, which closes the org pane too.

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

## Limits

The Zellij backend has been exercised only through an injected command runner
(`tests/test_zellij_backend.py`), not against a live `zellij.exe` on Windows. Its
command lines, KDL, and JSON field names follow Zellij's published 0.44
interface; a difference in a real build would surface as a failed start (the
readiness check stops the session) or as `unknown` states, not as a hijacked
session. The org pane's width relies on one resize step being about 5% of the
width; if Zellij refuses the resize, the pane stays at half. The focus moves to
the new pane for a moment before it returns. Two presses within that moment can
close each other's panes, leaving none. Ownership rests on the launch record,
which any process running as the same user can write; the socket folder and
hashed name bound accidents, not a same-user adversary. `kill-session` and the
listing that confirms it are separate commands, as on tmux.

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
tests/test_coord_tmux.py tests/test_coord_handoff.py
tests/test_conversation_resume.py tests/test_tui.py`. The version table, probe
states, call counts, timeouts, and key bindings above are asserted in
`tests/test_zellij_backend.py`.
