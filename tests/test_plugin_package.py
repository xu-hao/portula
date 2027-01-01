"""Observable package contracts and native-validator orchestration behavior."""

import json
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
from urllib.parse import unquote, urlsplit

from markdown_it import MarkdownIt
import pytest
import yaml

from coordinator_pane import write_windows_executable


ROOT = Path(__file__).resolve().parents[1]
SKILLS = {"coordinator-handoff", "portfolio-coordinator"}
MANIFESTS = ("plugin.json", ".claude-plugin/plugin.json", ".antigravity-plugin/plugin.json")
SKILL_DOCS = sorted((ROOT / "skills").rglob("*.md"))


def load_json(path):
    return json.loads(path.read_text(encoding="utf-8"))


@pytest.mark.parametrize("manifest", MANIFESTS)
def test_manifest_contract(manifest):
    data = load_json(ROOT / manifest)
    assert isinstance(data, dict)
    assert data["name"] == "portula"
    assert data["version"] == verifier_module().read_checkout_version()
    assert re.fullmatch(r"\d+\.\d+\.\d+(?:\.dev\d+)?", data["version"])
    assert isinstance(data["description"], str) and data["description"].strip()
    assert data["author"] == {"name": "portula contributors"}
    assert data["repository"] == "https://github.com/xu-hao/portula"
    # All hosts use their default skills/ discovery, with no divergent override.
    assert "skills" not in data
    allowed = {"name", "version", "description", "author", "repository"}
    if manifest == "plugin.json":
        assert data["$schema"] == "https://agent-plugins.org/schemas/1.0.0/plugin.schema.json"
        allowed.add("$schema")
    elif manifest.startswith(".antigravity-plugin/"):
        assert data["$schema"] == "https://antigravity.google/schemas/v1/plugin.json"
        assert data["displayName"] == "portula"
        allowed.update(("$schema", "displayName"))
    assert set(data) == allowed


@pytest.mark.parametrize("host", ("codex", "claude", "antigravity"))
def test_host_discovers_identical_shared_skills(host):
    plugin_root = ROOT
    if host in {"codex", "claude"}:
        marketplace_path = (
            ".agents/plugins/marketplace.json" if host == "codex"
            else ".claude-plugin/marketplace.json"
        )
        marketplace = load_json(ROOT / marketplace_path)
        assert marketplace["name"] == "portula"
        assert len(marketplace["plugins"]) == 1
        entry = marketplace["plugins"][0]
        assert entry["name"] == "portula"
        if host == "codex":
            assert entry["source"] == {"source": "local", "path": "./"}
            assert entry["policy"] == {
                "installation": "AVAILABLE", "authentication": "ON_INSTALL"
            }
            assert entry["category"] == "Productivity"
            source = entry["source"]["path"]
        else:
            assert marketplace["owner"] == {"name": "portula contributors"}
            assert isinstance(marketplace["description"], str)
            assert isinstance(entry["description"], str)
            source = entry["source"]
        plugin_root = (ROOT / source).resolve()
    assert plugin_root == ROOT
    discovered = {path.parent.name for path in (plugin_root / "skills").glob("*/SKILL.md")}
    assert discovered == SKILLS
    assert {path.name for path in (plugin_root / "skills").iterdir()} == SKILLS


@pytest.mark.parametrize("skill", sorted(SKILLS))
def test_skill_frontmatter_is_native_yaml(skill):
    text = (ROOT / "skills" / skill / "SKILL.md").read_text(encoding="utf-8")
    opening, frontmatter, body = text.split("---", 2)
    assert not opening
    metadata = yaml.safe_load(frontmatter)
    assert isinstance(metadata, dict)
    assert metadata["name"] == skill
    assert re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", metadata["name"])
    assert isinstance(metadata["description"], str)
    assert 0 < len(metadata["description"].strip()) <= 1024
    assert body.strip()


def relative_targets(document):
    """Parse actual Markdown links, avoiding false positives from code examples."""
    for token in MarkdownIt().parse(document.read_text(encoding="utf-8")):
        for child in token.children or ():
            target = child.attrGet("href") if child.type == "link_open" else None
            if child.type == "image":
                target = child.attrGet("src")
            if target:
                parsed = urlsplit(target)
                if not parsed.scheme and not parsed.netloc and parsed.path:
                    yield (document.parent / unquote(parsed.path)).resolve()


@pytest.mark.parametrize("document", SKILL_DOCS, ids=lambda path: str(path.relative_to(ROOT)))
def test_skill_and_reference_relative_links_resolve(document):
    for target in relative_targets(document):
        assert target.is_relative_to(ROOT), f"Link escapes package: {target}"
        assert target.is_file(), f"Broken link from {document} to {target}"


# Links from each skill to its progressive references, as parsed links.
SKILL_LINK_GRAPH = {
    "coordinator-handoff": {"references/automatic-handoff.md"},
    "portfolio-coordinator": {
        "coordinator-handoff",
        "references/project-charter-and-relay.md",
    },
}


def skill_link_edges(skill):
    folder = ROOT / "skills" / skill
    edges = set()
    for target in relative_targets(folder / "SKILL.md"):
        if target.name == "SKILL.md" and target.parent.parent == ROOT / "skills":
            edges.add(target.parent.name)
        else:
            edges.add(target.relative_to(folder).as_posix())
    return edges


@pytest.mark.parametrize("skill", sorted(SKILLS))
def test_skill_hand_off_and_reference_links_are_preserved(skill):
    assert skill_link_edges(skill) == SKILL_LINK_GRAPH[skill]


@pytest.mark.parametrize("skill", sorted(SKILLS))
def test_every_progressive_reference_is_reachable_from_its_skill(skill):
    folder = ROOT / "skills" / skill
    references = {
        path.relative_to(folder).as_posix() for path in folder.glob("references/*.md")
    }
    assert references <= skill_link_edges(skill)


def test_markdown_link_check_observes_missing_files_and_ignores_code(tmp_path):
    document = tmp_path / "SKILL.md"
    document.write_text("[Missing](references/not%20here.md)\n\n```text\n[x](fake.md)\n```\n")
    targets = list(relative_targets(document))
    assert targets == [tmp_path / "references" / "not here.md"]
    assert not targets[0].exists()


def test_contributor_symlink_resolves_to_canonical_instructions():
    link = ROOT / "CLAUDE.md"
    if not link.is_symlink():
        assert verifier_module().links_are_plain_files()
        assert link.read_bytes() == b"AGENTS.md"
        assert (ROOT / "AGENTS.md").is_file()
        return
    assert link.readlink() == Path("AGENTS.md")
    assert link.resolve() == ROOT / "AGENTS.md"
    assert link.read_bytes() == (ROOT / "AGENTS.md").read_bytes()


