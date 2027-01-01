"""Exercise the Win32 process boundary on Linux without contacting a real host."""

import ctypes
import struct
from types import SimpleNamespace

import pytest

from portula import process


class Function:
    def __init__(self, implementation):
        self.implementation = implementation
        self.calls = []

    def __call__(self, *args):
        self.calls.append(args)
        return self.implementation(*args)


class NativeWin32:
    """DLL-shaped fake: real ctypes buffers, fixed Windows wire offsets, no OS calls."""

    def __init__(self, pointer_size=8):
        self.pointer_size = pointer_size
        self.error = 18
        self.denied = False
        self.wait = 258
        self.exit_code = 259
        self.exit_ok = True
        self.times_ok = True
        self.created = 0x123456789ABCDEF
        self.parents = [(300, 200), (200, 0)]
        self.snapshot_handle = 999
        self.enumeration_error = 18
        self.first_error = None
        self.image = r"C:\Program Files\codex\codex.exe"
        self.image_error = None
        self.image_size = None
        self.machine = 0x8664 if pointer_size == 8 else 0x014C
        self.own_machine = self.machine
        self.architecture_ok = True
        self.query_status = 0
        self.query_size = None
        self.query_pid = 300
        self.peb_address = 0x1000
        self.parameters_address = 0x2000
        self.memory = {}
        self.fail_read = set()
        self.short_read = set()
        self.mutate_descriptor = False
        self.parameter_reads = 0
        self.split_result = [self.image, "two words", "λ😀"]
        self.split_count = None
        self.closed = []
        self.freed = []
        self.terminated = []
        self.terminate_ok = 1
        self.kernel = SimpleNamespace(**{
            name: Function(implementation) for name, implementation in {
                "OpenProcess": self.open, "CloseHandle": self.close,
                "WaitForSingleObject": self.wait_for, "GetExitCodeProcess": self.exit,
                "GetProcessTimes": self.times, "CreateToolhelp32Snapshot": self.snapshot,
                "Process32FirstW": self.first, "Process32NextW": self.next,
                "QueryFullProcessImageNameW": self.query_image, "ReadProcessMemory": self.read,
                "GetCurrentProcess": lambda: -1, "LocalFree": self.free,
                "TerminateProcess": self.terminate,
                "IsWow64Process2": self.architecture,
            }.items()
        })
        self.shell = SimpleNamespace(CommandLineToArgvW=Function(self.split))
        self.nt = SimpleNamespace(NtQueryInformationProcess=Function(self.query))
        self.prepare_command()

    def ops(self):
        dlls = {"kernel32.dll": self.kernel, "shell32.dll": self.shell, "ntdll.dll": self.nt}
        return process.Win32ProcessOps(dll_loader=dlls.__getitem__,
                                       get_last_error=lambda: self.error,
                                       pointer_size=self.pointer_size)

    def open(self, access, inherit, pid):
        assert inherit is False
        return None if self.denied else pid

    def close(self, handle):
        self.closed.append(handle)
        return 1

    def terminate(self, handle, code):
        self.terminated.append((handle, code))
        return self.terminate_ok

    def wait_for(self, handle, timeout):
        assert timeout == 0
        if isinstance(self.wait, list):
            return self.wait.pop(0) if len(self.wait) > 1 else self.wait[0]
        return self.wait

    def exit(self, handle, code):
        code._obj.value = self.exit_code
        return self.exit_ok

    def times(self, handle, created, exited, kernel, user):
        created._obj.low = self.created & 0xFFFFFFFF
        created._obj.high = self.created >> 32
        return self.times_ok

    def snapshot(self, flags, pid):
        assert (flags, pid) == (2, 0)
        return self.snapshot_handle

    def first(self, handle, entry):
        assert entry._obj.dwSize == ctypes.sizeof(process._ProcessEntry32W)
        self.position = 0
        if self.first_error is not None:
            self.error = self.first_error
            return 0
        return self.fill(entry)

    def next(self, handle, entry):
        self.position += 1
        return self.fill(entry)

    def fill(self, entry):
        if self.position >= len(self.parents):
            self.error = self.enumeration_error
            return 0
        entry._obj.th32ProcessID, entry._obj.th32ParentProcessID = self.parents[self.position]
        return 1

    def query_image(self, handle, flags, buffer, size):
        assert flags == 0
        if self.image_error is not None:
            self.error = self.image_error
            return 0
        if len(self.image) >= size._obj.value:
            self.error = 122
            return 0
        buffer.value = self.image
        size._obj.value = len(self.image) if self.image_size is None else self.image_size
        return 1

    def architecture(self, handle, emulated, native):
        machine = self.own_machine if handle == -1 else self.machine
        native._obj.value = 0x8664
        emulated._obj.value = 0 if machine == 0x8664 else machine
        return self.architecture_ok

    def query(self, handle, information_class, buffer, size, returned):
        assert information_class == 0  # ProcessBasicInformation
        buffer._obj.PebBaseAddress = self.peb_address
        buffer._obj.UniqueProcessId = self.query_pid
        returned._obj.value = size if self.query_size is None else self.query_size
        return self.query_status

    def prepare_command(self, raw=None, *, length=None, maximum=None, address=0x3000):
        self.command = f'"{self.image}" "two words" λ😀'
        raw = self.command.encode("utf-16-le") if raw is None else raw
        length = len(raw) if length is None else length
        maximum = length if maximum is None else maximum
        width = self.pointer_size
        pointer = "<Q" if width == 8 else "<I"
        peb = bytearray(40 if width == 8 else 20)
        struct.pack_into(pointer, peb, 32 if width == 8 else 16, self.parameters_address)
        parameters = bytearray(128 if width == 8 else 72)
        command_offset = 112 if width == 8 else 64
        struct.pack_into("<HH", parameters, command_offset, length, maximum)
        struct.pack_into(pointer, parameters, command_offset + (8 if width == 8 else 4), address)
        self.memory = {0x1000: bytes(peb), 0x2000: bytes(parameters), address: raw}

    def read(self, handle, address, buffer, size, read):
        if address in self.fail_read or address not in self.memory:
            return 0
        raw = self.memory[address]
        if address == 0x2000:
            self.parameter_reads += 1
            if self.mutate_descriptor and self.parameter_reads == 2:
                raw = bytearray(raw)
                struct.pack_into("<H", raw, 112 if self.pointer_size == 8 else 64, 2)
        assert len(raw) >= size
        ctypes.memmove(buffer, bytes(raw), size)
        read._obj.value = size - 1 if address in self.short_read else size
        return 1

    def split(self, command, count):
        assert command == self.command
        if self.split_result is None:
            return None
        count._obj.value = len(self.split_result) if self.split_count is None else self.split_count
        self.allocated = (ctypes.c_wchar_p * len(self.split_result))(*self.split_result)
        return self.allocated

    def free(self, allocation):
        self.freed.append(allocation)


