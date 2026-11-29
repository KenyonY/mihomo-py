import json
from pathlib import Path

import pytest

from mihomo_py.controller import Controller
from mihomo_py.errors import AppError
from mihomo_py.manager import Manager
from mihomo_py.store import Store


def seed(root):
    store = Store(root)
    state = store.read()
    state["subs"] = {
        "work": {
            "source": "https://example.com/subscribe?token=PRIVATE&name=中文",
            "content": "rules: ['MATCH,DIRECT']\n",
            "updated_at": "2026-01-01T00:00:00+00:00",
        }
    }
    store.save(state)
    return store


def test_full_sources_and_legacy_reads_do_not_write(command, tmp_path):
    store = seed(tmp_path / "home")
    before = (store.root / "state.json").read_bytes()
    source = store.read()["subs"]["work"]["source"]
    assert "PRIVATE" not in command("sub", "list").stdout
    assert json.loads(command("sub", "list", "--full-source").stdout)[0]["source"] == source
    detail = json.loads(command("sub", "show", "work").stdout)
    assert detail == {
        "name": "work", "source": source, "selected": False, "running": False,
        "updated_at": "2026-01-01T00:00:00+00:00",
    }
    assert source in command("--format", "table", "sub", "show", "work").stdout
    assert source in command("--format", "table", "sub", "list", "--full-source").stdout
    command("sub", "show", expected=3)
    command("sub", "show", "missing", expected=3)
    assert (store.root / "state.json").read_bytes() == before
    command("sub", "use", "work")
    assert json.loads(command("sub", "show").stdout)["name"] == "work"
    result = command("sub", "show", "", expected=3)
    assert not result.stdout
    assert "PRIVATE" not in result.stderr


def test_rename_legacy_offline_preserves_cache_and_noop(command, tmp_path):
    store = seed(tmp_path / "home")
    manager = Manager(store.root)
    command("sub", "use", "work")
    original = store.read()["subs"]["work"]
    directory = manager.engine.data_dir(original["cache_key"])
    (directory / "provider.yaml").write_text("saved provider")
    command("--core-binary", "missing-core", "sub", "set", "work", "--rename", "办公室")
    state = store.read()
    assert state["selected"] == "办公室"
    assert state["subs"]["办公室"] == original
    assert manager.engine.data_path(state["subs"]["办公室"]["cache_key"]) == directory
    assert (directory / "provider.yaml").read_text() == "saved provider"
    before = (store.root / "state.json").read_bytes()
    command("sub", "set", "办公室", "--rename", "办公室")
    assert (store.root / "state.json").read_bytes() == before
    assert not manager.status()["running"]


@pytest.mark.parametrize("arguments,code", [
    (["work"], 2),
    (["work", "--rename", ""], 2),
    (["work", "--rename", "../bad"], 2),
    (["missing", "--rename", "new"], 3),
])
def test_edit_errors(command, tmp_path, arguments, code):
    store = seed(tmp_path / "home")
    before = (store.root / "state.json").read_bytes()
    result = command("sub", "set", *arguments, expected=code)
    assert json.loads(result.stderr)["error"]
    assert not result.stdout
    assert (store.root / "state.json").read_bytes() == before


def test_rename_dry_run_does_not_read_or_create_instance(command, tmp_path):
    result = command("sub", "set", "work", "-", "--rename", "new", "--dry-run",
                     input="https://example.com/PRIVATE\n", expected=10)
    assert json.loads(result.stdout)["target"]["rename"] == "new"
    assert "PRIVATE" not in result.stdout
    assert not (tmp_path / "home").exists()


