# How portula decides that a host has nothing left

This report explains two rules in `portula.quota`: when to ask `agroute` for new usage
figures, and when the host that runs the coordinator has no quota left. It is for engineers
who have not worked with provider rate limits. The settings and the command reference are in
[CLI, state, and hooks](cli.md), under "Live refresh and hard exhaustion".

Both rules are implemented and tested. The pane loop of `portula coord` calls them while a
host runs and moves the baton away from a host that has nothing left;
[the baton protocol](baton-protocol.md#failing-over-when-the-holder-has-no-quota-left)
explains that failover.

## Objective and tradeoffs

**Objective:** make the time that a coordinator spends on a host that can do nothing, in
seconds, as small as possible, without ever reporting that state for a host that still has
quota.

**What it gives up:**

- A host with 1% left is left alone, although it will stop soon. Leaving early is the job of
  `portula handoff --auto`, which acts at 10% by default.
- Unknown usage counts as "not exhausted", so a host that reports nothing is never
  left automatically.
- New figures are not free: a **probe** (`agr usage probe`, which asks each enabled host for
  its usage now) takes seconds and may itself use quota. portula limits how often it happens,
  so by default it may learn of a change only after 600 seconds, a poll and a probe.

**Assumptions:**

1. A percentage in a snapshot is the provider's own figure, and its `measured_at` or
   `observed_at` says when it was taken.
2. The two shared windows, 5 hours and 7 days, are what stops a host.
3. Within one window, usage only grows. It falls only when the window resets.
4. `agroute` and portula run on one machine, with one clock.
5. The caller polls, and passes back the time of its last probe and the snapshot it last got.
6. `agr usage show` prints empty and dropped windows as described under
   [figures that the tool takes back](#figures-that-the-tool-takes-back) (seen with
   agroute 0.20.0).

## Terms

| Term | Plain meaning | Number to show |
| --- | --- | --- |
| Window | A period with its own allowance: `session_5h` or `weekly_7d` | 2 per host |
| `used_pct` | The share of a window's allowance already spent | 40 means 60% is left |
| `reset_at` | When the window starts again from 0% | A 100% window that reset 1 second ago no longer counts |
| Headroom | 100 minus the largest `used_pct` of the windows that count | Windows at 40% and 30%: headroom 60% |
| Hard exhaustion | The host can do nothing now | A window at 100%, or `rate_limited` |
| `rate_limited` | The provider is refusing requests, whatever the percentages say | `true` alone is enough |
| Snapshot | One report of every host's windows, from `agr usage show --json` | Read in at most 30 s |
| Staleness bound, $T$ | The age beyond which a figure is asked for again | 600 s: 600 s old is current, 601 s is not |
| Hysteresis | A gap between the level that makes you leave and the level you accept | Leave at 0% left, accept at 25% |
| `host_priority` | The order in which eligible hosts are preferred | `agy`, `claude`, `codex` |

## From one window to a decision

Take one host with one window. Let $u$ be its `used_pct`. The headroom is $100 - u$, and the
host has nothing left exactly when $u \ge 100$. At $u = 99$ it still has 1%, so nothing
happens.

Three things spoil this simple test, and each adds one condition.

- **The figure may be unknown** (`null`). Reading it as 100 would leave every host that has
  not reported yet; reading it as 0 would accept it as a target with 100% headroom. So it is
  neither: an unknown window does not count.
- **The window may have reset.** A figure of 100 whose `reset_at` has passed describes a
  window that no longer exists. Without this condition, portula would switch hosts 1 second
  after the quota came back. Such a window does not count until a new figure arrives.
  `agr usage show` already prints it as empty; a custom quota command may still print the old
  figure and time.
- **There are two windows.** Either one stops the host, so the headroom is set by the fuller
  one. With $W$ the set of windows that have a known $u_w$ and have not reset:

$$ h = 100 - \max_{w \in W} u_w $$

When $W$ is empty, $h$ is unknown. The active host is hard-exhausted when some $w$ in $W$ has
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
`eligible_as_host_native` (the rules of a handoff). Its headroom must also be known, above 0,
and at least `min_target_headroom_pct`, $m$, 25 by default. The gap between leaving at 0% and
accepting at 25% is the hysteresis: a target at 1% left would be exhausted again almost at
once. The separate "above 0" matters only when $m = 0$, where $h \ge m$ alone would accept a
host that has nothing left.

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
| `agr` absent; no `quota_cmd` | `skipped`, no snapshot | `agr_not_found` |
| `agr` is a Windows batch file whose path `cmd.exe` would alter; no `quota_cmd` | `skipped`, no snapshot | `agr_refused` |
| `quota_cmd = []` | `skipped`, no snapshot | `quota_disabled` |

The first snapshot command failing is an error, as it is for `handoff --check`: there is then
nothing to evaluate.

## Limits

- **Provider figures (assumption 1)** can lag or be rounded: a host may refuse at a reported
  99%. It is then reported only if agroute records the refusal as `rate_limited`. Otherwise
  nothing detects it, and `portula handoff` by hand is the way out.
- **Other limits (assumption 2).** Per-model limits, which agroute lists under `tiers`, are
  not read, for the active host or for a target. Nothing bounds this.
- **Old figures.** `evaluate_hard_exhaustion` does not look at age. A 100% window stays
  exhausted until its `reset_at`, which is right by assumption 3. If a provider lifts a
  refusal earlier, against that assumption, the old 100% lasts until a probe reports
  something else for the window. For a figure that was put back, a report with no percentage
  and the same `reset_at` counts only if it marks the window `allowed`, so a refusal lifted
  without that mark keeps 100% until `reset_at`. The mark also has a cost: a figure that a
  failed probe drops from a window already marked `allowed` is not put back, and that window
  reads as unknown. An old, low figure can make a full host look like a good target. A figure
  that was put back can be as old as its window.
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
are recomputed by the second file below; the terms, scenarios and failure tables are not:

```sh
python -m pytest -q tests/test_quota_refresh.py tests/test_quota_refresh_report.py
```
