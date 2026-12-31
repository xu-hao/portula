"""Exercise interpreter selection at the gate's command boundary."""

import os
from pathlib import Path
import shutil
import subprocess
import sys

import pytest

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="runs the bash gate against POSIX shell stubs")


@pytest.mark.parametrize("has_python", [False, True])
def test_check_selects_an_available_interpreter(tmp_path: Path, has_python: bool) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "dirname").symlink_to(shutil.which("dirname"))
    for name in ("python3", "python") if has_python else ("python3",):
        command = bin_dir / name
        command.write_text(f"#!/bin/sh\nprintf '%s\\n' '{name}' \"$@\"\nexit 23\n", encoding="utf-8")
        command.chmod(0o755)
    root = Path(__file__).resolve().parents[1]
    result = subprocess.run(
        ["/bin/bash", str(root / "scripts/check")], env={**os.environ, "PATH": str(bin_dir)},
        capture_output=True, text=True, check=False,
    )
    assert result.returncode == 23, result.stderr
    assert result.stdout.splitlines() == ["python" if has_python else "python3", "-m", "pytest", "-q"]


@pytest.mark.parametrize("missing", ["claude", "agy"])
def test_check_requires_host_validators_when_requested(tmp_path: Path, missing: str) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "dirname").symlink_to(shutil.which("dirname"))
    python = bin_dir / "python3"
    python.write_text(
        f'#!/bin/sh\nif [ "$1" = scripts/check-plugins.py ]; then exec "{sys.executable}" "$@"; fi\nexit 0\n',
        encoding="utf-8",
    )
    python.chmod(0o755)
    if missing == "agy":
        claude = bin_dir / "claude"
        claude.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        claude.chmod(0o755)
    root = Path(__file__).resolve().parents[1]
    result = subprocess.run(
        ["/bin/bash", str(root / "scripts/check"), "--require-host-validators"],
        env={**os.environ, "PATH": str(bin_dir)}, capture_output=True, text=True, check=False,
    )
    assert result.returncode != 0
    named = "claude, agy" if missing == "claude" else "agy"
    assert f"Missing required host plugin validators on PATH: {named}\n" in result.stderr
