import json
import os
import sys
import time
from pathlib import Path

import click

from . import __version__, privilege
from . import proxy as shell_proxy
from . import service as system_service
from .config import check_name, normalize_proxy_url, normalize_source, source_label
from .controller import DEFAULT_TEST_URL, Controller
from .engine import read_tail_lines
from .errors import AppError
from .manager import Manager
from .store import LANGUAGE_OPTIONS, redact_settings, valid_host, valid_proxy_auth


def is_tty(stream):
    try:
        if not stream.isatty():
            return False
    except (AttributeError, ValueError, OSError):
        return False
    if sys.platform == "win32":
        import ctypes
        import msvcrt
        from ctypes import wintypes

        try:
            handle = msvcrt.get_osfhandle(stream.fileno())
        except (AttributeError, OSError, ValueError):
            return False
        mode = wintypes.DWORD()
        return bool(ctypes.windll.kernel32.GetConsoleMode(handle, ctypes.byref(mode)))
    return True


def _configure_stdio():
    if sys.platform != "win32":
        return
    for stream, errors in ((sys.stdin, None), (sys.stdout, "replace"), (sys.stderr, "replace")):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure:
            try:
                kwargs = {"encoding": "utf-8"}
                if errors:
                    kwargs["errors"] = errors
                reconfigure(**kwargs)
            except (OSError, ValueError):
                pass


def emit(data, fmt):
    if fmt == "json":
        click.echo(json.dumps(data, ensure_ascii=False))
    elif isinstance(data, list):
        if not data:
            click.echo("暂无记录。")
        else:
            columns = list(data[0])
            rows = [[str(row.get(key, "")) for key in columns] for row in data]
            widths = [
                max(len(key), *(len(row[i]) for row in rows)) for i, key in enumerate(columns)
            ]
            for row in [columns, *rows]:
                click.echo("  ".join(value.ljust(widths[i]) for i, value in enumerate(row)))
    else:
        for key, value in data.items():
            if isinstance(value, (list, dict)):
                value = json.dumps(value, ensure_ascii=False)
            click.echo(f"{key}: {value}")


def default_directory():
    configured = os.environ.get("XDG_CONFIG_HOME")
    if configured:
        base = Path(configured)
        if base.is_absolute():
            return str(base / "mihomo-py")
    if sys.platform == "win32":
        appdata = os.environ.get("APPDATA")
        if appdata and Path(appdata).is_absolute():
            return str(Path(appdata) / "mihomo-py")
    return str(Path.home() / ".config" / "mihomo-py")


class AuthorizedCommand(click.Command):
    def invoke(self, ctx):
        privilege.authorize(ctx)
        return super().invoke(ctx)


class AuthorizedGroup(click.Group):
    command_class = AuthorizedCommand
    group_class = type

    def parse_args(self, ctx, args):
        if ctx.parent is None:
            ctx.meta["argv"] = list(args)
        return super().parse_args(ctx, args)


@click.group(cls=AuthorizedGroup, invoke_without_command=True,
             context_settings={"help_option_names": ["-h", "--help"]})
@click.option(
    "--data-dir",
    envvar="MIHOMO_PY_HOME",
    default=default_directory,
    show_default=True,
    type=click.Path(file_okay=False),
    help="独立的状态和内核运行目录。",
)
@click.option(
    "--core-binary",
    envvar="MIHOMO_PY_BINARY",
    default=None,
    help="指定 mihomo 可执行文件；默认使用安装包内的内核。",
)
@click.option(
    "--timeout",
    type=click.IntRange(1, 120),
    default=20,
    show_default=True,
    help="内核校验及启动就绪超时（秒）。",
)
@click.option(
    "--format", "fmt", type=click.Choice(["json", "table"]), help="终端默认 table，管道默认 json。"
)
@click.option("--json", "json_output", is_flag=True, help="等同于 --format json。")
@click.option("--sudo", "sudo_mode", is_flag=True,
              help="通过 sudo 为本次运行获取 TUN 权限，保持原用户及数据目录。")
@click.version_option(__version__)
@click.pass_context
def cli(ctx, data_dir, core_binary, timeout, fmt, json_output, sudo_mode):
    """管理服务器上的 mihomo 订阅、节点与进程；终端中直接运行进入 TUI。

    \b
    示例：mihomo-py sub add work ./config.yaml
          mihomo-py sub use work
          mihomo-py core start

    \b
    退出码：0 成功，1 运行错误，2 参数/配置错误，3 未找到，
    4 权限错误，5 冲突，10 dry-run 计划（未执行）。
    全局选项放在子命令之前。
    """
    ctx.obj = {
        "manager": Manager(data_dir, core_binary, timeout),
        "format": "json" if json_output else fmt or ("table" if is_tty(sys.stdout) else "json"),
    }
    if ctx.invoked_subcommand is None:
        privilege.authorize(ctx)
        if is_tty(sys.stdin) and is_tty(sys.stdout) and not json_output and fmt is None:
            launch_tui(ctx.obj["manager"])
        else:
            emit(ctx.obj["manager"].status(), ctx.obj["format"])


