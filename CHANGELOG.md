# Changelog

## Unreleased

### Added

- Multi-layer coordinator and worker hierarchy tracking across workstreams, hooks, and
  `portula org` (#20):
  - Expand `ROLES` with `portfolio-coordinator` and `project-coordinator` (in
    `DELEGATED_ROLES`, keeping `workstream-coordinator` exclusive to `portula coord`
    batons) and migrate existing 0.1.0/0.2.0 `sessions` and `coordinator_baton` SQLite
    tables in place on first write without losing rows or `baton_released_at`.
  - Add `portula coord --parent WORKSTREAM` (`coordinator_baton.parent_workstream`) with
    re-attach conflict checks and self-parent/cycle rejection.
  - Add the cycle-checked `org_nodes` SQLite table synchronized automatically with
    workstream batons (`ws:<workstream>`) and populated by `portula hook session-start`
    for tracked Claude Code (`agent_id`) and Antigravity (`parentConversationId` /
    `rootConversationId`) subagents plus delegated `PORTULA_ROLE` sessions without
    altering batons or creating unsolicited stores.
  - Add read-only `portula org` (`tree`, `mobile` with configurable `--width >= 28` for
    zero-wrap fenced blocks on phone screens such as Claude Mobile, `markdown`,
    `mermaid`, and `json`) alongside `portula org register`, `portula org update`,
    `portula org done`, and `org_nodes` summaries in `portula status`.

- Add `portula tui [--workstream NAME] [--refresh-interval SECONDS]`, an interactive,
  read-only terminal view of the org chart and the workstream batons (#21):
  - The org chart is a tree-indented table of every layer with a detail pane; the
    batons view (`v` or `Tab`) lists each workstream's state, parent, host, generation,
    tmux session, start folder, and handoff count.
  - `Enter` opens everything about the selected node (ancestors, children, baton) or
    workstream (the whole handoff log), kept current while open; `m` previews the
    `mobile` and `mermaid` renderings; `h` shows history; `w`, `f`, and `o` filter by
    workstream, role, and host; `r` reads now; `?` lists the keys.
  - The store and tmux are read off the keyboard loop, rows change in place without
    moving the cursor or the scroll position, and a missing store is never created.

### Changed

- portula now depends on `textual>=8.2,<9`, which only `portula tui` imports: every
  other command and the hooks still run on the standard library alone, and without
  Textual `portula tui` says what is missing and exits `2` (#21).
- The sdist and wheel use `flit_core`. A clean Git checkout produces files with mode
  0644 and executable scripts with mode 0755, including under umask 077. The release
  check compares archive paths, modes, and symlink targets with the Git index. It
  rejects unexpected permissions (including special bits) and untracked files in the
  sdist or wheel package. Generated distribution metadata is allowed. The sdist drops
  `MANIFEST.in`, `setup.cfg`, and `src/portula.egg-info/`, and preserves `CLAUDE.md` as
  a symlink to `AGENTS.md`. The wheel drops `top_level.txt` (#15).

## 0.2.0 (2026-12-19)

### Changed

- **Breaking:** one workstream can span several repositories. portula keeps one private
  store for the user, `${XDG_STATE_HOME:-~/.local/state}/portula/`, instead of one in
  each repository, so `coord`, `attach`, `handoff`, and `status` act on the same batons
  from any folder (#7).
  - Without `--workstream`, the name is the repository's name instead of `default`, or a
    coordinator's own workstream inside its session. portula asks for a name outside a
    repository and when the name is taken by a workstream started elsewhere.
  - The start folder is recorded with the baton (`start_dir` and `start_repository` in
    JSON), and every holder starts there. If it is gone, portula reports it and starts
    nothing.
  - Settings come from `${XDG_CONFIG_HOME:-~/.config}/portula/portula.toml`, or from
    `--config`. A repository's `portula.toml` or `[tool.portula]` is reported but no
    longer read.
  - One tmux server runs every workstream. The status bar shows the workstream first.
  - The `session-start` hook treats only the session that `portula coord` launched as the
    coordinator, also after `/clear` or `/new`. An agent that the coordinator starts
    inherits its environment but is not a coordinator, and cannot hand off or release the
    baton. Agents are recognized by the program names `claude`, `codex`, and `agy`, so a
    launcher that uses another name, or a host that starts a worker under its own name,
    can be misread. Ordinary sessions are not recorded and get no context.
  - Codex coordinators run with `--no-daemon`, where that Codex has it, because Codex's
    shared background server mixes the environments of different terminals.
    `portula handoff --to codex --pre-create` then leaves the prompt to the pane instead of
    using `codex queue`, which needs that server.
  - A process that has a coordinator's environment but does not run in its pane cannot hand
    off or release the baton.
  - State from portula 0.1.0 is not imported or changed. While a repository's old store
    holds an open baton, portula prints the command that releases it.
  - The quota command for `portula handoff --check` and `--auto` runs in the workstream's
    start folder instead of the current one.
- Concurrent `portula coord` calls for one workstream start one coordinator and re-attach
  the others, and starting one workstream no longer waits for another.
- `portula coord --force-new` replaces a damaged workstream record without touching other
  workstreams.
- `portula status --json` adds `damaged_workstreams` and `notices`, and
  `portula config show --json` adds `ignored_config_path`.

### Fixed

- `portula attach` reopens the coordinator's own conversation on Codex and Antigravity, as it
  already did on Claude Code, and the latest one after `/new`, `/clear`, or a resume (#9).
  - The `session-start` hook records the conversation with the baton. It never records a
    helper agent's or a nested session's. Codex runs the hook only after you trust it.
  - If Claude Code or Codex cannot reopen the saved conversation, portula starts one new
    conversation with the same prompt and says so in the status bar. The saved one is kept
    if the new one fails to start too. Antigravity starts a new conversation without
    reporting it, so portula cannot tell.
  - A conversation of one open workstream is never recorded for another. The hook says so
    in one line, and `portula handoff --resume-session-id` refuses it. Once a workstream is
    released, its conversations are free again.
- Two workstreams such as `a.b` and `a_b-2e7336dc` no longer share a tmux session, where
  starting one ended the other. portula also checks that a session belongs to the
  workstream before it attaches to, reuses, or ends it (#7).
- `portula handoff` works in a Claude Code coordinator after `/clear` (#7).
- A state directory that cannot be written is reported instead of ending in a traceback,
  and the error for a symlinked one names `--state-dir` (#7).
- A first command that failed, such as `portula handoff --release` without a baton, no
  longer leaves a store that every later command fails to read (#7).
- A repository that Git cannot read, or a missing `git`, is reported instead of being
  treated as a folder outside any repository (#7).

## 0.1.0 (2026-12-18)

### Fixed

- `portula hook session-start` no longer reactivates a coordinator session on resume
  after its baton left it (`portula handoff --to`, `portula handoff --release`, or a
  `portula coord --force-new` override), even once later coordinators have used the
  workstream. Previously a resumed coordinator session always became active again, and
  the next `portula coord` had overwritten the only trace of the earlier holder, so
  several coordinators could be active at once. The baton leaving a coordinator now
  marks its session row (internal `sessions.baton_released_at`), and a session handed
  the baton back still reactivates. A state database from before the mark is migrated in
  place on its first write, with every released coordinator row marked (#2).

### Added

- First version of portula: the coordinator-continuity runtime from agrein 0.8.0
  moved into its own stdlib-only package and console command `portula`.
  - `portula coord`, `portula attach`, `portula handoff` (`--to`, `--release`,
    `--auto`, `--check`), `portula status`, and `portula config show`, plus the
    internal `_coord-run` loop that runs in the isolated `portula-<hash>` tmux
    server with its status bar, private environment file, coordinator-start lock,
    and `python -P`.
  - A single baton per workstream with compare-and-swap handoffs and an
    append-only handoff log in `portula.sqlite3`, shared by a repository's
    worktrees.
  - Host choice for `coord`, `--auto`, and `--check` from the optional agroute
    router's `agroute-usage-snapshot-v1` usage snapshot, with the same low-credit
    and target thresholds, cooldown, and `host_priority` as agrein 0.8.0 and a
    configurable quota command.
  - Configuration in `portula.toml` or `[tool.portula]` with the `[coord]` keys and
    `state_dir`; `PORTULA_*` environment variables.
  - A plugin for Codex, Claude Code, and Antigravity that registers only the
    `session-start` hook (plus Antigravity `pre-invocation`) and ships the
    `coordinator-handoff` skill.
- portula ignores coordinator state written by agrein (`agrein/topology.sqlite3`):
  it neither imports nor changes it. Release an agrein baton with
  `agrein handoff --release` and start a new one with `portula coord`.
