"""System service rendering and lifecycle management for Linux systemd and macOS launchd."""

import getpass
import os
import plistlib
import shutil
import subprocess
import sys
from pathlib import Path, PurePosixPath

from .config import normalize_proxy_url
from .errors import AppError, Message
from .store import atomic_write

SYSTEMD_UNIT_NAME = "mihomo-py.service"
LAUNCHD_LABEL = "io.github.mihomo-py.core"


def _systemd_quote(arg: str) -> str:
    escaped = arg.replace("\\", "\\\\").replace('"', '\\"').replace("%", "%%")
    if any(ch.isspace() or ch in '"\'$;' for ch in arg):
        return f'"{escaped}"'
    return escaped


def build_exec_args(
    data_dir: Path,
    *,
    binary: str | None = None,
    timeout: int = 20,
    with_web: bool = False,
    web_host: str | None = None,
    web_port: int = 9091,
    auto_update_hours: int = 0,
    update_proxy: str = "auto",
    python_executable: str | None = None,
) -> list[str]:
    update_proxy = normalize_proxy_url(update_proxy)
    args = [
        python_executable or sys.executable,
        "-m",
        "mihomo_py",
        "--data-dir",
        str(Path(data_dir).expanduser().resolve()),
        "--timeout",
        str(timeout),
    ]
    if binary:
        resolved_binary = (
            str(Path(binary).expanduser().resolve())
            if os.sep in str(binary) or str(binary).startswith((".", "~"))
            else str(binary)
        )
        args.extend(["--core-binary", resolved_binary])
    args.extend(["core", "run"])
    if with_web:
        args.append("--with-web")
        if web_host:
            args.extend(["--web-host", web_host])
        args.extend(["--web-port", str(web_port)])
    if auto_update_hours > 0:
        args.extend(
            [
                "--auto-update-hours",
                str(auto_update_hours),
                "--update-proxy",
                update_proxy,
            ]
        )
    return args


def render_systemd_unit(
    data_dir: Path,
    *,
    system: bool = False,
    user: str | None = None,
    binary: str | None = None,
    timeout: int = 20,
    with_web: bool = False,
    web_host: str | None = None,
    web_port: int = 9091,
    auto_update_hours: int = 0,
    update_proxy: str = "auto",
    python_executable: str | None = None,
) -> str:
    args = build_exec_args(
        data_dir,
        binary=binary,
        timeout=timeout,
        with_web=with_web,
        web_host=web_host,
        web_port=web_port,
        auto_update_hours=auto_update_hours,
        update_proxy=update_proxy,
        python_executable=python_executable,
    )
    exec_start = " ".join(_systemd_quote(part) for part in args)
    lines = [
        "[Unit]",
        "Description=mihomo-py managed proxy core",
        "After=network-online.target",
        "Wants=network-online.target",
        "",
        "[Service]",
        "Type=simple",
        f"ExecStart={exec_start}",
        "Restart=on-failure",
        "RestartSec=5",
        "TimeoutStopSec=25",
        "KillMode=process",
    ]
    if system:
        service_user = user or getpass.getuser()
        lines.extend(
            [
                f"User={service_user}",
                "AmbientCapabilities=CAP_NET_ADMIN",
                "CapabilityBoundingSet=CAP_NET_ADMIN",
            ]
        )
    lines.extend(
        [
            "",
            "[Install]",
            f"WantedBy={'multi-user.target' if system else 'default.target'}",
            "",
        ]
    )
    return "\n".join(lines)


def render_launchd_plist(
    data_dir: Path,
    *,
    binary: str | None = None,
    timeout: int = 20,
    with_web: bool = False,
    web_host: str | None = None,
    web_port: int = 9091,
    auto_update_hours: int = 0,
    update_proxy: str = "auto",
    python_executable: str | None = None,
) -> str:
    resolved = Path(data_dir).expanduser().resolve()
    args = build_exec_args(
        resolved,
        binary=binary,
        timeout=timeout,
        with_web=with_web,
        web_host=web_host,
        web_port=web_port,
        auto_update_hours=auto_update_hours,
        update_proxy=update_proxy,
        python_executable=python_executable,
    )
    payload = {
        "Label": LAUNCHD_LABEL,
        "ProgramArguments": args,
        "RunAtLoad": True,
        "KeepAlive": {"SuccessfulExit": False},
        "StandardOutPath": str(resolved / "service.log"),
        "StandardErrorPath": str(resolved / "service.log"),
    }
    return plistlib.dumps(payload, fmt=plistlib.FMT_XML, sort_keys=False).decode("utf-8")


