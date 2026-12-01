import copy
import http.client
import re
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

import yaml

from .download import ForcedProxyHandler, SubscriptionHTTPSHandler
from .errors import AppError, Message
from .override import apply_override, parse_override
from .tun import configuration as tun_configuration

MAX_BYTES = 8 * 1024 * 1024
USERINFO_KEYS = ("upload", "download", "total", "expire")


def parse_userinfo(header):
    """Parse standard Clash Subscription-Userinfo header into non-negative ints."""
    if not header or not isinstance(header, str):
        return None
    result = {}
    for part in header.split(";"):
        if "=" not in part:
            continue
        key, raw = part.split("=", 1)
        key = key.strip().lower()
        raw = raw.strip()
        if key in USERINFO_KEYS:
            try:
                value = int(raw)
            except ValueError:
                continue
            if value >= 0:
                result[key] = value
    return result or None


def normalize_proxy_url(proxy):
    if proxy in (None, "", "direct", "core", "auto"):
        return proxy or "direct"
    if any(character.isspace() or ord(character) < 32 or ord(character) == 127
           for character in proxy):
        raise AppError("invalid_proxy", "代理地址不能包含空格或控制字符。", 2)
    try:
        parsed = urllib.parse.urlsplit(proxy)
        if parsed.scheme not in ("http", "https") or not parsed.hostname:
            raise ValueError
        _ = parsed.port
    except ValueError as exc:
        raise AppError(
            "invalid_proxy",
            "拉取代理须为 direct、core、auto 或合法的 HTTP(S) 代理地址。",
            2,
        ) from exc
    return parsed.geturl()


def check_name(name):
    if not re.fullmatch(r"[\w][\w.-]{0,63}", name):
        raise AppError("invalid_name", "名称限 1–64 个字母、数字、中文、下划线、点或连字符。", 2)


def normalize_source(source):
    if "://" in source:
        if any(character.isspace() or ord(character) < 32 or ord(character) == 127
               for character in source):
            raise AppError("invalid_source", "订阅 URL 中的空格和控制字符必须进行百分号编码。", 2)
        try:
            url = urllib.parse.urlsplit(source)
            if (
                url.scheme not in ("http", "https")
                or not url.hostname
                or url.username
                or url.password
            ):
                raise ValueError
            _ = url.port
        except ValueError as exc:
            raise AppError(
                "invalid_source", "订阅地址必须是无内嵌用户名和密码的 HTTP(S) URL。", 2
            ) from exc
        return url.geturl()
    return str(Path(source).expanduser().resolve())


def source_label(source):
    if source.startswith(("http://", "https://")):
        url = urllib.parse.urlsplit(source)
        return f"{url.scheme}://{url.hostname}/…"
    return source


def fetch(source, *, progress=None, proxy_url=None):
    content, _ = fetch_with_meta(source, progress=progress, proxy_url=proxy_url)
    return content


def fetch_with_meta(source, *, progress=None, proxy_url=None):
    try:
        return _fetch_once(source, proxy_url=proxy_url)
    except AppError as exc:
        if exc.kind != "download_timeout" or not source.startswith(("http://", "https://")):
            raise
        if progress:
            progress("订阅连接或读取超时，正在重试一次…")
        return _fetch_once(source, proxy_url=proxy_url)


