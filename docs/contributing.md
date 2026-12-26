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

`tmux`, `claude`, and `agy` must be on `PATH`. The checks validate local files; they
do not install the plugin or call a live agent. Run:

```sh
bash scripts/check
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
`python -m sphinx -W --keep-going -b html docs docs/_build/html`. Tests drive the
`portula` CLI with stub hosts, a stub quota command, and a private tmux server per
test, and stop everything they start. `tests/conftest.py` gives each test its own `HOME`
and `XDG_*` folders and fails a test that touches the real ones or runs a real host. Run the release check from the Git checkout used to build both archives.
It compares members with the Git index. Ordinary files must have mode 0644, executable
files and directories must have mode 0755, and symlinks must retain the indexed target.
Untracked files in the sdist or wheel package (for example, editor backups or bytecode)
fail the check. Generated distribution metadata is allowed.
The wheel check installs the built wheel without its dependencies in a clean virtual
environment and smoke-tests the CLI there: every command but `portula tui` must work
with the standard library alone, and `portula tui` must say that it needs Textual.
`portula tui` itself is tested headless through Textual's pilot (`tests/test_tui.py`); the plugin check runs
the Claude Code and Antigravity validators without installing anything.

## Land

Review the diff, keep build output untracked, and open a pull request containing
`Closes #N`. Releases and PyPI uploads need explicit owner approval.
