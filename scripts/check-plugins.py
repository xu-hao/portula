"""Read-only native validation of the checkout and an exact disposable payload."""

import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile


ROOT = Path(__file__).resolve().parents[1]
SKILL_COUNT = 2
HOOK_COUNT = 1


def native_command(name, *, platform=sys.platform, path=None):
    """Return how to run the validator *name*.

    Windows starts only a native ``.exe`` without ``cmd.exe``, which would interpret the
    characters of the checkout's path, so a ``.cmd`` shim does not count there.
    """
    if platform != "win32":
        return name
    found = shutil.which(f"{name}.exe", path=path)
    if found is None:
        raise FileNotFoundError(f"{name}.exe was not found on PATH; a {name}.cmd shim is not enough")
    return found


def run(name, *arguments):
    print("$ " + " ".join(map(str, (name, *arguments))), flush=True)
    result = subprocess.run(
        (native_command(name), *arguments), cwd=ROOT, capture_output=True, timeout=60,
        text=True, encoding="utf-8", errors="replace",
    )
    print(result.stdout, flush=True)
    if result.stderr:
        print(result.stderr, flush=True)
    result.check_returncode()
    return result.stdout


def validate_agy(path, *, strict=False):
    flags = ("--strict", "--json") if strict else ("--json",)
    report = json.loads(run("agy", "plugin", "validate", str(path), *flags))
    # Fail closed even if a client returns exit zero with error findings.
    forbidden = {"error", "warning"} if strict else {"error"}
    findings = report["findings"]
    if any(finding["severity"] in forbidden for finding in findings):
        raise ValueError(f"Antigravity reported rejected findings for {path}")
    count = report["components"]["skills"]
    if type(count) is not int or count != SKILL_COUNT:
        raise ValueError(f"Expected {SKILL_COUNT} skills in {path}, got {count!r}")
    hooks = report["components"]["hooks"]
    if type(hooks) is not int or hooks != HOOK_COUNT:
        raise ValueError(f"Expected {HOOK_COUNT} hook manifest in {path}, got {hooks!r}")


def main():
    # The validators print UTF-8, which a Windows console or pipe may be unable to encode.
    sys.stdout.reconfigure(errors="backslashreplace")
    run("claude", "plugin", "validate", str(ROOT), "--strict")
    validate_agy(ROOT)

    # The checkout includes portable metadata and contributor instructions that
    # Antigravity intentionally ignores. Check its exact host payload strictly.
    # Copy only these paths: CLAUDE.md stays untouched in the checkout, whether Git
    # wrote it as a link to AGENTS.md or as a file, and never reaches the host payload.
    with tempfile.TemporaryDirectory(prefix=f"{ROOT.name}-native-plugin-") as directory:
        payload = Path(directory)
        shutil.copytree(ROOT / ".antigravity-plugin", payload / ".antigravity-plugin")
        shutil.copytree(ROOT / "skills", payload / "skills")
        shutil.copy2(ROOT / "hooks.json", payload / "hooks.json")
        validate_agy(payload, strict=True)
    print("Verified Claude manifests and Antigravity checkout/exact payload; no installs")


if __name__ == "__main__":
    main()
