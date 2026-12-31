"""Private Windows files and byte-range locks, with an injectable OS boundary.

Importing this module never loads a Windows DLL. ``Win32Ops`` is the boundary used
by policy code; ``_Native`` contains only the ctypes ABI and resource ownership.
"""

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
import ctypes
import ntpath
import os
from pathlib import Path, PureWindowsPath
import stat
import sys
import time
from typing import BinaryIO
import uuid

from .validation import PortulaError

FILE_ATTRIBUTE_REPARSE_POINT = 0x400
DRIVE_FIXED = 3
IO_REPARSE_TAG_MOUNT_POINT = 0xA0000003
IO_REPARSE_TAG_SYMLINK = 0xA000000C
FILE_FLAG_OPEN_REPARSE_POINT = 0x00200000
FILE_FLAG_BACKUP_SEMANTICS = 0x02000000
LOCKFILE_FAIL_IMMEDIATELY = 1
LOCKFILE_EXCLUSIVE_LOCK = 2
ERROR_FILE_NOT_FOUND = 2
ERROR_LOCK_VIOLATION = 33
ERROR_SHARING_VIOLATION = 32
ERROR_SEM_TIMEOUT = 121
ERROR_DELETE_PENDING = 303
LOCK_POLL = 0.05
REPLACE_TIMEOUT = 1.0
# Data, extended attributes, child deletion, attributes, DELETE, WRITE_DAC,
# WRITE_OWNER, and generic rights. READ_CONTROL and SYNCHRONIZE disclose no data.
PRIVATE_ACCESS = 0xF00D01FF
# Generic read and execute, synchronize, read control, and directory read and traverse rights.
DIRECTORY_READ_ACCESS = 0xA01200A9
FILE_ADD_SUBDIRECTORY = 0x4
INHERIT_ONLY_ACE = 0x8
SYSTEM_SID = "S-1-5-18"
ADMINISTRATORS_SID = "S-1-5-32-544"
TRUSTED_INSTALLER_SID = "S-1-5-80-956008885-3418522649-1831038044-1853292631-2271478464"


@dataclass(frozen=True)
class Ace:
    sid: str
    mask: int
    kind: int = 0  # ACCESS_ALLOWED_ACE_TYPE; 1 is ACCESS_DENIED_ACE_TYPE
    flags: int = 0


@dataclass(frozen=True)
class SecurityInfo:
    owner: str
    dacl: tuple[Ace, ...] | None
    dacl_present: bool = True


@dataclass(frozen=True)
class Win32Ops:
    """Inject operations, including time, without changing the host's platform.

    Handles are native HANDLE integers, not Python file descriptors. ``open_lock``
    must open existing only for readers, create privately for writers, and check
    the opened object's attributes and security before returning. All handles
    must be non-inheritable. ``create_file`` must create exclusively and privately.
    """

    known_folder: Callable[[str], str | None]
    attributes: Callable[[Path], int]
    current_user_sid: Callable[[], str]
    security: Callable[[Path], SecurityInfo]
    mkdir: Callable[[Path], None]
    create_file: Callable[[Path], BinaryIO]
    open_lock: Callable[[Path, bool], int]
    close: Callable[[int], None]
    lock: Callable[[int, int, int, int], None]
    unlock: Callable[[int, int, int], None]
    named_pipe_exists: Callable[[str], bool]
    replace: Callable[[str | Path, str | Path], None] = os.replace
    lstat: Callable[[Path], os.stat_result] = os.lstat
    monotonic: Callable[[], float] = time.monotonic
    sleep: Callable[[float], None] = time.sleep
    drive_type: Callable[[str], int] = lambda _root: 0  # DRIVE_UNKNOWN
    volume_root: Callable[[str], str] | None = None


_ops: Win32Ops | None = None


def is_windows() -> bool:
    return sys.platform == "win32"


def get_ops() -> Win32Ops:
    global _ops
    if _ops is None:
        native = _Native()
        _ops = Win32Ops(
            known_folder=native.known_folder, attributes=native.attributes,
            current_user_sid=native.current_user_sid, security=native.security,
            mkdir=native.mkdir, create_file=native.create_file,
            open_lock=native.open_lock, close=native.close,
            lock=native.lock, unlock=native.unlock, drive_type=native.drive_type, volume_root=native.volume_root,
            named_pipe_exists=native.named_pipe_exists,
        )
    return _ops


