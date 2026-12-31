"""Read-only native validation of the checkout and an exact disposable payload."""

import argparse
from contextlib import chdir
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile


ROOT = Path(__file__).resolve().parents[1]
SKILL_COUNT = 2
HOOK_COUNT = 1
MANIFESTS = (
    "plugin.json",
    ".agents/plugins/marketplace.json",
    ".claude-plugin/plugin.json",
    ".claude-plugin/marketplace.json",
    ".antigravity-plugin/plugin.json",
    "hooks/hooks.json",
    "hooks.json",
)


def native_command(name, *, platform=sys.platform, path=None):
    """Resolve a host validator, excluding the checkout tree on POSIX.

    Windows starts only a native ``.exe`` without ``cmd.exe``, which would interpret the
    characters of the checkout's path, so a ``.cmd`` shim does not count there.
    """
    executable = f"{name}.exe" if platform == "win32" else name
    if platform != "win32":
        entries = (os.environ.get("PATH", "") if path is None else path).split(os.pathsep)
        checkout = ROOT.resolve()
        for entry in entries:
            if not entry:
                continue
            directory = ROOT / entry
            try:
                resolved = directory.resolve(strict=True)
                if any(os.path.samefile(parent, checkout)
                       for parent in (resolved, *resolved.parents)):
                    continue
                candidate = directory / executable
                if not candidate.is_file() or not os.access(candidate, os.X_OK):
                    continue
                target = candidate.resolve(strict=True)
                if any(os.path.samefile(parent, checkout)
                       for parent in (target, *target.parents)):
                    continue
                return candidate
            except (OSError, RuntimeError):
                # Missing, inaccessible, or looping paths cannot be verified as external.
                continue
        return None
    # Windows resolves relative PATH entries from the directory the validator runs in.
    with chdir(ROOT):
        found = shutil.which(executable, path=path)
        return Path(found).absolute() if found is not None else None


def validator_environment():
    path = os.environ.get("PATH")
    if sys.platform == "win32" or path is None:
        return None

    # Launchers with an env shebang search PATH again from the checkout.
    entries = []
    for entry in path.split(os.pathsep):
        try:
            (ROOT / entry).resolve(strict=True)
        except (OSError, RuntimeError):
            continue
        entries.append(entry)
    return {**os.environ, "PATH": os.pathsep.join(entries)}


def run(command, *arguments, host):
    print("$ " + " ".join(map(str, (host, *arguments))), flush=True)
    result = subprocess.run(
        (command, *arguments), cwd=ROOT, capture_output=True, timeout=60,
        text=True, encoding="utf-8", errors="replace", env=validator_environment(),
    )
    print(result.stdout, flush=True)
    if result.stderr:
        print(result.stderr, flush=True)
    result.check_returncode()
    return result.stdout


def validate_agy(command, path, *, strict=False):
    flags = ("--strict", "--json") if strict else ("--json",)
    report = json.loads(run(command, "plugin", "validate", str(path), *flags, host="agy"))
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


def validate_static_payload():
    for name in MANIFESTS:
        contents = (ROOT / name).read_text(encoding="utf-8")
        try:
            manifest = json.loads(contents)
        except json.JSONDecodeError as exc:
            raise ValueError(f"Invalid JSON in {name}: {exc}") from exc
        if not isinstance(manifest, dict):
            raise ValueError(f"Expected a JSON object in {name}")

    skills = [path for path in (ROOT / "skills").glob("*/SKILL.md") if path.is_file()]
    if len(skills) != SKILL_COUNT:
        raise ValueError(f"Expected {SKILL_COUNT} skills/*/SKILL.md files, got {len(skills)}")
    print("Verified plugin manifest JSON and skill files")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--require-host-validators", action="store_true",
                        help="fail if either native plugin validator is absent from PATH")
    args = parser.parse_args()

    # The validators print UTF-8, which a Windows console or pipe may be unable to encode.
    sys.stdout.reconfigure(errors="backslashreplace")
    suffix = ".exe" if sys.platform == "win32" else ""
    hosts = {"claude": "Claude", "agy": "Antigravity"}
    claude = native_command("claude")
    agy = native_command("agy")
    missing = [name for name, command in (("claude", claude), ("agy", agy)) if command is None]
    if missing:
        if args.require_host_validators:
            executables = ", ".join(name + suffix for name in missing)
            raise SystemExit(f"Missing required host plugin validators on PATH: {executables}")
        validate_static_payload()
        for name in missing:
            print(f"Skipped {hosts[name]} host plugin validation because {name + suffix} is not on PATH. "
                  "The landing gate runs it on the host.")

    if claude is not None:
        run(claude, "plugin", "validate", str(ROOT), "--strict", host="claude")
    if agy is None:
        return
    validate_agy(agy, ROOT)

    # The checkout includes portable metadata and contributor instructions that
    # Antigravity intentionally ignores. Check its exact host payload strictly.
    # Copy only these paths: CLAUDE.md stays untouched in the checkout, whether Git
    # wrote it as a link to AGENTS.md or as a file, and never reaches the host payload.
    with tempfile.TemporaryDirectory(prefix=f"{ROOT.name}-native-plugin-") as directory:
        payload = Path(directory)
        shutil.copytree(ROOT / ".antigravity-plugin", payload / ".antigravity-plugin")
        shutil.copytree(ROOT / "skills", payload / "skills")
        shutil.copy2(ROOT / "hooks.json", payload / "hooks.json")
        validate_agy(agy, payload, strict=True)
    if not missing:
        print("Verified Claude manifests and Antigravity checkout/exact payload; no installs")


if __name__ == "__main__":
    main()
