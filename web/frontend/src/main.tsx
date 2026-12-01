import { useEffect, useState, type FormEvent } from "react";
import { createRoot } from "react-dom/client";
import { detectLang, formatUserinfo, saveLang, t, type Lang, type Userinfo } from "./i18n";
import "./style.css";

type Subscription = {
  name: string;
  selected: boolean;
  source: string;
  updated_at: string;
  userinfo?: Userinfo;
};

type Settings = {
  host: string;
  controller_host: string;
  proxy_port: number;
  controller_port: number;
  mode: "rule" | "global" | "direct";
  no_proxy: string;
  proxy_auth: string;
};

type Snapshot = {
  subscriptions: Subscription[];
  status: {
    running: boolean;
    healthy: boolean;
    selected: string | null;
    running_subscription: string | null;
    settings: Settings;
  };
};

type EditState = {
  originalName: string;
  name: string;
  originalSource: string;
  source: string;
  proxy: "direct" | "auto" | "core";
  existing: boolean;
};

type View = "subscriptions" | "nodes" | "override" | "logs" | "settings";

const API = "/mihomo-py/api";
const KEY = "mihomo-py/secret";
const primary = "bg-emerald-400 text-slate-950 hover:bg-emerald-300";
const secondary = "border border-slate-700 hover:bg-slate-800";