class FakeProcessOps(process.Win32ProcessOps):
    """Process-level injection for lineage races and coordinator classification."""

    def __init__(self):
        self.parents = {900: 300, 300: 200, 200: 100, 100: 0}
        self.times = {900: 40, 300: 30, 200: 20, 100: 10}
        self.argv = {300: [r"C:\bin\CODEX.EXE"], 200: ["powershell.exe"],
                     100: ["python.exe", "-m", "portula", "_coord-run", "--name", "ops"]}
        self.images = {300: r"C:\bin\CODEX.EXE", 200: r"C:\Windows\powershell.exe",
                       100: r"C:\Python\python.exe"}
        self.denied = set()
        self.refused = {}
        self.ended = []

    def snapshot(self):
        return self.parents

    def creation_time(self, pid):
        value = self.times.get(pid)
        if isinstance(value, list):
            value = value.pop(0) if len(value) > 1 else value[0]
        if isinstance(value, BaseException):
            raise value
        return value

    def command_line(self, pid):
        if pid in self.denied:
            raise PermissionError("denied")
        return str(pid) if self.argv.get(pid) else None

    def command_line_to_argv(self, command):
        return self.argv[int(command)]

    def executable(self, pid):
        return self.images.get(pid)

    def terminate(self, pid, created):
        if isinstance(self.refused.get(pid), BaseException):
            raise self.refused[pid]
        if pid in self.refused or self.times.get(pid) != created:
            return False
        self.ended.append(pid)
        return True