def launch_tui(manager):
    if not is_tty(sys.stdin) or not is_tty(sys.stdout) or os.environ.get("TERM") == "dumb":
        raise AppError("terminal_required", "TUI 需要交互式终端。请使用子命令或 core status。", 2)
    from .tui import MihomoApp

    MihomoApp(manager).run()


@cli.command("tui")
@click.pass_context
def tui_command(ctx):
    """打开交互终端界面；退出界面不停止内核。"""
    launch_tui(ctx.obj["manager"])


@cli.group()
def node():
    """查看代理组、切换节点和测量延迟（内核须已运行）。"""


@node.command("list")
@click.option("--group", help="显示指定组的节点；省略时列出代理组。")
@click.pass_context
def node_list(ctx, group):
    controller = Controller(ctx.obj["manager"].engine)
    proxies = controller.proxies()
    emit(
        controller.members(proxies, group) if group else controller.groups(proxies),
        ctx.obj["format"],
    )


@node.command("use")
@click.argument("name")
@click.option("--group", required=True, help="手动代理组的完整名称。")
@click.option("--dry-run", is_flag=True)
@click.pass_context
def node_use(ctx, name, group, dry_run):
    """按完整名称切换组内节点，无需重启内核。"""
    mutate(
        ctx,
        "node.use",
        {"group": group, "name": name},
        dry_run,
        lambda: Controller(ctx.obj["manager"].engine).select(group, name),
    )


@node.command("test")
@click.argument("name", required=False)
@click.option("--group", help="并发测试整个代理组的所有节点。")
@click.option("--url", default=DEFAULT_TEST_URL, show_default=True)
@click.option("--timeout-ms", type=click.IntRange(1, 30000), default=5000, show_default=True)
@click.option(
    "--sort",
    "sort_by",
    type=click.Choice(["default", "delay"]),
    default="default",
    show_default=True,
    help="整组测速排序方式（delay 按延迟升序，超时置底）。",
)
@click.option("--dry-run", is_flag=True, help="仅输出测速计划，不发送测试请求。")
@click.pass_context
def node_test(ctx, name, group, url, timeout_ms, sort_by, dry_run):
    """测量单个节点或整组节点到指定 URL 的 HTTP 延迟。"""
    if bool(name) == bool(group):
        raise click.UsageError("请提供节点 NAME 或 --group GROUP（二选一）。")
    if group:
        def run_group():
            result = Controller(ctx.obj["manager"].engine).test_group(group, url, timeout_ms)
            items = [
                {"name": node_name, "delay_ms": delay}
                for node_name, delay in result["results"].items()
            ]
            if sort_by == "delay":
                items.sort(key=lambda item: (item["delay_ms"] is None, item["delay_ms"] or 0))
            return {
                "group": result["group"],
                "tested": result["tested"],
                "reachable": result["reachable"],
                "nodes": items,
            }

        mutate(
            ctx,
            "node.test_group",
            {"group": group, "timeout_ms": timeout_ms, "sort": sort_by},
            dry_run,
            run_group,
        )
        return
    mutate(
        ctx,
        "node.test",
        {"name": name, "timeout_ms": timeout_ms},
        dry_run,
        lambda: Controller(ctx.obj["manager"].engine).test(name, url, timeout_ms),
    )


def mutate(ctx, action, target, dry_run, operation):
    if dry_run:
        emit({"action": action, "target": target, "executed": False}, "json")
        ctx.exit(10)
    with ctx.obj["manager"].store.lock():
        result = operation()
    emit(result, ctx.obj["format"])


def read_source(source):
    if source == "-":
        if is_tty(sys.stdin):
            raise AppError("missing_source", "请通过管道从 stdin 提供订阅地址或文件路径。", 2)
        source = sys.stdin.readline().removesuffix("\n").removesuffix("\r")
    if not source:
        raise AppError("missing_source", "订阅来源不能为空。", 2)
    return normalize_source(source)


@cli.group()
def sub():
    """查看、编辑、更新和切换订阅（Clash/Mihomo YAML）。"""


@sub.command("list")
@click.option("--full-source", is_flag=True, help="显示完整来源，包括 URL 路径和令牌。")
@click.pass_context
def sub_list(ctx, full_source):
    """列出订阅；远程 URL 隐藏路径和令牌。"""
    emit(ctx.obj["manager"].list_subs(full_source=full_source), ctx.obj["format"])


