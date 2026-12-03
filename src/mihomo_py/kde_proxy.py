"""KDE Plasma proxy settings shared by KIO and desktop browsers."""

import os
import shutil
import subprocess
import tempfile
from pathlib import Path
from urllib.parse import urlsplit
from uuid import uuid4

from .errors import AppError


def tools_version():
    for version in dict.fromkeys((os.environ.get("KDE_SESSION_VERSION"), "6", "5")):
        if version in ("5", "6") and all(
            shutil.which(f"{tool}{version}") for tool in ("kreadconfig", "kwriteconfig")
        ):
            return version
    return None


class KdeProxy:
    name = "kde"
    groups = (("httpProxy",), ("httpsProxy",), ("socksProxy",), ("ProxyType",))
    mode_keys = {"ProxyType"}

    def __init__(self, service=None):
        self.version = tools_version()
        if self.version is None:
            raise AppError(
                "system_proxy_unavailable", "KDE 系统代理需要 kreadconfig 和 kwriteconfig。"
            )
        home = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
        if not home.is_absolute():
            home = Path.home() / ".config"
        self.service = service or str(home / "kioslaverc")

    def target(self, host, port):
        return {
            "httpProxy": f"http://{host} {port}",
            "httpsProxy": f"http://{host} {port}",
            "socksProxy": f"socks://{host} {port}",
            "ProxyType": "1",
        }

    def command(self, tool, key, *args, filename=None, config_dirs=None, group="Proxy Settings"):
        env = {**os.environ, "XDG_CONFIG_HOME": str(Path(self.service).parent)}
        if config_dirs is not None:
            env["XDG_CONFIG_DIRS"] = config_dirs
        try:
            return subprocess.run(
                [
                    tool + self.version,
                    "--file",
                    filename or self.service,
                    "--group",
                    group,
                    "--key",
                    key,
                    *args,
                ],
                env=env,
                check=True,
                capture_output=True,
                text=True,
                timeout=5,
            ).stdout.removesuffix("\n")
        except (OSError, subprocess.SubprocessError) as exc:
            raise AppError(
                "system_proxy_unavailable", "无法读写 KDE 系统代理，请检查桌面配置。"
            ) from exc

    def value(self, key, filename=None):
        absent = "__mihomo_py_unset__"
        value = self.command("kreadconfig", key, "--default", absent, filename=filename)
        if value == absent:
            second = self.command("kreadconfig", key, "--default", absent + "2", filename=filename)
            if second != value:
                return None
        return value

    def read(self):
        try:
            original = Path(self.service).read_bytes()
        except FileNotFoundError:
            return {key: None for (key,) in self.groups}
        # KConfig itself normalizes escapes, spacing and group names. Use a private
        # copy to inspect its canonical flags without rewriting the user's file.
        with tempfile.TemporaryDirectory() as tmp:
            config = Path(tmp) / "kioslaverc"
            config.write_bytes(original)
            self.command(
                "kwriteconfig",
                "normalize",
                "--",
                "1",
                filename=str(config),
                group=f"mihomo-py-{uuid4().hex}",
            )
            values = {key: self.value(key, str(config)) for (key,) in self.groups}
            lines = config.read_bytes().splitlines()
        in_group = False
        for line in lines:
            if line.startswith(b"["):
                in_group = line == b"[Proxy Settings]"
            elif in_group:
                entry = line.partition(b"=")[0]
                key, bracket, flags = entry.partition(b"[")
                key = key.decode("utf-8", errors="replace")
                if key in values and bracket and values[key] != {"custom_entry": True}:
                    if flags == b"$d]":
                        values[key] = {"deleted": True}
                    elif flags != b"$i]":
                        values[key] = {"custom_entry": True}
        return values

    def snapshot(self):
        values = self.read()
        if {"custom_entry": True} in values.values():
            raise AppError(
                "system_proxy_custom_entry",
                "KDE 代理包含表达式或本地化条目。",
                5,
                "请先在 KDE 代理设置中将这些条目改为普通值。",
            )
        return values

    def uses_endpoint(self, host, port):
        # A relative KConfig name also resolves inherited desktop defaults.
        configured = {
            key: self.value(key, "kioslaverc") for key in ("ProxyType", "httpProxy", "httpsProxy")
        }
        if configured["ProxyType"] != "1":
            return False
        for key in ("httpProxy", "httpsProxy"):
            address = (configured[key] or "").replace(" ", ":")
            try:
                url = urlsplit(address if "://" in address else "http://" + address)
                if (url.scheme, url.hostname, url.port or 80) != ("http", host, port):
                    return False
            except ValueError:
                return False
        return True

    def write(self, changes):
        for key, value in changes.items():
            if value == {"deleted": True}:
                # KConfig emits [$d] only for a key with a lower-priority default.
                # Keep an explicit mask even if the original system default disappeared.
                with tempfile.TemporaryDirectory() as defaults:
                    Path(defaults, "kioslaverc").write_text(f"[Proxy Settings]\n{key}=default\n")
                    dirs = os.environ.get("XDG_CONFIG_DIRS") or "/etc/xdg"
                    self.command(
                        "kwriteconfig",
                        key,
                        "--delete",
                        filename="kioslaverc",
                        config_dirs=f"{dirs}:{defaults}",
                    )
            elif value is None:
                self.command("kwriteconfig", key, "--delete")
            else:
                # The cascaded write respects administrator-locked keys. KConfig may
                # elide a value identical to an inherited default; keep a local override
                # in that case so external edits and restoration can be tracked.
                self.command("kwriteconfig", key, "--", value, filename="kioslaverc")
                if self.value(key) is None and self.value(key, "kioslaverc") == value:
                    self.command("kwriteconfig", key, "--", value)
            actual = self.read()[key] if isinstance(value, dict) else self.value(key)
            if actual != value:
                raise AppError("system_proxy_failed", "桌面未接受代理设置，请检查权限。")
        bus = os.environ.get("DBUS_SESSION_BUS_ADDRESS")
        if not bus:
            socket = Path(os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}") / "bus"
            if not socket.is_socket():
                return
            bus = f"unix:path={socket}"
        try:
            subprocess.run(
                [
                    "dbus-send",
                    "--session",
                    "--type=signal",
                    "/KIO/Scheduler",
                    "org.kde.KIO.Scheduler.reparseSlaveConfiguration",
                    "string:",
                ],
                env={**os.environ, "DBUS_SESSION_BUS_ADDRESS": bus},
                check=True,
                capture_output=True,
                timeout=5,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            raise AppError("system_proxy_failed", "无法通知 KDE 重新加载代理设置。") from exc