class NativeWin32Job:
    """DLL-shaped job/thread fake for host assignment, resumption, breakaway, and cleanup."""

    def __init__(self):
        self.error = 0
        self.limit_flags = None
        self.limit_size = None
        self.members = set()
        self.breakaways = set()
        self.terminated_members = set()
        self.closed = []
        self.events = []
        self.rows = [(700, 456)]
        self.position = 0
        self.set_ok = True
        self.resume_count = 1
        self.kernel = SimpleNamespace(**{
            name: Function(implementation) for name, implementation in {
                "CreateJobObjectW": self.create_job,
                "SetInformationJobObject": self.set_job,
                "OpenProcess": self.open_process,
                "AssignProcessToJobObject": self.assign,
                "TerminateJobObject": self.terminate,
                "CreateToolhelp32Snapshot": self.snapshot,
                "Thread32First": self.first,
                "Thread32Next": self.next,
                "OpenThread": self.open_thread,
                "ResumeThread": self.resume,
                "CloseHandle": self.close,
            }.items()
        })

    def ops(self):
        return process.Win32JobObject(
            dll_loader=lambda name: self.kernel if name == "kernel32.dll" else pytest.fail(name),
            get_last_error=lambda: self.error,
        )

    def create_job(self, security, name):
        assert security is None and name is None
        self.events.append("create-job")
        return 800

    def set_job(self, job, information_class, limits, size):
        assert (job, information_class) == (800, process._JOB_OBJECT_EXTENDED_LIMIT_INFORMATION)
        self.limit_flags = limits._obj.BasicLimitInformation.LimitFlags
        self.limit_size = size
        self.events.append("set-limits")
        if not self.set_ok:
            self.error = 5
            return 0
        return 1

    def open_process(self, access, inherit, pid):
        assert inherit is False
        assert access == process._PROCESS_SET_QUOTA | process._PROCESS_TERMINATE
        self.events.append(("open-process", pid))
        return pid

    def assign(self, job, process_handle):
        assert job == 800
        self.members.add(process_handle)
        self.events.append(("assign", process_handle))
        return 1

    def spawn_child(self, pid, creation_flags):
        if (self.limit_flags & 0x00000800
                and creation_flags & process.WIN32_CREATE_BREAKAWAY_FROM_JOB):
            self.breakaways.add(pid)
        else:
            self.members.add(pid)

    def terminate(self, job, exit_code):
        assert (job, exit_code) == (800, 1)
        self.terminated_members = set(self.members)
        self.events.append("terminate-job")
        return 1

    def snapshot(self, flags, pid):
        assert (flags, pid) == (process._TH32CS_SNAPTHREAD, 0)
        self.events.append("snapshot-threads")
        return 900

    def first(self, snapshot, entry):
        assert snapshot == 900
        self.position = 0
        return self.fill(entry)

    def next(self, snapshot, entry):
        self.position += 1
        return self.fill(entry)

    def fill(self, entry):
        if self.position >= len(self.rows):
            self.error = process._ERROR_NO_MORE_FILES
            return 0
        entry._obj.th32ThreadID, entry._obj.th32OwnerProcessID = self.rows[self.position]
        return 1

    def open_thread(self, access, inherit, thread_id):
        assert (access, inherit, thread_id) == (process._THREAD_SUSPEND_RESUME, False, 700)
        self.events.append(("open-thread", thread_id))
        return thread_id

    def resume(self, thread):
        self.events.append(("resume", thread))
        return self.resume_count

    def close(self, handle):
        self.closed.append(handle)
        return 1


@pytest.mark.parametrize("pid", [True, False, None, "300", 1.5, -1, 0, 2**32])
def test_invalid_pids_never_reach_win32(pid):
    native = NativeWin32()
    ops = native.ops()
    assert process.is_pid_alive(pid, win32_ops=ops) is False
    if pid is not None:  # None requests the default parent, rather than an invalid PID.
        assert process.ancestor_pids(pid, win32_ops=ops) == []
    assert process.process_argv(pid, win32_ops=ops) == []
    assert process.win32_process_executable(pid, win32_ops=ops) is None
    assert ops.is_alive(pid) is False
    assert ops.creation_time(pid) is None
    assert ops.command_line(pid) is None
    assert ops.executable(pid) is None
    assert not native.kernel.OpenProcess.calls


@pytest.mark.parametrize(("wait", "code", "exit_ok", "expected"), [
    (258, 259, True, True), (0, 259, True, False), (0, 0, True, False),
    (0xFFFFFFFF, 259, True, False), (258, 0, True, False), (258, 259, False, False),
])
def test_liveness_uses_nonblocking_wait_and_exit_status(wait, code, exit_ok, expected):
    native = NativeWin32()
    native.wait, native.exit_code, native.exit_ok = wait, code, exit_ok
    assert process.is_pid_alive(300, win32_ops=native.ops()) is expected
    assert native.closed == [300]
    assert native.kernel.OpenProcess.calls == [(0x101000, False, 300)]


def test_access_denial_returns_false_or_empty_without_closing_invalid_handles():
    native = NativeWin32()
    native.denied = True
    ops = native.ops()
    assert not process.is_pid_alive(300, win32_ops=ops)
    assert ops.creation_time(300) is None
    assert process.process_argv(300, win32_ops=ops) == []
    assert process.win32_process_executable(300, win32_ops=ops) is None
    assert native.closed == []


def test_creation_filetime_combines_fixed_width_words_and_checks_liveness():
    native = NativeWin32()
    ops = native.ops()
    assert ops.creation_time(300) == 0x123456789ABCDEF
    native.times_ok = False
    assert ops.creation_time(300) is None
    native.times_ok, native.wait = True, 0
    assert ops.creation_time(300) is None
    native.wait, native.created = 258, 0
    assert ops.creation_time(300) is None
    assert native.closed == [300] * 4