def service_path(*, system: bool = False, platform_name: str | None = None) -> Path | PurePosixPath:
    plat = platform_name or sys.platform
    if plat == "linux":
        if system:
            path_cls = PurePosixPath if sys.platform == "win32" else Path
            return path_cls("/etc/systemd/system") / SYSTEMD_UNIT_NAME
        config_home = os.environ.get("XDG_CONFIG_HOME")
        base = Path(config_home) if config_home and Path(config_home).is_absolute() else (
            Path.home() / ".config"
        )
        return base / "systemd" / "user" / SYSTEMD_UNIT_NAME
    if plat == "darwin":
        if system:
            raise AppError(
                "unsupported_platform",
                "macOS 仅支持用户级 LaunchAgent，不支持 --system。",
                2,
            )
        return Path.home() / "Library" / "LaunchAgents" / f"{LAUNCHD_LABEL}.plist"
    raise AppError(
        "unsupported_platform",
        Message("当前平台不支持系统服务管理：{platform}。", platform=plat),
        2,
    )


def render_service(
    data_dir: Path,
    *,
    system: bool = False,
    platform_name: str | None = None,
    **kwargs,
) -> dict:
    plat = platform_name or sys.platform
    path = service_path(system=system, platform_name=plat)
    if plat == "linux":
        content = render_systemd_unit(data_dir, system=system, **kwargs)
        manager_kind = "systemd"
    else:
        content = render_launchd_plist(data_dir, **kwargs)
        manager_kind = "launchd"
    return {
        "platform": plat,
        "manager": manager_kind,
        "scope": "system" if system else "user",
        "path": str(path),
        "content": content,
    }


def _run_tool(command: list[str], *, check: bool = True) -> subprocess.CompletedProcess:
    if not shutil.which(command[0]):
        raise AppError(
            "service_tool_missing",
            Message("找不到系统服务管理工具：{tool}。", tool=command[0]),
            3,
        )
    result = subprocess.run(command, capture_output=True, text=True)
    if check and result.returncode != 0:
        detail = (result.stderr or result.stdout or "").strip().splitlines()
        reason = detail[-1] if detail else f"exit={result.returncode}"
        raise AppError(
            "service_command_failed",
            Message("系统服务命令执行失败：{reason}", reason=reason),
            1,
        )
    return result


def install_service(data_dir: Path, *, system: bool = False, **kwargs) -> dict:
    rendered = render_service(data_dir, system=system, **kwargs)
    path = Path(rendered["path"])
    path.parent.mkdir(parents=True, exist_ok=True)
    atomic_write(path, rendered["content"])
    if rendered["manager"] == "systemd" and system:
        try:
            path.chmod(0o644)
        except OSError:
            pass
    if rendered["manager"] == "systemd":
        prefix = ["systemctl"] if system else ["systemctl", "--user"]
        _run_tool([*prefix, "daemon-reload"])
        _run_tool([*prefix, "enable", "--now", SYSTEMD_UNIT_NAME])
    else:
        domain = f"gui/{os.getuid()}"
        _run_tool(["launchctl", "bootout", domain, str(path)], check=False)
        _run_tool(["launchctl", "bootstrap", domain, str(path)])
    return {**rendered, "installed": True}


def uninstall_service(*, system: bool = False) -> dict:
    path = service_path(system=system)
    if sys.platform == "linux":
        prefix = ["systemctl"] if system else ["systemctl", "--user"]
        if shutil.which("systemctl"):
            _run_tool([*prefix, "disable", "--now", SYSTEMD_UNIT_NAME], check=False)
            path.unlink(missing_ok=True)
            _run_tool([*prefix, "daemon-reload"], check=False)
        else:
            path.unlink(missing_ok=True)
    elif sys.platform == "darwin":
        if shutil.which("launchctl"):
            domain = f"gui/{os.getuid()}"
            _run_tool(["launchctl", "bootout", domain, str(path)], check=False)
        path.unlink(missing_ok=True)
    return {"path": str(path), "scope": "system" if system else "user", "uninstalled": True}


def service_status(*, system: bool = False) -> dict:
    path = service_path(system=system)
    installed = path.is_file()
    active = False
    enabled = False
    if sys.platform == "linux" and shutil.which("systemctl"):
        prefix = ["systemctl"] if system else ["systemctl", "--user"]
        active = _run_tool([*prefix, "is-active", SYSTEMD_UNIT_NAME], check=False).returncode == 0
        enabled = _run_tool([*prefix, "is-enabled", SYSTEMD_UNIT_NAME], check=False).returncode == 0
    elif sys.platform == "darwin" and shutil.which("launchctl"):
        domain = f"gui/{os.getuid()}/{LAUNCHD_LABEL}"
        active = _run_tool(["launchctl", "print", domain], check=False).returncode == 0
        enabled = installed
    return {
        "platform": sys.platform,
        "scope": "system" if system else "user",
        "path": str(path),
        "installed": installed,
        "enabled": enabled,
        "active": active,
    }
