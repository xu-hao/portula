"""Run pytest with a specific process token default owner for new files.

Use the current user for the regular suite and Administrators for the
elevated-owner regression.
"""

import ctypes
from ctypes import wintypes
import runpy
import sys


def set_default_owner(*, administrators: bool = False) -> None:
    token_query = 0x0008
    token_adjust_default = 0x0080
    token_user = 1
    token_owner = 4
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    security = ctypes.WinDLL("advapi32", use_last_error=True)
    kernel.GetCurrentProcess.restype = wintypes.HANDLE
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    security.OpenProcessToken.argtypes = [wintypes.HANDLE, wintypes.DWORD, ctypes.POINTER(wintypes.HANDLE)]
    security.GetTokenInformation.argtypes = [
        wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD),
    ]
    security.SetTokenInformation.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]

    token = wintypes.HANDLE()
    if not security.OpenProcessToken(kernel.GetCurrentProcess(), token_query | token_adjust_default, ctypes.byref(token)):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        if administrators:
            security.CreateWellKnownSid.argtypes = [
                ctypes.c_int, ctypes.c_void_p, ctypes.c_void_p, ctypes.POINTER(wintypes.DWORD),
            ]
            builtin_administrators = 26
            size = wintypes.DWORD(68)  # SECURITY_MAX_SID_SIZE
            group = ctypes.create_string_buffer(size.value)
            if not security.CreateWellKnownSid(builtin_administrators, None, group, ctypes.byref(size)):
                raise ctypes.WinError(ctypes.get_last_error())
            sid = ctypes.cast(group, ctypes.c_void_p)
        else:
            size = wintypes.DWORD()
            security.GetTokenInformation(token, token_user, None, 0, ctypes.byref(size))
            user = ctypes.create_string_buffer(size.value)
            if not security.GetTokenInformation(token, token_user, user, size, ctypes.byref(size)):
                raise ctypes.WinError(ctypes.get_last_error())
            # TOKEN_USER begins with the user SID pointer.
            sid = ctypes.cast(user, ctypes.POINTER(ctypes.c_void_p)).contents
        # TOKEN_OWNER contains only the SID pointer.
        if not security.SetTokenInformation(token, token_owner, ctypes.byref(sid), ctypes.sizeof(sid)):
            raise ctypes.WinError(ctypes.get_last_error())
    finally:
        kernel.CloseHandle(token)


if __name__ == "__main__":
    group_owner = sys.argv[1:2] == ["--group-owner"]
    if group_owner:
        del sys.argv[1]
    set_default_owner(administrators=group_owner)
    runpy.run_module("pytest", run_name="__main__", alter_sys=True)
