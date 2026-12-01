import copy
import fcntl
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

import yaml

from . import tun
from .bundle import dashboard_root
from .config import check_name, fetch, normalize_source, parse, source_label
from .engine import Engine, fingerprint, process_identity, reap_process, rotate_log
from .errors import AppError, Message
from .geodata import snapshot_geodata
from .process import stop_process
from .store import (
    Store,
    atomic_write,
    controller_address,
    redact_settings,
    valid_host,
    valid_proxy_auth,
    valid_settings,
)


class Manager:
    def __init__(self, directory, binary=None, timeout=20):
        self.store = Store(directory)
        self.engine = Engine(self.store.root, binary, timeout)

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
        return {
            "name": name,
            "selected": name == state["selected"],
            "source": sub["source"] if full_source else source_label(sub["source"]),
            "updated_at": sub["updated_at"],
        }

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
                engine.validate(sub["content"], settings, sub["cache_key"])
            except AppError as exc:
                raise AppError(exc.kind, exc.message, exc.code,
                               "检查订阅 DNS、协议栈及本地 provider 路径；"
                               "诊断在临时目录校验，本地资源须可用。", exc.retryable) from exc

    def web_gateway(self):
        path = self.store.root / "web-service.json"
        try:
            record = json.loads(path.read_text())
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
        self.store.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        fd = os.open(self.store.root / ".web-control.lock", os.O_CREAT | os.O_RDWR, 0o600)
        try:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise AppError("busy", "Web 服务正在开启或关闭，请稍后重试。", 5) from exc
            yield
        finally:
            os.close(fd)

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
            child = subprocess.Popen(
                command,
                stdin=subprocess.DEVNULL,
                stdout=log,
                stderr=log,
                start_new_session=True,
                close_fds=True,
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
            record = json.loads(path.read_text())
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
            if json.loads(path.read_text()) == record:
                path.unlink(missing_ok=True)
        except FileNotFoundError:
            pass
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
        if not parse(self.engine.runtime_path.read_text()).get("external-ui"):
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
        previous = self.engine.runtime_path.read_text() if running else None
        name = new["selected"]
        settings = new["settings"]
        if subscription_change:
            old_name, new_name = subscription_change
            # Editing a subscription must not apply a different saved selection/settings.
            name = new_name if running and running["subscription"] == old_name else None
            settings = running["settings"] if running else settings
        if running and name:
            _, sub = self.subscription(new, name)
            digest = fingerprint(sub["content"], settings)
            replacement_required = (
                running["subscription"] != name or running["fingerprint"] != digest
            )
        try:
            if replacement_required:
                self.engine.replace(sub["content"], settings, name, cache_key=sub["cache_key"])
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
        previous = self.engine.runtime_path.read_text() if old else None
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

    def put_sub(self, name, source=None, *, create=False, progress=None):
        check_name(name)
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
            return self.edit_sub(name, source=source or existing["source"], progress=progress)
        new = copy.deepcopy(old)
        sub = self._read_sub(source, "sub:" + uuid4().hex, progress=progress)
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

    def _read_sub(self, source, cache_key, *, progress=None):
        source = normalize_source(source)
        if progress:
            progress("正在读取订阅来源…")
        content = fetch(source, progress=progress)
        return {
            "source": source,
            "content": content,
            "updated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "cache_key": cache_key,
        }

    def _validate_sub(self, sub, settings, *, progress=None):
        self.engine.validate(sub["content"], settings, sub["cache_key"], progress=progress)
        if progress:
            progress("配置校验通过，正在应用并保存订阅…")

    def edit_sub(
        self, name, *, source=None, rename=None, progress=None, expected_cache_key=None,
        allow_restart=True,
    ):
        """Call under the instance lock; commit a name/source edit as one change."""
        check_name(name)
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
            sub = self._read_sub(source, existing["cache_key"], progress=progress)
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

    def configure(self, values):
        old = self.store.read()
        new = copy.deepcopy(old)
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
                self.engine.validate(sub["content"], new["settings"], sub["cache_key"])
            elif not self.engine.running():
                # A crashed TUN core can leave policy rules behind. Do not hide
                # failed cleanup by merely persisting a disabled setting.
                self.engine.stop()
        if not valid_settings(new["settings"]):
            raise AppError("invalid_settings", "本机设置无效。", 2, "检查 config show 和命令参数。")
        self.commit(new)
        return new["settings"]

    def start(self, restart=False):
        state = self.store.read()
        name, sub = self.subscription(state)
        running = self.engine.running()
        if not restart and running:
            if (
                running["subscription"] == name
                and running["fingerprint"]
                == fingerprint(
                    sub["content"],
                    state["settings"],
                )
                and self.engine.healthy(running)
                and (not state["settings"]["tun"]["enabled"]
                     or tun.observation(running)["active"])
            ):
                return self.status()
        self.engine.replace(sub["content"], state["settings"], name, cache_key=sub["cache_key"])
        return self.status()
