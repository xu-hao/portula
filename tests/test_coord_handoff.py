"""Behavioral tests for opt-in portula coord, attach, handoff, [coord] config, and quota."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import threading
import uuid

import pytest

import legacy_stores
from coordinator_pane import SRC, Pane, write_windows_executable
from portula import coord
from portula.cli import main as cli_main
from portula.config import load_config
from portula.quota import evaluate_handoff, parse_usage_snapshot
from portula.store import BatonStore
from portula.validation import PortulaError

_STRIP_ENV_KEYS = frozenset(
    {
        "CLAUDE_SESSION_ID",
        "CODEX_THREAD_ID",
        "AGY_CONVERSATION_ID",
        "ANTIGRAVITY_CONVERSATION_ID",
        "ANTIGRAVITY_LS_ADDRESS",
        "ANTIGRAVITY_CSRF_TOKEN",
        "ANTIGRAVITY_PROJECT_ID",
    }
)

requires_posix_tmux = pytest.mark.skipif(
    sys.platform == "win32", reason="uses the POSIX tmux lifecycle fixture and its script hosts"
)


def run_cli(
    argv: list[str],
    *,
    cwd: Path,
    stdin_text: str = "",
    env: dict[str, str] | None = None,
) -> tuple[int, str, str]:
    """Invoke ``portula.cli.main`` in-process with isolated streams and environment."""
    out = io.StringIO()
    err = io.StringIO()
    clean_env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith("PORTULA_") and k not in _STRIP_ENV_KEYS
    }
    if env:
        clean_env.update(env)
    if argv[0] == "_coord-run":
        # A process of its own, as in the tmux pane: portula looks for it above the host's commands.
        if "--name" not in argv:
            argv = [*argv, "--name", "portfolio"]
        encoding = None
        if sys.platform == "win32":
            python_flags = ["-I", "-X", "utf8"]
            encoding = "utf-8"
        else:
            python_flags = ["-P"]
            clean_env.update(PYTHONPATH=str(SRC), PWD=str(cwd))
        proc = subprocess.run(
            [sys.executable, *python_flags, "-m", "portula", *argv],
            cwd=cwd, env=clean_env,
            input=stdin_text, capture_output=True, text=True, encoding=encoding, timeout=60, check=False,
        )
        return proc.returncode, proc.stdout, proc.stderr
    code = cli_main(
        argv,
        stdin=io.StringIO(stdin_text),
        stdout=out,
        stderr=err,
        env=clean_env,
        cwd=cwd,
    )
    return code, out.getvalue(), err.getvalue()


def register_session(
    repo: Path, *, host: str, session_id: str, role: str = "portfolio-coordinator", now: str | None = None
) -> dict[str, object]:
    """Record a host session the way production does: through the ``session-start`` hook."""
    argv = ["hook", "session-start", "--host", host]
    if now is not None:
        argv += ["--now", now]
    payload = {"session_id": session_id, "cwd": str(repo)}
    if role == "portfolio-coordinator":
        ((code, out, err),) = Pane(repo.parent).run(
            managed_env(repo, "portfolio"), Pane.portula(*argv, stdin=payload), cwd=repo
        )
    else:
        code, out, err = run_cli(argv, cwd=repo, stdin_text=json.dumps(payload), env={"PORTULA_ROLE": role})
    assert code == 0, err
    assert json.loads(out), "session-start hook failed open"
    store = BatonStore(load_config(start_dir=repo).roots)
    session = store.get_session(host=host, session_id=session_id)
    assert session is not None and session["role"] == role
    return session


def init_git_repo(path: Path) -> Path:
    """Create an isolated Git repository with one initial commit."""
    path.mkdir(parents=True, exist_ok=True)
    git_env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "Test User",
        "GIT_AUTHOR_EMAIL": "test@example.com",
        "GIT_COMMITTER_NAME": "Test User",
        "GIT_COMMITTER_EMAIL": "test@example.com",
    }
    subprocess.run(
        ["git", "init", "-b", "main", str(path)], check=True, capture_output=True, env=git_env
    )
    (path / "README.md").write_text("demo\n", encoding="utf-8")
    subprocess.run(
        ["git", "-C", str(path), "add", "README.md"], check=True, capture_output=True, env=git_env
    )
    subprocess.run(
        ["git", "-C", str(path), "commit", "-m", "init"],
        check=True,
        capture_output=True,
        env=git_env,
    )
    return path


def make_agent_usage(
    *,
    session_used: float | None = 20.0,
    weekly_used: float | None = 20.0,
    enabled: bool = True,
    rate_limited: bool = False,
    cooldown_until: str | None = None,
    eligible_as_host_native: bool = True,
    exclusion_reason: str | None = None,
) -> dict[str, object]:
    """Build one agent entry matching ``agroute-usage-snapshot-v1``."""
    return {
        "enabled": enabled,
        "rate_limited": rate_limited,
        "cooldown_until": cooldown_until,
        "eligible_as_host_native": eligible_as_host_native,
        "host_native_exclusion_reason": exclusion_reason,
        "session_5h": {"used_pct": session_used, "reset_at": None},
        "weekly_7d": {"used_pct": weekly_used, "reset_at": None},
    }


def make_snapshot(
    agents: dict[str, dict[str, object]],
    *,
    evaluated_at: str = "2026-12-15T10:00:00Z",
) -> dict[str, object]:
    """Build a valid ``agroute-usage-snapshot-v1`` envelope."""
    return {
        "format": "agroute-usage-snapshot-v1",
        "evaluated_at": evaluated_at,
        "agents": agents,
        "warnings": [],
    }


def write_executable(path: Path, body: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.name == "codex":  # one from before --no-daemon, unless the test says otherwise
        body = f"import sys\nif sys.argv[1:] == ['--help']:\n    sys.exit()\n{body}"
    path.write_text(f"#!{sys.executable}\n{body}", encoding="utf-8")
    if sys.platform == "win32":
        write_windows_executable(path)
    else:
        path.chmod(0o755)
    return path


def path_with_git(bin_dir: Path) -> str:
    """Make the stubs and real Git available on PATH."""
    git = shutil.which("git")
    assert git is not None
    if sys.platform == "win32":
        return os.pathsep.join((str(bin_dir), str(Path(git).parent)))
    if not (bin_dir / "git").exists():
        (bin_dir / "git").symlink_to(git)
    return str(bin_dir)


FAKE_TMUX = """
import json, os, sys
from pathlib import Path
args = sys.argv[1:]
with open(Path(__file__).with_name("tmux_calls.jsonl"), "a", encoding="utf-8") as fh:
    fh.write(json.dumps({"argv": args, "TMUX": os.environ.get("TMUX")}) + "\\n")
# No real server: every session reads as absent; every mutation succeeds.
sys.exit(1 if "has-session" in args or "display-message" in args else 0)
"""


# The same, but it remembers its sessions, as {name: baton option}, with "$<name>" as their ID.
LIVE_TMUX = """
import json, sys
from pathlib import Path
from tempfile import NamedTemporaryFile
args = sys.argv[1:]
here = Path(__file__).parent
with open(here / "tmux_calls.jsonl", "a", encoding="utf-8") as fh:
    fh.write(json.dumps({"argv": args}) + "\\n")
path = here / "sessions.json"
live = json.loads(path.read_text()) if path.exists() else {}
target = args[args.index("-t") + 1].strip("=:$") if "-t" in args else None
if "new-session" in args:
    live[args[args.index("-s") + 1]] = args[-1]
elif target not in live:
    sys.exit(1)
elif "kill-session" in args:
    del live[target]
else:
    if "display-message" in args:
        print(0, "$" + target, 1, live[target])
    sys.exit(0)
# Reattaching callers can probe without the start lock. Keep probes read-only
# and publish each changed session table in one step so they never see partial JSON.
with NamedTemporaryFile("w", dir=here, delete=False) as tmp:
    json.dump(live, tmp)
Path(tmp.name).replace(path)
"""


def user_config() -> Path:
    """Return the user's configuration file in this test's private home."""
    path = Path(os.environ["XDG_CONFIG_HOME"]) / "portula" / "portula.toml"
    path.parent.mkdir(parents=True, exist_ok=True)
    return path


def managed_env(repo: Path, name: str) -> dict[str, str]:
    """Return the environment `portula coord` gives the current holder of the baton."""
    config = load_config(start_dir=repo)
    baton = BatonStore(config.roots).get_baton(name)
    assert baton is not None
    return coord.build_baton_env_vars(baton, state_root=config.roots.state_root)


@pytest.fixture(autouse=True)
def fake_tmux_bin(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Prepend a logging fake ``tmux`` and no-op host shims so in-process tests stay hermetic."""
    bin_dir = tmp_path / "_fake_tmux_bin"
    write_executable(bin_dir / "tmux", FAKE_TMUX)
    payload = bin_dir / "usage.json"
    snapshot = make_snapshot({host: make_agent_usage() for host in ("agy", "claude", "codex")})
    payload.write_text(json.dumps(snapshot), encoding="utf-8")
    write_quota_stub(bin_dir, payload)
    for command in ("agy", "claude", "codex", "howhard"):
        write_executable(bin_dir / command, "")
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}")
    return bin_dir


def tmux_calls(bin_dir: Path) -> list[list[str]]:
    log = bin_dir / "tmux_calls.jsonl"
    if not log.exists():
        return []
    return [json.loads(line)["argv"] for line in log.read_text(encoding="utf-8").splitlines()]


def write_quota_stub(bin_dir: Path, payload_file: Path, *, name: str = "agr") -> Path:
    """Create a stub executable that prints JSON from *payload_file*."""
    return write_executable(
        bin_dir / name,
        f"""
import json, sys
from pathlib import Path
if {name!r} == "agr":
    assert sys.argv[1:] == ["usage", "show", "--json"], f"unexpected agr args: {{sys.argv[1:]}}"
text = Path({str(payload_file)!r}).read_text(encoding="utf-8")
sys.stdout.write(text)
""",
    )


# ---------------------------------------------------------------------------
# 1. [coord] configuration validation and config show
# ---------------------------------------------------------------------------


def test_coord_config_defaults_overrides_and_fail_closed_validation(tmp_path: Path) -> None:
    repo = init_git_repo(tmp_path / "repo")

    code, out, err = run_cli(["config", "show", "--json"], cwd=repo)
    assert code == 0, err
    defaults = json.loads(out)
    assert defaults["coord"] == {
        "quota_cmd": None,
        "host_priority": ["agy", "claude", "codex"],
        "low_headroom_pct": 10.0,
        "min_target_headroom_pct": 25.0,
        "cooldown_seconds": 1800,
        "handoff_grace_seconds": 5.0,
        "handoff_terminate_seconds": 5.0,
        "quota_stale_after_seconds": 600,
        "quota_probe_timeout_seconds": 60,
        "quota_check_seconds": 60,
        "failover_min_interval_seconds": 1800,
    }

    code, text_out, err = run_cli(["config", "show"], cwd=repo)
    assert code == 0, err
    assert "coord:" in text_out
    assert "host_priority = agy, claude, codex" in text_out

    cfg_path = user_config()
    cfg_path.write_text(
        "[coord]\n"
        'quota_cmd = ["custom-agr", "usage", "show", "--json"]\n'
        'host_priority = ["codex", "claude"]\n'
        "low_headroom_pct = 12.5\n"
        "min_target_headroom_pct = 30\n"
        "cooldown_seconds = 900\n",
        encoding="utf-8",
    )
    code, out, err = run_cli(["config", "show", "--json"], cwd=repo)
    assert code == 0, err
    loaded = json.loads(out)["coord"]
    assert loaded == {
        "quota_cmd": ["custom-agr", "usage", "show", "--json"],
        "host_priority": ["codex", "claude"],
        "low_headroom_pct": 12.5,
        "min_target_headroom_pct": 30.0,
        "cooldown_seconds": 900,
        "handoff_grace_seconds": 5.0,
        "handoff_terminate_seconds": 5.0,
        "quota_stale_after_seconds": 600,
        "quota_probe_timeout_seconds": 60,
        "quota_check_seconds": 60,
        "failover_min_interval_seconds": 1800,
    }

    # Explicit empty list disables quota_cmd.
    cfg_path.write_text("[coord]\nquota_cmd = []\ncooldown_seconds = 0\n", encoding="utf-8")
    code, out, err = run_cli(["config", "show", "--json"], cwd=repo)
    assert code == 0, err
    assert json.loads(out)["coord"]["quota_cmd"] == []
    assert json.loads(out)["coord"]["cooldown_seconds"] == 0

    bad_configs = [
        ("coord = 123\n", "must be a TOML table"),
        ("[coord]\nunknown_key = 1\n", "unknown \\[coord\\]"),
        ('[coord]\nquota_cmd = "agr"\n', "must be a list of strings"),
        ('[coord]\nquota_cmd = [""]\n', "non-empty string"),
        ('[coord]\nquota_cmd = ["agr", 42]\n', "non-empty string"),
        ("[coord]\nhost_priority = []\n", "non-empty list"),
        ('[coord]\nhost_priority = ["agy", "invalid"]\n', "invalid host"),
        ('[coord]\nhost_priority = ["agy", "agy"]\n', "duplicate host"),
        ("[coord]\nlow_headroom_pct = -1\n", "between 0 and 100"),
        ("[coord]\nlow_headroom_pct = 101\n", "between 0 and 100"),
        ("[coord]\nlow_headroom_pct = true\n", "must be a number"),
        ("[coord]\nmin_target_headroom_pct = 120.5\n", "between 0 and 100"),
        ("[coord]\ncooldown_seconds = -5\n", "non-negative number"),
        ("[coord]\ncooldown_seconds = false\n", "non-negative number"),
    ]
    for content, expected_pattern in bad_configs:
        bad_file = tmp_path / "bad_coord.toml"
        bad_file.write_text(content, encoding="utf-8")
        with pytest.raises(PortulaError, match=expected_pattern):
            load_config(start_dir=repo, config_path=bad_file)


