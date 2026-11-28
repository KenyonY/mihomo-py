"""Clock-independent Darwin process tokens from the kernel.

ABI: apple-oss-distributions/xnu, bsd/sys/proc_info_private.h:
PROC_PIDUNIQIDENTIFIERINFO (17), struct proc_uniqidentifierinfo (56 bytes),
with p_uniqueid at byte 16. No wall-clock timestamps are persisted.
"""

import ctypes
import errno
import os
import struct
from functools import lru_cache


@lru_cache(maxsize=1)
def _pidinfo():
    function = ctypes.CDLL("/usr/lib/libproc.dylib", use_errno=True).proc_pidinfo
    function.argtypes = [
        ctypes.c_int, ctypes.c_int, ctypes.c_uint64, ctypes.c_void_p, ctypes.c_int
    ]
    function.restype = ctypes.c_int
    return function


@lru_cache(maxsize=1)
def boot_id():
    function = ctypes.CDLL(None, use_errno=True).sysctlbyname
    function.argtypes = [
        ctypes.c_char_p, ctypes.c_void_p, ctypes.POINTER(ctypes.c_size_t),
        ctypes.c_void_p, ctypes.c_size_t,
    ]
    function.restype = ctypes.c_int
    buffer = ctypes.create_string_buffer(37)  # UUID plus terminating NUL.
    size = ctypes.c_size_t(len(buffer))
    if function(b"kern.bootsessionuuid", buffer, ctypes.byref(size), None, 0):
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error))
    return buffer.value.decode("ascii")


def birth_identity(pid):
    buffer = ctypes.create_string_buffer(56)
    ctypes.set_errno(0)
    if _pidinfo()(pid, 17, 0, buffer, len(buffer)) != len(buffer):
        error = ctypes.get_errno() or errno.EIO
        raise OSError(error, os.strerror(error))
    return {"start_ticks": str(struct.unpack_from("=Q", buffer, 16)[0]), "boot_id": boot_id()}
