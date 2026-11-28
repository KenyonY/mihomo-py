import subprocess
import sys
from types import SimpleNamespace

import pytest

from mihomo_py.errors import AppError
from mihomo_py.process import process_identity, require_process_api, stop_process
from mihomo_py.tun import serialized


def test_invalid_pid_cannot_resolve_to_the_current_process():
    for pid in (None, 0, 1, -1, "123"):
        assert process_identity(pid) is None


def test_non_linux_tun_state_is_rejected_before_network_lock(monkeypatch):
    monkeypatch.setattr(sys, "platform", "darwin")
    engine = SimpleNamespace(record=lambda: {"settings": {"tun": {"enabled": True}}})

    @serialized
    def operation(engine):
        pytest.fail("Linux TUN operation must not execute on macOS")

    with pytest.raises(AppError) as error:
        operation(engine)
    assert error.value.kind == "tun_unsupported_platform"


@pytest.mark.parametrize("ignore_term", [False, True])
def test_real_process_identity_mismatch_and_termination(ignore_term):
    require_process_api()
    script = (
        "import signal, time; "
        + ("signal.signal(signal.SIGTERM, signal.SIG_IGN); " if ignore_term else "")
        + "print('ready', flush=True); time.sleep(60)"
    )
    child = subprocess.Popen([sys.executable, "-c", script], stdout=subprocess.PIPE, text=True)
    try:
        assert child.stdout.readline().strip() == "ready"
        identity = process_identity(child.pid)
        # macOS framework Python replaces argv[0] with its framework executable.
        assert identity and identity["cmdline"][-2:] == ["-c", script]
        wrong = {**identity, "start_ticks": "0"}
        error = AppError("stop_failed", "Timed out")
        assert not stop_process(child.pid, lambda current: current == wrong, error=error)
        assert child.poll() is None
        assert stop_process(child.pid, lambda current: current == identity, error=error)
        child.wait(timeout=3)
        assert process_identity(child.pid) is None
        assert not stop_process(child.pid, lambda current: current == identity, error=error)
    finally:
        if child.poll() is None:
            child.kill()
        child.wait(timeout=3)
        child.stdout.close()
