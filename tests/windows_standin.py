"""Payload for native Windows test launchers, with no host services or credentials."""

import json
import os
from pathlib import Path
import subprocess
import sys
import time


def record(folder: Path, name: str, payload: object) -> None:
    pending = folder / (name + ".tmp")
    pending.write_text(json.dumps(payload), encoding="utf-8")
    pending.replace(folder / name)


def main() -> None:
    name = Path(sys.argv[0]).stem.lower()
    args = sys.argv[1:]
    folder = Path(os.environ["WINDOWS_TEST_OUTPUT"])
    if name == "git":
        record(folder, "unexpected-git", True)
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
    child = subprocess.Popen([sys.executable, "-c", source])
    origin = subprocess.check_output(
        [sys.executable, "-I", "-c",
         "from portula.process import launch_origin; print(launch_origin('win-ci'))"],
        text=True, timeout=10,
    ).strip()
    record(folder, name, {
        "exe_pid": os.getppid(), "child_pid": child.pid, "argv": args, "origin": origin,
        "marker": os.environ.get("WINDOWS_TEST_MARKER"), "console": sys.stdin.isatty(),
    })
    print(f"Ready: {name}", flush=True)
    try:
        time.sleep(90)
    finally:
        child.kill()
        child.wait()


if __name__ == "__main__":
    main()
