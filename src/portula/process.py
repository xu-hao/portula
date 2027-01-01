"""Process identity and lineage from Linux ``/proc`` or the Windows process APIs."""

from collections.abc import Callable, Sequence
import ctypes
import ntpath
import os
from pathlib import Path
import shutil
import subprocess
import sys
from typing import Any, Literal

from .validation import HOSTS

# launched: the host that `portula coord` runs in the coordinator pane (hooks and tools included).
# nested: another agent session that the coordinator started, however it got there.
# outside: no coordinator pane of this baton is above this process.
# unknown: the processes above cannot be read, or a sandbox hides them.
Origin = Literal["launched", "nested", "outside", "unknown"]

_PROC = Path("/proc")
# The kernel's fixed name for the PID namespace that contains every other one.
_INITIAL_PID_NAMESPACE = "pid:[4026531836]"

_DWORD = ctypes.c_uint32
_BOOL = ctypes.c_int32
_HANDLE = ctypes.c_void_p
_WAIT_TIMEOUT = 258
_STILL_ACTIVE = 259
_QUERY_LIMITED = 0x1000
_SYNCHRONIZE = 0x100000
_TERMINATE = 0x0001
_MAX_WIN_CMDLINE_BYTES = 65534
WIN32_CREATE_SUSPENDED = 0x00000004
WIN32_CREATE_BREAKAWAY_FROM_JOB = 0x01000000

_JOB_OBJECT_EXTENDED_LIMIT_INFORMATION = 9
_JOB_OBJECT_LIMIT_BREAKAWAY_OK = 0x00000800
_PROCESS_SET_QUOTA = 0x0100
_PROCESS_TERMINATE = 0x0001
_THREAD_SUSPEND_RESUME = 0x0002
_TH32CS_SNAPTHREAD = 0x00000004
_ERROR_NO_MORE_FILES = 18
_ERROR_INVALID_PARAMETER = 87
_STILL_SUSPENDED = 0xFFFFFFFF


class _ProcessEntry32W(ctypes.Structure):
    # Windows LONG/WCHAR are 4/2 bytes, including in tests on LP64 Unix hosts.
    _fields_ = [
        ("dwSize", _DWORD), ("cntUsage", _DWORD), ("th32ProcessID", _DWORD),
        ("th32DefaultHeapID", ctypes.c_size_t), ("th32ModuleID", _DWORD),
        ("cntThreads", _DWORD), ("th32ParentProcessID", _DWORD),
        ("pcPriClassBase", ctypes.c_int32), ("dwFlags", _DWORD),
        ("szExeFile", ctypes.c_uint16 * 260),
    ]


class _FileTime(ctypes.Structure):
    _fields_ = [("low", _DWORD), ("high", _DWORD)]


class _JobBasicLimitInformation(ctypes.Structure):
    _fields_ = [
        ("PerProcessUserTimeLimit", ctypes.c_int64),
        ("PerJobUserTimeLimit", ctypes.c_int64),
        ("LimitFlags", _DWORD),
        ("MinimumWorkingSetSize", ctypes.c_size_t),
        ("MaximumWorkingSetSize", ctypes.c_size_t),
        ("ActiveProcessLimit", _DWORD),
        ("Affinity", ctypes.c_size_t),
        ("PriorityClass", _DWORD),
        ("SchedulingClass", _DWORD),
    ]


class _IoCounters(ctypes.Structure):
    _fields_ = [(name, ctypes.c_uint64) for name in (
        "ReadOperationCount", "WriteOperationCount", "OtherOperationCount",
        "ReadTransferCount", "WriteTransferCount", "OtherTransferCount",
    )]


class _JobExtendedLimitInformation(ctypes.Structure):
    _fields_ = [
        ("BasicLimitInformation", _JobBasicLimitInformation),
        ("IoInfo", _IoCounters),
        ("ProcessMemoryLimit", ctypes.c_size_t),
        ("JobMemoryLimit", ctypes.c_size_t),
        ("PeakProcessMemoryUsed", ctypes.c_size_t),
        ("PeakJobMemoryUsed", ctypes.c_size_t),
    ]


class _ThreadEntry32(ctypes.Structure):
    _fields_ = [
        ("dwSize", _DWORD), ("cntUsage", _DWORD), ("th32ThreadID", _DWORD),
        ("th32OwnerProcessID", _DWORD), ("tpBasePri", ctypes.c_int32),
        ("tpDeltaPri", ctypes.c_int32), ("dwFlags", _DWORD),
    ]


