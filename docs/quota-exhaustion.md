# How portula decides that a host has nothing left

This report explains three rules in `portula.quota`: when the coordinator should leave its
host early, and for which other host ([the host limit](#leaving-early-agroutes-host-limit));
when to ask `agroute` for new usage figures; and when the host that runs the coordinator has
no quota left. It is for engineers
who have not worked with provider rate limits. The settings and the command reference are in
[CLI, state, and hooks](cli.md), under "Quota evaluation".

All three rules are implemented and tested. The pane loop of `portula coord` calls them while a
host runs and moves the baton away from a host that has nothing left;
[the baton protocol](baton-protocol.md#failing-over-when-the-holder-has-no-quota-left)
explains that failover.

## Objective and tradeoffs

**Objective:** make the time that a coordinator spends on a host that can do nothing, in
seconds, as small as possible, without ever reporting that state for a host that still has
quota.

**What it gives up:**

- A host with 1% left is left alone, although it will stop soon. Leaving early is the job of
  `portula handoff --auto`, which acts at agroute's host limit.
- Unknown usage counts as "not exhausted", so a host that reports nothing is never
  left automatically.
- New figures are not free: a **probe** (`agr usage probe`, which asks each enabled host for
  its usage now) takes seconds and may itself use quota. portula limits how often it happens,
  so by default it may learn of a change only after 600 seconds, a poll and a probe.

**Assumptions:**

1. A percentage in a snapshot is the provider's own figure, and its `measured_at` or
   `observed_at` says when it was taken.
2. The shared 5-hour and 7-day windows can stop a host; agroute may also refuse it at a
   model-tier window limit.
3. Within one window, usage only grows. It falls only when the window resets.
4. `agroute` and portula run on one machine, with one clock.
5. The caller polls, and passes back the time of its last probe and the snapshot it last got.
6. `agr usage show` prints empty and dropped windows as described under
   [figures that the tool takes back](#figures-that-the-tool-takes-back) (seen with
   agroute 0.20.0).

The worked quota decisions below use fake `agr usage show --json` snapshots. Windows
behavior was not run.

## Terms

| Term | Plain meaning | Number to show |
| --- | --- | --- |
| Window | A period with its own allowance: `session_5h` or `weekly_7d` | 2 per host |
| `used_pct` | The share of a window's allowance already spent | 40 means 60% is left |
| `reset_at` | When the window starts again from 0% | A 100% window that reset 1 second ago no longer counts |
| Cutoff | The used share at which agroute stops sending work to a host, `max_weekly_used_pct` and its siblings | 95% |
| Host reserve | The host's protected credit, represented by a percentage reserve and calibrated dollars | 5% |
| Running-route reserved credit | Calibrated credit already committed to routes that are running | \$50 of \$500 |
| Host limit, $L$ | The lower of the percentage and calibrated dollar limits; from there agroute no longer allows the host as coordinator | 95% - 5% = 90% used |
| Headroom | The smallest $L - u$ over the windows that count. Without agroute's limits, 100 minus the largest `used_pct` | Limit 90%, windows at 40% and 30%: 50%. Without limits: 60% |
| Hard exhaustion | The host can do nothing now | A window at 100%, or `rate_limited` |
| `rate_limited` | The provider is refusing requests, whatever the percentages say | `true` alone is enough |
| Snapshot | One report of every host's windows, from `agr usage show --json` | Read in at most 30 s |
| Staleness bound, $T$ | The age beyond which a figure is asked for again | 600 s: 600 s old is current, 601 s is not |
| Hysteresis | A gap between the level that makes you leave and the level you accept. Used only without agroute's limits | Leave at 10% left, accept at 25% |
| `host_priority` | The order in which eligible hosts are preferred | `agy`, `claude`, `codex` |

## Leaving early: agroute's host limit

**Objective:** maximize the coordinator's share of quota used before handoff, measured in
percentage points of each window, while selecting only hosts agroute allows and leaving once
agroute refuses the active host. This uses the owner's quota limits without adding a second
percentage margin in portula. A running coordinator can keep working while it waits; the host
limit does not terminate that process.

**What it gives up:** there is no margin. A target 0.1 points under its limit is accepted and
may reach it within minutes. A changing dollar reserve can also make agroute allow a host
again before a quota window resets. Portula follows agroute's current verdict; the automatic
handoff cooldown limits how quickly the baton can move again.

Take one host with a cutoff of 95%, a host reserve of 5% and one window at $u = 84$. Its host
limit is $L = 95 - 5 = 90$ and its headroom is $L - u = 6$. The coordinator stays. At
$u = 90$ the headroom is 0 and agroute reports `eligible_as_host_native: false`, with the
reason. Two things extend this:

- **Dollar reserves can lower the limit.** agroute estimates what a window is worth. The
  percentage limit is `cutoff - host_reserve_pct`; the calibrated dollar limit is
  `max(0, 100 - 100 * (reserve_credit_usd + reserved_credit_usd) / calibrated_credit_usd)`. The
  smaller limit decides; for a tier pool, `max_tier_used_pct` can lower it again. For a
  \$500 window, a \$50 dollar reserve and \$50 already reserved for running routes hold back
  \$100, or 20%, so the dollar limit is 80%. With a 95% cutoff and a
  5% percentage reserve, the effective limit is 80%, not 90%. At 75% used the headroom is
  `80 - 75 = 5` points. The CLI test
  `test_credit_reserved_for_running_routes_lowers_the_host_limit` recomputes this case.
- **Each window has its own limit.** The headroom is the smallest difference, not the limit
  minus the fullest window: with $L = 80$ for 5 hours and $L = 90$ for the week, usage of
  75 / 80 leaves $\min(5, 10) = 5$. A window without a figure does not count.

$$ h = \min_{w \in W} (L_w - u_w) $$

**The headroom is what portula shows and ranks by. The decision itself is agroute's
verdict**, so rounding in portula cannot disagree with it. In the table Codex holds the
baton and Claude is the only possible target. A cell is the used share of the week, then the
cutoff; the host reserve is 5%.

| Codex | Claude | Headroom of Codex | Headroom of Claude | Decision |
| --- | --- | --- | --- | --- |
| 84 of 95 | 20 of 95 | 6 | 70 | healthy |
| 84 of 88 | 20 of 95 | -1 | 70 | handoff_recommended |
| 92 of 100 | 20 of 95 | 3 | 70 | healthy |
| 90 of 95 | 89.9 of 95 | 0 | 0.1 | handoff_recommended |
| 90 of 95 | 90 of 95 | 0 | 0 | no_eligible_target |
| 90 of 95 | unknown of 95 | 0 | unknown | handoff_recommended |

The simplest alternative, the two fixed percentages that portula used before (leave at 10%
left, accept from 25% left), gets three of these wrong: it leaves in row 3, 3 points early,
and it refuses Claude in rows 4 and 6 although agroute allows it. In row 6 agroute allows the
host and reports no usage, which is what a window looks like that has just reset. Such a host
is accepted, after every host with known headroom.

**Antigravity** has two quota buckets, and agroute allows the host while a model of either
one can run. Its headroom is that of the bucket with the most room, not the fuller one that
the top level of the snapshot shows.

### When no host is under its limit: wait

portula then waits. The baton stays, nothing is released, and `--force` changes nothing.
`handoff --check`, `handoff --auto` and the status bar name the hosts, the first to come back
first, and the time when that window resets if agroute reports it. A model-tier refusal is
included; its reset time is shown when the tier window reports one. For one blocked pool with
two full windows, the pool is back at the later of those two resets.

`portula handoff --auto` is also a **request**: after a read-only `--check` reports waiting,
`--auto` must run to store the prompt and reason. A running `portula coord` pane looks again
every `quota_check_seconds` (60), and makes the handoff once agroute allows a host. A saved
request expires when the limiting active window resets; without a reported reset time it
cannot expire by time alone. A request with no prompt does not replace the recovery prompt
when the active host becomes exhausted. The [baton protocol](baton-protocol.md#a-requested-handoff-that-waits)
describes that part.

### When the rule must not trigger

- **Limits of 100%.** Then $L = 100$ and there is no early point to leave at. The coordinator
  stays until its quota is used up. `handoff --check` says so in one line, so that a missing
  reserve is noticed.
- **A host that is under its limit**, however little is left.
- **A host agroute allows**, even if a restored figure from an earlier read is above its host
  limit. Restored usage can describe headroom, but it cannot override the native eligibility
  verdict when portula decides whether a target is allowed.
- **A snapshot without agroute's limits**: an older agroute, or a `quota_cmd` that reports no
  `quota_limits`. The two percentages of `portula.toml` decide, as before:
  leave when $100 - \max u \le$ `low_headroom_pct` (10), accept from
  `min_target_headroom_pct` (25) on. Every output names the rule that decided. If the file
  sets one of these keys while agroute's limits decide, the output says that it is not used
  and what to set in agroute.
- **A missing figure.** After a failed probe a window can lose its percentage while it is
  still running. If agroute still refuses the host, portula respects that refusal. If agroute
  says it allows the host, the missing or restored usage does not create a second refusal rule.

## From one window to a decision

This section and the next are about a host that has *nothing* left.

Take one host with one window. Let $u$ be its `used_pct`. What is left of the window is
$100 - u$, and the host has nothing left exactly when $u \ge 100$. At $u = 99$ it still has
1%, so nothing happens. agroute's host limit plays no part in this test: past it a host
still works.

Three things spoil this simple test, and each adds one condition.

- **The figure may be unknown** (`null`). Reading it as 100 would leave every host that has
  not reported yet; reading it as 0 would accept it as a target with 100% headroom. So it is
  neither: an unknown window does not count.
- **The window may have reset.** A figure of 100 whose `reset_at` has passed describes a
  window that no longer exists. Without this condition, portula would switch hosts 1 second
  after the quota came back. Such a window does not count until a new figure arrives.
  `agr usage show` already prints it as empty; a custom quota command may still print the old
  figure and time.
- **There are two windows.** Either one stops the host, so what is left is set by the fuller
  one. With $W$ the set of windows that have a known $u_w$ and have not reset:

$$ r = 100 - \max_{w \in W} u_w $$

When $W$ is empty, $r$ is unknown. The active host is hard-exhausted when some $w$ in $W$ has
$u_w \ge 100$, or when `rate_limited` is true. This part is exact.

| 5h used | 7d used | Rate-limited | 5h window | Exhausted | Reasons |
| --- | --- | --- | --- | --- | --- |
| 40 | 30 | no | resets in 1 h | no | — |
| 99 | 30 | no | resets in 1 h | no | — |
| 100 | 30 | no | resets in 1 h | yes | `session_5h_exhausted` |
| 30 | 100 | no | resets in 1 h | yes | `weekly_7d_exhausted` |
| 100 | 30 | no | reset 1 s ago | no | — |
| unknown | unknown | no | — | no | — |
| unknown | unknown | yes | — | yes | `rate_limited` |
| 100 | 100 | yes | resets in 1 h | yes | `session_5h_exhausted`, `weekly_7d_exhausted`, `rate_limited` |

## Which host can take over

A **target** must be enabled, not rate-limited, not in a cooldown, and
`eligible_as_host_native` (the rules of a handoff). With agroute's limits that is the whole
rule: a target is accepted up to its host limit.

**Without them** what it has left must also be known, above 0, and at least
`min_target_headroom_pct`, $m$, 25 by default. The gap between leaving at 0% and
accepting at 25% is the hysteresis: a target at 1% left would be exhausted again almost at
once. The separate "above 0" matters only when $m = 0$, where $r \ge m$ alone would accept a
host that has nothing left. The table is for this case.

Eligible targets follow `host_priority`, not headroom. In the table the active host is
`claude`, which is exhausted, and each cell is 5h used / 7d used.

| `agy` | `codex` | $m$ | Eligible targets |
| --- | --- | --- | --- |
| 20 / 20 | 20 / 20 | 25 | `agy`, `codex` |
| 80 / 20 | 20 / 20 | 25 | `codex` |
| 75 / 75 | 0 / 0 | 25 | `agy`, `codex` |
| 100 / 20 | 80 / 20 | 0 | `codex` |
| 76 / 20 | unknown | 25 | none |

With no eligible target the host is still reported as exhausted, but none is recommended.
The third row shows the cost of following priority: `agy` with 25% left comes before `codex`
with 100% left.

## Figures that the tool takes back

`agr usage show` does not print everything it has measured. A window can lose its figure in
three ways, and can also never have had one:

| What happened | `used_pct` | `reset_at` | Observation time | Probe | Figure kept from before |
| --- | --- | --- | --- | --- | --- |
| The window has reset | `null` | `null` | none | yes | no |
| An old figure after a failed probe | `null` | kept | kept | yes | yes |
| The provider says it has no figure | `null` | `null` | kept | no | no |
| A refusal is lifted early (window marked `allowed`) | `null` | kept | new | yes | no |

The first shape is also how a window that was never reported looks. The second is the
dangerous one: a 100% figure disappears while its window is still running, and a full host
would read as unknown. Since usage only grows within a window (assumption 3), the last figure
seen for the same `reset_at` is still a lower bound, so `refresh_usage_snapshot` puts it back.
It takes it from its own first read, or from `previous`, the snapshot of the caller's last
call. This applies after every read, because a probe of all hosts exits successfully even
when one host's check failed.

The exception is the fourth shape. A provider can lift a refusal before the window ends,
against assumption 3, and `agr` then marks the window `allowed`. Putting 100% back would
report a host that has access as exhausted, so a window with that mark stays unknown.

## When to ask for new figures

Only enabled hosts are considered, because a probe asks no other. A host's evidence is
**outdated** when

- it is **missing**: no window has a percentage (and there is no refusal), a percentage has no
  time, or one window has no percentage beside a measured one, unless the provider reported
  it empty (the third shape); or
- it is **stale**: older than $T$, the `quota_stale_after_seconds` setting (a refusal without
  percentages is as old as the host's `updated_at`); or
- a window has **reset**: its `reset_at` has passed. With `agr` the current snapshot no longer
  says so, and `previous` does.

Probing whenever something is outdated has a flaw. A host that is enabled but signed out
never produces a figure, so every poll would probe it again. The same holds for an idle
host, whose 5-hour window stays empty. So a probe within the last $T$ seconds, recorded by
agroute for that host (`probe.attempted_at`) or remembered by the caller (`last_probe_at`),
suppresses the next. One exception: a window that reset after that attempt is news it could
not have reported. Without `previous` the time of the reset is unknown, so the exception
cannot apply, and the empty window waits for the limit like any missing figure.

| Evidence | Measured | Last probe | Probe now |
| --- | --- | --- | --- |
| 5h 40, 7d 30 | 600 s ago | never | no |
| 5h 40, 7d 30 | 601 s ago | never | yes |
| none | — | never | yes |
| none | — | 599 s ago | no |
| none | — | 600 s ago | yes |
| 5h blank, 7d 30 | 60 s ago | never | yes |
| 5h blank, 7d 30 | 60 s ago | 120 s ago | no |
| 5h blank after a reset 60 s ago | 60 s ago | 120 s ago | yes |
| 5h blank after a reset 60 s ago | 60 s ago | 30 s ago | no |

A blank window has no percentage and no times. "After a reset" means that `previous` named
a `reset_at` for it.

The gain over probing at every poll, for one host that can never report, polled every 60
seconds for one hour:

| Staleness bound | Probes with the limit | Probes without |
| --- | --- | --- |
| 600 s | 6 | 60 |
| 300 s | 12 | 60 |

The limit on repeats is a heuristic about cost, not a correctness rule.

## How long one call and one detection can take

A call reads the snapshot (at most 30 s), runs the probe (at most
`quota_probe_timeout_seconds`, 60 s), ends it (at most 2 s for it to stop cleanly and 2 s
after the kill), and reads the snapshot again (at most 30 s): at most 124 seconds with the
defaults. A healthy call is one read. A caller that must stay responsive has to make the call
away from its main loop.

If a host runs out just after it was measured, and nothing records that on its own, the
figure stays current for 600 s. With a 60 s poll, the call that probes starts within 660 s,
and its result is in by 784 s. This bound holds only when the probe succeeds.

The probe gets no input. On Linux and macOS it also runs in its own session, so the
coordinator's terminal cannot interrupt it. Windows has no such session: there a console
interrupt may reach the probe (not verified). At the time limit portula first asks `agr` to stop, so that it can
end what it started, and then kills the process group. Its error output goes to a file, so a
process that stays behind cannot keep the call waiting.

## Scenarios

| Scenario | What happens |
| --- | --- |
| Healthy steady operation | One read per poll; no probe while every window has a figure under 600 s old; not exhausted |
| Idle host with an empty 5-hour window | About one probe per 600 s, even when everything else is current |
| Sudden exhaustion | The first snapshot that shows 100%, or a refusal, reports it |
| Usage moving near the limit | By assumption 3 it only grows, so the answer flips once per window, at 100, not back and forth |
| Recovery | At `reset_at` the old figure stops counting at once; a caller that passes `previous` probes at its next call |
| Cold start, no usage anywhere | One probe; if still nothing, not exhausted, and no other probe for 600 s |
| Must **not** act | Exhaustion: unknown usage, 99% used, a reset window, low credit only. A switch: no eligible target. A probe: a disabled host |

## When a probe or a source fails

| Situation | Result | Reason reported |
| --- | --- | --- |
| Nothing outdated | `fresh` | — |
| Probe succeeded | `refreshed` | — |
| `quota_cmd` is set | `skipped`, snapshot returned | `custom_quota_cmd` |
| Probe already made within $T$ | `skipped`, snapshot returned | `recently_attempted` |
| Probe exits with an error | `skipped`, snapshot read again | `probe_failed` |
| Probe exceeds its time | `skipped`, snapshot read again | `probe_timeout` |
| Second read fails | `skipped`, first snapshot returned | `snapshot_reread_failed`, or the probe's reason |
| `agr` absent from `PATH`; no `quota_cmd` | `skipped`, no snapshot | `agr_not_found` |
| `agr` found on `PATH` as a Windows batch file whose path `cmd.exe` would alter; no `quota_cmd` | `skipped`, no snapshot | `agr_refused` |
| `quota_cmd = []` | `skipped`, no snapshot | `quota_disabled` |

The unavailable-source reason and its detail describe the same executable lookup. If that
lookup finds no `agr`, the reason is `agr_not_found`, even if an executable appears on `PATH`
immediately afterward. If it finds a batch-file path that `cmd.exe` would alter, the reason
is `agr_refused`, even if that file then disappears. Each failure takes 1 lookup; a second
lookup could give a different answer and make the reason contradict the detail. Neither
case launches a snapshot command or a probe. A later refresh call searches again and can
recover when a usable executable is available. This keeps the diagnostic consistent; it
does not freeze `PATH` or guarantee that a successfully resolved executable remains present
until launch.

The first snapshot command failing is an error, as it is for `handoff --check`: there is then
nothing to evaluate.

## Limits

- **Provider figures (assumption 1)** can lag or be rounded: a host may refuse at a reported
  99%. It is then reported only if agroute records the refusal as `rate_limited`. Otherwise
  nothing detects it, and `portula handoff` by hand is the way out.
- **Other limits (assumption 2).** Per-model limits, which agroute lists under `tiers`, are
  read to name a tier reset in the waiting report. They do not add another target refusal
  rule; agroute's `eligible_as_host_native` verdict decides. Antigravity's two buckets also
  contribute to its displayed headroom. A target can be allowed for a model that the
  coordinator does not use. Nothing bounds this.
- **Dollar reserves change.** agroute learns what a window is worth, and the reserved credit
  for running routes changes as routes start and finish. The effective host limit can move
  while the window runs, and agroute can allow a host again without a reset. Portula follows
  the current verdict; `cooldown_seconds` (1800) bounds how often an automatic handoff moves
  the baton.
- **No margin.** A target close to its limit can reach it before it has done anything useful.
  `host_reserve_pct` in agroute is the safeguard: the running coordinator can keep working
  past the handoff limit while its window remains under agroute's cutoff.
- **Old figures.** `evaluate_hard_exhaustion` does not look at age. A restored 100% window
  stays exhausted until its `reset_at`, unless the new report marks that window `allowed`.
  That mark prevents a lifted refusal from looking exhausted, but also means a later failed
  probe can leave the window unknown. For early handoff, restored usage cannot refuse a host
  whose current `eligible_as_host_native` is true. A figure that was put back can be as old as
  its window.
- **Figures that cannot be put back.** A figure that `agr` dropped before the caller's first
  call, or while the caller passed no `previous`, is lost: the window reads as unknown, and a
  full host may be reported as not exhausted until a probe succeeds. The same holds for a
  window without a `reset_at`, which cannot be told apart from its successor.
- **A changed tool (assumption 6).** If `agr` printed dropped or reset windows differently,
  figures might not be put back, and a reset might be noticed only when other figures grow
  old. No check detects such a change.
- **Hosts that cannot start.** Whether a host is installed is not checked, so a missing one
  can be named as a target. `unstartable` excludes the hosts a caller lists in it, with a
  reason for each; portula's own list for handoffs holds only the hosts that Windows would
  run as a batch file. Without it such a host can be named too. The coordinator refuses to
  start either kind.
- **Back and forth.** The function does not apply `cooldown_seconds`. If two hosts' figures
  are wrong or old, a caller that acts on every answer could move between them repeatedly.
  Only the caller can bound that.
- **A refusal after its end.** `rate_limited: true` counts even if `cooldown_until` has
  passed. agroute clears both together; a custom quota command must do the same.
- **One clock (assumption 4).** A clock moved back makes figures look current for longer and
  a recorded attempt in the future is ignored.
- **A forgetful caller (assumption 5).** Without `last_probe_at`, a probe that was stopped
  before agroute recorded it is repeated at the next poll, so each poll can take the full
  time above. Without `previous`, a reset just after a probe is noticed up to $T$ late. No
  lock stops two callers from probing at once.
- **Processes left behind.** A process that moved to a session of its own survives the kill,
  unless `agr` ended it while stopping. If portula itself is killed during a probe, nothing in
  portula ends that probe. Without process groups (Windows), only `agr` itself is killed; the
  probe is not verified there.

## Checking this report

The decision, target, window-shape, probe and polling tables and the 124 s and 784 s totals
are recomputed by the second file below. The \$500 running-route reserve example is checked by
`test_credit_reserved_for_running_routes_lowers_the_host_limit`; the terms, other scenarios
and failure tables are not. The first file's
`test_an_unavailable_source_keeps_the_first_lookup_failure` checks the 1-lookup failure
classification with changing and stable finder results:

```sh
python -m pytest -q tests/test_quota_refresh.py tests/test_quota_refresh_report.py tests/test_agroute_host_limit.py::test_credit_reserved_for_running_routes_lowers_the_host_limit
```
