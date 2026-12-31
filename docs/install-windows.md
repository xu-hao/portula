# Install on Windows

For Linux, see the [Linux guide](install-linux.md).

Use a normal PowerShell window opened without “Run as administrator”. Claude Code and Codex inherit administrator rights from an elevated window, and portula may refuse its state files with “belongs to another user”.

No step in this guide has been run on Windows; commands and behavior require a Windows test.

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

Install at least one supported host using its native Windows installation instructions. Choose [Codex](https://developers.openai.com/codex/cli/), [Claude Code](https://code.claude.com/docs/en/setup), or [Antigravity](https://antigravity.google/docs/install/?tab=cli). Put its native `.exe` on PATH. A command shim alone is insufficient. The minimum Codex release for this workflow is unverified and still needs confirmation.

### Commands

```powershell
Get-Command codex.exe
# For Claude Code: Get-Command claude.exe
# For Antigravity: Get-Command agy.exe
```

### Expected result

The path to the selected native executable appears. The examples below use Codex. Step 7 has commands for each host.

## 5. agroute and howhard

### Purpose

Both CLIs are required for every coordinator launch. The first Windows-capable releases of agroute (`<AGROUTE_WINDOWS_VERSION>`) and howhard (`<HOWHARD_WINDOWS_VERSION>`) still need confirmation. Agroute 0.20.0 and howhard 7.3.3 lack Windows support. Once the versions are confirmed, follow the [agroute](https://github.com/xu-hao/agroute) and [howhard](https://github.com/xu-hao/howhard) instructions to install the Windows-capable releases and their host skills.

### Commands

```powershell
Get-Command agr, howhard
```

### Expected result

Both commands show paths. Portfolio routing also requires both installed skills in the host and a project Git checkout.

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

Run the commands for the host you chose in step 4. For Claude Code or Antigravity, use the step 5 links for the companion skills.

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
claude.exe plugin marketplace add xu-hao/portula
claude.exe plugin install portula@portula
```

**Antigravity**

```powershell
agy.exe plugin install https://github.com/xu-hao/portula
```

### Expected result

The host reports that portula is installed. In Codex, open `/hooks` and approve the plugin hook so portula can discover the coordinator's role and resume its conversation.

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

## 9. First coordinator

### Purpose

Start the global portfolio coordinator in any working directory.

### Commands

If you chose Claude Code or Antigravity, use `--host claude` or `--host agy` in the command below.

```powershell
portula coord --host codex
```

### Expected result

A Zellij session opens with your host and a portula status bar. Ask it to coordinate a project.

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

Use the host you selected in step 9.

```powershell
portula coord --host codex
```

### Expected result

If `state: <path> belongs to another user` appears, close elevated windows, use the account that owns the state and inspect its ownership; do not delete state without a backup. If Zellij is missing or rejected, check its version and PATH. See [native Windows](cli.md#native-windows).