class Win32JobObject:
    """A host lifetime boundary with opt-in breakaway for its deliberate children.

    The host is created suspended by the caller, assigned before it can start children, then
    resumed. Ending this job ends every member regardless of live parent links. A child created
    with ``WIN32_CREATE_BREAKAWAY_FROM_JOB`` remains outside it.
    """

    def __init__(
        self, *, dll_loader: Callable[[str], Any] | None = None,
        get_last_error: Callable[[], int] | None = None,
    ) -> None:
        if dll_loader is None:
            dll_loader = lambda name: ctypes.WinDLL(name, use_last_error=True)
        self._last_error = get_last_error or getattr(ctypes, "get_last_error", lambda: 0)
        kernel = dll_loader("kernel32.dll")

        def bind(name: str, result: Any, *args: Any) -> Any:
            function = getattr(kernel, name)
            function.restype, function.argtypes = result, list(args)
            return function

        self._create = bind("CreateJobObjectW", _HANDLE, ctypes.c_void_p, ctypes.c_wchar_p)
        self._set = bind("SetInformationJobObject", _BOOL, _HANDLE, _DWORD,
                         ctypes.c_void_p, _DWORD)
        self._open_process = bind("OpenProcess", _HANDLE, _DWORD, _BOOL, _DWORD)
        self._assign = bind("AssignProcessToJobObject", _BOOL, _HANDLE, _HANDLE)
        self._terminate = bind("TerminateJobObject", _BOOL, _HANDLE, _DWORD)
        self._snapshot = bind("CreateToolhelp32Snapshot", _HANDLE, _DWORD, _DWORD)
        self._thread_first = bind("Thread32First", _BOOL, _HANDLE, ctypes.POINTER(_ThreadEntry32))
        self._thread_next = bind("Thread32Next", _BOOL, _HANDLE, ctypes.POINTER(_ThreadEntry32))
        self._open_thread = bind("OpenThread", _HANDLE, _DWORD, _BOOL, _DWORD)
        self._resume = bind("ResumeThread", _DWORD, _HANDLE)
        self._close_handle = bind("CloseHandle", _BOOL, _HANDLE)

        self.handle = self._create(None, None)
        if not self.handle:
            raise self._failed("CreateJobObjectW")
        limits = _JobExtendedLimitInformation()
        limits.BasicLimitInformation.LimitFlags = _JOB_OBJECT_LIMIT_BREAKAWAY_OK
        if not self._set(self.handle, _JOB_OBJECT_EXTENDED_LIMIT_INFORMATION,
                         ctypes.byref(limits), ctypes.sizeof(limits)):
            error = self._failed("SetInformationJobObject")
            self.close()
            raise error

    def _failed(self, operation: str) -> OSError:
        return OSError(self._last_error(), f"{operation} failed")

    def assign_process(self, pid: int) -> None:
        """Assign *pid* to this job before its suspended primary thread is resumed."""
        if not _valid_win_pid(pid):
            raise ValueError("a Windows process ID must be a positive DWORD")
        handle = self._open_process(_PROCESS_SET_QUOTA | _PROCESS_TERMINATE, False, pid)
        if not handle:
            raise self._failed("OpenProcess for job assignment")
        try:
            if not self._assign(self.handle, handle):
                raise self._failed("AssignProcessToJobObject")
        finally:
            self._close_handle(handle)

    def resume_process(self, pid: int) -> None:
        """Resume the one primary thread held by ``CREATE_SUSPENDED`` for *pid*."""
        snapshot = self._snapshot(_TH32CS_SNAPTHREAD, 0)
        if not snapshot or snapshot == _HANDLE(-1).value:
            raise self._failed("CreateToolhelp32Snapshot for suspended thread")
        thread_id: int | None = None
        try:
            entry = _ThreadEntry32()
            entry.dwSize = ctypes.sizeof(entry)
            found = self._thread_first(snapshot, ctypes.byref(entry))
            while found:
                if entry.th32OwnerProcessID == pid:
                    if thread_id is not None:
                        raise OSError(_ERROR_INVALID_PARAMETER,
                                      "a suspended host has more than one primary thread")
                    thread_id = entry.th32ThreadID
                found = self._thread_next(snapshot, ctypes.byref(entry))
            error = self._last_error()
            if error != _ERROR_NO_MORE_FILES:
                raise OSError(error, "Thread32First/Thread32Next failed")
        finally:
            self._close_handle(snapshot)
        if thread_id is None:
            raise OSError(_ERROR_INVALID_PARAMETER, "no suspended primary thread was found")

        thread = self._open_thread(_THREAD_SUSPEND_RESUME, False, thread_id)
        if not thread:
            raise self._failed("OpenThread for suspended host")
        try:
            previous = self._resume(thread)
            if previous == _STILL_SUSPENDED:
                raise self._failed("ResumeThread")
            if previous != 1:
                raise OSError(_ERROR_INVALID_PARAMETER,
                              f"unexpected suspended-host count from ResumeThread: {previous}")
        finally:
            self._close_handle(thread)

    def terminate(self, exit_code: int = 1) -> None:
        """End all job members, including descendants whose original launcher is still alive."""
        if not self.handle or not self._terminate(self.handle, exit_code):
            raise self._failed("TerminateJobObject")

    def close(self) -> None:
        if self.handle:
            handle, self.handle = self.handle, None
            self._close_handle(handle)


