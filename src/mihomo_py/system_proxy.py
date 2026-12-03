"""Desktop proxy ownership and restoration, independent of the core configuration."""

import json
import os
import shutil
import subprocess
import sys
from contextlib import contextmanager
from pathlib import Path

from .errors import AppError
from .store import Store, atomic_write, proxy_address


class GnomeProxy:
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

    def write(self, changes):
        for key, value in changes.items():
            self.command("set", key, value)
            # A missing session bus or locked dconf key can produce only a warning.
            if self.command("get", key) != value:
                raise AppError("system_proxy_failed", "桌面未接受代理设置，请检查权限。")


def supported():
    desktop = os.environ.get("XDG_CURRENT_DESKTOP", "").lower().split(":")
    return sys.platform == "darwin" or (
        sys.platform == "linux" and "gnome" in desktop and bool(shutil.which("gsettings"))
    )


@contextmanager
def backend(instance, service=None, *, restoring=False):
    if sys.platform == "darwin":
        from .macos_proxy import open_proxy

        with open_proxy(service, instance) as proxy:
            yield proxy
        return
    if sys.platform != "linux" or (not restoring and not supported()):
        raise AppError("system_proxy_unsupported", "系统代理支持 macOS 和 GNOME 桌面会话。", 2)
    yield GnomeProxy()


class SystemProxy:
    def __init__(self, instance):
        self.instance = str(instance)
        # Desktop preferences are shared by all instances of the current user.
        self.store = Store(Path.home() / ".local/state/mihomo-py/desktop")
        self.path = self.store.root / "owner.json"

    def record(self):
        try:
            return json.loads(self.path.read_text())
        except FileNotFoundError:
            return None

    def owned(self):
        record = self.record()
        return bool(record and record["instance"] == self.instance)

    def save(self, record):
        atomic_write(self.path, json.dumps(record))

    def enable(self, settings):
        with self.store.lock():
            record = self.record()
            if record:
                if record["instance"] != self.instance:
                    raise AppError("system_proxy_busy", "请先在占用系统代理的实例中关闭开关。", 5)
                raise AppError("system_proxy_owned", "请先关闭现有系统代理开关。", 5)
            with backend(self.instance) as proxy:
                self.apply(proxy, settings)

    def apply(self, proxy, settings):
        before = proxy.read()
        endpoint = [proxy_address(settings), settings["proxy_port"]]
        target = proxy.target(*endpoint)
        record = {
            "instance": self.instance,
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
            with backend(self.instance, record["service"], restoring=True) as proxy:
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
                with backend(self.instance, record["service"], restoring=True) as proxy:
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
