import json

import pytest
import yaml

from mihomo_py.controller import Controller
from mihomo_py.tui import MihomoApp


@pytest.mark.integration
def test_hot_mode_switch_preserves_pid_and_updates_runtime(real_core, command, source):
    command("sub", "add", "work", str(source))
    command("sub", "use", "work")
    started = json.loads(command("core", "start").stdout)
    pid = started["pid"]
    assert started["settings"]["mode"] == "rule"

    before = real_core.engine.runtime_path.read_bytes()
    command("config", "set", "--language", "en")
    assert real_core.engine.runtime_path.read_bytes() == before
    assert json.loads(command("core", "status").stdout)["pid"] == pid

    for next_mode in ("global", "direct", "rule"):
        command("config", "set", "--mode", next_mode, "--language", "zh")
        status = json.loads(command("core", "status").stdout)
        assert status["pid"] == pid
        assert status["healthy"] is True
        assert status["settings"]["mode"] == next_mode
        assert status["running_settings"]["mode"] == next_mode
        assert yaml.safe_load(real_core.engine.runtime_path.read_text())["mode"] == next_mode
        live_mode = Controller(real_core.engine).request("/configs")["mode"]
        assert live_mode.lower() == next_mode


@pytest.mark.integration
def test_real_group_delay_proxy_check_and_connections(real_core, command, source, http_source):
    source.write_text(
        "proxies: []\n"
        "proxy-groups:\n"
        "  - {name: AutoGroup, type: select, proxies: [DIRECT, REJECT]}\n"
        "rules:\n"
        "  - MATCH,DIRECT\n"
    )
    command("sub", "add", "work", str(source))
    command("sub", "use", "work")
    command("core", "start")

    dry = command("node", "test", "--group", "AutoGroup", "--dry-run", expected=10)
    assert json.loads(dry.stdout)["action"] == "node.test_group"

    group_test = json.loads(
        command(
            "node",
            "test",
            "--group",
            "AutoGroup",
            "--url",
            http_source["url"],
            "--sort",
            "delay",
        ).stdout
    )
    assert group_test["group"] == "AutoGroup"
    assert group_test["tested"] == 2
    assert group_test["reachable"] >= 1
    assert group_test["nodes"][0]["name"] == "DIRECT"
    assert isinstance(group_test["nodes"][0]["delay_ms"], int)

    check_ok = json.loads(command("proxy", "check", "--url", http_source["url"]).stdout)
    assert check_ok["ok"] is True
    assert check_ok["status"] == 200
    assert isinstance(check_ok["latency_ms"], int)

    conns = json.loads(command("core", "connections").stdout)
    assert isinstance(conns["active_count"], int)
    assert isinstance(conns["upload_total"], int)
    assert isinstance(conns["download_total"], int)
    assert isinstance(conns["connections"], list)


@pytest.mark.integration
@pytest.mark.asyncio
async def test_tui_group_delay_sort_and_hot_mode_cycle(real_core, source, http_source):
    source.write_text(
        "proxies: []\n"
        "proxy-groups:\n"
        "  - {name: Pick, type: select, proxies: [REJECT, DIRECT]}\n"
        "rules:\n"
        "  - MATCH,DIRECT\n"
    )
    real_core.put_sub("work", str(source), create=True)
    real_core.use("work")
    started = real_core.start()
    pid = started["pid"]

    app = MihomoApp(real_core)
    async with app.run_test(size=(100, 32)) as pilot:
        await pilot.pause(0.5)
        # Press 'm' to hot-cycle mode rule -> global without restarting core!
        await pilot.press("m")
        await pilot.pause(0.6)
        assert real_core.status()["pid"] == pid
        assert real_core.status()["settings"]["mode"] == "global"

        # Switch to Nodes tab, set local test URL, trigger batch group test and sort by delay.
        await pilot.press("2")
        await pilot.pause(0.3)
        app.query_one("#test-url").value = http_source["url"]
        await pilot.click("#test-group")
        for _ in range(30):
            await pilot.pause(0.1)
            if app.testing_group is None:
                break
        assert "DIRECT" in app.delay_results
        await pilot.click("#sort-nodes")
        await pilot.pause(0.2)
        assert app.sort_by_delay is True
        assert app.node_names[0] == "DIRECT"
