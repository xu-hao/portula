"""Verify built wheel and sdist artifacts in an isolated venv that holds the standard library only."""

import ast
import configparser
from email.parser import Parser
import json
import os
from pathlib import Path
import shlex
import stat
import subprocess
import sys
import tarfile
import tempfile
import tomllib
from typing import Mapping, NamedTuple
import zipfile

ROOT = Path(__file__).resolve().parents[1]
SKILLS = ("coordinator-handoff", "portfolio-coordinator")
MANIFESTS = ("plugin.json", ".claude-plugin/plugin.json", ".antigravity-plugin/plugin.json")
PACKAGE_SOURCE = "src/portula"
SDIST_INCLUDE_DIRS = ("skills", "hooks", "docs", "scripts", "tests", ".agents", ".claude-plugin", ".antigravity-plugin")
PACKAGE_FILES = (
    "CLAUDE.md", "AGENTS.md", "README.md", "CHANGELOG.md", "LICENSE",
    "pyproject.toml", ".howhard-description", ".readthedocs.yaml", "plugin.json",
    "hooks.json", "agcoord.toml", "gardenia.toml",
)


def check_project_metadata(root: Path = ROOT) -> None:
    data = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))
    assert data["build-system"] == {"requires": ["flit_core>=3.12,<4"], "build-backend": "flit_core.buildapi"}
    assert data["project"]["requires-python"] == ">=3.11"
    assert data["project"]["dependencies"] == ["textual>=8.2,<9"]
    assert set(data["project"]["optional-dependencies"]) == {"test", "docs"}


class Entry(NamedTuple):
    mode: int
    kind: str
    target: str = ""

    def describe(self) -> str:
        target = f" to {self.target!r}" if self.kind == "symlink" else ""
        return f"{self.mode:04o} {self.kind}{target}"


REGULAR = Entry(0o644, "regular file")
EXECUTABLE = Entry(0o755, "regular file")
DIRECTORY = Entry(0o755, "directory")


def indexed_files() -> dict[str, Entry]:
    """Read modes and symlink blobs from the index, independently of working-tree permissions."""
    records = subprocess.check_output(["git", "ls-files", "--stage", "-z"], cwd=ROOT)
    files = {}
    for record in records.split(b"\0")[:-1]:
        metadata, path = record.split(b"\t", 1)
        mode, oid, stage = metadata.split()
        assert stage == b"0", f"Unmerged index entry: {os.fsdecode(path)}"
        if mode == b"120000":
            target = subprocess.check_output(["git", "cat-file", "blob", oid], cwd=ROOT)
            entry = Entry(0o755, "symlink", os.fsdecode(target))
        else:
            entry = {b"100644": REGULAR, b"100755": EXECUTABLE}[mode]
        files[os.fsdecode(path)] = entry
    return files


def has_git_metadata() -> bool:
    # Linked worktrees use a .git file. Invalid metadata must still fail the Git checks.
    return os.path.lexists(ROOT / ".git")


def check_package_source_path() -> None:
    """Reject linked components before reading package files in an exported tree."""
    path = ROOT
    for component in Path(PACKAGE_SOURCE).parts:
        path /= component
        if path.is_symlink():
            raise ValueError(f"Symlinked package source component: {path.relative_to(ROOT).as_posix()}")