def test_toolhelp_snapshot_uses_windows_struct_layout_and_closes_snapshot():
    native = NativeWin32()
    assert native.ops().snapshot() == {300: 200, 200: 0}
    assert native.closed == [999]
    assert process._ProcessEntry32W.szExeFile.size == 520
    assert process._FileTime.high.offset == 4


@pytest.mark.parametrize("failure", ["null", "invalid", "first", "partial", "duplicate", "empty"])
def test_toolhelp_failures_discard_partial_maps(failure):
    native = NativeWin32()
    if failure == "null":
        native.snapshot_handle = None
    elif failure == "invalid":
        native.snapshot_handle = ctypes.c_void_p(-1).value
    elif failure == "first":
        native.first_error = 5
    elif failure == "partial":
        native.enumeration_error = 5
    elif failure == "duplicate":
        native.parents = [(300, 200), (300, 0)]
    else:
        native.parents = []
    assert native.ops().snapshot() == ({} if failure == "empty" else None)
    assert native.closed == ([] if failure in ("null", "invalid") else [999])


def test_ancestry_includes_start_default_parent_and_depth_bound(monkeypatch):
    ops = FakeProcessOps()
    monkeypatch.setattr(process.os, "getpid", lambda: 900)
    monkeypatch.setattr(process.os, "getppid", lambda: 300)
    assert process.ancestor_pids(win32_ops=ops) == [300, 200, 100]
    assert process.ancestor_pids(300, max_depth=2, win32_ops=ops) == [300, 200]
    assert process.ancestor_pids(300, max_depth=1, win32_ops=ops) == [300]
    ops.parents[1], ops.times[1] = 0, 1
    assert process.ancestor_pids(1, win32_ops=ops) == [1]


@pytest.mark.parametrize("depth", [0, -1, False, True, None, "2", 1.5])
def test_invalid_ancestry_depth(depth):
    assert process.ancestor_pids(300, max_depth=depth, win32_ops=FakeProcessOps()) == []


@pytest.mark.parametrize(("case", "expected"), [
    ("self-cycle", [300]), ("cycle", [300, 200]), ("missing", [300]),
    ("unreadable", [300]), ("snapshot", []), ("newer", [300]),
    ("start-reused", []), ("start-exits", []), ("parent-reused", [300]),
    ("equal-times", [300, 200, 100]), ("walk-denied", [300]), ("recheck-denied", []),
])
def test_ancestry_stops_on_unverified_or_recycled_links(case, expected):
    ops = FakeProcessOps()
    if case == "self-cycle":
        ops.parents[300] = 300
    elif case == "cycle":
        ops.parents[200] = 300
    elif case == "missing":
        del ops.parents[200]
    elif case == "unreadable":
        ops.times[200] = None
    elif case == "snapshot":
        ops.parents = None
    elif case == "newer":
        ops.times[200] = 31
    elif case == "start-reused":
        ops.times[300] = [30, 31]
    elif case == "start-exits":
        ops.times[300] = [30, 30, None]
    elif case == "parent-reused":
        ops.times[200] = [20, 21]
    elif case == "equal-times":
        ops.times[200] = 30
    elif case == "walk-denied":
        ops.times[200] = PermissionError("denied")
    elif case == "recheck-denied":
        ops.times[300] = [30, 30, PermissionError("denied")]
    assert process.ancestor_pids(300, win32_ops=ops) == expected


@pytest.mark.parametrize("width", [4, 8])
def test_peb_argv_reads_native_layout_and_uses_shell32_parser(width):
    native = NativeWin32(width)
    assert process.process_argv(300, win32_ops=native.ops()) == native.split_result
    assert native.shell.CommandLineToArgvW.calls[0][0] == native.command
    assert native.parameter_reads == 2
    assert native.closed == [300]
    assert native.freed == [native.allocated]
    basic, peb, parameters = process._win32_layouts(width)
    assert ctypes.sizeof(basic) == (24 if width == 4 else 48)
    assert peb.ProcessParameters.offset == (16 if width == 4 else 32)
    assert parameters.CommandLine.offset == (64 if width == 4 else 112)