def _win32_layouts(pointer_size: int) -> tuple[type, type, type]:
    """The documented native PBI, PEB prefix and process-parameters prefix."""
    pointer = {4: ctypes.c_uint32, 8: ctypes.c_uint64}[pointer_size]

    class UnicodeString(ctypes.Structure):
        _fields_ = [("Length", ctypes.c_uint16), ("MaximumLength", ctypes.c_uint16),
                    ("Buffer", pointer)]

    class BasicInformation(ctypes.Structure):
        _fields_ = [("ExitStatus", ctypes.c_int32), ("PebBaseAddress", pointer),
                    ("AffinityMask", pointer), ("BasePriority", ctypes.c_int32),
                    ("UniqueProcessId", pointer), ("InheritedFromUniqueProcessId", pointer)]

    class Peb(ctypes.Structure):
        _fields_ = [("Reserved1", ctypes.c_byte * 4), ("Reserved3", pointer * 2),
                    ("Ldr", pointer), ("ProcessParameters", pointer)]

    class Parameters(ctypes.Structure):
        _fields_ = [("Reserved1", ctypes.c_byte * 16), ("Reserved2", pointer * 10),
                    ("ImagePathName", UnicodeString), ("CommandLine", UnicodeString)]

    return BasicInformation, Peb, Parameters