FAKE_CLIENT = '''#!/usr/bin/env python3
import json
import os
from pathlib import Path
import sys

host = Path(sys.argv[0]).name
args = sys.argv[1:]
root = Path(args[2])
strict = "--strict" in args
with open(os.environ["PORTULA_TEST_LOG"], "a") as log:
    log.write(json.dumps({"host": host, "args": args}) + "\\n")
case = os.environ["PORTULA_TEST_CASE"]
if host == "claude":
    assert args == ["plugin", "validate", str(root), "--strict"]
    assert (root / ".claude-plugin" / "marketplace.json").is_file()
    sys.exit(9 if case == "claude-exit" else 0)
assert args[:2] == ["plugin", "validate"]
assert args[-1] == "--json"
if strict:
    assert set(p.name for p in root.iterdir()) == {
        ".antigravity-plugin", "skills", "hooks.json"
    }
    assert (root / "hooks.json").read_bytes() == (Path.cwd() / "hooks.json").read_bytes()
    assert (root / ".antigravity-plugin" / "plugin.json").is_file()
    assert {p.parent.name for p in root.glob("skills/*/SKILL.md")} == {
        "coordinator-handoff",
        "portfolio-coordinator",
    }
    if case == "strict-exit":
        sys.exit(8)
elif case == "checkout-exit":
    sys.exit(7)
if case == "invalid-json":
    print("invalid JSON")
    sys.exit(0)
findings = [] if strict else [{"severity": "warning", "message": "ignored contributor file"}]
if case == "checkout-error" and not strict:
    findings = [{"severity": "error", "message": "rejected skill"}]
if case == "strict-warning" and strict:
    findings = [{"severity": "warning", "message": "ignored payload field"}]
if case == "strict-error" and strict:
    findings = [{"severity": "error", "message": "rejected payload"}]
count = 2
if (case == "checkout-count" and not strict) or (case == "strict-count" and strict):
    count = 0
hooks_count = 1
if (case == "checkout-hooks-count" and not strict) or (case == "strict-hooks-count" and strict):
    hooks_count = 0
print(json.dumps({"components": {"skills": count, "hooks": hooks_count}, "findings": findings}))
'''


