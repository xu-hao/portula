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

from portula import process

SRC = Path(__file__).resolve().parents[1] / "src"
HOSTS = ("claude", "codex", "agy")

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
proc = subprocess.run([*launcher, host] if launcher else [host, host], executable=None if launcher else sys.executable)
sys.exit(proc.returncode)
"""


class Pane:
    """Runs portula commands inside a coordinator's host, or inside agents that it started."""

    def __init__(self, folder: Path) -> None:
        self.bin = folder / "_pane_bin"
        self.bin.mkdir(exist_ok=True)
        for host in HOSTS:
            (self.bin / host).write_text(_HOST, encoding="utf-8")
            (self.bin / host).chmod(0o755)

    @staticmethod
    def portula(*argv: str, stdin: object = "") -> dict[str, object]:
        """Return the step that runs one portula command, as a host runs a hook: through a shell."""
        text = stdin if isinstance(stdin, str) else json.dumps(stdin)
        return {"argv": ["sh", "-c", '"$@"; exit $?', "sh", sys.executable, "-m", "portula", *argv], "stdin": text}

    def agent(
        self, host: str, *steps: Mapping[str, object], wrapper: Sequence[str] = ()
    ) -> dict[str, object]:
        """Return the step that starts another agent, which runs *steps*."""
        return {
            "argv": [*wrapper, str(self.bin / host)],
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
        loop = [sys.executable, "-P", "-c", _LOOP, "_coord-run", "--workstream", env["PORTULA_BATON_WORKSTREAM"]]
        proc = subprocess.run(
            [*loop, "--", str(self.bin / env["PORTULA_HOST"]), *launcher],
            input=json.dumps({"steps": steps, "at_once": at_once}),
            cwd=cwd,
            env={**os.environ, "PYTHONPATH": str(SRC), "PWD": str(cwd), **env},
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
