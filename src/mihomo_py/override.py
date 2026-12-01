"""Safe YAML override layer applied before local runtime security locks."""

import copy
import hashlib
from pathlib import Path

import yaml

from .errors import AppError, Message

MAX_OVERRIDE_BYTES = 2 * 1024 * 1024

# Keys strictly owned by local settings or blocked from subscriptions/overrides.
FORBIDDEN_OVERRIDE_KEYS = frozenset(
    {
        "mixed-port",
        "port",
        "socks-port",
        "redir-port",
        "tproxy-port",
        "allow-lan",
        "bind-address",
        "external-controller",
        "external-controller-tls",
        "external-controller-unix",
        "external-controller-pipe",
        "external-ui",
        "external-ui-url",
        "external-ui-name",
        "external-doh-server",
        "secret",
        "mode",
        "tun",
        "authentication",
        "iptables",
        "ntp",
        "ss-config",
        "vmess-config",
        "tuic-server",
        "listeners",
        "tunnels",
        "geo-auto-update",
    }
)


def parse_override(content: str) -> dict:
    if not isinstance(content, str):
        raise AppError("invalid_override", "覆写配置必须是 UTF-8 YAML 文本。", 2)
    if len(content.encode("utf-8")) > MAX_OVERRIDE_BYTES:
        raise AppError("invalid_override", "覆写配置超过 2 MiB 上限。", 2)
    if not content.strip():
        return {}
    try:
        value = yaml.safe_load(content)
    except (yaml.YAMLError, RecursionError) as exc:
        raise AppError("invalid_override", "无法解析覆写 YAML 配置。", 2) from exc
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise AppError("invalid_override", "覆写配置顶层必须是 YAML 映射对象。", 2)
    for key in value:
        if not isinstance(key, str):
            raise AppError("invalid_override", "覆写配置键名必须是字符串。", 2)
        if key in FORBIDDEN_OVERRIDE_KEYS:
            raise AppError(
                "invalid_override",
                Message("覆写配置不允许修改受控字段：{key}。", key=key),
                2,
                "请使用 config set 或 tun 命令修改本机设置。",
            )
    for list_key in ("prepend-rules", "append-rules"):
        if list_key in value:
            items = value[list_key]
            if not isinstance(items, list) or not all(isinstance(item, str) for item in items):
                raise AppError(
                    "invalid_override",
                    Message("{key} 必须是字符串列表。", key=list_key),
                    2,
                )
    if "dns" in value:
        dns = value["dns"]
        if not isinstance(dns, dict):
            raise AppError("invalid_override", "覆写配置中的 dns 必须是 YAML 对象。", 2)
        if "listen" in dns:
            raise AppError("invalid_override", "覆写配置不允许设置 dns.listen。", 2)
    if "hosts" in value and not isinstance(value["hosts"], dict):
        raise AppError("invalid_override", "覆写配置中的 hosts 必须是 YAML 对象。", 2)
    return value


def _deep_merge(base: dict, patch: dict) -> dict:
    result = copy.deepcopy(base)
    for key, value in patch.items():
        if isinstance(value, dict) and isinstance(result.get(key), dict):
            result[key] = _deep_merge(result[key], value)
        else:
            result[key] = copy.deepcopy(value)
    return result


def _is_catch_all(rule: object) -> bool:
    if not isinstance(rule, str):
        return False
    head = rule.split(",", 1)[0].strip().upper()
    return head in ("MATCH", "FINAL")


def apply_override(config: dict, override: dict) -> dict:
    if not override:
        return config
    result = copy.deepcopy(config)
    prepend_rules = override.get("prepend-rules")
    append_rules = override.get("append-rules")

    for key, value in override.items():
        if key in ("prepend-rules", "append-rules"):
            continue
        if key in ("dns", "hosts") and isinstance(value, dict):
            existing = result.get(key)
            if isinstance(existing, dict):
                result[key] = _deep_merge(existing, value)
            else:
                result[key] = copy.deepcopy(value)
        else:
            result[key] = copy.deepcopy(value)

    if prepend_rules or append_rules:
        existing_rules = result.get("rules")
        rules = list(existing_rules) if isinstance(existing_rules, list) else []
        if prepend_rules:
            rules = list(prepend_rules) + rules
        if append_rules:
            match_index = next(
                (idx for idx, item in enumerate(rules) if _is_catch_all(item)),
                len(rules),
            )
            rules = rules[:match_index] + list(append_rules) + rules[match_index:]
        result["rules"] = rules
    return result


def global_override_path(root: Path) -> Path:
    return root / "override.yaml"


def subscription_override_path(root: Path, cache_key: str) -> Path:
    digest = hashlib.sha256(cache_key.encode("utf-8")).hexdigest()[:16]
    return root / "overrides" / f"{digest}.yaml"


def read_override_text(path: Path) -> str:
    if not path.exists():
        return ""
    try:
        return path.read_text(encoding="utf-8")
    except UnicodeDecodeError as exc:
        raise AppError("invalid_override", "覆写文件不是有效的 UTF-8 文本。", 2) from exc


def effective_override_texts(root: Path, cache_key: str | None = None) -> tuple[str, ...]:
    texts = []
    global_text = read_override_text(global_override_path(root))
    if global_text.strip():
        texts.append(global_text)
    if cache_key:
        sub_text = read_override_text(subscription_override_path(root, cache_key))
        if sub_text.strip():
            texts.append(sub_text)
    return tuple(texts)
