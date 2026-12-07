import sys
from contextlib import contextmanager
from uuid import uuid4

import pytest

from mihomo_py import proxy as shell_proxy
from mihomo_py.errors import AppError
from mihomo_py.system_proxy import SystemProxy
from mihomo_py.windows_proxy import DEFAULT_BYPASS, WindowsProxy, _notify_wininet


class FakeWinReg:
    HKEY_CURRENT_USER = object()
    KEY_READ = 1
    KEY_SET_VALUE = 2
    REG_SZ = 1
    REG_DWORD = 4

    def __init__(self, initial=None):
        self.store = {} if initial is None else {k: dict(v) for k, v in initial.items()}
        self.writes = []

    @contextmanager
    def OpenKey(self, root, subkey, reserved=0, access=0):
        if subkey not in self.store:
            raise FileNotFoundError(subkey)
        yield self.store[subkey]

    @contextmanager
    def CreateKeyEx(self, root, subkey, reserved=0, access=0):
        yield self.store.setdefault(subkey, {})

    def QueryValueEx(self, handle, name):
        if name not in handle:
            raise FileNotFoundError(name)
        return handle[name]

    def SetValueEx(self, handle, name, reserved, kind, value):
        self.writes.append((name, kind, value))
        handle[name] = (value, kind)

    def DeleteValue(self, handle, name):
        self.writes.append((name, None, None))
        if name not in handle:
            raise FileNotFoundError(name)
        del handle[name]


@pytest.fixture
def fake_windows(tmp_path, monkeypatch):
    reg = FakeWinReg(
        {
            r"Software\Microsoft\Windows\CurrentVersion\Internet Settings": {
                "ProxyEnable": (0, FakeWinReg.REG_DWORD),
                "ProxyServer": ("office.test:3128", FakeWinReg.REG_SZ),
                "AutoConfigURL": ("http://office.test/proxy.pac", FakeWinReg.REG_SZ),
                "UnrelatedKey": ("keep-me", FakeWinReg.REG_SZ),
            }
        }
    )
    notifications = []
    proxy_obj = WindowsProxy(reg=reg, notify=lambda: notifications.append(1))
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "local"))
    monkeypatch.setattr("mihomo_py.system_proxy.desktop_backend", lambda: "windows")

    @contextmanager
    def fake_backend(instance, record=None, *, name=None, read_only=False):
        yield proxy_obj

    monkeypatch.setattr("mihomo_py.system_proxy.backend", fake_backend)
    return reg, proxy_obj, notifications


def test_windows_proxy_lifecycle_order_and_unrelated_keys(fake_windows, tmp_path):
    reg, win_proxy, notifications = fake_windows
    owner = SystemProxy(tmp_path / "one")
    other = SystemProxy(tmp_path / "two")
    before = win_proxy.read()

    owner.enable({"host": "0.0.0.0", "proxy_port": 17897})
    assert win_proxy.read() == {
        "ProxyServer": "127.0.0.1:17897",
        "ProxyOverride": DEFAULT_BYPASS,
        "AutoConfigURL": None,
        "ProxyEnable": 1,
    }
    assert win_proxy.uses_endpoint("127.0.0.1", 17897)
    assert [w[0] for w in reg.writes] == [
        "ProxyServer",
        "ProxyOverride",
        "AutoConfigURL",
        "ProxyEnable",
    ]
    assert len(notifications) == 1

    with pytest.raises(AppError, match="实例"):
        other.enable({"host": "127.0.0.1", "proxy_port": 27897})
    other.disable()
    assert owner.owned()

    reg.writes.clear()
    owner.disable()
    assert win_proxy.read() == before
    assert [w[0] for w in reg.writes] == [
        "ProxyEnable",
        "AutoConfigURL",
        "ProxyOverride",
        "ProxyServer",
    ]
    assert (
        reg.store[win_proxy.service]["UnrelatedKey"] == ("keep-me", FakeWinReg.REG_SZ)
    )
    assert "ProxyOverride" not in reg.store[win_proxy.service]
    assert not owner.owned()
    assert len(notifications) == 2


def test_windows_proxy_preserves_external_server_edit(fake_windows, tmp_path):
    _, win_proxy, _ = fake_windows
    owner = SystemProxy(tmp_path / "one")
    owner.enable({"host": "127.0.0.1", "proxy_port": 7897})
    win_proxy.write({"ProxyServer": "corp.test:8080"})
    owner.disable()
    assert win_proxy.read() == {
        "ProxyServer": "corp.test:8080",
        "ProxyOverride": DEFAULT_BYPASS,
        "AutoConfigURL": None,
        "ProxyEnable": 1,
    }
    assert not owner.owned()


def test_windows_proxy_preserves_external_override_only(fake_windows, tmp_path):
    _, win_proxy, _ = fake_windows
    owner = SystemProxy(tmp_path / "one")
    before = win_proxy.read()
    owner.enable({"host": "127.0.0.1", "proxy_port": 7897})
    win_proxy.write({"ProxyOverride": "custom.local;<local>"})
    owner.disable()
    assert win_proxy.read() == {
        **before,
        "ProxyOverride": "custom.local;<local>",
    }
    assert not owner.owned()


