import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
import yaml

from mihomo_py.config import fetch_with_meta, parse_userinfo, render
from mihomo_py.errors import AppError
from mihomo_py.override import apply_override, parse_override
from mihomo_py.tui import format_userinfo


def test_parse_and_format_userinfo():
    header = "upload=1048576; download=2097152; total=1073741824; expire=1798675200"
    info = parse_userinfo(header)
    assert info == {
        "upload": 1048576,
        "download": 2097152,
        "total": 1073741824,
        "expire": 1798675200,
    }
    zh = format_userinfo(info, "zh")
    en = format_userinfo(info, "en")
    assert "3.00 MiB / 1.00 GiB" in zh and "到期 2026-12-31" in zh
    assert "Expires 2026-12-31" in en
    assert parse_userinfo("invalid=abc; upload=-5") is None
    assert parse_userinfo(None) is None


def test_override_parsing_and_rule_insertion():
    override = parse_override(
        "prepend-rules:\n"
        "  - DOMAIN-SUFFIX,corp.internal,DIRECT\n"
        "append-rules:\n"
        "  - IP-CIDR,10.0.0.0/8,DIRECT,no-resolve\n"
        "dns:\n"
        "  fake-ip-filter:\n"
        "    - '*.corp.internal'\n"
        "log-level: warning\n"
    )
    base = {
        "proxies": [],
        "dns": {"enable": True, "nameserver": ["1.1.1.1"]},
        "rules": ["DOMAIN,example.com,DIRECT", "MATCH,DIRECT"],
    }
    merged = apply_override(base, override)
    assert merged["rules"] == [
        "DOMAIN-SUFFIX,corp.internal,DIRECT",
        "DOMAIN,example.com,DIRECT",
        "IP-CIDR,10.0.0.0/8,DIRECT,no-resolve",
        "MATCH,DIRECT",
    ]
    assert merged["dns"]["nameserver"] == ["1.1.1.1"]
    assert merged["dns"]["fake-ip-filter"] == ["*.corp.internal"]
    assert merged["log-level"] == "warning"

    # Security boundary: forbidden keys rejected.
    for forbidden in ("mixed-port: 1111\n", "secret: hacked\n", "tun: {enable: true}\n",
                      "dns:\n  listen: 0.0.0.0:53\n"):
        with pytest.raises(AppError) as exc:
            parse_override(forbidden)
        assert exc.value.kind == "invalid_override"

    # Even if render receives an override dict directly, local runtime locks win.
    compiled = yaml.safe_load(
        render(
            "proxies: []\nrules: ['MATCH,DIRECT']\n",
            {
                "host": "127.0.0.1",
                "controller_host": "127.0.0.1",
                "proxy_port": 7897,
                "controller_port": 9090,
                "mode": "rule",
                "proxy_auth": "",
            },
            "real-secret",
            overrides=(override,),
        )
    )
    assert compiled["mixed-port"] == 7897
    assert compiled["secret"] == "real-secret"
    assert compiled["rules"][0] == "DOMAIN-SUFFIX,corp.internal,DIRECT"


@pytest.fixture
def userinfo_http_source():
    state = {
        "content": b"proxies: []\nrules:\n  - MATCH,DIRECT\n",
        "header": "upload=1024; download=2048; total=1048576; expire=1798675200",
        "requests": [],
    }

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            state["requests"].append((self.path, dict(self.headers)))
            self.send_response(200)
            if state["header"]:
                self.send_header("Subscription-Userinfo", state["header"])
            self.end_headers()
            self.wfile.write(state["content"])

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    state["url"] = f"http://127.0.0.1:{server.server_port}/sub?token=SECRET"
    yield state
    server.shutdown()
    server.server_close()
    thread.join()


@pytest.mark.integration
def test_real_proxy_fetch_userinfo_and_auto_fallback(
    real_core, command, source, userinfo_http_source, monkeypatch
):
    command("sub", "add", "base", str(source))
    command("sub", "use", "base")
    started = json.loads(command("core", "start").stdout)
    assert started["healthy"] is True

    # Fetch via running core proxy + capture Subscription-Userinfo.
    added = json.loads(
        command("sub", "add", "remote", userinfo_http_source["url"], "--proxy", "core").stdout
    )
    assert added["userinfo"]["total"] == 1048576
    detail = json.loads(command("sub", "show", "remote").stdout)
    assert detail["userinfo"]["download"] == 2048

    # Direct fail + auto fallback to running core proxy.
    calls = []
    real_fetch = fetch_with_meta

    def fail_direct_only(src, *, progress=None, proxy_url=None):
        calls.append(proxy_url)
        if proxy_url is None:
            raise AppError("source_unavailable", "Simulated direct block", retryable=True)
        return real_fetch(src, progress=progress, proxy_url=proxy_url)

    monkeypatch.setattr("mihomo_py.manager.fetch_with_meta", fail_direct_only)
    updated = real_core.put_sub("remote", proxy="auto")
    assert calls[0] is None and calls[1] and calls[1].startswith("http://127.0.0.1:")
    assert updated["userinfo"]["total"] == 1048576