def source_files() -> dict[str, Entry]:
    """Inventory the package's source files when the checkout has no Git metadata."""
    def raise_walk_error(error: OSError) -> None:
        raise error

    check_package_source_path()
    paths = [ROOT / name for name in PACKAGE_FILES if os.path.lexists(ROOT / name)]
    for directory in (PACKAGE_SOURCE, *SDIST_INCLUDE_DIRS):
        source_dir = ROOT / directory
        try:
            mode = source_dir.lstat().st_mode
        except FileNotFoundError:
            continue
        if stat.S_ISLNK(mode):
            paths.append(source_dir)
            continue
        for folder, dirs, files in os.walk(source_dir, followlinks=False, onerror=raise_walk_error):
            parent = Path(folder)
            dirs[:] = [name for name in dirs if name not in {"__pycache__", ".pytest_cache"}
                       and parent / name != ROOT / "docs" / "_build"]
            # walk lists links to directories in dirs even when it does not follow them.
            paths.extend(parent / name for name in dirs if (parent / name).is_symlink())
            paths.extend(parent / name for name in files if not name.endswith((".pyc", ".pyo")))

    entries = {}
    for path in paths:
        mode = path.lstat().st_mode
        if stat.S_ISLNK(mode):
            entry = Entry(0o755, "symlink", os.readlink(path))
        elif stat.S_ISREG(mode):
            entry = EXECUTABLE if mode & stat.S_IXUSR else REGULAR
        else:
            raise ValueError(f"Unsupported source file type: {path}")
        entries[path.relative_to(ROOT).as_posix()] = entry
    return entries


def expected_files() -> dict[str, Entry]:
    return indexed_files() if has_git_metadata() else source_files()


def links_are_plain_files() -> bool:
    """Whether Git writes a symlink here as a file naming its target, as Git for Windows usually does."""
    configured = subprocess.run(
        ["git", "config", "--type=bool", "core.symlinks"], cwd=ROOT, capture_output=True, text=True, check=False
    )
    return configured.stdout.strip() == "false"


def archived_files(
    files: dict[str, Entry], *, plain_links: bool, platform: str = sys.platform
) -> dict[str, Entry]:
    """Return *files* as an archive built from this checkout on *platform* can record them.

    Windows files have no executable bit, so an archive built there has none either.
    """
    archived = {}
    for path, entry in files.items():
        if entry.kind == "symlink":
            if plain_links:
                entry = REGULAR
            elif platform == "win32":
                entry = Entry(REGULAR.mode, entry.kind, entry.target)
        elif entry == EXECUTABLE and platform == "win32":
            entry = REGULAR
        archived[path] = entry
    return archived


def include_directories(files: dict[str, Entry]) -> None:
    for name in list(files):
        for parent in Path(name).parents:
            if parent != Path("."):
                files.setdefault(parent.as_posix(), DIRECTORY)


def check_members(archive: Path, members: list[tuple[str, Entry]], expected: dict[str, Entry]) -> None:
    errors = []
    for name, stored in members:
        wanted = expected.get(name)
        if stored != wanted:
            description = wanted.describe() if wanted else "absent (untracked)"
            errors.append(f"{name} ({stored.describe()}, expected {description})")
    assert not errors, f"Invalid members in {archive.name}: {', '.join(errors)}"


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