@sub.command("show")
@click.argument("name", required=False)
@click.pass_context
def sub_show(ctx, name):
    """查看完整来源和订阅状态；省略 NAME 时查看已选订阅。

    示例：mihomo-py sub show work
    """
    emit(ctx.obj["manager"].show_sub(name), ctx.obj["format"])


@sub.command("add")
@click.argument("name")
@click.argument("source")
@click.option(
    "--proxy",
    "fetch_proxy",
    default="direct",
    show_default=True,
    help="远程拉取方式：direct / core / auto / http(s)://代理地址。",
)
@click.option("--dry-run", is_flag=True, help="仅输出计划，不下载、不写入。")
@click.pass_context
def sub_add(ctx, name, source, fetch_proxy, dry_run):
    """下载并校验新订阅；SOURCE 为 URL、文件路径或 -（从 stdin 读地址）。"""
    check_name(name)
    source = read_source(source)
    fetch_proxy = normalize_proxy_url(fetch_proxy)
    target = {"name": name, "source": source_label(source)}
    if fetch_proxy != "direct":
        target["proxy"] = source_label(fetch_proxy) if "://" in fetch_proxy else fetch_proxy
    mutate(
        ctx,
        "sub.add",
        target,
        dry_run,
        lambda: ctx.obj["manager"].put_sub(name, source, create=True, proxy=fetch_proxy),
    )


@sub.command("set")
@click.argument("name")
@click.argument("source", required=False)
@click.option("--rename", help="修改订阅名称，保留缓存；运行中会重启。")
@click.option(
    "--proxy",
    "fetch_proxy",
    default="direct",
    show_default=True,
    help="远程拉取方式：direct / core / auto / http(s)://代理地址。",
)
@click.option("--dry-run", is_flag=True)
@click.pass_context
def sub_set(ctx, name, source, rename, fetch_proxy, dry_run):
    """修改名称或来源；失败保留旧订阅。SOURCE 为 URL、路径或 -（stdin）。

    \b
    示例：mihomo-py sub set work --rename office
          mihomo-py sub set work - --rename office
    """
    check_name(name)
    fetch_proxy = normalize_proxy_url(fetch_proxy)
    if source is None and rename is None:
        raise click.UsageError("至少提供 SOURCE 或 --rename。")
    target = {"name": name}
    if source is not None:
        source = read_source(source)
        target["source"] = source_label(source)
        if fetch_proxy != "direct":
            target["proxy"] = source_label(fetch_proxy) if "://" in fetch_proxy else fetch_proxy
    if rename is not None:
        check_name(rename)
        target["rename"] = rename
    mutate(
        ctx,
        "sub.set",
        target,
        dry_run,
        lambda: ctx.obj["manager"].edit_sub(
            name, source=source, rename=rename, proxy=fetch_proxy
        ),
    )


@sub.command("update")
@click.argument("name", required=False)
@click.option(
    "--proxy",
    "fetch_proxy",
    default="direct",
    show_default=True,
    help="远程拉取方式：direct / core / auto / http(s)://代理地址。",
)
@click.option("--dry-run", is_flag=True)
@click.pass_context
def sub_update(ctx, name, fetch_proxy, dry_run):
    """重新读取来源并校验；省略 NAME 时更新当前订阅。"""
    fetch_proxy = normalize_proxy_url(fetch_proxy)
    manager = ctx.obj["manager"]
    name, _ = manager.subscription(manager.store.read(), name)
    target = {"name": name}
    if fetch_proxy != "direct":
        target["proxy"] = source_label(fetch_proxy) if "://" in fetch_proxy else fetch_proxy
    mutate(ctx, "sub.update", target, dry_run, lambda: manager.put_sub(name, proxy=fetch_proxy))


@sub.command("use")
@click.argument("name")
@click.option("--dry-run", is_flag=True)
@click.pass_context
def sub_use(ctx, name, dry_run):
    """选择缓存订阅；运行中则重启生效，停止时只保存选择。"""
    mutate(ctx, "sub.use", {"name": name}, dry_run, lambda: ctx.obj["manager"].use(name))


@sub.command("remove")
@click.argument("name")
@click.option("--yes", is_flag=True, help="确认删除订阅及其缓存原文。")
@click.option("--dry-run", is_flag=True)
@click.pass_context
def sub_remove(ctx, name, yes, dry_run):
    """删除订阅；运行中的当前订阅须先停止或切换。"""
    if not dry_run and not yes:
        if not is_tty(sys.stdin):
            raise AppError("confirmation_required", "删除订阅需要 --yes。", 2)
        click.confirm(f"删除订阅 {name}？", abort=True, err=True)
    mutate(ctx, "sub.remove", {"name": name}, dry_run, lambda: ctx.obj["manager"].remove(name))


@cli.group()
def override():
    """管理全局或订阅级 YAML 规则/配置覆写（更新订阅后仍保留）。"""