class Win32ProcessOps:
    """Injectable stdlib-only Win32 boundary; DLLs load only on first Windows use.

    Tests can supply DLL-shaped objects with ``dll_loader`` and an error reader.
    ``pointer_size`` models a native 32- or 64-bit inspector in those tests. Remote
    PEB reads require a matching x86/x64 architecture, never a guessed layout.
    Every acquired handle or Shell32 allocation is released before returning.
    """

    def __init__(
        self, *, dll_loader: Callable[[str], Any] | None = None,
        get_last_error: Callable[[], int] | None = None, pointer_size: int | None = None,
    ) -> None:
        if dll_loader is None:
            dll_loader = lambda name: ctypes.WinDLL(name, use_last_error=True)
        self._last_error = get_last_error or ctypes.get_last_error
        self.pointer_size = pointer_size or ctypes.sizeof(_HANDLE)
        self._basic, self._peb, self._parameters = _win32_layouts(self.pointer_size)
        kernel = dll_loader("kernel32.dll")
        shell = dll_loader("shell32.dll")

        def bind(dll: Any, name: str, result: Any, *args: Any) -> Any:
            function = getattr(dll, name)
            function.restype, function.argtypes = result, list(args)
            return function

        pointer = ctypes.c_void_p
        dword_pointer = ctypes.POINTER(_DWORD)
        self._open = bind(kernel, "OpenProcess", _HANDLE, _DWORD, _BOOL, _DWORD)
        self._close = bind(kernel, "CloseHandle", _BOOL, _HANDLE)
        self._wait = bind(kernel, "WaitForSingleObject", _DWORD, _HANDLE, _DWORD)
        self._exit_code = bind(kernel, "GetExitCodeProcess", _BOOL, _HANDLE, dword_pointer)
        self._times = bind(kernel, "GetProcessTimes", _BOOL, _HANDLE,
                           *([ctypes.POINTER(_FileTime)] * 4))
        self._snapshot = bind(kernel, "CreateToolhelp32Snapshot", _HANDLE, _DWORD, _DWORD)
        self._first = bind(kernel, "Process32FirstW", _BOOL, _HANDLE,
                           ctypes.POINTER(_ProcessEntry32W))
        self._next = bind(kernel, "Process32NextW", _BOOL, _HANDLE,
                          ctypes.POINTER(_ProcessEntry32W))
        self._image = bind(kernel, "QueryFullProcessImageNameW", _BOOL, _HANDLE, _DWORD,
                           ctypes.c_wchar_p, dword_pointer)
        self._read = bind(kernel, "ReadProcessMemory", _BOOL, _HANDLE, pointer, pointer,
                          ctypes.c_size_t, ctypes.POINTER(ctypes.c_size_t))
        self._current = bind(kernel, "GetCurrentProcess", _HANDLE)
        self._terminate = bind(kernel, "TerminateProcess", _BOOL, _HANDLE, ctypes.c_uint)
        self._free = bind(kernel, "LocalFree", _HANDLE, pointer)
        self._split = bind(shell, "CommandLineToArgvW", ctypes.POINTER(ctypes.c_wchar_p),
                           ctypes.c_wchar_p, ctypes.POINTER(ctypes.c_int))
        try:
            self._wow64 = bind(kernel, "IsWow64Process2", _BOOL, _HANDLE,
                               ctypes.POINTER(ctypes.c_uint16), ctypes.POINTER(ctypes.c_uint16))
        except AttributeError:
            self._wow64 = None
        # Runtime lookup is required: this internal NT interface may be absent.
        try:
            self._query = bind(dll_loader("ntdll.dll"), "NtQueryInformationProcess",
                               ctypes.c_int32, _HANDLE, _DWORD, pointer, _DWORD, dword_pointer)
        except (AttributeError, OSError):
            self._query = None

    def _handle_is_alive(self, handle: int) -> bool:
        # Wait first: an exited program can itself have used exit code STILL_ACTIVE.
        code = _DWORD()
        return (self._wait(handle, 0) == _WAIT_TIMEOUT
                and bool(self._exit_code(handle, ctypes.byref(code)))
                and code.value == _STILL_ACTIVE)

    def is_alive(self, pid: int) -> bool:
        if not _valid_win_pid(pid):
            return False
        handle = self._open(_QUERY_LIMITED | _SYNCHRONIZE, False, pid)
        if not handle:
            return False
        try:
            return self._handle_is_alive(handle)
        finally:
            self._close(handle)

    def creation_time(self, pid: int) -> int | None:
        if not _valid_win_pid(pid):
            return None
        handle = self._open(_QUERY_LIMITED | _SYNCHRONIZE, False, pid)
        if not handle:
            return None
        try:
            created, exited, kernel, user = (_FileTime() for _ in range(4))
            if not self._times(handle, *(ctypes.byref(t) for t in (created, exited, kernel, user))):
                return None
            value = (created.high << 32) | created.low
            return value if value > 0 and self._handle_is_alive(handle) else None
        finally:
            self._close(handle)

    def terminate(self, pid: int, created: int) -> bool:
        """End the process *pid* that was created at *created*; never another one that reused its PID."""
        if not _valid_win_pid(pid):
            return False
        handle = self._open(_TERMINATE | _QUERY_LIMITED | _SYNCHRONIZE, False, pid)
        if not handle:
            return False
        try:
            start, exited, kernel, user = (_FileTime() for _ in range(4))
            if not self._times(handle, *(ctypes.byref(t) for t in (start, exited, kernel, user))):
                return False
            if (start.high << 32) | start.low != created or not self._handle_is_alive(handle):
                return False
            return bool(self._terminate(handle, 1))
        finally:
            self._close(handle)

    def snapshot(self) -> dict[int, int] | None:
        """A single Toolhelp parent map, or None for a failed/partial enumeration."""
        handle = self._snapshot(0x00000002, 0)  # TH32CS_SNAPPROCESS
        if not handle or handle == _HANDLE(-1).value:
            return None
        try:
            entry = _ProcessEntry32W()
            entry.dwSize = ctypes.sizeof(entry)
            parents: dict[int, int] = {}
            found = self._first(handle, ctypes.byref(entry))
            while found:
                if entry.th32ProcessID in parents:
                    return None
                parents[entry.th32ProcessID] = entry.th32ParentProcessID
                found = self._next(handle, ctypes.byref(entry))
            return parents if self._last_error() == 18 else None  # ERROR_NO_MORE_FILES
        finally:
            self._close(handle)

    def executable(self, pid: int) -> str | None:
        if not _valid_win_pid(pid):
            return None
        handle = self._open(_QUERY_LIMITED, False, pid)
        if not handle:
            return None
        try:
            capacity = 260
            while capacity <= 32768:
                buffer = ctypes.create_unicode_buffer(capacity)
                size = _DWORD(capacity)
                if self._image(handle, 0, buffer, ctypes.byref(size)):
                    value = buffer[:size.value]
                    return value if 0 < size.value < capacity and "\0" not in value else None
                if self._last_error() != 122 or capacity == 32768:  # ERROR_INSUFFICIENT_BUFFER
                    return None
                capacity = min(capacity * 2, 32768)
            return None
        finally:
            self._close(handle)

    def _same_architecture(self, handle: int) -> bool:
        if self._wow64 is None:
            return False

        def machine(process: int) -> int | None:
            emulated, native = ctypes.c_uint16(), ctypes.c_uint16()
            if not self._wow64(process, ctypes.byref(emulated), ctypes.byref(native)):
                return None
            return emulated.value or native.value

        target = machine(handle)
        own = machine(self._current())
        return target == own and {0x014C: 4, 0x8664: 8}.get(target) == self.pointer_size

    def _read_memory(self, handle: int, address: int, size: int) -> bytes | None:
        if (not 0 < size <= _MAX_WIN_CMDLINE_BYTES
                or not 0 < address <= (1 << (8 * self.pointer_size)) - size):
            return None
        buffer = ctypes.create_string_buffer(size)
        read = ctypes.c_size_t()
        if not self._read(handle, address, buffer, size, ctypes.byref(read)) or read.value != size:
            return None
        return buffer.raw

    def command_line(self, pid: int) -> str | None:
        """Read the same-architecture PEB CommandLine; never fall back to our own argv."""
        if not _valid_win_pid(pid) or self._query is None:
            return None
        handle = self._open(0x0400 | 0x0010 | _SYNCHRONIZE, False, pid)
        if not handle:
            return None
        try:
            if not self._handle_is_alive(handle) or not self._same_architecture(handle):
                return None
            basic, size = self._basic(), _DWORD()
            if (self._query(handle, 0, ctypes.byref(basic), ctypes.sizeof(basic), ctypes.byref(size)) < 0
                    or size.value != ctypes.sizeof(basic) or basic.UniqueProcessId != pid):
                return None
            if basic.PebBaseAddress % self.pointer_size:
                return None
            raw = self._read_memory(handle, basic.PebBaseAddress, ctypes.sizeof(self._peb))
            if raw is None:
                return None
            parameters = self._peb.from_buffer_copy(raw).ProcessParameters
            if parameters % self.pointer_size:
                return None
            raw = self._read_memory(handle, parameters, ctypes.sizeof(self._parameters))
            if raw is None:
                return None
            command = self._parameters.from_buffer_copy(raw).CommandLine
            length, maximum, address = command.Length, command.MaximumLength, command.Buffer
            if (not 0 < length <= maximum <= _MAX_WIN_CMDLINE_BYTES
                    or length % 2 or maximum % 2 or not address or address % 2):
                return None
            raw = self._read_memory(handle, address, length)
            if raw is None:
                return None
            # Check the descriptor again to detect a concurrent command-line rewrite.
            updated = self._read_memory(handle, parameters, ctypes.sizeof(self._parameters))
            if updated is None:
                return None
            check = self._parameters.from_buffer_copy(updated).CommandLine
            if ((check.Length, check.MaximumLength, check.Buffer) != (length, maximum, address)
                    or not self._handle_is_alive(handle)):
                return None
            try:
                text = raw.decode("utf-16-le")
            except UnicodeError:
                return None
            return text if "\0" not in text else None
        finally:
            self._close(handle)

    def command_line_to_argv(self, command_line: str) -> list[str]:
        try:
            size = len(command_line.encode("utf-16-le"))
        except UnicodeError:
            return []
        if not 0 < size <= _MAX_WIN_CMDLINE_BYTES or "\0" in command_line:
            return []
        count = ctypes.c_int()
        argv = self._split(command_line, ctypes.byref(count))
        if not argv:
            return []
        try:
            if not 0 < count.value <= len(command_line) + 1:
                return []
            result = [argv[index] for index in range(count.value)]
            return result if all(isinstance(arg, str) for arg in result) else []
        finally:
            self._free(argv)


