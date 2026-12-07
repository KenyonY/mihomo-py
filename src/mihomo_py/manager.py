import copy
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

import yaml

from . import proxy as shell_proxy
from . import tun
from .bundle import dashboard_root
from .config import (
    check_name,
    fetch_with_meta,
    normalize_proxy_url,
    normalize_source,
    parse,
    source_label,
)
from .controller import Controller
from .engine import (
    Engine,
    fingerprint,
    process_identity,
    reap_process,
    rotate_live_log,
    rotate_log,
)
from .errors import AppError, Message
from .geodata import snapshot_geodata
from .override import (
    effective_override_texts,
    global_override_path,
    parse_override,
    read_override_text,
    subscription_override_path,
)
from .process import stop_process
from .store import (
    LANGUAGE_OPTIONS,
    Store,
    atomic_write,
    controller_address,
    file_lock,
    redact_settings,
    valid_host,
    valid_proxy_auth,
    valid_settings,
)
from .system_proxy import SystemProxy


class Manager:
    def __init__(self, directory, binary=None, timeout=20):
        self.store = Store(directory)
        self.engine = Engine(self.store.root, binary, timeout)
        self.system_proxy = SystemProxy(self.store.root)

    def subscription(self, state, name=None):
        if name is None:
            name = state["selected"]
        if not name or name not in state["subs"]:
            raise AppError(
                "not_found",
                "未找到订阅或尚未选择订阅。",
                3,
                "用 sub list 查看，再用 sub use 选择。",
            )
        return name, state["subs"][name]

    def list_subs(self, *, full_source=False):
        state = self.store.read()
        return [self.describe(state, name, full_source=full_source) for name in state["subs"]]

    def describe(self, state, name, *, full_source=False):
        sub = state["subs"][name]
        result = {
            "name": name,
            "selected": name == state["selected"],
            "source": sub["source"] if full_source else source_label(sub["source"]),
            "updated_at": sub["updated_at"],
        }
        if sub.get("userinfo"):
            result["userinfo"] = sub["userinfo"]
        return result

    def _overrides_for(self, cache_key):
        return effective_override_texts(self.store.root, cache_key)

    def _override_path(self, state, name=None):
        if name is None:
            return global_override_path(self.store.root), None
        resolved_name, sub = self.subscription(state, name)
        return subscription_override_path(self.store.root, sub["cache_key"]), resolved_name

    def get_override(self, name=None):
        state = self.store.read()
        path, resolved = self._override_path(state, name)
        content = read_override_text(path)
        return {
            "scope": "global" if resolved is None else "subscription",
            "name": resolved,
            "configured": bool(content.strip()),
            "content": content,
        }

    def set_override(self, content, *, name=None):
        parse_override(content)
        state = self.store.read()
        path, resolved = self._override_path(state, name)
        previous_text = read_override_text(path)
        previous_exists = path.exists()
        running = self.engine.running()

        def proposed_overrides(cache_key):
            global_path = global_override_path(self.store.root)
            global_text = content if resolved is None else read_override_text(global_path)
            sub_path = subscription_override_path(self.store.root, cache_key)
            is_target_sub = resolved is not None and sub_path == path
            sub_text = content if is_target_sub else read_override_text(sub_path)
            return tuple(text for text in (global_text, sub_text) if text.strip())

        if resolved is not None:
            target_sub = state["subs"][resolved]
            self.engine.validate(
                target_sub["content"],
                state["settings"],
                target_sub["cache_key"],
                overrides=proposed_overrides(target_sub["cache_key"]),
            )
        elif state["selected"]:
            selected_sub = state["subs"][state["selected"]]
            self.engine.validate(
                selected_sub["content"],
                state["settings"],
                selected_sub["cache_key"],
                overrides=proposed_overrides(selected_sub["cache_key"]),
            )

        affected_running = bool(
            running
            and running["subscription"] in state["subs"]
            and (resolved is None or running["subscription"] == resolved)
        )
        previous_runtime = (
            self.engine.runtime_path.read_text(encoding="utf-8") if affected_running else None
        )
        replaced = False
        try:
            if affected_running:
                run_name = running["subscription"]
                run_sub = state["subs"][run_name]
                overrides = proposed_overrides(run_sub["cache_key"])
                digest = fingerprint(run_sub["content"], running["settings"], overrides)
                if running["fingerprint"] != digest:
                    self.engine.replace(
                        run_sub["content"],
                        running["settings"],
                        run_name,
                        cache_key=run_sub["cache_key"],
                        overrides=overrides,
                    )
                    replaced = True
            if content.strip():
                atomic_write(path, content if content.endswith("\n") else content + "\n")
            else:
                path.unlink(missing_ok=True)
        except BaseException:
            if previous_exists:
                atomic_write(path, previous_text)
            else:
                path.unlink(missing_ok=True)
            if replaced and previous_runtime is not None:
                self.engine.restore_runtime(
                    previous_runtime,
                    running["subscription"],
                    running["settings"],
                    running["fingerprint"],
                    running["secret"],
                    data_directory=running["data_dir"],
                )
            raise
        return self.get_override(resolved)

    def clear_override(self, *, name=None):
        return self.set_override("", name=name)

    def show_sub(self, name=None, *, include_cache_key=False):
        state = self.store.read()
        name, sub = self.subscription(state, name)
        running = self.engine.running()
        return {
            **self.describe(state, name, full_source=True),
            "running": bool(running and running["subscription"] == name),
            **({"cache_key": sub["cache_key"]} if include_cache_key else {}),
        }

    def status(self):
        state = self.store.read()
        running = self.engine.running()
        return {
            "running": bool(running),
            "pid": running["pid"] if running else None,
            "selected": state["selected"],
            "running_subscription": running["subscription"] if running else None,
            "settings": redact_settings(state["settings"]),
            "running_settings": redact_settings(running["settings"]) if running else None,
            "healthy": self.engine.healthy(running) if running else False,
            "data_dir": str(self.store.root),
            "tun": self.tun_status(state, running),
        }

    def tun_status(self, state=None, running=None):
        state = state or self.store.read()
        running = running or self.engine.running()
        value = state["settings"]["tun"]
        actual = running["settings"]["tun"] if running else None
        observed = {"active": False, "ipv4": False, "ipv6": False}
        error = None
        try:
            observed = tun.observation(running)
            if observed["active"] and not self.engine.healthy(running):
                observed["active"] = False
        except AppError as exc:
            error = exc.as_dict()
        perms = tun.permission()
        return {
            "configured": value["enabled"], **observed,
            "device": value["device"], "stack": value["stack"],
            "running_device": actual["device"] if actual and actual["enabled"] else None,
            "running_stack": actual["stack"] if actual and actual["enabled"] else None,
            "auto_route": True, "auto_redirect": False, "dns_hijack": tun.DNS_HIJACK,
            "exclude_address": value["exclude_address"],
            "permission": perms, "capability": perms["cap_net_admin"],
            "running_subscription": running["subscription"] if running else None,
            "restart_required": value != actual if running else value["enabled"],
            "inspection_error": error,
            "coverage": "Only traffic routed into TUN; loopback DNS stubs and excluded "
                        "networks are not directly intercepted. IPv6 requires IPv6 routes.",
        }

    def tun_options(self, enabled, device=None, stack=None, exclude_address=None):
        value = copy.deepcopy(self.store.read()["settings"]["tun"])
        value["enabled"] = enabled
        for key, item in (("device", device), ("stack", stack),
                          ("exclude_address", exclude_address)):
            if item is not None:
                value[key] = item
        return tun.normalized(value)

    def configure_tun(self, enabled, **options):
        self.configure({"tun": self.tun_options(enabled, **options)})
        return self.tun_status()

    def tun_doctor(self, **options):
        state = self.store.read()
        value = self.tun_options(True, **options)
        checks = []
        for name, operation in (
            ("environment", lambda: tun.preflight(value, self.engine.running())),
            ("configuration", lambda: self._check_tun_configuration(state, value)),
        ):
            try:
                operation()
                checks.append({"check": name, "ok": True})
            except AppError as exc:
                checks.append({"check": name, "ok": False, **exc.as_dict()})
        return {"ok": all(c["ok"] for c in checks), "checks": checks,
                "status": self.tun_status(state), "proposed": value}

    def _check_tun_configuration(self, state, value):
        name, sub = self.subscription(state)
        settings = copy.deepcopy(state["settings"])
        settings["tun"] = value
        # Diagnostics validate with the real binary without changing instance files.
        with tempfile.TemporaryDirectory(prefix="mihomo-tun-check-") as directory:
            engine = Engine(Path(directory), self.engine.binary, self.engine.timeout)
            try:
                config = parse(sub["content"])
                snapshot_geodata(
                    self.engine.data_path(sub["cache_key"], config),
                    engine.data_path(sub["cache_key"], config),
                )
                snapshot_geodata(self.store.root / "geodata", engine.root / "geodata")
                overrides = self._overrides_for(sub["cache_key"])
                engine.validate(
                    sub["content"],
                    settings,
                    sub["cache_key"],
                    **({"overrides": overrides} if overrides else {}),
                )
            except AppError as exc:
                raise AppError(exc.kind, exc.message, exc.code,
                               "检查订阅 DNS、协议栈及本地 provider 路径；"
                               "诊断在临时目录校验，本地资源须可用。", exc.retryable) from exc

    def web_gateway(self):
        path = self.store.root / "web-service.json"
        try:
            record = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return None
        identity = process_identity(record["pid"], record["identity"])
        if identity and identity == record["identity"]:
            return record
        return None

    @contextmanager
    def web_control(self):
        # The child needs the state lock to register; use a separate lock for
        # parent lifecycle operations and release it before returning to the UI.
        yield from file_lock(
            self.store.root / ".web-control.lock",
            "Web 服务正在开启或关闭，请稍后重试。",
        )

    def start_web(self, *, host=None, port=9091):
        with self.web_control():
            return self._start_web(host=host, port=port)

    def _start_web(self, *, host=None, port=9091):
        """Start the subscription gateway as a detached child process."""
        if dashboard_root() is None:
            raise AppError(
                "web_missing", "尚未安装 Web 资源。", 3, "pip install 'mihomo-py[web]'。"
            )
        settings = self.store.read()["settings"]
        host = host or settings["controller_host"]
        if port in (settings["controller_port"], settings["proxy_port"]):
            raise AppError("invalid_ports", "Web 服务端口须与管理 API、代理端口不同。", 2)
        if self.web_gateway():
            return self.web()
        self.store.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        command = [
            sys.executable,
            "-m",
            "mihomo_py",
            "--data-dir",
            str(self.store.root),
            "--timeout",
            str(self.engine.timeout),
            "web",
            "serve",
            "--host",
            host,
            "--port",
            str(port),
        ]
        if self.engine.binary:
            command[5:5] = ["--core-binary", self.engine.binary]
        log_path = self.store.root / "web.log"
        rotate_log(log_path)
        log_path.touch(mode=0o600, exist_ok=True)
        log_path.chmod(0o600)
        log = log_path.open("ab")
        child = None
        try:
            popen_kwargs = (
                {
                    "creationflags": (
                        subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW
                    )
                }
                if sys.platform == "win32"
                else {"start_new_session": True}
            )
            child = subprocess.Popen(
                command,
                stdin=subprocess.DEVNULL,
                stdout=log,
                stderr=log,
                close_fds=True,
                **popen_kwargs,
            )
            log.close()
            deadline = time.monotonic() + 5
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            while time.monotonic() < deadline:
                info = self.web_gateway()
                if info:
                    address = controller_address({"controller_host": info["host"]})
                    request = urllib.request.Request(
                        f"http://{address}:{info['port']}/mihomo-py/api/subscriptions",
                        headers={"Authorization": "Bearer " + self.engine.controller_secret()},
                    )
                    try:
                        with opener.open(request, timeout=0.5) as response:
                            if response.status == 200:
                                result = self.web()
                                reap_process(child)
                                return result
                    except urllib.error.HTTPError as exc:
                        exc.close()
                    except (OSError, urllib.error.URLError):
                        pass
                if child.poll() is not None:
                    break
                time.sleep(0.05)
            raise AppError(
                "web_start_failed",
                "Web 服务未能启动，请检查 web.log。",
                5,
                "运行 mihomo-py web serve 可查看前台错误。",
            )
        except BaseException:
            if not log.closed:
                try:
                    log.close()
                except OSError:
                    pass
            if child is None:
                raise
            if child.poll() is None:
                child.terminate()
                try:
                    child.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    child.kill()
                    child.wait()
            else:
                child.wait()
            raise

    def stop_web(self):
        with self.web_control():
            return self._stop_web()

    def _stop_web(self):
        """Stop only the detached subscription gateway owned by this instance."""
        path = self.store.root / "web-service.json"
        try:
            record = json.loads(path.read_text(encoding="utf-8"))
        except (FileNotFoundError, json.JSONDecodeError):
            return False
        expected = record.get("identity")
        identity = process_identity(record.get("pid"), expected)
        if not identity or identity != expected:
            path.unlink(missing_ok=True)
            return False
        stopped = stop_process(
            record["pid"], lambda identity: identity == expected,
            error=AppError("web_stop_failed", "Web 服务尚未退出，请检查进程状态。", 5),
            expected=expected,
        )
        try:
            if json.loads(path.read_text(encoding="utf-8")) == record:
                path.unlink(missing_ok=True)
        except FileNotFoundError:
            pass
        if hasattr(os, "WNOHANG"):
            try:
                os.waitpid(record["pid"], os.WNOHANG)
            except ChildProcessError:
                pass
        return stopped

    def web(self):
        gateway = self.web_gateway()
        if gateway:
            return {
                "url": f"http://{controller_address({'controller_host': gateway['host']})}:"
                       f"{gateway['port']}/",
                "listen_host": gateway["host"], "port": gateway["port"],
                "secret": self.engine.controller_secret(),
                "hint": "此入口提供订阅管理与节点面板；远程访问时换成服务器 IP。",
            }
        record = self.engine.running()
        if not record:
            raise AppError("core_stopped", "内核未运行。", 3, "先运行 core start。")
        if dashboard_root() is None:
            raise AppError(
                "web_missing", "尚未安装 Web 面板资源。", 3,
                "运行 pip install 'mihomo-py[web]'，然后 core restart。",
            )
        if not parse(self.engine.runtime_path.read_text(encoding="utf-8")).get("external-ui"):
            raise AppError(
                "web_restart_required", "当前内核尚未加载 Web 面板。", 5,
                "安装 [web] 后运行 core restart，再打开 Web 面板。",
            )
        settings = record["settings"]
        return {
            "url": f"http://{controller_address(settings)}:{settings['controller_port']}/ui/",
            "listen_host": settings["controller_host"],
            "port": settings["controller_port"],
            "secret": record["secret"],
            "hint": "从其他设备访问时，将 URL 中的地址换成服务器 IP；登录时填写此密钥。",
        }

    def commit(self, new, *, subscription_change=None):
        running = self.engine.running()
        replacement_required = False
        previous = self.engine.runtime_path.read_text(encoding="utf-8") if running else None
        name = new["selected"]
        settings = new["settings"]
        if subscription_change:
            old_name, new_name = subscription_change
            # Editing a subscription must not apply a different saved selection/settings.
            name = new_name if running and running["subscription"] == old_name else None
            settings = running["settings"] if running else settings
        overrides = ()
        if running and name:
            _, sub = self.subscription(new, name)
            overrides = self._overrides_for(sub["cache_key"])
            digest = fingerprint(sub["content"], settings, overrides)
            replacement_required = (
                running["subscription"] != name or running["fingerprint"] != digest
            )
        try:
            if replacement_required:
                self.engine.replace(
                    sub["content"],
                    settings,
                    name,
                    cache_key=sub["cache_key"],
                    overrides=overrides,
                )
                if settings["proxy_port"] != running["settings"]["proxy_port"] or (
                    settings["host"] != running["settings"]["host"]
                ):
                    self.system_proxy.follow(settings, rollback_endpoint=True)
            self.store.save(new)
        except BaseException:
            # Ctrl-C may arrive before or after the atomic rename commit point.
            if replacement_required and self.store.read() != new:
                actual = self.engine.running()
                restored = actual and all(
                    actual[key] == running[key]
                    for key in ("subscription", "settings", "fingerprint", "secret", "data_dir")
                )
                if not restored:
                    self.engine.restore_runtime(
                        previous,
                        running["subscription"],
                        running["settings"],
                        running["fingerprint"],
                        running["secret"],
                        data_directory=running["data_dir"],
                    )
                self.system_proxy.follow(running["settings"])
            raise

    def set_secret(self, secret):
        """Call under the instance lock; commit the credential only after core readiness."""
        if not (
            isinstance(secret, str) and 8 <= len(secret) <= 256
            and all("!" <= character <= "~" for character in secret)
        ):
            raise AppError("invalid_secret", "密钥须为 8–256 个可见 ASCII 字符，不含空格。", 2)
        if secret == self.engine.controller_secret():
            return {"changed": False}
        old = self.engine.running()
        previous = self.engine.runtime_path.read_text(encoding="utf-8") if old else None
        if old:
            config = parse(previous)
            config["secret"] = secret
            self.engine.replace_runtime(
                yaml.safe_dump(config, allow_unicode=True, sort_keys=False),
                old["subscription"], old["settings"], old["fingerprint"], secret,
                data_directory=old["data_dir"],
            )
        try:
            atomic_write(self.store.root / "controller-secret", secret + "\n")
        except OSError:
            if old:
                try:
                    self.engine.replace_runtime(
                        previous, old["subscription"], old["settings"],
                        old["fingerprint"], old["secret"],
                        data_directory=old["data_dir"],
                    )
                except Exception as failure:
                    raise AppError(
                        "rollback_failed", "密钥保存失败，恢复旧实例也失败。",
                        suggestion="检查 core logs 后重新 core start。",
                    ) from failure
            raise
        return {"changed": True}

    def put_sub(self, name, source=None, *, create=False, progress=None, proxy="direct"):
        check_name(name)
        proxy = normalize_proxy_url(proxy)
        old = self.store.read()
        if create and name in old["subs"]:
            raise AppError(
                "already_exists",
                Message("订阅 {name} 已存在。", name=name),
                5,
                "用 sub set 修改来源。",
            )
        if not create:
            _, existing = self.subscription(old, name)
            return self.edit_sub(
                name, source=source or existing["source"], progress=progress, proxy=proxy
            )
        new = copy.deepcopy(old)
        sub = self._read_sub(source, "sub:" + uuid4().hex, progress=progress, proxy=proxy)
        new["subs"][name] = sub
        directory = self.engine.data_path(sub["cache_key"], parse(sub["content"]))
        created = not directory.exists()
        try:
            self._validate_sub(sub, old["settings"], progress=progress)
            # Adding does not apply a subscription, even if a stale process has the same name.
            self.store.save(new)
        except BaseException:
            saved = self.store.read()["subs"].get(name)
            committed = saved is not None and saved["cache_key"] == sub["cache_key"]
            if created and not committed and directory.exists():
                shutil.rmtree(directory)
            raise
        return self.describe(new, name)

    def _core_proxy_url(self):
        running = self.engine.running()
        if not running or not self.engine.healthy(running):
            return None
        return shell_proxy.proxy_url(running["settings"], "http")

    def _read_sub(self, source, cache_key, *, progress=None, proxy="direct"):
        source = normalize_source(source)
        proxy = normalize_proxy_url(proxy)
        if progress:
            progress("正在读取订阅来源…")
        if proxy == "direct" or not source.startswith(("http://", "https://")):
            content, userinfo = fetch_with_meta(source, progress=progress)
        elif proxy == "core":
            core_proxy = self._core_proxy_url()
            if not core_proxy:
                raise AppError(
                    "core_stopped",
                    "内核未运行或不健康，无法经当前代理拉取订阅。",
                    3,
                    "先运行 core start，或改用 --proxy direct。",
                )
            content, userinfo = fetch_with_meta(source, progress=progress, proxy_url=core_proxy)
        elif proxy == "auto":
            try:
                content, userinfo = fetch_with_meta(source, progress=progress)
            except AppError as exc:
                if exc.kind not in ("download_timeout", "source_unavailable"):
                    raise
                core_proxy = self._core_proxy_url()
                if not core_proxy:
                    raise
                if progress:
                    progress("直连失败，尝试通过当前运行代理拉取…")
                content, userinfo = fetch_with_meta(
                    source, progress=progress, proxy_url=core_proxy
                )
        else:
            content, userinfo = fetch_with_meta(source, progress=progress, proxy_url=proxy)
        record = {
            "source": source,
            "content": content,
            "updated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "cache_key": cache_key,
        }
        if userinfo:
            record["userinfo"] = userinfo
        return record

    def _validate_sub(self, sub, settings, *, progress=None):
        self.engine.validate(
            sub["content"],
            settings,
            sub["cache_key"],
            progress=progress,
            overrides=self._overrides_for(sub["cache_key"]),
        )
        if progress:
            progress("配置校验通过，正在应用并保存订阅…")

    def edit_sub(
        self, name, *, source=None, rename=None, progress=None, expected_cache_key=None,
        allow_restart=True, proxy="direct",
    ):
        """Call under the instance lock; commit a name/source edit as one change."""
        check_name(name)
        proxy = normalize_proxy_url(proxy)
        old = self.store.read()
        _, existing = self.subscription(old, name)
        if expected_cache_key is not None and existing["cache_key"] != expected_cache_key:
            raise AppError("subscription_changed", "订阅已被替换，请关闭编辑窗口并重新打开。", 5)
        target = name if rename is None else rename
        check_name(target)
        if target != name and target in old["subs"]:
            raise AppError("already_exists", Message("订阅 {name} 已存在。", name=target), 5)
        if source is None and target == name:
            return self.describe(old, name)
        if not allow_restart:
            running = self.engine.running()
            if running and running["subscription"] == name:
                raise AppError("restart_required", "订阅已启动，保存将重启。确认后请再次保存。", 5)
        sub = existing
        if source is not None:
            sub = self._read_sub(source, existing["cache_key"], progress=progress, proxy=proxy)
            self._validate_sub(sub, old["settings"], progress=progress)
        new = copy.deepcopy(old)
        new["subs"] = {
            target if key == name else key: sub if key == name else value
            for key, value in new["subs"].items()
        }
        if new["selected"] == name:
            new["selected"] = target
        self.commit(new, subscription_change=(name, target))
        return self.describe(new, target)

    def use(self, name):
        old = self.store.read()
        self.subscription(old, name)
        new = copy.deepcopy(old)
        new["selected"] = name
        self.commit(new)
        return self.describe(new, name)

    def remove(self, name):
        old = self.store.read()
        self.subscription(old, name)
        running = self.engine.running()
        if running and (name == old["selected"] or name == running["subscription"]):
            raise AppError(
                "in_use", "无法删除正在使用的订阅。", 5, "先 core stop 或 sub use 其他订阅。"
            )
        removed = old["subs"][name]
        new = copy.deepcopy(old)
        del new["subs"][name]
        if new["selected"] == name:
            new["selected"] = None
        self.store.save(new)
        self._cleanup_removed_data(removed, new, running)
        subscription_override_path(self.store.root, removed["cache_key"]).unlink(missing_ok=True)
        return {"removed": name}

    def _cleanup_removed_data(self, removed_sub, state, running):
        core_data = (self.store.root / "core-data").resolve()
        try:
            candidate = self.engine.data_path(
                removed_sub["cache_key"], parse(removed_sub["content"])
            ).resolve()
        except AppError:
            candidate = self.engine.data_path(removed_sub["cache_key"]).resolve()
        if not candidate.exists() or candidate.parent != core_data:
            return
        in_use = set()
        if running and running.get("data_dir"):
            in_use.add(Path(running["data_dir"]).resolve())
        for sub in state["subs"].values():
            try:
                in_use.add(self.engine.data_path(sub["cache_key"], parse(sub["content"])).resolve())
            except AppError:
                in_use.add(self.engine.data_path(sub["cache_key"]).resolve())
        if candidate not in in_use:
            shutil.rmtree(candidate, ignore_errors=True)

    def configure(self, values, *, language=None):
        old = self.store.read()
        new = copy.deepcopy(old)
        if language is not None:
            if language not in LANGUAGE_OPTIONS:
                raise AppError("invalid_language", "TUI 语言须为 auto、zh 或 en。", 2)
            new["language"] = language
            if not values:
                if language != old["language"]:
                    self.store.save(new)
                return new["settings"]
        new["settings"].update(values)
        for key in ("host", "controller_host"):
            if not valid_host(new["settings"][key]):
                raise AppError("invalid_host", "监听地址须为 IPv4 地址，例如 0.0.0.0。", 2)
        if not valid_proxy_auth(new["settings"].get("proxy_auth", "")):
            raise AppError(
                "invalid_proxy_auth",
                "代理认证须为空或 user:password（可见 ASCII，不含空格）。",
                2,
            )
        if new["settings"]["proxy_port"] == new["settings"]["controller_port"]:
            raise AppError("invalid_ports", "代理端口和管理端口必须不同。", 2)
        if "tun" in values:
            new["settings"]["tun"] = tun.normalized(values["tun"])
            if new["settings"]["tun"]["enabled"]:
                tun.preflight(new["settings"]["tun"], self.engine.running())
                name, sub = self.subscription(new)
                overrides = self._overrides_for(sub["cache_key"])
                self.engine.validate(
                    sub["content"],
                    new["settings"],
                    sub["cache_key"],
                    **({"overrides": overrides} if overrides else {}),
                )
            elif not self.engine.running():
                # A crashed TUN core can leave policy rules behind. Do not hide
                # failed cleanup by merely persisting a disabled setting.
                self.engine.stop()
        if not valid_settings(new["settings"]):
            raise AppError("invalid_settings", "本机设置无效。", 2, "检查 config show 和命令参数。")
        if self._try_hot_mode_switch(old, new):
            return new["settings"]
        self.commit(new)
        return new["settings"]

    def _try_hot_mode_switch(self, old, new):
        """Hot-switch routing mode via PATCH /configs when nothing else changed."""
        if old["settings"] == new["settings"]:
            return False
        changed_keys = {
            key for key in new["settings"] if old["settings"].get(key) != new["settings"].get(key)
        }
        if changed_keys != {"mode"}:
            return False
        running = self.engine.running()
        if not running or running["subscription"] != new["selected"]:
            return False
        if not self.engine.healthy(running):
            return False
        _, sub = self.subscription(new, new["selected"])
        overrides = self._overrides_for(sub["cache_key"])
        expected_old = fingerprint(sub["content"], running["settings"], overrides)
        if running["fingerprint"] != expected_old:
            return False
        running_changed = {
            key
            for key in new["settings"]
            if running["settings"].get(key) != new["settings"].get(key)
        }
        if running_changed != {"mode"}:
            return False
        new_mode = new["settings"]["mode"]
        previous_mode = running["settings"]["mode"]
        previous_runtime = self.engine.runtime_path.read_text(encoding="utf-8")
        previous_record = json.dumps(running)
        controller = Controller(self.engine)
        controller.set_mode(new_mode)
        try:
            updated_record = copy.deepcopy(running)
            updated_record["settings"] = copy.deepcopy(new["settings"])
            updated_record["fingerprint"] = fingerprint(sub["content"], new["settings"], overrides)
            runtime_config = parse(previous_runtime)
            runtime_config["mode"] = new_mode
            atomic_write(
                self.engine.runtime_path,
                yaml.safe_dump(runtime_config, allow_unicode=True, sort_keys=False),
            )
            atomic_write(self.engine.record_path, json.dumps(updated_record))
            self.store.save(new)
        except BaseException:
            try:
                controller.set_mode(previous_mode)
            except Exception:
                pass
            try:
                atomic_write(self.engine.runtime_path, previous_runtime)
                atomic_write(self.engine.record_path, previous_record)
            except OSError:
                pass
            raise
        return True

    def system_proxy_status(self):
        running = self.engine.running()
        settings = running["settings"] if running else self.store.read()["settings"]
        return self.system_proxy.status(settings)

    def set_system_proxy(self, enabled):
        if enabled:
            record = self.engine.running()
            if not record or not self.engine.healthy(record):
                raise AppError("core_stopped", "内核未运行或不健康。", 3, "先运行 core start。")
            self.system_proxy.enable(record["settings"])
        else:
            self.system_proxy.disable()
        return {"owned": self.system_proxy.owned()}

    def stop(self):
        self.system_proxy.disable()
        return self.engine.stop()

    def start(self, restart=False):
        state = self.store.read()
        name, sub = self.subscription(state)
        overrides = self._overrides_for(sub["cache_key"])
        running = self.engine.running()
        if not restart and running:
            if (
                running["subscription"] == name
                and running["fingerprint"]
                == fingerprint(
                    sub["content"],
                    state["settings"],
                    overrides,
                )
                and self.engine.healthy(running)
                and (not state["settings"]["tun"]["enabled"]
                     or tun.observation(running)["active"])
            ):
                self.system_proxy.follow(state["settings"])
                return self.status()
        self.engine.replace(
            sub["content"],
            state["settings"],
            name,
            cache_key=sub["cache_key"],
            overrides=overrides,
        )
        self.system_proxy.follow(state["settings"])
        return self.status()

    def run_foreground(
        self,
        *,
        with_web=False,
        web_host=None,
        web_port=9091,
        auto_update_hours=0,
        update_proxy="auto",
        poll_interval=1.0,
        on_log=None,
    ):
        """Supervise the managed core in foreground for systemd, launchd, and Docker."""
        update_proxy = normalize_proxy_url(update_proxy)
        stop_event = threading.Event()
        started_web = False
        def default_log(msg):
            sys.stderr.write(msg + "\n")
            sys.stderr.flush()

        log = on_log or default_log

        def handle_signal(signum, frame):
            stop_event.set()

        previous_handlers = {}
        for sig in (signal.SIGTERM, signal.SIGINT):
            try:
                previous_handlers[sig] = signal.getsignal(sig)
                signal.signal(sig, handle_signal)
            except ValueError:
                pass

        exit_code = 0
        try:
            with self.store.lock():
                status = self.start()
            log(
                f"mihomo-py core running (pid={status['pid']}, "
                f"sub={status['running_subscription']})"
            )
            if with_web:
                web_info = self.start_web(host=web_host, port=web_port)
                started_web = True
                log(
                    f"mihomo-py web gateway listening on "
                    f"{web_info['listen_host']}:{web_info['port']}"
                )

            update_interval = auto_update_hours * 3600 if auto_update_hours > 0 else 0
            last_update = time.monotonic()
            while not stop_event.wait(poll_interval):
                rotate_live_log(self.engine.log_path)
                if started_web:
                    rotate_live_log(self.store.root / "web.log")
                try:
                    with self.store.lock():
                        core_running = self.engine.running()
                except AppError as exc:
                    if exc.kind == "busy":
                        # Another CLI/Web transaction is replacing or updating the core.
                        continue
                    raise
                if not core_running:
                    log("mihomo core exited unexpectedly.")
                    exit_code = 1
                    break
                if started_web and not self.web_gateway():
                    log("mihomo-py web gateway exited unexpectedly.")
                    exit_code = 1
                    break
                if update_interval and (time.monotonic() - last_update) >= update_interval:
                    last_update = time.monotonic()
                    try:
                        with self.store.lock():
                            state = self.store.read()
                            selected = state.get("selected")
                            if selected and selected in state["subs"]:
                                src = state["subs"][selected]["source"]
                                if src.startswith(("http://", "https://")):
                                    self.put_sub(selected, proxy=update_proxy)
                                    log(f"auto-updated subscription {selected}")
                    except Exception as exc:
                        log(f"auto-update skipped/failed: {exc}")
        finally:
            if started_web:
                try:
                    self.stop_web()
                except Exception as exc:
                    log(f"failed to stop web gateway: {exc}")
            stop_deadline = time.monotonic() + 10.0
            while True:
                try:
                    with self.store.lock():
                        self.stop()
                    break
                except AppError as exc:
                    if exc.kind == "busy" and time.monotonic() < stop_deadline:
                        time.sleep(0.1)
                        continue
                    log(f"failed to stop core cleanly: {exc}")
                    if exit_code == 0:
                        exit_code = 1
                    break
                except Exception as exc:
                    log(f"failed to stop core cleanly: {exc}")
                    if exit_code == 0:
                        exit_code = 1
                    break
            for sig, handler in previous_handlers.items():
                try:
                    signal.signal(sig, handler)
                except ValueError:
                    pass
        return exit_code
