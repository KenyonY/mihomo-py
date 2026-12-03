"""Edit the primary macOS network service through SystemConfiguration preferences."""

import hashlib
import os
from contextlib import contextmanager

from .errors import AppError


class MacProxy:
    name = "macos"
    mode_keys = {"ProxyAutoConfigEnable", "ProxyAutoDiscoveryEnable"}
    groups = (
        ("HTTPProxy", "HTTPPort", "HTTPEnable", "HTTPUser"),
        ("HTTPSProxy", "HTTPSPort", "HTTPSEnable", "HTTPSUser"),
        ("ProxyAutoConfigEnable",),
        ("ProxyAutoDiscoveryEnable",),
        ("owner",),
    )

    def __init__(self, sc, prefs, service, token):
        self.sc, self.prefs, self.service = sc, prefs, service
        self.path = f"/NetworkServices/{service}/Proxies"
        self.owner_key = f"org.mihomo-py.SystemProxy.{service}"
        self.token = token

    def owner(self):
        return self.sc.SCPreferencesGetValue(self.prefs, self.owner_key)

    def can_manage(self, restoring):
        owner = self.owner()
        if owner is None:
            return True
        if restoring:
            return owner == self.token
        raise AppError("system_proxy_busy", "请先在占用系统代理的实例中关闭开关。", 5)

    def config(self):
        return dict(self.sc.SCPreferencesPathGetValue(self.prefs, self.path) or {})

    def read(self):
        config = self.config()
        config["owner"] = self.owner()
        return {k: config.get(k) for group in self.groups for k in group}

    def target(self, host, port):
        return {
            "owner": self.token,
            "HTTPEnable": 1,
            "HTTPProxy": host,
            "HTTPPort": port,
            "HTTPUser": None,
            "HTTPSEnable": 1,
            "HTTPSProxy": host,
            "HTTPSPort": port,
            "HTTPSUser": None,
            "ProxyAutoConfigEnable": 0,
            "ProxyAutoDiscoveryEnable": 0,
        }

    snapshot = read

    def uses_endpoint(self, host, port):
        config = self.config()
        return (
            not config.get("ProxyAutoConfigEnable")
            and not config.get("ProxyAutoDiscoveryEnable")
            and all(
                config.get(f"{proto}Enable")
                and config.get(f"{proto}Proxy") == host
                and config.get(f"{proto}Port") == port
                for proto in ("HTTP", "HTTPS")
            )
        )

    def write(self, changes):
        sc, prefs = self.sc, self.prefs
        changes = dict(changes)
        changed = bool(changes)
        if "owner" in changes:
            owner = changes.pop("owner")
            if owner is None:
                ok = self.owner() is None or sc.SCPreferencesRemoveValue(prefs, self.owner_key)
            else:
                ok = sc.SCPreferencesSetValue(prefs, self.owner_key, owner)
            if not ok:
                raise AppError("system_proxy_failed", "macOS 未能保存网络服务的代理设置。")
        config = self.config()
        for key, value in changes.items():
            if value is None:
                config.pop(key, None)
            else:
                config[key] = value
        if changes and not sc.SCPreferencesPathSetValue(prefs, self.path, config):
            raise AppError("system_proxy_failed", "macOS 未能保存网络服务的代理设置。")
        if changed and not sc.SCPreferencesCommitChanges(prefs):
            raise AppError("system_proxy_failed", "macOS 未能保存网络服务的代理设置。")
        if not sc.SCPreferencesApplyChanges(prefs):
            raise AppError("system_proxy_failed", "macOS 未能应用网络服务的代理设置。")


@contextmanager
def open_proxy(service, instance, *, read_only=False):
    import SystemConfiguration as sc

    restoring = service is not None
    if service is None:
        store = sc.SCDynamicStoreCreate(None, "mihomo-py", None, None)
        for family in ("IPv4", "IPv6"):
            info = sc.SCDynamicStoreCopyValue(store, f"State:/Network/Global/{family}") or {}
            service = info.get("PrimaryService")
            if service:
                break
        if not service:
            raise AppError("system_proxy_unavailable", "macOS 未找到活动网络服务。")
    token = hashlib.sha256(os.fsencode(f"{os.getuid()}:{instance}")).hexdigest()
    if read_only:
        prefs = sc.SCPreferencesCreate(None, "mihomo-py", None)
        if prefs is None:
            raise AppError("system_proxy_unavailable", "无法读取 macOS 网络设置。")
        yield (
            MacProxy(sc, prefs, service, token) if sc.SCNetworkServiceCopy(prefs, service) else None
        )
        return

    import Security

    status, auth = Security.AuthorizationCreate(None, None, 0, None)
    if status:
        raise AppError("system_proxy_denied", "macOS 未授权修改系统代理。", 4)
    try:
        prefs = sc.SCPreferencesCreateWithAuthorization(None, "mihomo-py", None, auth)
        if not prefs or not sc.SCPreferencesLock(prefs, False):
            raise AppError("system_proxy_denied", "无法锁定 macOS 网络设置，请检查授权并重试。", 4)
        try:
            # SCPreferences are machine-wide, including across login users.
            proxy = MacProxy(sc, prefs, service, token)
            if not proxy.can_manage(restoring):
                yield None
                return
            if not sc.SCNetworkServiceCopy(prefs, service):
                services = sc.SCPreferencesGetValue(prefs, "NetworkServices")
                if restoring and services is not None and service not in services:
                    if proxy.owner() is not None:
                        proxy.write({"owner": None})
                    yield None
                    return
                raise AppError("system_proxy_unavailable", "macOS 网络服务不存在。")
            yield proxy
        finally:
            sc.SCPreferencesUnlock(prefs)
    finally:
        Security.AuthorizationFree(auth, 0)
