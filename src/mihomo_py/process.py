"""Process identity and termination for Linux, macOS, and Windows.

Linux keeps pidfd signal delivery. macOS uses psutil's creation-time checks;
unlike pidfd, checking identity and delivering a POSIX signal are not atomic.
Windows checks kernel process creation time while holding a process handle.
"""

import os
import select
import signal
import sys
from pathlib import Path

from . import pidfd
from .errors import AppError, Message


def _mac_identity(process, expected=None):
    import psutil

    from .darwin import birth_identity

    # Compare the readable kernel tokens before requesting the command line:
    # a recycled PID may now belong to an inaccessible system process.
    identity = birth_identity(process.pid)
    if expected and any(identity[key] != expected[key] for key in identity):
        return None
    if process.status() == psutil.STATUS_ZOMBIE:
        return None
    identity["cmdline"] = process.cmdline()
    return identity if process.is_running() else None


def _win32_identity(pid, expected=None, *, handle=None):
    import psutil

    from . import win32

    identity = (
        win32.birth_identity_from_handle(handle)
        if handle is not None
        else win32.birth_identity(pid)
    )
    if identity is None:
        return None
    if expected and any(identity[key] != expected[key] for key in identity):
        return None
    process = psutil.Process(pid)
    if not process.is_running():
        return None
    identity["cmdline"] = process.cmdline()
    return identity if process.is_running() else None


def process_identity(pid, expected=None):
    if type(pid) is not int or pid <= 1:
        return None
    if sys.platform == "darwin":
        import psutil

        try:
            return _mac_identity(psutil.Process(pid), expected)
        except (psutil.NoSuchProcess, ProcessLookupError):
            return None
        except psutil.AccessDenied as exc:
            raise AppError("process_permission_denied", "无权核对进程身份。", 4) from exc
    if sys.platform == "win32":
        import psutil

        try:
            return _win32_identity(pid, expected)
        except (psutil.NoSuchProcess, ProcessLookupError):
            return None
        except (psutil.AccessDenied, PermissionError) as exc:
            raise AppError("process_permission_denied", "无权核对进程身份。", 4) from exc
    try:
        # The parenthesized process name may itself contain spaces and ')'.
        stat = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()
        if stat[0] == "Z":
            return None
        return {
            "start_ticks": stat[19],
            "boot_id": Path("/proc/sys/kernel/random/boot_id").read_text().strip(),
            "cmdline": Path(f"/proc/{pid}/cmdline").read_bytes().decode().split("\0")[:-1],
        }
    except (OSError, UnicodeError, IndexError):
        return None


def require_process_api():
    if sys.platform == "darwin":
        if process_identity(os.getpid()) is None:
            raise AppError("unsupported_platform", "无法读取 macOS 进程身份。")
        return
    if sys.platform == "win32":
        if process_identity(os.getpid()) is None:
            raise AppError("unsupported_platform", "无法读取 Windows 进程身份。")
        return
    if sys.platform != "linux":
        raise AppError("unsupported_platform", "进程管理仅支持 Linux、macOS 和 Windows。")
    try:
        descriptor = pidfd.open_pidfd(os.getpid())
        try:
            pidfd.send_signal(descriptor, 0)
        finally:
            os.close(descriptor)
    except OSError as exc:
        raise AppError(
            "unsupported_platform",
            Message("当前系统无法使用 pidfd 进程控制（errno={errno}）。", errno=exc.errno),
            suggestion="需要 Linux 5.3+ 且容器允许 pidfd 系统调用；"
                       "Python 缺少原生接口时，兼容层支持 x86_64/aarch64 64 位环境。",
        ) from exc


def stop_process(pid, matches, *, error, expected=None):
    """Recheck identity after obtaining a handle, then terminate and wait.

    matches receives the current identity and must confirm this instance's
    complete command and saved birth identity. False means nothing was sent.
    """
    if sys.platform == "darwin":
        import psutil

        try:
            process = psutil.Process(pid)
            if not matches(_mac_identity(process, expected)):
                return False
            process.terminate()
            try:
                process.wait(timeout=5)
            except psutil.TimeoutExpired:
                process.kill()
                process.wait(timeout=3)
            return True
        except (psutil.NoSuchProcess, ProcessLookupError):
            return False
        except psutil.TimeoutExpired as exc:
            raise error from exc
        except psutil.AccessDenied as exc:
            raise AppError("process_permission_denied", "无权检查或停止进程。", 4) from exc
    if sys.platform == "win32":
        import psutil

        from . import win32

        access = (
            win32.PROCESS_QUERY_LIMITED_INFORMATION
            | win32.PROCESS_TERMINATE
            | win32.SYNCHRONIZE
        )
        try:
            handle = win32.open_process(pid, access)
        except ProcessLookupError:
            return False
        except PermissionError as exc:
            if process_identity(pid, expected) is None:
                return False
            raise AppError("process_permission_denied", "无权检查或停止进程。", 4) from exc
        try:
            if not matches(_win32_identity(pid, expected, handle=handle)):
                return False
            if not win32.terminate_handle(handle, 5000):
                raise error
            return True
        except (psutil.NoSuchProcess, ProcessLookupError):
            return False
        except (psutil.AccessDenied, PermissionError) as exc:
            raise AppError("process_permission_denied", "无权检查或停止进程。", 4) from exc
        finally:
            win32.close_handle(handle)
    try:
        fd = pidfd.open_pidfd(pid)
    except ProcessLookupError:
        return False
    try:
        if not matches(process_identity(pid)):
            return False
        pidfd.send_signal(fd, signal.SIGTERM)
        poller = select.poll()
        poller.register(fd, select.POLLIN)
        if not poller.poll(5000):
            pidfd.send_signal(fd, signal.SIGKILL)
            if not poller.poll(3000):
                raise error
        return True
    except ProcessLookupError:
        return False
    finally:
        os.close(fd)
