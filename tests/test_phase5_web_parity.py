import json
import socket

import pytest
import yaml
from aiohttp.test_utils import TestClient, TestServer

from mihomo_py.web_server import API, create_app


def _free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def test_cli_web_start_status_stop_and_dry_run(command):
    dry_start = command("web", "start", "--host", "127.0.0.1", "--port", "19191", "--dry-run",
                        expected=10)
    assert json.loads(dry_start.stdout)["action"] == "web.start"
    dry_stop = command("web", "stop", "--dry-run", expected=10)
    assert json.loads(dry_stop.stdout)["action"] == "web.stop"

    before = json.loads(command("web", "status").stdout)
    assert before["running"] is False

    port = _free_port()
    try:
        started = json.loads(
            command("web", "start", "--host", "127.0.0.1", "--port", str(port)).stdout
        )
        assert started["port"] == port
        live = json.loads(command("web", "status").stdout)
        assert live["running"] is True
        assert live["port"] == port
        assert "secret" not in live
    finally:
        stopped = json.loads(command("web", "stop").stdout)
        assert stopped["stopped"] is True

    after = json.loads(command("web", "status").stdout)
    assert after["running"] is False


@pytest.mark.integration
@pytest.mark.asyncio
async def test_web_api_rename_settings_logs_override_and_restart(real_core, source, http_source):
    async with TestClient(TestServer(create_app(real_core))) as client:
        headers = {"Authorization": "Bearer " + real_core.engine.controller_secret()}

        async def req(method, path, payload=None, expected=200):
            resp = await client.request(method, API + path, json=payload, headers=headers)
            data = await resp.json()
            assert resp.status == expected, data
            return data

        await req("POST", "/subscriptions", {"name": "work", "source": str(source)})
        await req("POST", "/subscriptions/work/use")
        await req("POST", "/core/start")
        pid = real_core.status()["pid"]

        # Rename subscription via PATCH
        renamed = await req("PATCH", "/subscriptions/work", {"rename": "office"})
        assert renamed["name"] == "office"
        assert real_core.status()["running_subscription"] == "office"

        # Hot mode switch via PATCH /settings preserves PID
        pid_after_rename = real_core.status()["pid"]
        updated_settings = await req("PATCH", "/settings", {"mode": "global"})
        assert updated_settings["mode"] == "global"
        assert real_core.status()["pid"] == pid_after_rename

        # Set proxy_auth via PATCH /settings and confirm redaction
        with_auth = await req("PATCH", "/settings", {"proxy_auth": "user:pass1234"})
        assert with_auth["proxy_auth"] == "***"
        fetched_settings = await req("GET", "/settings")
        assert fetched_settings["settings"]["proxy_auth"] == "***"
        await req("PATCH", "/settings", {"proxy_auth": ""})

        # Restart core via POST /core/restart
        before_restart = real_core.status()["pid"]
        restarted = await req("POST", "/core/restart")
        assert restarted["healthy"] is True
        assert restarted["pid"] != before_restart
        assert pid != restarted["pid"]

        # Read kernel logs via GET /logs
        logs = await req("GET", "/logs?lines=20")
        assert isinstance(logs["lines"], list) and len(logs["lines"]) > 0

        # Global override via PUT /override and GET /override
        override_yaml = "prepend-rules:\n  - DOMAIN-SUFFIX,web-override.test,DIRECT\n"
        saved = await req("PUT", "/override", {"content": override_yaml})
        assert saved["configured"] is True
        runtime = yaml.safe_load(real_core.engine.runtime_path.read_text())
        assert runtime["rules"][0] == "DOMAIN-SUFFIX,web-override.test,DIRECT"
        loaded = await req("GET", "/override")
        assert loaded["content"].strip() == override_yaml.strip()

        # Update subscription via running core proxy
        await req(
            "POST",
            "/subscriptions",
            {"name": "remote", "source": http_source["url"], "proxy": "core"},
        )
        await req("POST", "/subscriptions/remote/update", {"proxy": "auto"})