@requires_posix_tmux
def test_a_configuration_file_given_with_config_sets_coord_and_state_dir(tmp_path: Path) -> None:
    repo = init_git_repo(tmp_path / "repo")
    pyproject = repo / "pyproject.toml"
    pyproject.write_text(
        '[project]\nname = "demo"\n\n[tool.portula]\nstate_dir = "state"\n\n'
        '[tool.portula.coord]\nhost_priority = ["codex"]\ncooldown_seconds = 60\n',
        encoding="utf-8",
    )
    user_config().write_text('[coord]\nhost_priority = ["agy"]\nlow_headroom_pct = 3\n', encoding="utf-8")
    code, out, err = run_cli(["config", "show", "--json", "--config", str(pyproject)], cwd=repo)
    assert (code, err) == (0, "")
    shown = json.loads(out)
    assert Path(shown["config_path"]) == pyproject.resolve()
    assert Path(shown["state_root"]) == (repo / "state").resolve()
    assert shown["coord"]["host_priority"] == ["codex"]
    assert shown["coord"]["cooldown_seconds"] == 60
    # The given file replaces the user's; the two are not merged.
    assert shown["coord"]["low_headroom_pct"] == 10.0

    # The configured state_dir is where `coord` records the baton.
    code, out, err = run_cli(
        ["coord", "--host", "codex", "--no-attach", "--json", "--config", str(pyproject)], cwd=repo
    )
    assert code == 0, err
    assert (repo / "state" / "portula.sqlite3").is_file()


@pytest.mark.parametrize("name", ["portula.toml", "pyproject.toml"])
def test_a_repository_configuration_file_is_reported_but_not_read(tmp_path: Path, name: str) -> None:
    repo = init_git_repo(tmp_path / "repo")
    table = "coord" if name == "portula.toml" else "tool.portula.coord"
    (repo / name).write_text(f'[{table}]\nhost_priority = ["codex"]\n', encoding="utf-8")
    user_config().write_text('[coord]\nhost_priority = ["claude"]\n', encoding="utf-8")
    code, out, err = run_cli(["config", "show", "--json"], cwd=repo)
    assert code == 0, err
    shown = json.loads(out)
    assert shown["config_path"] == str(user_config())
    assert shown["ignored_config_path"] == str(repo / name)
    assert shown["coord"]["host_priority"] == ["claude"]
    assert f"{repo / name} is not read" in err


def test_invalid_configuration_tables_fail_closed(tmp_path: Path) -> None:
    repo = init_git_repo(tmp_path / "repo")
    bad = tmp_path / "pyproject.toml"
    bad.write_text("[tool.portula]\npolicy = {}\n", encoding="utf-8")
    with pytest.raises(PortulaError, match=r"unknown \[tool.portula\] key\(s\).*policy"):
        load_config(start_dir=repo, config_path=bad)
    bad.write_text("[tool.other]\n", encoding="utf-8")
    with pytest.raises(PortulaError, match=r"no \[tool.portula\] table"):
        load_config(start_dir=repo, config_path=bad)
    bad.write_text("[tool]\nportula = 3\n", encoding="utf-8")
    with pytest.raises(PortulaError, match=r"\[tool.portula\] in .* must be a TOML table"):
        load_config(start_dir=repo, config_path=bad)


# ---------------------------------------------------------------------------
# 2. Single-baton SQLite lifecycle, CAS, ownership, and backward compatibility
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("quota", ["default", "custom", "disabled"])
@pytest.mark.parametrize("missing", ["agr", "howhard"])
@pytest.mark.parametrize("mode", [
    "implicit", "explicit",
    pytest.param("force-new", marks=requires_posix_tmux),
    pytest.param("reattach", marks=requires_posix_tmux),
])
def test_coord_requires_companions_before_baton_or_tmux_changes(
    tmp_path: Path, fake_tmux_bin: Path, missing: str, mode: str, quota: str
) -> None:
    repo = init_git_repo(tmp_path / "repo")
    env = {"PATH": path_with_git(fake_tmux_bin)}
    if quota == "custom":
        write_quota_stub(fake_tmux_bin, fake_tmux_bin / "usage.json", name="custom-quota")
        user_config().write_text('[coord]\nquota_cmd = ["custom-quota"]\n', encoding="utf-8")
    elif quota == "disabled":
        user_config().write_text("[coord]\nquota_cmd = []\n", encoding="utf-8")
    if mode in ("force-new", "reattach"):
        write_executable(fake_tmux_bin / "tmux", LIVE_TMUX)
        code, _, err = run_cli(["coord", "--host", "codex", "--no-attach"], cwd=repo, env=env)
        assert code == 0, err
    store = BatonStore(load_config(start_dir=repo).roots)
    before = store.get_baton("portfolio")
    assert (before is not None) == (mode in ("force-new", "reattach"))
    calls = tmux_calls(fake_tmux_bin)
    suffix = ".exe" if sys.platform == "win32" else ""
    (fake_tmux_bin / (missing + suffix)).unlink()
    args = ["coord"]
    if mode in ("explicit", "force-new"):
        args.extend(["--host", "claude"])
    if mode == "force-new":
        args.append("--force-new")
    code, _, err = run_cli(args, cwd=repo, env=env)
    assert code == 1
    assert f"'{missing}'" in err and "gardenia host setup" in err
    assert store.get_baton("portfolio") == before
    assert tmux_calls(fake_tmux_bin) == calls


@requires_posix_tmux
def test_baton_lifecycle_reattach_force_new_release_and_status(
    tmp_path: Path, fake_tmux_bin: Path
) -> None:
    repo = init_git_repo(tmp_path / "repo")
    # Disable quota_cmd explicitly to prove explicit flags skip quota evaluation.
    user_config().write_text("[coord]\nquota_cmd = []\n", encoding="utf-8")

    # Register an unrelated leaf-worker.
    register_session(
        repo, host="codex", session_id="worker-99", role="leaf-worker", now="2026-12-15T09:01:00Z"
    )

    # Start gen-1 baton without launching a TUI.
    code, out, err = run_cli(
        [
            "coord",
            "--host",
            "agy",
            "--prompt",
            "Coordinate sprint.",
            "--no-attach",
            "--now",
            "2026-12-15T09:05:00Z",
            "--json",
        ],
        cwd=repo,
    )
    assert code == 0, err
    created = json.loads(out)
    assert created["format"] == "portula-coord-v1"
    assert created["action"] == "created"
    assert created["attached"] is False
    assert created["baton"]["name"] == "portfolio"
    assert created["baton"]["generation"] == 1
    assert created["baton"]["host"] == "agy"
    assert created["baton"]["status"] == "pending_launch"
    assert created["baton"]["pending_prompt"] == "Coordinate sprint."
    assert created["baton"]["launch_mode"] == "tmux"
    assert created["attach_plan"]["argv"] == ["agy", "-i=Coordinate sprint."]
    assert created["tmux"]["session"] == "portula-portfolio"
    assert created["tmux"]["started"] is True
    socket = created["tmux"]["socket"]
    assert socket.startswith("portula-") and len(socket) == len("portula-") + 12
    assert created["tmux"]["attach_command"] == f"tmux -L {socket} attach-session -t =portula-portfolio"
    new_sessions = [c for c in tmux_calls(fake_tmux_bin) if "new-session" in c]
    assert len(new_sessions) == 1
    run_argv = new_sessions[0][new_sessions[0].index("--") + 1 :]
    assert run_argv[1:5] == ["-P", "-m", "portula", "_coord-run"]
    assert run_argv[run_argv.index("--name") + 1] == "portfolio"
    assert run_argv[run_argv.index("--tmux-session") + 1] == "portula-portfolio"

    register_session(repo, host="agy", session_id="agy-coord-1", now="2026-12-15T09:05:30Z")
    # From here on the session that was started is there.
    write_executable(fake_tmux_bin / "tmux", LIVE_TMUX)
    (fake_tmux_bin / "sessions.json").write_text(json.dumps({"portula-portfolio": b"portfolio".hex()}))

    # Status exposes coordinator_batons additively without breaking sessions.
    code, out, err = run_cli(["status", "--json"], cwd=repo)
    assert code == 0, err
    status = json.loads(out)
    assert status["format"] == "portula-status-v1"
    assert len(status["active_sessions"]) == 2
    assert len(status["coordinator_batons"]) == 1
    assert status["coordinator_batons"][0]["host"] == "agy"

    code, text_status, err = run_cli(["status"], cwd=repo)
    assert code == 0, err
    assert "coordinator_batons (1):" in text_status
    assert "portfolio role=portfolio-coordinator gen=1 host=agy status=pending_launch" in text_status

    # Re-attach with same host or no host succeeds without incrementing generation.
    code, out, err = run_cli(["coord", "--no-attach", "--json"], cwd=repo)
    assert code == 0, err
    reattached = json.loads(out)
    assert reattached["action"] == "reattach"
    assert reattached["baton"]["generation"] == 1

    # Conflicting --host without --force-new is rejected.
    code, _, err = run_cli(["coord", "--host", "claude", "--no-attach"], cwd=repo)
    assert code == 1
    assert "is already active or pending on agy" in err

    # Conflicting --prompt on re-attach without --force-new is rejected.
    code, _, err = run_cli(["coord", "--prompt", "Override", "--no-attach"], cwd=repo)
    assert code == 1
    assert "omit --prompt to re-attach" in err

    # Separate baton coexists independently.
    code, out, err = run_cli(
        [
            "coord",
            "--name",
            "release-ops",
            "--host",
            "codex",
            "--no-attach",
            "--now",
            "2026-12-15T09:06:00Z",
            "--json",
        ],
        cwd=repo,
    )
    assert code == 0, err
    assert json.loads(out)["baton"]["name"] == "release-ops"

    # --force-new overrides default baton and logs attach-override audit entry.
    code, out, err = run_cli(
        [
            "coord",
            "--host",
            "claude",
            "--force-new",
            "--no-attach",
            "--now",
            "2026-12-15T09:10:00Z",
            "--json",
        ],
        cwd=repo,
    )
    assert code == 0, err
    overridden = json.loads(out)
    assert overridden["action"] == "override"
    assert overridden["baton"]["generation"] == 2
    assert overridden["baton"]["host"] == "claude"
    assert overridden["baton"]["launch_mode"] == "tmux"
    assert overridden["baton"]["previous_host"] == "agy"
    # --force-new kills the replaced baton's tmux session before starting the new one.
    calls = tmux_calls(fake_tmux_bin)
    kill_idx = max(i for i, c in enumerate(calls) if "kill-session" in c)
    assert calls[kill_idx][-2:] == ["-t", "$portula-portfolio"]
    after_kill = calls[kill_idx + 1 :]
    start_idx = next(i for i, c in enumerate(after_kill) if "new-session" in c)
    # Only existence probes may run between the kill and the replacement session's start.
    assert all("has-session" in c for c in after_kill[:start_idx])

    # Explicit manual handoff back to agy releases outgoing session if registered,
    # while leaving delegated leaf-worker active.
    code, out, err = run_cli(
        [
            "handoff",
            "--to",
            "agy",
            "--expected-generation",
            "2",
            "--reason",
            "manual switch",
            "--now",
            "2026-12-15T09:12:00Z",
            "--json",
        ],
        cwd=repo,
    )
    assert code == 0, err
    handoff = json.loads(out)
    assert handoff["handed_off"] is True
    assert handoff["trigger"] == "manual"
    assert handoff["baton"]["generation"] == 3
    assert handoff["baton"]["host"] == "agy"

    # Release the baton (with caller env matching agy-coord-1 -> releases that session row).
    release = ["--release", "--reason", "baton complete", "--now", "2026-12-15T09:20:00Z", "--json"]
    ((code, out, err),) = Pane(tmp_path).run(
        {**managed_env(repo, "portfolio"), "PORTULA_SESSION_ID": "agy-coord-1"},
        Pane.portula("handoff", *release), cwd=repo,
    )
    assert code == 0, err
    rel = json.loads(out)
    assert rel["released"] is True
    assert rel["baton"]["status"] == "released"
    assert rel["released_sessions"] == ["agy:agy-coord-1"]

    # Outgoing coordinator session was released; delegated leaf-worker remains active!
    code, out, err = run_cli(["status", "--json"], cwd=repo)
    assert code == 0, err
    after_status = json.loads(out)
    assert [s["session_id"] for s in after_status["active_sessions"]] == ["worker-99"]
    assert [s["session_id"] for s in after_status["historical_sessions"]] == ["agy-coord-1"]

    # Releasing again fails closed; attach fails closed; starting fresh increments generation cleanly.
    code, _, err = run_cli(["handoff", "--release"], cwd=repo)
    assert code == 1
    assert "no active coordinator baton" in err
    code, _, err = run_cli(["attach", "--print-command"], cwd=repo)
    assert code == 1

    code, out, err = run_cli(
        [
            "coord",
            "--host",
            "codex",
            "--no-attach",
            "--now",
            "2026-12-15T09:25:00Z",
            "--json",
        ],
        cwd=repo,
    )
    assert code == 0, err
    restarted = json.loads(out)
    assert restarted["action"] == "created"
    assert restarted["baton"]["generation"] == 4
    assert restarted["baton"]["last_handoff_at"] is None

    # Verify append-only audit log recorded every transition in order.
    store = BatonStore(load_config(start_dir=repo).roots)
    history = store.list_handoffs(name="portfolio")
    assert [(h["generation"], h["trigger"], h["to_host"]) for h in history] == [
        (1, "start", "agy"),
        (2, "attach-override", "claude"),
        (3, "manual", "agy"),
        (4, "start", "codex"),
    ]