@pytest.fixture
def native_check(tmp_path, request):
    sandbox = tempfile.TemporaryDirectory(dir=tmp_path)
    request.addfinalizer(sandbox.cleanup)
    tmp_path = Path(sandbox.name)
    # Use a disposable package with the real instruction symlink and script.
    checkout_parent = getattr(request, "param", None)
    package_parent = tmp_path if checkout_parent is None else tmp_path / checkout_parent
    package_parent.mkdir(parents=True, exist_ok=True)
    package = package_parent / "portula-ticket-test-package"
    package.mkdir()
    for folder in ("skills", "hooks", ".agents", ".claude-plugin", ".antigravity-plugin", "scripts"):
        shutil.copytree(ROOT / folder, package / folder)
    for file in ("plugin.json", "hooks.json", "AGENTS.md"):
        shutil.copy2(ROOT / file, package / file)
    (package / "CLAUDE.md").symlink_to("AGENTS.md")
    log = tmp_path / "native-calls.jsonl"

    def run(case, *, hosts=("claude", "agy"), without=(), malformed=None, plain_instructions=False,
            relative_path=None, check_args=None, windows_lookup=False, path_value=None,
            script_args=(), checkout_executable=False, alias_case=None,
            launch_from_binaries=False):
        binaries = tmp_path / "bin" if relative_path is None else package / relative_path
        binaries.mkdir(exist_ok=True)
        (binaries / "python3").symlink_to(sys.executable)
        for name in without:
            (package / name).unlink()
        if malformed is not None:
            (package / malformed).write_text("{", encoding="utf-8")
        if plain_instructions:  # what Git writes for the link where core.symlinks is false
            (package / "CLAUDE.md").unlink()
            (package / "CLAUDE.md").write_text("AGENTS.md")
        for host in hosts:
            binary = binaries / (host + ".exe" if windows_lookup and os.name != "nt" else host)
            client = FAKE_CLIENT
            if windows_lookup:
                client = client.replace("host = Path(sys.argv[0]).name", "host = Path(sys.argv[0]).stem")
            binary.write_text(client)
            if os.name == "nt":
                write_windows_executable(binary)
            else:
                binary.chmod(0o755)
        if checkout_executable:
            checkout_binary = package / "claude"
            checkout_binary.write_text("#!/bin/sh\nexit 9\n")
            checkout_binary.chmod(0o755)
        if alias_case:
            alias = tmp_path / "checkout-alias"
            alias.symlink_to(package, target_is_directory=True)
            if alias_case == "executable":
                (binaries / "claude").symlink_to(alias / "claude")
                path_value = "{host}"
            else:
                path_value = str(alias)
        env = {
            **os.environ,
            "PATH": (str(binaries) if relative_path is None else relative_path)
                    if path_value is None else path_value.format(checkout=package, host=binaries),
            "TMPDIR": str(tmp_path),
            "PORTULA_TEST_LOG": str(log),
            "PORTULA_TEST_CASE": case,
        }
        if check_args is None:
            command = [sys.executable, str(package / "scripts" / "check-plugins.py"), *script_args]
        else:
            # Stub the other stages while keeping the shell entry point and plugin stage real.
            (package / "docs").mkdir()
            (binaries / "dirname").symlink_to(shutil.which("dirname"))
            python = binaries / "python"
            python.write_text(
                '#!/bin/sh\n'
                'if [ "$1" = scripts/check-plugins.py ]; then\n'
                f'    exec {shlex.quote(sys.executable)} "$@"\n'
                'fi\n'
            )
            python.chmod(0o755)
            command = [shutil.which("bash"), str(package / "scripts" / "check"), *check_args]
        if alias_case:
            # Model a case-insensitive filesystem retaining an alternate spelling in resolve().
            env["PORTULA_TEST_ALIAS"] = str(alias)
            env["PORTULA_TEST_PACKAGE"] = str(package)
            env["PORTULA_TEST_BINARY"] = str(binaries / "claude")
            command = [sys.executable, "-c", """
import os, pathlib, runpy, sys
resolve = pathlib.Path.resolve
package = pathlib.Path(os.environ['PORTULA_TEST_PACKAGE'])
alias = pathlib.Path(os.environ['PORTULA_TEST_ALIAS'])
binary = pathlib.Path(os.environ['PORTULA_TEST_BINARY'])
def retain_alias(self, *args, **kwargs):
    result = resolve(self, *args, **kwargs)
    if self == alias or alias in self.parents or self == binary:
        try:
            return alias / result.relative_to(package)
        except ValueError:
            pass
    return result
pathlib.Path.resolve = retain_alias
script = sys.argv.pop()
runpy.run_path(script, run_name='__main__')
""", str(package / "scripts" / "check-plugins.py")]
        if windows_lookup:
            # Exercise the Windows executable lookup with runnable POSIX stubs.
            command = [sys.executable, "-c",
                       "import runpy, sys; "
                       "m = runpy.run_path(sys.argv.pop()); "
                       "m['native_command'].__kwdefaults__['platform'] = 'win32'; "
                       "m['main']()", str(package / "scripts" / "check-plugins.py")]
        caller = package if relative_path is None else tmp_path
        result = subprocess.run(
            command, cwd=binaries if launch_from_binaries else caller,
            env=env, capture_output=True, text=True, timeout=30,
        )
        calls = [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []
        # Validation must never rewrite the checkout or leave a temporary payload.
        if plain_instructions:
            assert not (package / "CLAUDE.md").is_symlink()
            assert (package / "CLAUDE.md").read_text() == "AGENTS.md"
        else:
            assert (package / "CLAUDE.md").is_symlink()
            assert (package / "CLAUDE.md").read_bytes() == (ROOT / "AGENTS.md").read_bytes()
        assert not list(tmp_path.glob("portula-ticket-test-package-native-plugin-*"))
        return result, calls

    return run


@pytest.mark.parametrize("plain_instructions", [False, True])
def test_native_check_runs_all_hosts_and_cleans_payload(native_check, plain_instructions):
    result, calls = native_check("success", plain_instructions=plain_instructions)
    assert result.returncode == 0, result.stdout + result.stderr
    assert [call["host"] for call in calls] == ["claude", "agy", "agy"]
    assert "--strict" not in calls[1]["args"]
    assert "--strict" in calls[2]["args"]
    assert not Path(calls[2]["args"][2]).exists()


EXE_SUFFIX = ".exe" if os.name == "nt" else ""


def skipped_validator(host, executable):
    return (
        f"Skipped {host} host plugin validation because {executable}{EXE_SUFFIX} is not on PATH. "
        "The landing gate runs it on the host."
    )


@pytest.mark.parametrize("hosts, expected_calls", [((), []), (("agy",), ["agy", "agy"])])
def test_plugin_check_succeeds_without_claude(native_check, hosts, expected_calls):
    result, calls = native_check("success", hosts=hosts)
    assert result.returncode == 0, result.stdout + result.stderr
    assert skipped_validator("Claude", "claude") in result.stdout.splitlines()
    assert [call["host"] for call in calls] == expected_calls


def test_plugin_check_runs_strict_claude_without_agy(native_check):
    result, calls = native_check("success", hosts=("claude",))
    assert result.returncode == 0, result.stdout + result.stderr
    assert skipped_validator("Antigravity", "agy") in result.stdout.splitlines()
    assert [call["host"] for call in calls] == ["claude"]
    assert calls[0]["args"][-1] == "--strict"


def test_plugin_check_resolves_relative_path_from_checkout_on_windows(native_check):
    # Run the unmodified script on Windows and simulate its .exe lookup on POSIX.
    result, calls = native_check("claude-exit", hosts=("claude",), relative_path="bin",
                                 windows_lookup=os.name != "nt")
    output = result.stdout + result.stderr
    assert result.returncode == 1, output
    assert [call["host"] for call in calls] == ["claude"], output
    assert "returned non-zero exit status 9" in output
    assert "Skipped Claude host plugin validation" not in output
    assert skipped_validator("Antigravity", "agy") in output.splitlines()


@pytest.mark.skipif(os.name == "nt", reason="POSIX PATH lookup")
@pytest.mark.parametrize("path_value", ["bin", "", ".", "{checkout}", "/missing:.:/also-missing"])
def test_plugin_check_ignores_checkout_path_entries(native_check, path_value):
    result, calls = native_check("claude-exit", hosts=("claude",),
                                 relative_path="bin" if path_value == "bin" else ".",
                                 path_value=path_value)
    output = result.stdout + result.stderr
    assert result.returncode == 0, output
    assert calls == [], output
    assert skipped_validator("Claude", "claude") in output.splitlines()
    assert skipped_validator("Antigravity", "agy") in output.splitlines()


@pytest.mark.skipif(os.name == "nt", reason="POSIX PATH lookup")
@pytest.mark.parametrize("path_value", ["", ".", "{checkout}", "/missing:.:/also-missing"])
def test_plugin_check_requires_real_host_validators(native_check, path_value):
    result, calls = native_check("claude-exit", hosts=("claude",), relative_path=".",
                                 path_value=path_value,
                                 script_args=("--require-host-validators",))
    output = result.stdout + result.stderr
    assert result.returncode != 0, output
    assert calls == [], output
    assert "Missing required host plugin validators on PATH: claude, agy" in output.splitlines()


@pytest.mark.skipif(os.name == "nt", reason="POSIX PATH lookup")
def test_plugin_check_uses_host_directory_after_current_directory_entry(native_check):
    result, calls = native_check("success", path_value=".:{host}", checkout_executable=True)
    assert result.returncode == 0, result.stdout + result.stderr
    assert [call["host"] for call in calls] == ["claude", "agy", "agy"]


@pytest.mark.skipif(os.name == "nt", reason="POSIX PATH lookup")
@pytest.mark.parametrize("alias_case", ["directory", "executable"])
def test_plugin_check_ignores_checkout_identity_through_alias(native_check, alias_case):
    result, calls = native_check("success", hosts=(), checkout_executable=True,
                                 alias_case=alias_case)
    output = result.stdout + result.stderr
    assert result.returncode == 0, output
    assert calls == [], output
    assert skipped_validator("Claude", "claude") in output.splitlines()


@pytest.mark.skipif(os.name == "nt", reason="POSIX PATH lookup")
@pytest.mark.parametrize("path_value,launch_from_binaries", [
    ("{host}", True),
    ("../bin", False),
], ids=["absolute-caller-directory", "checkout-relative-external-directory"])
def test_plugin_check_accepts_external_path_entries(native_check, path_value, launch_from_binaries):
    result, calls = native_check(
        "success", relative_path="../bin", path_value=path_value,
        launch_from_binaries=launch_from_binaries,
        script_args=("--require-host-validators",),
    )
    output = result.stdout + result.stderr
    assert result.returncode == 0, output
    assert [call["host"] for call in calls] == ["claude", "agy", "agy"], output


@pytest.mark.skipif(os.name == "nt", reason="POSIX PATH lookup")
@pytest.mark.parametrize("native_check", ["colon:case"], indirect=True,
                         ids=["colon-in-checkout-path"])
def test_plugin_check_accepts_checkout_relative_external_path_with_colon_checkout(native_check):
    result, calls = native_check(
        "success", relative_path="../bin", path_value="../bin",
        script_args=("--require-host-validators",),
    )
    output = result.stdout + result.stderr
    assert result.returncode == 0, output
    assert [call["host"] for call in calls] == ["claude", "agy", "agy"], output


@pytest.mark.skipif(os.name == "nt", reason="POSIX launcher PATH lookup")
def test_plugin_check_removes_path_loop_for_launcher(native_check, tmp_path):
    loop = tmp_path / "loop"
    loop.symlink_to(loop, target_is_directory=True)
    result, calls = native_check(
        "success", path_value=f"{loop}:{{host}}",
        script_args=("--require-host-validators",),
    )
    output = result.stdout + result.stderr
    assert result.returncode == 0, output
    assert [call["host"] for call in calls] == ["claude", "agy", "agy"], output


@pytest.mark.skipif(os.name == "nt", reason="POSIX PATH lookup")
def test_plugin_check_skips_symlink_loop_in_path(native_check, tmp_path):
    with tempfile.TemporaryDirectory(dir=tmp_path) as directory:
        host = Path(directory)
        loop = host / "loop"
        loop.symlink_to(loop, target_is_directory=True)
        # The usual /usr/bin/env shebang would search the looping PATH again for Python.
        claude = host / "claude"
        claude.write_text('#!/bin/sh\nprintf "%s\\n" "$@" > "$0.args"\n')
        claude.chmod(0o755)
        result, _ = native_check("success", hosts=(), path_value=f"{loop}:{host}")
        assert result.returncode == 0, result.stdout + result.stderr
        assert (host / "claude.args").read_text().splitlines()[:2] == ["plugin", "validate"]
        assert skipped_validator("Antigravity", "agy") in result.stdout.splitlines()


@pytest.mark.parametrize("hosts, missing", [
    ((), ("claude", "agy")),
    (("agy",), ("claude",)),
    (("claude",), ("agy",)),
])
def test_check_requires_host_validators_with_flag(native_check, hosts, missing):
    result, _ = native_check("success", hosts=hosts, check_args=("--require-host-validators",))
    output = result.stdout + result.stderr
    assert result.returncode != 0, output
    names = ", ".join(name + EXE_SUFFIX for name in missing)
    assert f"Missing required host plugin validators on PATH: {names}" in output.splitlines()


def test_plain_check_skips_absent_host_validators(native_check):
    result, calls = native_check("success", hosts=(), check_args=())
    output = result.stdout + result.stderr
    assert result.returncode == 0, output
    for host, executable in (("Claude", "claude"), ("Antigravity", "agy")):
        assert skipped_validator(host, executable) in output.splitlines(), output
    assert calls == []


@pytest.mark.parametrize("without, malformed, path", [
    (("hooks.json",), None, "hooks.json"),
    (("skills/coordinator-handoff/SKILL.md",), None, "SKILL.md"),
    ((), ".claude-plugin/plugin.json", ".claude-plugin/plugin.json"),
])
def test_plugin_check_rejects_invalid_static_payload_without_hosts(native_check, without, malformed, path):
    result, calls = native_check("success", hosts=(), without=without, malformed=malformed)
    assert result.returncode != 0
    assert path in result.stderr, result.stdout + result.stderr
    assert not calls


@pytest.mark.parametrize("case,call_count", [
    ("claude-exit", 1), ("checkout-exit", 2), ("checkout-error", 2),
    ("checkout-count", 2), ("checkout-hooks-count", 2), ("invalid-json", 2),
    ("strict-exit", 3), ("strict-warning", 3), ("strict-error", 3),
    ("strict-count", 3), ("strict-hooks-count", 3),
])
def test_native_check_rejects_failed_or_inconsistent_validations(native_check, case, call_count):
    result, calls = native_check(case)
    assert result.returncode != 0
    assert len(calls) == call_count


@pytest.mark.parametrize("missing_file", ["hooks.json"])
def test_native_check_fails_without_strict_payload_file_before_strict_validation(native_check, missing_file):
    result, calls = native_check("success", without=(missing_file,))
    assert result.returncode != 0
    assert missing_file in result.stderr
    assert [call["host"] for call in calls] == ["claude", "agy"]


def test_native_check_needs_a_native_validator_on_windows(tmp_path):
    checker = script_module("check-plugins")
    (tmp_path / "claude.cmd").write_text("a shim that cmd.exe would interpret")
    (tmp_path / "claude").write_text("a POSIX script")
    for file in tmp_path.iterdir():
        file.chmod(0o755)
    assert checker.native_command("claude", platform="win32", path=str(tmp_path)) is None
    native = tmp_path / "claude.exe"
    native.write_text("")
    native.chmod(0o755)
    assert checker.native_command("claude", platform="win32", path=str(tmp_path)) == native


@pytest.mark.skipif(os.name == "nt", reason="extensionless executable lookup uses POSIX shutil.which")
def test_native_check_resolves_extensionless_validator_on_posix(tmp_path):
    checker = script_module("check-plugins")
    for name in ("claude", "claude.cmd", "claude.exe"):
        executable = tmp_path / name
        executable.touch()
        executable.chmod(0o755)
    assert checker.native_command("claude", platform="linux", path=str(tmp_path)) == tmp_path / "claude"


def test_howhard_description_is_within_the_length_that_howhard_accepts():
    """howhard refuses to route any task in a repository whose description is longer."""
    text = (ROOT / ".howhard-description").read_text(encoding="utf-8")
    assert text.strip() and len(text) <= 1000


def test_hook_manifests_register_only_session_context_hooks():
    from portula.cli import build_parser

    agy_hooks = load_json(ROOT / "hooks.json")
    assert set(agy_hooks) == {"portula-coord"}
    group = agy_hooks["portula-coord"]
    assert set(group) == {"SessionStart", "PreInvocation"}
    assert group["SessionStart"][0]["command"] == "portula hook session-start --host agy"
    assert group["PreInvocation"][0]["command"] == "portula hook pre-invocation --host agy"

    shared_hooks = load_json(ROOT / "hooks" / "hooks.json")
    assert set(shared_hooks["hooks"]) == {"SessionStart"}
    assert shared_hooks["hooks"]["SessionStart"][0]["hooks"][0]["command"] == "portula hook session-start"

    # Every registered command parses as a real `portula hook` invocation.
    commands = [entry[0]["command"] for entry in group.values()]
    commands.append(shared_hooks["hooks"]["SessionStart"][0]["hooks"][0]["command"])
    for command in commands:
        program, *argv = command.split()
        assert program == "portula"
        args = build_parser().parse_args(argv)
        assert args.command == "hook"


def test_no_unused_host_specific_skill_copies():
    canonical = {path.read_bytes() for path in (ROOT / "skills").rglob("*.md")}
    for host_root in (".claude-plugin", ".antigravity-plugin", ".agents"):
        for path in (ROOT / host_root).rglob("*"):
            assert path.name != "skills", f"Duplicate host skill tree: {path}"
            if path.is_file():
                assert path.name != "SKILL.md", f"Duplicate host skill entry: {path}"
                assert path.read_bytes() not in canonical, f"Duplicate host skill copy: {path}"


def script_module(name):
    import importlib.util

    spec = importlib.util.spec_from_file_location(name.replace("-", "_"), ROOT / "scripts" / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def verifier_module():
    return script_module("verify-wheel")


def test_python_build_metadata_contract():
    import tomllib

    data = tomllib.loads((ROOT / "pyproject.toml").read_text())
    assert data["build-system"] == {"requires": ["flit_core>=3.12,<4"], "build-backend": "flit_core.buildapi"}
    assert data["project"]["requires-python"] == ">=3.11"
    assert data["project"]["dependencies"] == ["textual>=8.2,<9"]
    extras = data["project"]["optional-dependencies"]
    assert set(extras) == {"test", "docs"}
    assert set(extras["test"]) == {
        "pytest>=8", "pytest-asyncio>=0.24", "pytest-probability>=0.3,<0.4", "PyYAML>=6",
        "markdown-it-py>=3", "build>=1.2", "flit_core>=3.12,<4",
    }
    assert set(data["dependency-groups"]["dev"]) == set(extras["test"]) | set(extras["docs"])
    assert data["tool"]["pytest"]["ini_options"]["asyncio_mode"] == "strict"
    assert set(extras["docs"]) == {"sphinx>=8", "myst-parser>=4", "furo"}
    systems = {name for name in data["project"]["classifiers"] if name.startswith("Operating System :: ")}
    assert systems == {"Operating System :: POSIX :: Linux", "Operating System :: Microsoft :: Windows"}


@pytest.fixture
def verifier():
    return verifier_module()


@pytest.mark.parametrize("change", ["python-floor", "test-extra", "docs-extra", "runtime-dependency"])
def test_wheel_verifier_rejects_wrong_metadata(tmp_path, change, verifier):
    metadata = "Version: 0.6.0\nRequires-Python: >=3.11\nProvides-Extra: test\nProvides-Extra: docs\n"
    if change == "python-floor":
        metadata = metadata.replace(">=3.11", ">=3.10")
    elif change in ("test-extra", "docs-extra"):
        metadata = metadata.replace(f"Provides-Extra: {change.split('-')[0]}\n", "")
    else:
        metadata += "Requires-Dist: dependency\n"
    wheel = tmp_path / "test.whl"
    write_wheel(wheel, "0.6.0", metadata)
    with pytest.raises(AssertionError):
        verifier.check_wheel(wheel, "0.6.0")


def write_wheel(wheel, version, metadata, modes=None, missing=None):
    """Write a wheel with explicit modes, including any extra test member, without *missing*."""
    import zipfile

    modes = modes or {}

    members = {"portula/" + path.name: path.read_bytes() for path in (ROOT / "src" / "portula").glob("*") if path.is_file()}
    members[f"portula-{version}.dist-info/METADATA"] = metadata.encode()
    members[f"portula-{version}.dist-info/entry_points.txt"] = b"[console_scripts]\nportula=portula.cli:main\n"
    for name in modes:
        members.setdefault(name, b"")
    members.pop(missing, None)
    with zipfile.ZipFile(wheel, "w") as archive:
        for name, data in members.items():
            info = zipfile.ZipInfo(name)
            info.external_attr = (0o100000 | modes.get(name, 0o644)) << 16
            archive.writestr(info, data)


def write_sdist(sdist, version, missing=None, modes=None, links=None):
    """Set every mode explicitly and optionally add or replace archive members."""
    import tarfile

    modes = dict(modes or {})
    links = links or {}

    prefix = f"portula-{version}"
    paths = [ROOT / name for name in ("AGENTS.md", "CLAUDE.md", "README.md",
                                      "CHANGELOG.md", "LICENSE", "pyproject.toml", ".howhard-description", "plugin.json",
                                      "hooks.json", ".readthedocs.yaml", "agcoord.toml", "gardenia.toml")]
    for folder in ("skills", "hooks", "docs", "scripts", "tests", "src/portula", ".agents", ".claude-plugin", ".antigravity-plugin"):
        paths.extend(p for p in (ROOT / folder).rglob("*") if p.is_file()
                     and "__pycache__" not in p.parts and "_build" not in p.parts)

    def set_mode(member):
        executable = sys.platform != "win32" and (member.issym() or member.name == f"{prefix}/scripts/check")
        default = 0o755 if executable else 0o644
        member.mode = modes.pop(member.name, default)
        if member.name in links:
            member.type = tarfile.SYMTYPE
            member.linkname = links[member.name]
            member.size = 0
        return member

    with tarfile.open(sdist, "w:gz") as archive:
        top = tarfile.TarInfo(prefix)
        top.type = tarfile.DIRTYPE
        top.mode = modes.pop(prefix, 0o755)
        archive.addfile(top)
        for path in paths:
            name = path.relative_to(ROOT).as_posix()
            if name != missing:
                archive.add(path, arcname=f"{prefix}/{name}", recursive=False, filter=set_mode)

        for name, mode in modes.items():
            member = tarfile.TarInfo(name)
            member.mode = mode
            archive.addfile(member)


@pytest.mark.parametrize(("name", "mode", "expected"), [
    ("portula/cli.py", 0o600, "0644"),
    ("{prefix}.dist-info/METADATA", 0o600, "0644"),
    ("portula/config.py", 0o2644, "0644"),
    ("portula/cli.py", 0o755, "0644"),
    ("portula/cli.py.bak", 0o644, "untracked"),
])
def test_wheel_member_contract(tmp_path, verifier, name, mode, expected):
    version = verifier.read_checkout_version()
    name = name.format(prefix=f"portula-{version}")
    metadata = f"Version: {version}\nRequires-Python: >=3.11\nProvides-Extra: test\nProvides-Extra: docs\n"
    wheel = tmp_path / "test.whl"
    write_wheel(wheel, version, metadata, {name: mode})
    with pytest.raises(AssertionError, match=rf"{re.escape(name)}.*{mode:04o}.*{expected}"):
        verifier.check_wheel(wheel, version)


@pytest.mark.parametrize("missing", ["portula/cli.py", "portula/mux.py", "portula/py.typed", "portula/win32.py"])
def test_wheel_verifier_rejects_any_missing_package_file(tmp_path, verifier, missing):
    version = verifier.read_checkout_version()
    metadata = f"Version: {version}\nRequires-Python: >=3.11\nProvides-Extra: test\nProvides-Extra: docs\n"
    wheel = tmp_path / "test.whl"
    write_wheel(wheel, version, metadata, missing=missing)
    with pytest.raises(AssertionError, match=f"Missing {re.escape(missing)} in wheel"):
        verifier.check_wheel(wheel, version)


@pytest.mark.parametrize(("suffix", "mode", "expected"), [
    ("/README.md", 0o600, "0644"),
    ("", 0o700, "0755"),
    ("", 0o704, "0755"),
    ("/scripts/check", 0o755, "0644") if sys.platform == "win32" else ("/scripts/check", 0o644, "0755"),
    ("/src/portula/config.py", 0o2644, "0644"),
    ("/tests/stray.pyc", 0o644, "untracked"),
])
def test_sdist_member_contract(tmp_path, verifier, suffix, mode, expected):
    version = verifier.read_checkout_version()
    name = f"portula-{version}{suffix}"
    sdist = tmp_path / "test.tar.gz"
    write_sdist(sdist, version, modes={name: mode})
    with pytest.raises(AssertionError, match=rf"{re.escape(name)}.*{mode:04o}.*{expected}"):
        verifier.check_sdist(sdist, version)


@pytest.mark.parametrize("path", ["CLAUDE.md", "README.md"])
def test_sdist_rejects_unexpected_symlink(tmp_path, verifier, path):
    expected = "regular file"
    if path == "CLAUDE.md" and (ROOT / path).is_symlink():
        expected = "symlink to 'AGENTS.md'"
    version = verifier.read_checkout_version()
    name = f"portula-{version}/{path}"
    sdist = tmp_path / "test.tar.gz"
    write_sdist(sdist, version, links={name: "LICENSE"})
    with pytest.raises(
        AssertionError,
        match=rf"{re.escape(name)} \(\d{{4}} symlink to 'LICENSE', expected \d{{4}} {re.escape(expected)}\)",
    ):
        verifier.check_sdist(sdist, version)


@pytest.mark.parametrize("missing", [
    "CLAUDE.md",
    ".howhard-description",
    "docs/cli.md",
    "hooks.json",
    "hooks/hooks.json",
    "skills/coordinator-handoff/references/automatic-handoff.md",
    "skills/portfolio-coordinator/SKILL.md",
    "skills/portfolio-coordinator/references/project-charter-and-relay.md",
    "src/portula/hooks.py",
    "src/portula/validation.py",
])
def test_sdist_verifier_rejects_any_missing_package_file(tmp_path, missing, verifier):
    sdist = tmp_path / "test.tar.gz"
    # A complete disposable archive, minus one real file, avoids rebuilding in tests.
    write_sdist(sdist, "0.6.0", missing=missing)
    with pytest.raises(AssertionError, match=re.escape(missing)):
        verifier.check_sdist(sdist, "0.6.0")



@pytest.mark.skipif(not (ROOT / ".git").exists(), reason="requires the committed source checkout")
@pytest.mark.skipif(os.name == "nt", reason="checks POSIX umask and executable modes")
def test_committed_build_under_private_umask(tmp_path):
    import stat
    import tarfile
    import zipfile

    clone = tmp_path / "clone"
    subprocess.run(["git", "clone", "--no-local", ROOT, clone], umask=0o077, check=True)
    head = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT)
    assert subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=clone) == head
    assert stat.S_IMODE((clone / "scripts/check").stat().st_mode) == 0o700
    assert stat.S_IMODE((clone / "src/portula/cli.py").stat().st_mode) == 0o600

    subprocess.run([sys.executable, "-m", "build", "--no-isolation"], cwd=clone, umask=0o077, check=True)
    verifier = verifier_module()
    verifier.ROOT = clone
    version = verifier.read_checkout_version(clone)
    sdist, = (clone / "dist").glob("*.tar.gz")
    wheel, = (clone / "dist").glob("*.whl")
    verifier.check_sdist(sdist, version)
    verifier.check_wheel(wheel, version)

    modes = {}
    for record in subprocess.check_output(["git", "ls-files", "-sz"], cwd=clone).split(b"\0")[:-1]:
        metadata, path = record.split(b"\t", 1)
        modes[os.fsdecode(path)] = {b"100755": 0o755, b"100644": 0o644, b"120000": 0o755}[metadata.split()[0]]
    with tarfile.open(sdist) as archive:
        for member in archive:
            path = member.name.removeprefix(f"portula-{version}/")
            expected = 0o755 if member.isdir() else 0o644 if path == "PKG-INFO" else modes[path]
            assert member.mode == expected, member.name
    with zipfile.ZipFile(wheel) as archive:
        for member in archive.infolist():
            path = member.filename
            expected = 0o644 if path.startswith(f"portula-{version}.dist-info/") else modes[f"src/{path}"]
            assert stat.S_IMODE(member.external_attr >> 16) == expected, path


