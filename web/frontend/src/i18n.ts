export type Lang = "zh" | "en";

const LANG_KEY = "mihomo-py/lang";

export function detectLang(): Lang {
  const saved = localStorage.getItem(LANG_KEY);
  if (saved === "zh" || saved === "en") return saved;
  return navigator.language.toLowerCase().startsWith("en") ? "en" : "zh";
}

export function saveLang(lang: Lang): void {
  localStorage.setItem(LANG_KEY, lang);
}

export type Userinfo = {
  upload?: number;
  download?: number;
  total?: number;
  expire?: number;
};

export function formatBytes(size: number): string {
  const units = ["B", "KiB", "MiB", "GiB", "TiB"];
  let value = size;
  for (const unit of units) {
    if (value < 1024 || unit === units[units.length - 1]) {
      return unit === "B" ? `${Math.round(value)} B` : `${value.toFixed(2)} ${unit}`;
    }
    value /= 1024;
  }
  return `${size} B`;
}

export function formatUserinfo(info: Userinfo | undefined, lang: Lang): { text: string; pct: number | null } | null {
  if (!info) return null;
  const used = (info.upload || 0) + (info.download || 0);
  const parts: string[] = [];
  let pct: number | null = null;
  if (info.total && info.total > 0) {
    pct = Math.min(100, Math.round((used * 100) / info.total));
    parts.push(`${formatBytes(used)} / ${formatBytes(info.total)} (${pct}%)`);
  } else if (info.upload !== undefined || info.download !== undefined) {
    parts.push(formatBytes(used));
  }
  if (info.expire && info.expire > 0) {
    const date = new Date(info.expire * 1000).toISOString().slice(0, 10);
    parts.push(lang === "zh" ? `到期 ${date}` : `Expires ${date}`);
  }
  return parts.length ? { text: parts.join(" · "), pct } : null;
}

