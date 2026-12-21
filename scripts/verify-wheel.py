"""Verify built wheel and sdist artifacts in an isolated, stdlib-only venv."""

import ast
import configparser
from email.parser import Parser
import json
import os
from pathlib import Path
import subprocess
import sys
import tarfile
import tempfile
import tomllib
import zipfile

ROOT = Path(__file__).resolve().parents[1]
SKILLS = ("coordinator-handoff",)
MANIFESTS = ("plugin.json", ".claude-plugin/plugin.json", ".antigravity-plugin/plugin.json")
PACKAGE_DIRS = ("src", "skills", "hooks", "docs", "scripts", "tests", ".agents", ".claude-plugin", ".antigravity-plugin")
PACKAGE_FILES = (
    "CLAUDE.md", "AGENTS.md", "README.md", "CHANGELOG.md", "LICENSE",
    "pyproject.toml", ".howhard-description", ".readthedocs.yaml", "plugin.json",
    "hooks.json", "agcoord.toml", "gardenia.toml",
)


def check_project_metadata(root: Path = ROOT) -> None:
    data = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))
    assert data["build-system"] == {"requires": ["flit_core>=3.12,<4"], "build-backend": "flit_core.buildapi"}
    assert data["project"]["requires-python"] == ">=3.11"
    assert data["project"]["dependencies"] == []
    assert set(data["project"]["optional-dependencies"]) == {"test", "docs"}


def expected_sdist_paths() -> set[str]:
    """Compare the archive against every tracked package file, including references."""
    if (ROOT / ".git").exists():
        files = subprocess.check_output(["git", "ls-files", "-z"], cwd=ROOT).decode().split("\0")
        return set(PACKAGE_FILES) | {name for name in files if name.split("/", 1)[0] in PACKAGE_DIRS}
    # Verification also works from an unpacked source distribution.
    return set(PACKAGE_FILES) | {
        path.relative_to(ROOT).as_posix() for directory in PACKAGE_DIRS
        for path in (ROOT / directory).rglob("*") if path.is_file()
        and "__pycache__" not in path.parts and "_build" not in path.parts
        and not path.name.endswith((".pyc", ".pyo"))
        and not any(part.endswith(".egg-info") for part in path.parts)
    }


def read_checkout_version(root: Path = ROOT) -> str:
    """Read ``__version__`` directly from ``src/portula/__init__.py`` without importing it."""
    init_path = root / "src" / "portula" / "__init__.py"
    tree = ast.parse(init_path.read_text(encoding="utf-8"))
    for node in tree.body:
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if (
                    isinstance(target, ast.Name)
                    and target.id == "__version__"
                    and isinstance(node.value, ast.Constant)
                    and isinstance(node.value.value, str)
                    and node.value.value.strip()
                ):
                    return node.value.value.strip()
        elif (
            isinstance(node, ast.AnnAssign)
            and isinstance(node.target, ast.Name)
            and node.target.id == "__version__"
            and isinstance(node.value, ast.Constant)
            and isinstance(node.value.value, str)
            and node.value.value.strip()
        ):
            return node.value.value.strip()
    raise RuntimeError(f"Could not find string __version__ in {init_path}")


def unreadable(members: list[tuple[str, int, bool]]) -> list[str]:
    """Name, with its mode, each archive member that others cannot read; a directory also needs search permission."""
    named = []
    for name, mode, is_dir in members:
        needed = 0o005 if is_dir else 0o004
        if mode & needed != needed:
            named.append(f"{name} ({mode & 0o7777:04o})")
    return named