@pytest.mark.integration
def test_real_override_persists_across_sub_update_and_rolls_back_on_error(
    real_core, command, source
):
    command("sub", "add", "work", str(source))
    command("sub", "use", "work")
    command("core", "start")

    override_yaml = (
        "prepend-rules:\n"
        "  - DOMAIN-SUFFIX,internal.test,DIRECT\n"
        "log-level: warning\n"
    )
    dry = command("override", "set", "-", "--dry-run", input=override_yaml, expected=10)
    assert json.loads(dry.stdout)["executed"] is False

    applied = json.loads(command("override", "set", "-", input=override_yaml).stdout)
    assert applied["configured"] is True
    runtime = yaml.safe_load(real_core.engine.runtime_path.read_text())
    assert runtime["rules"][0] == "DOMAIN-SUFFIX,internal.test,DIRECT"
    assert runtime["log-level"] == "warning"

    # Updating upstream subscription must preserve global override.
    source.write_text("proxies: []\nrules:\n  - DOMAIN,upstream.test,DIRECT\n  - MATCH,DIRECT\n")
    command("sub", "update", "work")
    runtime = yaml.safe_load(real_core.engine.runtime_path.read_text())
    assert runtime["rules"] == [
        "DOMAIN-SUFFIX,internal.test,DIRECT",
        "DOMAIN,upstream.test,DIRECT",
        "MATCH,DIRECT",
    ]

    # Per-subscription override adds on top of global override.
    sub_override = "append-rules:\n  - DOMAIN,sub-only.test,DIRECT\n"
    command("override", "set", "-", "--sub", "work", input=sub_override)
    runtime = yaml.safe_load(real_core.engine.runtime_path.read_text())
    assert runtime["rules"] == [
        "DOMAIN-SUFFIX,internal.test,DIRECT",
        "DOMAIN,upstream.test,DIRECT",
        "DOMAIN,sub-only.test,DIRECT",
        "MATCH,DIRECT",
    ]

    # Invalid override rejected by real mihomo -t; existing override and running core preserved.
    bad_override = "proxies:\n  - {name: broken, type: not-a-real-type}\n"
    command("override", "set", "-", input=bad_override, expected=2)
    assert json.loads(command("override", "show").stdout)["content"].strip() == (
        override_yaml.strip()
    )
    assert real_core.status()["healthy"] is True

    # Clear overrides restores plain subscription rules.
    command("override", "clear", "--sub", "work", "--yes")
    command("override", "clear", "--yes")
    runtime = yaml.safe_load(real_core.engine.runtime_path.read_text())
    assert runtime["rules"] == ["DOMAIN,upstream.test,DIRECT", "MATCH,DIRECT"]

    # Non-UTF-8 override file returns structured error without Python traceback.
    bad_file = source.with_name("binary.yaml")
    bad_file.write_bytes(b"\xff\xfe\x00invalid")
    bad_result = command("override", "set", str(bad_file), expected=2)
    assert json.loads(bad_result.stderr)["error"] == "invalid_override"
    assert "Traceback" not in bad_result.stderr


@pytest.mark.integration
def test_forced_proxy_ignores_ambient_no_proxy(
    real_core, source, userinfo_http_source, monkeypatch
):
    from mihomo_py import proxy as shell_proxy

    real_core.put_sub("base", str(source), create=True)
    real_core.use("base")
    real_core.start()
    monkeypatch.setenv("NO_PROXY", "*")
    monkeypatch.setenv("no_proxy", "127.0.0.1,localhost")

    # Even with NO_PROXY=*, explicit proxy fetch and proxy.check still route cleanly.
    result = real_core.put_sub("via_proxy", userinfo_http_source["url"], create=True, proxy="core")
    assert result["userinfo"]["total"] == 1048576
    checked = shell_proxy.check(real_core, url=userinfo_http_source["url"])
    assert checked["ok"] is True and checked["status"] == 200
