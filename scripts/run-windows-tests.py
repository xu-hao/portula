"""Run pytest with the current user's SID as the default owner of new files.

Some elevated tokens default to ownership by Administrators. The separate
elevated-owner regression uses the inherited token and records that behavior.
"""

import ctypes
from ctypes import wintypes
import runpy


def use_user_as_default_owner() -> None:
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
        size = wintypes.DWORD()
        security.GetTokenInformation(token, token_user, None, 0, ctypes.byref(size))
        user = ctypes.create_string_buffer(size.value)
        if not security.GetTokenInformation(token, token_user, user, size, ctypes.byref(size)):
            raise ctypes.WinError(ctypes.get_last_error())
        # TOKEN_USER begins with the user SID pointer. TOKEN_OWNER contains only that pointer.
        user_sid = ctypes.cast(user, ctypes.POINTER(ctypes.c_void_p)).contents
        if not security.SetTokenInformation(token, token_owner, ctypes.byref(user_sid), ctypes.sizeof(user_sid)):
            raise ctypes.WinError(ctypes.get_last_error())
    finally:
        kernel.CloseHandle(token)


if __name__ == "__main__":
    use_user_as_default_owner()
    runpy.run_module("pytest", run_name="__main__", alter_sys=True)