_WIN32_OPS: Win32ProcessOps | None = None


def _valid_win_pid(pid: int) -> bool:
    return not isinstance(pid, bool) and isinstance(pid, int) and 0 < pid <= 0xFFFFFFFF


def _get_win32_ops(injected: Win32ProcessOps | None) -> Win32ProcessOps | None:
    global _WIN32_OPS
    if injected is not None:
        return injected
    if _WIN32_OPS is None:
        try:
            _WIN32_OPS = Win32ProcessOps()
        except (OSError, AttributeError):
            return None
    return _WIN32_OPS


def _win32_lineage(
    pid: int, max_depth: int, ops: Win32ProcessOps,
) -> tuple[list[tuple[int, int]], bool]:
    """Return verified (PID, creation FILETIME) pairs and whether parent zero was reached."""
    if (not _valid_win_pid(pid) or isinstance(max_depth, bool)
            or not isinstance(max_depth, int) or max_depth <= 0):
        return [], False
    try:
        initial_time = ops.creation_time(pid)
        parents = ops.snapshot()
    except OSError:
        return [], False
    if initial_time is None or parents is None:
        return [], False
    chain: list[tuple[int, int]] = []
    seen: set[int] = set()
    child_time: int | None = None
    complete = False
    while _valid_win_pid(pid) and pid not in seen and len(chain) < max_depth:
        try:
            created = ops.creation_time(pid)
        except OSError:
            break
        if (pid not in parents or created is None
                or (not chain and created != initial_time)
                or (child_time is not None and created > child_time)):
            break
        chain.append((pid, created))
        seen.add(pid)
        parent = parents[pid]
        if parent == 0 and not isinstance(parent, bool):
            complete = True
            break
        child_time, pid = created, parent
    # A PID may have exited or been reused while we walked the snapshot.
    for index, (pid, created) in enumerate(chain):
        try:
            stable = ops.creation_time(pid) == created
        except OSError:
            stable = False
        if not stable:
            return chain[:index], False
    return chain, complete