def check_wheel(wheel: Path, expected: str) -> None:
    if not wheel.is_file():
        raise FileNotFoundError(f"Expected built wheel at {wheel}")
    with zipfile.ZipFile(wheel) as archive:
        dist_info = f"portula-{expected}.dist-info"
        wanted = {path.removeprefix("src/"): entry for path, entry in expected_files().items()
                  if path.startswith(PACKAGE_SOURCE + "/")}
        package_files = sorted(wanted)
        members = []
        for info in archive.infolist():
            name = info.filename.removesuffix("/")
            mode = info.external_attr >> 16
            file_type = stat.S_IFMT(mode)
            target = ""
            if info.is_dir() and file_type in (0, stat.S_IFDIR):
                kind = "directory"
            elif not info.is_dir() and file_type in (0, stat.S_IFREG):
                kind = "regular file"
            elif not info.is_dir() and file_type == stat.S_IFLNK:
                kind = "symlink"
                target = os.fsdecode(archive.read(info))
            else:
                kind = "unsupported ZIP member type"
            if name.startswith(dist_info + "/") and not {"", ".", ".."}.intersection(name.split("/")):
                wanted[name] = DIRECTORY if info.is_dir() else REGULAR
            members.append((name, Entry(stat.S_IMODE(mode), kind, target)))
        include_directories(wanted)
        check_members(wheel, members, wanted)
        names = set(archive.namelist())
        for member in package_files:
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
        assert runtime_deps == ["Requires-Dist: textual>=8.2,<9"], (
            f"portula's only runtime dependency is Textual, for `portula tui`; got: {runtime_deps}"
        )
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
        files = expected_files()
        plain_links = has_git_metadata() and links_are_plain_files()
        archived = archived_files(files, plain_links=plain_links)
        wanted = {f"{prefix}/{path}": entry for path, entry in archived.items()}
        wanted[f"{prefix}/PKG-INFO"] = REGULAR
        include_directories(wanted)
        members = []
        for member in archive:
            if member.issym():
                entry = Entry(member.mode, "symlink", member.linkname)
            elif member.isdir():
                entry = Entry(member.mode, "directory")
            elif member.isreg():
                entry = Entry(member.mode, "regular file")
            else:
                entry = Entry(member.mode, "unsupported tar member type")
            members.append((member.name, entry))
        check_members(sdist, members, wanted)
        names = set(archive.getnames())
        required = set(PACKAGE_FILES) | {
            path for path in files if path.split("/", 1)[0] in ("src", *SDIST_INCLUDE_DIRS)
        }
        for path in sorted(required):
            assert f"{prefix}/{path}" in names, f"Missing {path} in sdist"
        if plain_links:
            for path, entry in files.items():
                if entry.kind == "symlink":
                    content = archive.extractfile(f"{prefix}/{path}").read()
                    assert content == os.fsencode(entry.target), (
                        f"{path} in sdist must name its link target {entry.target!r}, got {content[:80]!r}"
                    )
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
            "skills/portfolio-coordinator/SKILL.md",
            "skills/portfolio-coordinator/references/project-charter-and-relay.md",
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
        # pytest validates every --basetemp as it parses, even one overridden later.
        # Preserve other inherited options while removing the outer run's base.
        options = iter(shlex.split(env.get("PYTEST_ADDOPTS", "")))
        inherited = []
        for option in options:
            if option == "--basetemp":
                next(options, None)
            elif not option.startswith("--basetemp="):
                inherited.append(option)
        env["PYTEST_ADDOPTS"] = shlex.join(inherited)
        subprocess.run(
            [sys.executable, "-m", "pytest", "-q", f"--basetemp={Path(directory).resolve() / 'pytest-tmp'}"],
            cwd=root, env=env, check=True,
        )


def venv_commands(venv_dir: Path, *, platform: str = sys.platform) -> tuple[Path, Path]:
    """Return the interpreter and the ``portula`` command of a virtual environment."""
    if platform == "win32":
        return venv_dir / "Scripts" / "python.exe", venv_dir / "Scripts" / "portula.exe"
    return venv_dir / "bin" / "python", venv_dir / "bin" / "portula"