@override.command("show")
@click.option("--sub", "sub_name", help="查看指定订阅的覆写；省略时查看全局覆写。")
@click.pass_context
def override_show(ctx, sub_name):
    """查看当前生效的覆写 YAML。"""
    result = ctx.obj["manager"].get_override(sub_name)
    if ctx.obj["format"] == "table":
        click.echo(result["content"] if result["configured"] else "未配置覆写。")
    else:
        emit(result, ctx.obj["format"])


@override.command("set")
@click.argument("source")
@click.option("--sub", "sub_name", help="应用到指定订阅；省略时应用到全局。")
@click.option("--dry-run", is_flag=True)
@click.pass_context
def override_set(ctx, source, sub_name, dry_run):
    """从文件或 -（stdin）设置覆写 YAML；经内核校验后生效。"""
    try:
        if source == "-":
            if is_tty(sys.stdin):
                raise AppError("missing_source", "请通过管道从 stdin 提供覆写 YAML 内容。", 2)
            content = sys.stdin.read()
        else:
            path = Path(source).expanduser()
            if not path.is_file():
                raise AppError("not_found", "找不到覆写文件。", 3)
            content = path.read_text(encoding="utf-8")
    except UnicodeDecodeError as exc:
        raise AppError("invalid_override", "覆写配置必须是 UTF-8 YAML 文本。", 2) from exc
    target = {"scope": "subscription" if sub_name else "global", "name": sub_name}
    mutate(
        ctx,
        "override.set",
        target,
        dry_run,
        lambda: ctx.obj["manager"].set_override(content, name=sub_name),
    )


@override.command("clear")
@click.option("--sub", "sub_name", help="清空指定订阅的覆写；省略时清空全局覆写。")
@click.option("--yes", is_flag=True, help="确认清空覆写配置。")
@click.option("--dry-run", is_flag=True)
@click.pass_context
def override_clear(ctx, sub_name, yes, dry_run):
    """清空全局或订阅级覆写配置。"""
    if not dry_run and not yes:
        if not is_tty(sys.stdin):
            raise AppError("confirmation_required", "清空覆写需要 --yes。", 2)
        label = f"订阅 {sub_name} 的覆写" if sub_name else "全局覆写"
        click.confirm(f"清空{label}？", abort=True, err=True)
    target = {"scope": "subscription" if sub_name else "global", "name": sub_name}
    mutate(
        ctx,
        "override.clear",
        target,
        dry_run,
        lambda: ctx.obj["manager"].clear_override(name=sub_name),
    )


@cli.group()
def config():
    """管理独立于订阅的本机设置。"""


@config.command("show")
@click.option("--show-secrets", is_flag=True, help="显示明文代理认证等敏感设置。")
@click.pass_context
def config_show(ctx, show_secrets):
    """查看本机设置、TUN 状态和 TUI 语言偏好。"""
    manager = ctx.obj["manager"]
    state = manager.store.read()
    settings = state["settings"]
    if not show_secrets:
        settings = redact_settings(settings)
    emit(
        {**settings, "language": state["language"], "tun_status": manager.tun_status(state)},
        ctx.obj["format"],
    )


def host_option(ctx, param, value):
    if value is not None and not valid_host(value):
        raise click.BadParameter("须为 IPv4 地址，例如 127.0.0.1 或 0.0.0.0。")
    return value


def read_proxy_auth(value):
    if value == "-":
        if is_tty(sys.stdin):
            raise AppError("missing_proxy_auth", "请通过管道从 stdin 提供 user:password。", 2)
        value = sys.stdin.readline().removesuffix("\n").removesuffix("\r")
    if not valid_proxy_auth(value):
        raise AppError(
            "invalid_proxy_auth",
            "代理认证须为空或 user:password（可见 ASCII，不含空格）。",
            2,
        )
    return value


