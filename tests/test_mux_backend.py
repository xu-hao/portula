"""Public multiplexer contract and CLI boundary tests with an isolated tmux shim."""

from dataclasses import FrozenInstanceError
import io
import json
from pathlib import Path
import sys

import pytest

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="exercises the POSIX tmux backend with shell stubs")

from portula.cli import main
from portula.config import load_config
from portula.coord import resolve_tmux_target, tmux_session_state, tmux_session_states
from portula.mux import (
    MuxBackend,
    MuxInstance,
    MuxProbe,
    MuxTarget,
    TmuxBackend,
    TmuxTarget,
    _old_tmux_session_name,
)
from portula.store import BatonStore
from portula.validation import PortulaError


FAKE_TMUX = """
import json
import os
from pathlib import Path
import sys

root = Path(__file__).parent
data_path = root / "sessions.json"
log_path = root / "calls.jsonl"
args = sys.argv[1:]
with log_path.open("a", encoding="utf-8") as log:
    log.write(json.dumps({"argv": args, "TMUX": os.environ.get("TMUX")}) + "\\n")
sessions = json.loads(data_path.read_text()) if data_path.exists() else {}

def save():
    data_path.write_text(json.dumps(sessions), encoding="utf-8")

def selected():
    raw = args[args.index("-t") + 1]
    if raw.startswith("$"):
        return next((name for name, row in sessions.items() if row["id"] == raw), None)
    return raw.strip("=:")

if "has-session" in args:
    sys.exit(0 if selected() in sessions else 1)
if "display-message" in args:
    row = sessions.get(selected())
    if row is None:
        sys.exit(1)
    print(row["dead"], row["id"], 1, row["tag"])
    sys.exit()
if "list-sessions" in args:
    if not sessions:
        sys.exit(1)
    for name, row in sessions.items():
        print(name, row["dead"], row["tag"])
    sys.exit()
if "new-session" in args:
    name = args[args.index("-s") + 1]
    tag = args[args.index("@portula-baton") + 1] if "@portula-baton" in args else ""
    sessions[name] = {"id": "$" + str(len(sessions) + 1), "dead": "0", "tag": tag}
    save()
    sys.exit()
if "kill-session" in args:
    name = selected()
    if name not in sessions:
        sys.exit(1)
    del sessions[name]
    save()
    sys.exit()
"""


@pytest.fixture
def isolated_tmux(tmp_path: Path) -> tuple[Path, dict[str, str]]:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    tmux = bin_dir / "tmux"
    tmux.write_text(f"#!{sys.executable}\n{FAKE_TMUX}", encoding="utf-8")
    tmux.chmod(0o755)
    host = bin_dir / "codex"
    host.write_text(f"#!{sys.executable}\n", encoding="utf-8")
    host.chmod(0o755)
    home = tmp_path / "home"
    home.mkdir()
    env = {
        "HOME": str(home),
        "XDG_CONFIG_HOME": str(tmp_path / "config"),
        "XDG_STATE_HOME": str(tmp_path / "state"),
        "PATH": str(bin_dir),
    }
    return bin_dir, env


def calls(bin_dir: Path) -> list[list[str]]:
    log = bin_dir / "calls.jsonl"
    if not log.exists():
        return []
    return [json.loads(line)["argv"] for line in log.read_text().splitlines()]


def sessions(bin_dir: Path) -> dict[str, dict[str, str]]:
    path = bin_dir / "sessions.json"
    return json.loads(path.read_text()) if path.exists() else {}


def set_sessions(bin_dir: Path, rows: dict[str, dict[str, str]]) -> None:
    (bin_dir / "sessions.json").write_text(json.dumps(rows))


def test_immutable_types_and_missing_tmux_fail_closed(tmp_path: Path) -> None:
    backend: MuxBackend[TmuxTarget] = TmuxBackend()
    target = MuxTarget("ops")
    instance = MuxInstance("$1", False, True)
    probe = MuxProbe("alive", instance)
    for value, field in ((target, "name"), (instance, "dead"), (probe, "state")):
        with pytest.raises(FrozenInstanceError):
            setattr(value, field, "changed")

    env = {
        "HOME": str(tmp_path),
        "XDG_CONFIG_HOME": str(tmp_path / "config"),
        "XDG_STATE_HOME": str(tmp_path / "state"),
        "PATH": str(tmp_path),
    }
    with pytest.raises(PortulaError, match="attach: tmux is required but was not found on PATH"):
        backend.resolve_target(state_root=tmp_path / "state", name="ops", env=env, action="attach")
    out, err = io.StringIO(), io.StringIO()
    code = main(
        ["attach", "--name", "ops", "--print-command", "--json"],
        stdout=out, stderr=err, env=env, cwd=tmp_path,
    )
    assert code == 1
    assert out.getvalue() == ""
    assert "attach: tmux is required but was not found on PATH" in err.getvalue()
    assert backend.list(tmp_path / "state", ["ops"], env=env)["ops"].state == "unknown"