def check_wheel(wheel: Path, expected: str) -> None:
    if not wheel.is_file():
        raise FileNotFoundError(f"Expected built wheel at {wheel}")
    with zipfile.ZipFile(wheel) as archive:
        private = unreadable([(info.filename, info.external_attr >> 16, info.is_dir()) for info in archive.infolist()])
        assert not private, f"Files in {wheel.name} that others cannot read: {', '.join(private)}"
        names = set(archive.namelist())
        for member in (
            "portula/__init__.py",
            "portula/__main__.py",
            "portula/py.typed",
            "portula/cli.py",
            "portula/config.py",
            "portula/coord.py",
            "portula/files.py",
            "portula/hooks.py",
            "portula/quota.py",
            "portula/state.py",
            "portula/store.py",
            "portula/validation.py",
        ):
            assert member in names, f"Missing {member} in wheel"
        assert not any(name.startswith("portula/skills/") for name in names), (
            "Wheel must not duplicate skills/ inside the Python package"
        )
        metadata = archive.read(f"portula-{expected}.dist-info/METADATA").decode("utf-8")
        assert f"Version: {expected}\n" in metadata
        parsed_metadata = Parser().parsestr(metadata)
        assert parsed_metadata["Requires-Python"] == ">=3.11", "Unexpected Requires-Python"
        assert set(parsed_metadata.get_all("Provides-Extra", [])) == {"test", "docs"}, "Missing dependency extras"
        runtime_deps = [
            line
            for line in metadata.splitlines()
            if line.startswith("Requires-Dist:") and "; extra ==" not in line
        ]
        assert runtime_deps == [], f"portula must be stdlib-only at runtime, got: {runtime_deps}"
        # The entry points specification reads entry_points.txt as configparser does, with "=" as the only delimiter.
        entry_points = configparser.ConfigParser(delimiters=("=",), interpolation=None)
        entry_points.optionxform = str
        entry_points.read_string(archive.read(f"portula-{expected}.dist-info/entry_points.txt").decode("utf-8"))
        groups = {group: dict(entry_points[group]) for group in entry_points.sections()}
        assert groups == {"console_scripts": {"portula": "portula.cli:main"}}, f"Unexpected entry points: {groups}"


def check_sdist(sdist: Path, expected: str) -> None:
    if not sdist.is_file():
        raise FileNotFoundError(f"Expected built sdist at {sdist}")
    prefix = f"portula-{expected}"
    with tarfile.open(sdist) as archive:
        private = unreadable([(member.name, member.mode, member.isdir()) for member in archive.getmembers()])
        assert not private, f"Files in {sdist.name} that others cannot read: {', '.join(private)}"
        names = set(archive.getnames())
        for path in sorted(expected_sdist_paths()):
            assert f"{prefix}/{path}" in names, f"Missing {path} in sdist"
        assert not any(name.startswith(f"{prefix}/docs/_build") for name in names), (
            "sdist must exclude docs/_build"
        )
        for skill in SKILLS:
            assert f"{prefix}/skills/{skill}/SKILL.md" in names, f"Missing skill {skill} in sdist"
        for manifest in MANIFESTS:
            member = archive.extractfile(f"{prefix}/{manifest}")
            assert member is not None, f"Missing {manifest} in sdist"
            parsed = json.load(member)
            assert parsed["name"] == "portula"
            assert parsed["version"] == expected
        for marketplace in (".agents/plugins/marketplace.json", ".claude-plugin/marketplace.json"):
            member = archive.extractfile(f"{prefix}/{marketplace}")
            assert member is not None, f"Missing {marketplace} in sdist"
            parsed = json.load(member)
            assert parsed["name"] == "portula"
            assert [p["name"] for p in parsed["plugins"]] == ["portula"]
        for hook_manifest in ("hooks.json", "hooks/hooks.json"):
            assert f"{prefix}/{hook_manifest}" in names, f"Missing {hook_manifest} in sdist"
            member = archive.extractfile(f"{prefix}/{hook_manifest}")
            assert member is not None, f"Missing {hook_manifest} in sdist"
            parsed = json.load(member)
            assert isinstance(parsed, dict) and parsed
        for expected_path in (
            "docs/index.md",
            "docs/contributing.md",
            "skills/coordinator-handoff/references/automatic-handoff.md",
            "scripts/check",
            "scripts/check-plugins.py",
            "scripts/verify-wheel.py",
            "src/portula/hooks.py",
            "tests/test_coord_handoff.py",
            "tests/test_coord_tmux.py",
            "tests/test_hooks.py",
            "tests/test_plugin_package.py",
        ):
            assert f"{prefix}/{expected_path}" in names, f"Missing {expected_path} in sdist"