@config.command("set")
@click.option("--host", callback=host_option, help="代理监听 IPv4 地址；0.0.0.0 监听所有接口。")
@click.option(
    "--controller-host", callback=host_option,
    help="管理 API / Web 监听 IPv4 地址；默认 0.0.0.0。",
)
@click.option("--proxy-port", type=click.IntRange(1, 65535))
@click.option("--controller-port", type=click.IntRange(1, 65535))
@click.option("--mode", type=click.Choice(["rule", "global", "direct"]))
@click.option("--language", type=click.Choice(LANGUAGE_OPTIONS), help="TUI 语言；auto 跟随系统。")
@click.option("--no-proxy", help="NO_PROXY 绕过列表；空字符串清空。")
@click.option(
    "--proxy-auth",
    help="代理账密认证（user:password），传 - 从 stdin 读取，传空字符串清空。",
)
@click.option("--dry-run", is_flag=True)
@click.pass_context
def config_set(
    ctx, host, controller_host, proxy_port, controller_port, mode, language, no_proxy, proxy_auth,
    dry_run,
):
    """保存本机设置。单改语言不中断内核，运行时支持热切换路由模式。"""
    if proxy_auth is not None:
        proxy_auth = read_proxy_auth(proxy_auth)
    values = {
        key: value
        for key, value in {
            "host": host,
            "controller_host": controller_host,
            "proxy_port": proxy_port,
            "controller_port": controller_port,
            "mode": mode,
            "no_proxy": no_proxy,
            "proxy_auth": proxy_auth,
        }.items()
        if value is not None
    }
    if not values and language is None:
        raise click.UsageError("至少指定一项设置。")
    preference = {"language": language} if language is not None else {}

    def apply():
        settings = ctx.obj["manager"].configure(values, language=language)
        return redact_settings({**settings, **preference})

    mutate(
        ctx,
        "config.set",
        redact_settings({**values, **preference}),
        dry_run,
        apply,
    )


@cli.group()
def proxy():
    """输出 Shell 代理变量，或使用代理运行一个命令。"""


@proxy.command("env")
@click.option(
    "--shell",
    type=click.Choice(["bash", "zsh", "fish", "posix", "powershell", "cmd"]),
)
@click.option("--unset", is_flag=True, help="输出清除语句；不恢复先前的代理变量。")
@click.option("--no-proxy", help="临时覆盖 NO_PROXY。")
@click.option("--format", "fmt", type=click.Choice(["json", "table"]))
@click.pass_context
def proxy_env(ctx, shell, unset, no_proxy, fmt):
    if unset and not shell:
        raise click.UsageError("--unset 需要 --shell。")
    if shell and fmt:
        raise click.UsageError("--shell 与 --format 不能同时使用。")
    result = shell_proxy.environment(ctx.obj["manager"], no_proxy)
    if shell:
        click.echo(shell_proxy.shell_statements(result["variables"], shell, unset))
    else:
        emit(result, fmt or ctx.obj["format"])


@proxy.command("run", context_settings={"ignore_unknown_options": True})
@click.option("--no-proxy", help="临时覆盖 NO_PROXY。")
@click.argument("command", nargs=-1, required=True, type=click.UNPROCESSED)
@click.pass_context
def proxy_run(ctx, command, no_proxy):
    """proxy run -- COMMAND [ARG...]：透传输入、输出和退出码。"""
    ctx.exit(shell_proxy.run(ctx.obj["manager"], command, no_proxy))


@proxy.command("check")
@click.option("--url", default=DEFAULT_TEST_URL, show_default=True, help="探测目标 HTTP(S) URL。")
@click.option("--timeout", type=click.FloatRange(0.5, 30.0), default=5.0, show_default=True)
@click.pass_context
def proxy_check(ctx, url, timeout):
    """经当前运行代理测试目标地址连通性与往返延迟。"""
    result = shell_proxy.check(ctx.obj["manager"], url=url, timeout=timeout)
    emit(result, ctx.obj["format"])
    if not result["ok"]:
        ctx.exit(1)


@cli.group("system-proxy")
def system_proxy_group():
    """管理本机 GNOME、KDE Plasma、macOS 或 Windows 桌面系统代理。"""


@system_proxy_group.command("status")
@click.pass_context
def system_proxy_status(ctx):
    """查看桌面代理是否指向本实例，以及本实例是否负责恢复。"""
    emit(ctx.obj["manager"].system_proxy_status(), ctx.obj["format"])


@system_proxy_group.command("enable")
@click.option("--dry-run", is_flag=True, help="仅输出计划，退出码 10。")
@click.pass_context
def system_proxy_enable(ctx, dry_run):
    """将桌面代理切换到当前运行的内核，保存原设置。"""
    mutate(ctx, "system-proxy.enable", {"enabled": True}, dry_run,
           lambda: ctx.obj["manager"].set_system_proxy(True))


@system_proxy_group.command("disable")
@click.option("--dry-run", is_flag=True, help="仅输出计划，退出码 10。")
@click.pass_context
def system_proxy_disable(ctx, dry_run):
    """解除本实例接管，恢复开启之前的桌面代理。"""
    mutate(ctx, "system-proxy.disable", {"enabled": False}, dry_run,
           lambda: ctx.obj["manager"].set_system_proxy(False))


@cli.group()
def tun():
    """显式管理 Linux 本机 TUN；可能影响 SSH 和网络连接。"""


@tun.command("status")
@click.pass_context
def tun_status(ctx):
    emit(ctx.obj["manager"].tun_status(), ctx.obj["format"])


