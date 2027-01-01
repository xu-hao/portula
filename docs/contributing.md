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
The gate was tested on Linux only and has not been run on macOS or Windows.
Put Python 3.11 or newer on `PATH`. The gate uses `python` when available and
falls back to `python3` for every gate step when `python` is absent.
`tmux` must be on `PATH`. The landing host also needs `claude` and `agy` on `PATH`
for native plugin validation. The checks validate local files without installing
the plugin or calling a live agent. Run:

```sh
agc run --label "portula full check" -- bash scripts/check
```

`agc run --label "Check portula" -- bash scripts/check` can run on an overflow pool.
`.agcoord/overflow.json` and `.agcoord/Dockerfile` declare a Python 3.12 toolchain image
with `git`, `procps`, `tmux`, and the `test` and `docs` extras running as non-root user
`runner`. The wheel and sdist verifier supports source copies without `.git`.

On POSIX, `scripts/check-plugins.py` searches nonempty `PATH` entries in order.
Relative entries resolve from the checkout root. It skips directories it cannot
resolve and excludes directories and executable targets inside the checkout tree
by filesystem identity, including alternate spellings. An empty or unset
`PATH` supplies no candidates. Before running a POSIX validator, the checker
removes unresolvable entries such as symlink loops from the launcher's `PATH`
and preserves the order of the remaining entries. On Windows, relative entries
such as `bin` resolve from the checkout root. On both platforms the check runs
validators from the checkout root and displays their logical names (`claude`
and `agy`).

By default, if a validator is missing, the plugin check verifies manifest JSON
and skill files and reports which host checks it skipped. With an empty or unset
POSIX `PATH`, it skips both host checks. The local gate configured in `[gate]` in
`agcoord.toml` passes `--require-host-validators` to `scripts/check` for `agc full`
and `agc land`. In this mode the plugin check fails and names every missing validator.

For standalone Sphinx and build runs on an overflow pool, put output under `/tmp`,
for example with `python3 -m sphinx -E -W --keep-going -b html docs /tmp/docs-html` or
`python3 -m build --no-isolation -o /tmp/dist`. Use `python` in these examples if that
is how your interpreter is installed.

The check runs pytest with `-q`, builds the distributions, runs `scripts/verify-wheel.py`
and `scripts/check-plugins.py`, and runs Sphinx with `-E -W --keep-going -b html`. Sphinx writes
to `docs/_build/html` when the docs directory is writable. With read-only docs on an
overflow pool, the gate builds in a temporary directory and removes it afterward. Tests drive the
`portula` CLI with stub hosts, a stub quota command, and a private tmux server per
test, and stop everything they start. `tests/conftest.py` gives each test its own `HOME`
and `XDG_*` folders and fails a test that touches the real ones or runs a real host.
Run the verifier from the same source tree used to build both archives. For release
checks, use a Git checkout so the verifier can compare archive members with the index.
It requires every tracked package file in the wheel and rejects untracked archive
members. Ordinary files must have mode 0644, executable files and directories must
have mode 0755, and symlinks must retain the indexed target.

In a copy without `.git`, the verifier inventories `src/portula/`, the directories explicitly
included by Flit for the sdist, and the shipped top-level paths. Other files under `src/`
are outside that inventory. Before reading package files, it rejects a symlink at
`src` or `src/portula`; directory symlinks elsewhere are recorded without descending.
It ignores generated caches, bytecode, and the Sphinx
build directory and fails if it cannot traverse an inventoried directory. It checks
for missing and unexpected archive members and compares modes and symlink targets
with what is present in the copy. A file within the packaged directories added to
or lost from both the copy and the archives is invisible to this comparison unless
it is explicitly required. The copy also cannot reveal executable bits or link
targets changed before the build. Both modes allow generated distribution metadata
such as `PKG-INFO`.

The wheel check installs the built wheel without its dependencies in a clean virtual
environment and smoke-tests the CLI there: every command but `portula tui` must work
with the standard library alone, and `portula tui` must say that it needs Textual.
`portula tui` itself is tested headless through Textual's pilot (`tests/test_tui.py`).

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
link targets. The Linux sdist suite requires symlink support and a real `CLAUDE.md`
symlink. With `core.symlinks=false`, it exits 1 at `scripts/verify-wheel.py:336`.
Build release archives on Linux to retain executable mode bits.

The Windows suite uses stand-ins for `claude.exe` and `agy.exe`. It launches the
plugin check from outside the checkout with `PATH=bin` and verifies that the
checkout's `bin/claude.exe` runs. It also checks that a `.cmd` shim alone does
not qualify, since `cmd.exe` would interpret characters in the checkout's path.
The POSIX lookup and launcher-environment cases run on Linux and skip Windows. The macOS lookup was
reviewed by inspection and a Linux alias test; it was not run on macOS.

The Windows jobs leave physical key delivery, desktop rendering and resizing,
real interactive hosts, file-sync reparse points, live Claude Code and Antigravity
plugin validators, and the Linux landing gate to separate checks.
See [the Windows report](windows-and-mux-backend.md#what-still-needs-a-run-on-windows).

## Land

Review the diff, keep build output untracked, and open a pull request containing
`Closes #N`. Releases and PyPI uploads need explicit owner approval.
