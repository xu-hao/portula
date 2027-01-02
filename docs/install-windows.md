# Install on Windows

For Linux, see the [Linux guide](install-linux.md).

Use a normal PowerShell window opened without “Run as administrator”. Claude Code and Codex inherit administrator rights from an elevated window, and portula may refuse its state files with “belongs to another user”.

No step was run manually on Windows. [Windows CI](windows-and-mux-backend.md#what-still-needs-a-run-on-windows) exercises wheel installation, Zellij 0.46.2, coordinator launch and reattachment with stand-in hosts. Real hosts, interactive keys and the complete walkthrough still need a Windows test.

## 1. Python

### Purpose

Python runs portula. Install Python 3.11 or newer from [python.org](https://www.python.org/downloads/windows/), including pip and the Python launcher.

### Commands

```powershell
py --version
py -m pip --version
```

### Expected result

Both commands print versions; Python must be 3.11 or newer.

## 2. Git

### Purpose

Git is needed for project checkouts and plugin installation. Install [Git for Windows](https://git-scm.com/install/windows).

### Commands

```powershell
git --version
```

### Expected result

Git prints its version. Restart PowerShell if Git is not on PATH.

## 3. Terminal multiplexer

### Purpose

Zellij keeps the coordinator running when you detach. Install the native Windows release from [Zellij’s installation instructions](https://zellij.dev/documentation/installation). Version 0.44.0 is the first supported release; 0.46.0 is excluded.

### Commands

```powershell
Get-Command zellij.exe
zellij.exe --version
```

### Expected result

The executable path and a version of 0.44.0 or newer except 0.46.0 appear. Restart PowerShell if necessary.

## 4. Host

### Purpose

Install at least one supported host using its native Windows installation instructions. Choose [Codex](https://developers.openai.com/codex/cli/), [Claude Code](https://code.claude.com/docs/en/setup), or [Antigravity](https://antigravity.google/docs/install/?tab=cli). Put its native `.exe` on PATH. A command shim alone is insufficient. [Codex CLI 0.20.0](https://github.com/openai/codex/releases/tag/rust-v0.20.0) first shipped a native Windows x64 executable. Step 7 requires [Codex CLI 0.131.0](https://github.com/openai/codex/blob/rust-v0.131.0/codex-rs/cli/src/plugin_cmd.rs) or newer, the first stable version with `plugin add`. Install the current release.

### Commands

```powershell
Get-Command codex.exe
codex.exe plugin marketplace add --help
codex.exe plugin add --help
# For Claude Code: Get-Command claude.exe
# For Antigravity: Get-Command agy.exe
```

### Expected result

The path to the selected native executable appears. For Codex, both plugin commands print usage instructions. The examples below use Codex. Step 7 has commands for each host.

## 5. agroute and howhard

### Purpose

Both CLIs are required for every coordinator launch. Native Windows support starts with [agroute 0.21.0](https://github.com/xu-hao/agroute/releases/tag/v0.21.0) and [howhard 7.4.0](https://github.com/xu-hao/howhard/releases/tag/v7.4.0). Install [uv](https://docs.astral.sh/uv/getting-started/installation/) and restart PowerShell.

### Commands

```powershell
uv tool install "agroute>=0.21.0"
uv tool install "howhard>=7.4.0"
uv tool update-shell
# Open a fresh PowerShell window before continuing.
Get-Command agr.exe, howhard.exe
agr.exe --version
howhard.exe --version
```

### Expected result

Check both paths and versions. Portfolio routing also requires both installed skills in the host and a project Git checkout.

## 6. portula

### Purpose

Install portula and its dependencies in a user environment. A virtual environment avoids conflicting with other Python packages. Native Windows support is currently unreleased; the latest published portula release does not contain it. Install from the repository until a Windows-capable release is published.

### Commands

```powershell
py -m venv "$HOME\.venvs\portula"
& "$HOME\.venvs\portula\Scripts\python.exe" -m pip install "git+https://github.com/xu-hao/portula.git"
$env:Path = "$HOME\.venvs\portula\Scripts;$env:Path"
portula --version
```

### Expected result

The command prints the installed portula version. Add the environment’s Scripts directory to your user PATH for future sessions.

## 7. Plugin

### Purpose

The portula plugin supplies the coordinator skills and session-start integration. Portfolio routing also uses the agroute and howhard skills from step 5.

### Commands

Run the commands for the host you chose in step 4.

**Codex**

```powershell
codex.exe plugin marketplace add xu-hao/agroute
codex.exe plugin add agroute@agroute
codex.exe plugin marketplace add xu-hao/howhard
codex.exe plugin add howhard@howhard
codex.exe plugin marketplace add xu-hao/portula
codex.exe plugin add portula@portula
```

**Claude Code**

```powershell
claude.exe plugin marketplace add xu-hao/agroute
claude.exe plugin install agroute@agroute
claude.exe plugin marketplace add xu-hao/howhard
claude.exe plugin install howhard@howhard
claude.exe plugin marketplace add xu-hao/portula
claude.exe plugin install portula@portula
```

**Antigravity**

```powershell
agy.exe plugin install https://github.com/xu-hao/agroute
agy.exe plugin install https://github.com/xu-hao/howhard
agy.exe plugin install https://github.com/xu-hao/portula
```

### Expected result

The host reports that portula is installed. For Codex, sign in as described in step 8, then start `codex.exe`, open `/hooks` and approve the plugin hook so portula can discover the coordinator's role and resume its conversation.

Until Codex trusts the hook, portula cannot record the coordinator conversation ID. If the host exits, choose the coordinator conversation in the resume picker on reattach. Once the hook records its ID, later attaches resume it directly. See [conversation recovery](baton-protocol.md#recovering-the-coordinators-conversation).

## 8. Sign in to the host

### Purpose

The host needs an authenticated account before it can open a coordinator.

### Commands

For Codex, run the command below. For Claude Code or Antigravity, follow the sign-in instructions from step 4.

```powershell
codex.exe login
```

### Expected result

Complete the host’s sign-in prompts.

**Optional: choose how Claude Code receives messages from your sessions**

Cross-session messaging requires Claude Code 2.1.234 or later on native
Windows. This is an optional Claude Code user preference. If you use Claude Code
for the portfolio chat, setting `crossSessionInbound` to `accept` delivers
messages from your other Claude Code sessions without asking you to review
each one.
The user setting applies to every Claude Code session that reads it; it is not
limited to portula. A delivered message is still not your approval of a
permission request or an action. Portula never changes this setting.

**Setup**

In Claude Code 2.1.234 or later on native Windows, open `/config`, choose
**Messages from your other sessions**, and select **Accept**. Claude Code saves
this choice to your user settings. The `/config` row is available from 2.1.232;
cross-session messaging itself requires 2.1.234 on native Windows.
Alternatively, merge this key into the JSON object in
`%USERPROFILE%\.claude\settings.json`, preserving any other settings
already in the file. For example, change an existing file from:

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

```powershell
portula coord --host codex
```

### Expected result

A Zellij session opens with your host and the coordinator status in the tab title. Ask it to coordinate a project.

## 10. Detach and return

### Purpose

Detach without stopping the coordinator, then return to it.

### Commands

```powershell
portula attach
```

### Expected result

First press Ctrl+] then d in the coordinator to detach. Run the command in PowerShell to return to the same baton.

## 11. Upgrade

### Purpose

Update portula in its environment. Update the host, companions and plugin separately using their own instructions.

### Commands

```powershell
& "$HOME\.venvs\portula\Scripts\python.exe" -m pip install --upgrade --force-reinstall "git+https://github.com/xu-hao/portula.git"
portula --version
```

### Expected result

The installed version is printed.

## 12. Uninstall

### Purpose

Remove portula when no longer needed. State and optional configuration are separate and are retained until you remove them yourself.

### Commands

```powershell
& "$HOME\.venvs\portula\Scripts\python.exe" -m pip uninstall portula
```

### Expected result

pip confirms removal. The default state is `%LOCALAPPDATA%\portula`; optional configuration is `%APPDATA%\portula\portula.toml`. Remove those only if you no longer need them. Uninstall plugins and companions separately.

## 13. Troubleshooting

### Purpose

Resolve missing prerequisites or unsafe state ownership before trying again.

### Commands

Before uninstalling, use the host you selected in step 9.

```powershell
portula coord --host codex
```

### Expected result

If `state: <path> belongs to another user` appears, close elevated windows, use the account that owns the state and inspect its ownership; do not delete state without a backup. If Zellij is missing or rejected, check its version and PATH. See [native Windows](cli.md#native-windows).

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
Code 2.1.234 or later on native Windows) or merge
`"crossSessionInbound": "accept"` in your user settings. To retain review,
keep the current inbound behavior and increase **Dialog expiry** in `/config`.
Portula does not change either Claude Code setting. See the official
[cross-session messaging guide](https://code.claude.com/docs/en/cross-session-messaging)
for the current delivery rules.