def test_baton_cas_conflict_caller_ownership_and_concurrent_handoff_race(tmp_path: Path) -> None:
    repo = init_git_repo(tmp_path / "repo")
    store = BatonStore(load_config(start_dir=repo).roots)
    baton, _ = store.start_baton(
        start_dir=repo, start_repository=repo / ".git",
        name="portfolio",
        host="agy",
        session_id="agy-sess-1",
        status="active",
        now="2026-12-15T10:00:00Z",
    )
    assert baton["generation"] == 1

    # Wrong expected_generation fails closed.
    code, _, err = run_cli(
        ["handoff", "--to", "claude", "--expected-generation", "99"],
        cwd=repo,
    )
    assert code == 1
    assert "generation conflict" in err

    # Mismatched caller host fails closed.
    code, _, err = run_cli(
        ["handoff", "--to", "codex"],
        cwd=repo,
        env={"CLAUDE_SESSION_ID": "claude-intruder"},
    )
    assert code == 1
    assert "does not hold baton" in err

    # Matching host but mismatched session_id fails closed.
    code, _, err = run_cli(
        ["handoff", "--to", "codex"],
        cwd=repo,
        env={"ANTIGRAVITY_CONVERSATION_ID": "agy-other-session"},
    )
    assert code == 1
    assert "does not hold baton" in err

    # Concurrent CAS handoff race: exactly one succeeds, the other fails closed.
    def attempt(target: str) -> tuple[str, bool, str]:
        try:
            new_baton, _, _ = store.handoff_baton(
                name="portfolio",
                to_host=target,
                expected_generation=1,
                caller_host="agy",
                caller_session_id="agy-sess-1",
                now="2026-12-15T10:05:00Z",
            )
            return target, True, str(new_baton["generation"])
        except PortulaError as exc:
            return target, False, str(exc)

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(attempt, ["claude", "codex"]))

    winners = [r for r in results if r[1]]
    losers = [r for r in results if not r[1]]
    assert len(winners) == 1
    assert len(losers) == 1
    assert "generation conflict" in losers[0][2]

    # Stale PORTULA_BATON_GENERATION env var from generation 1 is rejected after gen 2 commits.
    code, _, err = run_cli(
        ["handoff", "--to", "agy"],
        cwd=repo,
        env={
            "PORTULA_COORD_MANAGED": "1",
            "PORTULA_BATON_NAME": "portfolio",
            "PORTULA_BATON_GENERATION": "1",
        },
    )
    assert code == 1
    assert "generation conflict" in err


@requires_posix_tmux
def test_existing_agrein_baton_state_is_ignored(tmp_path: Path) -> None:
    """portula keeps its own state directory and never reads or changes agrein's baton store."""
    repo = init_git_repo(tmp_path / "repo")
    agrein_dir = repo / ".git" / "agrein"
    agrein_dir.mkdir()
    agrein_db = agrein_dir / "topology.sqlite3"
    with closing(sqlite3.connect(agrein_db)) as conn:
        conn.execute(
            "CREATE TABLE coordinator_baton (workstream TEXT PRIMARY KEY, generation INTEGER, "
            "host TEXT, status TEXT)"
        )
        conn.execute("INSERT INTO coordinator_baton VALUES ('repo', 7, 'claude', 'active')")
        conn.commit()
    (agrein_dir / "store.json").write_text('{"format": "agrein-store-v1"}\n', encoding="utf-8")
    before = {p.name: p.read_bytes() for p in agrein_dir.iterdir()}

    code, out, err = run_cli(["status", "--json"], cwd=repo)
    assert code == 0, err
    status = json.loads(out)
    assert Path(status["state_root"]) == Path(os.environ["XDG_STATE_HOME"]) / "portula"
    assert status["coordinator_batons"] == []

    user_config().write_text("[coord]\nquota_cmd = []\n", encoding="utf-8")
    code, out, err = run_cli(["coord", "--host", "codex", "--no-attach", "--json"], cwd=repo)
    assert code == 0, err
    assert json.loads(out)["baton"]["generation"] == 1
    assert {p.name: p.read_bytes() for p in agrein_dir.iterdir()} == before


# ---------------------------------------------------------------------------
# 3. Quota parsing, multi-pool low-credit, hysteresis, cooldown, and errors
# ---------------------------------------------------------------------------


@requires_posix_tmux
def test_quota_evaluation_hysteresis_multipool_priority_cooldown_and_force(tmp_path: Path) -> None:
    repo = init_git_repo(tmp_path / "repo")
    bin_dir = tmp_path / "bin"
    snap_file = tmp_path / "snapshot.json"
    write_quota_stub(bin_dir, snap_file, name="agr")
    env = {"PATH": f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}"}

    # Initial implicit host selection picks highest headroom, breaking exact ties by host_priority.
    user_config().write_text(
        '[coord]\nhost_priority = ["codex", "claude", "agy"]\n',
        encoding="utf-8",
    )
    snap_file.write_text(
        json.dumps(
            make_snapshot(
                {
                    "agy": make_agent_usage(session_used=40.0, weekly_used=30.0),  # 60%
                    "claude": make_agent_usage(session_used=20.0, weekly_used=20.0),  # 80%
                    "codex": make_agent_usage(session_used=20.0, weekly_used=10.0),  # 80% tie
                }
            )
        ),
        encoding="utf-8",
    )
    code, out, err = run_cli(
        ["coord", "--no-attach", "--now", "2026-12-15T10:00:00Z", "--json"],
        cwd=repo,
        env=env,
    )
    assert code == 0, err
    coord_res = json.loads(out)
    assert coord_res["baton"]["host"] == "codex"

    # Healthy check -> should_handoff False; --auto does not touch baton.
    code, out, err = run_cli(
        ["handoff", "--check", "--now", "2026-12-15T10:05:00Z", "--json"],
        cwd=repo,
        env=env,
    )
    assert code == 0, err
    chk = json.loads(out)
    assert chk["decision"] == "healthy"
    assert chk["should_handoff"] is False
    assert chk["recommended_target"] is None

    code, out, err = run_cli(
        ["handoff", "--auto", "--now", "2026-12-15T10:05:00Z", "--json"],
        cwd=repo,
        env=env,
    )
    assert code == 0, err
    auto_healthy = json.loads(out)
    assert auto_healthy["handed_off"] is False
    assert auto_healthy["status"] == "healthy"
    assert auto_healthy["baton"]["generation"] == 1

    # Multi-pool exhaustion (eligible_as_host_native=False) triggers low-credit even when
    # top-level windows still look >10% or null; candidate below 25% rejected -> no_eligible_target!
    snap_file.write_text(
        json.dumps(
            make_snapshot(
                {
                    "codex": make_agent_usage(
                        session_used=None,
                        weekly_used=50.0,
                        eligible_as_host_native=False,
                        exclusion_reason="3p weekly bucket exhausted",
                    ),
                    "claude": make_agent_usage(session_used=75.1, weekly_used=10.0),  # 24.9% < 25%
                    "agy": make_agent_usage(
                        session_used=10.0, weekly_used=10.0, rate_limited=True
                    ),
                }
            )
        ),
        encoding="utf-8",
    )
    code, out, err = run_cli(
        ["handoff", "--auto", "--now", "2026-12-15T10:10:00Z", "--json"],
        cwd=repo,
        env=env,
    )
    assert code == 0, err
    no_target = json.loads(out)
    assert no_target["handed_off"] is False
    assert no_target["status"] == "no_eligible_target"
    assert no_target["baton"]["host"] == "codex"
    assert no_target["baton"]["generation"] == 1

    # Raise claude to exact 25.0% boundary (75.0% used) -> eligible and handed off!
    snap_file.write_text(
        json.dumps(
            make_snapshot(
                {
                    "codex": make_agent_usage(session_used=90.0, weekly_used=40.0),  # 10.0% <= 10%
                    "claude": make_agent_usage(session_used=75.0, weekly_used=20.0),  # 25.0% >= 25%
                    "agy": make_agent_usage(
                        session_used=5.0,
                        weekly_used=5.0,
                        cooldown_until="2026-12-15T12:00:00Z",
                    ),
                }
            )
        ),
        encoding="utf-8",
    )
    code, out, err = run_cli(
        ["handoff", "--auto", "--now", "2026-12-15T10:15:00Z", "--json"],
        cwd=repo,
        env=env,
    )
    assert code == 0, err
    moved = json.loads(out)
    assert moved["handed_off"] is True
    assert moved["trigger"] == "low-credit"
    assert moved["baton"]["host"] == "claude"
    assert moved["baton"]["generation"] == 2
    assert moved["baton"]["last_handoff_at"] == "2026-12-15T10:15:00Z"

    # Cooldown enforcement: 10 minutes later (600s < 1800s), claude is low and agy is 90% healthy,
    # but --auto must respect cooldown without mutating baton!
    snap_file.write_text(
        json.dumps(
            make_snapshot(
                {
                    "claude": make_agent_usage(session_used=95.0, weekly_used=50.0),  # 5%
                    "agy": make_agent_usage(session_used=10.0, weekly_used=10.0),  # 90%
                    "codex": make_agent_usage(session_used=80.0, weekly_used=80.0),  # 20%
                }
            )
        ),
        encoding="utf-8",
    )
    code, out, err = run_cli(
        ["handoff", "--auto", "--now", "2026-12-15T10:25:00Z", "--json"],
        cwd=repo,
        env=env,
    )
    assert code == 0, err
    in_cd = json.loads(out)
    assert in_cd["handed_off"] is False
    assert in_cd["status"] == "cooldown_active"
    assert in_cd["check"]["cooldown_remaining_seconds"] == pytest.approx(1200.0)
    assert in_cd["baton"]["generation"] == 2

    # --force bypasses cooldown and hysteresis (even targeting 20% headroom if needed).
    snap_file.write_text(
        json.dumps(
            make_snapshot(
                {
                    "claude": make_agent_usage(session_used=50.0, weekly_used=50.0),  # healthy 50%
                    "agy": make_agent_usage(session_used=82.0, weekly_used=20.0),  # 18% < 25%
                    "codex": make_agent_usage(enabled=False, session_used=0.0, weekly_used=0.0),
                }
            )
        ),
        encoding="utf-8",
    )
    code, out, err = run_cli(
        ["handoff", "--auto", "--force", "--now", "2026-12-15T10:26:00Z", "--json"],
        cwd=repo,
        env=env,
    )
    assert code == 0, err
    forced = json.loads(out)
    assert forced["handed_off"] is True
    assert forced["baton"]["host"] == "agy"
    assert forced["baton"]["generation"] == 3

    # After cooldown elapses (30 minutes later: 10:56:00Z), --auto runs normally without --force.
    snap_file.write_text(
        json.dumps(
            make_snapshot(
                {
                    "agy": make_agent_usage(session_used=92.0, weekly_used=10.0),  # 8%
                    "claude": make_agent_usage(session_used=20.0, weekly_used=30.0),  # 70%
                    "codex": make_agent_usage(session_used=10.0, weekly_used=15.0),  # 85%
                }
            )
        ),
        encoding="utf-8",
    )
    code, out, err = run_cli(
        ["handoff", "--auto", "--now", "2026-12-15T10:56:00Z", "--json"],
        cwd=repo,
        env=env,
    )
    assert code == 0, err
    post_cd = json.loads(out)
    assert post_cd["handed_off"] is True
    assert post_cd["baton"]["host"] == "codex"  # 85% beats 70%
    assert post_cd["baton"]["generation"] == 4


