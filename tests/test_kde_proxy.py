import asyncio
import json
import sys

import pytest
from textual.widgets import Button

from mihomo_py.errors import AppError
from mihomo_py.kde_proxy import KdeProxy, tools_version
from mihomo_py.system_proxy import SystemProxy
from mihomo_py.tui import MihomoApp


@pytest.fixture
def plasma(tmp_path, monkeypatch):
    if sys.platform != "linux" or not tools_version():
        pytest.skip("requires KDE KConfig tools")
    for key, value in {
        "HOME": tmp_path,
        "XDG_CURRENT_DESKTOP": "KDE",
        "XDG_CONFIG_HOME": tmp_path / "config",
        "XDG_CONFIG_DIRS": tmp_path / "defaults",
        "XDG_RUNTIME_DIR": tmp_path / "run",
    }.items():
        monkeypatch.setenv(key, str(value))
    monkeypatch.delenv("DBUS_SESSION_BUS_ADDRESS", raising=False)
    for name in ("config", "defaults", "run"):
        (tmp_path / name).mkdir(mode=0o700)
    return KdeProxy()


def test_inheritance_and_pinned_desktop(plasma, tmp_path, monkeypatch):
    (tmp_path / "defaults/kioslaverc").write_text("[Proxy Settings]\nProxyType=2\n")
    plasma.write({"httpsProxy": ""})
    owner = SystemProxy(tmp_path / "one")
    before = plasma.read()
    owner.enable({"host": "0.0.0.0", "proxy_port": 7897})
    assert plasma.uses_endpoint("127.0.0.1", 7897)
    monkeypatch.setenv("XDG_CURRENT_DESKTOP", "GNOME")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "other"))
    assert owner.status({"host": "127.0.0.1", "proxy_port": 7897})["enabled"]
    owner.disable()
    assert plasma.read() == before and plasma.value("ProxyType", "kioslaverc") == "2"
    assert not (tmp_path / "other/kioslaverc").exists()


@pytest.mark.parametrize("defaults_removed", [False, True])
def test_restore_explicitly_masked_defaults(plasma, tmp_path, defaults_removed):
    (tmp_path / "defaults/kioslaverc").write_text("[Proxy Settings]\nhttpProxy=http://office 80\n")
    (tmp_path / "config/kioslaverc").write_text(" [Proxy Settings]  \n  httpProxy[$d]  \n")
    owner = SystemProxy(tmp_path / "instance")
    owner.enable({"host": "127.0.0.1", "proxy_port": 7897})
    if defaults_removed:
        (tmp_path / "defaults/kioslaverc").unlink()
    owner.disable()
    assert plasma.value("httpProxy", "kioslaverc") is None
    assert plasma.read()["httpProxy"] == {"deleted": True}


@pytest.mark.parametrize(
    ("section", "entry"),
    [
        ("[Proxy Settings]", "httpsProxy[$e]"),
        ("  [Proxy Settings]   ", "  httpsProxy[$e] "),
        (r"[Proxy\sSettings]", r"httpsProx\x79[$e]"),
    ],
)
def test_dynamic_proxy_values_are_preserved(plasma, tmp_path, monkeypatch, section, entry):
    file = tmp_path / "config/kioslaverc"
    template = f"{section}\n{entry}=http://$OFFICE_PROXY_HOST 3128\n"
    file.write_text(template)
    monkeypatch.setenv("OFFICE_PROXY_HOST", "first.test")
    owner = SystemProxy(tmp_path / "instance")
    with pytest.raises(AppError, match="表达式"):
        owner.enable({"host": "127.0.0.1", "proxy_port": 7897})
    assert file.read_text() == template and not owner.owned()
    monkeypatch.setenv("OFFICE_PROXY_HOST", "next.test")
    assert plasma.value("httpsProxy", "kioslaverc") == "http://next.test 3128"


def test_existing_environment_variable_named_like_default_marker(plasma, tmp_path):
    before = {"httpProxy": "__mihomo_py_unset__", "ProxyType": "4"}
    plasma.write(before)
    owner = SystemProxy(tmp_path / "instance")
    owner.enable({"host": "127.0.0.1", "proxy_port": 7897})
    owner.disable()
    assert all(plasma.value(key) == value for key, value in before.items())


def test_immutable_settings_rollback(plasma, tmp_path):
    (tmp_path / "defaults/kioslaverc").write_text("[Proxy Settings]\nProxyType[$i]=0\n")
    owner = SystemProxy(tmp_path / "test")
    before = plasma.read()
    with pytest.raises(AppError):
        owner.enable({"host": "127.0.0.1", "proxy_port": 7897})
    assert not owner.owned() and plasma.read() == before


@pytest.mark.integration
def test_kde_cli_lifecycle(plasma, real_core, command, source, monkeypatch):
    def cli(*args, expected=0):
        return json.loads(command("system-proxy", *args, expected=expected).stdout)

    assert cli("status")["enabled"] is False
    for verb in ("enable", "disable"):
        assert not cli(verb, "--dry-run", expected=10)["executed"]
    assert command("system-proxy", "enable", expected=3)
    assert not real_core.system_proxy.owned()
    real_core.put_sub("demo", str(source), create=True)
    real_core.use("demo")
    real_core.start()
    original = plasma.read()
    assert cli("enable") == cli("enable") == {"owned": True}
    status = cli("status")
    assert status["backend"] == "kde" and status["owned"] and status["enabled"]
    plasma.write({"httpsProxy": "http://personal.test 4141"})
    assert cli("status")["enabled"] is False
    assert command("system-proxy", "enable", expected=5)
    assert cli("disable") == cli("disable") == {"owned": False}
    assert plasma.value("httpsProxy") == "http://personal.test 4141"
    plasma.write(original)
    cli("enable")
    monkeypatch.setenv("XDG_CURRENT_DESKTOP", "unrecognized")
    command("core", "stop")
    assert plasma.read() == original and not real_core.system_proxy.owned()
    assert cli("status")["enabled"] is None


@pytest.mark.integration
@pytest.mark.asyncio
async def test_kde_tui_and_cli_share_ownership(plasma, real_core, source, command):
    real_core.put_sub("demo", str(source), create=True)
    real_core.use("demo")
    real_core.start()
    app = MihomoApp(real_core)
    async with app.run_test(size=(80, 24)) as pilot:
        await pilot.pause()
        await asyncio.wait_for(app.workers.wait_for_complete(), 15)
        await pilot.click("#settings")
        toggle = app.screen.query_one("#system-proxy", Button)
        assert not toggle.disabled
        await pilot.click(toggle)
        await pilot.pause()
        await asyncio.wait_for(app.workers.wait_for_complete(), 15)
        status = json.loads(command("system-proxy", "status").stdout)
        assert status["backend"] == "kde" and status["owned"] and status["enabled"]
    command("system-proxy", "disable")
    assert not real_core.system_proxy.owned() and plasma.value("ProxyType") is None
