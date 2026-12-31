"""Windows policy and ctypes calls exercised on Linux without Windows DLLs."""

from dataclasses import replace
import ctypes
import io
import json
import os
from pathlib import Path, PureWindowsPath
import stat
import subprocess
from types import SimpleNamespace

import pytest

from portula import config, files, process, state, win32
from portula.cli import main
from portula.hooks import _safe_non_symlink_path
from portula.store import _check_db_symlinks
from portula.validation import PortulaError

SID = "S-1-5-21-123-456-789-1001"
OTHER = "S-1-1-0"
PRIVATE = win32.SecurityInfo(SID, (win32.Ace(SID, 0x1F01FF),))


def windows_error(code):
    cls = {2: FileNotFoundError, 3: FileNotFoundError, 5: PermissionError,
           183: FileExistsError}.get(code, OSError)
    error = cls(f"Windows error {code}")
    error.winerror = code
    return error


class FakeWindows:
    """Real disposable files with deterministic Windows security, locking and time."""

    def __init__(self):
        self.now = 0.0
        self.sleeps = []
        self.folders = {}
        self.reparse = set()
        self.security = {}
        self.opened = []
        self.handles = {}
        self.held = {}
        self.closed = []
        self.lock_calls = []
        self.unlock_calls = []
        self.replace_errors = []
        self.replace_calls = []
        self.private_created = []
        self.on_sleep = None
        self.ops = win32.Win32Ops(
            known_folder=self.folders.get,
            attributes=lambda path: win32.FILE_ATTRIBUTE_REPARSE_POINT if path in self.reparse else 0,
            current_user_sid=lambda: SID,
            security=lambda path: self.security.get(path, PRIVATE),
            mkdir=self.mkdir, create_file=self.create_file,
            open_lock=self.open_lock, close=self.close,
            lock=self.lock, unlock=self.unlock, replace=self.replace,
            named_pipe_exists=lambda name: False,
            monotonic=lambda: self.now, sleep=self.sleep,
        )

    def mkdir(self, path):
        path.mkdir()
        self.private_created.append(path)

    def create_file(self, path):
        result = path.open("x+b")
        self.private_created.append(path)
        return result

    def open_lock(self, path, write):
        self.opened.append((path, write))
        fd = os.open(path, os.O_RDWR | os.O_CREAT if write else os.O_RDONLY, 0o600)
        os.set_inheritable(fd, False)
        self.handles[fd] = path
        return fd

    def close(self, handle):
        self.closed.append(handle)
        self.handles.pop(handle)
        self.held.pop(handle, None)
        os.close(handle)

    def lock(self, handle, flags, offset, length):
        self.lock_calls.append((handle, flags, offset, length))
        assert flags & win32.LOCKFILE_FAIL_IMMEDIATELY
        exclusive = bool(flags & win32.LOCKFILE_EXCLUSIVE_LOCK)
        if any(self.handles[h] == self.handles[handle] and (exclusive or is_exclusive)
               for h, is_exclusive in self.held.items()):
            raise windows_error(33)
        self.held[handle] = exclusive

    def unlock(self, handle, offset, length):
        self.unlock_calls.append((handle, offset, length))
        del self.held[handle]

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.now += seconds
        if self.on_sleep:
            callback, self.on_sleep = self.on_sleep, None
            callback()

    def replace(self, source, target):
        self.replace_calls.append((source, target))
        if self.replace_errors:
            raise windows_error(self.replace_errors.pop(0))
        os.replace(source, target)


@pytest.fixture
def windows(monkeypatch):
    fake = FakeWindows()
    monkeypatch.setattr(win32, "is_windows", lambda: True)
    monkeypatch.setattr(win32, "_ops", fake.ops)
    yield fake
    # Also clean up if a failing test leaves an owned native-handle stand-in.
    leaked = list(fake.handles)
    for handle in leaked:
        fake.close(handle)
    assert not leaked


@pytest.mark.parametrize("config_file,variable", [(False, "LOCALAPPDATA"), (True, "APPDATA")])
@pytest.mark.parametrize("base", [r"C:\Users\someone\AppData", r"\\server\share\profile"])
def test_default_windows_paths(windows, config_file, variable, base):
    env = {variable: base, "HOME": "/ignored", "XDG_STATE_HOME": "/ignored"}
    if config_file:
        actual = config.user_config_path(env)
        expected = PureWindowsPath(base) / "portula" / "portula.toml"
    else:
        actual = state.user_directory(env, "XDG_STATE_HOME", ".local/state")
        expected = PureWindowsPath(base) / "portula"
    assert PureWindowsPath(str(actual)) == expected


