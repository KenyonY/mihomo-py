import json
import os
import plistlib
import signal
import subprocess
import sys
import time

import pytest

from mihomo_py.bundle import core_path
from mihomo_py.engine import rotate_live_log
from mihomo_py.errors import AppError
from mihomo_py.service import render_service


def test_rotate_live_log_copies_and_truncates(tmp_path):
    log = tmp_path / "core.log"
    fd = os.open(log, os.O_CREAT | os.O_WRONLY | os.O_APPEND, 0o600)
    try:
        os.write(fd, b"x" * 2048)
        rotate_live_log(log, max_bytes=1024)
        backup = tmp_path / "core.log.1"
        assert backup.exists() and backup.stat().st_size == 2048
        assert log.stat().st_size == 0
        os.write(fd, b"after-rotate\n")
    finally:
        os.close(fd)
    assert log.read_text() == "after-rotate\n"


def test_service_render_linux_user_system_and_macos_plist(tmp_path):
    data_dir = tmp_path / "my dir"
    linux_user = render_service(
        data_dir,
        system=False,
        platform_name="linux",
        with_web=True,
        web_port=19091,
        auto_update_hours=12,
        update_proxy="core",
    )
    assert linux_user["manager"] == "systemd"
    assert "WantedBy=default.target" in linux_user["content"]
    assert "--with-web" in linux_user["content"]
    assert "--auto-update-hours 12" in linux_user["content"]
    assert "AmbientCapabilities=CAP_NET_ADMIN" not in linux_user["content"]

    linux_system = render_service(
        data_dir, system=True, platform_name="linux", user="proxyuser"
    )
    assert linux_system["scope"] == "system"
    assert linux_system["path"] == "/etc/systemd/system/mihomo-py.service"
    assert "User=proxyuser" in linux_system["content"]
    assert "AmbientCapabilities=CAP_NET_ADMIN" in linux_system["content"]
    assert "WantedBy=multi-user.target" in linux_system["content"]

    mac = render_service(
        data_dir, platform_name="darwin", with_web=True, auto_update_hours=6
    )
    assert mac["manager"] == "launchd"
    parsed = plistlib.loads(mac["content"].encode("utf-8"))
    assert parsed["Label"] == "io.github.mihomo-py.core"
    assert parsed["RunAtLoad"] is True
    assert parsed["KeepAlive"] == {"SuccessfulExit": False}
    assert "core" in parsed["ProgramArguments"] and "run" in parsed["ProgramArguments"]
    assert "--with-web" in parsed["ProgramArguments"]

    with pytest.raises(AppError) as exc:
        render_service(data_dir, system=True, platform_name="darwin")
    assert exc.value.code == 2


def test_service_cli_render_and_dry_run(command):
    rendered = json.loads(command("service", "render", "--with-web").stdout)
    assert rendered["content"] and rendered["path"]

    dry_install = command("service", "install", "--with-web", "--dry-run", expected=10)
    assert json.loads(dry_install.stdout)["action"] == "service.install"

    dry_uninstall = command("service", "uninstall", "--dry-run", expected=10)
    assert json.loads(dry_uninstall.stdout)["action"] == "service.uninstall"


@pytest.mark.integration
def test_real_core_run_sigterm_graceful_shutdown(real_core, command, source):
    command("sub", "add", "work", str(source))
    command("sub", "use", "work")

    proc = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "mihomo_py",
            "--data-dir",
            str(real_core.store.root),
            "--core-binary",
            os.environ.get("MIHOMO_TEST_BINARY", str(core_path())),
            "core",
            "run",
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        deadline = time.monotonic() + 15
        healthy = False
        while time.monotonic() < deadline and proc.poll() is None:
            if real_core.status()["healthy"]:
                healthy = True
                break
            time.sleep(0.1)
        assert healthy, proc.stderr.read() if proc.poll() is not None else "core run not healthy"

        proc.send_signal(signal.SIGTERM)
        stdout, stderr = proc.communicate(timeout=15)
        assert proc.returncode == 0, (stdout, stderr)
        assert not real_core.status()["running"]
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()


@pytest.mark.integration
def test_real_core_run_exits_nonzero_when_core_dies(real_core, command, source):
    command("sub", "add", "work", str(source))
    command("sub", "use", "work")

    proc = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "mihomo_py",
            "--data-dir",
            str(real_core.store.root),
            "--core-binary",
            os.environ.get("MIHOMO_TEST_BINARY", str(core_path())),
            "core",
            "run",
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        deadline = time.monotonic() + 15
        pid = None
        while time.monotonic() < deadline and proc.poll() is None:
            status = real_core.status()
            if status["healthy"]:
                pid = status["pid"]
                break
            time.sleep(0.1)
        assert pid is not None
        os.kill(pid, signal.SIGKILL)
        _, stderr = proc.communicate(timeout=15)
        assert proc.returncode == 1
        assert "exited unexpectedly" in stderr
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()