@requires_posix_tmux
def test_handoff_check_without_companions_accepts_custom_quota(
    tmp_path: Path, fake_tmux_bin: Path
) -> None:
    repo = init_git_repo(tmp_path / "repo")
    env = {"PATH": path_with_git(fake_tmux_bin)}
    code, _, err = run_cli(["coord", "--host", "codex", "--no-attach"], cwd=repo, env=env)
    assert code == 0, err
    for command in ("agr", "howhard"):
        (fake_tmux_bin / command).unlink()
    code, _, err = run_cli(["handoff", "--check"], cwd=repo, env=env)
    assert code == 1
    assert "'agr'" in err and "[coord].quota_cmd" in err and "--to" in err
    assert "howhard" not in err

    write_quota_stub(fake_tmux_bin, fake_tmux_bin / "usage.json", name="custom-quota")
    user_config().write_text('[coord]\nquota_cmd = ["custom-quota"]\n', encoding="utf-8")
    code, out, err = run_cli(["handoff", "--check", "--json"], cwd=repo, env=env)
    assert code == 0, err
    assert json.loads(out)["active_host"] == "codex"


def test_quota_unavailable_disabled_and_malformed_snapshots_fail_closed(
    tmp_path: Path, fake_tmux_bin: Path
) -> None:
    repo = init_git_repo(tmp_path / "repo")
    if sys.platform == "win32":
        write_executable(
            fake_tmux_bin / "zellij",
            "import sys\nassert sys.argv[1:] == ['--version']\nprint('zellij 0.46.2')\n",
        )

    # Disabled quota_cmd refuses implicit host selection.
    user_config().write_text("[coord]\nquota_cmd = []\n", encoding="utf-8")
    code, _, err = run_cli(["coord", "--no-attach"], cwd=repo)
    assert code == 1
    assert "quota_cmd is disabled" in err

    user_config().unlink()

    # Malformed snapshot payloads fail closed cleanly.
    bad_snapshots = [
        ("not json", "invalid JSON"),
        (json.dumps({"format": "wrong-v1", "agents": {}}), "unexpected usage snapshot format"),
        (json.dumps({"format": "agroute-usage-snapshot-v1", "agents": []}), "must be a JSON object"),
        (
            json.dumps(
                make_snapshot(
                    {"agy": {"enabled": "yes", "rate_limited": False, "eligible_as_host_native": True, "session_5h": {"used_pct": 10}, "weekly_7d": {"used_pct": 10}}}
                )
            ),
            "must be a boolean",
        ),
        (
            json.dumps(
                make_snapshot({"agy": make_agent_usage(session_used=150.0, weekly_used=10.0)})
            ),
            "out of range",
        ),
    ]
    bin_dir = tmp_path / "bin"
    payload_file = tmp_path / "bad_snap.json"
    write_quota_stub(bin_dir, payload_file, name="agr")
    env = {"PATH": f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}"}
    for raw_text, expected in bad_snapshots:
        payload_file.write_text(raw_text, encoding="utf-8")
        code, _, err = run_cli(["coord", "--no-attach"], cwd=repo, env=env)
        assert code == 1
        assert expected in err

    # Direct unit test of unknown headroom on candidate target (must not be treated as 100%).
    parsed = parse_usage_snapshot(
        make_snapshot(
            {
                "agy": make_agent_usage(session_used=95.0, weekly_used=50.0),
                "claude": make_agent_usage(session_used=None, weekly_used=None),
                "codex": make_agent_usage(session_used=None, weekly_used=None),
            }
        )
    )
    ev = evaluate_handoff(
        parsed,
        active_host="agy",
        coord=load_config(start_dir=repo).coord,
        now="2026-12-15T10:00:00Z",
    )
    assert ev["decision"] == "no_eligible_target"
    assert ev["hosts"]["claude"]["effective_headroom_pct"] is None


# ---------------------------------------------------------------------------
# 4. Switch loop, host command builders, Claude bg/interactive, Codex, and agy LS
# ---------------------------------------------------------------------------


@requires_posix_tmux
def test_coord_run_switch_loop_across_agy_claude_and_codex_in_one_pane(
    tmp_path: Path, fake_tmux_bin: Path
) -> None:
    repo = init_git_repo(tmp_path / "repo")
    bin_dir = tmp_path / "bin"
    log_file = tmp_path / "host_calls.jsonl"
    snap_file = tmp_path / "snap.json"
    prompt_file = tmp_path / "handoff_prompt.txt"
    prompt_file.write_text("Take over #66.\nCheck ticket comment first.\n", encoding="utf-8")

    snap_file.write_text(
        json.dumps(
            make_snapshot(
                {
                    "agy": make_agent_usage(session_used=94.0, weekly_used=20.0),  # 6% low
                    "claude": make_agent_usage(session_used=15.0, weekly_used=10.0),  # 85%
                    "codex": make_agent_usage(session_used=30.0, weekly_used=30.0),  # 70%
                }
            )
        ),
        encoding="utf-8",
    )
    write_quota_stub(bin_dir, snap_file, name="agr")

    src_dir = Path(__file__).resolve().parents[1] / "src"
    env_keys = (
        "PORTULA_COORD_MANAGED", "PORTULA_BATON_NAME", "PORTULA_BATON_GENERATION",
        "PORTULA_ROLE", "PORTULA_STATE_DIR", "PORTULA_HOST", "PORTULA_SESSION_ID",
        "CLAUDE_SESSION_ID", "CODEX_THREAD_ID", "ANTIGRAVITY_CONVERSATION_ID",
    )
    log_prelude = f"""
import json, os, subprocess, sys
args = sys.argv[1:]
with open({str(log_file)!r}, "a", encoding="utf-8") as fh:
    fh.write(json.dumps({{"host": HOST, "argv": args, "env": {{k: os.environ.get(k) for k in {env_keys!r}}}}}) + "\\n")
sub_env = {{**os.environ, "PYTHONPATH": {str(src_dir)!r}}}
"""

    # Stub agy: runs `portula handoff --auto --prompt-file ... --pre-create` -> claude, then exits 0.
    write_executable(
        bin_dir / "agy",
        'HOST = "agy"\n' + log_prelude + f"""
res = subprocess.run(
    [
        sys.executable, "-m", "portula", "handoff", "--auto",
        "--prompt-file", {str(prompt_file)!r},
        "--pre-create",
        "--now", "2026-12-15T11:05:00Z",
        "--json",
    ],
    env=sub_env, capture_output=True, text=True, check=True,
)
payload = json.loads(res.stdout)
assert payload["handed_off"] is True
assert payload["baton"]["host"] == "claude"
assert payload["baton"]["launch_mode"] == "tmux"
# Claude successors launch directly in the pane: nothing is pre-created.
assert payload["pre_created"] is False
assert "tmux pane" in payload["pre_create_skipped_reason"]
""",
    )

    # Stub claude: interactive `--session-id <uuid> -n <title> <prompt>`; hands off to codex.
    write_executable(
        bin_dir / "claude",
        'HOST = "claude"\n' + log_prelude + """
assert args[0] == "--session-id", args
res = subprocess.run(
    [
        sys.executable, "-m", "portula", "handoff", "--to", "codex",
        "--prompt", "Finish verification on #66.",
        "--reason", "manual handoff to codex",
        "--now", "2026-12-15T11:10:00Z",
        "--json",
    ],
    env=sub_env, capture_output=True, text=True, check=True,
)
assert json.loads(res.stdout)["baton"]["generation"] == 3
""",
    )

    # Stub codex: exits cleanly WITHOUT handing off (the loop must exit 0, like `/exit`).
    write_executable(bin_dir / "codex", 'HOST = "codex"\n' + log_prelude)

    env = {"PATH": f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}"}
    code, out, err = run_cli(
        ["coord", "--host", "agy", "--prompt", "Start #66.", "--now", "2026-12-15T11:00:00Z",
         "--no-attach", "--json"],
        cwd=repo,
        env=env,
    )
    assert code == 0, err
    started = json.loads(out)
    socket, session = started["tmux"]["socket"], started["tmux"]["session"]

    # `_coord-run` is what the tmux pane executes; run it in-process here.
    code, out, err = run_cli(
        ["_coord-run", "--now", "2026-12-15T11:00:00Z", "--tmux-socket", socket,
         "--tmux-session", session, "--json"],
        cwd=repo,
        env=env,
    )
    assert code == 0, err
    result = json.loads(out)
    assert result["exited_reason"] == "exited"
    assert "[portula coord] baton:portfolio · portfolio-coord · repo · gen:1 · agy" in err
    assert "switching baton 'portfolio' (gen 1 -> 2): agy -> claude" in err

    calls = [json.loads(line) for line in log_file.read_text(encoding="utf-8").splitlines()]
    assert [c["host"] for c in calls] == ["agy", "claude", "codex"]
    assert calls[0]["argv"] == ["-i=Start #66."]
    claude_argv = calls[1]["argv"]
    assert claude_argv[0] == "--session-id"
    claude_uuid = claude_argv[1]
    uuid.UUID(claude_uuid)
    assert claude_argv[2:] == [
        "-n",
        "portula coord (portfolio · gen 2)",
        "Take over #66.\nCheck ticket comment first.",
    ]
    assert calls[2]["argv"] == ["Finish verification on #66."]

    # Verify exported PORTULA_* env vars at each hop and no cross-host session ID leakage.
    state_root = str(Path(os.environ["XDG_STATE_HOME"]) / "portula")
    agy_env = calls[0]["env"]
    assert agy_env["PORTULA_COORD_MANAGED"] == "1"
    assert agy_env["PORTULA_BATON_NAME"] == "portfolio"
    assert agy_env["PORTULA_BATON_GENERATION"] == "1"
    assert agy_env["PORTULA_ROLE"] == "portfolio-coordinator"
    assert agy_env["PORTULA_STATE_DIR"] == state_root
    assert calls[1]["env"]["PORTULA_BATON_GENERATION"] == "2"
    assert calls[1]["env"]["PORTULA_SESSION_ID"] == claude_uuid
    codex_env = calls[2]["env"]
    assert codex_env["PORTULA_BATON_GENERATION"] == "3"
    assert codex_env["PORTULA_SESSION_ID"] is None
    assert codex_env["CLAUDE_SESSION_ID"] is None

    # Each hop updated the status bar of the same tmux session, in order.
    status_updates = [
        c[-1] for c in tmux_calls(fake_tmux_bin) if "set-option" in c and "status-left" in c
    ]
    assert [u.split("#[default] ")[1].strip() for u in status_updates] == [
        "baton:portfolio · portfolio-coord · repo · gen:1 · agy",
        "baton:portfolio · portfolio-coord · repo · gen:2 · claude",
        "baton:portfolio · portfolio-coord · repo · gen:3 · codex",
    ]
    assert all(
        c[c.index("-L") + 1] == socket for c in tmux_calls(fake_tmux_bin) if "set-option" in c
    )

    store = BatonStore(load_config(start_dir=repo).roots)
    final_baton = store.get_baton("portfolio")
    assert final_baton is not None
    assert final_baton["generation"] == 3
    assert final_baton["host"] == "codex"
    assert final_baton["status"] == "active"
    assert final_baton["pending_prompt"] is None