@pytest.mark.parametrize("raw", ["", "relative", "C:relative", r"\rooted"])
@pytest.mark.parametrize("config_file,variable,option", [
    (False, "LOCALAPPDATA", "--state-dir"), (True, "APPDATA", "--config"),
])
def test_known_folder_fallback_and_actionable_failure(windows, raw, config_file, variable, option):
    env = {variable: raw}
    windows.folders[variable] = r"C:\profile"
    assert PureWindowsPath(str(win32.default_directory(env, config=config_file))) == PureWindowsPath(r"C:\profile\portula")
    for fallback in (None, "relative", "C:relative", r"\rooted"):
        windows.folders[variable] = fallback
        with pytest.raises(PortulaError, match=option):
            win32.default_directory(env, config=config_file)


def test_known_folder_api_failure_is_actionable(windows):
    def unavailable(variable):
        raise windows_error(5)
    with pytest.raises(PortulaError, match="LOCALAPPDATA.*--state-dir"):
        win32.default_directory({}, ops=replace(windows.ops, known_folder=unavailable))
    with pytest.raises(PortulaError, match="APPDATA.*--config"):
        config._find_user_config({})


@pytest.mark.parametrize("source", ["mode", "attributes", "mount-tag", "symlink-tag", "handle"])
def test_python_311_reparse_metadata_and_open_handle(windows, tmp_path, source):
    path = tmp_path / "object"
    path.mkdir()
    info = SimpleNamespace(st_mode=stat.S_IFLNK if source == "mode" else stat.S_IFDIR,
                           st_file_attributes=0x400 if source == "attributes" else 0,
                           st_reparse_tag={"mount-tag": 0xA0000003, "symlink-tag": 0xA000000C}.get(source, 0))
    calls = []
    ops = replace(windows.ops, lstat=lambda p: info,
                  attributes=lambda p: calls.append(p) or 0x400)
    assert win32.is_reparse_point(path, ops=ops)
    assert calls == ([path] if source == "handle" else [])


def test_reparse_inspection_missing_and_access_errors(windows, tmp_path):
    missing = tmp_path / "missing"
    assert not win32.is_reparse_point(missing)
    existing = tmp_path / "object"
    existing.touch()
    def failure(path):
        raise windows_error(5)
    with pytest.raises(PortulaError, match="cannot inspect"):
        win32.refuse_reparse_points(existing, ops=replace(windows.ops, attributes=failure))
    def vanished(path):
        raise windows_error(2)
    assert not win32.is_reparse_point(existing, ops=replace(windows.ops, attributes=vanished))


@pytest.mark.parametrize("suffix", ["file", "../file", "../missing/file"])
def test_junction_is_refused_before_dotdot(windows, tmp_path, suffix):
    junction = tmp_path / "junction"
    junction.mkdir()
    windows.reparse.add(junction)
    candidate = junction / suffix
    with pytest.raises(PortulaError, match="refusing symlink or reparse point"):
        state._check_non_symlink_path(candidate)
    with pytest.raises(PortulaError, match="reparse point"):
        files.atomic_write(candidate, "must not write")
    assert _safe_non_symlink_path(candidate) is None
    assert not (tmp_path / "file").exists()


@pytest.mark.parametrize("suffix", ["", "-wal", "-shm", "-journal"])
def test_sqlite_sidecars_refuse_reparse_points(windows, tmp_path, suffix):
    database = tmp_path / "portula.sqlite3"
    suspect = tmp_path / (database.name + suffix)
    suspect.touch()
    windows.reparse.add(suspect)
    with pytest.raises(PortulaError, match="store: refusing.*reparse point"):
        _check_db_symlinks(database)


def test_sidecar_parent_junction_before_dotdot(windows, tmp_path):
    junction = tmp_path / "junction"
    junction.mkdir()
    windows.reparse.add(junction)
    with pytest.raises(PortulaError, match="reparse point"):
        _check_db_symlinks(junction / ".." / "portula.sqlite3")


@pytest.mark.parametrize("explicit", [False, True])
def test_config_refuses_junction_parent_even_when_file_absent(windows, tmp_path, monkeypatch, explicit):
    junction = tmp_path / "junction"
    junction.mkdir()
    windows.reparse.add(junction)
    candidate = junction / ".." / "portula.toml"
    monkeypatch.setattr(config, "user_config_path", lambda env: candidate)
    with pytest.raises(PortulaError, match="config: refusing.*reparse point"):
        config.load_config(tmp_path, config_path=candidate if explicit else None,
                           state_dir=tmp_path / "state")


