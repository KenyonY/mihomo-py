import copy
import errno
import ipaddress
import json
import os
import sys
import tempfile
from contextlib import contextmanager
from pathlib import Path

from .errors import AppError
from .tun import DEFAULT_TUN
from .tun import validate as validate_tun

DEFAULT_SETTINGS = {
    "host": "127.0.0.1",
    "controller_host": "0.0.0.0",
    "proxy_port": 7897,
    "controller_port": 9090,
    "mode": "rule",
    "no_proxy": "localhost,127.0.0.1,::1",
    "proxy_auth": "",
    "tun": DEFAULT_TUN,
}
LANGUAGE_OPTIONS = ("auto", "zh", "en")
DEFAULT_LANGUAGE = "auto"


def valid_proxy_auth(value):
    if not isinstance(value, str):
        return False
    if value == "":
        return True
    if ":" not in value:
        return False
    user, password = value.split(":", 1)
    return (
        1 <= len(user) <= 128
        and 1 <= len(password) <= 128
        and all("!" <= character <= "~" for character in user)
        and all("!" <= character <= "~" for character in password)
    )


def redact_settings(settings):
    if settings is None:
        return None
    result = copy.deepcopy(settings)
    if result.get("proxy_auth"):
        result["proxy_auth"] = "***"
    return result


def valid_host(host):
    if not isinstance(host, str):
        return False
    try:
        ipaddress.IPv4Address(host)
        return True
    except ValueError:
        return False


def proxy_address(settings):
    return "127.0.0.1" if settings["host"] == "0.0.0.0" else settings["host"]


def controller_address(settings):
    host = settings["controller_host"]
    return "127.0.0.1" if host == "0.0.0.0" else host


def valid_settings(settings):
    try:
        validate_tun(settings.get("tun"))
    except (AppError, AttributeError):
        return False
    return (
        isinstance(settings, dict)
        and set(settings) == set(DEFAULT_SETTINGS)
        and valid_host(settings["host"])
        and valid_host(settings["controller_host"])
        and all(
            type(settings[key]) is int and 1 <= settings[key] <= 65535
            for key in ("proxy_port", "controller_port")
        )
        and settings["mode"] in ("rule", "global", "direct")
        and settings["proxy_port"] != settings["controller_port"]
        and isinstance(settings["no_proxy"], str)
        and "\0" not in settings["no_proxy"]
        and valid_proxy_auth(settings["proxy_auth"])
    )


def upgrade_settings(settings):
    settings.setdefault("no_proxy", DEFAULT_SETTINGS["no_proxy"])
    settings.setdefault("proxy_auth", DEFAULT_SETTINGS["proxy_auth"])
    settings.setdefault("tun", copy.deepcopy(DEFAULT_TUN))


def atomic_write(path: Path, content: str):
    """Replace a private file without leaving truncated state after interruption."""
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd, temporary = tempfile.mkstemp(prefix=".tmp-", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        # Rename is the commit point. No fallible filesystem work after it:
        # callers may roll back a running process when a save raises OSError.
        # File contents are fsynced; directory durability across power loss is
        # deliberately not promised (see README).
        temporary = None
    finally:
        if temporary is not None:
            Path(temporary).unlink(missing_ok=True)


def file_lock(path: Path, busy_message: str, *, retryable: bool = False):
    """Non-blocking exclusive advisory lock shared by Store and Manager."""
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_BINARY", 0)
    fd = os.open(path, flags, 0o600)
    locked = False
    try:
        if sys.platform == "win32":
            import msvcrt

            try:
                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                locked = True
            except OSError as exc:
                if exc.errno in (errno.EACCES, errno.EDEADLK):
                    raise AppError("busy", busy_message, 5, retryable=retryable) from exc
                raise
        else:
            import fcntl

            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                locked = True
            except BlockingIOError as exc:
                raise AppError("busy", busy_message, 5, retryable=retryable) from exc
        yield
    finally:
        if locked and sys.platform == "win32":
            import msvcrt

            try:
                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
            except OSError:
                pass
        os.close(fd)


class Store:
    def __init__(self, root):
        self.root = Path(root).expanduser().resolve()

    def read(self):
        path = self.root / "state.json"
        if not path.exists():
            return {
                "version": 1,
                "language": DEFAULT_LANGUAGE,
                "selected": None,
                "settings": copy.deepcopy(DEFAULT_SETTINGS),
                "subs": {},
            }
        try:
            state = json.loads(path.read_text(encoding="utf-8"))
            # Language preference was added without changing the state version.
            # Old state files follow the system language until the user chooses one.
            if isinstance(state, dict):
                state.setdefault("language", DEFAULT_LANGUAGE)
            # Released settings predate the configurable proxy / controller binds.
            if isinstance(state, dict) and isinstance(state.get("settings"), dict):
                state["settings"].setdefault("host", DEFAULT_SETTINGS["host"])
                state["settings"].setdefault("controller_host", DEFAULT_SETTINGS["controller_host"])
                upgrade_settings(state["settings"])
            if not (
                state["version"] == 1
                and state["language"] in LANGUAGE_OPTIONS
                and isinstance(state["subs"], dict)
                and (state["selected"] is None or state["selected"] in state["subs"])
                and valid_settings(state["settings"])
            ):
                raise ValueError
            cache_keys = set()
            for name, sub in state["subs"].items():
                if not isinstance(sub, dict):
                    raise ValueError
                # Preserve directories created before names became editable.
                sub.setdefault("cache_key", name)
                if not all(
                    isinstance(sub[key], str)
                    for key in ("source", "content", "updated_at", "cache_key")
                ):
                    raise ValueError
                if not sub["cache_key"] or sub["cache_key"] in cache_keys:
                    raise ValueError
                userinfo = sub.get("userinfo")
                if userinfo is not None:
                    if not isinstance(userinfo, dict) or not all(
                        key in ("upload", "download", "total", "expire")
                        and type(val) is int
                        and val >= 0
                        for key, val in userinfo.items()
                    ):
                        raise ValueError
                cache_keys.add(sub["cache_key"])
            return state
        except (ValueError, KeyError, TypeError) as exc:
            raise AppError("invalid_state", "state.json 损坏或版本不支持，请从备份恢复。") from exc

    def save(self, state):
        # Keeping source and cache in one transaction avoids mismatched metadata/cache files.
        atomic_write(
            self.root / "state.json", json.dumps(state, ensure_ascii=False, indent=2) + "\n"
        )

    @contextmanager
    def lock(self):
        yield from file_lock(
            self.root / ".lock",
            "另一个命令正在修改此实例，请稍后重试。",
            retryable=True,
        )
