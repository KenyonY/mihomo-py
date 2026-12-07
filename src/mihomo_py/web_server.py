"""Optional same-origin subscription manager and mihomo HTTP/WebSocket gateway."""

import asyncio
import json
import logging
import math
import os
import secrets
import time
from collections import OrderedDict, deque
from contextlib import suppress

from aiohttp import ClientError, ClientSession, ClientTimeout, WSMsgType, web

from .bundle import dashboard_root, seed_dashboard
from .config import check_name
from .engine import process_identity, read_tail_lines
from .errors import AppError
from .store import atomic_write, controller_address, redact_settings

API = "/mihomo-py/api"
CSP = (
    "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
    "connect-src 'self'; img-src 'self' data: blob:; font-src 'self'; "
    "frame-src 'self'; frame-ancestors 'self'; base-uri 'none'; form-action 'self'"
)


def secure(response):
    response.headers["Content-Security-Policy"] = CSP
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Cache-Control"] = "no-store"
    return response


class AuthRateLimiter:
    """Sliding-window authentication failure limiter per client IP."""

    def __init__(self, max_failures=15, window=60.0, max_entries=1024):
        self.max_failures = max_failures
        self.window = window
        self.max_entries = max_entries
        self._failures = OrderedDict()

    def _prune(self, bucket, now):
        cutoff = now - self.window
        while bucket and bucket[0] <= cutoff:
            bucket.popleft()

    def retry_after(self, key):
        now = time.monotonic()
        bucket = self._failures.get(key)
        if not bucket:
            return 0.0
        self._prune(bucket, now)
        if not bucket:
            self._failures.pop(key, None)
            return 0.0
        if len(bucket) >= self.max_failures:
            return max(0.0, self.window - (now - bucket[0]))
        return 0.0

    def record_failure(self, key):
        now = time.monotonic()
        bucket = self._failures.get(key)
        if bucket is None:
            if len(self._failures) >= self.max_entries:
                self._failures.popitem(last=False)
            bucket = deque()
            self._failures[key] = bucket
        else:
            self._failures.move_to_end(key)
        self._prune(bucket, now)
        bucket.append(now)

    def clear(self, key):
        self._failures.pop(key, None)