@pytest.mark.parametrize("mask", [1, 2, 4, 8, 0x10, 0x40, 0x80, 0x100, 0x10000,
                                   0x40000, 0x80000, 0x10000000, 0x20000000, 0x40000000, 0x80000000])
@pytest.mark.parametrize("flags", [0, 8, 16])
def test_untrusted_private_grants_are_refused(windows, tmp_path, mask, flags):
    path = tmp_path / "state"
    # Even an inheritance-only ACE could expose newly created children.
    windows.security[path] = win32.SecurityInfo(SID, (win32.Ace(OTHER, mask, flags=flags),))
    with pytest.raises(PortulaError, match="other users can access"):
        win32.check_private(path)


@pytest.mark.parametrize("security,message", [
    (win32.SecurityInfo(OTHER, PRIVATE.dacl), "another user"),
    (win32.SecurityInfo(SID, None), "null DACL"),
    (win32.SecurityInfo(SID, (), False), "missing"),
    (win32.SecurityInfo(SID, (win32.Ace(SID, 1, kind=5),)), "unsupported"),
])
def test_unsafe_owner_or_dacl_is_refused(windows, tmp_path, security, message):
    path = tmp_path / "state"
    windows.security[path] = security
    with pytest.raises(PortulaError, match=message):
        state._check_private(path, is_project_store=True)


@pytest.mark.parametrize("entries", [PRIVATE.dacl, (),
    (win32.Ace(OTHER, 0x1F01FF, kind=1), win32.Ace(SID, 0x1F01FF)),
    (win32.Ace(OTHER, 0x120000), win32.Ace(SID, 0x1F01FF)),
])
def test_private_dacls_are_accepted(windows, tmp_path, entries):
    path = tmp_path / "state"
    windows.security[path] = win32.SecurityInfo(SID, entries)
    win32.check_private(path)


def test_denies_do_not_cancel_untrusted_grants(windows, tmp_path):
    windows.security[tmp_path] = win32.SecurityInfo(SID, (
        win32.Ace(OTHER, 1, kind=1), win32.Ace(OTHER, 1)))
    with pytest.raises(PortulaError, match="other users"):
        win32.check_private(tmp_path)


def test_readonly_store_does_not_create_lock_or_directories(windows, tmp_path):
    root = tmp_path / "absent"
    roots = state.StateRoots(tmp_path, root, None)
    with state.read_locked(roots, lambda: "read") as result:
        assert result == "read"
    assert windows.opened == [(root / "store.lock", False)]
    assert not root.exists()
    root.mkdir()
    with state.store_locked(roots):
        pass
    assert list(root.iterdir()) == []


def test_private_creation_and_security_checks_cover_store_files(windows, tmp_path):
    root = tmp_path / "nested" / "state"
    roots = state.StateRoots(tmp_path, root, None)
    with state.store_locked(roots, write=True):
        state.claim(roots)
    assert root in windows.private_created and root.parent in windows.private_created
    assert json.loads((root / "store.json").read_text()) == {"format": state.STORE_FORMAT}
    assert windows.lock_calls[0][1:] == (3, 0, 1)
    windows.security[root / "store.json"] = win32.SecurityInfo(OTHER, PRIVATE.dacl)
    with pytest.raises(PortulaError, match="another user"):
        with state.read_locked(roots, lambda: None):
            pass


@pytest.mark.parametrize("first_exclusive,second_exclusive,blocked", [
    (False, False, False), (False, True, True), (True, False, True), (True, True, True),
])
def test_shared_exclusive_contention(windows, tmp_path, first_exclusive, second_exclusive, blocked):
    path = tmp_path / "store.lock"
    path.touch()
    first = win32.acquire_file_lock(path, exclusive=first_exclusive)
    try:
        assert not os.get_inheritable(first.handle)
        if blocked:
            with pytest.raises(PortulaError, match="timed out after 0s"):
                win32.acquire_file_lock(path, exclusive=second_exclusive, timeout=0)
        else:
            second = win32.acquire_file_lock(path, exclusive=second_exclusive)
            win32.release_file_lock(second)
    finally:
        win32.release_file_lock(first)
    assert not windows.sleeps
    assert all(call[2:] == (0, 1) for call in windows.lock_calls)