def default_directory(env: Mapping[str, str], *, config: bool = False,
                      ops: Win32Ops | None = None) -> Path:
    """Use an absolute AppData variable, then the corresponding known folder.

    A drive-relative (``C:folder``) or rooted-without-drive path is not absolute.
    No fallback guesses the working directory or another user's home.
    """
    variable = "APPDATA" if config else "LOCALAPPDATA"
    raw = env.get(variable, "")
    if not raw or not PureWindowsPath(raw).is_absolute():
        try:
            raw = (ops or get_ops()).known_folder(variable) or ""
        except OSError:
            raw = ""
    if not raw or not PureWindowsPath(raw).is_absolute() or "\0" in raw:
        option = "--config FILE" if config else "--state-dir PATH"
        raise PortulaError(
            f"{'config' if config else 'state'}: {variable} and its Windows known folder "
            f"are unavailable or not absolute; set {variable} to an absolute path or pass {option}"
        )
    return Path(ntpath.join(raw, "portula"))


def is_reparse_point(path: Path, *, ops: Win32Ops | None = None) -> bool:
    """Check Python's no-follow metadata and the opened Windows object.

    Python 3.11 exposes junction tags even though ``Path.is_symlink`` does not
    recognize junctions. Only absent paths are ignored; access errors fail closed.
    """
    ops = ops or get_ops()
    try:
        info = ops.lstat(path)
    except FileNotFoundError:
        return False
    if (stat.S_ISLNK(info.st_mode)
            or getattr(info, "st_file_attributes", 0) & FILE_ATTRIBUTE_REPARSE_POINT
            or getattr(info, "st_reparse_tag", 0) in
            (IO_REPARSE_TAG_MOUNT_POINT, IO_REPARSE_TAG_SYMLINK)):
        return True
    try:
        return bool(ops.attributes(path) & FILE_ATTRIBUTE_REPARSE_POINT)
    except FileNotFoundError:
        return False


def refuse_reparse_points(path: Path, *, label: str = "state",
                          ops: Win32Ops | None = None) -> None:
    """Check lexical prefixes before resolving, including the prefix before ``..``."""
    absolute = path if path.is_absolute() else Path.cwd() / path
    try:
        for component in (*reversed(absolute.parents), absolute):
            if is_reparse_point(component, ops=ops):
                raise PortulaError(f"{label}: refusing symlink or reparse point at {component}")
    except OSError as exc:
        raise PortulaError(f"{label}: cannot inspect {path}: {exc}") from exc


def verify_security(info: SecurityInfo, sid: str, path: Path) -> None:
    """Conservatively reject grants to anyone except the current token's user."""
    if info.owner != sid:
        raise PortulaError(f"state: {path} belongs to another user")
    if not info.dacl_present or info.dacl is None:
        raise PortulaError(f"state: missing or null DACL on {path}; use a private Windows folder")
    for ace in info.dacl:
        if ace.kind == 1:  # Denials cannot broaden access. Do not subtract them from grants.
            continue
        if ace.kind != 0:
            raise PortulaError(f"state: unsupported DACL entry on {path}; use a user-only DACL")
        if ace.sid != sid and ace.mask & PRIVATE_ACCESS:
            raise PortulaError(f"state: other users can access {path}; use a user-only DACL")


def check_private(path: Path, *, ops: Win32Ops | None = None) -> None:
    ops = ops or get_ops()
    try:
        verify_security(ops.security(path), ops.current_user_sid(), path)
    except OSError as exc:
        raise PortulaError(f"state: cannot inspect Windows security on {path}: {exc}") from exc


