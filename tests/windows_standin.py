"""Payload for native Windows test launchers, with no host services or credentials."""

from contextlib import ExitStack
import json
import os
from pathlib import Path
import subprocess
import sys
import time

from portula import process


def record(folder: Path, name: str, payload: object) -> None:
    pending = folder / (name + ".tmp")
    pending.write_text(json.dumps(payload), encoding="utf-8")
    pending.replace(folder / name)


def stop_child(child: subprocess.Popen) -> None:
    if child.poll() is None:
        child.kill()
    child.wait(timeout=10)


def main() -> None:
    name = Path(sys.argv[0]).stem.lower()
    args = sys.argv[1:]
    folder = Path(os.environ["WINDOWS_TEST_OUTPUT"])
    if name in ("git", "win-ci-tool"):
        record(folder, f"unexpected-{name}", True)
        sys.exit(23)
    if name == "agr":
        assert args == ["usage", "show", "--json"], args
        record(folder, "agr-used", True)
        print(json.dumps({
            "format": "agroute-usage-snapshot-v1",
            "evaluated_at": "2026-12-30T00:00:00Z",
            "agents": {},
            "warnings": [],
        }))
        return
    if name == "howhard":
        sys.exit("howhard is a presence check")
    if args == ["--help"]:
        print("--no-daemon  Run without the background server")
        return

    source = "import time; time.sleep(90)"
    with ExitStack() as lifetime:
        child = subprocess.Popen([sys.executable, "-c", source])
        lifetime.callback(stop_child, child)
        with ExitStack() as startup:
            detached = None
            if os.environ.get("WINDOWS_TEST_DETACHED") == "1":
                detached = subprocess.Popen(
                    [sys.executable, "-c", source], stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                    creationflags=(subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
                                   | subprocess.CREATE_BREAKAWAY_FROM_JOB),
                )
                startup.callback(stop_child, detached)
            origin = subprocess.check_output(
                [sys.executable, "-I", "-c",
                 "from portula.process import launch_origin; print(launch_origin('win-ci'))"],
                text=True, timeout=10,
            ).strip()
            ancestor = next(
                pid for pid in process.ancestor_pids()
                if Path(process.win32_process_executable(pid) or "").stem.lower() == name
            )
            record(folder, name, {
                "exe_pid": ancestor, "child_pid": child.pid, "argv": args, "origin": origin,
                "marker": os.environ.get("WINDOWS_TEST_MARKER"), "console": sys.stdin.isatty(),
                "detached_pid": detached.pid if detached is not None else None,
            })
            # The native test owns the detached child once it can read the child's PID.
            startup.pop_all()
        print(f"Ready: {name}", flush=True)
        deadline = time.monotonic() + 90
        while time.monotonic() < deadline and not (folder / "exit-host").exists():
            time.sleep(0.1)


if __name__ == "__main__":
    main()