@pytest.mark.parametrize("failure", [
    "exited", "racing-exit", "exit-query", "architecture", "architecture-query", "cross-bitness", "no-architecture",
    "no-nt-query", "query-failed", "query-size", "query-pid", "null-peb", "misaligned-peb",
    "null-parameters", "misaligned-parameters", "read-peb", "read-parameters", "read-command",
    "short-peb", "short-parameters", "short-command", "descriptor-race",
])
def test_unreadable_or_unsupported_argv_is_empty_and_releases_handles(failure):
    native = NativeWin32()
    if failure == "exited":
        native.wait = 0
    elif failure == "racing-exit":
        native.wait = [258, 0]
    elif failure == "exit-query":
        native.exit_ok = False
    elif failure == "architecture":
        native.machine = native.own_machine = 0xAA64
    elif failure == "architecture-query":
        native.architecture_ok = False
    elif failure == "cross-bitness":
        native.machine = 0x014C
    elif failure == "no-architecture":
        del native.kernel.IsWow64Process2
    elif failure == "no-nt-query":
        del native.nt.NtQueryInformationProcess
    elif failure == "query-failed":
        native.query_status = -1
    elif failure == "query-size":
        native.query_size = 1
    elif failure == "query-pid":
        native.query_pid = 301
    elif failure == "null-peb":
        native.peb_address = 0
    elif failure == "misaligned-peb":
        native.peb_address += 1
    elif failure in ("null-parameters", "misaligned-parameters"):
        native.parameters_address = 0 if failure == "null-parameters" else 0x2001
        native.prepare_command()
    elif failure.startswith("read-") or failure.startswith("short-"):
        kind, segment = failure.split("-")
        address = {"peb": 0x1000, "parameters": 0x2000, "command": 0x3000}[segment]
        (native.fail_read if kind == "read" else native.short_read).add(address)
    elif failure == "descriptor-race":
        native.mutate_descriptor = True
    assert process.process_argv(300, win32_ops=native.ops()) == []
    assert not native.shell.CommandLineToArgvW.calls
    assert native.closed == ([] if failure == "no-nt-query" else [300])


@pytest.mark.parametrize("raw,length,maximum,address", [
    (b"", 0, 0, 0x3000), (b"abc", 3, 4, 0x3000), (b"ab", 2, 3, 0x3000),
    (b"abcd", 4, 2, 0x3000), (b"ab", 2, 65535, 0x3000),
    (b"ab", 2, 2, 0), (b"ab", 2, 2, 0x3001),
    (b"abcd", 4, 4, 2**64 - 2), (b"\x00\xd8", 2, 2, 0x3000),
    (b"a\0\0\0", 4, 4, 0x3000),
])
def test_remote_utf16_bounds_and_encoding_are_validated(raw, length, maximum, address):
    native = NativeWin32()
    native.prepare_command(raw, length=length, maximum=maximum, address=address)
    assert process.process_argv(300, win32_ops=native.ops()) == []
    assert not native.shell.CommandLineToArgvW.calls
    assert native.closed == [300]


def test_maximum_utf16_buffer_is_bounded_and_read_by_length_without_terminator():
    native = NativeWin32()
    native.prepare_command(("a" * 32767).encode("utf-16-le"))
    native.command = "a" * 32767
    native.split_result = [native.command]
    assert process.process_argv(300, win32_ops=native.ops()) == native.split_result


def test_utf16_lengths_count_bytes_including_surrogate_pairs():
    native = NativeWin32()
    raw = "λ😀".encode("utf-16-le")
    assert len(raw) == 6
    native.prepare_command(raw)
    native.command, native.split_result = "λ😀", ["λ😀"]
    assert process.process_argv(300, win32_ops=native.ops()) == ["λ😀"]
    assert any(call[1:4:2] == (0x3000, 6) for call in native.kernel.ReadProcessMemory.calls)


@pytest.mark.parametrize("command", ["", "a\0b", "\ud800", "a" * 32768])
def test_shell32_parser_rejects_empty_embedded_nul_invalid_or_oversize_utf16(command):
    native = NativeWin32()
    assert native.ops().command_line_to_argv(command) == []
    assert not native.shell.CommandLineToArgvW.calls


@pytest.mark.parametrize("failure", ["null", "negative-count", "huge-count", "null-element"])
def test_shell32_failures_are_empty_and_localfree_is_paired(failure):
    native = NativeWin32()
    if failure == "null":
        native.split_result = None
    elif failure == "negative-count":
        native.split_count = -1
    elif failure == "huge-count":
        native.split_count = 100000
    else:
        native.split_result = [None]
    assert process.process_argv(300, win32_ops=native.ops()) == []
    assert len(native.freed) == (0 if failure == "null" else 1)
    assert native.closed == [300]


@pytest.mark.parametrize("case", ["normal", "long", "denied", "too-long", "bad-size"])
def test_process_executable_resolution_and_bounded_growth(case):
    native = NativeWin32()
    if case == "long":
        native.image = "C:\\" + "x" * 1000 + ".exe"
    elif case == "denied":
        native.image_error = 5
    elif case == "too-long":
        native.image_error = 122
    elif case == "bad-size":
        native.image_size = 0
    expected = native.image if case in ("normal", "long") else None
    assert process.win32_process_executable(300, win32_ops=native.ops()) == expected
    assert native.closed == [300]
    assert len(native.kernel.QueryFullProcessImageNameW.calls) <= 8


