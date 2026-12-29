# Windows private files and locking

The filesystem boundary minimizes unauthorized disclosure or mutation of Portula
state (the target is zero accepted unsafe objects). Subject to that constraint,
it bounds the time spent retrying a busy lock or replacement. It trades some
compatibility for privacy: an unfamiliar discretionary access control list
(DACL, the list of permission rules on an object) is rejected rather than
interpreted optimistically. A directory with one grant to the current user is
the creation policy; a grant of even one sensitive right to another principal
is enough to refuse an existing object.

This is the filesystem foundation for Windows support, not a claim that every
Portula command runs on Windows. Launcher, process discovery, and remaining
SQLite platform integration are separate parts of [the Windows support
work](https://github.com/xu-hao/portula/issues/48).

Assumptions:

1. The filesystem implements Windows security descriptors and byte-range locks.
2. All cooperating writers create the persistent lock file before modifying
   guarded state, and never remove or replace that lock file.
3. The current user's token identifies the intended owner. A different process
   running as that same user is within the same trust boundary.
4. Ancestors are not being maliciously renamed between inspection and use.
5. A monotonic clock advances during retries. The injected test clock models
   elapsed time, not wall-clock time or Windows scheduler latency.

## Paths and no-follow inspection

On Windows, state defaults to `%LOCALAPPDATA%\portula` and user configuration to
`%APPDATA%\portula\portula.toml`. An absent, empty, or relative variable falls
back to `SHGetKnownFolderPath` for LocalAppData or RoamingAppData respectively.
If neither produces an absolute path, the diagnostic names the variable and
`--state-dir PATH` or `--config FILE`. A drive-relative path such as
`C:settings` is not absolute; `C:\settings` and `\\server\share\settings` are.
No fallback chooses the current directory or guesses another user's home.

State precedence remains CLI flag, `PORTULA_STATE_DIR`, configuration
`state_dir`, then platform default. An explicit `--config` avoids default
configuration discovery. An explicit state directory alone does not waive a
Windows default-configuration discovery error; supply `--config` or repair
`APPDATA` in that case. POSIX XDG defaults and their existing error behavior
remain unchanged.

A **reparse point** is a filesystem object whose resolution can redirect access.
The reparse attribute is `0x400`; an NTFS directory junction has tag
`0xA0000003`, and a symbolic link has tag `0xA000000C`. Portula refuses all
reparse attributes, not only those two familiar tags. Python 3.11's `lstat`
metadata detects junctions even when `Path.is_symlink()` is false. For an
otherwise ordinary existing object, `CreateFileW` opens the object with
`FILE_FLAG_OPEN_REPARSE_POINT` and `FILE_FLAG_BACKUP_SEMANTICS`, then
`GetFileInformationByHandleEx` checks its attributes.

Inspection follows lexical prefixes, before path normalization. For
`C:\work\junction\..\state`, the `junction` prefix is checked before `..` can
remove it. This applies to state, config candidates (including absent files),
hook paths, atomic writes, and the SQLite database and its `-wal`, `-shm`, and
`-journal` sidecars. Missing objects are permitted; access-denied errors are
not interpreted as absence.

## Ownership and permissions

A **SID** (security identifier) names a Windows security principal; the user
component comes from `GetTokenInformation(TokenUser)` on the process token.
`GetSecurityInfo` retrieves the opened object's owner and DACL. An **ACE**
(access control entry) is one rule in that DACL, with a principal and a bitmask
of rights. For example, `0x1` permits reading file data, `0x2` writing it, and
`0x40000` changing its DACL.

New directories and files are created with a security descriptor, before any
private bytes are written. Its DACL is protected against inherited grants and
allows only the current SID full file access. Directories propagate that grant
to new files and subdirectories. Existing ACLs are checked, never silently
rewritten. Windows does not inherit the legacy POSIX exception for group-writable
project stores.

Verification requires the current SID as owner and a present, non-null DACL.
A null DACL grants unrestricted access; an empty DACL grants no access and is
private, although subsequent operations can still fail for lack of permission.
For each allow ACE belonging to another SID, verification computes
`mask & 0xF00D01FF`. A nonzero result refuses the object. The mask includes
content and metadata access, child deletion, deletion, ownership and ACL
changes, and generic rights. For instance, `0x2 & 0xF00D01FF = 0x2`, so an
Everyone write grant fails. `0x120000 & 0xF00D01FF = 0`, so an ACE granting only
synchronization and security-descriptor reading does not expose private data.

Deny ACEs cannot broaden access and are ignored. They do not cancel a risky
allow ACE for purposes of this conservative check. Unknown ACE types are
refused, including conditional or object-specific grants the parser cannot
prove safe. Inheritance-only grants are also inspected because they can expose
future children. SYSTEM and Administrators are not blanket exceptions to the
current-SID policy.

## Persistent one-byte locks

`acquire_file_lock(path, exclusive=False, timeout=30.0)` returns an owned
`FileLock`, or `None` when a reader's lock file does not exist.
`release_file_lock(lock)` unlocks and closes it, including closing after an
unlock error. A caller must release in `finally`; the lock retains the exact
`Win32Ops` instance that created it. An exclusive caller creates the lock file
privately if needed; a reader uses `OPEN_EXISTING` and creates nothing.

All locks cover byte interval `[0, 1)`, even in an empty file. A **shared lock**
permits other readers; an **exclusive lock** excludes both readers and writers.
`LockFileEx` uses `LOCKFILE_FAIL_IMMEDIATELY` on a synchronous handle, avoiding an
unbounded kernel wait. Reader flags are `1`; writer flags are `1 | 2 = 3`.
Handles cannot be inherited by child processes, and omit delete sharing so a
live lock file cannot be replaced. Attribute and ACL checks use the opened lock
handle, not a second path lookup.

Only `ERROR_LOCK_VIOLATION` triggers another lock attempt. Let the initial
monotonic time be `start`, the budget be `timeout`, and the current time be
`now`, all in seconds. The deadline is `start + timeout`. After a contention
failure, the remaining time is `deadline - now`. If this is not positive,
acquisition fails. Otherwise it sleeps `min(0.05, remaining)` before retrying.
The last sleep is shortened to avoid deliberately exceeding the budget.
A zero budget still permits the initial nonblocking attempt.

| First holder | Request | Result before the holder releases |
| --- | --- | --- |
| Shared | Shared | Acquired without waiting |
| Shared | Exclusive | Retry within the deadline |
| Exclusive | Shared | Retry within the deadline |
| Exclusive | Exclusive | Retry within the deadline |
| None, no file | Shared | No handle, no directory or file creation |
| None, no file | Exclusive | Create privately and acquire |

The existing `_consistent_read` protocol handles first writers. A reader
records missing lock paths, performs its read, then checks those paths again.
If a first writer created a previously absent lock, the reader discards its
result **or error** and retries with the now-existing lock. Each retry discovers
at least one more persistent lock file. For one guarded lock there are at most
two passes. A successful locked pass keeps its shared lock through the caller's
context body. A read error without a newly appeared lock is propagated.

## Atomic replacement and retry traces

Atomic writes create an exclusive, private, randomly named temporary file in
the target directory, write and flush the data, synchronize it, close it, and
then replace the target. The target is checked again before replacement.
Closing first matters on Windows: a still-open temporary file may itself
prevent rename. A failed replacement removes the owned temporary file and
preserves the old target.

`atomic_replace` retries only Windows sharing violations (`32`) and
delete-pending errors (`303`), using the same polling rule with a default
one-second budget. Access denied (`5`) fails immediately: it is not evidence
that waiting will help. Repeated transient errors stop at the deadline and
preserve the last OS error.

These implementation-derived traces are **pending execution of the focused
suite**; they are expectations, not measured Windows timings. The tests named
below recompute them with an injected clock.

| Scenario | Attempts | Sleeps (seconds) | Outcome |
| --- | --- | --- | --- |
| Free lock, zero budget | 1 | None | Acquired |
| Busy lock, zero budget | 1 | None | Timeout |
| Busy lock, 0.12-second budget | 4 | 0.05, 0.05, 0.02 | Timeout at 0.12 |
| Holder releases during first sleep | 2 | 0.05 | Acquired |
| Replace errors 32, 303, then success | 3 | 0.05, 0.05 | Published at 0.10 |
| Replace error 5 | 1 | None | Immediate failure |
| First writer overlaps a lockless read | 2 read passes | Depends on writer | Discard first result or error |

The healthy case costs one attempt. A burst of contention triggers retry on its
first failure; successful acquisition ends retry immediately without a recovery
history. Repeated or correlated sharing errors consume the finite budget.
Permission errors must **not** activate retry. Compared with unconditional
retry, this preserves a useful permission diagnostic; compared with immediate
failure on every error, it tolerates short sharing conflicts.

## Injection, verification, and limits

`Win32Ops` is a frozen dataclass of operations for known folders, attributes,
security, creation, handles, locking, replacement, and time. Policy functions
accept an explicit instance, and the integration uses a lazy default instance.
Importing the module on Linux or macOS loads no Windows DLL. The native adapter
uses stdlib `ctypes`; `msvcrt.open_osfhandle` transfers a newly created handle to
a Python file descriptor for buffered writing. Every native buffer and handle
has an explicit release path.

`tests/test_win32_files.py` provides disposable-file behavior tests, CLI tests,
and fake DLL entry points that write actual ctypes output buffers. In
particular, `test_deadline_retry_and_recovery`,
`test_replace_deadline_preserves_source_and_target`,
`test_atomic_replace_retries_transient_errors`, and
`test_consistent_read_retries_a_first_writer_result_or_error` recompute the
traces above. Run with the repository's admitted-check workflow:

```sh
agc run --label "Windows files and state behavior" \
  --resource cpu=2 --resource memory=4294967296 -- \
  python -m pytest -q tests/test_win32_files.py tests/test_workstreams.py \
  tests/test_store_migration.py tests/test_hooks.py
```

The limits follow directly from the assumptions:

- Filesystems without working ACLs or attribute queries fail closed; there is no
  permissive fallback. Network shares and real Windows filesystem drivers still
  require native integration testing. Injected tests do not establish their
  behavior, native ABI interoperability, or scheduling fairness.
- Locks serialize cooperating callers. An arbitrary writer that ignores the
  protocol is not constrained by Portula's lock-file convention. Deleting lock
  files also invalidates the first-writer proof; persistent locks are required.
- ACLs protect against other principals' ordinary access, not administrators
  exercising privileges or malicious processes using the same SID. No setting
  can make same-user processes a separate security boundary.
- Lexical checks plus final opened-handle checks reduce redirection exposure but
  do not make every ancestor lookup race-free. Parent renames and hard-link
  attacks are not fully bounded by this path-based implementation.
- The budget bounds deliberate polling sleeps, not a stalled filesystem call,
  OS scheduling delay, or fairness between contending processes. Floating-point
  rounding can produce a smaller final sleep. There is no bound on a single OS
  call; this is not a hard real-time guarantee. Tests use approximate comparisons
  for accumulated times.

References: Microsoft's [CreateFileW flags and sharing rules](https://learn.microsoft.com/en-us/windows/win32/api/fileapi/nf-fileapi-createfilew),
[LockFileEx](https://learn.microsoft.com/en-us/windows/win32/api/fileapi/nf-fileapi-lockfileex),
[GetSecurityInfo](https://learn.microsoft.com/en-us/windows/win32/api/aclapi/nf-aclapi-getsecurityinfo),
[DACL presence and null semantics](https://learn.microsoft.com/en-us/windows/win32/api/securitybaseapi/nf-securitybaseapi-getsecuritydescriptordacl),
and [known-folder lookup](https://learn.microsoft.com/en-us/windows/win32/api/shlobj_core/nf-shlobj_core-shgetknownfolderpath).