def tun_options(command):
    command = click.option("--device", help="Linux TUN 设备名。")(command)
    command = click.option("--stack", help="mips / system / gvisor / mixed。")(command)
    command = click.option(
        "--exclude-address", multiple=True, help="排除 IP/CIDR，可重复。"
    )(command)
    command = click.option("--clear-excludes", is_flag=True, help="清空地址排除列表。")(command)
    return command


def tun_arguments(device, stack, exclude_address, clear_excludes):
    if exclude_address and clear_excludes:
        raise click.UsageError("--exclude-address 与 --clear-excludes 不能同时使用。")
    return {"device": device, "stack": stack,
            "exclude_address": [] if clear_excludes else list(exclude_address) or None}


@tun.command("doctor")
@tun_options
@click.pass_context
def tun_doctor(ctx, device, stack, exclude_address, clear_excludes):
    """检查环境和真实内核配置；不启用 TUN，不修改本实例。"""
    result = ctx.obj["manager"].tun_doctor(**tun_arguments(
        device, stack, exclude_address, clear_excludes))
    emit(result, ctx.obj["format"])
    if not result["ok"]:
        ctx.exit(1)


@tun.command("enable")
@tun_options
@click.option("--yes", is_flag=True)
@click.option("--dry-run", is_flag=True)
@click.pass_context
def tun_enable(ctx, device, stack, exclude_address, clear_excludes, yes, dry_run):
    manager = ctx.obj["manager"]
    options = tun_arguments(device, stack, exclude_address, clear_excludes)
    target = manager.tun_options(True, **options)
    if not dry_run and not yes:
        if not is_tty(sys.stdin):
            raise AppError("confirmation_required", "启用 TUN 需要 --yes。", 2,
                           "TUN 可能中断 SSH；确认网络恢复方式后添加 --yes。")
        click.confirm("TUN 需要 CAP_NET_ADMIN，可能中断 SSH；节点不可用时本机可能断网。"
                      "不会自动提权或修改防火墙。继续？", abort=True, err=True)
    mutate(ctx, "tun.enable", target, dry_run, lambda: manager.configure_tun(True, **options))


@tun.command("disable")
@click.option("--dry-run", is_flag=True)
@click.pass_context
def tun_disable(ctx, dry_run):
    mutate(ctx, "tun.disable", {}, dry_run, lambda: ctx.obj["manager"].configure_tun(False))


@cli.group()
def web():
    """可选 Web 管理服务：订阅管理与节点面板共用一个浏览器入口。"""


@web.command("serve")
@click.option("--host", default="0.0.0.0", show_default=True, callback=host_option)
@click.option("--port", default=9091, show_default=True, type=click.IntRange(1, 65535))
@click.pass_context
def web_serve(ctx, host, port):
    """前台运行 Web 管理服务；退出服务不停止 mihomo 内核。"""
    try:
        from aiohttp import web as http

        from .web_server import create_app
    except ModuleNotFoundError as error:
        if error.name == "aiohttp":
            raise AppError(
                "web_missing", "尚未安装 Web 服务依赖。", 3, "pip install 'mihomo-py[web]'。"
            ) from None
        raise
    manager = ctx.obj["manager"]
    settings = manager.store.read()["settings"]
    if port in (settings["controller_port"], settings["proxy_port"]):
        raise AppError("invalid_ports", "Web 服务端口须与管理 API、代理端口不同。", 2)
    http.run_app(
        create_app(manager, host=host, port=port), host=host, port=port, access_log=None,
        print=lambda message: click.echo(message, err=True),
    )


@web.command("start")
@click.option(
    "--host", callback=host_option, help="Web 服务监听 IPv4 地址；省略时跟随管理监听地址。"
)
@click.option("--port", default=9091, show_default=True, type=click.IntRange(1, 65535))
@click.option("--dry-run", is_flag=True)
@click.pass_context
def web_start(ctx, host, port, dry_run):
    """后台启动 Web 管理服务；退出终端后继续运行。"""
    target = {"host": host, "port": port}
    if dry_run:
        emit({"action": "web.start", "target": target, "executed": False}, "json")
        ctx.exit(10)
    emit(ctx.obj["manager"].start_web(host=host, port=port), ctx.obj["format"])


@web.command("stop")
@click.option("--dry-run", is_flag=True)
@click.pass_context
def web_stop(ctx, dry_run):
    """停止后台 Web 管理服务；不影响运行中的 mihomo 内核。"""
    if dry_run:
        emit({"action": "web.stop", "target": {}, "executed": False}, "json")
        ctx.exit(10)
    emit({"stopped": ctx.obj["manager"].stop_web()}, ctx.obj["format"])


