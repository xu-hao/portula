---
name: coordinator-handoff
description: >-
  Use at clean turn boundaries inside a `portula coord` session
  (`PORTULA_COORD_MANAGED=1`) to check host credit with `portula handoff --check`
  and, when the active host runs low, hand the single coordinator baton to
  another host with `portula handoff --auto` or `--to`, or release it with
  `--release` when its work is finished. Post full state on the owning
  tickets first and pass only a short successor prompt.
---

# Coordinator handoff

Running `claude`, `codex`, or `agy` directly keeps manual handoffs unchanged.
Automatic cross-host coordinator handoff is opt-in and applies only inside a
single-baton `portula coord` session (`PORTULA_COORD_MANAGED=1`). The session-start
hook names the managed baton, its role, generation, and host. Inside that session,
`portula handoff` acts on its own baton from any folder, so leave `--name` out.
Never run it for another baton: each has its own coordinator. The role
(`portfolio-coordinator`, `project-coordinator`, or `epic-coordinator`) stays with
the baton across handoffs.

1. **Check only at clean turn boundaries:** between tasks or completed steps
   (never mid-edit or mid-tool sequence), run `portula handoff --check --json`.
   This evaluates each host against agroute's host limit (cutoff minus host
   reserve), and the cooldown (`cooldown_seconds`), without changing state. `rule`
   says which rule decided: portula's own percentages apply only when the quota
   command reports no agroute limits. Pass any `notices` on to the owner once.
2. **Respect owner gates and unsafe session-bound work:** never hand off
   automatically while waiting on an unsettled product or policy ruling or a
   per-operation live approval, or while a session-bound command that is unsafe
   to cut off midway (such as a package upload or data migration) is running.
   Resolve the gate or operation first; hand off manually only if the owner asks.
3. **Detach external work and transfer the single baton:** when no gate blocks
   the handoff:
   - inventory in-flight work and post full state on every owning ticket so
     external jobs keep running and the successor continues from the ticket
     comments alone (if the optional agrein handoff skill is installed, follow
     its **detach** mode);
   - name each detached coordinator (route ID, run folder, org row), which keeps
     running, and record the state of each native subagent, which stops when this
     TUI exits;
   - when `should_handoff` is `true`, write only a short successor prompt
     (pointing to those ticket comments, the immediate next checks, and the
     governing rules) and run `portula handoff --auto --prompt-file <path>
     --reason "<summary>"` (adding `--pre-create` when pre-warming a supported
     target session);
   - when quota `waiting` is set, or agroute's host-limit rule reports
     `cooldown_active`, and `handoff_requested` is `false`, post the current
     ticket state and run the same `--auto --prompt-file` command even though
     `should_handoff` is `false`. `--check` is read-only and does not register
     the request. A later `--auto` replaces the saved prompt, including when
     cooldown keeps the baton on this host;
   - if `--auto` reports `no_eligible_target` or `cooldown_active`, the active
     baton is kept. With `handoff_requested: true`, keep tickets current at
     every turn boundary and run `--auto` again when the prompt is out of date.
     Otherwise tell the owner why it did not transfer; do not release it;
   - while `handoff_requested` is true, tell the owner the host and next reset
     (`waiting`) or that the handoff is held by cooldown. A running pane loop
     checks again and hands off with the saved prompt once its checks allow it.
     Mark an org node `waiting` during an open owner gate or an operation that
     must not be cut off.
4. **Report the new holder:** state which host and baton generation now hold the
   baton and end the turn. If a managed pane loop is running, it ends this TUI
   within seconds (after a short grace window for your last output) and launches
   the successor host in place. Exit by hand (`/exit` or `Ctrl+D`) only outside a
   running pane loop, such as a `portula attach --no-loop` attachment. With no
   running loop, a saved request waits until `portula attach` starts one. Every
   successor starts in the baton's start folder; if `portula handoff` reports
   that the folder is gone, keep the baton and tell the owner. An `/exit` without
   a handoff closes the session; `portula attach --name <name>` resumes it later.
5. **Release when the work is done:** run `portula handoff --release
   --reason "<summary>"`; the managed pane ends this TUI and closes instead of
   relaunching (exit by hand only outside a supervised session).
   Releasing stops no detached coordinator: stop or report any that still runs.
6. **Answer org-chart requests:** an owner at the coordinator's own terminal can
   press `Ctrl+] o` to toggle the live org chart in a right-hand split pane
   (`Ctrl+] Left` / `Ctrl+] Right` / `Ctrl+] ;` or mouse clicks move focus; `q`
   closes it). When
   an owner asks in chat (for example from Claude Mobile, where there is no
   interactive terminal or TUI viewport) to see the running coordinator and
   worker org chart, run `portula org --format mobile` (fenced as `text` so lines
   never wrap on a phone screen), `portula org --format markdown`, or
   `portula org --format mermaid` (fenced as `mermaid` when the client renders
   diagrams), adding `--all` when finished/released nodes are requested, and
   render the output directly in your reply.

## When the host runs out of quota entirely

A host at a hard limit (a 5-hour or weekly window at 100%, or rate-limited) cannot
run this skill. The managed pane then moves the baton itself (trigger
`quota-exhausted`) to a host that agroute allows and starts it with a recovery
prompt written only from the `portula` store: the baton, the active org nodes under
it, and its latest ledger events.

- Keep the owning tickets and your org nodes current at every turn boundary: they
  are all that such a successor gets.
- The pane does not fail over while an org node under the baton is `waiting`. Mark
  a node `waiting` (`portula org update <node> --status waiting`) while an owner
  ruling or approval is pending, and set it back to `active` once it is answered.
- When you were started with such a recovery prompt, reconcile live tracker state
  first: read the owning tickets and check every listed node before you start,
  repeat, or stop anything.

For an enrolled Linux project, run `portula recover arm`, `portula recover scan`
and `portula recover status` before waiting or dispatching. Reconcile even stale
active rows against current tracker ownership, retained jobs and checkpoints.
Use the [detached handback procedure](../portfolio-coordinator/references/project-charter-and-relay.md#record-and-recover).
Preserve any unresolved delivery claim across host changes. Arm
`portula recover wait` as the portfolio's background task.

## Portable handoff surfaces

The successor may be another vendor's program, so it must be able to read and use
everything that the predecessor leaves:

- Never post handoff summaries or state to a provider-internal board or channel
  that another provider cannot read. Keep state on shared, provider-neutral
  surfaces: the owning tracker tickets and the `portula` store.
- In handoff prompts and messages, write literal, copy-pasteable URLs
  (`https://...`), `owner/repo#N` refs and raw filesystem paths, never
  `[label](target)` Markdown links or `file://` / IDE-only URI schemes.

## Direct transfer and details

`portula handoff --to <host>` transfers the baton to a named host without
consulting quota. See [automatic low-credit handoff](references/automatic-handoff.md)
for the baton lifecycle, host launch and exit mechanics, and a worked
cross-host example.
