"""Edit the primary macOS network service through SystemConfiguration preferences."""

from contextlib import contextmanager

from .errors import AppError


class MacProxy:
    mode_keys = {"ProxyAutoConfigEnable", "ProxyAutoDiscoveryEnable"}
    groups = (
        ("HTTPProxy", "HTTPPort", "HTTPEnable", "HTTPUser"),
        ("HTTPSProxy", "HTTPSPort", "HTTPSEnable", "HTTPSUser"),
        ("ProxyAutoConfigEnable",),
        ("ProxyAutoDiscoveryEnable",),
    )

    def __init__(self, sc, prefs, service):
        self.sc, self.prefs, self.service = sc, prefs, service
        self.path = f"/NetworkServices/{service}/Proxies"

    def config(self):
        return dict(self.sc.SCPreferencesPathGetValue(self.prefs, self.path) or {})

    def read(self):
        config = self.config()
        return {k: config.get(k) for group in self.groups for k in group}

    def target(self, host, port):
        return {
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

    def write(self, changes):
        config = self.config()
        for key, value in changes.items():
            if value is None:
                config.pop(key, None)
            else:
                config[key] = value
        sc, prefs = self.sc, self.prefs
        if changes and not (
            sc.SCPreferencesPathSetValue(prefs, self.path, config)
            and sc.SCPreferencesCommitChanges(prefs)
        ):
            raise AppError("system_proxy_failed", "macOS 未能保存网络服务的代理设置。")
        if not sc.SCPreferencesApplyChanges(prefs):
            raise AppError("system_proxy_failed", "macOS 未能应用网络服务的代理设置。")


@contextmanager
def open_proxy(service):
    import Security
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
    status, auth = Security.AuthorizationCreate(None, None, 0, None)
    if status:
        raise AppError("system_proxy_denied", "macOS 未授权修改系统代理。", 4)
    try:
        prefs = sc.SCPreferencesCreateWithAuthorization(None, "mihomo-py", None, auth)
        if not prefs or not sc.SCPreferencesLock(prefs, False):
            raise AppError("system_proxy_denied", "无法锁定 macOS 网络设置，请检查授权并重试。", 4)
        try:
            if not sc.SCNetworkServiceCopy(prefs, service):
                services = sc.SCPreferencesGetValue(prefs, "NetworkServices")
                if restoring and services is not None and service not in services:
                    yield None
                    return
                raise AppError("system_proxy_unavailable", "macOS 网络服务不存在。")
            yield MacProxy(sc, prefs, service)
        finally:
            sc.SCPreferencesUnlock(prefs)
    finally:
        Security.AuthorizationFree(auth, 0)
