# Changelog

## Unreleased

### Added

- Bind `Ctrl+] Space` in managed coordinator sessions (tmux and Zellij) to toggle an open
  org-chart split between side-by-side and top/bottom while keeping `Ctrl+] o` opening
  side-by-side by default. In tmux, `Ctrl+] Space` switches an open `@portula-org` split
  between `even-vertical` and `even-horizontal` (~45% for the org pane) without stealing
  focus, acts as a safe no-op with a single pane or no org pane, widens
  `status-right-length` to `80` for the updated `layout: Ctrl+] Space` hint, and refreshes
  on `portula attach`. In Zellij, `"Space"` leaves `_ZELLIJ_UNBOUND_KEYS` and runs
  `NextSwapLayout; SwitchToMode "locked";` over `exact_panes=3` `top-bottom` /
  `side-by-side` `swap_tiled_layout` definitions under a `default_tab_template` that
  preserves `zellij:tab-bar` and keeps the single-pane case a safe no-op. Verified live
  on Linux tmux and via injected config/layout tests for Zellij; native Windows Zellij
  runtime verification remains for Windows CI (#151).

### Changed

- Replace the `completed` third view in `portula tui` with a `projects` view (`#projects`,
  cycling `org -> batons -> projects` on `v` / `Tab`) showing all projects by default without
  requiring `h`. Running (`active` / `waiting`) projects appear first sorted by latest activity
  with elapsed age and `—` for `FINISHED`, followed by `paused`, `stopped`, `failed`, `restarted`,
  `completed`, and `no outcome` projects sorted by most recent finish, and untagged rows last.
  Folding, filters (`b`, `p`, `f`, `o`), detail inspection (`Enter`), and 80-column layout are
  preserved (#152).
- Promptless manual and automatic handoffs now tell the successor to consult the
  immediately outgoing holder's exact host conversation using permitted read-only
  access. Queued requests use the source at transfer time; hard-quota recovery
  includes the same reference. Missing history is reported and work resumes from
  recorded state. Supplied prompts and destination resumes remain explicit (#150).
  A queued automatic request now refuses an explicit destination resume until a
  target host is available, rather than silently losing the resume ID.
  When a managed pane retains its original session ID after `/clear` or `/new`,
  handoff uses the newer conversation recorded by session-start.

## 0.6.0 (2027-01-02)

### Added

- Linux detached assignments can now register a recovery watcher that survives
  portfolio exits, checks missed exits on startup and hands unfinished work back
  or resumes its recorded route once. `portula recover status` shows the checkpoint,
  disposition and next safe action for blocked assignments (#142).

### Changed

- The portfolio coordinator now checks waiting project rows while work runs and
  requires owner questions to be recorded on their ticket and org row; direct
  messages are supplementary. The Linux and Windows install guides explain the
  optional Claude Code `crossSessionInbound` choice, review-expiry behavior,
  and recovery when a held message expires. Portula never changes host settings,
  and message delivery does not approve actions (#110).

- Add matching standalone Linux and Windows install guides, linked from the quickstart,
  with plugin installation commands for Codex, Claude Code, and Antigravity (#99).

- Quota refresh keeps an unavailable default `agr` lookup's failure kind, so `agr_not_found`
  and `agr_refused` stay consistent with their details even when `PATH` changes immediately
  after the lookup. Failed resolution no longer searches a second time (#137).

- Recreating an active Codex coordinator whose session-start hook has not recorded a
  conversation ID now opens Codex's resume picker. Choose the coordinator conversation;
  once its trusted hook records the ID, later attaches resume it directly. Fresh starts,
  explicit replacements, and pending prompts without an ID keep starting fresh. Picker
  exit never starts a replacement, and portula never selects a chat by recency (#140).

- On Windows, each supervised host now starts suspended and is assigned to a per-host job
  object before it can create children. Handoff and release end the job, so a detached
  worker can survive while its launcher remains active when it was created with
  `CREATE_BREAKAWAY_FROM_JOB`. The detached CLI launch remains Linux-only; Linux and macOS
  process-group behavior is unchanged. Unexpected supervisor errors end the active job before
  propagating, and startup cleanup failures are reported with the startup error; an unconfirmed
  process exit is never reported as a clean startup. GitHub Actions run `53099983797`, associated with
  PR head `9a48f4c723765c36a1169994fa6985d07a3f2d24`, passed native jobs
  `164430588227` (Windows / Python 3.11) and `164430588193` (Windows / Python 3.15); both
  checked out merge commit `df95ac82dffef99e64e14d69bf17f3088015b103` and passed the
  detached-worker regression with a native stand-in. That run predates this revision's
  cleanup-failure changes. Follow-up run `53105438558` is associated with code head
  `8d63f4c59032874111e1917847cc43b78f6cde04`; native jobs `164447471608` (Windows / Python
  3.11) and `164447471303` (Windows / Python 3.15) passed the detached-worker regression,
  and suite jobs `164447471615` and `164447471659` passed both injected cleanup tests.
  Nested-job assignment refusal, native `TerminateJobObject` failure, outer-job breakaway
  restrictions, and a Windows detached CLI launch remain untested (#92). At head
  `deab9c4db176668365f39c3fc7bd02690c205788`, Windows run `53110178061` passed all four
  native and suite jobs on Python 3.11 and 3.15; both suite jobs reported 1,397 passed and
  357 skipped.

- Add separate checker-detection and transition-enforcement evidence for portfolio
  dispatch. The existing C1–C8, N1–N5 and X1–X8 checker trials run 32 seeds per
  case: each before and after arm returns all 672/672 expected checker verdicts
  [99.4%, 100%] (95% Wilson; the X1–X8 counterexamples are detected 256/256 [98.5%, 100%],
  and the C/N controls are accepted 416/416 [99.1%, 100%]). These exported-state
  trials do not measure whether a revision admits or refuses a CLI transition.
  Checker refusals require exit 1, empty stdout, an unchanged event export and one
  `portula: ` stderr line. Tracebacks, exception text and other failures do not count.
  X7 also checks the public registration transition under each source arm, with its
  synthetic export-edit checker case in a separate store. Both trial tools resolve
  symlinked scratch directories before creating disposable state. The after arm uses
  `origin/main` at `96c4092586c101d3a25fac6264a3f61894ceb7ac`.
  A separate paired public-CLI probe runs 32 seeds per operation across active
  and waiting portfolios with default and custom IDs; rates use 95% Wilson
  intervals. For leaf-worker
  registration, reviewer registration, re-parenting a leaf-worker, and changing
  a direct project-coordinator to leaf-worker, the pre-#132 CLI admitted each
  operation 32/32 [89.3%, 100%], while the #132 CLI refused each 32/32 [89.3%,
  100%]. The correct project-coordinator registration control was admitted
  32/32 [89.3%, 100%] in both revisions; the unknown-node refusal control was
  refused 32/32 [89.3%, 100%] in both. One before-#132 admitted probe was
  `python -m portula org register --id probe-register-leaf-worker-20270101
  --role leaf-worker --project P --parent PF --host claude --session-id
  session-probe-register-leaf-worker-20270101 --agent-id
  agent-probe-register-leaf-worker-20270101 --json` (exit 0); its refusal
  control was `python -m portula org update missing-20275101 --parent PF --json`
  (exit 1). One after-#132 admitted probe was `python -m portula org register
  --id probe-register-project-coordinator-20274101 --role project-coordinator
  --project P --parent PF --host claude --session-id
  session-probe-register-project-coordinator-20274101 --json` (exit 0); the
  same leaf-worker registration command above was refused by `origin/main` at
  `96c4092586c101d3a25fac6264a3f61894ceb7ac` (exit 1, empty stdout and a single
  `portula: ` stderr line). Unexpected failures were 0/384. The probe saves the
  before/after event exports for every attempt. `pytest-probability` remains
  test and development only. The reported paired before/after verification was
  run on Linux; its gate keeps all 672 trials and 21 rate gates. The Windows
  workflow excludes the repeated checker matrix from its time-limited suite and
  still runs the deterministic tests. No macOS verification is reported (#133).

- Require portfolio work to pass through its project coordinator, and reject every
  other role under an active or waiting portfolio on registration, re-parenting or
  role change, including custom portfolio IDs. Keep the same project coordinator
  across each live project's checkpoint and fail closed when an in-flight coordinator
  or worker lacks the identity needed to prove continuity. Older incomplete
  checkpoints now report indeterminate continuity; operators must confirm and record
  the existing identity before establishing a fresh checkpoint. The native launch
  workflow registers Claude or Antigravity projects by host identity and verifies
  their rows before dispatch. The immediate-child rule preserves tracker ancestry
  and in-flight coordinator and worker identities; the work-tree report covers its
  nested counts, controls and counterexamples. The checker compares tracker ancestry
  with an org event export and identifies incorrect dispatch, changed ancestry,
  coordinator substitution, unknown or changed host/session/agent identity, and lost
  or relaunched work. The portfolio skill also requires a resolved route plan. At
  reviewed head `1ee66bd2c9c5b6b539d35aa737009038c7bd42b1`, Windows run `53093292184`
  passed native and suite jobs on Python 3.11 and 3.15; both then-existing identity
  regressions passed in both suite jobs. At head
  `2cf0883393d330dae9b285557f2c6c23f5f48c24`, Windows run `53108778837` passed native
  and suite jobs on Python 3.11 and 3.15; the round-6 project-coordinator continuity and
  indeterminate-identity regressions passed in both suite jobs, each with 1,469
  passed and 357 skipped. macOS was not run (#132).

- Base the handoff on agroute's host limit (cutoff minus host reserve, or its dollar reserve
  when that is worth more) instead of portula's own percentages. The active host is left when
  agroute no longer allows it, and a target is accepted exactly when agroute does.
  `effective_headroom_pct` is now measured to the host limit, not to 100%, in
  `handoff --check`, `--auto`, the first host of a new baton, and the failover of an exhausted
  host. When no host is under its limit portula waits: the output and the status bar name the
  host and the next reset, and the pane makes the handoff that `--auto` asked for as soon as
  agroute allows a host. When `--check` reports waiting, the coordinator skill now registers
  the request with `--auto` even though `should_handoff` is false. A new `--auto` replaces the
  saved prompt during cooldown, and the request expires when its limiting active window
  resets. If that host is exhausted and the request has no prompt, the pane uses the recovery
  prompt. Model-tier refusals with reset data appear in the waiting status, and restored usage
  cannot override agroute's current eligibility verdict. `low_headroom_pct` and
  `min_target_headroom_pct` apply only when the quota command does not report agroute's limits;
  the output names the rule that decided and shows the `low_headroom_pct` comparison only when
  portula's percentage rule decides,
  says when a configured percentage is not used, and points out a host limit of 100%. Not run
  on Windows (#111).

- The contributor gate uses `python` when available and falls back to
  `python3` on hosts that only provide that command. The Bash gate runs on Linux
  and was tested there only; it has not been run on macOS or Windows (#115).

- Windows batch quota commands accept a protected scratch path whose ancestor is
  owned by the Windows TrustedInstaller service. Other users' ACL grants remain
  restricted as before (#88).

- Zellij host-exit cleanup shares the start lock with replacements and closes
  the session after a handoff followed by release. Managed panes report stop
  failures. A failed listing or an unlisted session with a remaining socket,
  marker, or Windows named pipe preserves the launch record for retry. On Linux,
  Zellij starts measure the display-name path for 0.44–0.45 and the 12-byte ID
  path for supported 0.46 releases against the 107-byte limit. Stops check the
  recorded IPC name, including the Windows reply pipe, and retain the record
  when the identity is unknown. Explicit Windows
  backend selection uses native `.exe` lookup and PowerShell attach commands (#85).

- Add a GitHub-hosted Windows workflow for Python 3.11 and 3.15. It installs the
  built wheel and checksum-verified Zellij 0.46.2 on Windows Server 2025. The
  portable suite includes coordinator parser and preflight cases, isolated
  wheel subprocesses for conversation resume and org audit, and sdist checks
  for both checkout forms of `CLAUDE.md`. It also checks supervisor self-exit
  statuses and tmux name and status formatting. Native checks verify the Zellij
  session disappears after release and exercise state and
  coordinator behavior with stand-ins. Strict expected failures identify open
  Windows issues and flag unexpected passes (#100).

- The `portfolio-coordinator` skill now launches each `project-coordinator` as a detached
  background CLI process by default in a managed `portula coord` session (the planned
  `agr exec`, or the host's headless CLI without agroute), so it keeps running when the
  coordinator TUI exits or the baton moves to another host. The launch sets the four
  registration variables, removes the pane's identity, refuses a second coordinator from
  the same run folder, and falls back to a native subagent, which stops with the TUI, only
  outside a managed session or without a CLI route. The detached launch needs Linux with
  util-linux `setsid` and `flock`; without them the native subagent is used. The
  `portfolio-coordinator` and `coordinator-handoff` skills now require portable handoff
  surfaces: state on tracker tickets and in the portula store, never on a provider-internal
  board, with literal URLs, `owner/repo#N` references and raw paths.
  `docs/detached-coordinators.md` explains the design and its limits (#74).

- Open the org chart of `portula tui` on the top-level projects, collapsed, with `▶` and
  the number of nodes each one hides (`▼` marks an expanded node). `Space` expands or
  collapses the selected node, `Right` expands it or goes to its first child, `Left`
  collapses it or goes to its parent, `E` expands every node, and `C` returns to the
  top-level projects. The state and the selected row stay through periodic reads,
  filters, and resizes. `Left` and `Right` no longer scroll a narrow org chart sideways:
  use `Shift+Left` and `Shift+Right` there; the batons table is unchanged. Rows that
  bring up the vertical scrollbar no longer make the table 2 columns too wide until the
  next read (#73).

- Show the live org chart (`portula tui`, falling back to `portula org` without Textual)
  in a right-hand tmux split pane (`~45%` width, keeping focus in the coordinator chat
  pane) instead of a floating `display-popup`. `Ctrl+] o` toggles the tagged
  `@portula-org` pane without stacking duplicates across all tmux versions (removing the
  tmux 3.3 guard), `Ctrl+] Left`, `Ctrl+] Right`, and `Ctrl+] ;` switch focus alongside
  mouse clicks, `portula attach` reloads the updated bindings, open org panes stay live
  across `portula handoff` generation switches and close cleanly with the session on
  permanent exit or release, and `portula tui` adapts gracefully to narrow 55–79 column
  split-pane widths while preserving 80+ and 100+ column layouts (#56).

### Added

- Add a view of the completed projects to `portula tui`, the third one that `v` and `Tab`
  reach: one row per project, whatever the number of its coordinator sessions, newest
  completion first, with its finish, duration, final label, and hidden node count, and the
  same folding and filters as the org chart. The header counts the completed and the running
  projects. Finished projects without a recorded outcome are marked `no outcome`, and finished
  nodes without a project are grouped apart. How a project ended is now recorded instead of
  only told in the label: `portula org done --outcome {completed,stopped,paused,handed-over}`
  records it on the named node, and `portula org update --outcome` on a node that has already
  finished, without changing its finish time, so that older projects can be corrected. Running,
  stopped, paused, failed, handed-over, and restarted projects are never shown as completed; a
  coordinator session that ends after the completion without an outcome counts as a restart.
  Outcomes are in a new table, `org_outcomes`, which an older installed `portula` ignores; a
  restart or a new finish voids them, whichever version wrote it. The JSON formats of
  `portula org` gain `outcome` on each node; the text formats are unchanged. The
  `portfolio-coordinator` skill records the outcome at completion, stop, pause, and handover
  (#95).

- Fail over from the pane when the active host has no quota left. While a host runs,
  the `portula coord` loop looks at the quota every `quota_check_seconds` (default 60)
  through the live refresh, beside its 0.5-second read of the baton. When the host is
  hard-exhausted (a 5-hour or weekly window at 100%, or rate-limited) and another host
  is an eligible target whose program is on `PATH`, the loop hands the baton off with
  the new trigger `quota-exhausted`, ends the exhausted TUI without a grace window, and
  launches the successor in the same pane with a recovery prompt. The prompt is written
  from the store alone (the baton, the active org nodes under it, its latest ledger
  events), is the same text for the same store, has at most 8000 characters, prints
  paths, labels and references exactly as recorded (what does not fit is left out as a
  whole line), and tells the successor to reconcile the tickets first. The loop does
  not fail over a host that is only low, while a node under the baton is `waiting` (the
  status bar names it), without an eligible target, when a handoff or release got there
  first, within `failover_min_interval_seconds` (default 1800) of the last failover of
  the baton, or for a `--no-loop` attachment. A check that was started for one holder
  is dropped when it ends under the next. Without a quota command, or when it fails,
  the check is skipped and the session runs as before. Each attachment of the
  `--json` result says why its host was ended (`stopped_for`), and `supervisor.log`
  holds what the loop said. Existing stores gain the trigger, with every row kept, the
  first time a command of this version writes to them. The quota command no longer
  inherits the terminal of its caller. A live refresh reports `agr_refused` when it
  finds `agr` on `PATH` as a batch file whose path `cmd.exe` would alter; `agr_not_found`
  remains for an `agr` absent from `PATH` (#77, #93). The
  `coordinator-handoff` and `portfolio-coordinator` skills now say that the managed
  pane switches hosts by itself after a handoff or release, with a manual exit only as
  the fallback outside a supervised session. `docs/baton-protocol.md` derives the
  rules, the timing, and the limits (#77).

- Add the first-principles technical report `docs/windows-and-mux-backend.md` on the tmux and
  Zellij backends, private state on Windows, the refusal of batch file hosts, and process
  lineage, with its constants and tables checked in `tests/test_windows_report.py` (#67).

- On Windows, never start a coordinator host through a `.cmd` or `.bat` file, because
  `cmd.exe` could cut the prompt at a newline or run parts of it as commands. A native
  `.exe` anywhere on `PATH` is used even when a batch file comes first; otherwise
  `portula coord`, `attach`, and `handoff --to` fail with an error that names the file,
  before the store, baton, or pending prompt changes, and automatic host selection skips
  that host with the reason. A `[coord].quota_cmd` batch file is refused when its path or
  arguments hold characters that `cmd.exe` acts on, and so is a batch-file `agr` with such a
  path. `portula attach --help` names Zellij too. Windows CI now exercises the
  batch host and `agr` refusal cases. Linux and macOS are unchanged (#78).

- Switch hosts automatically on `portula handoff`: the coordinator pane now supervises
  the host as a child process, polls the baton every 0.5 seconds, and once the baton
  was handed off or released gives the outgoing TUI a grace window, ends its process
  group (`SIGTERM`, then `SIGKILL`), restores the terminal, and launches the successor
  without anyone typing `/exit`. Detached background workers survive, an unchanged
  baton or a failed read never ends a host, and `--no-loop` attachments are left alone.
  New validated `[coord]` settings `handoff_grace_seconds` and
  `handoff_terminate_seconds` (default 5 seconds each); each attachment of
  `portula _coord-run --json` reports `ended` as `self-exit` or
  `supervisor-terminated`; signals sent to the loop no longer orphan the host
  (#76).

- Declare native Windows in the package metadata and document it across the README,
  quickstart, CLI reference, and contributor guide: the accepted Zellij versions (0.44.0 or
  newer except 0.46.0), the absence of any tmux, WSL, or foreground fallback, the
  `%LOCALAPPDATA%\portula` and `%APPDATA%\portula\portula.toml` paths, the right-hand
  org chart, and the known limits.
  `scripts/verify-wheel.py` and `scripts/check-plugins.py` handle the Windows virtual
  environment layout, user folders, native validators, and a `CLAUDE.md` that Git wrote as a
  plain file, and the wheel check now requires every tracked file of the package instead of
  a hand-kept list that had missed `mux.py` and `win32.py`. The plugin descriptions and
  `portula coord --help` name Zellij too, and documentation pages can link to each
  other's headings (#66).

- Add a live quota refresh and a hard-exhaustion evaluation to `portula.quota`, for a
  coordinator supervisor to call. `refresh_usage_snapshot` runs `agr usage probe` when an
  enabled host's usage is missing (including a window that `agr` shows empty once it has
  reset) or older than the new `[coord].quota_stale_after_seconds` (default 600), and reports
  why it skipped a probe. It does not repeat a probe within that bound, except after a reset
  that the caller's previous snapshot dates, and ends one that runs longer than
  `[coord].quota_probe_timeout_seconds` (default 60). It keeps a percentage that `agr` drops
  from an unexpired window after a failed probe, unless `agr` marks the window `allowed`.
  `evaluate_hard_exhaustion` reports a host at 0% of its 5h or 7d window, or rate-limited,
  and the hosts that could take over. No command calls them yet; `handoff --check` and
  `--auto` are unchanged, and `config show` lists the two settings. Document the rules and
  limits in `docs/quota-exhaustion.md` (#75).

- Add `ZellijBackend`, the native Windows multiplexer, behind `MuxBackend`. On
  `win32`, `portula coord` and `portula attach` require native `zellij.exe >= 0.44.0`
  on `PATH` and fail with an actionable error before creating any state when it is
  missing or outdated, or is exactly 0.46.0, whose floating setup screen cannot be
  turned off; there is no tmux, WSL, or foreground fallback. Each baton gets
  an isolated session with its own `config.kdl`, `layout.kdl`, and launch record under
  `<state-root>/zellij/`, a private `ZELLIJ_SOCKET_DIR`, no session serialization, a
  live tab title, and tmux's key bindings: `Ctrl+] d` detaches, `Ctrl+] o` toggles
  the org chart in a right-hand split pane (never floating, never duplicated),
  and `Ctrl+] Left`, `Ctrl+] Right`, and `Ctrl+] ;` switch focus. Unlike in tmux,
  punctuation, capitals, and other `Ctrl` combinations after `Ctrl+]` leave the key
  mode on until `Esc` or a bound key. The org pane
  survives handoffs and closes with the session when the host exits without a handoff;
  after `portula handoff --release` the loop ends the host and closes both within seconds,
  except with `portula attach --no-loop`, where they stay until the host exits. Batons
  record the new `zellij` launch mode (older stores are upgraded on their first write
  without losing rows), the session-start lock uses `LockFileEx` on Windows, and
  `portula tui` shows Zellij session states, `—` when Zellij is unavailable. On
  Windows, host programs, `agr`, and `howhard` are found on `PATH` only, never in the
  current folder, so a program committed to a repository cannot run in their place.
  Linux and macOS tmux behavior and JSON output are unchanged. See
  `docs/mux-backend.md` (#65).

- Add injectable, stdlib-only Win32 process inspection with nonblocking liveness,
  Toolhelp ancestry verified by process creation times, executable image lookup,
  bounded PEB command-line reads and Windows argument parsing, process-based launch
  origin classification, and reusable Windows executable/quoting helpers. Linux
  and macOS process behavior is unchanged. Document the Windows inspection contract
  and limits in `docs/win32-process.md` (#64).

- Add the stdlib-only Windows filesystem boundary: AppData defaults with
  known-folder fallback, lexical reparse-point and junction refusal (including
  SQLite sidecars), SID/DACL privacy checks and private creation, shared/exclusive
  `LockFileEx` helpers, and bounded atomic-replace retries. Preserve POSIX behavior
  and the first-writer read protocol; add injected Linux tests and a technical
  report. Full Windows command support remains part of #48 (#63).

- Add an immutable multiplexer backend boundary with a POSIX tmux implementation,
  preserving coordinator attachment, status, stop, legacy sessions, CLI output, and
  batched TUI polling. Document its ownership and query rules in
  `docs/mux-backend.md` (#62).

- Add the first-principles technical report `docs/causal-ledger.md` covering the
  append-only causal ledger, `/proc` lineage and passive `PORTULA_*` env-leak detection,
  `(S x S) \ T` conformance grading across all 9 `ANOMALY_CODES`,
  structure/cost/calibration residual formulas, worked operational scenarios, and model
  limits; enable MyST `dollarmath` in `docs/conf.py`, link the report from `docs/index.md`,
  `docs/cli.md`, and `README.md`, and add automated numeric verification in
  `tests/test_causal_ledger_report.py` (#46).

- Add strictly read-only `portula org events` (`portula-ledger-v1`) and
  `portula org audit` (`portula-audit-v1`) commands without creating missing stores or
  mutating legacy databases: `org events` filters by `--baton`, `--project`, `--node`,
  `--fiber`, `--since-seq`, `--limit` (applied after filters), and `--violations`,
  reporting global `head_seq`; `org audit` scopes by `--baton`, `--project`, and
  `--generation` and summarizes `structure_residuals` (including read-time
  `stale_dead_pid` detection via `process.is_pid_alive`), `cost_residuals` (exact
  active vs `waiting` seconds by tier/role/host, terminal outcome counts, and
  `low-credit` handoff rate), and `calibration_residuals` (`cal`, `bias`, and `flips`
  across scored claims). Also extend `portula tui` with `!` violation/dead-PID badges in
  `STATE` (keeping 80-column width budgets), default-hidden `probe` fibers with a `P`
  (`shift+p`) toggle and `[probes]` header indicator, a scrollable chronological fiber
  timeline and dead-PID warning inside the `Enter` node modal, and `[` / `]` detail
  scroll keys plus `P` in the `?` keys modal and CLI docs (#45).

- Add the stdlib-only append-only causal event log (`src/portula/ledger.py`,
  `policy_epochs`, `fiber_counter`, `ledger_events` with `BEFORE UPDATE` /
  `BEFORE DELETE` abort triggers, `ledger_claims`, and `ledger_outcomes`) across
  `store.py` and `hooks.py`, adding `fiber_id` (`fib-<counter>-<hex8>`) and
  `fiber_kind` (`baton`, `delegated`, `probe`) to `org_nodes` and `portula-org-v1` /
  `portula-org-node-v1`, deterministic `genesis.backfill` migration on first write to
  pre-upgrade stores while keeping read-only commands strictly non-mutating, atomic
  transactional event recording across all `baton.*` and `fiber.*` transitions
  (including `cascade_done` retirements linked via `cause_seq`), write-time
  `(S x S) \ T` conformance grading across all 9 `anomaly_code`s, mechanical claim
  scoring on fiber retirement, `probe` classification (`research`, `explore`, `plan`)
  in helper hooks, `portula org register --kind {delegated,probe}`, and default hiding
  of `probe` fibers from `portula org [tree]` unless `--probes` or `--all` is passed
  (#44).

- Add a nullable `project` field to org nodes, with an in-place, row-preserving store
  migration. `portula org register --project` and `PORTULA_PROJECT` assign membership;
  otherwise registration preserves an existing assignment or inherits from the parent.
  Delegated and native-helper hooks infer the project and ignore invalid environment
  values. Reparenting an unassigned node inherits its new parent's project; use
  `org update --project` or `--clear-project` to set or clear an assignment (#41).
- Add `portula org [tree] --project` filtering with connecting ancestors, combinable
  with `--baton` and `--all`. All org text renderers and mutation confirmations display
  assigned projects, mobile output respects `--width`, and both org JSON formats expose
  the nullable node field. The hierarchy JSON also records the requested project filter (#41).
- `portula coord` strips a caller's `PORTULA_PROJECT`, alongside the delegated parent and
  label, so a new coordinator does not inherit a task's project (#41).
- Overhaul `portula tui` org table layout with a dedicated `PROJECT` column, depth-aware
  compact `NODE` display across nested tree levels, and tighter metadata columns so
  `PROJECT`, `LABEL`, and `NODE` identifiers remain readable from 80 columns upward;
  add an interactive `p` project filter picker rebuilt from the live snapshot (reflected
  in the subject line, `m` chat preview `--project`, and `?` keys help) and show full
  `node_id`, `project`, `baton`, `generation`, `pid`, `parent`, and lineage in a
  scrollable detail pane and `Enter` modal (#42).
- Keep projects pinned to their earliest recorded `created_at` across host switches and
  continuations in both `portula org` and `portula tui` (including `done` and `released`
  predecessors, and unlabelled `project=None` continuations anchored via depth-safe
  iterative subtree traversal), normalizing ISO-8601 timestamps as UTC instants (#42).

### Changed

- Record first-class projects in `portfolio-coordinator` native and CLI launch
  recipes, and document subtree inheritance, inherited-environment repair,
  project-scoped org/ledger diagnostics and the TUI project filter (#60).
- `portfolio-coordinator` Project Charters now describe semantic projects instead of
  one Git repository each (#38). A project is one cohesive feature, improvement, or
  fix, with at most one active `project-coordinator`. Disjoint projects may run
  concurrently in one repository, and one project may span repositories, routing and
  gating each worker in the repository it edits. A prerequisite that another project
  owns, or that the charter does not cover, goes back through the portfolio. Paused
  projects retain ownership: resume the owner for dependency relay; resolve overlaps
  by merging or transferring scope and tickets before widening another charter.
  Skills, charter/brief/registry templates, and usage docs describe these rules.
- **Coordinators Coordinate (No Long Work Inline):** `portfolio-coordinator`,
  `project-coordinator`, and `epic-coordinator` keep coordination and communication
  fast and unblocked. Only short, 1-turn coordination work stays inline:
  charter/scope intake, quick read-only checks, tracker/DAG upkeep, routing, Q&A
  relay, and org-chart hygiene. Never perform long or multi-turn work inline.
  All such work, including multi-file research, architecture/design specifications,
  technical reports, implementation, bug fixes, and reviews, must be delegated to
  background child coordinators (`project-coordinator` / `epic-coordinator`) or
  dedicated `leaf-worker` / `reviewer` sessions; child coordinators delegate
  execution too.
- **Proportional `epic-coordinator` Rule (No 1:1 Pass-Through Wrapper):** skip
  `epic-coordinator` when a semantic project is a single flat epic or <= 5
  standalone/leaf tickets (no nested sub-epics); `project-coordinator` runs the
  flat DAG and dispatches `leaf-worker` and `reviewer` directly instead of adding
  a 1:1 middleman hop. Spawn `epic-coordinator`s when a semantic project spans
  >= 2 concurrent epics / sub-epics (or a large multi-wave epic with > 5 tickets /
  nested sub-epics), with each owning one epic's internal parent/child links,
  dependency DAG, and worker/review loop while `project-coordinator` coordinates
  across epics, cross-repo dependencies, and milestone readiness. These are skill
  and prose changes only; runtime code, tests, the store, and the CLI are
  unchanged.

### Fixed

- Preserve a native project coordinator's assigned label when a repeated
  session-start hook supplies only the host agent type. An explicit
  `PORTULA_LABEL` can still change it (#135).

- The POSIX plugin check skips empty `PATH` entries and excludes checkout
  directories and executable targets by filesystem identity. Explicit relative
  entries resolve from the checkout root, so external validators remain eligible.
  With `PATH` empty or unset, plain mode skips both host checks and strict mode
  fails. Windows resolves relative entries from the checkout root (#124).
- Remove unresolvable POSIX `PATH` entries before launching host validators so
  symlink loops do not interrupt their interpreter lookup (#131).

- On Windows, resolve `git.exe` through `PATH` before inspecting a repository. Run
  batch-file quota commands, including npm's `agr.cmd` shim, in a fresh private
  directory under the verified `portula-quota` scratch root in Windows Local AppData.
  Refuse the batch launch when the scratch path cannot be verified on a fixed local
  drive outside a checkout or `TEMP` is UNC. Preserve the volume root’s trailing backslash during identity checks. Verify that the drive letter names a volume
  root and compare the scratch and current folders by filesystem identity so aliases match.
  Windows workflow checks exercised Git lookup and launch with a repository-local
  `git.exe` sentinel, and a batch `agr.cmd` with a repository-local program
  sentinel from a private profile folder with its ACL on the runner. npm
  installer shims, real hosts, additional profile layouts, substituted drives,
  and junctions on a real volume remain unverified; macOS was not run (#88).

- Verify the wheel and sdist from exported source trees without `.git`, including
  overflow check copies. The source inventory scans `src/portula/` for Python
  package files, records directory symlinks without following them, and reports
  directory traversal errors. It rejects symlinked package source components
  before reading package files. In a Git checkout the
  verifier compares the artifacts with the index (#97).

- `scripts/check` reports when a native plugin validator is absent from `PATH`
  and still checks the plugin manifests and skill files. It runs validators
  from the checkout directory. The landing gate passes `--require-host-validators`
  and fails if either `claude` or `agy` is missing. If the docs directory is read-only,
  the check builds the docs in temporary storage and cleans up afterward. Validator
  command echoes keep the logical host name on every platform. The gate was
  tested on Linux only and has not been run on macOS or Windows (#97).

- A session that only inherited a detached coordinator's launch values is no longer recorded as a
  second coordinator of the project (#98). The first session counts: the rule holds for sessions
  that arrive after the coordinator, so a helper that arrives first is recorded in its place until
  `portula org done` closes it and `portula org register` adds the right session. A coordinator
  added by `org register` counts as the first. After correction, its resume hook takes over
  the closed helper's launch claim and returns the coordinator role. A resume by an earlier
  generation cannot replace a later generation's held legacy claim, and a displaced helper's
  resume gets no role context or role export. A matching correction also works when the intended
  coordinator already has a known session row. Explicitly parented project-coordinator children
  keep ordinary resume behavior even when they share inherited launch values. A displaced
  Antigravity helper receives no role at SessionStart or PreInvocation and writes no injection
  state. The claim remains held until its owner is explicitly closed again; `portula org done` is
  the normal release, after which a successor can register with the same legacy values.
  Workers that set their own values still register. See
  [detached coordinators](https://github.com/xu-hao/portula/blob/main/docs/detached-coordinators.md#the-first-session-counts).

- `portula hook session-start` now walks `/proc/<pid>/stat` parent PIDs via
  `ancestor_pids()` strictly above the current host CLI process (unwrapping any hook
  wrapper shell so same-process `/clear` or `/new` conversations are never mistaken for
  nested subprocesses) and selects the nearest live ancestor (skipping zombie/dead
  states via `is_pid_alive()` and non-live `org_nodes` rows) to detect and repair
  passively inherited `PORTULA_*` environments when a delegated session spawns a nested
  CLI subprocess without fresh delegation variables: validates `PORTULA_BATON_NAME`
  through `managed_baton()` checks (`PORTULA_COORD_MANAGED`, generation, and host) and
  rejects absent/rejected parent claims as leak evidence (so parentless ancestors never
  falsely match open-baton registrations while keeping `baton:<name>` linkage for
  non-leak registrations), writes `sessions` and `org_nodes` atomically in one
  transaction, attaches the child under the nearest live `/proc` ancestor instead of
  duplicating a sibling coordinator, overrides its effective role to `leaf-worker`
  across `org_nodes`, `sessions`, hook context output (including Antigravity
  `pre-invocation`), and `CLAUDE_ENV_FILE` (also exporting corrected
  `PORTULA_PARENT_NODE`, unsetting `PORTULA_LABEL`, and keeping `PORTULA_PROJECT`
  consistent), surfaces leak-repair provenance (`inherited_env_leak`,
  `proc_ancestor_node_id`, `env_claimed_parent_id`, `env_claimed_role`) in the
  `session-start` hook output, clears inherited parent labels (including on existing
  `org_nodes` rows via `clear_label=True`), and preserves a valid `PORTULA_PROJECT`
  distinct from the ancestor's current `project` while inheriting the ancestor's
  current `project` (including `None`, replacing stale projects on existing
  `org_nodes` rows via `replace_project_from_parent=True`) when unset, invalid, or
  matching. Also adds `portula.process.ancestor_pids()` and
  `portula.process.is_pid_alive()`, protects helper org nodes from reparenting back to
  a baton on inherited parent env, supports optional `pid` updates in
  `store.update_org_node()` while preserving existing hook-discovered PIDs across CLI
  reconciles, and exposes structured leak provenance (`DelegatedLineageResolution`).
  Explicit child delegations (`PORTULA_PARENT_NODE` naming the ancestor) preserve their
  requested role, label, and project; native helper hooks never reparent back up to a
  baton under an inherited ancestor `PORTULA_PARENT_NODE` (#43).
- Isolated coordinator tmux servers now keep only Portula's prefix bindings
  and disable status-bar right-click and wheel bindings. Attaching refreshes
  those bindings on existing servers. `portula coord` and `portula attach`
  refuse self-attachments and same-server attachment cycles (#49).

## 0.5.0 (2026-12-28)

### Upgrade

Run `gardenia host setup` before upgrading Portula, then upgrade Portula
explicitly with its installer. Gardenia accepts 0.4.0 and may keep it installed.

### Changed

- `portula coord` now requires agroute (`agr`) and howhard (`howhard`) on `PATH`
  before starting, replacing or reattaching a baton, even with `--host` or a
  custom quota command. Use `gardenia host setup` or install both tools and
  their skills separately. Portfolio background launches now follow the routing
  plan in the project Git checkout and record outcomes and usage on completion
  or stop. The agrein workflow remains optional and portula keeps its own store.

### Fixed

- Claude Code and Antigravity native workers now stay under their live delegated
  coordinator when they inherit its launch environment. Repeated hooks preserve
  parent, role and label edits so recursive project cleanup includes those workers,
  even after a project moves or a native Claude worker is explicitly linked
  to its project. Workers that explicitly name their live parent keep their
  requested role and label.

## 0.4.0 (2026-12-27)

### Added

- Add the `portfolio-coordinator` plugin skill (`skills/portfolio-coordinator/SKILL.md`
  and `references/project-charter-and-relay.md`) across Codex, Claude Code, and
  Antigravity, plus managed `portfolio-coordinator` hook guidance in `session-start` and
  Antigravity `pre-invocation`, so `portula coord` acts out of the box as a single
  conversational front door across projects even outside a repository (#30):
  - Clarify-or-go Project Charter intake skims the target repository and live tracker
    first, clarifying only unsettled decisions on broad requests and launching
    unambiguous requests directly.
  - Delegates at most one non-blocking background `project-coordinator` per project
    (`PORTULA_ROLE=project-coordinator`, `PORTULA_PARENT_NODE=baton:<name>`,
    `PORTULA_LABEL="<project>: <goal>"`) and ends the turn immediately so chat stays
    responsive, relaying owner rulings and live approvals (`portula org update`
    `waiting`/`active`), routing cross-project dependencies without colliding project
    coordinators, handling project pause vs. hard stop, and carrying the portfolio
    registry across `portula handoff`.
  - Claude Code's visible `systemMessage` remains the one-line
    `portula coord: managed coordinator baton=<name> generation=<N> host=claude` banner
    while the agent context receives the front-door guidance.
- Add `--recursive` to `portula org done NODE_ID`: atomically marks `NODE_ID` (applying
  `--label` only to `NODE_ID`) and every `active` or `waiting` non-`baton` descendant in
  its subtree `done` (or `failed` with `--failed`), guarding against cycles, leaving
  already-terminal descendants (`done`, `failed`, `released`) and `source = "baton"`
  subtrees untouched, and reporting `recursive` and `updated_node_ids` in
  `portula-org-node-v1` (#30).

## 0.3.0 (2026-12-27)

### Added

- Four coordination layers across batons, hooks, and `portula org`: portfolio → project →
  epic → leaf worker or reviewer (#20, #26):
  - The roles are `portfolio-coordinator`, `project-coordinator`, `epic-coordinator`,
    `leaf-worker`, and `reviewer`. A baton has one of the first three, set with
    `portula coord --role ROLE`, and keeps it across handoffs.
  - `portula coord --parent BATON` links a baton under another, refusing cycles. Without
    `--role`, a new baton is one layer below its parent: `project-coordinator` under a
    portfolio baton, `epic-coordinator` under a project or epic baton.
  - A delegated project or epic coordinator has the same role as such a baton but can
    never hand it off or release it. `portula status --json` tells them apart with
    `baton_holder`.
  - The org chart has a `baton:<name>` node for each baton, and the `session-start` hook
    adds tracked Claude Code and Antigravity subagents and sessions started with a
    delegated `PORTULA_ROLE`, without changing batons or creating a store.
  - Read-only `portula org [--baton NAME]` renders it as `tree`, `mobile` (with `--width`
    from 28, for phone screens such as Claude Mobile), `markdown`, `mermaid`, or `json`.
    `portula org register`, `org update`, and `org done` maintain other nodes.
- Add `portula tui [--baton NAME] [--refresh-interval SECONDS]`, an interactive,
  read-only terminal view of the org chart and the batons (#21, #26):
  - The org chart is a tree-indented table of every layer with a detail pane; the
    batons view (`v` or `Tab`) lists each baton's state, role, parent, host, generation,
    tmux session, start folder, and handoff count.
  - `Enter` opens everything about the selected node (ancestors, children, baton) or
    baton (the whole handoff log), kept current while open; `m` previews the
    `mobile` and `mermaid` renderings; `h` shows history; `b`, `f`, and `o` filter by
    baton, role, and host; `r` reads now; `?` lists the keys.
  - The store and tmux are read off the keyboard loop, rows change in place without
    moving the cursor or the scroll position, and a missing store is never created.
- `Ctrl+] o` in a coordinator's tmux session opens `portula tui` in a popup over it, or
  `portula org` if Textual is not installed. The status bar names the key, and attaching
  gives it to a tmux server that is already running. It needs tmux 3.3 or later (#26).

### Changed

- **Breaking:** batons replace workstreams, and there is one global default (#26):
  - Without a name, `coord`, `attach`, and `handoff` act on the baton `portfolio` from
    every folder, instead of one named after the repository. Inside a coordinator they
    still act on its own baton. portula no longer asks for a name.
  - `--workstream` is gone. Use `--name` with `coord`, `attach`, and `handoff`.
  - The role `workstream-coordinator` is gone and refused.
  - JSON output has `name` in place of `workstream`, and `damaged_batons` in place of
    `damaged_workstreams`.
  - Coordinators receive `PORTULA_BATON_NAME` and `PORTULA_BATON_ROLE` in place of
    `PORTULA_BATON_WORKSTREAM`, and `PORTULA_ROLE` is their baton's role.
  - The status bar shows `baton:<name> · <role> · <folder> · gen:<N> · <host>`.
  - A 0.1.0 or 0.2.0 store is read as it is and upgraded in place, without losing a row,
    by the first command that changes something. Its workstreams become batons of the same
    name. An older portula cannot use the store after that. A coordinator that an older
    portula started keeps running and can be attached to, but cannot hand off: replace it
    with `portula coord --name NAME --host HOST --force-new`, or release it with
    `portula handoff --release --name NAME`, in a plain terminal. See
    [stores from earlier releases](https://github.com/xu-hao/portula/blob/main/docs/cli.md#stores-from-earlier-releases).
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