@pytest.mark.integration
def test_live_rename_preserves_nodes_providers_and_reused_name(real_core, source, http_source):
    http_source["content"] = (
        b"proxies: []\nproxy-groups: [{name: pick, type: select, proxies: [DIRECT, REJECT]}]\n"
        b"rules: ['MATCH,DIRECT']\n"
    )
    real_core.put_sub("work", http_source["url"], create=True)
    real_core.put_sub("backup", str(source), create=True)
    real_core.use("work")
    before = real_core.start()
    Controller(real_core.engine).select("pick", "REJECT")
    record = real_core.engine.record()
    directory = Path(record["data_dir"])
    (directory / "provider.yaml").write_text("cached provider")
    old_sub = real_core.store.read()["subs"]["work"]
    count = len(http_source["requests"])
    real_core.edit_sub("work", rename="office")
    state = real_core.store.read()
    assert list(state["subs"]) == ["office", "backup"]
    assert state["subs"]["office"] == old_sub
    assert state["selected"] == "office"
    assert real_core.show_sub("office")["running"]
    assert real_core.status()["pid"] != before["pid"]
    assert real_core.status()["healthy"]
    assert real_core.engine.record()["data_dir"] == str(directory)
    assert Controller(real_core.engine).proxies()["pick"]["now"] == "REJECT"
    assert (directory / "provider.yaml").read_text() == "cached provider"
    assert len(http_source["requests"]) == count
    real_core.put_sub("work", str(source), create=True)
    assert real_core.store.read()["subs"]["work"]["cache_key"] != old_sub["cache_key"]
    real_core.start(restart=True)
    assert real_core.engine.record()["data_dir"] == str(directory)
    # Changing the controller secret also uses the stable cache directory.
    real_core.set_secret("another-secret")
    assert real_core.engine.record()["data_dir"] == str(directory)
    assert Controller(real_core.engine).proxies()["pick"]["now"] == "REJECT"


@pytest.mark.integration
def test_combined_edit_and_conflict_before_download(real_core, command, source, http_source):
    real_core.put_sub("work", str(source), create=True)
    real_core.put_sub("other", str(source), create=True)
    key = real_core.store.read()["subs"]["work"]["cache_key"]
    result = command("sub", "set", "work", "-", "--rename", "office",
                     input=http_source["url"] + "\n")
    assert "PRIVATE" not in result.stdout
    sub = real_core.store.read()["subs"]["office"]
    assert sub["source"] == http_source["url"] and sub["cache_key"] == key
    before = real_core.store.read()
    requests = len(http_source["requests"])
    command("sub", "set", "office", http_source["url"], "--rename", "other", expected=5)
    assert real_core.store.read() == before
    assert len(http_source["requests"]) == requests


@pytest.mark.integration
@pytest.mark.parametrize("failure", ["download", "validation", "launch", "save"])
def test_combined_edit_failure_rolls_back(real_core, source, http_source, monkeypatch, failure):
    real_core.put_sub("work", str(source), create=True)
    real_core.use("work")
    real_core.start()
    before = real_core.store.read()
    record = real_core.engine.record()
    if failure == "download":
        http_source["status"] = 503
    elif failure == "validation":
        http_source["content"] = b"proxies: [{name: bad, type: invalid}]\n"
    elif failure == "launch":
        launch = real_core.engine.launch
        calls = []

        def fail_once(*args, **kwargs):
            calls.append(args)
            if len(calls) == 1:
                raise AppError("start_failed", "Injected failure")
            return launch(*args, **kwargs)

        monkeypatch.setattr(real_core.engine, "launch", fail_once)
    else:
        def fail_save(_):
            raise OSError("Injected save failure")

        monkeypatch.setattr(real_core.store, "save", fail_save)
    with pytest.raises((AppError, OSError)):
        real_core.edit_sub("work", source=http_source["url"], rename="office")
    assert real_core.store.read() == before
    assert real_core.status()["healthy"]
    assert real_core.engine.record()["subscription"] == "work"
    assert real_core.engine.record()["data_dir"] == record["data_dir"]


@pytest.mark.integration
def test_edit_only_affects_target_even_when_selection_differs(real_core, source):
    for name in ("running", "selected", "other"):
        real_core.put_sub(name, str(source), create=True)
    real_core.use("running")
    started = real_core.start()
    state = real_core.store.read()
    state["selected"] = "selected"
    state["settings"]["mode"] = "direct"
    real_core.store.save(state)
    real_core.edit_sub("selected", rename="saved")
    real_core.put_sub("other", str(source))
    assert real_core.status()["pid"] == started["pid"]
    real_core.edit_sub("running", rename="active")
    status = real_core.status()
    assert status["selected"] == "saved"
    assert status["running_subscription"] == "active"
    assert status["running_settings"]["mode"] == started["running_settings"]["mode"]
    assert status["healthy"]