def test_probe_batch_status_stop_and_attach_plan(
    tmp_path: Path, isolated_tmux: tuple[Path, dict[str, str]]
) -> None:
    bin_dir, env = isolated_tmux
    state_root = tmp_path / "state" / "portula"
    state_root.mkdir(parents=True)
    state_root.chmod(0o700)
    backend = TmuxBackend()
    target = backend.resolve_target(state_root=state_root, name="ops", env=env, action="coord")
    before = len(calls(bin_dir))
    assert backend.probe(target, env=env).state == "absent"
    assert len(calls(bin_dir)) == before + 1
    before = len(calls(bin_dir))
    assert {name: probe.state for name, probe in backend.list(
        state_root, ["ops", "dead", "other"], env=env
    ).items()} == dict.fromkeys(("ops", "dead", "other"), "absent")
    assert len(calls(bin_dir)) == before + 1

    backend.start(target, command=["sleep", "60"], cwd=tmp_path, env=env)
    assert target.config_path.is_file()
    assert sessions(bin_dir)[target.session]["tag"] == "ops".encode().hex()
    before = len(calls(bin_dir))
    alive = backend.probe(target, env=env)
    assert alive.state == "alive"
    assert alive.instance == MuxInstance("$1", False, True)
    assert len(calls(bin_dir)) == before + 2
    assert backend.attach_plan(target) == [
        "tmux", "-L", target.socket, "attach-session", "-t", "=portula-ops"
    ]
    backend.update_status(target, text="working", env=env)
    assert any("status-left" in call and "working" in call for call in calls(bin_dir))
    assert backend.attach(target, env=env, action="attach") == 0
    assert any("attach-session" in call for call in calls(bin_dir))

    rows = sessions(bin_dir)
    rows[target.session]["dead"] = "1"
    rows["portula-dead"] = {"id": "$2", "dead": "1", "tag": "dead".encode().hex()}
    rows["portula-other"] = {"id": "$3", "dead": "0", "tag": "intruder".encode().hex()}
    rows["portula-live"] = {"id": "$4", "dead": "0", "tag": "live".encode().hex()}
    set_sessions(bin_dir, rows)
    assert backend.probe(target, env=env).state == "dead"
    before = len(calls(bin_dir))
    states = backend.list(state_root, ["ops", "dead", "other", "live", "absent", "ops"], env=env)
    assert {name: probe.state for name, probe in states.items()} == {
        "ops": "dead", "dead": "dead", "other": "unknown", "live": "alive",
        "absent": "absent",
    }
    assert len(calls(bin_dir)) == before + 1
    before = len(calls(bin_dir))
    for name in ("ops", "dead", "other", "live"):
        item = backend.resolve_target(state_root=state_root, name=name, env=env, action="attach")
        backend.probe(item, env=env)
    assert len(calls(bin_dir)) == before + 8
    before = len(calls(bin_dir))
    assert backend.list(state_root, [], env=env) == {}
    assert len(calls(bin_dir)) == before
    assert tmux_session_states(
        state_root, ["ops", "dead", "other", "live", "absent"], env=env
    ) == {"ops": "dead", "dead": "dead", "other": "—", "live": "alive", "absent": "absent"}
    intruder = backend.resolve_target(state_root=state_root, name="other", env=env, action="attach")
    unknown = backend.probe(intruder, env=env)
    assert unknown.state == "unknown"
    assert unknown.instance is not None and not unknown.instance.owned
    with pytest.raises(PortulaError, match="was not started for baton"):
        tmux_session_state(intruder, env=env)
    with pytest.raises(PortulaError, match="was not started for baton"):
        backend.stop(intruder, env=env)
    assert backend.stop(target, env=env) is True
    assert backend.probe(target, env=env).state == "absent"
    assert backend.stop(target, env=env) is False


def test_legacy_target_and_cli_attach_json(
    tmp_path: Path, isolated_tmux: tuple[Path, dict[str, str]]
) -> None:
    bin_dir, env = isolated_tmux
    state_root = tmp_path / "state" / "portula"
    state_root.mkdir(parents=True)
    state_root.chmod(0o700)
    backend = TmuxBackend()
    legacy = _old_tmux_session_name("release.ops")
    set_sessions(bin_dir, {legacy: {
        "id": "$1", "dead": "0", "tag": "release.ops".encode().hex()
    }})
    target = backend.resolve_target(
        state_root=state_root, name="release.ops", env=env, action="attach"
    )
    assert target.session == legacy
    assert resolve_tmux_target(
        state_root=state_root, name="release.ops", env=env, action="attach"
    ) == target

    config = load_config(start_dir=tmp_path, state_dir=state_root, env=env)
    store = BatonStore(config.roots)
    store.start_baton(name="release.ops", host="codex", start_dir=tmp_path)
    out, err = io.StringIO(), io.StringIO()
    code = main(
        ["attach", "--name", "release.ops", "--print-command", "--json",
         "--state-dir", str(state_root)],
        stdout=out, stderr=err, env=env, cwd=tmp_path,
    )
    assert code == 0, err.getvalue()
    result = json.loads(out.getvalue())
    assert result["format"] == "portula-attach-v1"
    assert result["attached"] is False
    assert result["tmux"] == target.to_dict()
    assert result["argv"] == backend.attach_plan(target)
    assert result["command"] == target.to_dict()["attach_command"]
    assert not any("new-session" in call or "attach-session" in call for call in calls(bin_dir))