@requires_posix_tmux
def test_claude_session_id_then_resume_with_session_name(tmp_path: Path) -> None:
    repo = init_git_repo(tmp_path / "repo")
    bin_dir = tmp_path / "bin"
    log_file = tmp_path / "claude_calls.jsonl"
    write_executable(
        bin_dir / "claude",
        f"""
import json, sys
with open({str(log_file)!r}, "a", encoding="utf-8") as fh:
    fh.write(json.dumps(sys.argv[1:]) + "\\n")
""",
    )
    env = {"PATH": f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}"}

    code, out, err = run_cli(
        ["coord", "--host", "claude", "--prompt", "Boot", "--no-attach", "--json"],
        cwd=repo,
        env=env,
    )
    assert code == 0, err
    plan = json.loads(out)["attach_plan"]
    assert plan["argv"] == [
        "claude", "--session-id", "<session_uuid>", "-n", "portula coord (portfolio · gen 1)", "Boot"
    ]
    assert "pre_launch_argv" not in plan
    assert not log_file.exists()

    # First pane launch mints `--session-id <uuid>`; a later relaunch resumes that UUID.
    for _ in range(2):
        code, _, err = run_cli(["_coord-run"], cwd=repo, env=env)
        assert code == 0, err
    calls = [json.loads(line) for line in log_file.read_text(encoding="utf-8").splitlines()]
    assert calls[0][0] == "--session-id"
    assigned_uuid = calls[0][1]
    uuid.UUID(assigned_uuid)
    assert calls[0][2:] == ["-n", "portula coord (portfolio · gen 1)", "Boot"]
    assert calls[1] == ["--resume", assigned_uuid, "-n", "portula coord (portfolio · gen 1)"]

    code, cmd_text, err = run_cli(["attach", "--print-command"], cwd=repo, env=env)
    assert code == 0, err
    assert cmd_text.startswith("tmux -L portula-")
    assert cmd_text.rstrip().endswith("attach-session -t =portula-portfolio")


@requires_posix_tmux
def test_codex_queue_precreate_and_no_loop_stop(tmp_path: Path) -> None:
    repo = init_git_repo(tmp_path / "repo")
    bin_dir = tmp_path / "bin"
    log_file = tmp_path / "codex_calls.jsonl"
    src_dir = Path(__file__).resolve().parents[1] / "src"

    write_executable(
        bin_dir / "codex",
        f"""
import json, sys
args = sys.argv[1:]
with open({str(log_file)!r}, "a", encoding="utf-8") as fh:
    fh.write(json.dumps(args) + "\\n")
""",
    )
    write_executable(
        bin_dir / "agy",
        f"""
import os, subprocess, sys
sub_env = {{**os.environ, "PYTHONPATH": {str(src_dir)!r}}}
subprocess.run(
    [
        sys.executable, "-m", "portula", "handoff", "--to", "codex",
        "--resume-session-id", "thread-xyz-789",
        "--prompt", "Queued handoff message",
        "--pre-create",
    ],
    env=sub_env,
    check=True,
)
""",
    )
    env = {"PATH": f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}"}

    code, _, err = run_cli(["coord", "--host", "agy", "--no-attach"], cwd=repo, env=env)
    assert code == 0, err

    # With --no-loop, the pane loop runs agy (which pre-creates codex queue and hands off), then stops!
    code, out, err = run_cli(["_coord-run", "--no-loop", "--json"], cwd=repo, env=env)
    assert code == 0, err
    stopped = json.loads(out[out.index("{") :])  # after what the host printed
    assert stopped["exited_reason"] == "handoff_pending_no_loop"
    assert stopped["baton"]["host"] == "codex" and stopped["baton"]["generation"] == 2

    # Only `codex queue` ran during handoff; interactive `codex resume` did NOT run due to --no-loop.
    calls = [json.loads(line) for line in log_file.read_text(encoding="utf-8").splitlines()]
    assert calls == [
        ["queue", "--thread", "thread-xyz-789", "--message", "Queued handoff message", "--resume"]
    ]

    # Inspecting --print-command confirms exact resume command (pending_prompt was consumed by queue).
    code, out, err = run_cli(["attach", "--print-command", "--json"], cwd=repo, env=env)
    assert code == 0, err
    attach_info = json.loads(out)
    assert attach_info["baton"]["launch_mode"] == "codex-queue"
    assert attach_info["baton"]["pending_prompt"] is None
    assert attach_info["host_argv"] == ["codex", "resume", "thread-xyz-789"]
    assert attach_info["argv"][:2] == ["tmux", "-L"]
    assert attach_info["argv"][3:] == ["attach-session", "-t", "=portula-portfolio"]

    # Subsequent pane launch runs `codex resume thread-xyz-789`.
    code, _, err = run_cli(["_coord-run"], cwd=repo, env=env)
    assert code == 0, err
    calls = [json.loads(line) for line in log_file.read_text(encoding="utf-8").splitlines()]
    assert calls[-1] == ["resume", "thread-xyz-789"]

    # Pre-create targeting codex without --resume-session-id degrades gracefully to interactive.
    code, out, err = run_cli(
        ["handoff", "--to", "codex", "--prompt", "Fresh codex", "--pre-create", "--json"],
        cwd=repo,
        env=env,
    )
    assert code == 0, err
    degraded = json.loads(out)
    assert degraded["pre_created"] is False
    assert "requires both --resume-session-id and a prompt" in degraded["pre_create_skipped_reason"]
    assert degraded["baton"]["launch_mode"] == "tmux"
    assert degraded["baton"]["pending_prompt"] == "Fresh codex"


@requires_posix_tmux
def test_agy_optional_conversation_service_precreate_and_fallback(tmp_path: Path) -> None:
    repo = init_git_repo(tmp_path / "repo")
    code, _, err = run_cli(["coord", "--host", "codex", "--no-attach"], cwd=repo)
    assert code == 0, err

    # Without ANTIGRAVITY_LS_ADDRESS / CSRF token, --pre-create gracefully falls back to agy -i.
    code, out, err = run_cli(
        ["handoff", "--to", "agy", "--prompt", "Plain terminal handoff", "--pre-create", "--json"],
        cwd=repo,
    )
    assert code == 0, err
    fallback = json.loads(out)
    assert fallback["pre_created"] is False
    assert fallback["baton"]["launch_mode"] == "tmux"
    assert fallback["attach_plan"]["argv"] == ["agy", "-i=Plain terminal handoff"]

    # With local ConversationService HTTP server, --pre-create calls CreateConversation via urllib.
    received: list[dict[str, object]] = []
    server_state = {"status": 200, "conv_id": "conv-ls-987654"}

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:  # noqa: N802
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length)
            received.append(
                {
                    "path": self.path,
                    "content_type": self.headers.get("Content-Type"),
                    "connect_version": self.headers.get("Connect-Protocol-Version"),
                    "csrf": self.headers.get("x-antigravity-csrf-token"),
                    "body": json.loads(raw.decode("utf-8")),
                }
            )
            if server_state["status"] != 200:
                self.send_response(int(server_state["status"]))
                self.end_headers()
                self.wfile.write(b"internal failure")
                return
            body = json.dumps({"conversation": {"id": server_state["conv_id"]}}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: object) -> None:  # noqa: A002
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        ls_env = {
            "ANTIGRAVITY_LS_ADDRESS": f"127.0.0.1:{port}",
            "ANTIGRAVITY_CSRF_TOKEN": "csrf-secret-token",
            "ANTIGRAVITY_PROJECT_ID": "proj-123",
        }

        # Failure on CreateConversation must fail closed BEFORE mutating the active baton!
        server_state["status"] = 500
        code, _, err = run_cli(
            ["handoff", "--to", "agy", "--prompt", "Should fail", "--pre-create"],
            cwd=repo,
            env=ls_env,
        )
        assert code == 1
        assert "HTTP 500" in err
        store = BatonStore(load_config(start_dir=repo).roots)
        assert store.get_baton("portfolio")["generation"] == 2  # untouched!

        # Success creates conversation and stores launch_mode='agy-ls' with agy -r <id> attach cmd.
        server_state["status"] = 200
        code, out, err = run_cli(
            ["handoff", "--to", "agy", "--prompt", "Continue on agy", "--pre-create", "--json"],
            cwd=repo,
            env=ls_env,
        )
        assert code == 0, err
        created = json.loads(out)
        assert created["pre_created"] is True
        assert created["baton"]["generation"] == 3
        assert created["baton"]["launch_mode"] == "agy-ls"
        assert created["baton"]["session_id"] == "conv-ls-987654"
        assert created["baton"]["pending_prompt"] is None
        assert created["attach_plan"]["argv"] == ["agy", "-r", "conv-ls-987654"]

        req = received[-1]
        assert req["path"] == "/product.v1.ConversationService/CreateConversation"
        assert req["content_type"] == "application/json"
        assert req["connect_version"] == "1"
        assert req["csrf"] == "csrf-secret-token"
        assert req["body"]["projectId"] == "proj-123"
        assert req["body"]["prompt"] == [{"text": "Continue on agy"}]
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


@requires_posix_tmux
def test_prompt_file_symlink_and_invalid_flag_combinations_fail_closed(tmp_path: Path) -> None:
    repo = init_git_repo(tmp_path / "repo")
    code, _, err = run_cli(["coord", "--host", "codex", "--no-attach"], cwd=repo)
    assert code == 0, err

    real_file = tmp_path / "real.txt"
    real_file.write_text("Prompt text\n", encoding="utf-8")
    link_file = tmp_path / "link.txt"
    link_file.symlink_to(real_file)

    code, _, err = run_cli(
        ["handoff", "--to", "agy", "--prompt-file", str(link_file)],
        cwd=repo,
    )
    assert code == 1
    assert "refusing symlink" in err

    code, _, err = run_cli(
        ["handoff", "--to", "agy", "--prompt-file", str(tmp_path / "missing.txt")],
        cwd=repo,
    )
    assert code == 1
    assert "file not found" in err

    code, _, err = run_cli(
        ["handoff", "--check", "--prompt", "nope"],
        cwd=repo,
    )
    assert code == 1
    assert "not allowed with --check" in err

    code, _, err = run_cli(
        ["handoff", "--release", "--pre-create"],
        cwd=repo,
    )
    assert code == 1
    assert "not allowed with --release" in err


@requires_posix_tmux
def test_attach_loop_exits_cleanly_when_session_releases_baton(tmp_path: Path) -> None:
    repo = init_git_repo(tmp_path / "repo")
    bin_dir = tmp_path / "bin"
    src_dir = Path(__file__).resolve().parents[1] / "src"

    write_executable(
        bin_dir / "codex",
        f"""
import os, subprocess, sys
sub_env = {{**os.environ, "PYTHONPATH": {str(src_dir)!r}}}
subprocess.run(
    [sys.executable, "-m", "portula", "handoff", "--release", "--reason", "done"],
    env=sub_env,
    check=True,
)
""",
    )
    env = {"PATH": f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}"}
    code, _, err = run_cli(["coord", "--host", "codex", "--no-attach"], cwd=repo, env=env)
    assert code == 0, err
    code, out, err = run_cli(["_coord-run", "--json"], cwd=repo, env=env)
    assert code == 0, err
    res = json.loads(out[out.index("{") :])  # after what the host printed
    assert res["exited_reason"] == "released"
    assert res["baton"]["status"] == "released"
    assert res["attach_hint"] is None


@requires_posix_tmux
def test_relative_quota_cmd_claude_resume_session_and_release(
    tmp_path: Path,
) -> None:
    repo = init_git_repo(tmp_path / "repo")
    snap_file = tmp_path / "rel_snap.json"
    snap_file.write_text(
        json.dumps(
            make_snapshot(
                {
                    "agy": make_agent_usage(session_used=10.0, weekly_used=10.0),
                    "claude": make_agent_usage(session_used=20.0, weekly_used=20.0),
                    "codex": make_agent_usage(session_used=30.0, weekly_used=30.0),
                }
            )
        ),
        encoding="utf-8",
    )
    rel_script = user_config().parent / "scripts" / "quota_stub.py"
    write_quota_stub(rel_script.parent, snap_file, name=rel_script.name)
    user_config().write_text(
        '[coord]\nquota_cmd = ["./scripts/quota_stub.py"]\n',
        encoding="utf-8",
    )

    # Relative quota_cmd resolves against repo cwd even when process cwd differs.
    code, out, err = run_cli(["coord", "--no-attach", "--json"], cwd=repo)
    assert code == 0, err
    assert json.loads(out)["baton"]["host"] == "agy"

    # Handoff to claude with --resume-session-id -> `claude --resume <id> -n <title>`.
    existing_uuid = "22222222-3333-4444-5555-666666666666"
    code, out, err = run_cli(
        [
            "handoff",
            "--to",
            "claude",
            "--resume-session-id",
            existing_uuid,
            "--prompt",
            "Resume interactive Claude.",
            "--json",
        ],
        cwd=repo,
    )
    assert code == 0, err
    res = json.loads(out)
    assert res["baton"]["launch_mode"] == "tmux"
    assert res["attach_plan"]["argv"] == [
        "claude",
        "--resume",
        existing_uuid,
        "-n",
        "portula coord (portfolio · gen 2)",
        "Resume interactive Claude.",
    ]

    # Register active portfolio-coordinator matching baton.session_id, then hand off -> released!
    register_session(repo, host="claude", session_id=existing_uuid)
    code, out, err = run_cli(["handoff", "--to", "codex", "--json"], cwd=repo)
    assert code == 0, err
    moved = json.loads(out)
    assert moved["released_sessions"] == [f"claude:{existing_uuid}"]
    code, status_out, err = run_cli(["status", "--json"], cwd=repo)
    assert code == 0, err
    assert json.loads(status_out)["active_sessions"] == []