def verifier_checkout(tmp_path, *, indexed=False):
    import tarfile

    has_git = (ROOT / ".git").exists()
    checkout = tmp_path / "checkout"
    if indexed:
        if not has_git:
            pytest.skip("requires a Git checkout to clone")
        subprocess.run(["git", "clone", "-q", "--no-local", ROOT, checkout], check=True)
    elif has_git:
        exported = tmp_path / "source.tar"
        subprocess.run(["git", "archive", "--output", exported, "HEAD"], cwd=ROOT, check=True)
        checkout.mkdir()
        with tarfile.open(exported) as archive:
            archive.extractall(checkout, filter="data")
    else:
        shutil.copytree(ROOT, checkout, symlinks=True, ignore=shutil.ignore_patterns("__pycache__", "dist", "_build"))
    assert (checkout / ".git").exists() == indexed
    # Exercise the working verifier even before its changes are committed.
    shutil.copyfile(ROOT / "scripts/verify-wheel.py", checkout / "scripts/verify-wheel.py")
    return checkout


def build_verifier_artifacts(checkout):
    # The check runs pytest before building, so the source tree can already contain bytecode.
    subprocess.run([sys.executable, "-m", "py_compile", "tests/test_plugin_package.py"], cwd=checkout, check=True)
    subprocess.run([sys.executable, "-m", "build", "--no-isolation"], cwd=checkout, check=True)