def check_scratch_ancestors(directories: Sequence[Path], *, ops: Win32Ops) -> None:
    """Verify the existing path from the volume root through the scratch parent."""
    trusted = {ops.current_user_sid(), SYSTEM_SID, ADMINISTRATORS_SID}
    for index, directory in enumerate(directories):
        # The native security call opens the last component without following reparse points.
        info = ops.security(directory)
        # TrustedInstaller owns standard Windows system-volume roots. Trust its
        # ownership, but do not exempt its ACEs from the ordinary grant checks.
        if info.owner not in trusted | {TRUSTED_INSTALLER_SID} or not info.dacl_present or info.dacl is None:
            raise PortulaError(f"quota: cannot verify ownership or permissions on {directory}")
        allowed = DIRECTORY_READ_ACCESS
        if index == 0:
            # The volume may allow unrelated directories to be created at its root.
            allowed |= FILE_ADD_SUBDIRECTORY
        for ace in info.dacl:
            if ace.kind == 1 or ace.flags & INHERIT_ONLY_ACE:
                continue
            if ace.kind != 0 or (ace.sid not in trusted and ace.mask & ~allowed):
                raise PortulaError(f"quota: cannot verify protection against other users on {directory}")


def make_private_directory(path: Path, *, ops: Win32Ops | None = None) -> None:
    ops = ops or get_ops()
    refuse_reparse_points(path, ops=ops)
    for component in (*reversed(path.parents), path):
        if not component.exists():
            try:
                ops.mkdir(component)
            except FileExistsError:  # Another first writer may have just created it.
                pass
            refuse_reparse_points(component, ops=ops)
            check_private(component, ops=ops)
    check_private(path, ops=ops)


@dataclass(frozen=True)
class FileLock:
    handle: int
    ops: Win32Ops


def acquire_file_lock(path: Path, *, exclusive: bool = False, timeout: float = 30.0,
                      ops: Win32Ops | None = None) -> FileLock | None:
    """Lock byte [0, 1); a reader returns None if no lock file exists yet.

    Writers must hold this lock before changing guarded files and never unlink it.
    A returned lock owns its handle until ``release_file_lock`` (also on errors).
    """
    ops = ops or get_ops()
    refuse_reparse_points(path, ops=ops)
    try:
        handle = ops.open_lock(path, exclusive)
    except FileNotFoundError:
        if not exclusive:
            return None
        raise
    try:
        deadline = ops.monotonic() + timeout
        flags = LOCKFILE_FAIL_IMMEDIATELY | (LOCKFILE_EXCLUSIVE_LOCK if exclusive else 0)
        while True:
            try:
                ops.lock(handle, flags, 0, 1)
                return FileLock(handle, ops)
            except OSError as exc:
                if getattr(exc, "winerror", None) != ERROR_LOCK_VIOLATION:
                    raise
                remaining = deadline - ops.monotonic()
                if remaining <= 0:
                    raise PortulaError(
                        f"state: timed out after {timeout:g}s waiting for another portula process on {path}"
                    ) from None
                ops.sleep(min(LOCK_POLL, remaining))
    except BaseException:
        ops.close(handle)
        raise


def release_file_lock(lock: FileLock | None) -> None:
    if lock is not None:
        try:
            lock.ops.unlock(lock.handle, 0, 1)
        finally:
            lock.ops.close(lock.handle)


def atomic_replace(source: str | Path, target: str | Path, *, timeout: float = REPLACE_TIMEOUT,
                   ops: Win32Ops | None = None) -> None:
    """Retry sharing/delete-pending failures only; permission failures are final."""
    ops = ops or get_ops()
    deadline = ops.monotonic() + timeout
    while True:
        try:
            ops.replace(source, target)
            return
        except OSError as exc:
            if getattr(exc, "winerror", None) not in (ERROR_SHARING_VIOLATION, ERROR_DELETE_PENDING):
                raise
            remaining = deadline - ops.monotonic()
            if remaining <= 0:
                raise
            ops.sleep(min(LOCK_POLL, remaining))


# Explicit Windows widths also make the ABI structures testable on LP64 Linux.
_DWORD = ctypes.c_uint32
_WORD = ctypes.c_uint16
_BOOL = ctypes.c_int32
_PTR = ctypes.c_void_p


class _SecurityAttributes(ctypes.Structure):
    _fields_ = [("length", _DWORD), ("descriptor", _PTR), ("inherit", _BOOL)]


class _AttributeTag(ctypes.Structure):
    _fields_ = [("attributes", _DWORD), ("tag", _DWORD)]


class _Overlapped(ctypes.Structure):
    _fields_ = [("internal", ctypes.c_size_t), ("internal_high", ctypes.c_size_t),
                ("offset", _DWORD), ("offset_high", _DWORD), ("event", _PTR)]