@web.command("status")
@click.pass_context
def web_status(ctx):
    """查看后台 Web 管理服务状态（不输出登录密钥）。"""
    manager = ctx.obj["manager"]
    gateway = manager.web_gateway()
    if not gateway:
        emit({"running": False, "pid": None, "listen_host": None, "port": None, "url": None},
             ctx.obj["format"])
        return
    address = "127.0.0.1" if gateway["host"] == "0.0.0.0" else gateway["host"]
    emit(
        {
            "running": True,
            "pid": gateway["pid"],
            "listen_host": gateway["host"],
            "port": gateway["port"],
            "url": f"http://{address}:{gateway['port']}/",
        },
        ctx.obj["format"],
    )


@web.command("secret")
@click.pass_context
def web_secret(ctx):
    """查看 Web/API 登录密钥（敏感信息）；内核未运行时也可使用。"""
    manager = ctx.obj["manager"]
    with manager.store.lock():
        secret = manager.engine.controller_secret()
    emit({"secret": secret}, ctx.obj["format"])


@cli.group()
def core():
    """管理本客户端启动的 mihomo 实例。"""


@core.command("start")
@click.option("--dry-run", is_flag=True)
@click.pass_context
def core_start(ctx, dry_run):
    """使用当前订阅缓存后台启动；已健康运行时不重复启动。"""
    mutate(ctx, "core.start", {}, dry_run, lambda: ctx.obj["manager"].start())


@core.command("run")
@click.option("--with-web", is_flag=True, help="同时托管 Web 管理服务。")
@click.option("--web-host", callback=host_option, help="Web 服务监听 IPv4 地址。")
@click.option("--web-port", default=9091, show_default=True, type=click.IntRange(1, 65535))
@click.option(
    "--auto-update-hours",
    type=click.IntRange(0, 720),
    default=0,
    show_default=True,
    help="定时自动更新当前远程订阅的小时间隔（0 为关闭）。",
)
@click.option(
    "--update-proxy",
    default="auto",
    show_default=True,
    help="自动更新订阅时的拉取方式：direct / core / auto / http(s)://代理。",
)
@click.pass_context
def core_run(ctx, with_web, web_host, web_port, auto_update_hours, update_proxy):
    """前台阻塞托管内核（适用于 systemd、launchd 与 docker run -d）。"""
    code = ctx.obj["manager"].run_foreground(
        with_web=with_web,
        web_host=web_host,
        web_port=web_port,
        auto_update_hours=auto_update_hours,
        update_proxy=update_proxy,
    )
    if code:
        ctx.exit(code)


@core.command("restart")
@click.option("--dry-run", is_flag=True)
@click.pass_context
def core_restart(ctx, dry_run):
    """校验后重启当前实例。"""
    mutate(ctx, "core.restart", {}, dry_run, lambda: ctx.obj["manager"].start(restart=True))


@core.command("stop")
@click.option("--dry-run", is_flag=True)
@click.pass_context
def core_stop(ctx, dry_run):
    """停止本实例；不会按进程名终止其他 mihomo。"""
    mutate(ctx, "core.stop", {}, dry_run, lambda: {"stopped": ctx.obj["manager"].stop()})


@core.command("status")
@click.pass_context
def core_status(ctx):
    """查看进程身份、健康状态、当前订阅和端口。"""
    emit(ctx.obj["manager"].status(), ctx.obj["format"])


@core.command("connections")
@click.option("--limit", type=click.IntRange(1, 500), default=20, show_default=True)
@click.pass_context
def core_connections(ctx, limit):
    """查看当前活跃连接、命中规则与累计上下行流量。"""
    data = Controller(ctx.obj["manager"].engine).connections(limit=limit)
    emit(data, ctx.obj["format"])


@core.command("logs")
@click.option("--lines", type=click.IntRange(1, 10000), default=100, show_default=True)
@click.option("--follow", is_flag=True, help="持续跟踪；JSON 模式逐行输出 NDJSON。")
@click.pass_context
def core_logs(ctx, lines, follow):
    """查看内核日志（可能含订阅内部地址）。Ctrl-C 结束跟踪。"""
    path = ctx.obj["manager"].engine.log_path
    if not path.exists():
        raise AppError("not_found", "尚无内核日志。", 3)
    recent = read_tail_lines(path, lines)
    if not follow:
        if ctx.obj["format"] == "json":
            emit({"lines": [line.rstrip("\r\n") for line in recent]}, "json")
        else:
            click.echo("".join(recent), nl=False)
        return
    with path.open(encoding="utf-8", errors="replace") as stream:
        stream.seek(0, os.SEEK_END)
        while True:
            for line in recent:
                if ctx.obj["format"] == "json":
                    emit({"line": line.rstrip("\r\n")}, "json")
                else:
                    click.echo(line, nl=False)
            recent = stream.readlines()
            if not recent:
                time.sleep(0.2)


@core.command("web")
@click.pass_context
def core_web(ctx):
    """显示运行中面板地址和登录密钥（敏感信息，请勿分享输出）。"""
    emit(ctx.obj["manager"].web(), ctx.obj["format"])