const MESSAGES = {
  zh: {
    subtitle: "订阅与节点管理",
    loginHint: "使用管理 API 的登录密钥。登录后可管理订阅、覆写规则、本机设置与节点面板。",
    secretLabel: "登录密钥",
    login: "登录",
    loggingIn: "正在登录…",
    navSubs: "订阅管理",
    navNodes: "节点面板",
    navOverride: "覆写规则",
    navLogs: "内核日志",
    navSettings: "设置",
    logout: "退出登录",
    subsTitle: "订阅管理",
    subsCount: (n: number) => `${n} 个订阅 · 与 TUI / CLI 共用配置`,
    refresh: "刷新",
    addSub: "添加订阅",
    coreRunning: "● 内核运行中",
    coreStopped: "○ 内核已停止",
    activeSub: (name: string) => `正在使用：${name}`,
    selectFirst: "选择订阅后即可启动",
    startCore: "启动内核",
    stopCore: "停止内核",
    restartCore: "重启内核",
    busyHint: "正在处理，完成后会刷新状态…",
    emptySubs: "暂无订阅，添加一个订阅地址即可开始。",
    selectedBadge: "已选中",
    updatedAt: (ts: string) => `更新于 ${ts}`,
    use: "切换",
    update: "更新",
    subAria: (name: string) => `订阅 ${name}`,
    edit: "编辑",
    delete: "删除",
    footNote: "运行中切换或更新配置会重启内核；单独切换路由模式支持零中断热生效。",
    editSubTitle: "编辑订阅",
    addSubTitle: "添加订阅",
    subName: "订阅名称",
    subSource: "订阅地址或服务器 YAML 路径",
    fetchMethod: "拉取方式",
    fetchDirect: "直连（默认）",
    fetchAuto: "自动（直连失败走当前代理）",
    fetchCore: "经当前运行代理拉取",
    cancel: "取消",
    save: "保存",
    validating: "正在校验…",
    deleteTitle: "删除订阅",
    deleteConfirm: (name: string) => `确认删除「${name}」及其缓存原文？`,
    confirmDelete: "确认删除",
    overrideTitle: "YAML 规则与配置覆写",
    overrideHint: "覆写会在每次合成运行配置时叠加，更新上游订阅不会覆盖这里的规则。",
    overrideScope: "作用域",
    overrideGlobal: "全局覆写（全部订阅生效）",
    overrideSave: "校验并保存覆写",
    overrideClear: "清空覆写",
    overrideSaved: "覆写已校验并保存。",
    logsTitle: "内核日志",
    logsEmpty: "尚无内核日志。",
    settingsTitle: "本机设置",
    proxyHost: "代理监听地址（IPv4）",
    proxyPort: "代理端口",
    controllerHost: "管理 API / Web 监听地址",
    controllerPort: "管理端口",
    mode: "路由模式",
    noProxy: "NO_PROXY 绕过列表",
    proxyAuth: "代理认证（user:password，留空不修改，输入 CLEAR 清空）",
    saveSettings: "保存本机设置",
    settingsSaved: "本机设置已保存。",
    secretSection: "修改登录密钥",
    secretHint: "Web 与管理 API 共用此密钥（8–256 个可见 ASCII 字符，不含空格）。修改后其他浏览器需重新登录。",
    newSecret: "新登录密钥",
    confirmSecret: "确认新密钥",
    saveSecret: "保存密钥",
    saving: "正在保存…",
    secretMismatch: "两次输入的密钥不一致。",
    secretSaved: "登录密钥已修改。其他浏览器需使用新密钥重新登录。",
    subSaved: "订阅已保存并完成配置校验。",
    subUsed: (name: string) => `已选择「${name}」。`,
    subUpdated: (name: string) => `「${name}」已更新。`,
    subDeleted: "订阅已删除。",
    modeSwitched: (m: string) => `路由模式已切换为 ${m.toUpperCase()}。`,
    requestFailed: "请求失败，请重试。",
  },
  en: {
    subtitle: "Subscriptions & Proxy Manager",
    loginHint: "Sign in with the controller API secret to manage subscriptions, overrides, settings, and nodes.",
    secretLabel: "Login secret",
    login: "Sign in",
    loggingIn: "Signing in…",
    navSubs: "Subscriptions",
    navNodes: "Nodes",
    navOverride: "Overrides",
    navLogs: "Logs",
    navSettings: "Settings",
    logout: "Sign out",
    subsTitle: "Subscriptions",
    subsCount: (n: number) => `${n} subscription${n === 1 ? "" : "s"} · shared with TUI / CLI`,
    refresh: "Refresh",
    addSub: "Add subscription",
    coreRunning: "● Core running",
    coreStopped: "○ Core stopped",
    activeSub: (name: string) => `Active: ${name}`,
    selectFirst: "Select a subscription to start",
    startCore: "Start core",
    stopCore: "Stop core",
    restartCore: "Restart",
    busyHint: "Working, refreshing when done…",
    emptySubs: "No subscriptions yet. Add a subscription URL or YAML path to begin.",
    selectedBadge: "Selected",
    updatedAt: (ts: string) => `Updated ${ts}`,
    use: "Use",
    update: "Update",
    subAria: (name: string) => `Subscription ${name}`,
    edit: "Edit",
    delete: "Delete",
    footNote: "Switching or updating an active subscription restarts the core; changing routing mode applies live without dropping connections.",
    editSubTitle: "Edit subscription",
    addSubTitle: "Add subscription",
    subName: "Subscription name",
    subSource: "Subscription URL or server YAML path",
    fetchMethod: "Fetch method",
    fetchDirect: "Direct (default)",
    fetchAuto: "Auto (fallback to running proxy)",
    fetchCore: "Via running proxy",
    cancel: "Cancel",
    save: "Save",
    validating: "Validating…",
    deleteTitle: "Delete subscription",
    deleteConfirm: (name: string) => `Delete "${name}" and its cached YAML?`,
    confirmDelete: "Confirm delete",
    overrideTitle: "YAML Rule & Config Overrides",
    overrideHint: "Overrides are merged into runtime config and preserved across subscription updates.",
    overrideScope: "Scope",
    overrideGlobal: "Global override (all subscriptions)",
    overrideSave: "Validate & save override",
    overrideClear: "Clear override",
    overrideSaved: "Override validated and saved.",
    logsTitle: "Core logs",
    logsEmpty: "No core logs yet.",
    settingsTitle: "Local settings",
    proxyHost: "Proxy bind host (IPv4)",
    proxyPort: "Proxy port",
    controllerHost: "Controller / Web bind host",
    controllerPort: "Controller port",
    mode: "Routing mode",
    noProxy: "NO_PROXY bypass list",
    proxyAuth: "Proxy auth (user:password, leave blank to keep, type CLEAR to disable)",
    saveSettings: "Save settings",
    settingsSaved: "Local settings saved.",
    secretSection: "Change login secret",
    secretHint: "Shared by Web and controller API (8–256 printable ASCII chars, no spaces). Other browsers must sign in again.",
    newSecret: "New secret",
    confirmSecret: "Confirm new secret",
    saveSecret: "Save secret",
    saving: "Saving…",
    secretMismatch: "The two secrets do not match.",
    secretSaved: "Login secret updated. Other browsers must sign in again.",
    subSaved: "Subscription validated and saved.",
    subUsed: (name: string) => `Selected "${name}".`,
    subUpdated: (name: string) => `Updated "${name}".`,
    subDeleted: "Subscription deleted.",
    modeSwitched: (m: string) => `Routing mode switched to ${m.toUpperCase()}.`,
    requestFailed: "Request failed. Please retry.",
  },
} as const;

export function t(lang: Lang) {
  return MESSAGES[lang];
}