@pytest.mark.parametrize(("case", "expected"), [
    ("launched", "launched"), ("nested", "nested"), ("same-host", "nested"),
    ("interpreter", "launched"), ("npm-wrapper-native", "launched"),
    ("npm-wrapper-nested-same", "nested"), ("npm-wrapper-other-native", "nested"),
    ("outside", "outside"), ("wrong-name", "outside"),
    ("direct-baton", "outside"), ("no-host", "outside"), ("spoofed-argv", "outside"),
    ("unreadable", "unknown"), ("image-denied", "unknown"), ("hidden-parent", "unknown"),
    ("cycle", "unknown"), ("reused", "unknown"), ("parent-newer", "unknown"), ("timing-denied", "unknown"),
    ("too-deep", "unknown"),
])
def test_launch_origin_uses_verified_lineage_and_images_without_process_groups(monkeypatch, case, expected):
    ops = FakeProcessOps()
    monkeypatch.setattr(process.os, "getpid", lambda: 900)
    for name, value in {"PORTULA_COORD_MANAGED": "1", "PORTULA_BATON_NAME": "ops",
                        "PORTULA_HOST": "codex", "PORTULA_ROLE": "portfolio-coordinator"}.items():
        monkeypatch.setenv(name, value)
    if case == "nested":
        ops.argv[200], ops.images[200] = ["claude.exe"], r"C:\bin\claude.exe"
    elif case == "same-host":
        ops.argv[200], ops.images[200] = ["codex.exe"], r"C:\bin\codex.exe"
    elif case == "interpreter":
        ops.argv[300] = ["node.exe", r"C:\npm\codex.js"]
        ops.images[300] = r"C:\node\node.exe"
    elif case == "npm-wrapper-native":
        ops.argv[200] = ["node.exe", r"C:\npm\codex.js"]
        ops.images[200] = r"C:\node\node.exe"
        ops.argv[300] = ["codex.exe"]
        ops.images[300] = r"C:\bin\codex.exe"
    elif case == "npm-wrapper-nested-same":
        ops.parents = {900: 300, 300: 250, 250: 200, 200: 100, 100: 0}
        ops.times = {900: 45, 300: 40, 250: 35, 200: 20, 100: 10}
        ops.argv[200] = ["node.exe", r"C:\npm\codex.js"]
        ops.images[200] = r"C:\node\node.exe"
        ops.argv[250] = ["powershell.exe"]
        ops.images[250] = r"C:\Windows\powershell.exe"
        ops.argv[300] = ["codex.exe"]
        ops.images[300] = r"C:\bin\codex.exe"
    elif case == "npm-wrapper-other-native":
        ops.argv[200] = ["node.exe", r"C:\npm\codex.js"]
        ops.images[200] = r"C:\node\node.exe"
        ops.argv[300] = ["claude.exe"]
        ops.images[300] = r"C:\bin\claude.exe"
    elif case == "outside":
        ops.argv[100] = ["python.exe", "ordinary.py"]
    elif case == "wrong-name":
        ops.argv[100][-1] = "other"
    elif case == "direct-baton":
        ops.parents[900] = 100
    elif case in ("no-host", "spoofed-argv"):
        ops.images[300] = r"C:\Windows\powershell.exe"
        if case == "no-host":
            ops.argv[300] = ["powershell.exe"]
    elif case == "unreadable":
        ops.denied.add(300)
    elif case == "image-denied":
        ops.images[300] = None
    elif case == "hidden-parent":
        del ops.parents[100]
    elif case == "cycle":
        ops.parents[200] = 300
    elif case == "reused":
        ops.times[300] = [30, 30, 31]
    elif case == "parent-newer":
        ops.times[300] = 41
    elif case == "timing-denied":
        ops.times[300] = [30, 30, PermissionError("denied")]
    elif case == "too-deep":
        ops.parents = {pid: pid - 1 for pid in range(800, 901)}
        ops.times = {pid: pid for pid in ops.parents}
        ops.argv = {pid: ["powershell.exe"] for pid in ops.parents}
        ops.images = {pid: "powershell.exe" for pid in ops.parents}
    assert process.launch_origin("ops", win32_ops=ops) == expected


def test_injected_os_errors_fail_closed(monkeypatch):
    class Denied(FakeProcessOps):
        def snapshot(self):
            raise PermissionError("snapshot denied")

        def is_alive(self, pid):
            raise PermissionError("open denied")

        def executable(self, pid):
            raise PermissionError("query denied")

    ops = Denied()
    monkeypatch.setattr(process.os, "getpid", lambda: 900)
    assert process.ancestor_pids(300, win32_ops=ops) == []
    assert not process.is_pid_alive(300, win32_ops=ops)
    assert process.win32_process_executable(300, win32_ops=ops) is None
    assert process.launch_origin("ops", win32_ops=ops) == "unknown"


