import json
import os
import subprocess
import sys

import pytest

from mihomo_py.errors import AppError
from mihomo_py.process import process_identity

pytestmark = pytest.mark.skipif(sys.platform != "darwin", reason="Real Darwin kernel APIs")


def test_kernel_identity_is_stable_between_interpreters():
    identity = process_identity(os.getpid())
    result = subprocess.check_output(
        [sys.executable, "-c", "import json; from mihomo_py.process import process_identity; "
         f"print(json.dumps(process_identity({os.getpid()})))"], text=True,
    )
    assert json.loads(result) == identity


def test_clock_adjustment_preserves_running_core_identity(real_core, source, monkeypatch):
    import psutil

    real_core.put_sub("clock", str(source), create=True)
    real_core.use("clock")
    before = real_core.start()
    identity = process_identity(before["pid"])
    created = psutil.Process(before["pid"]).create_time()
    adjustment = psutil._psosx.adjust_proc_create_time
    boot = psutil.boot_time()
    # Simulate psutil's wall-clock view changing without changing the host clock.
    monkeypatch.setattr(psutil._psosx, "adjust_proc_create_time", lambda t: adjustment(t) + 3600)
    monkeypatch.setattr(psutil, "boot_time", lambda: boot + 3600)
    assert psutil.Process(before["pid"]).create_time() == created + 3600
    assert process_identity(before["pid"]) == identity
    assert real_core.status()["healthy"]
    assert real_core.engine.stop()
    assert not real_core.status()["running"]


def test_stale_system_pid_does_not_require_its_command_line(real_core, source):
    import psutil

    from mihomo_py.darwin import birth_identity

    denied_pid = None
    for pid in psutil.pids()[:64]:
        if pid <= 1:
            continue
        try:
            process = psutil.Process(pid)
            birth_identity(pid)
            process.cmdline()
        except psutil.AccessDenied:
            denied_pid = pid
            break
        except (psutil.NoSuchProcess, ProcessLookupError):
            continue
    if denied_pid is None:
        pytest.skip("No protected system process found under this user")
    birth = birth_identity(denied_pid)
    expected = {**birth, "start_ticks": "0", "cmdline": ["old-core"]}
    assert process_identity(denied_pid, expected) is None
    with pytest.raises(AppError) as error:
        process_identity(denied_pid, birth)
    assert error.value.kind == "process_permission_denied"

    real_core.put_sub("stale", str(source), create=True)
    real_core.use("stale")
    real_core.start()
    saved = real_core.engine.record_path.read_text()
    record = json.loads(saved)
    record.update(pid=denied_pid, identity=expected)
    try:
        real_core.engine.record_path.write_text(json.dumps(record))
        assert not real_core.status()["running"]
        assert not real_core.engine.stop()
        assert not real_core.engine.record_path.exists()
        assert psutil.pid_exists(denied_pid)
    finally:
        real_core.engine.record_path.write_text(saved)
