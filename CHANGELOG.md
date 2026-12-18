# Changelog

## Unreleased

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