def win32_process_tree(pid: int, ops: Win32ProcessOps) -> list[tuple[int, int]]:
    """Return (PID, creation FILETIME) of *pid* and of the processes started below it, *pid* first.

    A child is never older than its parent: an older process under the same parent PID belongs to
    an earlier process that had that PID, and is left out with everything below it.
    """
    if not _valid_win_pid(pid):
        return []
    try:
        created = ops.creation_time(pid)
        parents = ops.snapshot()
    except OSError:
        return []
    if created is None:
        return []
    tree = [(pid, created)]
    seen = {pid}
    for parent, parent_created in tree:  # grows while it is walked
        for child, above in sorted((parents or {}).items()):
            if above != parent or child in seen or not _valid_win_pid(child):
                continue
            try:
                child_created = ops.creation_time(child)
            except OSError:
                continue
            if child_created is not None and child_created >= parent_created:
                seen.add(child)
                tree.append((child, child_created))
    return tree


def terminate_win32_tree(pid: int, *, win32_ops: Win32ProcessOps | None = None) -> list[int]:
    """End *pid* and the processes started below it on Windows; return the PIDs that were ended."""
    ops = _get_win32_ops(win32_ops)
    if ops is None:
        return []
    ended: list[int] = []
    for member, created in win32_process_tree(pid, ops):
        try:
            if ops.terminate(member, created):
                ended.append(member)
        except OSError:
            continue
    return ended


def win32_process_executable(
    pid: int, *, win32_ops: Win32ProcessOps | None = None,
) -> str | None:
    """Resolve a Windows process image via QueryFullProcessImageNameW, or return None."""
    if not _valid_win_pid(pid) or (win32_ops is None and sys.platform != "win32"):
        return None
    ops = _get_win32_ops(win32_ops)
    try:
        return ops.executable(pid) if ops is not None else None
    except OSError:
        return None


def resolve_win_executable(
    command: str, *, path: str | None = None, pathext: str | None = None,
    is_file: Callable[[str], bool] | None = None,
) -> str | None:
    """Search Windows PATH/PATHEXT without implicitly searching the current directory.

    An explicit directory is honored. Returned .cmd/.bat files still need a shell;
    this helper does not launch anything or introduce shell quoting.
    """
    if not isinstance(command, str) or not command or "\0" in command or '"' in command:
        return None
    check = is_file or os.path.isfile
    search = os.environ.get("PATH", "") if path is None else path
    extensions = os.environ.get("PATHEXT", ".COM;.EXE;.BAT;.CMD") if pathext is None else pathext
    suffixes = [ext for ext in extensions.split(";") if ext.startswith(".") and not any(
        char in ext for char in '/\\\0" '
    )]
    suffixes = list(dict.fromkeys(ext.lower() for ext in suffixes))
    explicit = bool(ntpath.dirname(command))
    folders = [""] if explicit else [part.strip('"') for part in search.split(";") if part.strip('"')]
    # An explicitly suffixed executable is not turned into e.g. zellij.exe.cmd.
    endings = [""] if ntpath.splitext(command)[1] else suffixes
    for folder in folders:
        for suffix in endings:
            candidate = ntpath.normpath(ntpath.join(folder, command + suffix))
            try:
                if check(candidate):
                    return candidate
            except OSError:
                continue
    return None


def find_executable(
    command: str, *, path: str | None, platform: str | None = None,
    is_file: Callable[[str], bool] | None = None,
) -> str | None:
    """Find *command* on *path* as this platform runs it.

    ``shutil.which`` searches the current directory before PATH on Windows, so a program
    committed to the repository a coordinator works in would run in place of the real one.
    There the search is ``resolve_win_executable``'s, which never looks in the current directory,
    and a native ``.exe`` in any PATH folder comes before a batch file in an earlier one.
    """
    if (sys.platform if platform is None else platform) == "win32":
        return (
            resolve_win_executable(command, path=path, pathext=".EXE", is_file=is_file)
            or resolve_win_executable(command, path=path, is_file=is_file)
        )
    return shutil.which(command, path=path)


def is_batch_file(executable: str, *, platform: str | None = None) -> bool:
    """Whether this platform runs *executable* through ``cmd.exe``, as Windows does ``.cmd`` and ``.bat``.

    ``cmd.exe`` acts on ``&``, ``|``, ``^`` and ``%VAR%`` in the arguments and cuts them at a newline,
    whatever CRT quoting they have, so text from outside must never be an argument of such a file.
    """
    if (sys.platform if platform is None else platform) != "win32":
        return False
    # Windows ignores dots and spaces at the end of a file name.
    return ntpath.splitext(executable.rstrip(". "))[1].lower() in (".bat", ".cmd")


def cmd_exe_would_alter(argv: Sequence[str]) -> bool:
    """Whether ``cmd.exe`` would act on any text in *argv*, its first element included."""
    return any(char in '&|<>^%!"' or char < " " for arg in argv for char in arg)