def test_deadline_retry_and_recovery(windows, tmp_path):
    path = tmp_path / "store.lock"
    first = win32.acquire_file_lock(path, exclusive=True)
    windows.on_sleep = lambda: win32.release_file_lock(first)
    second = win32.acquire_file_lock(path, exclusive=True, timeout=0.12)
    assert windows.sleeps == [0.05]
    win32.release_file_lock(second)
    first = win32.acquire_file_lock(path, exclusive=True)
    windows.sleeps.clear()
    try:
        with pytest.raises(PortulaError, match="timed out after 0.12s"):
            win32.acquire_file_lock(path, exclusive=False, timeout=0.12)
        assert windows.sleeps == pytest.approx([0.05, 0.05, 0.02])
        assert windows.now == pytest.approx(0.17)
    finally:
        win32.release_file_lock(first)


def test_lock_permission_errors_fail_fast_and_close(windows, tmp_path):
    def denied(*args):
        raise windows_error(5)
    with pytest.raises(PermissionError):
        win32.acquire_file_lock(tmp_path / "store.lock", exclusive=True,
                                ops=replace(windows.ops, lock=denied))
    assert not windows.sleeps and len(windows.closed) == 1


def test_unlock_error_still_closes(windows, tmp_path):
    def denied(*args):
        raise windows_error(5)
    lock = win32.acquire_file_lock(tmp_path / "store.lock", exclusive=True,
                                   ops=replace(windows.ops, unlock=denied))
    with pytest.raises(PermissionError):
        win32.release_file_lock(lock)
    assert not windows.handles


@pytest.mark.parametrize("first_error", [False, True])
def test_consistent_read_retries_a_first_writer_result_or_error(windows, tmp_path, first_error):
    roots = state.StateRoots(tmp_path, tmp_path / "state", None)
    reads = []
    def inspect():
        reads.append(len(windows.held))
        if len(reads) == 1:
            # A first writer arrives during the lockless read and commits an identity.
            with state.store_locked(roots, write=True):
                state.claim(roots)
            if first_error:
                raise PortulaError("discard this overlapping read error")
            return "stale"
        return "committed"
    with state.read_locked(roots, inspect) as result:
        assert result == "committed"
        assert len(windows.held) == 1
    assert reads == [0, 1]
    assert not windows.held
    assert [write for _, write in windows.opened] == [False, True, False]


@pytest.mark.parametrize("errors", [[32], [303], [32, 303]])
def test_atomic_replace_retries_transient_errors(windows, tmp_path, errors):
    source, target = tmp_path / "temp", tmp_path / "target"
    source.write_text("new")
    target.write_text("old")
    windows.replace_errors = errors.copy()
    win32.atomic_replace(source, target)
    assert target.read_text() == "new" and not source.exists()
    assert windows.sleeps == [0.05] * len(errors)
    assert len(windows.replace_calls) == len(errors) + 1


def test_replace_deadline_preserves_source_and_target(windows, tmp_path):
    source, target = tmp_path / "temp", tmp_path / "target"
    source.write_text("new")
    target.write_text("old")
    windows.replace_errors = [32] * 10
    with pytest.raises(OSError) as caught:
        win32.atomic_replace(source, target, timeout=0.12)
    assert caught.value.winerror == 32
    assert windows.sleeps == pytest.approx([0.05, 0.05, 0.02])
    assert len(windows.replace_calls) == 4
    assert source.read_text() == "new" and target.read_text() == "old"


@pytest.mark.parametrize("error", [5, 2, 87])
def test_atomic_write_cleans_up_and_fails_fast(windows, tmp_path, error):
    target = tmp_path / "value"
    target.write_text("old")
    windows.replace_errors = [error]
    with pytest.raises(PortulaError, match="cannot write"):
        files.atomic_write(target, "new")
    assert target.read_text() == "old"
    assert list(tmp_path.glob(".value.*.tmp")) == []
    assert len(windows.replace_calls) == 1 and not windows.sleeps


def test_atomic_write_uses_closed_private_same_directory_temp(windows, tmp_path):
    target = tmp_path / "new" / "value"
    original_create = windows.ops.create_file
    opened = []
    def create(path):
        handle = original_create(path)
        opened.append(handle)
        return handle
    def replace_closed(source, destination):
        assert opened[0].closed
        assert Path(source).parent == destination.parent
        os.replace(source, destination)
    win32._ops = replace(windows.ops, create_file=create, replace=replace_closed)
    files.atomic_write(target, "new")
    assert target.read_text() == "new"
    assert list(target.parent.iterdir()) == [target]