def isolated_environment(
    base: Mapping[str, str], home: Path, *, platform: str = sys.platform
) -> tuple[dict[str, str], Path]:
    """Return *base* without the caller's session, user folders, or state, and portula's state root."""
    env = {
        k: v
        for k, v in base.items()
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
    local = home / "AppData" / "Local"
    env.update(
        HOME=str(home),
        USERPROFILE=str(home),
        XDG_STATE_HOME=str(home / ".local" / "state"),
        XDG_CONFIG_HOME=str(home / ".config"),
        LOCALAPPDATA=str(local),
        APPDATA=str(home / "AppData" / "Roaming"),
    )
    return env, (local if platform == "win32" else home / ".local" / "state") / "portula"


def check_zellij_refusal(result: "subprocess.CompletedProcess[str]", state_root: Path) -> None:
    """Check that ``portula coord`` refused an unusable ``zellij.exe`` before creating any state."""
    output = result.stdout + result.stderr
    assert result.returncode == 1, output
    assert "zellij.exe >= 0.44.0 is required" in output, output
    assert "Traceback" not in output, output
    assert not state_root.exists(), "a refused coord must not create state"


def smoke_test_tui_and_hooks(portula: Path, work_dir: Path, env: dict[str, str]) -> None:
    # Without Textual, `portula tui` says what is missing and names the scriptable view.
    tui_out = subprocess.run(
        [str(portula), "tui"], cwd=work_dir, env=env, capture_output=True, text=True, check=False
    )
    tui_text = tui_out.stdout + tui_out.stderr
    assert tui_out.returncode == 2, tui_text
    assert "the org TUI needs Textual" in tui_text and "portula org" in tui_text, tui_text
    assert "Traceback" not in tui_text, tui_text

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


def smoke_test_installed_wheel(wheel: Path, expected: str) -> None:
    with tempfile.TemporaryDirectory(prefix="portula-wheel-") as directory:
        # portula refuses symlinks in every path prefix, and TMPDIR may traverse one (agc's tmpfs, macOS).
        root = Path(directory).resolve()
        venv_dir = root / "venv"
        work_dir = root / "project"
        work_dir.mkdir()

        # The installed CLI must not see the real user's state or configuration.
        home = root / "home"
        home.mkdir()
        env, state_root = isolated_environment(os.environ, home)

        # Keep coord smoke tests independent of installed hosts and routing companions.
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
        for command in ("codex", "agr", "howhard"):
            (fake_bin / command).write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        for shim in fake_bin.iterdir():
            shim.chmod(0o755)
        env["PATH"] = f"{fake_bin}{os.pathsep}{env.get('PATH', '')}"

        # A clean venv without --system-site-packages, and the wheel installed with --no-deps: every
        # command below but `portula tui` then proves that it imports the standard library only.
        subprocess.run([sys.executable, "-m", "venv", str(venv_dir)], check=True)
        python, portula = venv_commands(venv_dir)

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
        assert status_out["org_nodes"] == []
        assert not state_root.exists(), "status must not create state"

        org_empty = json.loads(
            subprocess.check_output(
                [str(portula), "org", "--json"], cwd=work_dir, env=env, text=True
            )
        )
        assert org_empty["format"] == "portula-org-v1"
        assert org_empty["nodes"] == []
        assert not state_root.exists(), "org must not create state"

        if sys.platform == "win32":
            # The tmux stub below is a POSIX script. A stub cannot stand in for zellij.exe, which must be
            # a native program, so what is checked here is that coord refuses a broken one.
            for command in ("agr", "howhard"):
                (fake_bin / f"{command}.cmd").write_text("@exit /b 0\n", encoding="utf-8")
            (fake_bin / "zellij.exe").write_text("not a program", encoding="utf-8")
            refused = subprocess.run(
                [str(portula), "coord", "--name", "smoke", "--host", "codex", "--no-attach", "--json"],
                cwd=work_dir, env=env, capture_output=True, text=True, check=False,
            )
            check_zellij_refusal(refused, state_root)
            smoke_test_tui_and_hooks(portula, work_dir, env)
            return

        coord_out = json.loads(
            subprocess.check_output(
                [
                    str(portula),
                    "coord",
                    "--name",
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
                [str(portula), "attach", "--name", "smoke", "--print-command", "--json"],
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
                    "--name",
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

        child_coord = json.loads(
            subprocess.check_output(
                [
                    str(portula),
                    "coord",
                    "--name",
                    "smoke-child",
                    "--parent",
                    "smoke",
                    "--host",
                    "codex",
                    "--no-attach",
                    "--now",
                    "2026-12-15T08:05:10Z",
                    "--json",
                ],
                cwd=work_dir,
                env=env,
                text=True,
            )
        )
        assert child_coord["baton"]["parent_name"] == "smoke"
        assert child_coord["baton"]["role"] == "project-coordinator"

        reg_out = json.loads(
            subprocess.check_output(
                [
                    str(portula),
                    "org",
                    "register",
                    "--role",
                    "leaf-worker",
                    "--id",
                    "worker:smoke-1",
                    "--parent",
                    "baton:smoke-child",
                    "--host",
                    "codex",
                    "--label",
                    "Issue #20 smoke",
                    "--now",
                    "2026-12-15T08:05:20Z",
                    "--json",
                ],
                cwd=work_dir,
                env=env,
                text=True,
            )
        )
        assert reg_out["format"] == "portula-org-node-v1"
        assert reg_out["node"]["baton"] == "smoke-child"

        mobile_out = subprocess.check_output(
            [
                str(portula),
                "org",
                "--format",
                "mobile",
                "--width",
                "36",
                "--now",
                "2026-12-15T08:05:30Z",
            ],
            cwd=work_dir,
            env=env,
            text=True,
        )
        assert "baton:smoke" in mobile_out and "baton:smoke-child" in mobile_out
        assert all(len(line) <= 36 for line in mobile_out.splitlines())

        single_done = json.loads(
            subprocess.check_output(
                [
                    str(portula),
                    "org",
                    "done",
                    "worker:smoke-1",
                    "--now",
                    "2026-12-15T08:05:40Z",
                    "--json",
                ],
                cwd=work_dir,
                env=env,
                text=True,
            )
        )
        assert single_done["recursive"] is False
        assert single_done["updated_node_ids"] == ["worker:smoke-1"]

        for role, nid, parent in (
            ("project-coordinator", "project:smoke", "baton:smoke"),
            ("epic-coordinator", "epic:smoke", "project:smoke"),
            ("leaf-worker", "worker:smoke-2", "epic:smoke"),
        ):
            subprocess.check_output(
                [
                    str(portula),
                    "org",
                    "register",
                    "--role",
                    role,
                    "--id",
                    nid,
                    "--parent",
                    parent,
                    "--host",
                    "codex",
                    "--now",
                    "2026-12-15T08:05:42Z",
                    "--json",
                ],
                cwd=work_dir,
                env=env,
                text=True,
            )
        rec_done = json.loads(
            subprocess.check_output(
                [
                    str(portula),
                    "org",
                    "done",
                    "project:smoke",
                    "--recursive",
                    "--label",
                    "smoke subtree closed",
                    "--now",
                    "2026-12-15T08:05:45Z",
                    "--json",
                ],
                cwd=work_dir,
                env=env,
                text=True,
            )
        )
        assert rec_done["recursive"] is True
        assert rec_done["updated_node_ids"] == ["project:smoke", "epic:smoke", "worker:smoke-2"]
        assert rec_done["node"]["label"] == "smoke subtree closed"
        subprocess.check_output(
            [
                str(portula),
                "handoff",
                "--name",
                "smoke-child",
                "--release",
                "--now",
                "2026-12-15T08:05:50Z",
                "--json",
            ],
            cwd=work_dir,
            env=env,
            text=True,
        )

        rel_out = json.loads(
            subprocess.check_output(
                [
                    str(portula),
                    "handoff",
                    "--name",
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

        # Without --name, every folder means the one global `portfolio` baton.
        for folder in (work_dir, root):
            default_out = json.loads(
                subprocess.check_output(
                    [str(portula), "coord", "--host", "codex", "--no-attach", "--json"],
                    cwd=folder,
                    env=env,
                    text=True,
                )
            )
            assert default_out["baton"]["name"] == "portfolio"
            assert default_out["baton"]["role"] == "portfolio-coordinator"
            assert default_out["baton"]["generation"] == 1
            assert default_out["action"] == ("created" if folder == work_dir else "reattach")

        smoke_test_tui_and_hooks(portula, work_dir, env)


def main() -> None:
    if not has_git_metadata():
        check_package_source_path()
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
    if sys.platform == "win32":
        print("Skipped the unpacked sdist's test suite and the coordinator smoke checks: they need POSIX and tmux")
    else:
        test_unpacked_sdist(sdist, expected)
    smoke_test_installed_wheel(wheel, expected)
    print(f"Verified portula {expected} wheel, sdist, and isolated stdlib-only CLI smoke checks")


if __name__ == "__main__":
    main()
