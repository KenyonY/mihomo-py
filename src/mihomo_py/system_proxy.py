"""Desktop proxy ownership and restoration, independent of the core configuration."""

import json
import os
import shutil
import subprocess
import sys
from contextlib import contextmanager
from pathlib import Path

from . import kde_proxy
from .errors import AppError
from .store import Store, atomic_write, proxy_address


class GnomeProxy:
    name = "gnome"
    service = None
    mode_keys = {"mode"}
    groups = (
        ("http.host", "http.port", "http.use-authentication"),
        ("https.host", "https.port"),
        ("mode",),
    )

    def target(self, host, port):
        return {
            "http.use-authentication": "false",
            "http.host": repr(host),
            "http.port": str(port),
            "https.host": repr(host),
            "https.port": str(port),
            "mode": "'manual'",
        }

    def command(self, action, key, *args):
        section, _, name = key.rpartition(".")
        schema = "org.gnome.system.proxy" + ("." + section if section else "")
        try:
            result = subprocess.run(
                ["gsettings", action, schema, name, *args],
                capture_output=True,
                text=True,
                timeout=5,
                check=True,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            raise AppError(
                "system_proxy_unavailable", "无法读写 GNOME 系统代理，请检查桌面会话。"
            ) from exc
        return result.stdout.strip()

    def read(self):
        return {key: self.command("get", key) for group in self.groups for key in group}

    snapshot = read

    def uses_endpoint(self, host, port):
        values = self.read()
        return (
            values["mode"] == "'manual'"
            and values["http.host"] == repr(host)
            and values["http.port"] == str(port)
            and (
                values["https.host"] == "''"
                or values["https.port"] == "0"
                or (values["https.host"] == repr(host) and values["https.port"] == str(port))
            )
        )

    def write(self, changes):
        for key, value in changes.items():
            self.command("set", key, value)
            # A missing session bus or locked dconf key can produce only a warning.
            if self.command("get", key) != value:
                raise AppError("system_proxy_failed", "桌面未接受代理设置，请检查权限。")


def login_desktop():
    """Find this user's primary local graphical session when called from a TTY or SSH."""

    def loginctl(*args):
        return subprocess.run(
            ["loginctl", *args],
            capture_output=True,
            text=True,
            timeout=2,
            check=True,
        ).stdout.strip()

    try:
        session = loginctl("show-user", str(os.getuid()), "-p", "Display", "--value")
        if session:
            fields = dict(
                line.split("=", 1)
                for line in loginctl(
                    "show-session",
                    session,
                    "-p",
                    "Desktop",
                    "-p",
                    "Type",
                    "-p",
                    "Remote",
                    "-p",
                    "User",
                ).splitlines()
            )
            if (
                fields.get("User") == str(os.getuid())
                and fields.get("Remote") == "no"
                and fields.get("Type") in ("wayland", "x11")
            ):
                return fields.get("Desktop", "")
    except (OSError, subprocess.SubprocessError):
        pass
    return ""


def desktop_backend():
    if sys.platform == "darwin":
        return "macos"
    if sys.platform == "win32":
        return "windows"
    if sys.platform == "linux":
        desktop = os.environ.get("XDG_CURRENT_DESKTOP") or login_desktop()
        for name in desktop.lower().split(":"):
            if name in ("kde", "plasma"):
                return "kde" if kde_proxy.tools_version() else None
            if name == "gnome":
                return "gnome" if shutil.which("gsettings") else None
    return None


def saved_backend(record):
    # Releases before KDE support only wrote GNOME (no service) or macOS (service UUID).
    return record.get("backend") or ("macos" if record["service"] else "gnome")


@contextmanager
def backend(instance, record=None, *, name=None, read_only=False):
    name = saved_backend(record) if record else name or desktop_backend()
    service = record["service"] if record else None
    if name == "macos" and sys.platform == "darwin":
        from .macos_proxy import open_proxy

        with open_proxy(service, instance, read_only=read_only) as proxy:
            yield proxy
    elif name == "gnome" and sys.platform == "linux":
        yield GnomeProxy()
    elif name == "kde" and sys.platform == "linux":
        yield kde_proxy.KdeProxy(service)
    elif name == "windows" and sys.platform == "win32":
        from .windows_proxy import WindowsProxy

        yield WindowsProxy(service)
    else:
        raise AppError(
            "system_proxy_unsupported", "系统代理需要 GNOME、KDE Plasma、macOS 或 Windows。", 2
        )


def _desktop_state_dir():
    if sys.platform == "win32":
        local_app_data = os.environ.get("LOCALAPPDATA")
        if local_app_data and Path(local_app_data).is_absolute():
            return Path(local_app_data) / "mihomo-py" / "desktop"
    return Path.home() / ".local/state/mihomo-py/desktop"


class SystemProxy:
    def __init__(self, instance):
        self.instance = str(instance)
        # Desktop preferences are shared by all instances of the current user.
        self.store = Store(_desktop_state_dir())
        self.path = self.store.root / "owner.json"

    def record(self):
        try:
            return json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return None

    def owned(self):
        record = self.record()
        return bool(record and record["instance"] == self.instance)

    def save(self, record):
        atomic_write(self.path, json.dumps(record))

    def status(self, settings):
        record = self.record()
        owned = bool(record and record["instance"] == self.instance)
        name = saved_backend(record) if owned else desktop_backend()
        host, port = proxy_address(settings), settings["proxy_port"]
        enabled = None
        if name:
            with backend(self.instance, record if owned else None, name=name, read_only=True) as p:
                enabled = bool(p and p.uses_endpoint(host, port))
        return {
            "backend": name,
            "enabled": enabled,
            "owned": owned,
            "pending": bool(owned and record["pending"]),
            "host": host,
            "port": port,
        }

    def enable(self, settings):
        with self.store.lock():
            record = self.record()
            if record:
                if record["instance"] != self.instance:
                    raise AppError("system_proxy_busy", "请先在占用系统代理的实例中关闭开关。", 5)
                if not record["pending"] and record["endpoint"] == [
                    proxy_address(settings),
                    settings["proxy_port"],
                ]:
                    with backend(self.instance, record, read_only=True) as proxy:
                        if proxy and proxy.read() == record["target"]:
                            return
                raise AppError("system_proxy_owned", "请先关闭现有系统代理开关。", 5)
            with backend(self.instance) as proxy:
                self.apply(proxy, settings)

    def apply(self, proxy, settings):
        before = proxy.snapshot()
        endpoint = [proxy_address(settings), settings["proxy_port"]]
        target = proxy.target(*endpoint)
        record = {
            "instance": self.instance,
            "backend": proxy.name,
            "service": proxy.service,
            "before": before,
            "target": target,
            "endpoint": endpoint,
            "pending": True,
        }
        self.save(record)
        try:
            proxy.write({k: v for k, v in target.items() if before[k] != v})
            record["pending"] = False
            self.save(record)
        except BaseException:
            record["pending"] = True
            self.restore(proxy, record)
            raise

    def follow(self, settings, *, rollback_endpoint=False):
        """Move an owned proxy after the core has successfully changed endpoints."""
        if not self.owned():
            return
        with self.store.lock():
            record = self.record()
            if not record or record["instance"] != self.instance:
                return
            if record["endpoint"] == [proxy_address(settings), settings["proxy_port"]] and (
                not record["pending"]
            ):
                return
            with backend(self.instance, record) as proxy:
                if proxy is None:  # The original macOS service was removed.
                    self.path.unlink()
                    return
                current = proxy.read()
                if record["pending"] or current != record["target"]:
                    self.restore(proxy, record)
                    return
                # Keep manual proxying on while moving between two live configurations.
                updated = {
                    **record,
                    "endpoint": [proxy_address(settings), settings["proxy_port"]],
                    "previous": current,
                    "pending": True,
                }
                target = updated["target"] = proxy.target(*updated["endpoint"])
                self.save(updated)
                try:
                    proxy.write({k: v for k, v in target.items() if current[k] != v})
                    updated.pop("previous")
                    updated["pending"] = False
                    self.save(updated)
                except BaseException:
                    if rollback_endpoint:
                        actual = proxy.read()
                        proxy.write(
                            {
                                k: v
                                for k, v in current.items()
                                if actual[k] == target[k] and actual[k] != v
                            }
                        )
                        self.save(record)
                    else:
                        self.restore(proxy, {**updated, "pending": True, "previous": current})
                    raise

    def disable(self):
        if not self.owned():
            return
        with self.store.lock():
            record = self.record()
            if record and record["instance"] == self.instance:
                with backend(self.instance, record) as proxy:
                    if proxy is None:
                        self.path.unlink()
                    else:
                        self.restore(proxy, record)

    def restore(self, proxy, record):
        current = proxy.read()
        before, target = record["before"], record["target"]
        changes = {}
        endpoint_changed = False
        previous = record.get("previous", before)
        allowed = record.get("restore_keys", target)

        def still_owned(key):
            return current[key] == target[key] or (
                record["pending"] and current[key] in (before[key], previous[key])
            )

        for group in proxy.groups:
            # Host and port are one endpoint. Preserve a user's replacement as a pair,
            # including its authentication, and keep manual proxy mode for it.
            if group[0] in proxy.mode_keys:
                if endpoint_changed:
                    continue
            elif not all(still_owned(key) for key in group[:2]):
                endpoint_changed = True
                continue
            for key in group:
                if key in allowed and still_owned(key) and current[key] != before[key]:
                    changes[key] = before[key]
        # Reverse the enable order: restore authentication only after its endpoint.
        # A retry must also recognize keys already restored by an interrupted write.
        record["pending"] = True
        record["restore_keys"] = list(changes)
        self.save(record)
        proxy.write({key: changes[key] for key in reversed(target) if key in changes})
        self.path.unlink()