@requires_posix_tmux
def test_env_snapshot_is_private_and_removed_when_tmux_new_session_fails(
    tmp_path: Path, fake_tmux_bin: Path
) -> None:
    repo = init_git_repo(tmp_path / "repo")
    seen_file = tmp_path / "new_session.json"
    write_executable(
        fake_tmux_bin / "tmux",
        f"""
import json, os, stat, sys
from pathlib import Path
args = sys.argv[1:]
if "new-session" not in args:
    sys.exit(1 if "has-session" in args or "display-message" in args else 0)
seen = {{"argv": args}}
if "--env-file" in args:
    path = args[args.index("--env-file") + 1]
    seen["path"] = path
    seen["mode"] = stat.S_IMODE(os.lstat(path).st_mode)
    seen["env"] = json.loads(Path(path).read_text(encoding="utf-8"))
Path({str(seen_file)!r}).write_text(json.dumps(seen), encoding="utf-8")
sys.stderr.write("simulated new-session failure\\n")
sys.exit(1)
""",
    )
    canary = "sk-review-canary"
    old_umask = os.umask(0)  # 0600 must come from portula, not from a restrictive umask
    try:
        code, _, err = run_cli(
            ["coord", "--host", "codex", "--no-attach"], cwd=repo, env={"FAKE_API_KEY": canary}
        )
    finally:
        os.umask(old_umask)
    assert code == 1
    assert "simulated new-session failure" in err

    seen = json.loads(seen_file.read_text(encoding="utf-8"))
    assert not any(canary in arg for arg in seen["argv"]), "secret value was passed in tmux argv"
    assert "-e" not in seen["argv"]
    assert seen["mode"] == 0o600
    assert seen["env"]["FAKE_API_KEY"] == canary
    snapshot = Path(seen["path"])
    assert snapshot.parent == Path(os.environ["XDG_STATE_HOME"]) / "portula"
    assert not snapshot.exists()


@requires_posix_tmux
def test_coord_run_consumes_only_its_own_env_snapshots(tmp_path: Path) -> None:
    repo = init_git_repo(tmp_path / "repo")
    bin_dir = tmp_path / "bin"
    log_file = tmp_path / "codex_env.json"
    write_executable(
        bin_dir / "codex",
        f"""
import json, os
with open({str(log_file)!r}, "w", encoding="utf-8") as fh:
    json.dump(os.environ.get("FAKE_API_KEY"), fh)
""",
    )
    path_env = f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}"
    code, _, err = run_cli(["coord", "--host", "codex", "--no-attach"], cwd=repo, env={"PATH": path_env})
    assert code == 0, err
    state_root = Path(os.environ["XDG_STATE_HOME"]) / "portula"

    # A file that is not a portula snapshot is neither read nor deleted.
    bystander = tmp_path / "settings.json"
    bystander.write_text("{}", encoding="utf-8")
    code, _, err = run_cli(["_coord-run", "--env-file", str(bystander)], cwd=repo)
    assert code == 1
    assert "not a portula environment snapshot" in err
    assert bystander.read_text(encoding="utf-8") == "{}"

    # A symlink with a snapshot name is refused without following it.
    link = state_root / ".coord-env.portula-portfolio.link.json"
    link.symlink_to(bystander)
    code, _, err = run_cli(["_coord-run", "--env-file", str(link)], cwd=repo)
    assert code == 1
    assert "cannot read environment snapshot" in err
    assert bystander.read_text(encoding="utf-8") == "{}"
    assert not link.is_symlink()

    # A snapshot that cannot be used is still removed, and no host is launched.
    for bad in ("not json", "[]", '{"PATH": 1}'):
        broken = state_root / ".coord-env.portula-portfolio.broken.json"
        broken.write_text(bad, encoding="utf-8")
        code, _, err = run_cli(["_coord-run", "--env-file", str(broken)], cwd=repo)
        assert code == 1
        assert "environment snapshot" in err
        assert not broken.exists()
        assert not log_file.exists()

    # A valid snapshot is the host's environment, and is gone once it has been read.
    good = state_root / ".coord-env.portula-portfolio.good.json"
    good.write_text(json.dumps({"PATH": path_env, "HOME": os.environ["HOME"], "FAKE_API_KEY": "from-snapshot"}), encoding="utf-8")
    code, _, err = run_cli(
        ["_coord-run", "--env-file", str(good)], cwd=repo, env={"FAKE_API_KEY": "from-tmux-server"}
    )
    assert code == 0, err
    assert json.loads(log_file.read_text(encoding="utf-8")) == "from-snapshot"
    assert not good.exists()


@pytest.mark.parametrize("host", ["claude", "codex", "agy"])
@requires_posix_tmux
def test_coord_strips_project_from_snapshot_attach_plan_and_launched_host(
    tmp_path: Path, fake_tmux_bin: Path, host: str,
) -> None:
    repo = init_git_repo(tmp_path / "repo")
    seen = tmp_path / "host-project.json"
    write_executable(
        fake_tmux_bin / host,
        f"""
import json, os
from pathlib import Path
Path({str(seen)!r}).write_text(json.dumps(os.environ.get("PORTULA_PROJECT")), encoding="utf-8")
""",
    )
    code, out, err = run_cli(
        ["coord", "--host", host, "--no-attach", "--json"], cwd=repo, env={"PORTULA_PROJECT": "caller-project"},
    )
    assert (code, err) == (0, "")
    result = json.loads(out)
    assert "PORTULA_PROJECT" not in result["attach_plan"]["env"]
    assert "PORTULA_PROJECT" not in coord.build_baton_env_vars(
        {**result["baton"], "project": "portula"}, state_root=tmp_path / "state",
    )
    start = next(args for args in tmux_calls(fake_tmux_bin) if "new-session" in args)
    snapshot = Path(start[start.index("--env-file") + 1])
    assert "PORTULA_PROJECT" not in json.loads(snapshot.read_text(encoding="utf-8"))
    code, _, err = run_cli(
        ["_coord-run", "--env-file", str(snapshot), "--no-loop"], cwd=repo,
        env={"PORTULA_PROJECT": "tmux-server-project"},
    )
    assert code == 0, err
    assert json.loads(seen.read_text(encoding="utf-8")) is None
    assert not snapshot.exists()


# ---------------------------------------------------------------------------
# 5. Review-driven regression tests (caller safety, attach atomicity, edge cases)
# ---------------------------------------------------------------------------


def test_status_bar_failure_does_not_abort_the_handoff_loop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = init_git_repo(tmp_path / "repo")
    config = load_config(start_dir=repo)
    store = BatonStore(config.roots)
    store.start_baton(start_dir=repo, start_repository=repo / ".git", name="portfolio", host="codex")
    launched: list[str] = []

    def fake_host(argv: list[str], **kwargs: object) -> coord.supervise.HostRun:
        launched.append(Path(argv[0]).name)
        if launched == ["codex"]:
            store.start_baton(start_dir=repo, start_repository=repo / ".git", name="portfolio", host="agy", force_new=True)
        return coord.supervise.HostRun(returncode=0, ended=coord.supervise.ENDED_SELF)

    def failing_status(*args: object, **kwargs: object) -> None:
        raise PortulaError("tmux set-option failed: timed out")

    monkeypatch.setattr(coord, "_resolve_executable", lambda name, env, *, action: name)
    monkeypatch.setattr(coord, "tmux_set_status", failing_status)
    monkeypatch.setattr(coord, "tmux_kill_session", lambda *args, **kwargs: False)
    monkeypatch.setattr(coord, "codex_runs_alone", lambda env: False)
    monkeypatch.setattr(coord.supervise, "run_host", fake_host)
    target = coord.TmuxTarget(
        executable="tmux", socket="unused", config_path=tmp_path / "tmux.conf", session="unused",
        name="portfolio",
    )

    result = coord.run_coord_loop(
        store=store, config=config, name="portfolio", env={}, tmux_target=target
    )

    assert launched == ["codex", "agy"]
    assert result["exited_reason"] == "exited"


def test_caller_session_mismatch_without_host_and_delegated_role_rejection(tmp_path: Path) -> None:
    repo = init_git_repo(tmp_path / "repo")
    store = BatonStore(load_config(start_dir=repo).roots)

    # Register an active coordinator session and a same-host delegated leaf-worker session.
    store.register_session(
        host="codex",
        session_id="coord-codex-1",
        role="portfolio-coordinator",
        baton_holder=True,
        now="2026-12-15T12:00:00Z",
    )
    store.register_session(
        host="codex",
        session_id="worker-codex-1",
        role="leaf-worker",
        now="2026-12-15T12:00:01Z",
    )
    store.start_baton(
        start_dir=repo, start_repository=repo / ".git",
        name="portfolio",
        host="codex",
        session_id="coord-codex-1",
        status="active",
        now="2026-12-15T12:00:02Z",
    )

    # 1) PORTULA_SESSION_ID mismatch WITHOUT PORTULA_HOST must fail closed and never release sessions.
    code, _, err = run_cli(
        ["handoff", "--to", "agy"],
        cwd=repo,
        env={"PORTULA_SESSION_ID": "worker-codex-1"},
    )
    assert code == 1
    assert "does not hold baton" in err or "delegated role" in err
    assert store.get_baton("portfolio")["generation"] == 1
    assert store.get_session(host="codex", session_id="worker-codex-1")["status"] == "active"

    # Also fail closed for an unregistered wrong PORTULA_SESSION_ID without PORTULA_HOST.
    code, _, err = run_cli(
        ["handoff", "--to", "agy"],
        cwd=repo,
        env={"PORTULA_SESSION_ID": "some-other-session"},
    )
    assert code == 1
    assert "does not hold baton" in err
    assert store.get_baton("portfolio")["generation"] == 1

    # 2) Interactive baton with session_id=None on codex: same-host delegated child worker
    #    must be rejected (both via registered sessions.role and via PORTULA_ROLE env) and must
    #    never have its own worker session released.
    store.start_baton(
        start_dir=repo, start_repository=repo / ".git",
        name="no-sid",
        host="codex",
        session_id=None,
        status="active",
        now="2026-12-15T12:01:00Z",
    )
    # Delegated worker via CODEX_THREAD_ID (registered in sessions as leaf-worker).
    for extra_args in (
        ["handoff", "--name", "no-sid", "--to", "agy"],
        ["handoff", "--name", "no-sid", "--release"],
    ):
        code, _, err = run_cli(
            extra_args,
            cwd=repo,
            env={"CODEX_THREAD_ID": "worker-codex-1"},
        )
        assert code == 1, f"delegated worker should be rejected for {extra_args}"
        assert "leaf-worker" in err
    assert store.get_baton("no-sid")["status"] == "active"
    assert store.get_baton("no-sid")["generation"] == 1
    assert store.get_session(host="codex", session_id="worker-codex-1")["status"] == "active"

    # Delegated role via PORTULA_ROLE env (even without a sessions row) must be rejected.
    for role in ("leaf-worker", "reviewer", "epic-coordinator"):
        code, _, err = run_cli(
            ["handoff", "--name", "no-sid", "--to", "agy"],
            cwd=repo,
            env={"PORTULA_ROLE": role},
        )
        assert code == 1, f"PORTULA_ROLE={role} should be rejected"
        assert role in err

    # Direct store release must never clobber a non-coordinator session even if its ID matches.
    store.start_baton(
        start_dir=repo, start_repository=repo / ".git",
        name="guard-role",
        host="codex",
        session_id="worker-codex-1",
        status="active",
        now="2026-12-15T12:02:00Z",
    )
    _, released = store.release_baton(name="guard-role", now="2026-12-15T12:02:05Z")
    assert released == []
    assert store.get_session(host="codex", session_id="worker-codex-1")["status"] == "active"


