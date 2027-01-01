"""Real process trees like the one in a coordinator pane: the portula loop, a host, and its children.

The hook tells a coordinator from its children by their processes, so tests must start some. The
loop and the hosts here are stand-ins with the real ones' command lines.
"""

from collections.abc import Mapping, Sequence
import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

from portula import process

SRC = Path(__file__).resolve().parents[1] / "src"
HOSTS = ("claude", "codex", "agy")


def write_windows_executable(path: Path) -> Path:
    """Wrap a test Python script in the native console shim used for wheel entry points."""
    from distlib.scripts import ScriptMaker

    launcher = path.with_suffix(".py")
    launcher.write_text(
        f"#!python\nimport runpy\nrunpy.run_path({str(path)!r}, run_name='__main__')\n",
        encoding="utf-8",
    )
    maker = ScriptMaker(str(path.parent), str(path.parent))
    maker.force = True  # source and target share a directory
    maker.clobber = True
    try:
        (executable,) = maker.make(launcher.name)
    finally:
        launcher.unlink()
    return Path(executable)

# A host runs the steps it reads from stdin, at once if told so, and prints their results.
_HOST = f"""#!{sys.executable}
import json, subprocess, sys
plan = json.load(sys.stdin)
def start(step):
    proc = subprocess.Popen(
        step["argv"], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    )
    proc.stdin.write(step["stdin"])
    proc.stdin.close()
    return proc
def finish(proc):
    out, err = proc.stdout.read(), proc.stderr.read()
    return [proc.wait(), out, err]
if plan["at_once"]:
    results = [finish(p) for p in [start(s) for s in plan["steps"]]]
else:
    results = [finish(start(s)) for s in plan["steps"]]
print(json.dumps(results))
"""
# The launched host is a native program, whose command line starts with its own path.
_LOOP = """
import subprocess, sys
host, *launcher = sys.argv[sys.argv.index("--") + 1:]
if launcher:
    proc = subprocess.run([*launcher, host])
elif sys.platform == "win32":
    proc = subprocess.run([host])
else:
    proc = subprocess.run([host, host], executable=sys.executable)
sys.exit(proc.returncode)
"""


class Pane:
    """Runs portula commands inside a coordinator's host, or inside agents that it started."""

    def __init__(self, folder: Path) -> None:
        self.bin = folder / "_pane_bin"
        self.bin.mkdir(exist_ok=True)
        for host in HOSTS:
            file = self.bin / host
            file.write_text(_HOST, encoding="utf-8")
            if sys.platform == "win32":
                write_windows_executable(file)
            else:
                file.chmod(0o755)

    @staticmethod
    def portula(*argv: str, stdin: object = "") -> dict[str, object]:
        """Return the step that runs one portula command, as a host runs a hook: through a shell."""
        text = stdin if isinstance(stdin, str) else json.dumps(stdin)
        if sys.platform == "win32":
            command = [sys.executable, "-I", "-m", "portula", *argv]
        else:
            command = [sys.executable, "-m", "portula", *argv]
            command = ["sh", "-c", '"$@"; exit $?', "sh", *command]
        return {"argv": command, "stdin": text}

    def agent(
        self, host: str, *steps: Mapping[str, object], wrapper: Sequence[str] = ()
    ) -> dict[str, object]:
        """Return the step that starts another agent, which runs *steps*."""
        if sys.platform == "win32" and wrapper and wrapper[0] == "sh":
            pytest.skip("requires a POSIX shell wrapper or exec")
        executable = self.bin / (host + ".exe" if sys.platform == "win32" else host)
        return {
            "argv": [*wrapper, str(executable)],
            "stdin": json.dumps({"steps": steps, "at_once": False}),
        }

    def run(
        self,
        env: Mapping[str, str],
        *steps: Mapping[str, object],
        cwd: Path,
        at_once: bool = False,
        launcher: Sequence[str] = (),
    ) -> list[tuple[int, str, str]]:
        """Run *steps* in the host that the loop launched with *env*; return what each one gave."""
        loop = [sys.executable, "-P", "-c", _LOOP, "_coord-run", "--name", env["PORTULA_BATON_NAME"]]
        host = env["PORTULA_HOST"]
        executable = self.bin / (host + ".exe" if sys.platform == "win32" else host)
        child_env = dict(os.environ)
        if sys.platform != "win32":
            child_env["PYTHONPATH"] = str(SRC)
        else:
            child_env.pop("PYTHONPATH", None)
        child_env.update(PWD=str(cwd))
        child_env.update(env)
        proc = subprocess.run(
            [*loop, "--", str(executable), *launcher],
            input=json.dumps({"steps": steps, "at_once": at_once}),
            cwd=cwd,
            env=child_env,
            capture_output=True, text=True, timeout=60, check=False,
        )
        assert proc.returncode == 0, proc.stderr
        return [(code, out, err) for code, out, err in json.loads(proc.stdout)]


def in_child_pid_namespace() -> bool:
    """Whether tests run inside a child PID namespace where host PIDs above PID 1 are hidden."""
    try:
        return os.readlink("/proc/self/ns/pid") != process._INITIAL_PID_NAMESPACE
    except OSError:
        return True