def service_options(command):
    command = click.option("--system", is_flag=True, help="Linux 系统级服务（含 CAP_NET_ADMIN）。")(
        command
    )
    command = click.option("--with-web", is_flag=True, help="服务启动时同时托管 Web 管理入口。")(
        command
    )
    command = click.option("--web-host", callback=host_option, help="Web 监听 IPv4 地址。")(
        command
    )
    command = click.option(
        "--web-port", default=9091, show_default=True, type=click.IntRange(1, 65535)
    )(command)
    command = click.option(
        "--auto-update-hours",
        type=click.IntRange(0, 720),
        default=0,
        show_default=True,
        help="定时更新订阅间隔（小时，0 为关闭）。",
    )(command)
    command = click.option(
        "--update-proxy", default="auto", show_default=True, help="定时更新拉取方式。"
    )(command)
    return command


@cli.group()
def service():
    """生成并管理开机自启系统服务（Linux systemd / macOS launchd）。"""


@service.command("render")
@service_options
@click.pass_context
def service_render(ctx, system, with_web, web_host, web_port, auto_update_hours, update_proxy):
    """预览生成的 systemd unit 或 launchd plist，不修改系统。"""
    manager = ctx.obj["manager"]
    rendered = system_service.render_service(
        manager.store.root,
        system=system,
        binary=manager.engine.binary,
        timeout=manager.engine.timeout,
        with_web=with_web,
        web_host=web_host,
        web_port=web_port,
        auto_update_hours=auto_update_hours,
        update_proxy=update_proxy,
    )
    if ctx.obj["format"] == "table":
        click.echo(rendered["content"], nl=False)
    else:
        emit(rendered, ctx.obj["format"])


@service.command("install")
@service_options
@click.option("--dry-run", is_flag=True)
@click.pass_context
def service_install(
    ctx, system, with_web, web_host, web_port, auto_update_hours, update_proxy, dry_run
):
    """安装并启用开机自启服务。"""
    manager = ctx.obj["manager"]
    kwargs = {
        "system": system,
        "binary": manager.engine.binary,
        "timeout": manager.engine.timeout,
        "with_web": with_web,
        "web_host": web_host,
        "web_port": web_port,
        "auto_update_hours": auto_update_hours,
        "update_proxy": update_proxy,
    }
    target = {
        "scope": "system" if system else "user",
        "path": str(system_service.service_path(system=system)),
        "with_web": with_web,
        "auto_update_hours": auto_update_hours,
    }
    if dry_run:
        emit({"action": "service.install", "target": target, "executed": False}, "json")
        ctx.exit(10)
    emit(system_service.install_service(manager.store.root, **kwargs), ctx.obj["format"])


@service.command("uninstall")
@click.option("--system", is_flag=True, help="卸载 Linux 系统级服务。")
@click.option("--yes", is_flag=True, help="确认停用并移除服务文件。")
@click.option("--dry-run", is_flag=True)
@click.pass_context
def service_uninstall(ctx, system, yes, dry_run):
    """停用并移除开机自启服务。"""
    target = {
        "scope": "system" if system else "user",
        "path": str(system_service.service_path(system=system)),
    }
    if dry_run:
        emit({"action": "service.uninstall", "target": target, "executed": False}, "json")
        ctx.exit(10)
    if not yes:
        if not is_tty(sys.stdin):
            raise AppError("confirmation_required", "卸载服务需要 --yes。", 2)
        click.confirm(f"停用并删除服务文件 {target['path']}？", abort=True, err=True)
    emit(system_service.uninstall_service(system=system), ctx.obj["format"])


@service.command("status")
@click.option("--system", is_flag=True, help="查看 Linux 系统级服务状态。")
@click.pass_context
def service_status_cmd(ctx, system):
    """查看系统服务安装与运行状态。"""
    emit(system_service.service_status(system=system), ctx.obj["format"])


def main():
    _configure_stdio()
    error = None
    try:
        result = cli.main(standalone_mode=False)
        if isinstance(result, int):
            sys.exit(result)
    except AppError as exc:
        error = exc
    except click.ClickException as exc:
        error = AppError("usage_error", exc.format_message(), exc.exit_code)
    except (click.Abort, KeyboardInterrupt):
        error = AppError("interrupted", "操作已取消。", 130)
    except PermissionError:
        error = AppError("permission_denied", "无权限读取或修改所需文件、端口或进程。", 4)
    except OSError as exc:
        # Do not echo raw network exceptions, which can contain a subscription URL.
        error = AppError("io_error", f"本地 IO 操作失败（errno={exc.errno}）。")
    if error:
        # Errors remain structured even when argument parsing failed before context creation.
        click.echo(json.dumps(error.as_dict(), ensure_ascii=False), err=True)
        sys.exit(error.code)