def test_native_windows_dispatch_is_lazy_and_uses_the_same_boundary(monkeypatch):
    native = NativeWin32()
    ops = native.ops()
    loaded = []

    def load():
        loaded.append(True)
        return ops

    monkeypatch.setattr(process, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setattr(process, "_WIN32_OPS", None)
    monkeypatch.setattr(process, "Win32ProcessOps", load)
    assert loaded == []
    assert process.is_pid_alive(300)
    assert process.process_argv(300) == native.split_result
    assert process.win32_process_executable(300) == native.image
    assert process.ancestor_pids(300) == [300, 200]
    assert loaded == [True]


def test_unavailable_win32_dlls_fail_closed(monkeypatch):
    def unavailable():
        raise OSError("DLL unavailable")

    monkeypatch.setattr(process, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setattr(process, "_WIN32_OPS", None)
    monkeypatch.setattr(process, "Win32ProcessOps", unavailable)
    assert not process.is_pid_alive(300)
    assert process.process_argv(300) == []
    assert process.ancestor_pids(300) == []
    assert process.win32_process_executable(300) is None
    assert process.launch_origin("ops") == "unknown"


@pytest.mark.parametrize("platform", ["linux", "darwin"])
def test_non_windows_process_behavior_is_unchanged(tmp_path, monkeypatch, platform):
    monkeypatch.setattr(process, "sys", SimpleNamespace(platform=platform))
    monkeypatch.setattr(process, "_PROC", tmp_path)
    folder = tmp_path / "300"
    folder.mkdir()
    (folder / "stat").write_bytes(b"300 (weird (name)) S 1 300 300 0\n")
    (folder / "cmdline").write_bytes(b"codex\0two words\0")
    assert process.is_pid_alive(300)
    assert process.ancestor_pids(300) == [300]
    assert process.process_argv(300) == ["codex", "two words"]
    assert process.win32_process_executable(300) is None


@pytest.mark.parametrize(("command", "path", "pathext", "files", "expected"), [
    ("zellij", r'C:\first;"C:\Program Files\bin"', ".EXE;.CMD",
     {r"C:\Program Files\bin\zellij.exe"}, r"C:\Program Files\bin\zellij.exe"),
    ("zellij", r"C:\bin", ".CMD;.EXE", {r"C:\bin\zellij.cmd", r"C:\bin\zellij.exe"}, r"C:\bin\zellij.cmd"),
    (r"C:\bin\zellij.exe", r"C:\other", ".EXE", {r"C:\bin\zellij.exe"}, r"C:\bin\zellij.exe"),
    (r".\zellij", r"C:\bin", ".EXE", {"zellij.exe"}, "zellij.exe"),
    ("zellij.exe", "", ".EXE", {"zellij.exe"}, None),
    ("zellij.exe", ';"";', ".EXE", {"zellij.exe"}, None),
    ("zellij.exe", r"C:\bin", ".EXE", {r"C:\bin\zellij.exe.cmd"}, None),
    ("missing", r"C:\bin", ".EXE", set(), None),
    ("zellij", r"C:\bin", "..\\bad;.EXE", {r"C:\bin\zellij.exe"}, r"C:\bin\zellij.exe"),
])
def test_windows_executable_path_and_pathext_search(command, path, pathext, files, expected):
    normalized = {file.casefold() for file in files}
    assert process.resolve_win_executable(command, path=path, pathext=pathext,
                                          is_file=lambda value: value.casefold() in normalized) == expected


@pytest.mark.parametrize("command", ["", '"zellij.exe"', "zel\0lij", None, True])
def test_windows_executable_rejects_invalid_names(command):
    assert process.resolve_win_executable(command, is_file=lambda _: pytest.fail("unexpected lookup")) is None


def test_windows_executable_environment_defaults_and_unreadable_candidates(monkeypatch):
    monkeypatch.setenv("PATH", r"C:\bin")
    monkeypatch.setenv("PATHEXT", ".EXE")
    assert process.resolve_win_executable("zellij", is_file=lambda _: True) == r"C:\bin\zellij.exe"

    def denied(_):
        raise PermissionError("denied")

    assert process.resolve_win_executable("zellij", is_file=denied) is None


@pytest.mark.parametrize(("argv", "expected"), [
    ([], ""), (["zellij.exe"], "zellij.exe"),
    (["zellij.exe", "two words", ""], 'zellij.exe "two words" ""'),
    (["zellij.exe", 'a"b'], 'zellij.exe a\\"b'),
    (["zellij.exe", "a b\\"], 'zellij.exe "a b' + "\\" * 2 + '"'),
    (["zellij.exe", "λ😀", "&", "%PATH%", "^|"], "zellij.exe λ😀 & %PATH% ^|"),
])
def test_windows_createprocess_quoting(argv, expected):
    assert process.quote_win_cmdline(argv) == expected


@pytest.mark.parametrize("argv", ["zellij.exe", b"zellij.exe", [None], ["a\0b"]])
def test_windows_quoting_rejects_invalid_argv(argv):
    with pytest.raises(ValueError):
        process.quote_win_cmdline(argv)


def test_default_ancestor_pids_verifies_first_edge_against_recycled_parent(monkeypatch):
    ops = FakeProcessOps()
    monkeypatch.setattr(process.os, "getpid", lambda: 900)
    monkeypatch.setattr(process.os, "getppid", lambda: 300)
    # Valid chain respects max_depth while omitting the current PID.
    assert process.ancestor_pids(max_depth=1, win32_ops=ops) == [300]
    assert process.ancestor_pids(max_depth=2, win32_ops=ops) == [300, 200]
    # Recycled parent created after the current process (41 > 40) is rejected on the first edge.
    ops.times[300] = 41
    assert process.ancestor_pids(win32_ops=ops) == []


def test_terminating_a_process_checks_its_creation_time_and_closes_the_handle():
    native = NativeWin32()
    ops = native.ops()

    assert ops.terminate(300, native.created) is True
    assert native.terminated == [(300, 1)]
    assert native.kernel.OpenProcess.calls[-1][0] & 0x0001  # PROCESS_TERMINATE
    assert native.closed == [300]

    # Another process has the PID now, or the process has exited, or it cannot be opened.
    assert ops.terminate(300, native.created + 1) is False
    native.wait = 0
    assert ops.terminate(300, native.created) is False
    native.wait, native.denied = 258, True
    assert ops.terminate(300, native.created) is False
    native.denied, native.terminate_ok = False, 0
    assert ops.terminate(300, native.created) is False
    assert native.terminated == [(300, 1), (300, 1)]
    assert ops.terminate(0, native.created) is False


def test_a_process_tree_is_terminated_root_first_without_recycled_or_unrelated_processes():
    ops = FakeProcessOps()
    # 300 runs the host; 310 and 311 are below it, 320 below 310. 305 is older than 300: it was
    # started by an earlier process with that PID. 900 is below 300 as well; 200 and 100 are above.
    ops.parents.update({310: 300, 311: 300, 320: 310, 305: 300, 306: 305})
    ops.times.update({310: 31, 311: 30, 320: 35, 305: 5, 306: 50})

    assert process.win32_process_tree(300, ops) == [(300, 30), (310, 31), (311, 30), (900, 40), (320, 35)]
    assert process.terminate_win32_tree(300, win32_ops=ops) == [300, 310, 311, 900, 320]
    assert ops.ended == [300, 310, 311, 900, 320]


def test_terminating_a_tree_goes_on_past_processes_that_cannot_be_ended():
    ops = FakeProcessOps()
    ops.parents.update({310: 300, 311: 300})
    ops.times.update({310: 31, 311: OSError("gone")})
    ops.refused = {300: True, 900: PermissionError("denied")}

    assert process.terminate_win32_tree(300, win32_ops=ops) == [310]
    assert process.terminate_win32_tree(0, win32_ops=ops) == []
    ops.times[300] = None  # the host has exited: nothing is known to be below it
    assert process.terminate_win32_tree(300, win32_ops=ops) == [310][:0]


def test_win32_job_ends_members_and_preserves_a_breakaway_worker():
    native = NativeWin32Job()
    job = native.ops()

    assert native.limit_flags == 0x00000800  # JOB_OBJECT_LIMIT_BREAKAWAY_OK
    assert native.limit_size == ctypes.sizeof(process._JobExtendedLimitInformation)
    job.assign_process(456)
    job.resume_process(456)
    native.spawn_child(457, creation_flags=0)
    native.spawn_child(458, creation_flags=process.WIN32_CREATE_BREAKAWAY_FROM_JOB)

    job.terminate()

    assert native.events.index(("assign", 456)) < native.events.index(("resume", 700))
    assert native.terminated_members == {456, 457}
    assert native.breakaways == {458}
    job.close()
    assert native.closed == [456, 900, 700, 800]


def test_win32_job_closes_when_breakaway_configuration_fails():
    native = NativeWin32Job()
    native.set_ok = False

    with pytest.raises(OSError, match="SetInformationJobObject failed"):
        native.ops()

    assert native.closed == [800]


def test_win32_job_limits_match_the_64_bit_windows_layout():
    if ctypes.sizeof(ctypes.c_void_p) != 8:
        pytest.skip("checks the 64-bit Windows job ABI")

    assert ctypes.sizeof(process._JobBasicLimitInformation) == 64
    assert ctypes.sizeof(process._IoCounters) == 48
    assert ctypes.sizeof(process._JobExtendedLimitInformation) == 144