function App() {
  const [lang, setLang] = useState<Lang>(detectLang);
  const copy = t(lang);

  const [secret, setSecret] = useState(localStorage.getItem(KEY) || "");
  const [password, setPassword] = useState("");
  const [snapshot, setSnapshot] = useState<Snapshot | null>(null);
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");
  const [busy, setBusy] = useState(false);
  const [edit, setEdit] = useState<EditState | null>(null);
  const [removing, setRemoving] = useState<string | null>(null);
  const [view, setView] = useState<View>("subscriptions");

  // Settings & secret state
  const [settingsForm, setSettingsForm] = useState<Settings | null>(null);
  const [proxyAuthInput, setProxyAuthInput] = useState("");
  const [newSecret, setNewSecret] = useState("");
  const [confirmation, setConfirmation] = useState("");

  // Override state
  const [overrideScope, setOverrideScope] = useState("");
  const [overrideText, setOverrideText] = useState("");

  // Logs state
  const [logLines, setLogLines] = useState<string[]>([]);

  async function request(path: string, method = "GET", body?: unknown, token = secret) {
    const response = await fetch(API + path, {
      method,
      headers: { Authorization: `Bearer ${token}`, "Content-Type": "application/json" },
      body: body === undefined ? undefined : JSON.stringify(body),
      cache: "no-store",
    });
    const value = await response.json();
    if (!response.ok) {
      if (response.status === 401) {
        localStorage.removeItem(KEY);
        setSecret("");
        setSnapshot(null);
      }
      throw new Error(value.message + (value.suggestion ? ` ${value.suggestion}` : ""));
    }
    return value;
  }

  async function refresh(token = secret) {
    const data: Snapshot = await request("/subscriptions", "GET", undefined, token);
    setSnapshot(data);
    setSettingsForm(data.status.settings);
  }

  async function loadOverride(scope = overrideScope) {
    const query = scope ? `?sub=${encodeURIComponent(scope)}` : "";
    const data = await request(`/override${query}`);
    setOverrideText(data.content || "");
  }

  async function loadLogs() {
    const data = await request("/logs?lines=250");
    setLogLines(data.lines || []);
  }

  async function operate(action: () => Promise<void>) {
    setBusy(true);
    setError("");
    setNotice("");
    try {
      await action();
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : copy.requestFailed);
    } finally {
      setBusy(false);
    }
  }

  useEffect(() => {
    if (secret) void operate(() => refresh());
  }, []);

  function toggleLang() {
    const next: Lang = lang === "zh" ? "en" : "zh";
    setLang(next);
    saveLang(next);
  }

  async function login(event: FormEvent) {
    event.preventDefault();
    await operate(async () => {
      await refresh(password);
      localStorage.setItem(KEY, password);
      setSecret(password);
      setPassword("");
    });
  }

  async function saveSub(event: FormEvent) {
    event.preventDefault();
    if (!edit) return;
    await operate(async () => {
      if (edit.existing) {
        const payload: Record<string, string> = {};
        if (edit.name.trim() !== edit.originalName) payload.rename = edit.name.trim();
        if (edit.source !== edit.originalSource) {
          payload.source = edit.source;
          payload.proxy = edit.proxy;
        }
        if (Object.keys(payload).length > 0) {
          await request(`/subscriptions/${encodeURIComponent(edit.originalName)}`, "PATCH", payload);
        }
      } else {
        await request("/subscriptions", "POST", {
          name: edit.name.trim(),
          source: edit.source,
          proxy: edit.proxy,
        });
      }
      setEdit(null);
      await refresh();
      setNotice(copy.subSaved);
    });
  }

  async function subAction(name: string, operation: "use" | "update", proxy?: string) {
    await operate(async () => {
      await request(
        `/subscriptions/${encodeURIComponent(name)}/${operation}`,
        "POST",
        proxy ? { proxy } : undefined,
      );
      await refresh();
      setNotice(operation === "use" ? copy.subUsed(name) : copy.subUpdated(name));
    });
  }

  async function switchMode(mode: "rule" | "global" | "direct") {
    await operate(async () => {
      await request("/settings", "PATCH", { mode });
      await refresh();
      setNotice(copy.modeSwitched(mode));
    });
  }

  async function saveSettings(event: FormEvent) {
    event.preventDefault();
    if (!settingsForm) return;
    await operate(async () => {
      const payload: Record<string, unknown> = {
        host: settingsForm.host.trim(),
        controller_host: settingsForm.controller_host.trim(),
        proxy_port: Number(settingsForm.proxy_port),
        controller_port: Number(settingsForm.controller_port),
        mode: settingsForm.mode,
        no_proxy: settingsForm.no_proxy,
      };
      if (proxyAuthInput === "CLEAR") {
        payload.proxy_auth = "";
      } else if (proxyAuthInput.trim()) {
        payload.proxy_auth = proxyAuthInput.trim();
      }
      await request("/settings", "PATCH", payload);
      setProxyAuthInput("");
      await refresh();
      setNotice(copy.settingsSaved);
    });
  }

  async function saveSecret(event: FormEvent) {
    event.preventDefault();
    if (newSecret !== confirmation) {
      setError(copy.secretMismatch);
      return;
    }
    await operate(async () => {
      await request("/settings/secret", "PUT", { secret: newSecret });
      localStorage.setItem(KEY, newSecret);
      setSecret(newSecret);
      setNewSecret("");
      setConfirmation("");
      await refresh(newSecret);
      setNotice(copy.secretSaved);
    });
  }

  async function saveOverride(content: string) {
    await operate(async () => {
      const query = overrideScope ? `?sub=${encodeURIComponent(overrideScope)}` : "";
      const saved = await request(`/override${query}`, "PUT", { content });
      setOverrideText(saved.content || "");
      await refresh();
      setNotice(copy.overrideSaved);
    });
  }

  function openView(next: View) {
    setError("");
    setNotice("");
    setView(next);
    if (next === "override") void operate(() => loadOverride(overrideScope));
    if (next === "logs") void operate(() => loadLogs());
  }

  if (!snapshot) {
    return (
      <main className="mx-auto flex min-h-screen max-w-md items-center px-6">
        <form
          onSubmit={login}
          className="w-full space-y-6 rounded-2xl border border-slate-800 bg-slate-900/70 p-8"
        >
          <div className="flex items-start justify-between">
            <div>
              <p className="text-sm text-emerald-400">mihomo-py</p>
              <h1 className="mt-2 text-2xl font-semibold">{copy.subtitle}</h1>
            </div>
            <button type="button" className={secondary} onClick={toggleLang}>
              {lang === "zh" ? "EN" : "中文"}
            </button>
          </div>
          <p className="text-sm leading-6 text-slate-400">{copy.loginHint}</p>
          <label>
            {copy.secretLabel}
            <input
              type="password"
              autoComplete="current-password"
              required
              value={password}
              onChange={(e) => setPassword(e.target.value)}
            />
          </label>
          {error && (
            <p role="alert" className="text-sm text-rose-300">
              {error}
            </p>
          )}
          <button className={primary + " w-full"} disabled={busy}>
            {busy ? copy.loggingIn : copy.login}
          </button>
        </form>
      </main>
    );
  }

  const status = snapshot.status;
  return (
    <div>
      <header className="flex flex-wrap items-center justify-between gap-4 border-b border-slate-800 px-5 py-4 sm:px-8">
        <div className="flex flex-wrap items-center gap-4">
          <span className="font-semibold tracking-tight">mihomo-py</span>
          <nav className="flex flex-wrap gap-2">
            <button
              className={view === "subscriptions" ? primary : secondary}
              onClick={() => openView("subscriptions")}
            >
              {copy.navSubs}
            </button>
            <button
              className={view === "nodes" ? primary : secondary}
              onClick={() => openView("nodes")}
              disabled={!status.running}
            >
              {copy.navNodes}
            </button>
            <button
              className={view === "override" ? primary : secondary}
              onClick={() => openView("override")}
            >
              {copy.navOverride}
            </button>
            <button
              className={view === "logs" ? primary : secondary}
              onClick={() => openView("logs")}
            >
              {copy.navLogs}
            </button>
            <button
              className={view === "settings" ? primary : secondary}
              onClick={() => openView("settings")}
            >
              {copy.navSettings}
            </button>
          </nav>
        </div>
        <div className="flex items-center gap-2">
          <button className={secondary} onClick={toggleLang}>
            {lang === "zh" ? "EN" : "中文"}
          </button>
          <button
            className="text-slate-400 hover:text-slate-100"
            disabled={busy}
            onClick={() => {
              localStorage.removeItem(KEY);
              localStorage.removeItem("setup/api-list");
              localStorage.removeItem("setup/active-uuid");
              setSecret("");
              setSnapshot(null);
              setView("subscriptions");
            }}
          >
            {copy.logout}
          </button>
        </div>
      </header>

      {view === "nodes" ? (
        <iframe
          title={copy.navNodes}
          src="/ui/"
          className="block h-[calc(100dvh-80px)] w-full border-0"
        />
      ) : (
        <main className="mx-auto max-w-5xl space-y-6 px-5 py-8 sm:px-8">
          {busy && (
            <p role="status" className="text-sm text-emerald-300">
              {copy.busyHint}
            </p>
          )}
          {error && (
            <p
              role="alert"
              className="rounded-lg border border-rose-900 bg-rose-950/40 p-4 text-sm text-rose-200"
            >
              {error}
            </p>
          )}
          {notice && (
            <p role="status" className="text-sm text-emerald-300">
              {notice}
            </p>
          )}

          {view === "subscriptions" && (
            <>
              <div className="flex flex-wrap items-center justify-between gap-4">
                <div>
                  <h1 className="text-2xl font-semibold">{copy.subsTitle}</h1>
                  <p className="mt-2 text-sm text-slate-400">
                    {copy.subsCount(snapshot.subscriptions.length)}
                  </p>
                </div>
                <div className="flex gap-2">
                  <button
                    className={secondary}
                    disabled={busy}
                    onClick={() => void operate(() => refresh())}
                  >
                    {copy.refresh}
                  </button>
                  <button
                    className={primary}
                    disabled={busy}
                    onClick={() => {
                      setError("");
                      setEdit({
                        originalName: "",
                        name: "",
                        originalSource: "",
                        source: "",
                        proxy: "direct",
                        existing: false,
                      });
                    }}
                  >
                    {copy.addSub}
                  </button>
                </div>
              </div>

              <section className="flex flex-wrap items-center justify-between gap-4 rounded-xl border border-slate-800 bg-slate-900/60 p-5">
                <div className="flex flex-wrap items-center gap-4 text-sm">
                  <span className={status.running ? "text-emerald-300" : "text-slate-400"}>
                    {status.running ? copy.coreRunning : copy.coreStopped}
                  </span>
                  <span className="text-slate-400">
                    {status.running_subscription
                      ? copy.activeSub(status.running_subscription)
                      : copy.selectFirst}
                  </span>
                </div>
                <div className="flex flex-wrap items-center gap-2">
                  {(["rule", "global", "direct"] as const).map((m) => (
                    <button
                      key={m}
                      className={status.settings.mode === m ? primary : secondary}
                      disabled={busy || status.settings.mode === m}
                      onClick={() => void switchMode(m)}
                    >
                      {m.toUpperCase()}
                    </button>
                  ))}
                  {status.running && (
                    <button
                      className={secondary}
                      disabled={busy}
                      onClick={() =>
                        void operate(async () => {
                          await request("/core/restart", "POST");
                          await refresh();
                        })
                      }
                    >
                      {copy.restartCore}
                    </button>
                  )}
                  <button
                    className={secondary}
                    disabled={busy || (!status.running && !status.selected)}
                    onClick={() =>
                      void operate(async () => {
                        await request(status.running ? "/core/stop" : "/core/start", "POST");
                        await refresh();
                      })
                    }
                  >
                    {status.running ? copy.stopCore : copy.startCore}
                  </button>
                </div>
              </section>

              {snapshot.subscriptions.length === 0 && (
                <section className="rounded-xl border border-dashed border-slate-700 py-16 text-center text-slate-400">
                  {copy.emptySubs}
                </section>
              )}

              <div className="space-y-3">
                {snapshot.subscriptions.map((sub) => {
                  const usage = formatUserinfo(sub.userinfo, lang);
                  return (
                    <article
                      key={sub.name}
                      className="rounded-xl border border-slate-800 bg-slate-900/60 p-5"
                      aria-label={copy.subAria(sub.name)}
                    >
                      <div className="flex flex-wrap items-center justify-between gap-4">
                        <div className="min-w-0 flex-1">
                          <div className="flex items-center gap-3">
                            <h2 className="break-all font-medium">{sub.name}</h2>
                            {sub.selected && (
                              <span className="rounded-full bg-emerald-400/10 px-2 py-1 text-xs text-emerald-300">
                                {copy.selectedBadge}
                              </span>
                            )}
                          </div>
                          <p className="mt-2 break-all text-sm text-slate-400">{sub.source}</p>
                          <p className="mt-1 text-xs text-slate-500">
                            {copy.updatedAt(new Date(sub.updated_at).toLocaleString())}
                          </p>
                          {usage && (
                            <div className="mt-2 max-w-sm space-y-1">
                              <p className="text-xs text-slate-300">{usage.text}</p>
                              {usage.pct !== null && (
                                <div className="h-1.5 w-full overflow-hidden rounded-full bg-slate-800">
                                  <div
                                    className={
                                      usage.pct >= 90
                                        ? "h-full bg-rose-400"
                                        : "h-full bg-emerald-400"
                                    }
                                    style={{ width: `${usage.pct}%` }}
                                  />
                                </div>
                              )}
                            </div>
                          )}
                        </div>
                        <div className="flex flex-wrap gap-2">
                          <button
                            className={secondary}
                            disabled={busy || sub.selected}
                            onClick={() => void subAction(sub.name, "use")}
                          >
                            {copy.use}
                          </button>
                          <button
                            className={secondary}
                            disabled={busy}
                            onClick={() => void subAction(sub.name, "update", "auto")}
                          >
                            {copy.update}
                          </button>
                          <button
                            className={secondary}
                            disabled={busy}
                            onClick={() =>
                              void operate(async () => {
                                const result = await request(
                                  `/subscriptions/${encodeURIComponent(sub.name)}/source`,
                                );
                                setEdit({
                                  originalName: sub.name,
                                  name: sub.name,
                                  originalSource: result.source,
                                  source: result.source,
                                  proxy: "direct",
                                  existing: true,
                                });
                              })
                            }
                          >
                            {copy.edit}
                          </button>
                          <button
                            className="text-rose-300 hover:bg-rose-950"
                            disabled={busy || sub.name === status.running_subscription}
                            onClick={() => setRemoving(sub.name)}
                          >
                            {copy.delete}
                          </button>
                        </div>
                      </div>
                    </article>
                  );
                })}
              </div>
              <p className="text-xs leading-5 text-slate-500">{copy.footNote}</p>
            </>
          )}

          {view === "override" && (
            <section className="space-y-4">
              <div>
                <h1 className="text-2xl font-semibold">{copy.overrideTitle}</h1>
                <p className="mt-2 text-sm text-slate-400">{copy.overrideHint}</p>
              </div>
              <label className="max-w-sm">
                {copy.overrideScope}
                <select
                  value={overrideScope}
                  disabled={busy}
                  onChange={(e) => {
                    const next = e.target.value;
                    setOverrideScope(next);
                    void operate(() => loadOverride(next));
                  }}
                >
                  <option value="">{copy.overrideGlobal}</option>
                  {snapshot.subscriptions.map((sub) => (
                    <option key={sub.name} value={sub.name}>
                      {sub.name}
                    </option>
                  ))}
                </select>
              </label>
              <textarea
                rows={14}
                spellCheck={false}
                className="font-mono text-xs"
                placeholder={"prepend-rules:\n  - DOMAIN-SUFFIX,corp.internal,DIRECT\nlog-level: warning\n"}
                value={overrideText}
                disabled={busy}
                onChange={(e) => setOverrideText(e.target.value)}
              />
              <div className="flex gap-2">
                <button
                  className={primary}
                  disabled={busy}
                  onClick={() => void saveOverride(overrideText)}
                >
                  {copy.overrideSave}
                </button>
                <button
                  className={secondary}
                  disabled={busy}
                  onClick={() => void saveOverride("")}
                >
                  {copy.overrideClear}
                </button>
              </div>
            </section>
          )}

          {view === "logs" && (
            <section className="space-y-4">
              <div className="flex items-center justify-between">
                <h1 className="text-2xl font-semibold">{copy.logsTitle}</h1>
                <button
                  className={secondary}
                  disabled={busy}
                  onClick={() => void operate(() => loadLogs())}
                >
                  {copy.refresh}
                </button>
              </div>
              <pre className="max-h-[70vh] overflow-auto rounded-xl border border-slate-800 bg-slate-900/80 p-4 font-mono text-xs leading-5 text-slate-300">
                {logLines.length ? logLines.join("\n") : copy.logsEmpty}
              </pre>
            </section>
          )}

          {view === "settings" && settingsForm && (
            <div className="grid gap-6 md:grid-cols-2">
              <form
                onSubmit={saveSettings}
                className="space-y-4 rounded-xl border border-slate-800 bg-slate-900/60 p-6"
              >
                <h2 className="text-lg font-semibold">{copy.settingsTitle}</h2>
                <label>
                  {copy.proxyHost}
                  <input
                    required
                    disabled={busy}
                    value={settingsForm.host}
                    onChange={(e) => setSettingsForm({ ...settingsForm, host: e.target.value })}
                  />
                </label>
                <label>
                  {copy.proxyPort}
                  <input
                    required
                    type="number"
                    min={1}
                    max={65535}
                    disabled={busy}
                    value={settingsForm.proxy_port}
                    onChange={(e) =>
                      setSettingsForm({ ...settingsForm, proxy_port: Number(e.target.value) })
                    }
                  />
                </label>
                <label>
                  {copy.controllerHost}
                  <input
                    required
                    disabled={busy}
                    value={settingsForm.controller_host}
                    onChange={(e) =>
                      setSettingsForm({ ...settingsForm, controller_host: e.target.value })
                    }
                  />
                </label>
                <label>
                  {copy.controllerPort}
                  <input
                    required
                    type="number"
                    min={1}
                    max={65535}
                    disabled={busy}
                    value={settingsForm.controller_port}
                    onChange={(e) =>
                      setSettingsForm({
                        ...settingsForm,
                        controller_port: Number(e.target.value),
                      })
                    }
                  />
                </label>
                <label>
                  {copy.mode}
                  <select
                    disabled={busy}
                    value={settingsForm.mode}
                    onChange={(e) =>
                      setSettingsForm({
                        ...settingsForm,
                        mode: e.target.value as Settings["mode"],
                      })
                    }
                  >
                    <option value="rule">RULE</option>
                    <option value="global">GLOBAL</option>
                    <option value="direct">DIRECT</option>
                  </select>
                </label>
                <label>
                  {copy.noProxy}
                  <input
                    disabled={busy}
                    value={settingsForm.no_proxy}
                    onChange={(e) =>
                      setSettingsForm({ ...settingsForm, no_proxy: e.target.value })
                    }
                  />
                </label>
                <label>
                  {copy.proxyAuth}
                  <input
                    type="password"
                    autoComplete="off"
                    disabled={busy}
                    placeholder={settingsForm.proxy_auth ? "***" : ""}
                    value={proxyAuthInput}
                    onChange={(e) => setProxyAuthInput(e.target.value)}
                  />
                </label>
                <button className={primary} disabled={busy}>
                  {busy ? copy.saving : copy.saveSettings}
                </button>
              </form>

              <form
                onSubmit={saveSecret}
                className="space-y-4 rounded-xl border border-slate-800 bg-slate-900/60 p-6"
              >
                <h2 className="text-lg font-semibold">{copy.secretSection}</h2>
                <p className="text-sm leading-6 text-slate-400">{copy.secretHint}</p>
                <label>
                  {copy.newSecret}
                  <input
                    required
                    type="password"
                    autoComplete="new-password"
                    minLength={8}
                    maxLength={256}
                    pattern="[!-~]+"
                    disabled={busy}
                    value={newSecret}
                    onChange={(e) => setNewSecret(e.target.value)}
                  />
                </label>
                <label>
                  {copy.confirmSecret}
                  <input
                    required
                    type="password"
                    autoComplete="new-password"
                    minLength={8}
                    maxLength={256}
                    disabled={busy}
                    value={confirmation}
                    onChange={(e) => setConfirmation(e.target.value)}
                  />
                </label>
                <button className={primary} disabled={busy}>
                  {busy ? copy.saving : copy.saveSecret}
                </button>
              </form>
            </div>
          )}
        </main>
      )}

      {(edit || removing) && (
        <div className="fixed inset-0 z-10 flex items-center justify-center overflow-y-auto bg-black/70 p-5">
          <section
            role="dialog"
            aria-modal="true"
            aria-label={
              edit ? (edit.existing ? copy.editSubTitle : copy.addSubTitle) : copy.deleteTitle
            }
            className="w-full max-w-lg space-y-5 rounded-2xl border border-slate-700 bg-slate-900 p-6"
          >
            {edit ? (
              <form onSubmit={saveSub} className="space-y-5">
                <h2 className="text-lg font-semibold">
                  {edit.existing ? copy.editSubTitle : copy.addSubTitle}
                </h2>
                <label>
                  {copy.subName}
                  <input
                    required
                    autoFocus
                    maxLength={64}
                    disabled={busy}
                    value={edit.name}
                    onChange={(e) => setEdit({ ...edit, name: e.target.value })}
                  />
                </label>
                <label>
                  {copy.subSource}
                  <input
                    required
                    type="text"
                    autoComplete="off"
                    disabled={busy}
                    value={edit.source}
                    onChange={(e) => setEdit({ ...edit, source: e.target.value })}
                    placeholder="https://example.com/subscribe"
                  />
                </label>
                <label>
                  {copy.fetchMethod}
                  <select
                    disabled={busy}
                    value={edit.proxy}
                    onChange={(e) =>
                      setEdit({ ...edit, proxy: e.target.value as EditState["proxy"] })
                    }
                  >
                    <option value="direct">{copy.fetchDirect}</option>
                    <option value="auto">{copy.fetchAuto}</option>
                    <option value="core">{copy.fetchCore}</option>
                  </select>
                </label>
                {error && (
                  <p role="alert" className="text-sm text-rose-300">
                    {error}
                  </p>
                )}
                <div className="flex justify-end gap-2">
                  <button
                    type="button"
                    className={secondary}
                    disabled={busy}
                    onClick={() => {
                      setEdit(null);
                      setError("");
                    }}
                  >
                    {copy.cancel}
                  </button>
                  <button className={primary} disabled={busy}>
                    {busy ? copy.validating : copy.save}
                  </button>
                </div>
              </form>
            ) : (
              <>
                <h2 className="text-lg font-semibold">{copy.deleteTitle}</h2>
                <p className="break-all text-sm text-slate-300">{copy.deleteConfirm(removing!)}</p>
                {error && (
                  <p role="alert" className="text-sm text-rose-300">
                    {error}
                  </p>
                )}
                <div className="flex justify-end gap-2">
                  <button
                    className={secondary}
                    disabled={busy}
                    onClick={() => {
                      setRemoving(null);
                      setError("");
                    }}
                  >
                    {copy.cancel}
                  </button>
                  <button
                    className="bg-rose-500 text-white hover:bg-rose-400"
                    disabled={busy}
                    onClick={() =>
                      void operate(async () => {
                        await request(`/subscriptions/${encodeURIComponent(removing!)}`, "DELETE");
                        setRemoving(null);
                        await refresh();
                        setNotice(copy.subDeleted);
                      })
                    }
                  >
                    {copy.confirmDelete}
                  </button>
                </div>
              </>
            )}
          </section>
        </div>
      )}
    </div>
  );
}

createRoot(document.getElementById("root")!).render(<App />);
