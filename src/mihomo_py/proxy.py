"""Shell proxy output and argv-only command execution."""

import os
import shlex
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

from .config import normalize_source
from .download import ForcedProxyHandler
from .errors import AppError
from .store import proxy_address

DEFAULT_NO_PROXY = "localhost,127.0.0.1,::1"
PROXY_KEYS = ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY")


def proxy_url(settings, scheme="http"):
    host, port = proxy_address(settings), settings["proxy_port"]
    auth = settings.get("proxy_auth", "")
    if auth and ":" in auth:
        user, password = auth.split(":", 1)
        credentials = (
            f"{urllib.parse.quote(user, safe='')}:{urllib.parse.quote(password, safe='')}@"
        )
    else:
        credentials = ""
    return f"{scheme}://{credentials}{host}:{port}"


def environment(manager, no_proxy=None):
    running = manager.engine.running()
    saved = manager.store.read()["settings"]
    settings = running["settings"] if running else saved
    host, port = proxy_address(settings), settings["proxy_port"]
    http_url = proxy_url(settings, "http")
    socks_url = proxy_url(settings, "socks5h")
    variables = dict(
        zip(
            PROXY_KEYS,
            (
                http_url,
                http_url,
                socks_url,
                saved.get("no_proxy", DEFAULT_NO_PROXY) if no_proxy is None else no_proxy,
            ),
        )
    )
    variables.update({key.lower(): value for key, value in list(variables.items())})
    return {"running": bool(running), "host": host, "port": port, "variables": variables}


def shell_statements(variables, shell, unset=False):
    lines = []
    if shell in ("powershell", "cmd"):
        seen = set()
        deduped = {}
        for key, value in variables.items():
            upper = key.upper()
            if upper not in seen:
                seen.add(upper)
                deduped[key] = value
        variables = deduped
    for key, value in variables.items():
        if shell == "powershell":
            if unset:
                lines.append(f"Remove-Item Env:{key} -ErrorAction SilentlyContinue")
            else:
                quoted = value.replace("'", "''")
                lines.append(f"$env:{key} = '{quoted}'")
        elif shell == "cmd":
            if unset:
                lines.append(f'set "{key}="')
            else:
                lines.append(f'set "{key}={value}"')
        elif unset:
            lines.append(f"set -e {key};" if shell == "fish" else f"unset {key};")
        elif shell == "fish":
            # Fish single quotes only interpret escaped backslashes and apostrophes.
            quoted = "'" + value.replace("\\", "\\\\").replace("'", "\\'") + "'"
            lines.append(f"set -gx {key} {quoted};")
        else:
            lines.append(f"export {key}={shlex.quote(value)};")
    return "\n".join(lines)


def run(manager, command, no_proxy=None):
    record = manager.engine.running()
    if not record or not manager.engine.healthy(record):
        raise AppError("core_stopped", "内核未运行或不健康。", 3, "先运行 core start。")
    values = environment(manager, no_proxy)["variables"]
    environ = {k: v for k, v in os.environ.items() if k.upper() not in PROXY_KEYS}
    if sys.platform == "win32":
        seen = set()
        for key, value in values.items():
            upper = key.upper()
            if upper not in seen:
                seen.add(upper)
                environ[key] = value
    else:
        environ.update(values)
    try:
        child = subprocess.Popen(command, env=environ)
    except FileNotFoundError as exc:
        raise AppError(
            "command_not_found", "找不到要执行的命令。", 127, "检查命令及 PATH。"
        ) from exc
    except PermissionError as exc:
        raise AppError("command_not_executable", "命令不可执行。", 126, "检查执行权限。") from exc
    try:
        code = child.wait()
    except KeyboardInterrupt:
        # The foreground process group also receives Ctrl-C; always reap the child.
        try:
            child.wait(timeout=3)
        except subprocess.TimeoutExpired:
            child.terminate()
            try:
                child.wait(timeout=3)
            except subprocess.TimeoutExpired:
                child.kill()
                child.wait()
        return 130
    return code if code >= 0 else 128 - code


def check(manager, url="https://www.gstatic.com/generate_204", timeout=5.0):
    url = normalize_source(url)
    if not url.startswith(("http://", "https://")):
        raise AppError("invalid_url", "探测地址必须是 HTTP(S) URL。", 2)
    record = manager.engine.running()
    if not record or not manager.engine.healthy(record):
        raise AppError("core_stopped", "内核未运行或不健康。", 3, "先运行 core start。")
    settings = record["settings"]
    host, port = proxy_address(settings), settings["proxy_port"]
    target_proxy = proxy_url(settings, "http")
    opener = urllib.request.build_opener(
        ForcedProxyHandler({"http": target_proxy, "https": target_proxy}),
        urllib.request.HTTPSHandler(),
    )
    request = urllib.request.Request(url, headers={"User-Agent": "mihomo-py/check"})
    started = time.monotonic()
    try:
        with opener.open(request, timeout=timeout) as response:
            status = response.status
            elapsed = round((time.monotonic() - started) * 1000)
            return {
                "ok": 200 <= status < 400,
                "url": url,
                "proxy": f"{host}:{port}",
                "status": status,
                "latency_ms": elapsed,
            }
    except urllib.error.HTTPError as exc:
        status = exc.code
        exc.close()
        elapsed = round((time.monotonic() - started) * 1000)
        return {
            "ok": False,
            "url": url,
            "proxy": f"{host}:{port}",
            "status": status,
            "latency_ms": elapsed,
            "error": f"HTTP {status}",
        }
    except (OSError, urllib.error.URLError, TimeoutError) as exc:
        elapsed = round((time.monotonic() - started) * 1000)
        return {
            "ok": False,
            "url": url,
            "proxy": f"{host}:{port}",
            "status": None,
            "latency_ms": elapsed,
            "error": type(exc).__name__,
        }
