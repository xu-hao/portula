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
`list`, detached `start`, `attach_plan` and `attach`, `update_status`, and `stop`.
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

## Limits

The protocol isolates tmux behavior but supplies only a POSIX implementation
today. The batch listing treats an untagged session with a matching legacy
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
`python -m pytest -q tests/test_mux_backend.py tests/test_coord_tmux.py
tests/test_coord_handoff.py tests/test_conversation_resume.py tests/test_tui.py`.