def quote_win_cmdline(argv: Sequence[str]) -> str:
    """Quote a normal executable path in ``argv[0]`` and CRT arguments for CreateProcess.

    This is not for ``cmd.exe`` or PowerShell. The Windows CRT parses ``argv[0]``
    specially, so literal quotes inside ``argv[0]`` do not round-trip as they do
    for subsequent arguments.
    """
    if isinstance(argv, (str, bytes)) or any(not isinstance(arg, str) or "\0" in arg for arg in argv):
        raise ValueError("Windows argv must contain strings without NUL characters")
    return subprocess.list2cmdline(argv)


def process_argv(pid: int, *, win32_ops: Win32ProcessOps | None = None) -> list[str]:
    """Return the command line of *pid*, or an empty list if it cannot be read."""
    if win32_ops is not None or sys.platform == "win32":
        if not _valid_win_pid(pid):
            return []
        ops = _get_win32_ops(win32_ops)
        if ops is None:
            return []
        try:
            command = ops.command_line(pid)
            return ops.command_line_to_argv(command) if command else []
        except OSError:
            return []
    try:
        raw = (_PROC / str(pid) / "cmdline").read_bytes()
    except OSError:
        return []
    return [os.fsdecode(part) for part in raw.rstrip(b"\0").split(b"\0")] if raw else []


def _read_proc_stat(pid: int) -> tuple[str, int] | None:
    """Return ``(state, ppid)`` from ``/proc/<pid>/stat``, or ``None`` if missing or invalid."""
    try:
        raw = (_PROC / str(pid) / "stat").read_bytes()
    except OSError:
        return None
    head, sep, tail = raw.rpartition(b")")
    if sep != b")" or b"(" not in head:
        return None
    try:
        stat_pid = int(head.partition(b"(")[0].strip())
        fields = tail.split()
        state_raw = fields[0]
        ppid = int(fields[1])
    except (ValueError, IndexError):
        return None
    if stat_pid < 1 or ppid < 0 or len(state_raw) != 1 or not state_raw.isalpha():
        return None
    return state_raw.decode("ascii"), ppid


def is_pid_alive(pid: int, *, win32_ops: Win32ProcessOps | None = None) -> bool:
    """Check a live process handle on Windows, or a live ``/proc/<pid>/stat`` entry."""
    if win32_ops is not None or sys.platform == "win32":
        if not _valid_win_pid(pid):
            return False
        ops = _get_win32_ops(win32_ops)
        try:
            return ops.is_alive(pid) if ops is not None else False
        except OSError:
            return False
    if isinstance(pid, bool) or not isinstance(pid, int) or pid < 1:
        return False
    parsed = _read_proc_stat(pid)
    if parsed is None:
        return False
    state, _ppid = parsed
    return state not in ("Z", "X", "x")


def ancestor_pids(
    start_pid: int | None = None, *, max_depth: int = 64,
    win32_ops: Win32ProcessOps | None = None,
) -> list[int]:
    """Walk upward from *start_pid* (default ``os.getppid()``).

    Linux/macOS retain the ``/proc`` walk, stopping at ``pid <= 1``. Windows uses
    one Toolhelp snapshot, stops at parent zero, and rejects unverified creation
    times or parents newer than children. Both guard cycles and *max_depth*.
    """
    if win32_ops is not None or sys.platform == "win32":
        if isinstance(max_depth, bool) or not isinstance(max_depth, int) or max_depth <= 0:
            return []
        ops = _get_win32_ops(win32_ops)
        if ops is None:
            return []
        if start_pid is None:
            chain, _complete = _win32_lineage(os.getpid(), max_depth + 1, ops)
            return [pid for pid, _created in chain[1:]]
        chain, _complete = _win32_lineage(start_pid, max_depth, ops)
        return [pid for pid, _created in chain]
    if isinstance(max_depth, bool) or not isinstance(max_depth, int) or max_depth <= 0:
        return []
    pid = os.getppid() if start_pid is None else start_pid
    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 1:
        return []
    ancestors: list[int] = []
    seen: set[int] = set()
    while pid > 1 and pid not in seen and len(ancestors) < max_depth:
        parsed = _read_proc_stat(pid)
        if parsed is None:
            break
        _state, ppid = parsed
        seen.add(pid)
        ancestors.append(pid)
        pid = ppid
    return ancestors


def _parent_and_group(pid: int) -> tuple[int, int]:
    """Return the parent and the process group of *pid*, or zeros if they cannot be read."""
    try:
        # The command name before the last ")" may itself contain spaces and parentheses.
        fields = (_PROC / str(pid) / "stat").read_bytes().rpartition(b")")[2].split()
        return int(fields[1]), int(fields[2])
    except (OSError, ValueError, IndexError):
        return 0, 0


def runs_baton(argv: Sequence[str], name: str) -> bool:
    """Whether *argv* is the loop that holds *name*'s tmux pane, of this release or an earlier one."""
    if "_coord-run" not in argv:
        return False
    options = argv[argv.index("_coord-run") + 1 :]
    # A pane that 0.1.0 or 0.2.0 started names it with --workstream, and may still run.
    return any(
        flag in ("--name", "--workstream") and value == name for flag, value in zip(options, options[1:])
    )


