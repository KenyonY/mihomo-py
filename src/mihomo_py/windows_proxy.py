"""Windows per-user WinINet system proxy management via HKCU Internet Settings."""

import ctypes
from ctypes import wintypes

from .errors import AppError

INTERNET_SETTINGS_KEY = r"Software\Microsoft\Windows\CurrentVersion\Internet Settings"
INTERNET_OPTION_REFRESH = 37
INTERNET_OPTION_SETTINGS_CHANGED = 39
DEFAULT_BYPASS = (
    "localhost;127.*;10.*;172.16.*;172.17.*;172.18.*;172.19.*;"
    "172.20.*;172.21.*;172.22.*;172.23.*;172.24.*;172.25.*;172.26.*;"
    "172.27.*;172.28.*;172.29.*;172.30.*;172.31.*;192.168.*;<local>"
)


def _notify_wininet():
    try:
        wininet = ctypes.WinDLL("wininet", use_last_error=True)
        wininet.InternetSetOptionW.argtypes = [
            wintypes.HANDLE,
            wintypes.DWORD,
            wintypes.LPVOID,
            wintypes.DWORD,
        ]
        wininet.InternetSetOptionW.restype = wintypes.BOOL
        for option in (INTERNET_OPTION_SETTINGS_CHANGED, INTERNET_OPTION_REFRESH):
            if not wininet.InternetSetOptionW(None, option, None, 0):
                raise ctypes.WinError(ctypes.get_last_error())
    except OSError as exc:
        raise AppError("system_proxy_failed", "无法通知 Windows 重新加载代理设置。") from exc


def _normalize_endpoint(value):
    text = value.strip()
    if "://" in text:
        _, _, text = text.partition("://")
    return text.rstrip("/")


class WindowsProxy:
    name = "windows"
    mode_keys = {"ProxyEnable", "AutoConfigURL", "ProxyOverride"}
    groups = (
        ("ProxyServer",),
        ("ProxyOverride",),
        ("AutoConfigURL",),
        ("ProxyEnable",),
    )

    def __init__(self, service=None, *, reg=None, notify=_notify_wininet):
        self.service = service or INTERNET_SETTINGS_KEY
        self._reg = reg
        self._notify = notify

    def _winreg(self):
        if self._reg is not None:
            return self._reg
        import winreg

        return winreg

    def target(self, host, port):
        return {
            "ProxyServer": f"{host}:{port}",
            "ProxyOverride": DEFAULT_BYPASS,
            "AutoConfigURL": None,
            "ProxyEnable": 1,
        }

    def read(self):
        reg = self._winreg()
        try:
            with reg.OpenKey(reg.HKEY_CURRENT_USER, self.service, 0, reg.KEY_READ) as handle:
                values = {}
                for (key,) in self.groups:
                    try:
                        value, _ = reg.QueryValueEx(handle, key)
                    except FileNotFoundError:
                        value = None
                    values[key] = value
                return values
        except FileNotFoundError:
            return {key: None for (key,) in self.groups}
        except OSError as exc:
            raise AppError(
                "system_proxy_unavailable", "无法读取 Windows 系统代理设置，请检查注册表权限。"
            ) from exc

    snapshot = read

    def uses_endpoint(self, host, port):
        values = self.read()
        if values.get("ProxyEnable") != 1:
            return False
        if values.get("AutoConfigURL"):
            return False
        server = values.get("ProxyServer")
        if not isinstance(server, str) or not server.strip():
            return False
        expected = f"{host}:{port}"
        if "=" not in server:
            return _normalize_endpoint(server) == expected
        entries = {}
        for part in server.split(";"):
            part = part.strip()
            if not part or "=" not in part:
                continue
            scheme, _, address = part.partition("=")
            entries[scheme.strip().lower()] = _normalize_endpoint(address)
        if entries.get("http") != expected:
            return False
        return "https" not in entries or entries["https"] == expected

    def write(self, changes):
        if not changes:
            return
        reg = self._winreg()
        try:
            with reg.CreateKeyEx(
                reg.HKEY_CURRENT_USER,
                self.service,
                0,
                reg.KEY_READ | reg.KEY_SET_VALUE,
            ) as handle:
                for key, value in changes.items():
                    if value is None:
                        try:
                            reg.DeleteValue(handle, key)
                        except FileNotFoundError:
                            pass
                    elif key == "ProxyEnable":
                        reg.SetValueEx(handle, key, 0, reg.REG_DWORD, int(value))
                    else:
                        reg.SetValueEx(handle, key, 0, reg.REG_SZ, str(value))
        except OSError as exc:
            raise AppError(
                "system_proxy_failed", "无法写入 Windows 系统代理设置，请检查注册表权限。"
            ) from exc
        actual = self.read()
        for key, value in changes.items():
            if actual.get(key) != value:
                raise AppError("system_proxy_failed", "Windows 未接受代理设置，请检查权限。")
        if self._notify is not None:
            self._notify()