@pytest.mark.parametrize("selection", ["config", "env", "flag"])
def test_cli_state_precedence_and_explicit_config(windows, tmp_path, monkeypatch, selection):
    cfg = tmp_path / "portula.toml"
    cfg.write_text('state_dir = "configured"\n')
    monkeypatch.chdir(tmp_path)
    if selection in ("env", "flag"):
        monkeypatch.setenv("PORTULA_STATE_DIR", str(tmp_path / "environment"))
    args = ["config", "show", "--json", "--config", str(cfg)]
    if selection == "flag":
        args += ["--state-dir", str(tmp_path / "flag")]
    out, err = io.StringIO(), io.StringIO()
    assert main(args, stdout=out, stderr=err) == 0, err.getvalue()
    shown = json.loads(out.getvalue())
    assert shown["config_path"] == str(cfg)
    assert shown["state_root"] == str(tmp_path / {"config": "configured", "env": "environment", "flag": "flag"}[selection])
    assert not Path(shown["state_root"]).exists()


@pytest.mark.parametrize("installed", [True, False])
def test_cli_git_discovery_uses_only_the_path_exe(windows, tmp_path, monkeypatch, installed):
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / ".git").mkdir()
    planted = repo / "git.exe"
    planted.touch()
    monkeypatch.chdir(repo)
    path = r"C:\Git\bin"
    native = path + r"\git.exe"
    executables = {path + r"\git.cmd"}
    if installed:
        executables.add(native)
    resolve = process.resolve_win_executable

    def resolve_from_files(command, **options):
        return resolve(command, **{**options, "is_file": executables.__contains__})

    monkeypatch.setattr(process, "resolve_win_executable", resolve_from_files)
    launched = []

    def run(argv, **options):
        # Model a bare-name launch selecting the local file. Neither file is executed.
        launched.append(str(planted) if argv[0] == "git" and planted.is_file() else argv[0])
        output = ".git" if argv[-1] == "--git-common-dir" else str(repo)
        return subprocess.CompletedProcess(argv, 0, output, "")

    monkeypatch.setattr(subprocess, "run", run)
    config_file = tmp_path / "portula.toml"
    config_file.touch()
    out, err = io.StringIO(), io.StringIO()
    assert main(
        ["config", "show", "--json", "--config", str(config_file), "--state-dir", str(tmp_path / "state")],
        env={"HOME": str(tmp_path), "PATH": path}, stdout=out, stderr=err,
    ) == 0, err.getvalue()
    assert launched == ([native, native] if installed else [])


class Function:
    """A ctypes function-shaped callable that records its configured ABI."""

    def __init__(self, call):
        self.call = call

    def __call__(self, *args):
        return self.call(*args)


class Dlls:
    """Fake DLL entry points write real ctypes output buffers."""

    def __init__(self):
        self.calls = []
        self.buffers = []
        self.error = 122
        self.attrs = 0
        self.dacl_present = True
        self.null_dacl = False
        self.entries = [win32.Ace(SID, 0x1F01FF)]
        self.owner = SID
        self.library = SimpleNamespace()
        self.pointer_sids = {}
        self.sid = ctypes.create_string_buffer(b"owner")
        self.owner_sid = ctypes.create_string_buffer(b"file-owner")
        self.buffers.append(self.sid)
        self.buffers.append(self.owner_sid)
        self.pointer_sids[ctypes.addressof(self.sid)] = SID

    @staticmethod
    def put(pointer, value, kind=ctypes.c_void_p):
        ctypes.cast(pointer, ctypes.POINTER(kind))[0] = value

    def text(self, pointer, value):
        buffer = ctypes.create_unicode_buffer(value)
        self.buffers.append(buffer)
        self.put(pointer, ctypes.addressof(buffer))

    def function(self, name, *args):
        self.calls.append((name, args))
        if name == "CreateFileW":
            return 101
        if name == "GetCurrentProcess":
            return 7
        if name == "GetFileInformationByHandleEx":
            ctypes.cast(args[2], ctypes.POINTER(win32._AttributeTag)).contents.attributes = self.attrs
        elif name == "OpenProcessToken":
            self.put(args[2], 102)
        elif name == "GetTokenInformation":
            self.put(args[4], 32, win32._DWORD)
            if args[2] is None:
                return 0
            self.put(args[2], ctypes.addressof(self.sid))
        elif name == "ConvertSidToStringSidW":
            pointer = args[0].value if isinstance(args[0], ctypes.c_void_p) else args[0]
            self.text(args[1], self.pointer_sids[pointer])
        elif name == "ConvertStringSecurityDescriptorToSecurityDescriptorW":
            self.put(args[2], 103)
        elif name == "GetSecurityInfo":
            self.pointer_sids[ctypes.addressof(self.owner_sid)] = self.owner
            self.put(args[3], ctypes.addressof(self.owner_sid))
            self.put(args[7], 104)
            return 0
        elif name == "GetSecurityDescriptorDacl":
            self.put(args[1], self.dacl_present, win32._BOOL)
            acl = win32._Acl(count=len(self.entries))
            self.buffers.append(acl)
            self.put(args[2], None if self.null_dacl else ctypes.addressof(acl))
        elif name == "GetAce":
            entry = self.entries[args[1]]
            buffer = ctypes.create_string_buffer(24)
            header = win32._AceHeader.from_buffer(buffer)
            header.kind, header.flags, header.size = entry.kind, entry.flags, 24
            win32._DWORD.from_buffer(buffer, 4).value = entry.mask
            self.pointer_sids[ctypes.addressof(buffer) + 8] = entry.sid
            self.buffers.append(buffer)
            self.put(args[2], ctypes.addressof(buffer))
        elif name == "SHGetKnownFolderPath":
            self.text(args[3], r"C:\profile")
            return 0
        return 1

    def dll(self, name, **kwargs):
        class Library:
            def __getattr__(_, function_name):
                if not hasattr(self.library, function_name):
                    setattr(self.library, function_name,
                            Function(lambda *args: self.function(function_name, *args)))
                return getattr(self.library, function_name)
        return Library()

    def native(self):
        return win32._Native(dll=self.dll, error=windows_error, last_error=lambda: self.error)


