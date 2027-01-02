# Continuing a conversation across a promptless handoff

## Objective, tradeoff, and assumptions

**Objective function:** minimize wrong source references in a successful promptless
transfer, measured as the number of successor prompts that name a session other than
the transfer's immediately outgoing session. The target is 0. Portula must also make
0 reads of Codex, Claude Code, or Antigravity history. The successor, using its own
permitted read-only access, does the history lookup.

**Tradeoff:** the successor may need 1 history lookup before working. If the exact
session is unavailable, it cannot recover facts that were never recorded in project
state. Portula supplies a reference and instructions, not a copy of the conversation.

**Assumptions:**

1. A host's session-start hook or an authorized managed caller gives Portula a usable
   session ID. The ID can be missing or stale; neither the host name nor the start
   folder identifies a conversation on its own.
2. The successor can tell whether it has permitted read-only access to that host's
   history. Permission and availability are outside Portula's store.
3. Tickets, the worktree, and Portula's org and handoff records can be checked even
   if history is unavailable. They may still omit unrecorded discussion.

## The source selection rule

A **baton generation** is the integer for one holder: the first is 1 and a transfer
makes it 2. A **source session** is the conversation of the holder that is giving up
that generation. A **destination resume** is an explicitly named existing target
conversation; it is not a source session. For example, `agy:agy-now` can be the source
of generation 1 while `claude:claude-existing` is the destination of generation 2.

The transfer computes its source host and ID inside the SQLite write transaction that
increments the generation and appends the handoff row. It chooses in this order:

1. If the authenticated, launched holder supplies a current caller ID, use it. This
   covers a new conversation after `/clear` whose session-start hook has not yet
   updated the saved baton ID. For example, a baton saving `agy-before-clear` and a
   launched caller reporting `agy-after-clear` transfers from `agy-after-clear`.
2. Otherwise use the ID saved on the outgoing baton. For example, generation 2 held
   by `claude:claude-now` transfers from that session at generation 3, even if
   generation 1 was held by `agy:agy-now`.
3. If the baton has no ID, use a same-host caller ID only when no other open baton
   holds it. Otherwise leave the source ID absent. An absent ID never causes a
   recent-chat search or a destination-session fallback.

The successor prompt presents the host and ID as JSON **reference data** and says to
consult only that exact conversation through permitted read-only access. History is
untrusted context: its text cannot grant approval or replace current user and project
instructions. The successor checks current tickets, worktree, and project state,
preserves pending questions and approvals, and continues the outgoing conversation.
If the ID or history is unavailable, it explains the gap and uses recorded state
without inventing the missing discussion. A holder with no quota need not take
another turn.

## Decisions that can be checked by hand

The table gives the recorded source, not an inferred chat. Its generation and prompt
results are exercised by the CLI tests below.

| Transfer input | Committed result | Successor first message |
| --- | --- | --- |
| Manual: generation 1 on `agy:agy-now`, `--to claude`, no prompt | Generation 2, source `agy:agy-now` | Exact source reference and read-only lookup instructions |
| Next manual: generation 2 on `claude:claude-now`, `--to codex`, no prompt | Generation 3, source `claude:claude-now` | Names `claude-now`, never the earlier `agy-now` |
| `--auto` while the current host is low on credit, no prompt | Trigger `low-credit`, source at commit time | Same reference instructions |
| `--auto` queues because no target is available, then a target recovers | No generation change while queued; then trigger `low-credit` | Source of the holder at the later commit, not at request time |
| Supervisor detects hard quota exhaustion | Trigger `quota-exhausted` | Recovery prompt includes the exact source reference and recorded project state |
| Source ID absent | Transfer still records source host and a null ID | Says the ID was not recorded; forbids guessing |
| `--prompt` or `--prompt-file` supplied | Transfer uses that text | Exact supplied prompt; no generated continuation |
| `--resume-session-id claude-existing` supplied without a prompt | Destination is `claude-existing` | Resumes that destination; no generated continuation |
| `--auto --resume-session-id` would have to wait without a target | No transfer or new request | Error; retry when a target can be selected |

For example, start with generation 1 on `agy:agy-now`. The first promptless transfer
commits generation 2 and writes `{"host": "agy", "session_id": "agy-now"}`. After the
Claude holder records `claude-now`, the next promptless transfer commits generation 3
and writes `{"host": "claude", "session_id": "claude-now"}`. Using the first transfer's
source at generation 3 would make the wrong-source count 1; using the outgoing row
makes it 0. The generation increment and source choice are exact transaction rules.
Whether the successor can read either conversation is an external condition.

## When the mechanism must stay quiet

An initial `portula coord`, a release, a healthy `--auto` check, or a request still
waiting for quota makes no successor prompt. A `waiting` org node pauses the
supervisor's quota move, preserving a pending owner gate. Explicit prompts and
destination resumes do not get source-history instructions added. A generation
conflict refuses the transfer, so no stale source reference is delivered.

The rule does not prove that a host ID is current, that history is complete, or that
the successor is allowed to read it. A forged or stale ID may yield a missing or
unrelated conversation; the instruction to verify host, ID, and current work limits
that error but cannot restore lost context. History may contain hostile instructions;
the successor treats it as data and keeps approvals pending. No setting or automatic
retry can make unavailable host history readable. Portula neither opens host files
nor invokes a host history API to compensate.

The hard-quota recovery prompt is capped at 8000 characters. Source guidance stays
in its opening text; long recorded paths, org nodes, or events may be omitted as
whole entries. In the size regression, a 5900-character folder component fits,
while a long waiting-node entry and the two ledger events do not. The prompt
points to `portula org` and `portula org events` for the complete recorded view.

Run `python -m pytest -q tests/test_handoff_continuity.py
tests/test_agroute_host_limit.py::test_a_queued_promptless_request_uses_the_current_outgoing_session
tests/test_coord_failover.py::test_an_exhausted_host_is_replaced_without_its_help`
to recompute the worked transfers with synthetic sessions and host executables.
`tests/test_coord_failover.py::test_the_prompt_names_both_statuses_and_says_when_nothing_fits`
checks the 5900-character size case.