def test_windows_proxy_uses_endpoint_formats():
    reg = FakeWinReg()
    win_proxy = WindowsProxy(reg=reg, notify=lambda: None)
    assert not win_proxy.uses_endpoint("127.0.0.1", 7897)

    win_proxy.write({"ProxyEnable": 1, "ProxyServer": "127.0.0.1:7897"})
    assert win_proxy.uses_endpoint("127.0.0.1", 7897)
    assert not win_proxy.uses_endpoint("127.0.0.1", 7898)

    win_proxy.write({"ProxyServer": "http=127.0.0.1:7897;https=127.0.0.1:7897"})
    assert win_proxy.uses_endpoint("127.0.0.1", 7897)

    win_proxy.write({"ProxyServer": "http=127.0.0.1:7897;https=127.0.0.1:9999"})
    assert not win_proxy.uses_endpoint("127.0.0.1", 7897)

    win_proxy.write(
        {"ProxyServer": "127.0.0.1:7897", "AutoConfigURL": "http://corp.test/pac"}
    )
    assert not win_proxy.uses_endpoint("127.0.0.1", 7897)


def test_windows_proxy_follow_rollback(fake_windows, tmp_path, monkeypatch):
    _, win_proxy, _ = fake_windows
    owner = SystemProxy(tmp_path / "instance")
    before = win_proxy.read()
    old = {"host": "127.0.0.1", "proxy_port": 1234}
    owner.enable(old)
    real_write = win_proxy.write

    def fail_on_move(changes):
        if changes.get("ProxyServer") == "127.0.0.1:5678":
            real_write(changes)
            raise AppError("failed", "injected failure")
        real_write(changes)

    monkeypatch.setattr(win_proxy, "write", fail_on_move)
    with pytest.raises(AppError):
        owner.follow({**old, "proxy_port": 5678}, rollback_endpoint=True)
    assert owner.owned()
    assert win_proxy.read() == win_proxy.target("127.0.0.1", 1234)
    owner.disable()
    assert win_proxy.read() == before


def test_windows_shell_statements():
    variables = {
        "HTTP_PROXY": "http://127.0.0.1:7897",
        "HTTPS_PROXY": "http://127.0.0.1:7897",
        "NO_PROXY": "localhost,'quoted'",
        "http_proxy": "http://127.0.0.1:7897",
        "https_proxy": "http://127.0.0.1:7897",
        "no_proxy": "localhost,'quoted'",
    }
    ps_set = shell_proxy.shell_statements(variables, "powershell")
    assert ps_set.splitlines() == [
        "$env:HTTP_PROXY = 'http://127.0.0.1:7897'",
        "$env:HTTPS_PROXY = 'http://127.0.0.1:7897'",
        "$env:NO_PROXY = 'localhost,''quoted'''",
    ]
    ps_unset = shell_proxy.shell_statements(variables, "powershell", unset=True)
    assert ps_unset.splitlines() == [
        "Remove-Item Env:HTTP_PROXY -ErrorAction SilentlyContinue",
        "Remove-Item Env:HTTPS_PROXY -ErrorAction SilentlyContinue",
        "Remove-Item Env:NO_PROXY -ErrorAction SilentlyContinue",
    ]
    cmd_set = shell_proxy.shell_statements(variables, "cmd")
    assert cmd_set.splitlines() == [
        'set "HTTP_PROXY=http://127.0.0.1:7897"',
        'set "HTTPS_PROXY=http://127.0.0.1:7897"',
        'set "NO_PROXY=localhost,\'quoted\'"',
    ]
    cmd_unset = shell_proxy.shell_statements(variables, "cmd", unset=True)
    assert cmd_unset.splitlines() == [
        'set "HTTP_PROXY="',
        'set "HTTPS_PROXY="',
        'set "NO_PROXY="',
    ]


@pytest.mark.skipif(sys.platform != "win32", reason="requires real Windows registry and WinINet")
def test_native_windows_registry_and_wininet_notify():
    import winreg

    subkey = rf"Software\mihomo-py-test-{uuid4().hex}"
    win_proxy = WindowsProxy(service=subkey)
    try:
        assert win_proxy.read() == {
            "ProxyServer": None,
            "ProxyOverride": None,
            "AutoConfigURL": None,
            "ProxyEnable": None,
        }
        target = win_proxy.target("127.0.0.1", 17897)
        win_proxy.write(target)
        assert win_proxy.read() == target
        assert win_proxy.uses_endpoint("127.0.0.1", 17897)
        win_proxy.write({k: None for k in target})
        assert win_proxy.read() == {k: None for k in target}
        _notify_wininet()
    finally:
        try:
            winreg.DeleteKey(winreg.HKEY_CURRENT_USER, subkey)
        except FileNotFoundError:
            pass
