# CLI, state, and hooks

`portula` is a stdlib-only Python 3.11+ package (console command `portula`, no
third-party runtime dependencies). It needs Linux and `tmux`.

## Durable state

By default, every linked `git worktree` of a repository shares one SQLite store at
`<git-common-dir>/portula/portula.sqlite3`, anchored by
`<git-common-dir>/portula-project.json` and `<state_root>/store.json`. Outside a Git
repository, state defaults to `<cwd>/.portula/portula.sqlite3`, with local identity
`<cwd>/.portula/portula-project.json`.

Override the state root with `--state-dir PATH`, `PORTULA_STATE_DIR`, or `state_dir`
in the configuration (precedence: CLI flag > environment variable > configuration >
default). Symlinks (including those in a linked worktree's `gitdir:` and `commondir`
paths, in `GIT_DIR` or `GIT_COMMON_DIR` overrides, and in ancestors of the state
directory), unrelated non-empty directories, unclaimed databases, and stores belonging
to another project are rejected fail-closed. First use and store claiming serialize on
`store.lock` before the project identity lock, so concurrent initialization waits and
foreign projects cannot share an override. Read-only commands such as `portula status`
never create a missing store.

The store holds three tables:

- `coordinator_baton`: one row per workstream (`workstream`, `generation`, `host`,
  `session_id`, `launch_mode`, `status`, `pending_prompt`, `reason`, `previous_host`,
  `previous_session_id`, `last_handoff_at`, `created_at`, `updated_at`).
- `coordinator_handoffs`: the append-only handoff log of every `start`, `manual`,
  `low-credit`, and `attach-override` transition.
- `sessions`: host sessions recorded by the `session-start` hook (`host`,
  `session_id`, `role`, `status`), used to check who may hand off or release a baton
  and to release the outgoing coordinator's row on handoff. A baton leaving a
  coordinator session (handoff, release, or `--force-new` override) also records when
  in an internal `baton_released_at` column, which `portula status` does not show. A
  database from an older release gains the column in place on its first write, with
  every already released coordinator row marked.

### State from agrein

portula ignores coordinator state written by agrein 0.8.0 and earlier
(`<git-common-dir>/agrein/topology.sqlite3` or `.agrein/`). It never reads, imports,
changes, or deletes that store, and its tmux sockets (`portula-<hash>`) never collide
with agrein's. To move a running agrein coordinator, finish or release it with
`agrein handoff --release`, then start a new baton with `portula coord`; the new
workstream starts at generation 1.

## Configuration: `portula.toml` or `[tool.portula]`

Place an optional `portula.toml` at the repository root, or a `[tool.portula]` table
in the repository's `pyproject.toml`, or pass `--config PATH` (a `pyproject.toml`
path reads its `[tool.portula]` table). `portula.toml` takes precedence over
`[tool.portula]`; a `pyproject.toml` without `[tool.portula]` is ignored.

```toml
# Optional override (relative paths resolve from the configuration file's directory).
# state_dir = "/path/to/state"

[coord]
# Optional quota command (omit to auto-detect `agr usage show --json`; set `[]` to
# disable; relative paths resolve from the configuration file's directory).
# quota_cmd = ["agr", "usage", "show", "--json"]
host_priority = ["agy", "claude", "codex"]
low_headroom_pct = 10.0
min_target_headroom_pct = 25.0
cooldown_seconds = 1800
```

In `pyproject.toml` the same keys live under `[tool.portula]` and
`[tool.portula.coord]`. Unknown keys, invalid types, duplicate `host_priority`
entries, out-of-range percentages (`[0, 100]`), and negative cooldowns fail closed.

## Commands

All commands accept `--config PATH`, `--state-dir PATH`, `--now ISO_UTC`, and `--json`:

- `portula status [--json]` — summarize coordinator batons, active and historical
  sessions, and the handoff log without creating files.
- `portula config show [--json]` — show the resolved configuration path, state root,
  and `[coord]` settings.
- `portula coord [--host {agy,claude,codex}] [--workstream NAME] [--prompt TEXT] [--no-attach] [--force-new] [--json]` —
  start or re-attach a single-baton coordinator for `workstream` (default
  `default`) inside its isolated tmux session. Requires `tmux` on `PATH` (fails
  closed otherwise). Re-attaches when an active or pending baton exists (refusing
  a conflicting `--host` or `--prompt` unless `--force-new` is passed); otherwise
  selects the explicit `--host` or the healthiest host from `[coord].quota_cmd`,
  checks the host executable exists, and records a `coordinator_baton` row plus a
  `coordinator_handoffs` entry. It then starts the detached tmux session
  (killing any session left by a replaced or released baton) and attaches this
  terminal. `--no-attach` starts the session detached and prints the tmux attach
  command.