@requires_posix_tmux
def test_missing_executable_preserves_pending_prompt_and_active_claude_none_session_safe(
    tmp_path: Path, fake_tmux_bin: Path
) -> None:
    repo = init_git_repo(tmp_path / "repo")
    empty_bin = tmp_path / "empty-bin"
    empty_bin.mkdir()
    tmux_only_bin = tmp_path / "tmux-only-bin"
    write_executable(tmux_only_bin / "tmux", FAKE_TMUX)
    for command in ("agr", "howhard"):
        write_executable(tmux_only_bin / command, "")
    missing_env = {"PATH": path_with_git(tmux_only_bin)}

    # `portula coord` refuses to record a baton whose host TUI cannot launch.
    code, _, err = run_cli(
        ["coord", "--host", "codex", "--prompt", "Never recorded", "--no-attach"],
        cwd=repo,
        env=missing_env,
    )
    assert code == 1
    assert "host executable 'codex' was not found on PATH" in err
    store = BatonStore(load_config(start_dir=repo).roots)
    assert store.get_baton("portfolio") is None
    assert not (tmux_only_bin / "tmux_calls.jsonl").exists() or not any(
        "new-session" in c for c in tmux_calls(tmux_only_bin)
    )

    # 1) Pending codex baton with prompt: the pane loop with missing `codex` must fail BEFORE
    #    activating baton or clearing pending_prompt.
    store.start_baton(
        start_dir=repo, start_repository=repo / ".git",
        name="portfolio",
        host="codex",
        pending_prompt="Preserve this prompt",
        now="2026-12-15T12:00:00Z",
    )
    code, _, err = run_cli(["_coord-run"], cwd=repo, env={"PATH": path_with_git(empty_bin)})
    assert code == 1
    assert "not found on PATH" in err
    baton = store.get_baton("portfolio")
    assert baton is not None
    assert baton["status"] == "pending_launch"
    assert baton["pending_prompt"] == "Preserve this prompt"
    # `portula attach` also refuses to start a pane whose host cannot launch.
    code, _, err = run_cli(["attach"], cwd=repo, env=missing_env)
    assert code == 1
    assert "not found on PATH" in err

    # Once `codex` becomes available, the pane loop delivers the preserved prompt cleanly!
    real_bin = tmp_path / "bin"
    log_file = tmp_path / "calls.jsonl"
    write_executable(
        real_bin / "codex",
        f"""
import json, sys
with open({str(log_file)!r}, "a", encoding="utf-8") as fh:
    fh.write(json.dumps(["codex", *sys.argv[1:]]) + "\\n")
""",
    )
    code, _, err = run_cli(["_coord-run"], cwd=repo, env={"PATH": path_with_git(real_bin)})
    assert code == 0, err
    assert json.loads(log_file.read_text(encoding="utf-8").splitlines()[0]) == [
        "codex",
        "Preserve this prompt",
    ]
    assert store.get_baton("portfolio")["status"] == "active"
    assert store.get_baton("portfolio")["pending_prompt"] is None

    # 2) Pending claude baton with missing `claude` must NOT persist a phantom UUID.
    store.start_baton(
        start_dir=repo, start_repository=repo / ".git",
        name="claude-miss", host="claude", pending_prompt="Keep me", now="2026-12-15T12:05:00Z"
    )
    code, _, err = run_cli(
        ["_coord-run", "--name", "claude-miss"], cwd=repo, env={"PATH": path_with_git(empty_bin)}
    )
    assert code == 1
    assert "not found on PATH" in err
    c_baton = store.get_baton("claude-miss")
    assert c_baton["status"] == "pending_launch"
    assert c_baton["session_id"] is None
    assert c_baton["pending_prompt"] == "Keep me"

    # 3) Active claude baton with session_id=None must mint
    #    `--session-id <uuid>`, NEVER execute `claude --resume None`.
    store.start_baton(
        start_dir=repo, start_repository=repo / ".git",
        name="claude-active-none",
        host="claude",
        session_id=None,
        status="active",
        now="2026-12-15T12:10:00Z",
    )
    claude_log = tmp_path / "claude_calls.jsonl"
    write_executable(
        real_bin / "claude",
        f"""
import json, sys
with open({str(claude_log)!r}, "a", encoding="utf-8") as fh:
    fh.write(json.dumps(sys.argv[1:]) + "\\n")
""",
    )
    code, _, err = run_cli(
        ["_coord-run", "--name", "claude-active-none"], cwd=repo, env={"PATH": path_with_git(real_bin)}
    )
    assert code == 0, err
    invoked = json.loads(claude_log.read_text(encoding="utf-8").splitlines()[0])
    assert invoked[0] == "--session-id"
    assert invoked[1] != "None"
    uuid.UUID(invoked[1])


@requires_posix_tmux
def test_hyphen_leading_prompts_and_session_ids_handled_safely(tmp_path: Path) -> None:
    repo = init_git_repo(tmp_path / "repo")
    bin_dir = tmp_path / "bin"
    log_file = tmp_path / "hyphen_calls.jsonl"
    for host in ("claude", "codex", "agy"):
        write_executable(
            bin_dir / host,
            f"""
import json, sys
args = sys.argv[1:]
with open({str(log_file)!r}, "a", encoding="utf-8") as fh:
    fh.write(json.dumps([{host!r}, *args]) + "\\n")
""",
        )
    env = {"PATH": f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}"}
    bullet_prompt = "- Take over #41\n- Verify landing"

    # Leading '-' in --resume-session-id must be rejected fail-closed.
    code, _, err = run_cli(["coord", "--host", "codex", "--no-attach"], cwd=repo, env=env)
    assert code == 0, err
    code, _, err = run_cli(
        ["handoff", "--to", "codex", "--resume-session-id=--dangerously-skip-permissions"],
        cwd=repo,
        env=env,
    )
    assert code == 1
    assert "must not start with '-'" in err

    # Codex queue pre-create with hyphen-leading prompt uses `--message=<prompt>`.
    code, out, err = run_cli(
        [
            "handoff",
            "--to",
            "codex",
            "--resume-session-id",
            "thread-1",
            f"--prompt={bullet_prompt}",
            "--pre-create",
            "--json",
        ],
        cwd=repo,
        env=env,
    )
    assert code == 0, err
    assert json.loads(out)["pre_created"] is True

    # Codex interactive attach with hyphen-leading prompt inserts `--`.
    code, out, err = run_cli(
        ["handoff", "--to", "codex", f"--prompt={bullet_prompt}", "--json"], cwd=repo, env=env
    )
    assert code == 0, err
    assert json.loads(out)["attach_plan"]["argv"] == ["codex", "--", bullet_prompt]
    code, _, err = run_cli(["_coord-run"], cwd=repo, env=env)
    assert code == 0, err

    # Claude pre-create is skipped (the pane launches Claude directly) and keeps the prompt.
    code, out, err = run_cli(
        ["handoff", "--to", "claude", f"--prompt={bullet_prompt}", "--pre-create", "--json"],
        cwd=repo,
        env=env,
    )
    assert code == 0, err
    skipped = json.loads(out)
    assert skipped["pre_created"] is False
    assert skipped["baton"]["pending_prompt"] == bullet_prompt
    assert skipped["attach_plan"]["argv"][-2:] == ["--", bullet_prompt]

    # Claude pane launch with hyphen-leading prompt inserts `--`.
    code, _, err = run_cli(
        [
            "coord",
            "--name",
            "ci",
            "--host",
            "claude",
            f"--prompt={bullet_prompt}",
            "--no-attach",
        ],
        cwd=repo,
        env=env,
    )
    assert code == 0, err
    code, _, err = run_cli(["_coord-run", "--name", "ci"], cwd=repo, env=env)
    assert code == 0, err

    # Agy fresh attach with hyphen-leading bullet prompt uses `-i=<prompt>`.
    code, out, err = run_cli(
        ["handoff", "--to", "agy", f"--prompt={bullet_prompt}", "--json"],
        cwd=repo,
        env=env,
    )
    assert code == 0, err
    assert json.loads(out)["attach_plan"]["argv"] == ["agy", f"-i={bullet_prompt}"]
    code, _, err = run_cli(["_coord-run"], cwd=repo, env=env)
    assert code == 0, err

    # Agy exact `-h` (fresh) and `--help` (resume) prompts use `-i=<prompt>` so agy never prints help.
    code, out, err = run_cli(
        ["handoff", "--to", "agy", "--prompt=-h", "--json"],
        cwd=repo,
        env=env,
    )
    assert code == 0, err
    assert json.loads(out)["attach_plan"]["argv"] == ["agy", "-i=-h"]
    code, _, err = run_cli(["_coord-run"], cwd=repo, env=env)
    assert code == 0, err

    code, out, err = run_cli(
        [
            "handoff",
            "--to",
            "agy",
            "--resume-session-id",
            "existing-agy-1",
            "--prompt=--help",
            "--json",
        ],
        cwd=repo,
        env=env,
    )
    assert code == 0, err
    assert json.loads(out)["attach_plan"]["argv"] == ["agy", "-r", "existing-agy-1", "-i=--help"]
    code, _, err = run_cli(["_coord-run"], cwd=repo, env=env)
    assert code == 0, err

    calls = [json.loads(line) for line in log_file.read_text(encoding="utf-8").splitlines()]
    assert ["codex", "queue", "--thread", "thread-1", f"--message={bullet_prompt}", "--resume"] in calls
    assert ["codex", "--", bullet_prompt] in calls
    claude_interactive_calls = [c for c in calls if c[:2] == ["claude", "--session-id"]]
    assert len(claude_interactive_calls) == 1
    assert claude_interactive_calls[0][3:] == ["-n", "portula coord (ci · gen 1)", "--", bullet_prompt]
    assert ["agy", f"-i={bullet_prompt}"] in calls
    assert ["agy", "-i=-h"] in calls
    assert ["agy", "-r", "existing-agy-1", "-i=--help"] in calls


@requires_posix_tmux
def test_agy_resume_with_precreate_ls_address_validation_subdir_quota_cooldown_and_stale_check(
    tmp_path: Path,
) -> None:
    repo = init_git_repo(tmp_path / "repo")
    subdir = repo / "nested" / "sub"
    subdir.mkdir(parents=True)

    # 1) Relative quota_cmd in repo-root portula.toml resolves against portula.toml's parent
    #    even when invoked from a nested subdirectory!
    snap_file = tmp_path / "sub_snap.json"
    snap_file.write_text(
        json.dumps(
            make_snapshot(
                {
                    "agy": make_agent_usage(session_used=95.0, weekly_used=20.0),  # 5% low
                    "claude": make_agent_usage(
                        session_used=10.0, weekly_used=10.0, eligible_as_host_native=False
                    ),  # ineligible target despite 90% headroom!
                    "codex": make_agent_usage(session_used=20.0, weekly_used=20.0),  # 80%
                }
            )
        ),
        encoding="utf-8",
    )
    rel_script = user_config().parent / "scripts" / "quota_stub.py"
    write_quota_stub(rel_script.parent, snap_file, name=rel_script.name)
    user_config().write_text(
        '[coord]\nquota_cmd = ["./scripts/quota_stub.py"]\n', encoding="utf-8"
    )

    code, out, err = run_cli(
        ["coord", "--no-attach", "--now", "2026-12-15T13:00:00Z", "--json"], cwd=subdir
    )
    assert code == 0, err
    assert json.loads(out)["baton"]["host"] == "codex"  # claude excluded by eligible_as_host_native=False

    # Explicit assertion: eligible_as_host_native=False excludes candidate target in evaluate_handoff.
    parsed = parse_usage_snapshot(json.loads(snap_file.read_text(encoding="utf-8")))
    ev_target = evaluate_handoff(
        parsed,
        active_host="agy",
        coord=load_config(start_dir=subdir).coord,
        now="2026-12-15T13:00:00Z",
    )
    assert ev_target["hosts"]["claude"]["eligible_as_handoff_target"] is False
    assert ev_target["recommended_target"] == "codex"

    # Explicit assertion: boolean used_pct is rejected in parse_usage_snapshot.
    bad_bool_snap = make_snapshot(
        {"agy": make_agent_usage(session_used=True, weekly_used=10.0)}  # type: ignore[arg-type]
    )
    with pytest.raises(PortulaError, match="finite number"):
        parse_usage_snapshot(bad_bool_snap)

    # Explicit assertion: sub-millisecond remaining cooldown keeps cooldown_active=True!
    ev_subms = evaluate_handoff(
        parsed,
        active_host="agy",
        coord=load_config(start_dir=subdir).coord,
        last_handoff_at="2026-12-15T13:00:00.000000Z",
        now="2026-12-15T13:29:59.999800Z",  # 0.0002s remaining < 0.0005s
    )
    assert ev_subms["cooldown_active"] is True
    assert ev_subms["cooldown_remaining_seconds"] > 0.0
    assert ev_subms["decision"] == "cooldown_active"
    assert ev_subms["should_handoff"] is False

    # 2) handoff --to agy --resume-session-id <id> --pre-create preserves resume_session_id
    #    instead of silently calling CreateConversation!
    ls_env = {
        "ANTIGRAVITY_LS_ADDRESS": "127.0.0.1:1",  # unreachable port; must NOT be called!
        "ANTIGRAVITY_CSRF_TOKEN": "tok",
    }
    code, out, err = run_cli(
        [
            "handoff",
            "--to",
            "agy",
            "--resume-session-id",
            "existing-conv-42",
            "--prompt",
            "Resume existing conv",
            "--pre-create",
            "--now",
            "2026-12-15T13:05:00Z",
            "--json",
        ],
        cwd=subdir,
        env=ls_env,
    )
    assert code == 0, err
    res = json.loads(out)
    assert res["pre_created"] is False
    assert res["baton"]["session_id"] == "existing-conv-42"
    assert res["baton"]["launch_mode"] == "tmux"
    assert res["attach_plan"]["argv"] == ["agy", "-r", "existing-conv-42", "-i=Resume existing conv"]

    # 3) ANTIGRAVITY_LS_ADDRESS rejects userinfo '@', unmatched IPv6 brackets, and invalid ports fail-closed.
    for bad_addr in (
        "user@127.0.0.1:9000",
        "127.0.0.1:notaport",
        "127.0.0.1:99999",
        "127.0.0.1:0",
        "[::1",
        "127.0.0.1:80]",
        "[[::1]]:80",
        "[]:8080",
    ):
        code, _, err = run_cli(
            ["handoff", "--to", "agy", "--prompt", "hi", "--pre-create"],
            cwd=subdir,
            env={"ANTIGRAVITY_LS_ADDRESS": bad_addr, "ANTIGRAVITY_CSRF_TOKEN": "tok"},
        )
        assert code == 1, f"expected invalid ANTIGRAVITY_LS_ADDRESS rejection for {bad_addr}"
        assert "invalid ANTIGRAVITY_LS_ADDRESS" in err

    # Valid bracketed IPv6 host:port passes address validation (reaches CSRF validation without error).
    code, _, err = run_cli(
        ["handoff", "--to", "agy", "--prompt", "hi", "--pre-create"],
        cwd=subdir,
        env={"ANTIGRAVITY_LS_ADDRESS": "[::1]:8080", "ANTIGRAVITY_CSRF_TOKEN": "bad\ntoken"},
    )
    assert code == 1
    assert "invalid ANTIGRAVITY_CSRF_TOKEN" in err

    # 4) handoff --check honors PORTULA_BATON_GENERATION from managed env (fails closed if stale).
    code, _, err = run_cli(
        ["handoff", "--check", "--now", "2026-12-15T13:40:00Z", "--json"],
        cwd=subdir,
        env={
            "PORTULA_COORD_MANAGED": "1",
            "PORTULA_BATON_NAME": "portfolio",
            "PORTULA_BATON_GENERATION": "1",  # baton is now at gen 2!
        },
    )
    assert code == 1
    assert "generation conflict" in err