def _fetch_once(source, *, proxy_url=None):
    userinfo = None
    try:
        if source.startswith(("http://", "https://")):
            if proxy_url:
                opener = urllib.request.build_opener(
                    ForcedProxyHandler({"http": proxy_url, "https": proxy_url}),
                    urllib.request.HTTPSHandler(),
                )
            else:
                # Subscriptions are fetched directly unless an explicit proxy is selected.
                opener = urllib.request.build_opener(
                    urllib.request.ProxyHandler({}), SubscriptionHTTPSHandler()
                )
            request = urllib.request.Request(source, headers={"User-Agent": "Clash.Meta/mihomo-py"})
            with opener.open(request, timeout=20) as response:
                userinfo = parse_userinfo(response.headers.get("Subscription-Userinfo"))
                data = response.read(MAX_BYTES + 1)
        else:
            with Path(source).open("rb") as stream:
                data = stream.read(MAX_BYTES + 1)
    except urllib.error.HTTPError as exc:
        # HTTPError is also a live response object; close its socket before translating it.
        exc.close()
        raise AppError(
            "download_failed",
            Message("订阅下载失败（HTTP {status}）。", status=exc.code),
            suggestion="检查订阅地址是否过期；使用 sub set 修改地址。",
            retryable=exc.code >= 500 or exc.code == 429,
        ) from exc
    except TimeoutError as exc:
        raise AppError(
            "download_timeout", "读取订阅来源超时，尚未取得完整配置。", retryable=True
        ) from exc
    except PermissionError:
        raise
    except (OSError, urllib.error.URLError, ValueError, http.client.HTTPException) as exc:
        if isinstance(getattr(exc, "reason", None), TimeoutError):
            raise AppError(
                "download_timeout", "连接订阅来源超时，尚未取得配置。", retryable=True
            ) from exc
        raise AppError(
            "source_unavailable", "无法读取订阅来源。请检查文件或网络。", retryable=True
        ) from exc
    if not data or len(data) > MAX_BYTES:
        raise AppError("invalid_config", "订阅为空或超过 8 MiB。", 2)
    try:
        content = data.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise AppError("invalid_config", "配置必须是 UTF-8 YAML。", 2) from exc
    parse(content)
    return content, userinfo


def parse(content):
    try:
        value = yaml.safe_load(content)
    except (yaml.YAMLError, RecursionError) as exc:
        raise AppError("invalid_config", "无法解析 YAML 配置。", 2) from exc
    if not isinstance(value, dict) or not any(
        key in value for key in ("proxies", "proxy-providers", "proxy-groups", "rules")
    ):
        raise AppError("invalid_config", "需要 Clash/Mihomo YAML 配置，不支持节点 URI 列表。", 2)
    return value


def render(content, settings, secret, *, dashboard=None, overrides=()):
    config = copy.deepcopy(parse(content))
    for item in overrides:
        parsed = parse_override(item) if isinstance(item, str) else item
        config = apply_override(config, parsed)
    # Local settings own both listeners and the bundled UI. Subscriptions cannot expose them.
    for key in (
        "external-doh-server",
        "iptables",
        "ntp",
        "ss-config",
        "vmess-config",
        "tuic-server",
        "listeners",
        "tunnels",
        "external-controller-tls",
        "external-controller-unix",
        "external-controller-pipe",
        "external-ui",
        "external-ui-url",
        "external-ui-name",
    ):
        config.pop(key, None)
    config.update(
        {
            "mixed-port": settings["proxy_port"],
            "port": 0,
            "socks-port": 0,
            "redir-port": 0,
            "tproxy-port": 0,
            "allow-lan": settings["host"] != "127.0.0.1",
            "bind-address": settings["host"],
            "external-controller": f"{settings['controller_host']}:{settings['controller_port']}",
            "secret": secret,
            "mode": settings["mode"],
            "tun": tun_configuration(settings),
            "authentication": [settings["proxy_auth"]] if settings.get("proxy_auth") else [],
            # The bundled snapshot must not trigger overseas downloads after bootstrap.
            "geo-auto-update": False,
        }
    )
    if dashboard is not None:
        config["external-ui"] = dashboard
    dns = config.get("dns")
    if config["tun"]["enable"]:
        if dns is None:
            dns = config["dns"] = {}
        if not isinstance(dns, dict):
            raise AppError("invalid_config", "dns 必须是 YAML 对象。", 2)
        dns["enable"] = True
        # DNS may bypass TUN through a local stub or another VPN. Recover the
        # domain from HTTP/TLS/QUIC so domain rules still apply to that traffic.
        # Explicit subscription choices, including disabling sniffing, take priority.
        config.setdefault("sniffer", {
            "enable": True,
            "parse-pure-ip": True,
            "override-destination": True,
            "sniff": {
                "HTTP": {"ports": [80, "8080-8880"]},
                "TLS": {"ports": [443, 8443]},
                "QUIC": {"ports": [443, 8443]},
            },
        })
    if isinstance(dns, dict):
        dns.pop("listen", None)
    profile = config.setdefault("profile", {})
    if not isinstance(profile, dict):
        raise AppError("invalid_config", "profile 必须是 YAML 对象。", 2)
    profile["store-selected"] = True
    return yaml.safe_dump(config, allow_unicode=True, sort_keys=False)