def run_verifier(checkout):
    # The verifier runs pytest inside the sdist. Select one shipped test to avoid recursion.
    return subprocess.run(
        [sys.executable, "scripts/verify-wheel.py"], cwd=checkout, capture_output=True, text=True,
        env={**os.environ, "PYTEST_ADDOPTS": "-k test_python_build_metadata_contract"},
        timeout=60,
    )


@pytest.mark.parametrize("indexed", [True, False], ids=["git-index", "source-copy"])
@pytest.mark.parametrize("extra_member", [False, True], ids=["valid", "extra-member"])
def test_wheel_verifier_cli(tmp_path, indexed, extra_member):
    import zipfile

    checkout = verifier_checkout(tmp_path, indexed=indexed)
    build_verifier_artifacts(checkout)
    if extra_member:
        name = "portula/stray.py"
        if indexed:
            # A wheel member also present in the checkout is still invalid if it was never staged.
            (checkout / "src" / name).touch()
        wheel, = (checkout / "dist").glob("*.whl")
        with zipfile.ZipFile(wheel, "a") as archive:
            info = zipfile.ZipInfo(name)
            info.external_attr = 0o100644 << 16
            archive.writestr(info, b"")

    result = run_verifier(checkout)
    output = result.stdout + result.stderr
    if extra_member:
        assert result.returncode == 1, output
        assert f"{name} (0644 regular file, expected absent (untracked))" in output, output
    else:
        assert result.returncode == 0, output


