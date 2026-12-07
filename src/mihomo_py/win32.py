"""Clock-independent Windows process tokens and handle-safe termination."""

import ctypes
from ctypes import wintypes

PROCESS_TERMINATE = 0x0001
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
SYNCHRONIZE = 0x00100000
STILL_ACTIVE = 259
WAIT_OBJECT_0 = 0x00000000
ERROR_ACCESS_DENIED = 5
ERROR_INVALID_PARAMETER = 87


def _kernel32():
    dll = ctypes.WinDLL("kernel32", use_last_error=True)
    dll.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    dll.OpenProcess.restype = wintypes.HANDLE
    dll.CloseHandle.argtypes = [wintypes.HANDLE]
    dll.CloseHandle.restype = wintypes.BOOL
    dll.GetProcessTimes.argtypes = [
        wintypes.HANDLE,
        ctypes.POINTER(wintypes.FILETIME),
        ctypes.POINTER(wintypes.FILETIME),
        ctypes.POINTER(wintypes.FILETIME),
        ctypes.POINTER(wintypes.FILETIME),
    ]
    dll.GetProcessTimes.restype = wintypes.BOOL
    dll.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
    dll.GetExitCodeProcess.restype = wintypes.BOOL
    dll.TerminateProcess.argtypes = [wintypes.HANDLE, wintypes.UINT]
    dll.TerminateProcess.restype = wintypes.BOOL
    dll.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    dll.WaitForSingleObject.restype = wintypes.DWORD
    return dll


def open_process(pid, access):
    kernel32 = _kernel32()
    handle = kernel32.OpenProcess(access, False, pid)
    if not handle:
        err = ctypes.get_last_error()
        if err == ERROR_ACCESS_DENIED:
            raise PermissionError(err, "Access denied")
        if err == ERROR_INVALID_PARAMETER:
            raise ProcessLookupError(err, "No such process")
        raise ctypes.WinError(err)
    return handle


def close_handle(handle):
    if handle:
        _kernel32().CloseHandle(handle)


def birth_identity_from_handle(handle):
    kernel32 = _kernel32()
    code = wintypes.DWORD()
    if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
        raise ctypes.WinError(ctypes.get_last_error())
    if code.value != STILL_ACTIVE:
        return None
    creation = wintypes.FILETIME()
    exit_time = wintypes.FILETIME()
    kernel_time = wintypes.FILETIME()
    user_time = wintypes.FILETIME()
    if not kernel32.GetProcessTimes(
        handle,
        ctypes.byref(creation),
        ctypes.byref(exit_time),
        ctypes.byref(kernel_time),
        ctypes.byref(user_time),
    ):
        raise ctypes.WinError(ctypes.get_last_error())
    ticks = (creation.dwHighDateTime << 32) | creation.dwLowDateTime
    return {"start_ticks": str(ticks), "boot_id": "win32"}


def birth_identity(pid):
    handle = open_process(pid, PROCESS_QUERY_LIMITED_INFORMATION)
    try:
        return birth_identity_from_handle(handle)
    finally:
        close_handle(handle)


def terminate_handle(handle, timeout_ms=5000):
    kernel32 = _kernel32()
    if not kernel32.TerminateProcess(handle, 1):
        err = ctypes.get_last_error()
        # Process may have already exited between identity check and terminate.
        code = wintypes.DWORD()
        if kernel32.GetExitCodeProcess(handle, ctypes.byref(code)) and code.value != STILL_ACTIVE:
            return True
        if err == ERROR_ACCESS_DENIED:
            raise PermissionError(err, "Access denied")
        raise ctypes.WinError(err)
    return kernel32.WaitForSingleObject(handle, timeout_ms) == WAIT_OBJECT_0
