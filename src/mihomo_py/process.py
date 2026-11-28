"""Process identity and termination for Linux and macOS.

Linux keeps pidfd signal delivery. macOS uses psutil's creation-time checks;
unlike pidfd, checking identity and delivering a POSIX signal are not atomic.
"""

import os
import select
import signal
import sys
from pathlib import Path

from . import pidfd
from .errors import AppError, Message


def _mac_identity(process):
    import psutil

    if process.status() == psutil.STATUS_ZOMBIE:
        return None
    identity = {
        # These historic record fields are opaque identity tokens. On macOS
        # the start token is an epoch timestamp, not Linux clock ticks.
        "start_ticks": str(process.create_time()),
        "boot_id": str(psutil.boot_time()),
        "cmdline": process.cmdline(),
    }
    return identity if process.is_running() else None


def process_identity(pid):
    if type(pid) is not int or pid <= 1:
        return None
    if sys.platform == "darwin":
        import psutil

        try:
            return _mac_identity(psutil.Process(pid))
        except psutil.NoSuchProcess:
            return None
        except psutil.AccessDenied as exc:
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
    if sys.platform != "linux":
        raise AppError("unsupported_platform", "进程管理仅支持 Linux 和 macOS。")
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
                       "请检查内核版本与容器 seccomp 策略。",
        ) from exc


def stop_process(pid, matches, *, error):
    """Recheck identity after obtaining a handle, then terminate and wait.

    matches receives the current identity and must confirm this instance's
    complete command and saved birth identity. False means nothing was sent.
    """
    if sys.platform == "darwin":
        import psutil

        try:
            process = psutil.Process(pid)
            if not matches(_mac_identity(process)):
                return False
            process.terminate()
            try:
                process.wait(timeout=5)
            except psutil.TimeoutExpired:
                process.kill()
                process.wait(timeout=3)
            return True
        except psutil.NoSuchProcess:
            return False
        except psutil.TimeoutExpired as exc:
            raise error from exc
        except psutil.AccessDenied as exc:
            raise AppError("process_permission_denied", "无权检查或停止进程。", 4) from exc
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