def test_git_free_verifier_requires_only_packaged_files_under_src(tmp_path):
    with tempfile.TemporaryDirectory(dir=tmp_path) as directory:
        checkout = verifier_checkout(Path(directory))
        extra = checkout / "src" / "review-notes.txt"
        extra.write_text("Local notes")
        build_verifier_artifacts(checkout)

        # Flit excludes the notes from both archives. Inside the package, the same
        # file would belong in the wheel and must be detected if it is absent.
        packaged = extra.parent / "portula" / extra.name
        extra.rename(packaged)
        result = run_verifier(checkout)
        output = result.stdout + result.stderr
        assert result.returncode == 1, output
        assert "Missing portula/review-notes.txt in wheel" in output, output

        packaged.rename(extra)
        result = run_verifier(checkout)
        assert result.returncode == 0, result.stdout + result.stderr


def test_git_free_verifier_reports_missing_directory_symlink(tmp_path):
    with tempfile.TemporaryDirectory(dir=tmp_path) as directory:
        checkout = verifier_checkout(Path(directory))
        build_verifier_artifacts(checkout)
        (checkout / "docs" / "linked-skills").symlink_to(checkout / "skills", target_is_directory=True)

        result = run_verifier(checkout)
        output = result.stdout + result.stderr
        assert result.returncode == 1, output
        assert "Missing docs/linked-skills in sdist" in output, output