def test_ctypes_token_owner_dacl_and_memory_lifetime(tmp_path):
    dlls = Dlls()
    native = dlls.native()
    assert native.current_user_sid() == SID
    assert native.security(tmp_path) == PRIVATE
    assert native.known_folder("APPDATA") == r"C:\profile"
    assert dlls.library.CreateFileW.restype is ctypes.c_void_p
    assert len(dlls.library.GetSecurityInfo.argtypes) == 8
    calls = [name for name, args in dlls.calls]
    assert calls.count("GetTokenInformation") == 2
    assert calls.count("CloseHandle") == 2
    assert calls.count("LocalFree") == 4  # token SID, ACE SID, owner SID, security descriptor
    assert calls.count("CoTaskMemFree") == 1


@pytest.mark.parametrize("error, present", [(0, True), (2, False), (121, True), (5, None)])
def test_native_named_pipe_probe_without_connecting(error, present):
    dlls = Dlls()
    native = dlls.native()
    name = r"\\.\pipe\C:\State\zellij\sock\contract_version_1\portula-ops"
    dlls.error = error
    calls = []

    def wait(pipe, milliseconds):
        calls.append((pipe, milliseconds))
        return error == 0

    dlls.library.WaitNamedPipeW.call = wait
    if present is None:
        with pytest.raises(OSError) as exc:
            native.named_pipe_exists(name)
        assert exc.value.winerror == error
    else:
        assert native.named_pipe_exists(name) is present
    assert calls == [(name, 1)]
    assert dlls.calls == []


@pytest.mark.parametrize("write", [False, True])
def test_native_lock_open_mode_flags_and_noninheritance(tmp_path, write):
    dlls = Dlls()
    native = dlls.native()
    captured = []
    original = dlls.library.CreateFileW.call
    def create(*args):
        security = ctypes.cast(args[3], ctypes.POINTER(win32._SecurityAttributes)).contents if args[3] else None
        captured.append((args[1], args[2], args[4], args[5], security.inherit if security else None))
        return original(*args)
    dlls.library.CreateFileW.call = create
    handle = native.open_lock(tmp_path / "store.lock", write)
    native.close(handle)
    assert captured == [(0xC0020000 if write else 0x80020000, 3, 4 if write else 3,
                         win32.FILE_FLAG_OPEN_REPARSE_POINT | win32.FILE_FLAG_BACKUP_SEMANTICS,
                         0 if write else None)]
    assert [args[0] for name, args in dlls.calls if name == "ConvertStringSecurityDescriptorToSecurityDescriptorW"] == (
        [f"O:{SID}D:P(A;;FA;;;{SID})"] if write else [])


def test_native_directory_creation_protects_and_inherits_user_dacl(tmp_path):
    dlls = Dlls()
    native = dlls.native()
    captured = []
    def mkdir(path, pointer):
        security = ctypes.cast(pointer, ctypes.POINTER(win32._SecurityAttributes)).contents
        captured.append((path, security.inherit, security.descriptor))
        return 1
    dlls.library.CreateDirectoryW.call = mkdir
    native.mkdir(tmp_path)
    assert captured == [(str(tmp_path), 0, 103)]
    assert [args[0] for name, args in dlls.calls if name == "ConvertStringSecurityDescriptorToSecurityDescriptorW"] == [f"O:{SID}D:P(A;OICI;FA;;;{SID})"]
    assert ("LocalFree", (103,)) in dlls.calls


