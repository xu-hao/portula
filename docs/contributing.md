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
`tmux` must be on `PATH`. The landing host also needs `claude` and `agy` on `PATH`
for native plugin validation. The checks validate local files without installing
the plugin or calling a live agent. Run:

```sh
bash scripts/check
```

`agc run --label "Check portula" -- bash scripts/check` can run on an overflow pool.
`.agcoord/overflow.json` and `.agcoord/Dockerfile` declare a Python 3.12 toolchain image
with `git`, `procps`, `tmux`, and the `test` and `docs` extras running as non-root user
`runner`. The wheel and sdist verifier supports source copies without `.git`. The
plugin check verifies manifest JSON and skill files when a native validator is absent
and reports which host checks it skipped. It resolves relative `PATH` entries from the
checkout directory and treats an explicitly empty POSIX `PATH` as the checkout
directory. It runs the resolved validators from that directory and displays their
logical host names (`claude` and `agy`), including for Windows executables. The local gate
configured in `[gate]` in `agcoord.toml` passes `--require-host-validators` to
`scripts/check` for `agc full` and `agc land`. The flag makes the plugin check fail
and name any missing validator when `claude` or `agy` is absent.

For standalone Sphinx and build runs on an overflow pool, put output under `/tmp`,
for example with `python -m sphinx -W --keep-going -b html docs /tmp/docs-html` or
`python -m build --no-isolation -o /tmp/dist`.

The check runs `python -m pytest -q`, `python -m build`, `python scripts/verify-wheel.py`,
`python scripts/check-plugins.py`, and Sphinx with `-W --keep-going -b html`. Sphinx writes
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

There is no Windows machine in the gate. The Windows code is tested on Linux through
injected Win32 calls, an injected Zellij command runner, and a `platform` argument
(`tests/test_win32_files.py`, `tests/test_win32_process.py`, and
`tests/test_zellij_backend.py`). Say in the pull request what was not run on Windows.

`scripts/verify-wheel.py` and `scripts/check-plugins.py` have Windows branches of their own.
Their parts are tested on Linux in `tests/test_plugin_package.py`, but the scripts have not
been run on Windows:

- The wheel check uses the virtual environment's `Scripts\python.exe` and
  `Scripts\portula.exe`, and points `LOCALAPPDATA`, `APPDATA`, and `USERPROFILE` at a
  temporary folder.
- It skips the suite of the unpacked sdist and the coordinator smoke test, which need POSIX
  and tmux, and says so. In their place it checks that `portula coord` refuses a broken
  `zellij.exe` without creating state.
- Git for Windows usually has `core.symlinks` set to `false` and then writes the link
  `CLAUDE.md` as a file containing `AGENTS.md`. The sdist check accepts exactly that file
  where Git has this setting, and still requires the link everywhere else. The full check on
  Linux or macOS needs real symlinks (`core.symlinks` not set to `false`): the suite of the
  unpacked sdist requires `CLAUDE.md` to have the content of `AGENTS.md`. An sdist built on
  Windows cannot mark `scripts/check` as executable, so build releases on Linux.
- Native plugin validation uses `claude.exe` and `agy.exe` on Windows. The check skips
  native validation for a `.cmd` shim because `cmd.exe` would interpret characters in
  the checkout's path.

## Land

Review the diff, keep build output untracked, and open a pull request containing
`Closes #N`. Releases and PyPI uploads need explicit owner approval.