@pytest.mark.skipif(os.name == "nt", reason="mode-000 directory permissions require POSIX")
def test_git_free_verifier_reports_unreadable_directory(tmp_path):
    if os.geteuid() == 0:
        pytest.skip("running as root, which can read a mode-000 directory")
    with tempfile.TemporaryDirectory(dir=tmp_path) as directory:
        checkout = verifier_checkout(Path(directory))
        build_verifier_artifacts(checkout)
        unreadable = checkout / "scripts" / "unreadable"
        unreadable.mkdir()
        (unreadable / "omitted.txt").write_text("Unarchived file")
        original_mode = unreadable.stat().st_mode
        unreadable.chmod(0o000)
        try:
            if os.access(unreadable, os.R_OK | os.X_OK):
                pytest.skip("this user can read a mode-000 directory")
            result = run_verifier(checkout)
            output = result.stdout + result.stderr
            assert result.returncode == 1, output
            assert "PermissionError" in output and str(unreadable) in output, output
        finally:
            unreadable.chmod(original_mode)


@pytest.fixture
def plain_link_checkout(tmp_path):
    """Clone the checkout as Git for Windows does by default: the link is a file naming its target."""
    clone = tmp_path / "plain-links"
    subprocess.run(["git", "clone", "-q", "--no-local", "-c", "core.symlinks=false", ROOT, clone], check=True)
    assert not (clone / "CLAUDE.md").is_symlink()
    assert (clone / "CLAUDE.md").read_bytes() == b"AGENTS.md"
    return clone


@pytest.mark.skipif(not (ROOT / ".git").exists(), reason="requires the committed source checkout")
@pytest.mark.parametrize("change", ["none", "links-supported", "other-content"])
def test_sdist_of_a_checkout_without_symlinks(tmp_path, plain_link_checkout, change):
    clone = plain_link_checkout
    if change == "links-supported":  # a plain file is then a damaged checkout
        subprocess.run(["git", "config", "core.symlinks", "true"], cwd=clone, check=True)
    elif change == "other-content":
        (clone / "CLAUDE.md").write_text("LICENSE")
    subprocess.run([sys.executable, "-m", "build", "--sdist", "--no-isolation"], cwd=clone, check=True)
    verifier = verifier_module()
    verifier.ROOT = clone
    version = verifier.read_checkout_version(clone)
    sdist, = (clone / "dist").glob("*.tar.gz")
    if change == "none":
        import tarfile

        with tarfile.open(sdist) as archive:
            member = archive.getmember(f"portula-{version}/CLAUDE.md")
            assert member.isreg()
            assert archive.extractfile(member).read() == b"AGENTS.md"
        verifier.check_sdist(sdist, version)
    else:
        with pytest.raises(AssertionError, match="CLAUDE.md"):
            verifier.check_sdist(sdist, version)


def test_windows_archives_cannot_carry_the_executable_bit():
    verifier = verifier_module()
    files = {"scripts/check": verifier.EXECUTABLE, "README.md": verifier.REGULAR}
    assert verifier.archived_files(files, plain_links=False, platform="linux") == files
    assert verifier.archived_files(files, plain_links=False, platform="win32") == {
        "scripts/check": verifier.REGULAR, "README.md": verifier.REGULAR,
    }


@pytest.mark.parametrize(("platform", "python", "command"), [
    ("linux", "bin/python", "bin/portula"),
    ("darwin", "bin/python", "bin/portula"),
    ("win32", "Scripts/python.exe", "Scripts/portula.exe"),
])
def test_verifier_uses_the_platform_venv_layout(tmp_path, platform, python, command):
    assert verifier_module().venv_commands(tmp_path, platform=platform) == (tmp_path / python, tmp_path / command)


@pytest.mark.parametrize("platform", ["linux", "win32"])
def test_verifier_isolates_the_installed_command_from_the_real_user(tmp_path, monkeypatch, platform):
    from portula.config import user_config_path
    from portula.state import user_directory
    from portula import win32

    real = {
        "PATH": "kept", "HOME": "/real", "USERPROFILE": "/real", "LOCALAPPDATA": "/real/local",
        "APPDATA": "/real/roaming", "XDG_STATE_HOME": "/real/state", "XDG_CONFIG_HOME": "/real/config",
        "PORTULA_STATE_DIR": "/real/store", "CLAUDE_SESSION_ID": "real", "PYTHONPATH": "/real/src",
    }
    env, state_root = verifier_module().isolated_environment(real, tmp_path, platform=platform)
    assert env["PATH"] == "kept"
    assert not [name for name, value in env.items() if "real" in value]

    # portula itself, not the script, says where these variables put its files.
    # PureWindowsPath.is_absolute needs a drive, so the Windows branch gets one.
    monkeypatch.setattr(win32, "is_windows", lambda: platform == "win32")
    if platform == "win32":
        prefix = "" if sys.platform == "win32" else "C:"
        drive = {**env, **{name: prefix + env[name].replace("/", "\\") for name in ("LOCALAPPDATA", "APPDATA")}}
        wanted_state = prefix + str(state_root).replace("/", "\\")
        assert str(user_directory(drive, "XDG_STATE_HOME", ".local/state")) == wanted_state
        assert str(user_config_path(drive)).startswith(prefix + str(tmp_path).replace("/", "\\"))
    else:
        assert user_directory(env, "XDG_STATE_HOME", ".local/state") == state_root
        assert user_config_path(env).is_relative_to(tmp_path)


def test_verifier_recognizes_the_refusal_of_a_zellij_that_cannot_run(tmp_path):
    """The Windows smoke test puts a broken ``zellij.exe`` first on PATH; portula's own error must match."""
    from portula.mux import ZellijBackend
    from portula.validation import PortulaError

    def broken(argv, **_):
        raise OSError(193, "not a valid Win32 application")

    backend = ZellijBackend(resolver=lambda env: "zellij.exe", runner=broken)
    with pytest.raises(PortulaError) as refusal:
        backend.resolve_target(state_root=tmp_path / "state", name="smoke", env={}, action="coord")

    verifier = verifier_module()
    refused = subprocess.CompletedProcess([], 1, "", f"portula: {refusal.value}\n")
    verifier.check_zellij_refusal(refused, tmp_path / "state")
    for wrong in (
        subprocess.CompletedProcess([], 0, "", refused.stderr),
        subprocess.CompletedProcess([], 1, "", "portula: coord: 'codex' was not found on PATH\n"),
        subprocess.CompletedProcess([], 1, "", refused.stderr + "Traceback (most recent call last):\n"),
    ):
        with pytest.raises(AssertionError):
            verifier.check_zellij_refusal(wrong, tmp_path / "state")
    (tmp_path / "state").mkdir()
    with pytest.raises(AssertionError, match="state"):
        verifier.check_zellij_refusal(refused, tmp_path / "state")