@pytest.mark.parametrize("attributes", [0x400, 0x10])
def test_native_open_checks_opened_object_and_closes_on_rejection(tmp_path, attributes):
    dlls = Dlls()
    native = dlls.native()
    dlls.attrs = attributes
    with pytest.raises(PortulaError):
        native.open_lock(tmp_path / "lock", False)
    assert ("CloseHandle", (101,)) in dlls.calls


@pytest.mark.parametrize("case", ["owner", "null", "missing", "grant", "unknown"])
def test_native_decoded_security_rejections(tmp_path, case):
    dlls = Dlls()
    native = dlls.native()
    if case == "owner":
        dlls.owner = OTHER
    elif case == "null":
        dlls.null_dacl = True
    elif case == "missing":
        dlls.dacl_present = False
    elif case == "grant":
        dlls.entries = [win32.Ace(OTHER, 1)]
    else:
        dlls.entries = [win32.Ace(SID, 1, kind=5)]
    with pytest.raises(PortulaError):
        native.open_lock(tmp_path / "lock", False)
    assert ("CloseHandle", (101,)) in dlls.calls
    assert any(name == "LocalFree" and args[0].value == 104
               for name, args in dlls.calls if isinstance(args[0] if args else None, ctypes.c_void_p))


def test_native_lockfileex_unlockfileex_fixed_range(tmp_path):
    dlls = Dlls()
    native = dlls.native()
    calls = []
    def capture(kind, *args):
        overlapped = ctypes.cast(args[-1], ctypes.POINTER(win32._Overlapped)).contents
        calls.append((kind, args[:-1], overlapped.offset, overlapped.offset_high, overlapped.event))
        return 1
    dlls.library.LockFileEx.call = lambda *args: capture("lock", *args)
    dlls.library.UnlockFileEx.call = lambda *args: capture("unlock", *args)
    native.lock(101, 1, 0, 1)
    native.lock(101, 3, 0, 1)
    native.unlock(101, 0, 1)
    assert calls == [("lock", (101, 1, 0, 1, 0), 0, 0, None),
                     ("lock", (101, 3, 0, 1, 0), 0, 0, None),
                     ("unlock", (101, 0, 1, 0), 0, 0, None)]


@pytest.mark.parametrize("call", ["GetFileInformationByHandleEx", "GetSecurityDescriptorDacl", "GetAce"])
def test_native_inspection_errors_close_handles_and_free_descriptors(tmp_path, call):
    dlls = Dlls()
    native = dlls.native()
    dlls.error = 5
    getattr(dlls.library, call).call = lambda *args: 0
    with pytest.raises(PermissionError):
        native.security(tmp_path)
    assert ("CloseHandle", (101,)) in dlls.calls
    if call != "GetFileInformationByHandleEx":
        assert any(name == "LocalFree" and isinstance(args[0], ctypes.c_void_p) and args[0].value == 104
                   for name, args in dlls.calls)


def test_native_createfile_failure_does_not_close_invalid_handle(tmp_path):
    dlls = Dlls()
    native = dlls.native()
    dlls.error = 2
    dlls.library.CreateFileW.call = lambda *args: ctypes.c_void_p(-1).value
    with pytest.raises(FileNotFoundError):
        native.open_lock(tmp_path / "missing", False)
    assert not any(name == "CloseHandle" for name, args in dlls.calls)


def test_native_security_api_return_code_is_not_last_error(tmp_path):
    dlls = Dlls()
    native = dlls.native()
    dlls.error = 122
    dlls.library.GetSecurityInfo.call = lambda *args: 5
    with pytest.raises(PermissionError):
        native.security(tmp_path)
    assert ("CloseHandle", (101,)) in dlls.calls


@pytest.mark.parametrize("second_call", [False, True])
def test_native_token_failures_close_token(second_call):
    dlls = Dlls()
    native = dlls.native()
    original = dlls.library.GetTokenInformation.call
    def query(*args):
        if second_call and args[2] is None:
            return original(*args)
        dlls.error = 5
        return 0
    dlls.library.GetTokenInformation.call = query
    with pytest.raises(PermissionError):
        native.current_user_sid()
    assert any(name == "CloseHandle" and args[0].value == 102 for name, args in dlls.calls)