def _is_host(argv: Sequence[str], *, script: bool) -> bool:
    """Whether *argv* runs a host; with *script*, also as ``<interpreter> /path/to/<host>``."""
    return any(os.path.basename(arg) in HOSTS for arg in argv[: 2 if script else 1])


def _sees_every_process(name: str) -> bool:
    """Whether a chain that ends at PID 1 is the whole chain, and not the inside of a sandbox.

    In a container, PID 1 is not the system's, but a sandbox within it would hide the pane as well.
    """
    try:
        if os.readlink(_PROC / "self/ns/pid") == _INITIAL_PID_NAMESPACE:
            return True
        pids = [int(name) for name in os.listdir(_PROC) if name.isdecimal()]
    except OSError:
        return False
    return any(runs_baton(process_argv(pid), name) for pid in pids)


def _win32_host_kind(argv: Sequence[str], executable: str) -> tuple[str, str] | None:
    base = ntpath.basename(executable).lower()
    stem, ext = ntpath.splitext(base)
    if stem in HOSTS and ext in (".exe", ".com"):
        return stem, "native"
    if base not in ("node.exe", "nodejs.exe", "python.exe", "pythonw.exe", "py.exe") or len(argv) < 2:
        return None
    script, extension = ntpath.splitext(ntpath.basename(argv[1]).lower())
    if script in HOSTS and extension in (".js", ".cjs", ".mjs", ".py"):
        return script, "wrapper"
    return None


def _win32_launch_origin(name: str, ops: Win32ProcessOps) -> Origin:
    # Include this process to verify that its parent PID has not been recycled.
    chain, complete = _win32_lineage(os.getpid(), 64, ops)
    if not chain:
        return "unknown"
    above: list[tuple[list[str], str]] = []
    for pid, created in chain[1:]:
        argv = process_argv(pid, win32_ops=ops)
        executable = win32_process_executable(pid, win32_ops=ops)
        try:
            stable = ops.creation_time(pid) == created
        except OSError:
            stable = False
        if not argv or not executable or not stable:
            return "unknown"
        if runs_baton(argv, name):
            break
        above.append((argv, executable))
    else:
        return "outside" if complete else "unknown"
    above.reverse()
    if not above:
        return "outside"
    # A host launcher script (for example node.exe codex.js) may keep running while
    # its direct native child (<host>.exe) runs the same coordinator session.
    host = 0
    while host < len(above) and _win32_host_kind(*above[host]) is None:
        host += 1
    if host >= len(above):
        return "outside"
    first = _win32_host_kind(*above[host])
    assert first is not None
    if first[1] == "wrapper" and host + 1 < len(above):
        second = _win32_host_kind(*above[host + 1])
        if second is not None and second[1] == "native" and second[0] == first[0]:
            host += 1
    return "nested" if any(_win32_host_kind(*entry) is not None for entry in above[host + 1 :]) else "launched"


def launch_origin(name: str, *, win32_ops: Win32ProcessOps | None = None) -> Origin:
    """Tell the coordinator that `portula coord` launched from any session below it.

    An environment and a first-come session ID cannot: children inherit the one and may be first
    with the other, and ``/clear`` or ``/new`` changes the coordinator's own ID. The environment may
    even be another terminal's: Codex's shared background server keeps that of whoever started it.
    """
    if win32_ops is not None or sys.platform == "win32":
        ops = _get_win32_ops(win32_ops)
        return _win32_launch_origin(name, ops) if ops is not None else "unknown"
    above: list[tuple[list[str], int]] = []
    pid = os.getppid()
    while pid != 1:
        argv = process_argv(pid)
        if not argv:
            return "unknown"
        if runs_baton(argv, name):
            break
        parent, group = _parent_and_group(pid)
        above.append((argv, group))
        pid = parent
    else:
        return "outside" if _sees_every_process(name) else "unknown"
    above.reverse()
    if not above:
        return "outside"
    # A host may be installed as a script that runs the real program as its child. That child must
    # stay in the terminal's foreground group, unlike what a host starts through its tools.
    host = 0
    while host + 1 < len(above):
        (argv, group), (child_argv, child_group) = above[host : host + 2]
        if _is_host(argv, script=False) or not _is_host(child_argv, script=True) or child_group != group:
            break
        host += 1
    return "nested" if any(_is_host(argv, script=True) for argv, _ in above[host + 1 :]) else "launched"


__all__ = [
    "Origin", "Win32ProcessOps", "ancestor_pids", "is_pid_alive", "launch_origin",
    "process_argv", "runs_baton", "win32_process_executable", "resolve_win_executable",
    "is_batch_file", "cmd_exe_would_alter",
    "quote_win_cmdline",
]
