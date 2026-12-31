# Contributing

Keep contributions self-contained to `xu-hao/portula`. Read the repository's
[contributor instructions](https://github.com/xu-hao/portula/blob/main/AGENTS.md)
before changing tracked content.

## Track and isolate work

Open a GitHub issue before implementation and develop in a dedicated worktree from
`origin/main`, keeping the primary checkout read-only. Replace `N` with the issue
number:

```sh
git fetch origin
git worktree add /var/tmp/portula-N -b issue-N-short-description origin/main
python3 -m venv /var/tmp/portula-N-venv
. /var/tmp/portula-N-venv/bin/activate
cd /var/tmp/portula-N
python -m pip install -e '.[test,docs]'
```

For bugs, reproduce with a failing behavioral test before changing production code.

## Run the gate

Run the gate on Linux: the test suite uses POSIX modules and a real tmux server.
`tmux`, `claude`, and `agy` must be on `PATH`. The checks validate local files; they
do not install the plugin or call a live agent. Run:

```sh
agc run --label "portula full check" -- bash scripts/check
```

For portable `agc run` overflow checks (such as `python -m pytest -q`),
`.agcoord/overflow.json` and `.agcoord/Dockerfile` declare a Python 3.12 toolchain image
with `git`, `procps`, `tmux`, and the `test` and `docs` extras running as non-root user
`runner`. Portable `sphinx` and `build` overflow runs should write outputs under `/tmp`
(for example `python -m sphinx -W --keep-going -b html docs /tmp/docs-html` and
`python -m build --no-isolation -o /tmp/dist`). The full gate (`[gate]` in
`agcoord.toml`) remains local (`no_overflow = true`) because `scripts/check-plugins.py`
invokes the workstation `claude` and `agy` validators and `scripts/verify-wheel.py` reads
the Git index (omitted from overflow source layers).

The gate runs `python -m pytest -q`, `python -m build`, `python scripts/verify-wheel.py`,
`python scripts/check-plugins.py`, and
`python -m sphinx -E -W --keep-going -b html docs docs/_build/html`. Tests drive the
`portula` CLI with stub hosts, a stub quota command, and a private tmux server per
test, and stop everything they start. `tests/conftest.py` gives each test its own `HOME`
and `XDG_*` folders and fails a test that touches the real ones or runs a real host. Run the release check from the Git checkout used to build both archives.
It compares members with the Git index. Ordinary files must have mode 0644, executable
files and directories must have mode 0755, and symlinks must retain the indexed target.
Every tracked file of the package must be in the wheel.
Untracked files in the sdist or wheel package (for example, editor backups or bytecode)
fail the check. Generated distribution metadata is allowed.
The wheel check installs the built wheel without its dependencies in a clean virtual
environment and smoke-tests the CLI there: every command but `portula tui` must work
with the standard library alone, and `portula tui` must say that it needs Textual.
`portula tui` itself is tested headless through Textual's pilot (`tests/test_tui.py`); the plugin check runs
the Claude Code and Antigravity validators without installing anything.

### Windows

The **Windows** workflow runs on GitHub-hosted `windows-latest` for pull requests
and pushes to `main`. Open the PR's **Checks** tab and select the suite and native
checks for Python 3.11 and 3.15, the minimum supported and latest stable Python
versions. The Windows Server 2025 runner uses Python 3.11.9 and 3.15.3.
Setup logs the resolved Python and Windows versions, architecture, and
the pinned Zellij release (0.46.2). In **Run the test suite**, look for
`test_the_old_workstream_option_is_gone[coord]`, the companion and quota
preflight cases, and the no-state assertions for read-only commands. Only
the coordinator cases that need the POSIX tmux fixture carry its skip marker.
The suite checks tmux session names, socket names and status formatting on Windows.
It checks all three ordinary supervisor exits and skips the two rows that expect
negative POSIX signal statuses. In the native lifecycle check, the Zellij listing
must contain the exact session name before release and omit it after release.
An unexpected listing error fails the check.
The managed session-start hooks, conversation-resume loops, and standard-library
`org events` and `org audit` checks use the wheel venv's isolated interpreter
(`python -I`). The resume loop uses `-X utf8` so the test can read its status
messages over a pipe in isolated mode. Pytest prints a reason for each skip and
an issue number for each expected failure. A known failure passing is an error because its
marker is strict. Investigate either kind of unexpected result before independent review.
`agc land` remains the landing gate and the only way to merge.

To run the same checks from a clean checkout, put Git and the Python version you
want to test on `PATH` and start an x64 PowerShell 7 session. Use an administrator
session for the disposable second-account permissions check. The setup script
verifies the published Zellij 0.46.2 archive and executable hashes, builds the wheel
and sdist, and installs the wheel into a fresh virtual environment.

```powershell
'PORTULA_ROLE','PORTULA_PARENT_NODE','PORTULA_PROJECT','PORTULA_LABEL' |
    ForEach-Object { Remove-Item "Env:$_" -ErrorAction SilentlyContinue }
$root = Join-Path $env:TEMP ("portula-win-" + [guid]::NewGuid().ToString('N'))
$env:PORTULA_WINDOWS_TEST_ROOT = $root
$env:PORTULA_STATE_DIR = Join-Path $root 'state'
$env:PYTHONUTF8 = '1'
./scripts/setup-windows-tests.ps1 -TestRoot $root
$python = Join-Path $root 'venv/Scripts/python.exe'
& $python scripts/verify-wheel.py
& $python scripts/run-windows-tests.py --group-owner -rA -o pythonpath= --basetemp "$root/e" tests/test_windows_native.py -k inherited_token_owner
& $python scripts/run-windows-tests.py -ra -o pythonpath= --basetemp "$root/n" tests/test_windows_native.py -k "not inherited_token_owner"
& $python scripts/run-windows-tests.py -v -ra --tb=short -o pythonpath= --basetemp "$root/p" --ignore=tests/test_windows_native.py tests
```

The group-owner check sets the test process token's default owner to the
Administrators group and verifies that a fresh SQLite file receives that owner
before exercising [#105](https://github.com/xu-hao/portula/issues/105).
The other pytest invocations set the default owner to the current user's SID,
the identifier used for ownership in a standard Windows session. The coordinator
and its stand-ins use disposable state. The stand-ins stop their children if
startup fails before the test receives their PIDs. The permissions check removes
its temporary account even if creation times out. Remove the disposable test
directory after the checks finish.
The workflow uses a read-only repository token and publishes the job logs without
uploading test artifacts.

The package check uses a second clean venv to verify the standard-library-only CLI.
It reports the POSIX sdist suite and tmux smoke check as skipped on Windows, where
it checks that a broken `zellij.exe` is refused before state creation. Git for Windows
can check out `CLAUDE.md` as a plain file containing `AGENTS.md` when `core.symlinks`
is false. In that checkout the sdist must store a regular file containing exactly
`AGENTS.md`. With a symlink checkout the sdist must store a symlink to
`AGENTS.md`. The suite verifies the expected archive type and rejects wrong
link targets. Build release archives on Linux to retain executable mode bits.

This change exercised Linux and Windows. macOS verification remains open.
The Windows jobs leave physical key delivery, desktop rendering and resizing,
real interactive hosts, file-sync reparse points, live Claude Code and Antigravity
plugin validators, and the Linux landing gate to separate checks.
See [the Windows report](windows-and-mux-backend.md#what-still-needs-a-run-on-windows).

## Land

Review the diff, keep build output untracked, and open a pull request containing
`Closes #N`. Releases and PyPI uploads need explicit owner approval.