# ---------------------------------------------------------------------------
# A coordinator that gave up the baton stays released when its session resumes
# ---------------------------------------------------------------------------


def _coordinator_host_stub(src_dir: Path, log_file: Path) -> str:
    """A host TUI that runs the real SessionStart hook and then one optional `portula` command."""
    return f"""
import json, os, subprocess, sys
from pathlib import Path

host = Path(sys.argv[0]).name
args = sys.argv[1:]
if "--session-id" in args:
    session_id, source = args[args.index("--session-id") + 1], "startup"
elif "--resume" in args:
    session_id, source = args[args.index("--resume") + 1], "resume"
else:
    session_id, source = os.environ["STUB_SESSION_ID"], "startup"
env = {{**os.environ, "PYTHONPATH": {str(src_dir)!r}}}
if host == "codex":
    env["CODEX_THREAD_ID"] = session_id
payload = {{"session_id": session_id, "source": source, "cwd": os.getcwd()}}
hook = subprocess.run(
    [sys.executable, "-m", "portula", "hook", "session-start", "--host", host],
    input=json.dumps(payload), env=env, text=True, check=True, capture_output=True,
)
assert json.loads(hook.stdout), "session-start hook failed open"
with open({str(log_file)!r}, "a", encoding="utf-8") as fh:
    fh.write(json.dumps({{"host": host, "session_id": session_id, "source": source}}) + "\\n")
if os.environ.get("STUB_ACTION"):
    subprocess.run(
        [sys.executable, "-m", "portula", *json.loads(os.environ["STUB_ACTION"])],
        env=env, check=True, capture_output=True,
    )
"""


class CoordinatorHosts:
    """Drive the baton the way production does, through `coord` and `_coord-run` with stub hosts.

    `portula coord` claims the baton with no session; `_coord-run` then activates it with the
    session ID it mints for Claude, and the stub host runs the real hook and CLI inside it.
    """

    def __init__(self, tmp_path: Path, repo: Path) -> None:
        self.repo = repo
        self.bin_dir = tmp_path / "coordinator_hosts_bin"
        self.log_file = tmp_path / "coordinator_hosts.jsonl"
        body = _coordinator_host_stub(Path(__file__).resolve().parents[1] / "src", self.log_file)
        for host in ("claude", "codex"):
            write_executable(self.bin_dir / host, body)

    def _env(self, **extra: str) -> dict[str, str]:
        return {"PATH": f"{self.bin_dir}{os.pathsep}{os.environ.get('PATH', '')}", **extra}

    def claim(self, *, host: str = "claude", force_new: bool = False) -> None:
        argv = ["coord", "--host", host, "--no-attach"] + (["--force-new"] if force_new else [])
        code, _, err = run_cli(argv, cwd=self.repo, env=self._env())
        assert code == 0, err

    def launch(self, *action: str, session_id: str = "stub-thread") -> str:
        """Run the baton holder once (no loop); it runs `portula *action` and returns its session ID."""
        env = self._env(STUB_SESSION_ID=session_id, STUB_ACTION=json.dumps(action) if action else "")
        code, _, err = run_cli(["_coord-run", "--no-loop"], cwd=self.repo, env=env)
        assert code == 0, err
        lines = self.log_file.read_text(encoding="utf-8").splitlines()
        return str(json.loads(lines[-1])["session_id"])

    def start(self, *action: str) -> str:
        """Claim a Claude baton on the default baton and run its coordinator."""
        self.claim()
        return self.launch(*action)


def resume_session(repo: Path, host: str, session_id: str) -> None:
    """Deliver the host's SessionStart hook for a resumed session."""
    code, out, err = run_cli(
        ["hook", "session-start", "--host", host],
        cwd=repo,
        stdin_text=json.dumps({"session_id": session_id, "source": "resume", "cwd": str(repo)}),
    )
    assert code == 0, err
    # A session that coordinates nothing is told nothing.
    assert bool(json.loads(out)) is ((host, session_id) in active_sessions(repo))


def status_json(repo: Path) -> dict[str, object]:
    code, out, err = run_cli(["status", "--json"], cwd=repo)
    assert code == 0, err
    return json.loads(out)


def recorded_sessions(repo: Path) -> dict[tuple[str, str], str]:
    status = status_json(repo)
    rows = [*status["active_sessions"], *status["historical_sessions"]]
    return {(str(r["host"]), str(r["session_id"])): str(r["status"]) for r in rows}


def active_sessions(repo: Path) -> set[tuple[str, str]]:
    return {key for key, status in recorded_sessions(repo).items() if status == "active"}


@requires_posix_tmux
def test_resume_keeps_a_coordinator_released_after_the_next_coordinator_hands_off(tmp_path: Path) -> None:
    repo = init_git_repo(tmp_path / "repo")
    hosts = CoordinatorHosts(tmp_path, repo)
    first = hosts.start("handoff", "--release")
    assert recorded_sessions(repo) == {("claude", first): "released"}

    # A second coordinator reuses the baton and hands the baton to another host.
    second = hosts.start("handoff", "--to", "codex")
    assert second != first
    assert recorded_sessions(repo) == {("claude", first): "released", ("claude", second): "released"}

    resume_session(repo, "claude", first)

    assert recorded_sessions(repo) == {("claude", first): "released", ("claude", second): "released"}


@requires_posix_tmux
def test_resume_keeps_every_earlier_coordinator_released_while_the_latest_holds_the_baton(
    tmp_path: Path,
) -> None:
    repo = init_git_repo(tmp_path / "repo")
    hosts = CoordinatorHosts(tmp_path, repo)
    first = hosts.start("handoff", "--release")
    second = hosts.start("handoff", "--release")
    third = hosts.start()
    assert active_sessions(repo) == {("claude", third)}

    resume_session(repo, "claude", first)
    resume_session(repo, "claude", second)

    assert recorded_sessions(repo) == {
        ("claude", first): "released",
        ("claude", second): "released",
        ("claude", third): "active",
    }


@pytest.mark.parametrize("how", ["release", "handoff", "force-new"])
@requires_posix_tmux
def test_resume_keeps_a_coordinator_released_after_its_baton_left(tmp_path: Path, how: str) -> None:
    repo = init_git_repo(tmp_path / "repo")
    hosts = CoordinatorHosts(tmp_path, repo)
    action = {"release": ("handoff", "--release"), "handoff": ("handoff", "--to", "codex")}.get(how, ())
    session = hosts.start(*action)
    if how == "force-new":
        assert active_sessions(repo) == {("claude", session)}
        hosts.claim(force_new=True)
    assert recorded_sessions(repo) == {("claude", session): "released"}

    resume_session(repo, "claude", session)

    assert recorded_sessions(repo) == {("claude", session): "released"}


@pytest.mark.parametrize("baton_status", ["pending_launch", "active"])
@requires_posix_tmux
def test_resume_reactivates_a_coordinator_that_was_handed_the_baton_back(
    tmp_path: Path, baton_status: str
) -> None:
    repo = init_git_repo(tmp_path / "repo")
    hosts = CoordinatorHosts(tmp_path, repo)
    first = hosts.start("handoff", "--to", "codex")
    assert recorded_sessions(repo) == {("claude", first): "released"}

    # The Codex coordinator hands the baton back to the first Claude session.
    codex = hosts.launch("handoff", "--to", "claude", "--resume-session-id", first, session_id="thread-1")
    assert codex == "thread-1"
    assert recorded_sessions(repo) == {("claude", first): "released", ("codex", "thread-1"): "released"}
    if baton_status == "active":
        assert hosts.launch() == first
    else:
        resume_session(repo, "claude", first)

    assert recorded_sessions(repo) == {("claude", first): "active", ("codex", "thread-1"): "released"}


def _session_columns(repo: Path) -> list[str]:
    database = load_config(start_dir=repo).roots.database_path
    conn = sqlite3.connect(database)
    try:
        return [str(row[1]) for row in conn.execute("PRAGMA table_info(sessions)")]
    finally:
        conn.close()


def _make_state_pre_migration(repo: Path) -> None:
    """Leave the tables and rows that a release before ``baton_released_at`` wrote."""
    database = load_config(start_dir=repo).roots.database_path
    legacy_stores.downgrade(database, "unreleased")
    conn = sqlite3.connect(database)
    try:
        conn.execute("ALTER TABLE sessions DROP COLUMN baton_released_at")
        conn.commit()
    finally:
        conn.close()
    assert {"baton_released_at", "baton_holder"}.isdisjoint(_session_columns(repo))


@requires_posix_tmux
def test_a_state_database_from_before_the_migration_keeps_released_coordinators_released(
    tmp_path: Path,
) -> None:
    repo = init_git_repo(tmp_path / "repo")
    hosts = CoordinatorHosts(tmp_path, repo)
    first = hosts.start("handoff", "--release")
    second = hosts.start("handoff", "--to", "codex")
    # The baton and the handoff log no longer name the first coordinator; only its own row does.
    before = status_json(repo)
    assert first not in json.dumps([before["coordinator_batons"], before["handoffs"]])
    _make_state_pre_migration(repo)

    # Reading never migrates the database.
    after_downgrade = status_json(repo)
    assert all(n["fiber_id"] is None for n in after_downgrade["org_nodes"])
    assert {
        **after_downgrade,
        "org_nodes": [{**n, "fiber_id": None} for n in after_downgrade["org_nodes"]],
    } == {
        **before,
        "org_nodes": [{**n, "fiber_id": None} for n in before["org_nodes"]],
    }
    assert "baton_released_at" not in _session_columns(repo)

    # The first write migrates it in place and keeps the earlier coordinators released.
    assert hosts.launch("handoff", "--release", session_id="thread-1") == "thread-1"
    assert "baton_released_at" in _session_columns(repo)
    resume_session(repo, "claude", first)
    assert recorded_sessions(repo) == {
        ("claude", first): "released", ("claude", second): "released", ("codex", "thread-1"): "released"
    }

    # The migrated database keeps working for the next coordinators and resumes.
    third = hosts.start("handoff", "--release")
    fourth = hosts.start()
    for host, earlier in (("claude", first), ("claude", second), ("codex", "thread-1"), ("claude", third)):
        resume_session(repo, host, earlier)
    assert active_sessions(repo) == {("claude", fourth)}
