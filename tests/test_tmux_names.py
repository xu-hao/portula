"""Portable checks for tmux target names and status formatting."""

import hashlib
from pathlib import Path

from portula.coord import format_status_left, tmux_session_name, tmux_socket_name


def test_session_names_and_status_text_cannot_break_tmux_targets_or_formats() -> None:
    assert tmux_session_name("demo") == "portula-demo"
    dotted = tmux_session_name("a.b:c")
    assert dotted.startswith("portula-a_b_c+") and "." not in dotted and ":" not in dotted
    # However a name is chosen, it cannot equal the session name of another baton.
    assert tmux_session_name(dotted.removeprefix("portula-")) != dotted
    assert dotted == tmux_session_name("a.b:c")
    assert dotted != tmux_session_name("a_b_c") == "portula-a_b_c"
    for state_root in (Path("/x/state"), Path("relative/../state")):
        digest = hashlib.sha256(str(state_root.resolve()).encode()).hexdigest()[:12]
        assert tmux_socket_name(state_root) == f"portula-{digest}"
    assert tmux_socket_name(Path("/x/state")) != tmux_socket_name(Path("/y/state"))
    rendered = format_status_left(repo="r#(touch pwned)", name="w#{pane_id}", generation=3, host="agy")
    assert "baton:w##{pane_id} · r##(touch pwned) · gen:3 · agy" in rendered