@pytest.mark.integration
@pytest.mark.parametrize("failure", ["validation", "save"])
def test_failed_creation_discards_only_new_cache(real_core, source, monkeypatch, failure):
    real_core.put_sub("existing", str(source), create=True)
    before = real_core.store.read()
    root = real_core.store.root / "core-data"
    historical = root / "historical-geo-variant"
    historical.mkdir()
    (historical / "provider.yaml").write_text("keep")
    directories = set(root.iterdir())
    if failure == "validation":
        source.write_text("proxies: [{name: bad, type: invalid}]\n")
    else:
        def fail_save(_):
            raise OSError("Injected save failure")

        monkeypatch.setattr(real_core.store, "save", fail_save)
    for _ in range(2):
        with pytest.raises((AppError, OSError)):
            real_core.put_sub("new", str(source), create=True)
        assert real_core.store.read() == before
        assert set(root.iterdir()) == directories
        assert (historical / "provider.yaml").read_text() == "keep"
    if failure == "validation":
        assert real_core.engine.root.joinpath("validation.log").exists()


@pytest.mark.parametrize("ending", ["\n", "\r\n"])
def test_stdin_preserves_local_filename(command, real_core, source, ending):
    special = source.with_name(source.name + " ")
    special.write_text(source.read_text() + "log-level: warning\n")
    command("sub", "add", "work", str(source))
    command("sub", "set", "work", "-", input=str(special) + ending)
    sub = real_core.store.read()["subs"]["work"]
    assert sub["source"] == str(special)
    assert sub["content"] == special.read_text()


@pytest.mark.parametrize("character", [" ", "\t", "\n", "\x7f"])
def test_invalid_url_errors_never_echo_credentials(command, tmp_path, character):
    seed(tmp_path / "home")
    result = command("sub", "set", "work",
                     f"http://127.0.0.1/example?token=PUBLIC_DEMO{character}marker", expected=2)
    assert json.loads(result.stderr)["error"] == "invalid_source"
    assert not result.stdout
    assert "PUBLIC_DEMO" not in result.stderr and "Traceback" not in result.stderr


def test_http_protocol_error_is_sanitized(command, real_core, source, http_source):
    command("sub", "add", "work", str(source))
    before = real_core.store.read()
    http_source["raw_response"] = b"PUBLIC_DEMO invalid status line\r\n\r\n"
    result = command("sub", "set", "work", http_source["url"], expected=1)
    assert json.loads(result.stderr)["error"] == "source_unavailable"
    assert not result.stdout
    assert "PUBLIC_DEMO" not in result.stderr and "Traceback" not in result.stderr
    assert real_core.store.read() == before


@pytest.mark.integration
@pytest.mark.parametrize("committed", [False, True])
def test_rename_interrupt_respects_state_commit_point(real_core, source, monkeypatch, committed):
    real_core.put_sub("work", str(source), create=True)
    real_core.use("work")
    real_core.start()
    before = real_core.store.read()
    directory = real_core.engine.record()["data_dir"]
    save = real_core.store.save

    def interrupt(state):
        if committed:
            save(state)
        raise KeyboardInterrupt

    monkeypatch.setattr(real_core.store, "save", interrupt)
    with pytest.raises(KeyboardInterrupt):
        real_core.edit_sub("work", rename="office")
    expected = "office" if committed else "work"
    assert real_core.status()["selected"] == expected
    assert real_core.status()["running_subscription"] == expected
    assert real_core.status()["healthy"]
    assert real_core.engine.record()["data_dir"] == directory
    if not committed:
        assert real_core.store.read() == before


@pytest.mark.integration
@pytest.mark.parametrize("rollback", [False, True])
def test_secret_change_retains_cache_if_core_exits_between_observations(
    real_core, source, monkeypatch, rollback,
):
    real_core.put_sub("work", str(source), create=True)
    real_core.use("work")
    real_core.start()
    real_core.edit_sub("work", rename="office")
    original = real_core.engine.record()
    replace = real_core.engine.replace_runtime

    def exit_before_replace(*args, **kwargs):
        real_core.engine.stop()
        return replace(*args, **kwargs)

    monkeypatch.setattr(real_core.engine, "replace_runtime", exit_before_replace)
    if rollback:
        from mihomo_py import manager as module

        def fail_secret(*_):
            raise OSError("Injected secret save failure")

        monkeypatch.setattr(module, "atomic_write", fail_secret)
        with pytest.raises(OSError):
            real_core.set_secret("new-secret")
        assert real_core.engine.record()["secret"] == original["secret"]
    else:
        real_core.set_secret("new-secret")
        assert real_core.engine.record()["secret"] == "new-secret"
    assert real_core.engine.record()["data_dir"] == original["data_dir"]
    assert real_core.status()["healthy"]
