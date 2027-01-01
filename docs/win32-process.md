# Windows process identity and launch origin

The objective is to minimize false process-ancestry and coordinator-origin claims:
an unreadable identity must grant zero `launched` classifications. The cost is
incomplete results: access denial may produce `False`, `[]`, or `unknown` even for
a running process. These are conservative observations, not proof that a process
never existed. No measured false-positive rate is claimed.

The implementation lives in `src/portula/process.py`. Windows uses only Python's
standard library and `ctypes`, Python's interface to native DLL functions. Linux
and macOS keep the existing `/proc` implementation, including its behavior when
`/proc` is unavailable. Besides process inspection, this report covers the Windows
job object that bounds a supervised host and its children. [Native Windows](cli.md#native-windows)
describes how `portula coord` runs there and its other known limits.

The process-inspection examples below have deterministic injected tests. Native
Windows job behavior also has integration coverage: GitHub Actions run
`53099983797`, associated with PR head `9a48f4c723765c36a1169994fa6985d07a3f2d24`,
passed native jobs `164430588227` (Windows / Python 3.11) and `164430588193`
(Windows / Python 3.15). Those jobs checked out PR merge commit
`df95ac82dffef99e64e14d69bf17f3088015b103` and each ran
`test_supervisor_spares_a_detached_worker_while_its_launcher_is_alive`; each
verified normal host-job assignment, termination, and survival of the detached
stand-in. That run predates the cleanup-failure changes in this revision. It did
not exercise nested-job assignment refusal, a failing `TerminateJobObject`,
breakaway under an outer job's restrictions, or a Windows detached CLI launch.
The follow-up Actions run `53105438558` is associated with fixed code head
`8d63f4c59032874111e1917847cc43b78f6cde04` and checked out merge commit
`d00484a5378d123111869d6a7d35b930666f3c74`. Its native jobs `164447471608`
(Windows / Python 3.11) and `164447471303` (Windows / Python 3.15) passed the
detached-worker regression. Its suite jobs `164447471615` and `164447471659`
passed both injected cleanup tests on Windows and each reported 1,396 passed,
357 skipped. Those tests inject API-shaped failures; they do not induce a real
Windows nested-job refusal or native `TerminateJobObject` failure.

Assumptions:

1. The OS returns accurate process handles and creation times. A **PID** is a
   reusable numeric identifier: PID 200 can refer to a different process after
   its original owner exits. A handle refers to one process object instead.
2. A genuine parent was created no later than its child. Equal timestamps are
   allowed; time 30 for both processes passes the ordering check.
3. PEB inspection is available only for matching x86 or x64 inspector/target
   architectures, confirmed by `IsWow64Process2`. A 64-bit inspector reading a
   32-bit target returns `[]` rather than interpreting the wrong offsets.
4. The observed chain contains the coordinator loop and recognizable host
   processes. Inherited `PORTULA_*` values alone provide no evidence.
5. A supervised Windows host is assigned to its job before its suspended primary
   thread resumes. Children inherit that job unless their creator asks for
   `CREATE_BREAKAWAY_FROM_JOB` and the surrounding job policy permits it.

## From one handle to one parent edge

`is_pid_alive` rejects booleans, non-integers, non-positive numbers, and numbers
larger than an unsigned Windows DWORD (a 32-bit value). It opens a process with
query and synchronization rights and calls `WaitForSingleObject(handle, 0)`.
The zero timeout makes the check nonblocking. Only `WAIT_TIMEOUT` (258), followed
by a successful `GetExitCodeProcess` reporting `STILL_ACTIVE` (259), counts as
live. An exited process whose chosen exit code happens to be 259 stays dead.
Every successful open has a `CloseHandle`, including failure paths.

`ancestor_pids` takes one Toolhelp process snapshot with
`CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS)`, then enumerates
`Process32FirstW`/`Process32NextW`. A partial enumeration is discarded. A
**parent map** maps each observed child PID to its recorded parent: for example,
`300 → 200 → 100 → 0`. Unlike Unix PID 1, parent zero marks the Windows root.

For each traversed PID, `GetProcessTimes` supplies its creation **FILETIME**, a
64-bit count of 100-nanosecond ticks. The native API supplies two 32-bit words;
the implementation shifts the high word by 32 bits and combines it with the low
word. The worked examples below use synthetic positive tick values, as the tests
do, rather than calendar timestamps.

Start with the smallest parent edge: child 300 has time 30 and parent 200 has
time 20. Since 20 ≤ 30, the edge can be followed. If the recorded parent PID
has been recycled and its current owner has time 31, 31 > 30 and the edge must
not be followed. Looking up only the PID would incorrectly accept that edge.

The starting process is timed before the snapshot and again during the walk.
Each accepted identity is checked again after the walk. If a creation time
changes or becomes unreadable, that PID and everything above it are removed.
A set of visited PIDs prevents cycles. `max_depth` defaults to 64 and counts
returned PIDs, including the starting PID; invalid or non-positive depths return
an empty list.

| Snapshot and creation times | Returned PIDs | Reason |
| --- | --- | --- |
| `300:30 → 200:20 → 100:10 → 0` | `[300, 200, 100]` | Verified chain |
| Same chain, `max_depth=2` | `[300, 200]` | Bounded walk |
| `300:30 → 200:31` | `[300]` | Parent newer than child; must not follow |
| `300:30 → 200:30 → 100:10 → 0` | `[300, 200, 100]` | Equal timestamps allowed |
| Parent 200 changes from 20 to 21 on the final check | `[300]` | PID reuse during observation |
| `300:30 → 200:20 → 300` | `[300, 200]` | Cycle guard |
| No readable snapshot or starting process | `[]` | Cold start with no evidence |

## Reading argv without guessing

An **executable image** is the program loaded by the OS, such as
`C:\bin\codex.exe`. `win32_process_executable` obtains its full path with
`QueryFullProcessImageNameW`, growing a bounded buffer when necessary.

`process_argv` dynamically looks up `NtQueryInformationProcess` in `ntdll.dll`.
`ProcessBasicInformation` provides a **PEB**, the process environment block:
OS-maintained process information containing a pointer to process parameters.
`ReadProcessMemory` reads that PEB and the parameters' `CommandLine` descriptor.
For an 8-byte pointer the relevant offsets are 32 and 112 bytes; for a 4-byte
pointer they are 16 and 64. Fixed-width ctypes fields preserve Windows layouts
in tests running on Unix as well.

The command-line **UNICODE_STRING** descriptor stores byte lengths and a buffer
address, not a Python string. Its length must be positive, even, no greater than
its even maximum, and bounded by 65,534 bytes. Addresses must be nonzero,
properly aligned, and must not overflow the native pointer range. Reads must
return exactly the requested byte count. A descriptor re-read rejects concurrent
pointer or length changes; another handle wait rejects an observed exit.

UTF-16 encodes some characters as a **surrogate pair**, two 16-bit units for one
character: `λ😀` uses 3 units and 6 bytes. Strict UTF-16 decoding rejects unpaired
surrogates and embedded NULs. The reader uses the explicit length; a remote NUL
terminator is not required. It never scans unbounded remote memory.

`CommandLineToArgvW` parses the validated string using Windows quoting rules,
and `LocalFree` releases its allocation. An empty command line is rejected
before parsing because that API would otherwise substitute the inspector's own
executable. Failed, short, denied, unsupported, or racing reads return `[]`.

## Deriving the launch-origin decision

Windows classification starts from the current process, so a recycled parent PID
cannot be accepted merely because `os.getppid()` still names it. The same bounded
walk verifies the process chain, then examines each ancestor's command line,
image, and still-matching creation time. It never reads environment claims or
POSIX foreground process groups.

The first `_coord-run --name <name>` (also the older `--workstream` spelling)
in the verified chain establishes the baton. Below it, native `codex.exe`,
`claude.exe`, and `agy.exe` images identify hosts case-insensitively. Known Node
and Python interpreters running a correspondingly named script also count.
For example, `node.exe C:\npm\codex.js` counts as one observed host.

| Observed ancestors above current PID 900, created at time 40 | Hosts below named loop | Origin |
| --- | --- | --- |
| `300:30 codex.exe → 200:20 powershell.exe → 100:10 named loop` | 1 | `launched` |
| `300:30 codex.exe → 200:20 claude.exe → 100:10 named loop` | 2 | `nested` |
| Same chain with two `codex.exe` images | 2 | `nested` |
| A complete readable chain with no matching loop, even with inherited env | — | `outside` |
| Named loop immediately above current process, with no host below it | 0 | `outside` |
| An unreadable ancestor, changed PID identity, or incomplete chain without a loop | — | `unknown` |

There is no history or smoothing: a failed observation immediately becomes
`unknown` or a shortened ancestry list. Once access recovers, the next observation
can succeed. Repeated or correlated access failures never accumulate evidence.

## Ending a supervised host job

The supervisor creates one Windows **job object** for a host. A job object is a kernel
container that tracks assigned processes, including descendants after their parent exits.
The objective is to end the outgoing host and every child that belongs to it without
ending a deliberately detached worker. It trades a small amount of startup work and
strict startup ordering for a stable membership boundary; Windows DLL failures stop the
host launch instead of falling back to a parent-PID walk.

The job sets `JOB_OBJECT_LIMIT_BREAKAWAY_OK`, which lets a job member opt out by creating
its child with `CREATE_BREAKAWAY_FROM_JOB`. The host itself starts with
`CREATE_SUSPENDED`, so its primary thread has not executed yet. The supervisor assigns
the process with `AssignProcessToJobObject`, then resumes that primary thread. Without
the suspended start, the host could create a child during the gap before assignment.
At handoff or release, the supervisor calls `TerminateJobObject`: ordinary job members
are ended together, even when a launcher is still alive; a worker explicitly started
with the breakaway flag is outside the job and survives.

| Process | Creation | Job member | Result when the host's job ends |
| --- | --- | --- | --- |
| Host PID 456 | Suspended, assigned, then resumed | Yes | Ended |
| Helper PID 457 | Ordinary child creation | Yes | Ended |
| Worker PID 458 | `CREATE_BREAKAWAY_FROM_JOB` | No | Survives |

This is a three-process example: 2 job members end and 1 breakaway worker remains. The
injected boundary test in `tests/test_win32_process.py` checks this membership and the
assign-before-resume order. A host that exits by itself does not trigger job termination;
closing the supervisor's handle also does not kill job members because the job does not
set `JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE`.

If assignment or resume fails after the suspended process was created, startup cleanup
tries to terminate the job, then uses `Popen.kill()` if the host still appears live, waits,
and checks the process status again. Cleanup exceptions are grouped with the startup
exception. If the final status is still live or cannot be read, the group also says the
host's exit could not be confirmed; `run_host` does not return a clean startup result. A
later exception such as `should_stop` raising uses the active job to end the host before
the original exception is re-raised. The injected boundary tests in
`tests/test_coord_supervisor.py` cover both paths. The Windows suite jobs exercised those
injected failures, but the native `TerminateJobObject` failure itself has not been induced.

The old `terminate_win32_tree(pid)` helper still verifies process identities before
ending a PID tree, but supervised-host cleanup no longer calls it. A live parent walk
cannot find a worker that detached while its launcher remains alive, which is the case
the job boundary fixes.

## Executable lookup and quoting for backends

`resolve_win_executable` searches Windows `PATH` and `PATHEXT` in order, using
Windows path semantics even in injected Linux tests. An explicit directory is
honored without searching `PATH`; empty entries do not implicitly add the current
directory. The default suffix order is `.COM;.EXE;.BAT;.CMD`. An explicit suffix
is preserved. Callers can inject `is_file` for deterministic tests. `find_executable`,
which finds the hosts, `agr`, `howhard`, and a `quota_cmd` given by name, first makes
this search with `.EXE` alone, so `C:\b\claude.exe` wins over `C:\a\claude.cmd` whatever the folder order.
Zellij and Git are searched for as `zellij.exe` and `git.exe` respectively. With 1
`git.exe` in the start folder and 1 `git.exe` in a `PATH` directory, repository
discovery calls the `PATH` executable twice by its absolute path, first for the
common directory and then for the worktree root. If `PATH` contains only `git.cmd`,
portula launches Git 0 times. The lookup trusts the directories the user explicitly
puts in `PATH`. Linux and macOS continue to start Git by name. [Windows process creation](https://learn.microsoft.com/en-us/windows/win32/api/processthreadsapi/nf-processthreadsapi-createprocessw)

`quote_win_cmdline` uses the standard library's Windows CRT quoting rules for
`CreateProcess`: pass a normal executable path in `argv[0]`, and spaces, empty
arguments, quotes, and backslashes in subsequent arguments survive CRT parsing.
It rejects NULs and non-string arguments. Because the CRT treats `argv[0]`
specially, literal quotes inside `argv[0]` do not round-trip the same way. This
is not shell escaping: `.cmd`/`.bat` files require a separate shell invocation,
and neither `cmd.exe` nor PowerShell quoting is supplied here. `is_batch_file` tells
such files; [the multiplexer report](mux-backend.md#host-programs-and-batch-files) says
where portula refuses them.

An allowed quota batch file gets an empty working directory inside `portula-quota` in the
Windows Local AppData known folder. The drive letter must identify the volume root. A substituted drive
pointing into a subdirectory fails this check. Portula compares the current and scratch
directories by filesystem identity, including short names and junction aliases. Portula verifies a fixed local drive, the security of the
scratch root and its ancestors, and that the path sits outside Git checkouts. It refuses UNC
`TEMP` paths because `cmd.exe` can discard a UNC working directory. The
[Windows batch launch report](windows-and-mux-backend.md#when-a-batch-file-is-allowed)
walks through the checks.

## Limits and safeguards

- Toolhelp and creation-time reads are not atomic together. Before/after identity
  checks and parent ordering reject observed reuse, but cannot prove that nothing
  changed between every pair of calls. Windows system-clock changes can also
  violate creation-time ordering; the result is a shorter chain or `unknown`.
- Process security can hide live ancestors. `[]`, `False`, and `unknown` bound the
  resulting claims; no privilege escalation or inherited-env fallback is attempted.
- Internal NT structures may change. Architecture checks, exact reads, strict
  bounds, and optional runtime symbol lookup make known failures return `[]`.
  An unannounced ABI change that still produces plausible data is not detectable
  in every case. ARM64 and cross-architecture PEB reads are unsupported.
- Two host processes may be launcher layers for one session. Without foreground
  groups Windows conservatively returns `nested` in that case, potentially denying
  the actual coordinator a `launched` classification. A single recognized
  interpreter/script process still counts as one host.
- The 64-entry depth bound prevents unbounded walks; a named loop beyond it gives
  `unknown`. Snapshot storage is proportional to the machine's process count;
  there is no independent snapshot-size cap. Image buffers stop at 32,768 wide
  characters, and each remote read is bounded by 65,534 bytes.
- Job assignment can fail when Windows or an enclosing job policy rejects nested
  membership. Portula reports the assignment and any cleanup failures together; if
  the final process check cannot confirm that the suspended host is gone, it reports
  that uncertainty instead of returning a clean startup. A breakaway worker can remain
  in an enclosing job after leaving portula's per-host job, so that outer job can still
  constrain its lifetime or refuse breakaway. The job does not use kill-on-close, so a
  supervisor crash can leave its host running. If `TerminateJobObject` itself fails,
  job members may remain because there is no parent-PID fallback. Nested-job assignment
  refusal, native termination failure, and outer-job breakaway restrictions remain
  untested on Windows.
- The detached CLI launch template is POSIX-only today. No Windows launch path in
  this revision requests `CREATE_BREAKAWAY_FROM_JOB`; the injected test exercises
  the Win32 contract a future deliberate detached launch must use.
- This mechanism repairs accidental identity confusion. A malicious process owned
  by the same user can alter its command line or mimic a host; process inspection
  is not an authentication boundary. Different process runtimes do not affect the
  rule: no elapsed-time estimator or probabilistic model is involved.
- The Windows workflow has exercised Git lookup with a repository-local `git.exe`
  sentinel and a real Git launch from `PATH`. It has also exercised a batch `agr.cmd`
  with a repository-local program sentinel and a private Local AppData scratch
  directory with its ACL on the runner. npm installer shims, real hosts,
  additional profile layouts, substituted drives, and junctions on a real volume
  remain unverified; macOS was not run for this change. Linux tests also inject
  lookup, filesystem security, and process startup. The Windows native jobs listed
  above exercised the normal job path and detached-worker regression. The follow-up
  Windows suite jobs also ran this revision's injected startup-cleanup failures. Native
  nested-job refusal and native `TerminateJobObject` failure remain untested, as do
  outer-job breakaway restrictions and a Windows detached CLI launch.

## Reproduce the examples

`python -m pytest -q tests/test_win32_process.py` verifies the tables, both pointer
layouts, the 6-byte Unicode example, the largest accepted buffer, native DLL-call
arguments, job membership and breakaway, resource cleanup, and failure paths with
deterministic injected data.
The existing process/hook tests retain the Linux behavior checks. These tests do
not replace native Windows integration coverage of the actual DLLs.

`tests/test_win32_files.py` checks Git discovery through the CLI and records what
would launch. The Windows native test also ran the CLI with a repository-local
`git.exe` sentinel and verified that Git from `PATH` handled the repository.

The API contracts are documented by Microsoft:
[Toolhelp process entries](https://learn.microsoft.com/en-us/windows/win32/api/tlhelp32/ns-tlhelp32-processentry32w),
[job limit flags](https://learn.microsoft.com/en-us/windows/win32/api/winnt/ns-winnt-jobobject_basic_limit_information),
[process creation flags](https://learn.microsoft.com/en-us/windows/win32/procthread/process-creation-flags),
[job assignment](https://learn.microsoft.com/en-us/windows/win32/api/jobapi2/nf-jobapi2-assignprocesstojobobject),
[job termination](https://learn.microsoft.com/en-us/windows/desktop/api/jobapi2/nf-jobapi2-terminatejobobject),
[thread snapshots](https://learn.microsoft.com/en-us/windows/win32/api/tlhelp32/nf-tlhelp32-thread32first),
[thread resumption](https://learn.microsoft.com/en-us/windows/desktop/api/processthreadsapi/nf-processthreadsapi-resumethread),
[process creation times](https://learn.microsoft.com/en-us/windows/win32/api/processthreadsapi/nf-processthreadsapi-getprocesstimes),
[dynamic NT query lookup](https://learn.microsoft.com/en-us/windows/win32/api/winternl/nf-winternl-ntqueryinformationprocess),
[PEB layout](https://learn.microsoft.com/en-us/windows/win32/api/winternl/ns-winternl-peb),
[process parameters](https://learn.microsoft.com/en-us/windows/win32/api/winternl/ns-winternl-rtl_user_process_parameters),
and [Windows command-line parsing](https://learn.microsoft.com/en-us/windows/win32/api/shellapi/nf-shellapi-commandlinetoargvw).
