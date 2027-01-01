# Install on Linux

For Windows, see the [Windows guide](install-windows.md).

The isolated Linux walkthrough used a test host for coordinator checks. Interactive plugin approval and account sign-in require your own host.

## 1. Python

### Purpose

Python runs portula. Install Python 3.11 or newer and pip using your distribution’s package manager.

### Commands

```sh
python3 --version
python3 -m pip --version
```

### Expected result

Both commands print versions; Python must be 3.11 or newer.

## 2. Git

### Purpose

Git is needed for project checkouts and plugin installation.

### Commands

```sh
git --version
```

### Expected result

Git prints its version. If missing, install Git with your distribution’s package manager.

## 3. Terminal multiplexer

### Purpose

tmux keeps the coordinator running when you detach. Install tmux using your distribution’s package manager.

### Commands

```sh
tmux -V
```

### Expected result

tmux prints its version.

## 4. Host

### Purpose

Install at least one supported host: [Codex](https://developers.openai.com/codex/cli/), [Claude Code](https://code.claude.com/docs/en/setup), or [Antigravity](https://antigravity.google/). Follow its installation instructions.

### Commands

```sh
command -v codex
# For Claude Code: command -v claude
# For Antigravity: command -v agy
```

### Expected result

The path to the selected host appears. The examples below use Codex. Step 7 has commands for each host.

## 5. agroute and howhard

### Purpose

Both CLIs are required for every coordinator launch. Install [uv](https://docs.astral.sh/uv/getting-started/installation/) first, then install the tools and enable their skills in your host; see the [agroute](https://github.com/xu-hao/agroute) and [howhard](https://github.com/xu-hao/howhard) installation instructions.

### Commands

```sh
uv tool install agroute
uv tool install howhard
command -v agr
command -v howhard
```

### Expected result

Both commands print paths. Portfolio routing also requires both installed skills in the host and a project Git checkout.

## 6. portula

### Purpose

Install portula and its dependencies in a user environment. A virtual environment avoids conflicting with system Python packages.

### Commands

```sh
python3 -m venv ~/.venvs/portula
~/.venvs/portula/bin/python -m pip install portula
export PATH="$HOME/.venvs/portula/bin:$PATH"
portula --version
```

### Expected result

The command prints the installed portula version. Add the environment’s bin directory to your shell PATH for future sessions.

## 7. Plugin

### Purpose

The portula plugin supplies the coordinator skills and session-start integration. Portfolio routing also uses the agroute and howhard skills from step 5.

### Commands

Run the commands for the host you chose in step 4.

**Codex**

```sh
codex plugin marketplace add xu-hao/agroute
codex plugin add agroute@agroute
codex plugin marketplace add xu-hao/howhard
codex plugin add howhard@howhard
codex plugin marketplace add xu-hao/portula
codex plugin add portula@portula
```

**Claude Code**

```sh
claude plugin marketplace add xu-hao/agroute
claude plugin install agroute@agroute
claude plugin marketplace add xu-hao/howhard
claude plugin install howhard@howhard
claude plugin marketplace add xu-hao/portula
claude plugin install portula@portula
```

**Antigravity**

```sh
agy plugin install https://github.com/xu-hao/agroute
agy plugin install https://github.com/xu-hao/howhard
agy plugin install https://github.com/xu-hao/portula
```

### Expected result

The host reports that portula is installed. For Codex, sign in as described in step 8, then start `codex`, open `/hooks` and approve the plugin hook so portula can discover the coordinator's role and resume its conversation.

Until Codex trusts the hook, portula cannot record the coordinator conversation ID. If the host exits, choose the coordinator conversation in the resume picker on reattach. Once the hook records its ID, later attaches resume it directly. See [conversation recovery](baton-protocol.md#recovering-the-coordinators-conversation).

## 8. Sign in to the host

### Purpose

The host needs an authenticated account before it can open a coordinator.

### Commands

For Codex, run the command below. For Claude Code or Antigravity, follow the sign-in instructions from step 4.

```sh
codex login
```

### Expected result

Complete the host’s sign-in prompts.

## 9. First coordinator

### Purpose

Start the global portfolio coordinator in any working directory.

### Commands

If you chose Claude Code or Antigravity, use `--host claude` or `--host agy` in the command below.

```sh
portula coord --host codex
```

### Expected result

A tmux session opens with your host and a portula status bar. Ask it to coordinate a project.

## 10. Detach and return

### Purpose

Detach without stopping the coordinator, then return to it.

### Commands

```sh
portula attach
```

### Expected result

First press Ctrl+] then d in the coordinator to detach. Run the command in your shell to return to the same baton.

## 11. Upgrade

### Purpose

Update portula in its environment. Update the host, companions and plugin separately using their own instructions.

### Commands

```sh
~/.venvs/portula/bin/python -m pip install --upgrade portula
portula --version
```

### Expected result

The installed version is printed. Activate the same virtual environment or use its Python when upgrading.

## 12. Uninstall

### Purpose

Remove portula when no longer needed. State and optional configuration are separate and are retained until you remove them yourself.

### Commands

```sh
~/.venvs/portula/bin/python -m pip uninstall portula
```

### Expected result

pip confirms removal. The default state is `${XDG_STATE_HOME:-~/.local/state}/portula`; optional configuration is `${XDG_CONFIG_HOME:-~/.config}/portula/portula.toml`. Remove those only if you no longer need them. Uninstall plugins and companions separately.

## 13. Troubleshooting

### Purpose

Resolve missing prerequisites or unsafe state ownership before trying again.

### Commands

Before uninstalling, use the host you selected in step 9.

```sh
portula coord --host codex
```

### Expected result

If you see `coord: tmux is required but was not found on PATH`, install tmux. If `state: <path> belongs to another user` appears, use the owning account and inspect the state path’s ownership; do not delete state without a backup. See [CLI reference](cli.md).