def create_app(manager, *, host=None, port=None, max_auth_failures=15, auth_window=60.0):
    root = dashboard_root()
    if root is None:
        raise AppError("web_missing", "尚未安装 Web 资源。", 3, "pip install 'mihomo-py[web]'。")
    portal = root.parent / "portal"
    credential_key = web.RequestKey("credential", str)
    limiter = AuthRateLimiter(max_failures=max_auth_failures, window=auth_window)
    data = manager.store.root / "web-data"
    with manager.store.lock():
        manager.engine.controller_secret()
        data.mkdir(exist_ok=True, mode=0o700)
        dashboard = data / seed_dashboard(data)

    @web.middleware
    async def errors(request, handler):
        try:
            response = await handler(request)
        except AppError as error:
            status = 401 if error.kind == "unauthorized" else (
                {2: 400, 3: 404, 4: 403, 5: 409}.get(error.code, 500)
            )
            response = web.json_response(error.as_dict(), status=status)
        except (OSError, ClientError, TimeoutError):
            logging.getLogger(__name__).exception("Web operation failed")
            response = web.json_response(
                {
                    "error": "operation_failed",
                    "message": "操作失败，请检查服务日志后重试。",
                },
                status=502,
            )
        if not response.prepared:
            secure(response)
        return response

    @web.middleware
    async def authenticate(request, handler):
        public = request.method in ("GET", "HEAD") and (
            request.path == "/" or request.path.startswith(("/assets/", "/ui/"))
        )
        if not public:
            client_ip = request.remote or "unknown"
            retry_after = limiter.retry_after(client_ip)
            if retry_after > 0:
                return web.json_response(
                    {
                        "error": "rate_limited",
                        "message": "认证失败次数过多，请稍后重试。",
                        "retryable": True,
                    },
                    status=429,
                    headers={"Retry-After": str(max(1, math.ceil(retry_after)))},
                )
            authorization = request.headers.get("Authorization", "")
            token = authorization[7:] if authorization.startswith("Bearer ") else ""
            if not authorization and request.headers.get("Upgrade", "").lower() == "websocket":
                token = request.query.get("token", "")
            credential = await asyncio.to_thread(manager.engine.controller_secret)
            if not secrets.compare_digest(token.encode(), credential.encode()):
                limiter.record_failure(client_ip)
                return web.json_response(
                    {
                        "error": "unauthorized",
                        "message": "登录密钥错误或尚未登录。",
                    },
                    status=401,
                )
            limiter.clear(client_ip)
            origin = request.headers.get("Origin")
            if origin and origin != f"{request.scheme}://{request.host}":
                return web.json_response(
                    {
                        "error": "invalid_origin",
                        "message": "拒绝跨站请求。",
                    },
                    status=403,
                )
            request[credential_key] = token
        return await handler(request)

    app = web.Application(middlewares=[errors, authenticate], client_max_size=8 * 1024 * 1024)
    session_key = web.AppKey("controller_session", ClientSession)
    sockets = set()
    credential_lock = asyncio.Lock()

    async def close_sockets(application):
        await asyncio.gather(*(socket.close() for socket in tuple(sockets)))

    app.on_shutdown.append(close_sockets)

    if host is not None:
        registration_path = manager.store.root / "web-service.json"
        registration = {
            "pid": os.getpid(), "identity": process_identity(os.getpid()),
            "host": host, "port": port,
        }

        async def register(application):
            with manager.store.lock():
                if manager.web_gateway():
                    raise AppError("web_running", "此实例已有 Web 管理服务运行。", 5)
                atomic_write(registration_path, json.dumps(registration))

        async def unregister(application):
            if registration_path.exists() and json.loads(
                registration_path.read_text(encoding="utf-8")
            ) == registration:
                registration_path.unlink()

        app.on_startup.append(register)
        app.on_cleanup.append(unregister)

    async def sessions(application):
        async with ClientSession(timeout=ClientTimeout(total=60), trust_env=False) as session:
            application[session_key] = session
            yield

    app.cleanup_ctx.append(sessions)

    async def call(request, operation, *, mutate=False):
        def execute():
            if mutate:
                with manager.store.lock():
                    # Recheck after acquiring the lock: a previous request may have rotated it.
                    if not secrets.compare_digest(
                        request[credential_key].encode(),
                        manager.engine.controller_secret().encode(),
                    ):
                        raise AppError("unauthorized", "登录密钥已修改，请重新登录。", 4)
                    return operation()
            return operation()

        return web.json_response(await asyncio.to_thread(execute))

    async def body(request, required, optional=()):
        try:
            value = await request.json()
        except (json.JSONDecodeError, UnicodeDecodeError):
            raise AppError("invalid_request", "需要 JSON 对象。", 2) from None
        allowed = set(required) | set(optional)
        if (
            not isinstance(value, dict)
            or not set(required).issubset(value)
            or not set(value).issubset(allowed)
            or not all(isinstance(value[key], str) and value[key].strip() for key in value)
        ):
            raise AppError("invalid_request", "字段须为非空字符串。", 2)
        return value

    async def optional_json(request):
        raw = await request.read()
        if not raw.strip():
            return {}
        try:
            value = json.loads(raw.decode("utf-8"))
        except (json.JSONDecodeError, UnicodeDecodeError):
            raise AppError("invalid_request", "需要 JSON 对象。", 2) from None
        if not isinstance(value, dict):
            raise AppError("invalid_request", "需要 JSON 对象。", 2)
        return value

    def name(request):
        value = request.match_info["name"]
        check_name(value)
        return value

    async def list_subscriptions(request):
        return await call(
            request,
            lambda: {
                "subscriptions": manager.list_subs(),
                "status": manager.status(),
            }
        )

    async def add(request):
        value = await body(request, ("name", "source"), optional=("proxy",))
        return await call(
            request,
            lambda: manager.put_sub(
                value["name"], value["source"], create=True, proxy=value.get("proxy", "direct")
            ),
            mutate=True,
        )

    async def source(request):
        subscription = name(request)
        return await call(
            request,
            lambda: {
                "source": manager.subscription(manager.store.read(), subscription)[1]["source"],
            }
        )

    async def edit(request):
        subscription = name(request)
        value = await body(request, (), optional=("source", "rename", "proxy"))
        if "source" not in value and "rename" not in value:
            raise AppError("invalid_request", "至少提供 source 或 rename。", 2)
        return await call(
            request,
            lambda: manager.edit_sub(
                subscription,
                source=value.get("source"),
                rename=value.get("rename"),
                proxy=value.get("proxy", "direct"),
            ),
            mutate=True,
        )

    async def update(request):
        subscription = name(request)
        payload = await optional_json(request)
        if not set(payload).issubset({"proxy"}):
            raise AppError("invalid_request", "包含不支持的字段。", 2)
        proxy = payload.get("proxy", "direct")
        if not isinstance(proxy, str) or not proxy.strip():
            raise AppError("invalid_request", "proxy 须为非空字符串。", 2)
        return await call(
            request, lambda: manager.put_sub(subscription, proxy=proxy), mutate=True
        )

    async def use(request):
        subscription = name(request)
        return await call(request, lambda: manager.use(subscription), mutate=True)

    async def remove(request):
        subscription = name(request)
        return await call(request, lambda: manager.remove(subscription), mutate=True)

    async def start(request):
        return await call(request, manager.start, mutate=True)

    async def restart(request):
        return await call(request, lambda: manager.start(restart=True), mutate=True)

    async def stop(request):
        return await call(request, lambda: {"stopped": manager.stop()}, mutate=True)

    async def get_settings(request):
        return await call(
            request,
            lambda: {
                "settings": redact_settings(manager.store.read()["settings"]),
                "tun_status": manager.tun_status(),
            },
        )

    async def patch_settings(request):
        payload = await optional_json(request)
        allowed = {
            "host", "controller_host", "proxy_port", "controller_port",
            "mode", "no_proxy", "proxy_auth",
        }
        if not payload or not set(payload).issubset(allowed):
            raise AppError("invalid_request", "请提供有效的本机设置字段。", 2)
        values = {}
        for key, val in payload.items():
            if key in ("proxy_port", "controller_port"):
                if type(val) is not int or not 1 <= val <= 65535:
                    raise AppError("invalid_request", "端口须为 1–65535 的整数。", 2)
            elif not isinstance(val, str):
                raise AppError("invalid_request", f"{key} 须为字符串。", 2)
            values[key] = val
        return await call(
            request, lambda: redact_settings(manager.configure(values)), mutate=True
        )

    async def get_logs(request):
        raw_lines = request.query.get("lines", "200")
        try:
            lines = int(raw_lines)
        except ValueError as exc:
            raise AppError("invalid_request", "lines 须为整数。", 2) from exc
        lines = max(1, min(2000, lines))

        def read_logs():
            path = manager.engine.log_path
            if not path.exists():
                return {"lines": []}
            return {"lines": [line.rstrip("\n") for line in read_tail_lines(path, lines)]}

        return await call(request, read_logs)

    async def get_override(request):
        sub_name = request.query.get("sub") or None
        if sub_name is not None:
            check_name(sub_name)
        return await call(request, lambda: manager.get_override(sub_name))

    async def put_override(request):
        sub_name = request.query.get("sub") or None
        if sub_name is not None:
            check_name(sub_name)
        payload = await optional_json(request)
        if set(payload) != {"content"} or not isinstance(payload["content"], str):
            raise AppError("invalid_request", "需要包含字符串字段 content。", 2)
        return await call(
            request,
            lambda: manager.set_override(payload["content"], name=sub_name),
            mutate=True,
        )

    async def set_secret(request):
        value = await body(request, ("secret",))
        async with credential_lock:
            response = await call(request, lambda: manager.set_secret(value["secret"]), mutate=True)
            if json.loads(response.body)["changed"]:
                await close_sockets(app)
        return response

    async def index(request):
        return web.FileResponse(portal / "index.html")

    async def ui_index(request):
        return web.FileResponse(dashboard / "index.html")

    async def proxy(request):
        record = await asyncio.to_thread(manager.engine.running)
        if record is None:
            return web.json_response(
                {
                    "error": "core_stopped",
                    "message": "内核未运行，请先选择订阅并启动。",
                },
                status=503,
            )
        settings = record["settings"]
        target = f"http://{controller_address(settings)}:{settings['controller_port']}"
        target += request.rel_url.with_query(
            [(key, value) for key, value in request.query.items() if key != "token"]
        ).path_qs
        headers = {"Authorization": "Bearer " + record["secret"]}
        session = request.app[session_key]
        downstream = secure(web.WebSocketResponse(heartbeat=30))
        if downstream.can_prepare(request).ok:
            async with session.ws_connect(target, headers=headers, heartbeat=30) as upstream:
                async with credential_lock:
                    credential = await asyncio.to_thread(manager.engine.controller_secret)
                    if not secrets.compare_digest(
                        request[credential_key].encode(), credential.encode()
                    ):
                        raise AppError("unauthorized", "登录密钥已修改，请重新登录。", 4)
                    await downstream.prepare(request)
                    sockets.add(downstream)

                async def relay(reader, writer):
                    async for message in reader:
                        if message.type == WSMsgType.TEXT:
                            await writer.send_str(message.data)
                        elif message.type == WSMsgType.BINARY:
                            await writer.send_bytes(message.data)
                        else:
                            break

                tasks = [
                    asyncio.create_task(relay(downstream, upstream)),
                    asyncio.create_task(relay(upstream, downstream)),
                ]
                try:
                    await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
                finally:
                    for task in tasks:
                        task.cancel()
                    await asyncio.gather(*tasks, return_exceptions=True)
                    await downstream.close()
                    sockets.discard(downstream)
            return downstream
        headers["Content-Type"] = request.content_type
        async with session.request(
            request.method,
            target,
            headers=headers,
            data=await request.read(),
            allow_redirects=False,
        ) as upstream:
            response = secure(web.StreamResponse(status=upstream.status))
            response.headers["Content-Type"] = upstream.headers.get(
                "Content-Type", "application/octet-stream"
            )
            await response.prepare(request)
            with suppress(ConnectionResetError):
                async for chunk in upstream.content.iter_chunked(64 * 1024):
                    await response.write(chunk)
                await response.write_eof()
            return response

    app.add_routes(
        [
            web.get("/", index),
            web.get("/ui/", ui_index),
            web.get(API + "/subscriptions", list_subscriptions),
            web.post(API + "/subscriptions", add),
            web.get(API + "/subscriptions/{name}/source", source),
            web.patch(API + "/subscriptions/{name}", edit),
            web.post(API + "/subscriptions/{name}/update", update),
            web.post(API + "/subscriptions/{name}/use", use),
            web.delete(API + "/subscriptions/{name}", remove),
            web.post(API + "/core/start", start),
            web.post(API + "/core/restart", restart),
            web.post(API + "/core/stop", stop),
            web.get(API + "/settings", get_settings),
            web.patch(API + "/settings", patch_settings),
            web.put(API + "/settings/secret", set_secret),
            web.get(API + "/logs", get_logs),
            web.get(API + "/override", get_override),
            web.put(API + "/override", put_override),
        ]
    )
    app.router.add_static("/assets/", portal / "assets", follow_symlinks=False)
    app.router.add_static("/ui/", dashboard, follow_symlinks=False)
    app.router.add_route("*", "/{path:.*}", proxy)
    return app