class _Acl(ctypes.Structure):
    _fields_ = [("revision", ctypes.c_ubyte), ("reserved", ctypes.c_ubyte),
                ("size", _WORD), ("count", _WORD), ("reserved2", _WORD)]


class _AceHeader(ctypes.Structure):
    _fields_ = [("kind", ctypes.c_ubyte), ("flags", ctypes.c_ubyte), ("size", _WORD)]


class _Native:
    """ctypes adapter. DLL and error injection lets Linux verify the actual ABI calls."""

    def __init__(self, dll: Callable | None = None, error: Callable | None = None,
                 last_error: Callable | None = None) -> None:
        dll = dll or ctypes.WinDLL
        self.error = error or ctypes.WinError
        self.last_error = last_error or ctypes.get_last_error
        self.k = dll("kernel32", use_last_error=True)
        self.a = dll("advapi32", use_last_error=True)
        self.s = dll("shell32", use_last_error=True)
        self.o = dll("ole32", use_last_error=True)
        signatures = (
            (self.k, "CreateFileW", _PTR, [ctypes.c_wchar_p, _DWORD, _DWORD, _PTR, _DWORD, _DWORD, _PTR]),
            (self.k, "CreateDirectoryW", _BOOL, [ctypes.c_wchar_p, _PTR]),
            (self.k, "GetVolumeNameForVolumeMountPointW", _BOOL, [ctypes.c_wchar_p, _PTR, _DWORD]),
            (self.k, "GetDriveTypeW", _DWORD, [ctypes.c_wchar_p]),
            (self.k, "CloseHandle", _BOOL, [_PTR]),
            (self.k, "LocalFree", _PTR, [_PTR]),
            (self.k, "GetCurrentProcess", _PTR, []),
            (self.k, "GetFileInformationByHandleEx", _BOOL, [_PTR, ctypes.c_int, _PTR, _DWORD]),
            (self.k, "LockFileEx", _BOOL, [_PTR, _DWORD, _DWORD, _DWORD, _DWORD, _PTR]),
            (self.k, "UnlockFileEx", _BOOL, [_PTR, _DWORD, _DWORD, _DWORD, _PTR]),
            (self.k, "WaitNamedPipeW", _BOOL, [ctypes.c_wchar_p, _DWORD]),
            (self.a, "OpenProcessToken", _BOOL, [_PTR, _DWORD, _PTR]),
            (self.a, "GetTokenInformation", _BOOL, [_PTR, ctypes.c_int, _PTR, _DWORD, _PTR]),
            (self.a, "ConvertSidToStringSidW", _BOOL, [_PTR, _PTR]),
            (self.a, "ConvertStringSecurityDescriptorToSecurityDescriptorW", _BOOL,
             [ctypes.c_wchar_p, _DWORD, _PTR, _PTR]),
            (self.a, "GetSecurityInfo", _DWORD, [_PTR, ctypes.c_int, _DWORD, _PTR, _PTR, _PTR, _PTR, _PTR]),
            (self.a, "GetSecurityDescriptorDacl", _BOOL, [_PTR, _PTR, _PTR, _PTR]),
            (self.a, "GetAce", _BOOL, [_PTR, _DWORD, _PTR]),
            (self.s, "SHGetKnownFolderPath", ctypes.c_int32, [_PTR, _DWORD, _PTR, _PTR]),
            (self.o, "CoTaskMemFree", None, [_PTR]),
        )
        for library, name, result, arguments in signatures:
            function = getattr(library, name)
            function.restype = result
            function.argtypes = arguments

    def _ok(self, value: object) -> None:
        if not value:
            raise self.error(self.last_error())

    def close(self, handle: int) -> None:
        self._ok(self.k.CloseHandle(handle))

    def volume_root(self, mount: str) -> str:
        # The volume GUID path names the root independently of the drive-letter mapping.
        name = ctypes.create_unicode_buffer(50)
        self._ok(self.k.GetVolumeNameForVolumeMountPointW(mount, name, len(name)))
        # Keep the final backslash that distinguishes the root from the volume device.
        return name.value

    def drive_type(self, root: str) -> int:
        return self.k.GetDriveTypeW(root)

    def named_pipe_exists(self, name: str) -> bool:
        """Check for an available or busy pipe without opening a connection."""
        # One millisecond bounds the wait. Zero would use the server's configured timeout.
        if self.k.WaitNamedPipeW(name, 1):
            return True
        error = self.last_error()
        if error == ERROR_FILE_NOT_FOUND:
            return False
        if error == ERROR_SEM_TIMEOUT:
            return True
        raise self.error(error)

    def known_folder(self, variable: str) -> str:
        folder = {"LOCALAPPDATA": "f1b32785-6fba-4fcf-9d55-7b8e7f157091",
                  "APPDATA": "3eb685db-65f9-4cf6-a03a-e3ef65729f3d"}[variable]
        guid = ctypes.create_string_buffer(uuid.UUID(folder).bytes_le)
        result = ctypes.c_wchar_p()
        try:
            hr = self.s.SHGetKnownFolderPath(guid, 0, None, ctypes.byref(result))
            if hr < 0:
                raise OSError(f"SHGetKnownFolderPath failed (HRESULT {hr:#x})")
            return result.value or ""
        finally:
            if result:
                self.o.CoTaskMemFree(result)

    def _open(self, path: Path, access: int = 0, *, creation: int = 3,
              security: _SecurityAttributes | None = None, share: int = 7) -> int:
        handle = self.k.CreateFileW(str(path), access, share,
                                   ctypes.byref(security) if security is not None else None,
                                   creation, FILE_FLAG_OPEN_REPARSE_POINT | FILE_FLAG_BACKUP_SEMANTICS,
                                   None)
        if handle == ctypes.c_void_p(-1).value:
            raise self.error(self.last_error())
        return handle

    def _attributes(self, handle: int) -> int:
        info = _AttributeTag()
        self._ok(self.k.GetFileInformationByHandleEx(handle, 9, ctypes.byref(info), ctypes.sizeof(info)))
        return info.attributes

    def attributes(self, path: Path) -> int:
        handle = self._open(path)
        try:
            return self._attributes(handle)
        finally:
            self.close(handle)

    def _sid(self, sid: object) -> str:
        text = ctypes.c_wchar_p()
        self._ok(self.a.ConvertSidToStringSidW(sid, ctypes.byref(text)))
        try:
            return text.value or ""
        finally:
            self.k.LocalFree(text)

    def current_user_sid(self) -> str:
        token = _PTR()
        self._ok(self.a.OpenProcessToken(self.k.GetCurrentProcess(), 8, ctypes.byref(token)))
        try:
            size = _DWORD()
            # TokenUser (1) starts with SID_AND_ATTRIBUTES: the first field is PSID.
            if not self.a.GetTokenInformation(token, 1, None, 0, ctypes.byref(size)):
                if self.last_error() != 122:  # ERROR_INSUFFICIENT_BUFFER
                    raise self.error(self.last_error())
            buffer = ctypes.create_string_buffer(size.value)
            self._ok(self.a.GetTokenInformation(token, 1, buffer, size, ctypes.byref(size)))
            return self._sid(_PTR.from_buffer(buffer))
        finally:
            self.close(token)

    def _security(self, handle: int) -> SecurityInfo:
        owner, dacl, descriptor = _PTR(), _PTR(), _PTR()
        code = self.a.GetSecurityInfo(handle, 1, 5, ctypes.byref(owner), None,
                                      ctypes.byref(dacl), None, ctypes.byref(descriptor))
        if code:
            raise self.error(code)
        try:
            present, defaulted = _BOOL(), _BOOL()
            self._ok(self.a.GetSecurityDescriptorDacl(descriptor, ctypes.byref(present),
                                                      ctypes.byref(dacl), ctypes.byref(defaulted)))
            entries: list[Ace] = []
            if present.value and dacl.value:
                acl = ctypes.cast(dacl, ctypes.POINTER(_Acl)).contents
                for index in range(acl.count):
                    entry = _PTR()
                    self._ok(self.a.GetAce(dacl, index, ctypes.byref(entry)))
                    header = ctypes.cast(entry, ctypes.POINTER(_AceHeader)).contents
                    if header.kind not in (0, 1):
                        entries.append(Ace("", 0, header.kind, header.flags))
                        continue
                    # ACCESS_ALLOWED_ACE and ACCESS_DENIED_ACE: header, DWORD mask, SID.
                    if header.size < 16:
                        raise OSError("invalid Windows DACL entry")
                    mask = _DWORD.from_address(entry.value + 4).value
                    entries.append(Ace(self._sid(entry.value + 8), mask, header.kind, header.flags))
            return SecurityInfo(self._sid(owner) if owner.value else "",
                                tuple(entries) if dacl.value else None, bool(present.value))
        finally:
            self.k.LocalFree(descriptor)

    def security(self, path: Path) -> SecurityInfo:
        handle = self._open(path, 0x20000)  # READ_CONTROL
        try:
            if self._attributes(handle) & FILE_ATTRIBUTE_REPARSE_POINT:
                raise PortulaError(f"state: refusing symlink or reparse point at {path}")
            return self._security(handle)
        finally:
            self.close(handle)

    def _private_attributes(self, *, directory: bool = False) -> _SecurityAttributes:
        sid = self.current_user_sid()
        descriptor = _PTR()
        # P disables inherited grants; OI/CI propagate this one grant to files/dirs.
        inheritance = "OICI" if directory else ""
        sddl = f"O:{sid}D:P(A;{inheritance};FA;;;{sid})"
        self._ok(self.a.ConvertStringSecurityDescriptorToSecurityDescriptorW(
            sddl, 1, ctypes.byref(descriptor), None))
        return _SecurityAttributes(ctypes.sizeof(_SecurityAttributes), descriptor, False)

    def mkdir(self, path: Path) -> None:
        security = self._private_attributes(directory=True)
        try:
            self._ok(self.k.CreateDirectoryW(str(path), ctypes.byref(security)))
        finally:
            self.k.LocalFree(security.descriptor)

    def _check_handle(self, handle: int, path: Path) -> None:
        attributes = self._attributes(handle)
        if attributes & FILE_ATTRIBUTE_REPARSE_POINT:
            raise PortulaError(f"state: refusing symlink or reparse point at {path}")
        if attributes & 0x10:  # FILE_ATTRIBUTE_DIRECTORY
            raise PortulaError(f"state: expected a regular file at {path}")
        verify_security(self._security(handle), self.current_user_sid(), path)

    def open_lock(self, path: Path, write: bool) -> int:
        security = self._private_attributes() if write else None
        try:
            # READ_CONTROL plus GENERIC_READ; writer also needs GENERIC_WRITE.
            # No FILE_SHARE_DELETE: a live lock file must not be replaced/unlinked.
            handle = self._open(path, 0x80020000 | (0x40000000 if write else 0),
                                creation=4 if write else 3, security=security, share=3)
        finally:
            if security is not None:
                self.k.LocalFree(security.descriptor)
        try:
            self._check_handle(handle, path)
            return handle
        except BaseException:
            self.close(handle)
            raise

    def create_file(self, path: Path) -> BinaryIO:
        import msvcrt  # CRT fd ownership adapter; all OS operations above use ctypes.

        security = self._private_attributes()
        try:
            handle = self._open(path, 0xC0020000, creation=1, security=security, share=0)
        finally:
            self.k.LocalFree(security.descriptor)
        try:
            self._check_handle(handle, path)
            fd = msvcrt.open_osfhandle(handle, os.O_RDWR | os.O_BINARY | os.O_NOINHERIT)
        except BaseException:
            self.close(handle)
            # CREATE_NEW succeeded, so this is our empty temporary file, never a
            # caller's pre-existing object. Do not leave it after a failed check.
            path.unlink(missing_ok=True)
            raise
        try:
            return os.fdopen(fd, "w+b")
        except BaseException:
            os.close(fd)
            path.unlink(missing_ok=True)
            raise

    def lock(self, handle: int, flags: int, offset: int, length: int) -> None:
        overlapped = _Overlapped(offset=offset)
        self._ok(self.k.LockFileEx(handle, flags, 0, length, 0, ctypes.byref(overlapped)))

    def unlock(self, handle: int, offset: int, length: int) -> None:
        overlapped = _Overlapped(offset=offset)
        self._ok(self.k.UnlockFileEx(handle, 0, length, 0, ctypes.byref(overlapped)))