def test_unpacked_sdist(sdist: Path, expected: str) -> None:
    """Run the entire shipped suite against the archive's own files and source tree."""
    with tempfile.TemporaryDirectory(prefix="portula-sdist-") as directory:
        with tarfile.open(sdist) as archive:
            archive.extractall(directory, filter="data")
        root = Path(directory).resolve() / f"portula-{expected}"
        assert (root / "CLAUDE.md").is_file()
        assert (root / "CLAUDE.md").read_bytes() == (root / "AGENTS.md").read_bytes()
        env = {key: value for key, value in os.environ.items() if key != "PYTHONPATH"}
        env["PYTHONPATH"] = str(root / "src")
        subprocess.run([sys.executable, "-m", "pytest", "-q"], cwd=root, env=env, check=True)


def smoke_test_installed_wheel(wheel: Path, expected: str) -> None:
    with tempfile.TemporaryDirectory(prefix="portula-wheel-") as directory:
        # portula refuses symlinks in every path prefix, and TMPDIR may traverse one (agc's tmpfs, macOS).
        root = Path(directory).resolve()
        venv_dir = root / "venv"
        work_dir = root / "project"
        work_dir.mkdir()

        env = {
            k: v
            for k, v in os.environ.items()
            if not k.startswith("PORTULA_")
            and k not in (
                "PYTHONPATH",
                "CODEX_THREAD_ID",
                "CLAUDE_SESSION_ID",
                "AGY_CONVERSATION_ID",
                "ANTIGRAVITY_CONVERSATION_ID",
                "ANTIGRAVITY_LS_ADDRESS",
                "ANTIGRAVITY_CSRF_TOKEN",
            )
        }

        # The installed CLI must not see the real user's state or configuration.
        home = root / "home"
        home.mkdir()
        env.update(
            HOME=str(home),
            XDG_STATE_HOME=str(home / ".local" / "state"),
            XDG_CONFIG_HOME=str(home / ".config"),
        )
        state_root = home / ".local" / "state" / "portula"

        # Deterministic fake `tmux` / `codex`: `portula coord` requires tmux and checks the host exists.
        fake_bin = root / "fake-bin"
        fake_bin.mkdir()
        tmux_log = root / "tmux_calls.jsonl"
        (fake_bin / "tmux").write_text(
            f"#!{sys.executable}\n"
            "import json, sys\n"
            f"open({str(tmux_log)!r}, 'a').write(json.dumps(sys.argv[1:]) + '\\n')\n"
            "sys.exit(1 if 'has-session' in sys.argv else 0)\n",
            encoding="utf-8",
        )
        (fake_bin / "codex").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        for shim in fake_bin.iterdir():
            shim.chmod(0o755)
        env["PATH"] = f"{fake_bin}{os.pathsep}{env.get('PATH', '')}"

        # Clean venv without --system-site-packages proves 100% stdlib runtime.
        subprocess.run([sys.executable, "-m", "venv", str(venv_dir)], check=True)
        python = venv_dir / "bin" / "python"
        portula = venv_dir / "bin" / "portula"

        subprocess.run(
            [str(python), "-m", "pip", "install", "--quiet", "--no-deps", "--no-index", str(wheel.resolve())],
            cwd=work_dir,
            env=env,
            check=True,
        )
        assert portula.is_file()

        version_out = subprocess.check_output(
            [str(portula), "--version"], cwd=work_dir, env=env, text=True
        ).strip()
        assert version_out == f"portula {expected}", f"Unexpected version output: {version_out!r}"

        module_version = subprocess.check_output(
            [str(python), "-m", "portula", "--version"], cwd=work_dir, env=env, text=True
        ).strip()
        assert module_version == f"portula {expected}"

        status_out = json.loads(
            subprocess.check_output(
                [str(portula), "status", "--json"], cwd=work_dir, env=env, text=True
            )
        )
        assert status_out["format"] == "portula-status-v1"
        assert Path(status_out["capture_root"]) == work_dir.resolve()
        assert Path(status_out["state_root"]) == state_root
        assert status_out["coordinator_batons"] == []
        assert not state_root.exists(), "status must not create state"

        coord_out = json.loads(
            subprocess.check_output(
                [
                    str(portula),
                    "coord",
                    "--workstream",
                    "smoke",
                    "--host",
                    "codex",
                    "--no-attach",
                    "--now",
                    "2026-12-15T08:02:00Z",
                    "--json",
                ],
                cwd=work_dir,
                env=env,
                text=True,
            )
        )
        assert coord_out["format"] == "portula-coord-v1"
        assert coord_out["attached"] is False
        assert coord_out["baton"]["host"] == "codex"
        assert coord_out["baton"]["generation"] == 1
        assert coord_out["baton"]["launch_mode"] == "tmux"
        assert coord_out["tmux"]["session"] == "portula-smoke"
        new_session = [
            call
            for call in map(json.loads, tmux_log.read_text(encoding="utf-8").splitlines())
            if "new-session" in call
        ]
        assert len(new_session) == 1
        assert new_session[0][new_session[0].index("--") + 2 :][:4] == ["-P", "-m", "portula", "_coord-run"]

        attach_out = json.loads(
            subprocess.check_output(
                [str(portula), "attach", "--workstream", "smoke", "--print-command", "--json"],
                cwd=work_dir,
                env=env,
                text=True,
            )
        )
        assert attach_out["format"] == "portula-attach-v1"
        assert attach_out["host_argv"] == ["codex"]
        assert attach_out["argv"][3:] == ["attach-session", "-t", "=portula-smoke"]

        handoff_out = json.loads(
            subprocess.check_output(
                [
                    str(portula),
                    "handoff",
                    "--workstream",
                    "smoke",
                    "--to",
                    "agy",
                    "--prompt",
                    "Continue coordinating #58.",
                    "--now",
                    "2026-12-15T08:05:00Z",
                    "--json",
                ],
                cwd=work_dir,
                env=env,
                text=True,
            )
        )
        assert handoff_out["format"] == "portula-handoff-v1"
        assert handoff_out["handed_off"] is True
        assert handoff_out["baton"]["host"] == "agy"
        assert handoff_out["baton"]["generation"] == 2

        status_with_baton = json.loads(
            subprocess.check_output(
                [str(portula), "status", "--json"], cwd=work_dir, env=env, text=True
            )
        )
        assert len(status_with_baton["coordinator_batons"]) == 1
        assert status_with_baton["coordinator_batons"][0]["host"] == "agy"

        rel_out = json.loads(
            subprocess.check_output(
                [
                    str(portula),
                    "handoff",
                    "--workstream",
                    "smoke",
                    "--release",
                    "--now",
                    "2026-12-15T08:06:00Z",
                    "--json",
                ],
                cwd=work_dir,
                env=env,
                text=True,
            )
        )
        assert rel_out["format"] == "portula-handoff-release-v1"
        assert rel_out["released"] is True
        assert rel_out["baton"]["status"] == "released"

        # Hook smoke checks in the clean stdlib-only wheel venv.
        hook_start = subprocess.run(
            [str(portula), "hook", "session-start", "--host", "claude"],
            input=json.dumps({"session_id": "wheel-hook-worker", "cwd": str(work_dir)}),
            cwd=work_dir,
            env={**env, "PORTULA_ROLE": "leaf-worker"},
            capture_output=True,
            text=True,
            check=False,
        )
        assert hook_start.returncode == 0, hook_start.stdout + hook_start.stderr
        assert json.loads(hook_start.stdout)["hookSpecificOutput"] == {
            "hookEventName": "SessionStart",
            "additionalContext": "portula: role=leaf-worker",
        }

        hook_inv = subprocess.run(
            [str(portula), "hook", "pre-invocation", "--host", "agy"],
            input=json.dumps({"conversationId": "wheel-agy", "invocationNum": 0, "cwd": str(work_dir)}),
            cwd=work_dir,
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert hook_inv.returncode == 0, hook_inv.stdout + hook_inv.stderr
        assert json.loads(hook_inv.stdout) == {}, "unknown agy sessions get no context"


def main() -> None:
    check_project_metadata()
    expected = read_checkout_version()
    for manifest in MANIFESTS:
        data = json.loads((ROOT / manifest).read_text(encoding="utf-8"))
        assert data["version"] == expected, (
            f"{manifest} version {data['version']!r} != __version__ {expected!r}"
        )

    wheel = ROOT / "dist" / f"portula-{expected}-py3-none-any.whl"
    sdist = ROOT / "dist" / f"portula-{expected}.tar.gz"
    check_wheel(wheel, expected)
    check_sdist(sdist, expected)
    test_unpacked_sdist(sdist, expected)
    smoke_test_installed_wheel(wheel, expected)
    print(f"Verified portula {expected} wheel, sdist, and isolated stdlib-only CLI smoke checks")


if __name__ == "__main__":
    main()