- `portula attach [--workstream NAME] [--no-loop] [--print-command] [--json]` —
  attach to the workstream's tmux session, recreating it from the persisted
  active or pending baton when it is not running. `--no-loop` applies when the
  session is recreated: the pane exits after the current TUI instead of switching
  across handoffs. `--print-command` prints
  `tmux -L <socket> attach-session -t =<session>` (the `=` makes tmux match the
  session name exactly, never a longer name it is a prefix of); `--json` also
  includes the host command the pane runs. Neither launches anything.
- `portula handoff (--check | --release | --to {agy,claude,codex} | --auto) [--workstream NAME] [--prompt TEXT | --prompt-file PATH] [--reason TEXT] [--expected-generation N] [--resume-session-id ID] [--pre-create] [--force] [--json]` —
  evaluate quota, cooldown, and hysteresis (`--check`, read-only), release the
  active baton cleanly (`--release`), or atomically transfer the baton (`--to`
  manually with no quota dependency, or `--auto` on low credit).
- `portula hook {session-start,pre-invocation} [--host {agy,claude,codex}]` — read a
  host hook payload on stdin and print host-native JSON (see below).

Errors print `portula: <message>` on stderr and exit `1`.

## Single-baton coordinator and automatic handoff

Running `claude`, `codex`, or `agy` directly continues to work normally with
manual handoffs. When you opt into `portula coord`, `portula.sqlite3` tracks one active baton per workstream in `coordinator_baton`
alongside an append-only `coordinator_handoffs` audit log. All baton writes run
inside `BEGIN IMMEDIATE` with compare-and-swap on `expected_generation` (and
caller `(host, session_id)` validation) so concurrent handoffs fail closed
without split-brain.

### Isolated tmux session

`portula coord` and `portula attach` run every coordinator TUI inside a dedicated
tmux server, never your own:

- **Socket:** `tmux -L portula-<hash>`, where `<hash>` is the first 12 hex digits
  of the SHA-256 of the resolved state root, so each repository gets its own
  server. Sessions are named `portula-<workstream>`; characters other than
  letters, digits, `_`, and `-` become `_` plus a short hash suffix.
- **Config:** `<state-root>/tmux.conf`, rewritten atomically on each launch
  (symlinks are refused; `~/.tmux.conf` is never read or written). It sets
  `tmux-256color` with RGB, extended keys (CSI u where tmux supports it), passthrough,
  focus events, clipboard, mouse, a 10 ms escape time, and 50 000 lines of
  history.
- **Session starts:** `portula coord` and `portula attach` that need to start a
  session take an exclusive lock on `<state-root>/coord-start.lock` (mode `0600`,
  symlinks refused, never deleted), so only one caller per state root starts a
  session at a time. A caller that cannot get the lock within 20 seconds exits
  with an error naming the file; retry it once the other call has finished.
  Attaching to a session that is already running does not take the lock.
- **Keys:** the prefix is `Ctrl+]` (`Ctrl+] d` detaches, `Ctrl+] Ctrl+]` sends a
  literal `Ctrl+]`), so an outer personal tmux keeps `Ctrl+B`. `TMUX` and
  `TMUX_PANE` are removed before running tmux, so `portula coord` and
  `portula attach` also work from inside another tmux session.
- **Status bar:** a top bar shows
  `[portula coord] <repo> · ws:<workstream> · gen:<N> · <host>` and
  `detach: Ctrl+] d`, updated each time the pane launches a host. `#` and `%`
  in repository or workstream names are escaped, so they render literally
  instead of expanding as tmux formats or dates.
- **Environment:** the pane receives the environment of the `portula coord` or
  `portula attach` call that starts its session (except `TMUX`, `TMUX_PANE`,
  `TERM*`, and host session IDs), even when the repository's tmux server is
  already running, so `claude`, `codex`, and `agy` resolve from the same `PATH`.
  It is handed over in a private (`0600`) file in the state root, which the pane
  deletes as it starts; values are never passed as tmux arguments, where other
  local users could read them.

The pane runs the internal `portula _coord-run` loop. When a host exits, the loop
re-reads `coordinator_baton`: if `baton.generation > attached_generation` and
`status != 'released'`, it updates the status bar, transitions
`pending_launch -> active` (clearing `pending_prompt`), and launches the successor
host in the same pane, whether or not a terminal is attached. If the generation
did not change (`/exit` without a handoff) or the baton was released, the loop
exits `0` and the tmux session closes, returning an attached terminal to its
shell. A later `portula attach` recreates the session from the persisted baton.
If the loop fails (for example, a host executable disappears), the pane shows
the error and waits for Enter before closing.

