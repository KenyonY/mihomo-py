import asyncio
import json
import os
import shutil
import sys

import pytest
from textual.widgets import Button

from mihomo_py.errors import AppError
from mihomo_py.macos_proxy import MacProxy
from mihomo_py.system_proxy import GnomeProxy, SystemProxy
from mihomo_py.tui import MihomoApp


@pytest.fixture
def desktop(tmp_path, monkeypatch):
    if sys.platform != "linux" or not shutil.which("gsettings"):
        pytest.skip("requires GNOME gsettings")
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("GSETTINGS_BACKEND", "keyfile")
    monkeypatch.setenv("XDG_CURRENT_DESKTOP", "ubuntu:GNOME")
    prefs = GnomeProxy()
    previous = {
        "http.host": "'company.test'",
        "http.port": "3128",
        "http.use-authentication": "true",
        "mode": "'auto'",
    }
    prefs.write(previous)
    return prefs


def test_owner_drift_and_unrelated_keys(desktop, tmp_path):
    owner = SystemProxy(tmp_path / "one")
    other = SystemProxy(tmp_path / "two")
    original = desktop.read()
    desktop.command("set", "autoconfig-url", "'http://company.test/proxy.pac'")
    owner.enable({"host": "0.0.0.0", "proxy_port": 17897})
    assert desktop.read() == desktop.target("127.0.0.1", 17897)
    with pytest.raises(AppError, match="实例"):
        other.enable({"host": "127.0.0.1", "proxy_port": 27897})
    other.disable()
    desktop.write({"https.host": "'my-new-proxy.test'", "https.port": "8088"})
    owner.disable()
    assert desktop.read() == {
        **original,
        "https.host": "'my-new-proxy.test'",
        "https.port": "8088",
        "mode": "'manual'",
    }
    assert desktop.command("get", "autoconfig-url") == "'http://company.test/proxy.pac'"
    assert not owner.owned()


def test_legacy_gnome_owner_restores_after_desktop_change(desktop, tmp_path, monkeypatch):
    owner = SystemProxy(tmp_path / "one")
    settings = {"host": "127.0.0.1", "proxy_port": 17897}
    before = desktop.read()
    owner.enable(settings)
    record = owner.record()
    del record["backend"]
    owner.save(record)
    monkeypatch.setenv("XDG_CURRENT_DESKTOP", "KDE")
    assert owner.status(settings)["backend"] == "gnome"
    owner.disable()
    assert desktop.read() == before


def test_partial_write_rollback_and_retry(desktop, tmp_path, monkeypatch):
    owner = SystemProxy(tmp_path / "instance")
    original = desktop.read()
    real = GnomeProxy.write

    def fail_after_first_write(self, changes):
        key = next(iter(changes))
        real(self, {key: changes[key]})
        raise AppError("failed", "injected failure")

    with monkeypatch.context() as patch:
        patch.setattr(GnomeProxy, "write", fail_after_first_write)
        with pytest.raises(AppError):
            owner.enable({"host": "127.0.0.1", "proxy_port": 7897})
    assert owner.owned()
    owner.disable()
    assert desktop.read() == original and not owner.owned()


def test_restore_retry_cannot_reclaim_an_externally_changed_endpoint(
    desktop, tmp_path, monkeypatch
):
    owner = SystemProxy(tmp_path / "instance")
    original = desktop.read()
    owner.enable({"host": "127.0.0.1", "proxy_port": 7897})
    desktop.write({"http.port": original["http.port"]})

    def interrupted(self, changes):
        assert "http.host" not in changes
        raise AppError("failed", "injected failure")

    with monkeypatch.context() as patch:
        patch.setattr(GnomeProxy, "write", interrupted)
        with pytest.raises(AppError):
            owner.disable()
    owner.disable()
    assert desktop.read() == {
        **original,
        "http.host": "'127.0.0.1'",
        "http.use-authentication": "false",
        "mode": "'manual'",
    }
    assert not owner.owned()


def test_failed_port_move_restores_running_endpoint(desktop, tmp_path, monkeypatch):
    owner = SystemProxy(tmp_path / "instance")
    original = desktop.read()
    old = {"host": "127.0.0.1", "proxy_port": 1234}
    owner.enable(old)
    real_write = GnomeProxy.write

    def fail_on_new_port(self, changes):
        if changes.get("https.port") == "5678":
            real_write(self, {"http.port": "5678"})
            raise AppError("failed", "injected failure")
        real_write(self, changes)

    monkeypatch.setattr(GnomeProxy, "write", fail_on_new_port)
    with pytest.raises(AppError):
        owner.follow({**old, "proxy_port": 5678}, rollback_endpoint=True)
    assert owner.owned() and desktop.read() == desktop.target("127.0.0.1", 1234)
    owner.disable()
    assert desktop.read() == original


