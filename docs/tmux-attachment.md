# How Portula checks tmux attachments

Portula aims for zero recursive attachments in the isolated tmux server's
observed layout. When a tmux pane displays its own session, the client and
window can repeatedly resize each other. The check costs one read of tmux's
pane list for a caller with a terminal or inherited pane identity. It reads
the client list as well when it identifies a caller in another session on
that server.

This report covers `portula coord` and `portula attach` with tmux. On native Windows they use
Zellij, where the check is simpler; see [Zellij on Windows](#zellij-on-windows).

The check assumes the caller's file descriptors or inherited environment
identify the pane it came from, and that the pane and client lists describe
the layout when Portula attaches.

## From terminals to sessions

A tmux **pane** is a terminal within a window. A tmux **client** is a
terminal that displays a session. In the smallest recursive case, one pane
belongs to session A and the proposed client would display A in that pane.
The client's terminal and the pane's terminal are the same terminal. Portula
can refuse the request from that one match.

Portula checks the terminal devices behind file descriptors 0, 1, and 2
(standard input, output, and error). It also checks the inherited
`TMUX_PANE` identifier when the socket path in `TMUX` resolves to the
isolated server's socket. That second match covers a child launched in the
pane with all three descriptors redirected to pipes. Pane identifiers are
local to each server, so the same identifier on another socket carries no
evidence about the caller.

## From pane matches to a cycle

If a client displaying B uses a terminal that belongs to a pane of A, draw
an arrow from A to B. This is a **directed edge**, meaning A displays B and
the same observation says nothing about whether B displays A. Portula
builds these edges by matching the terminal devices in the pane and client
lists.

An attachment from B to A would add the arrow B → A. With A → B already
present, the two arrows form a **cycle**, a path that returns to its starting
session. The same rule applies through intermediate sessions. If A displays
B and B displays C, a request from C to A closes a cycle of three edges.
Portula starts at the destination and follows existing edges. It refuses
when it reaches any session containing the caller. Each visited session is
expanded once, so even a loop already present in the listing cannot keep the
search running.

| Existing attachments | Attempt | Decision |
| --- | --- | --- |
| No edges | A → A | Refuse the self-attachment. |
| A → B | B → A | Refuse the two-edge cycle. |
| A → B and B → C | C → A | Refuse the three-edge cycle. |
| No edges on the server | A → B | Allow the attachment candidate. |
| Caller in another tmux server | Outer server → A | Allow the attachment candidate. |
| Caller in A requests `--no-attach` or `--print-command` | No client requested | Skip the attachment check. |

Detaching the client that creates A → B removes that edge. The next check
reads tmux again, so a request from B to A can proceed if there is no other
path back to B. No history is needed when the server starts.

## Zellij on Windows

Nothing above runs on native Windows. There, portula refuses to attach when the inherited
`ZELLIJ_SESSION_NAME` equals the destination session, that is, from inside the coordinator's
own session. It builds no graph of clients, so a longer cycle is not detected. Take
A → B from the table: a request from B to A is refused with tmux, but with Zellij the caller
is in B, B is not A, and the attachment goes ahead. In both cases `--no-attach` and
`--print-command` skip the check. See
[the Zellij backend](mux-backend.md#the-zellij-backend-on-native-windows) for the rest of
that backend.

## Limits and verification

The check applies to clients on the destination server that use a pane
terminal directly. A client on a separate socket or on an unrelated
pseudo-terminal can hide an existing display relationship. If a caller
also has no matching terminal or inherited pane identity, Portula has no
evidence that it came from the destination server. The pane and client
reads and the attachment are separate operations, so concurrent changes
can make the observed layout stale. The check guards `portula coord` and
`portula attach`. A raw tmux command runs independently.

The CLI tests recreate the layouts with real tmux sessions, verify both
allowed and refused requests, and check that refusals leave client counts
and window height intact. Run the scenarios with
`python -m pytest -q tests/test_coord_tmux.py -k 'session_to_itself or session_cycle or same_server_strips or canned_tmux_status or attach_plan_inside'`.
