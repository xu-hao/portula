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

**Optional: choose how Claude Code receives messages from your sessions**

Cross-session messaging requires Claude Code 2.1.224 or later on Linux and
macOS. This is an optional Claude Code user preference. If you use Claude Code
for the portfolio chat, setting `crossSessionInbound` to `accept` delivers
messages from your other Claude Code sessions without asking you to review
each one.
The user setting applies to every Claude Code session that reads it; it is not
limited to portula. A delivered message is still not your approval of a
permission request or an action. Portula never changes this setting.

**Setup**

In Claude Code 2.1.232 or later, open `/config`, choose **Messages from your
other sessions**, and select **Accept**. Claude Code saves this choice to your
user settings. This `/config` row is available from 2.1.232; cross-session
messaging itself requires 2.1.224 on Linux and macOS. Alternatively, merge
this key into the JSON object in `~/.claude/settings.json`, preserving any
other settings already in the file. For example, change an existing file
from:

```json
{
  "theme": "dark"
}
```

to:

```json
{
  "theme": "dark",
  "crossSessionInbound": "accept"
}
```

To check it, reopen `/config` and confirm **Messages from your other sessions**
shows **Accept**, or inspect the `crossSessionInbound` value in your user
settings. Project settings cannot make this choice less restrictive than a
higher-precedence user or managed setting.

If you prefer to review held messages, keep the existing review behavior and
use `/config` → **Dialog expiry** (Claude Code 2.1.232 or later) to choose a
longer deadline, such as **10m** or **Never**. The default is five minutes. The
deadline applies to the approval dialog for a message held by Claude Code's
permission-mode rules. A message explicitly set to `hold` remains undelivered
until an `accept` value later applies. This changes only Claude Code's
behavior.

The setting described here is specific to Claude Code. We found no official
Codex or Antigravity documentation for an equivalent inbound cross-session
message review setting, so this guide makes no claim about their behavior. For
Claude Code's platform requirements and setting precedence, see the
[cross-session messaging guide](https://code.claude.com/docs/en/cross-session-messaging)
and [settings reference](https://code.claude.com/docs/en/settings-reference).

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

**A Claude Code coordinator message was held or expired**

Claude Code 2.1.358 showed these notices for a message from a detached
coordinator running with bypassed permission prompts:

> Held peer message — … not delivered to Claude (1 held). The sending session's permission mode class doesn't match this session's. Review it below, or set "crossSessionInbound" to "accept".
>
> A held message was dropped because nobody answered in time. To wait longer, change "Dialog expiry" in /config.

These exact notice lines are an owner observation from Claude Code 2.1.358;
other versions may word them differently. The first says Claude Code held the
message for review rather than delivering it. The second says its approval
deadline passed and Claude Code dropped it. A cross-session message never
counts as your consent or approves a permission request.

Find the durable question on its owning ticket and check the project row with
`portula org --json`; project coordinators record owner questions on both before
they send an optional wake-up message. To receive messages without review,
choose **Accept** in `/config` → **Messages from your other sessions** (Claude
Code 2.1.232 or later) or merge
`"crossSessionInbound": "accept"` in your user settings. To retain review,
keep the current inbound behavior and increase **Dialog expiry** in `/config`.
Portula does not change either Claude Code setting. See the official
[cross-session messaging guide](https://code.claude.com/docs/en/cross-session-messaging)
for the current delivery rules.