### Exported environment and host mechanics

Coordinator TUIs receive `PORTULA_COORD_MANAGED=1`, `PORTULA_BATON_WORKSTREAM`,
`PORTULA_BATON_GENERATION`, `PORTULA_ROLE=workstream-coordinator`,
`PORTULA_STATE_DIR`, and `PORTULA_HOST`. With these set, `portula hook session-start`
appends `portula coord: managed coordinator workstream=<ws> generation=<N>
host=<host>` to the session summary and, for Claude Code, also emits it as a
visible top-level `systemMessage`. Every baton launches with
`launch_mode = "tmux"`, except successors pre-created with `codex-queue` or
`agy-ls`.

- **Claude Code (`claude`):** launches with
  `claude --session-id <uuid> -n "portula coord (<workstream> · gen <N>)" [prompt]`
  and later resumes with `claude --resume <uuid> -n ...`, so the prompt box and
  the `/resume` picker show the managed coordinator. `--pre-create` is a no-op
  for Claude (`pre_created = false`) because the pane launches it directly.
- **Codex (`codex`):** launches via `codex [prompt]` or resumes an existing
  session via `codex resume <session_id> [prompt]`. With `--pre-create` and
  `--resume-session-id`, wakes the existing thread with
  `codex queue --thread <session_id> --message <prompt> --resume`.
- **Antigravity (`agy`):** launches interactively via `agy -i=<prompt>` (or
  `agy`) and re-attaches via `agy -r <session_id>` (appending `-i=<prompt>`
  when delivering a pending prompt). With `--pre-create` when
  `ANTIGRAVITY_LS_ADDRESS` and `ANTIGRAVITY_CSRF_TOKEN` are set in the
  environment, creates the conversation over local HTTP using stdlib
  `urllib.request` (`ConversationService.CreateConversation`).

### Optional quota integration

`portula` has no hard dependency on the optional agroute router. Explicit `portula coord --host`
and `portula handoff --to` never invoke a quota command. When `--auto`, `--check`,
or implicit host selection runs, `portula` invokes `[coord].quota_cmd` (or
auto-detected `agr usage show --json` when on `PATH`) and strictly validates
`agroute-usage-snapshot-v1`:

- The active host is low-credit when `eligible_as_host_native` is `false` or
  `effective_headroom_pct <= low_headroom_pct`, where `effective_headroom_pct`
  is `min(100 - used_pct)` across non-null `session_5h` and `weekly_7d` windows.
- Another host (`!= active_host`) is an eligible target when `enabled` is `true`,
  `rate_limited` is `false`, `cooldown_until` is `null`,
  `eligible_as_host_native` is `true`, and
  `effective_headroom_pct >= min_target_headroom_pct`, ranked by highest
  headroom then `host_priority`.
- `--auto` enforces `cooldown_seconds` against `last_handoff_at` (`--force`
  bypasses cooldown and hysteresis). When no target meets hysteresis, `--auto`
  returns a structured `no_eligible_target` result without releasing the active
  baton.

## Session hooks

The plugin registers `portula hook session-start` for Claude Code and Codex
(`hooks/hooks.json`) and `session-start` plus `pre-invocation` for Antigravity
(`hooks.json`). There are no tool-call hooks.

- **`session-start`** records the host session in `sessions` (role from
  `PORTULA_ROLE`, default `workstream-coordinator`) when the directory is a Git
  repository, a configuration file exists, a store already exists, or a state
  directory is set explicitly. It returns `portula: role=<role>` as session context
  and, inside a managed coordinator, appends `portula coord: managed coordinator
  workstream=<ws> generation=<N> host=<host>` (also shown to Claude Code users as a
  visible message). For Claude Code and Codex it appends `PORTULA_SESSION_ID` and
  `PORTULA_ROLE` to `CLAUDE_ENV_FILE` when the host provides one. A resumed
  coordinator session is marked active again, unless its baton has left it (it handed
  off, released, or was overridden) and it has not been handed the baton again: it then
  stays released, even after later coordinators have used the workstream. Recorded
  delegated roles are never promoted.
- **`pre-invocation`** (Antigravity only) re-injects the same context on the first
  invocation of a turn for known sessions, at most once per change, tracking what it
  sent in `<artifact-dir>/scratch/.portula_hook_state.json`.

The host is taken from `--host` or inferred from the payload, the recorded
sessions, and the environment. Hooks fail open: malformed input or any error prints
`{}` and exits `0`.