@pytest.mark.integration
@pytest.mark.asyncio
async def test_settings_toggle_real_core_and_cli_stop(desktop, real_core, source, command):
    original = desktop.read()
    real_core.put_sub("a", str(source), create=True)
    real_core.use("a")
    real_core.start()
    app = MihomoApp(real_core)

    async def settle(pilot):
        await pilot.pause()
        await asyncio.wait_for(app.workers.wait_for_complete(), 15)
        await pilot.pause()

    async with app.run_test(size=(80, 24)) as pilot:
        await settle(pilot)
        await pilot.click("#settings")
        for enabled in (True, False, True):
            button = app.screen.query_one("#system-proxy", Button)
            assert not button.disabled
            await pilot.click(button)
            await settle(pilot)
            assert not app.last_error
            assert real_core.system_proxy.owned() == enabled
            if enabled:
                port = real_core.engine.running()["settings"]["proxy_port"]
                assert desktop.read() == desktop.target("127.0.0.1", port)
            else:
                assert desktop.read() == original
        await pilot.press("escape")
    # Exiting the TUI preserves the background core and its proxy.
    assert desktop.read() == desktop.target("127.0.0.1", port)
    from conftest import free_ports

    new_port, _ = free_ports()
    command("config", "set", "--proxy-port", str(new_port))
    assert desktop.read() == desktop.target("127.0.0.1", new_port)
    assert json.loads(command("core", "stop").stdout)["stopped"]
    assert desktop.read() == original and not real_core.system_proxy.owned()


def check_mac_ownership(sc, prefs):
    first = MacProxy(sc, prefs, "fixture", "account-a-instance")
    second = MacProxy(sc, prefs, "fixture", "account-b-instance")
    saved = {"ExceptionsList": ["localhost"], "HTTPProxy": "office", "ProxyAutoConfigEnable": 1}
    assert sc.SCPreferencesPathSetValue(prefs, first.path, saved)
    before = first.read()
    assert first.can_manage(restoring=False)
    target = first.target("127.0.0.1", 7897)
    first.write(target)
    assert first.read() == target
    with pytest.raises(AppError, match="实例"):
        second.can_manage(restoring=False)
    assert not second.can_manage(restoring=True)
    assert first.can_manage(restoring=True)
    first.write(before)
    assert first.config() == saved
    assert second.can_manage(restoring=False) and second.owner() is None


def test_mac_ownership_across_login_users():
    from unittest.mock import Mock

    sc = Mock()
    prefs = {}

    def put(prefs, key, value):
        prefs[key] = value
        return True

    sc.SCPreferencesGetValue.side_effect = dict.get
    sc.SCPreferencesPathGetValue.side_effect = dict.get
    sc.SCPreferencesSetValue.side_effect = put
    sc.SCPreferencesPathSetValue.side_effect = put
    sc.SCPreferencesRemoveValue.side_effect = lambda prefs, key: prefs.pop(key) is not None
    check_mac_ownership(sc, prefs)


@pytest.mark.skipif(sys.platform != "darwin", reason="requires Apple's SystemConfiguration")
def test_native_mac_proxy_in_private_preferences(tmp_path):
    if os.geteuid() != 0:
        pytest.skip("macOS requires root to lock private SCPreferences without interactive consent")
    import Security
    import SystemConfiguration as sc

    # Exercise both bridges with a private preferences file, outside the active network set.
    status, auth = Security.AuthorizationCreate(None, None, 0, None)
    assert status == 0
    try:
        prefs = sc.SCPreferencesCreateWithAuthorization(
            None, "mihomo-py-test", str(tmp_path / "proxy.plist"), auth
        )
        assert prefs
    finally:
        Security.AuthorizationFree(auth, 0)
    prefs = sc.SCPreferencesCreate(None, "mihomo-py-test", str(tmp_path / "proxy.plist"))
    assert sc.SCPreferencesLock(prefs, False)
    try:
        check_mac_ownership(sc, prefs)
    finally:
        sc.SCPreferencesUnlock(prefs)