@pytest.fixture
def symlinked_tmpdir(tmp_path, monkeypatch):
    """Route ``tempfile`` through a symlink, as agc's tmpfs and macOS /var/folders do."""
    import tempfile

    real = tmp_path / "real-tmp"
    real.mkdir()
    (tmp_path / "linked-tmp").symlink_to(real, target_is_directory=True)
    monkeypatch.setenv("TMPDIR", str(tmp_path / "linked-tmp"))
    monkeypatch.setattr(tempfile, "tempdir", None)  # gettempdir() caches its first answer
    return real


def disposable_wheel(directory, version):
    """Write an installable wheel of the checkout's package without invoking a build backend."""
    import zipfile

    dist_info = f"portula-{version}.dist-info"
    members = {f"portula/{path.name}": path.read_bytes() for path in (ROOT / "src" / "portula").iterdir() if path.is_file()}
    members[f"{dist_info}/METADATA"] = f"Metadata-Version: 2.1\nName: portula\nVersion: {version}\n".encode()
    members[f"{dist_info}/WHEEL"] = b"Wheel-Version: 1.0\nGenerator: test\nRoot-Is-Purelib: true\nTag: py3-none-any\n"
    members[f"{dist_info}/entry_points.txt"] = b"[console_scripts]\nportula = portula.cli:main\n"
    members[f"{dist_info}/RECORD"] = "".join(f"{name},,\n" for name in (*members, f"{dist_info}/RECORD")).encode()
    wheel = directory / f"portula-{version}-py3-none-any.whl"
    with zipfile.ZipFile(wheel, "w") as archive:
        for name, data in members.items():
            archive.writestr(name, data)
    return wheel


def test_wheel_smoke_test_passes_canonical_roots_under_symlinked_tmpdir(tmp_path, symlinked_tmpdir):
    verifier = verifier_module()
    version = verifier.read_checkout_version()
    # portula fail-closes on symlinks in capture_root/state_root, so the smoke test must hand it real paths.
    verifier.smoke_test_installed_wheel(disposable_wheel(tmp_path, version), version)
    assert list(symlinked_tmpdir.iterdir()) == []


@pytest.mark.parametrize("separate", [False, True])
def test_unpacked_sdist_suite_runs_from_canonical_path_under_symlinked_tmpdir(
    tmp_path, symlinked_tmpdir, monkeypatch, separate
):
    import io
    import shlex
    import tarfile

    outer_base = str(tmp_path.parent)
    base_option = ["--basetemp", outer_base] if separate else [f"--basetemp={outer_base}"]
    monkeypatch.setenv("PYTEST_ADDOPTS", shlex.join([*base_option, "-W", "error::RuntimeWarning"]))
    verifier = verifier_module()
    version = verifier.read_checkout_version()
    probe = b"""import os
import warnings
from pathlib import Path
import pytest


def test_source_root_has_no_symlink_component():
    src = Path(os.environ["PYTHONPATH"])
    linked = [str(path) for path in (src, *src.parents) if path.is_symlink()]
    assert not linked, f"refusing symlink at {linked}"
    with pytest.raises(RuntimeWarning):
        warnings.warn("inherited warning policy", RuntimeWarning)
"""
    sdist = tmp_path / "probe.tar.gz"
    with tarfile.open(sdist, "w:gz") as archive:
        for name, data in (("CLAUDE.md", b"same\n"), ("AGENTS.md", b"same\n"), ("tests/test_probe.py", probe)):
            member = tarfile.TarInfo(f"portula-{version}/{name}")
            member.size = len(data)
            archive.addfile(member, io.BytesIO(data))
    verifier.test_unpacked_sdist(sdist, version)
    assert list(symlinked_tmpdir.iterdir()) == []


@pytest.mark.skipif(os.name == "nt", reason="exercises the POSIX shell gate")
@pytest.mark.parametrize("read_only_docs", [False, True], ids=["writable", "read-only"])
def test_check_executes_every_required_stage(tmp_path, read_only_docs):
    with tempfile.TemporaryDirectory(dir=tmp_path) as directory:
        sandbox = Path(directory)
        scripts = sandbox / "scripts"
        scripts.mkdir()
        shutil.copy2(ROOT / "scripts/check", scripts / "check")
        docs = sandbox / "docs"
        docs.mkdir()
        scratch = sandbox / "tmp"
        scratch.mkdir()
        python = sandbox / "python"
        python.write_text(f"""#!{sys.executable}
import json
import os
from pathlib import Path
import sys

args = sys.argv[1:]
with open(os.environ['CHECK_CALLS'], 'a') as log:
    log.write(json.dumps(args) + '\\n')
if args[:2] == ['-m', 'sphinx']:
    Path(args[-1]).mkdir(parents=True, exist_ok=True)
""")
        python.chmod(0o755)
        log = sandbox / "calls.jsonl"
        if read_only_docs:
            docs.chmod(0o555)
        try:
            if read_only_docs and os.access(docs, os.W_OK):
                pytest.skip("this user can write to a mode-0555 directory")
            result = subprocess.run(["bash", str(scripts / "check")], env={
                **os.environ, "TMPDIR": str(scratch),
                "PATH": directory + os.pathsep + os.environ["PATH"], "CHECK_CALLS": str(log),
            }, capture_output=True, text=True, timeout=30)
            assert result.returncode == 0, result.stdout + result.stderr
            *stages, sphinx = [json.loads(line) for line in log.read_text().splitlines()]
            assert stages == [
                ["-m", "pytest", "-q"], ["-m", "build"],
                ["scripts/verify-wheel.py"], ["scripts/check-plugins.py"],
            ]
            assert sphinx[:-1] == ["-m", "sphinx", "-E", "-W", "--keep-going", "-b", "html", "docs"]
            if read_only_docs:
                assert Path(sphinx[-1]).is_relative_to(scratch)
                assert not (docs / "_build").exists()
                assert not list(scratch.iterdir())
            else:
                assert sphinx[-1] == "docs/_build/html"
                assert (docs / "_build/html").is_dir()
        finally:
            docs.chmod(0o755)


@pytest.mark.parametrize("windows_lookup", [False, True], ids=["posix", "windows-mode"])
def test_native_check_echoes_logical_host_names(native_check, windows_lookup):
    result, calls = native_check("success", windows_lookup=windows_lookup)
    assert result.returncode == 0, result.stdout + result.stderr
    assert [call["host"] for call in calls] == ["claude", "agy", "agy"]
    echoes = [line.split()[1] for line in result.stdout.splitlines() if line.startswith("$ ")]
    assert echoes == ["claude", "agy", "agy"]


@pytest.mark.parametrize("component", ["src", "src/portula"])
def test_git_free_verifier_rejects_linked_package_ancestors(tmp_path, component):
    with tempfile.TemporaryDirectory(dir=tmp_path) as directory:
        checkout = verifier_checkout(Path(directory))
        build_verifier_artifacts(checkout)
        source = checkout / component
        moved = Path(directory) / "moved-source"
        source.rename(moved)
        source.symlink_to(moved, target_is_directory=True)
        result = run_verifier(checkout)
        output = result.stdout + result.stderr
        assert result.returncode == 1, output
        assert f"Symlinked package source component: {component}" in output, output