def test_native_known_folder_failure_frees_allocated_buffer():
    dlls = Dlls()
    native = dlls.native()
    def lookup(*args):
        dlls.text(args[3], "unused")
        return -1
    dlls.library.SHGetKnownFolderPath.call = lookup
    with pytest.raises(OSError, match="HRESULT"):
        native.known_folder("LOCALAPPDATA")
    assert any(name == "CoTaskMemFree" for name, args in dlls.calls)


def test_native_reparse_attributes_and_security_refusal(tmp_path):
    dlls = Dlls()
    native = dlls.native()
    dlls.attrs = 0x400
    assert native.attributes(tmp_path) == 0x400
    with pytest.raises(PortulaError, match="reparse point"):
        native.security(tmp_path)
    assert [args for name, args in dlls.calls if name == "CloseHandle"] == [(101,), (101,)]


def test_native_private_file_create_new_and_fd_ownership(tmp_path, monkeypatch):
    import sys
    dlls = Dlls()
    native = dlls.native()
    path = tmp_path / "temp"
    descriptors = []
    def convert(handle, flags):
        assert handle == 101
        assert flags & os.O_NOINHERIT
        fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_EXCL, 0o600)
        descriptors.append(fd)
        return fd
    monkeypatch.setattr(os, "O_BINARY", 0, raising=False)
    monkeypatch.setattr(os, "O_NOINHERIT", 0x80, raising=False)
    monkeypatch.setitem(sys.modules, "msvcrt", SimpleNamespace(open_osfhandle=convert))
    with native.create_file(path) as handle:
        handle.write(b"private")
    assert path.read_bytes() == b"private"
    with pytest.raises(OSError):
        os.fstat(descriptors[0])
    creation = [args for name, args in dlls.calls if name == "CreateFileW"]
    assert creation[0][2] == 0 and creation[0][4] == 1  # no sharing, CREATE_NEW
    assert ("CloseHandle", (101,)) not in dlls.calls  # fd now owns the handle


def test_directory_creation_race_rechecks_security(windows, tmp_path):
    path = tmp_path / "state"
    def racing_mkdir(candidate):
        candidate.mkdir()
        windows.security[candidate] = win32.SecurityInfo(OTHER, PRIVATE.dacl)
        raise FileExistsError(str(candidate))
    with pytest.raises(PortulaError, match="another user"):
        win32.make_private_directory(path, ops=replace(windows.ops, mkdir=racing_mkdir))


def test_windows_tilde_uses_injected_profile(windows, tmp_path):
    assert state.expand_home(r"~\state", {"USERPROFILE": str(tmp_path)}) == tmp_path / "state"


@pytest.mark.skipif(os.name == "nt", reason="exercises POSIX O_NOFOLLOW and modes")
def test_posix_dispatch_never_loads_windows_dlls(tmp_path, monkeypatch):
    monkeypatch.setattr(win32, "is_windows", lambda: False)
    def forbidden():
        raise AssertionError("Windows DLL boundary reached on POSIX")
    monkeypatch.setattr(win32, "get_ops", forbidden)
    root = tmp_path / "state"
    roots = state.StateRoots(tmp_path, root, None)
    with state.store_locked(roots, write=True):
        state.claim(roots)
    with state.read_locked(roots, lambda: state.read_store_format(root)) as result:
        assert result == state.STORE_FORMAT
    assert stat.S_IMODE(root.stat().st_mode) == 0o700
    assert stat.S_IMODE((root / "store.json").stat().st_mode) == 0o600


def test_consistent_read_does_not_retry_an_unrelated_error(windows, tmp_path):
    roots = state.StateRoots(tmp_path, tmp_path / "state", None)
    calls = []
    def inspect():
        calls.append(True)
        raise PortulaError("real failure")
    with pytest.raises(PortulaError, match="real failure"):
        with state.read_locked(roots, inspect):
            pytest.fail("failed read must not yield")
    assert calls == [True] and not roots.state_root.exists()


def test_native_file_creation_failure_cleans_its_empty_file(tmp_path, monkeypatch):
    import sys
    dlls = Dlls()
    native = dlls.native()
    path = tmp_path / "temp"
    path.touch()  # Stand in for the successful CREATE_NEW below.
    monkeypatch.setitem(sys.modules, "msvcrt", SimpleNamespace())
    dlls.attrs = 0x400
    with pytest.raises(PortulaError, match="reparse point"):
        native.create_file(path)
    assert not path.exists()
    assert ("CloseHandle", (101,)) in dlls.calls
