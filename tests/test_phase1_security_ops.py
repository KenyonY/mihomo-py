import base64
import http.client
import json

import pytest
from aiohttp.test_utils import TestClient, TestServer

from mihomo_py.engine import read_tail_lines, rotate_log, summarize_validation_log
from mihomo_py.manager import Manager
from mihomo_py.web_server import API, create_app


def test_log_rotation_and_chunked_tail(tmp_path):
    log = tmp_path / "core.log"
    lines = [f"line-{i:05d}\n" for i in range(2500)]
    log.write_text("".join(lines))
    assert read_tail_lines(log, 5, chunk_size=128) == lines[-5:]
    assert read_tail_lines(log, 0) == []
    rotate_log(log, max_bytes=1024)
    assert not log.exists()
    backup = tmp_path / "core.log.1"
    assert backup.exists()
    assert read_tail_lines(backup, 3, chunk_size=128) == lines[-3:]


def test_validation_log_summary_redacts_urls_and_secrets():
    raw = (
        'time="2026-01-01" level=info msg="loading config"\n'
        'time="2026-01-01" level=fatal msg="parse proxy https://sub.example/x?token=SECRET123 '
        'password: "PLAIN_PASS" secret=\\"QUOTED_SEC\\" '
        "token='SINGLE_TOK' failed: invalid type\"\n"
    )
    summary = summarize_validation_log(raw)
    assert "SECRET123" not in summary
    assert "PLAIN_PASS" not in summary
    assert "QUOTED_SEC" not in summary
    assert "SINGLE_TOK" not in summary
    assert "sub.example" not in summary
    assert "invalid type" in summary


@pytest.mark.asyncio
async def test_web_auth_rate_limiting_and_recovery(tmp_path):
    manager = Manager(tmp_path / "state")
    app = create_app(manager, max_auth_failures=3, auth_window=60.0)
    async with TestClient(TestServer(app)) as client:
        for _ in range(3):
            response = await client.get(
                API + "/subscriptions", headers={"Authorization": "Bearer wrong-key"}
            )
            assert response.status == 401
        blocked = await client.get(
            API + "/subscriptions",
            headers={"Authorization": "Bearer " + manager.engine.controller_secret()},
        )
        assert blocked.status == 429
        assert int(blocked.headers["Retry-After"]) >= 1
        assert (await blocked.json())["error"] == "rate_limited"


@pytest.mark.integration
def test_proxy_auth_real_core_redaction_and_env(real_core, command, source, http_source):
    command("sub", "add", "a", str(source))
    command("sub", "use", "a")

    dry = command("config", "set", "--proxy-auth", "-", "--dry-run", input="alice:p@ss:1\n",
                  expected=10)
    assert "p@ss:1" not in dry.stdout
    assert json.loads(dry.stdout)["target"]["proxy_auth"] == "***"

    updated = json.loads(
        command("config", "set", "--proxy-auth", "-", input="alice:p@ss:1\n").stdout
    )
    assert updated["proxy_auth"] == "***"
    assert json.loads(command("config", "show").stdout)["proxy_auth"] == "***"
    assert json.loads(command("config", "show", "--show-secrets").stdout)["proxy_auth"] == (
        "alice:p@ss:1"
    )

    started = json.loads(command("core", "start").stdout)
    assert started["healthy"] is True
    assert started["settings"]["proxy_auth"] == "***"

    port = started["settings"]["proxy_port"]
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=3)
    try:
        conn.request("GET", http_source["url"])
        assert conn.getresponse().status == 407
    finally:
        conn.close()

    token = base64.b64encode(b"alice:p@ss:1").decode()
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=3)
    try:
        conn.request("GET", http_source["url"], headers={"Proxy-Authorization": f"Basic {token}"})
        response = conn.getresponse()
        assert response.status == 200
        assert b"MATCH,DIRECT" in response.read()
    finally:
        conn.close()

    env = json.loads(command("proxy", "env").stdout)
    assert env["variables"]["HTTP_PROXY"] == f"http://alice:p%40ss%3A1@127.0.0.1:{port}"
    assert env["variables"]["ALL_PROXY"] == f"socks5h://alice:p%40ss%3A1@127.0.0.1:{port}"

    command("config", "set", "--proxy-auth", "")
    assert json.loads(command("config", "show").stdout)["proxy_auth"] == ""
    assert json.loads(command("core", "status").stdout)["healthy"] is True


@pytest.mark.integration
def test_sub_remove_cleans_orphaned_core_data(real_core, source):
    real_core.put_sub("a", str(source), create=True)
    real_core.put_sub("b", str(source), create=True)
    state = real_core.store.read()
    dir_a = real_core.engine.data_path(state["subs"]["a"]["cache_key"])
    dir_b = real_core.engine.data_path(state["subs"]["b"]["cache_key"])
    assert dir_a.exists() and dir_b.exists()
    real_core.remove("a")
    assert not dir_a.exists()
    assert dir_b.exists()
