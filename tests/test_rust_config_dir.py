"""aw-server-rust and aw-core keep settings in different folders on Windows."""

import sys
from concurrent.futures import ThreadPoolExecutor, wait
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import platformdirs
import pytest

from aw_qt.config import (
    _read_server_rust_host,
    _read_server_rust_port,
    _with_profile_env,
    config_folder,
    dashboard_auth,
)
from aw_qt.manager import Manager, Module
from aw_qt.trayicon import TrayIcon

SETTINGS = 'address = "{}"\nport = {}\n[auth]\napi_key = "{}"\n'


@pytest.fixture
def local_appdata(tmp_path, monkeypatch):
    """platformdirs as on Windows: a folder for the author unless told not to."""

    def windows_dir(appname, appauthor=None, *args, **kwargs):
        author = [] if appauthor is False else [appauthor or appname]
        return str(tmp_path.joinpath(*author, appname))

    for kind in ("config", "data", "cache"):
        monkeypatch.setattr(platformdirs, f"user_{kind}_dir", windows_dir)
    monkeypatch.setattr(sys, "platform", "win32")
    return tmp_path


def write(folder: Path, filename: str, address: str, port: int, key: str) -> None:
    folder.mkdir(parents=True, exist_ok=True)
    (folder / filename).write_text(SETTINGS.format(address, port, key))


@pytest.mark.parametrize(
    "profile, appname, filename",
    [
        ("default", "activitywatch", "config.toml"),
        ("research", "activitywatch-research", "config.toml"),
        ("research", "activitywatch", "config-research.toml"),
    ],
)
def test_settings_are_read_where_the_server_reads_them(
    local_appdata, profile, appname, filename
):
    write(local_appdata / appname / "aw-server-rust", filename, "::1", 5601, "secret")
    # In aw-core's folder the server ignores them, so aw-qt must, too.
    write(
        local_appdata / appname / appname / "aw-server-rust",
        filename,
        "127.0.0.1",
        5602,
        "unused",
    )

    assert _read_server_rust_port(profile) == 5601
    assert _read_server_rust_host(profile) == "::1"
    assert dashboard_auth(profile, 5601) == ("::1", "secret")


def test_no_empty_folder_is_left_where_the_server_does_not_look(local_appdata):
    assert _read_server_rust_port("default") is None

    assert not list(local_appdata.rglob("aw-server-rust"))


@pytest.fixture
def manager(monkeypatch):
    """Both servers are installed, as in the bundle, and neither is running."""

    def start(module, testing, launch_guard=None):
        process = MagicMock(returncode=None)
        process.terminate.side_effect = lambda: setattr(process, "returncode", 0)
        module._process = process
        module.started = True

    monkeypatch.setattr(Module, "start", start)
    with patch.object(Manager, "discover_modules"):
        manager = Manager()
    manager.modules = [
        Module(name, Path("/bundled") / name, "bundled")
        for name in ("aw-server", "aw-server-rust")
    ]
    return manager


def shown_folder(manager) -> Path:
    return Path(TrayIcon._config_folder(SimpleNamespace(manager=manager)))


@pytest.mark.parametrize("stopped", [False, True], ids=["running", "stopped"])
@pytest.mark.parametrize(
    "server, platform, folder",
    [
        ("aw-server-rust", "win32", "activitywatch"),
        ("aw-server", "win32", "activitywatch/activitywatch"),
        ("aw-server-rust", "linux", "activitywatch/activitywatch"),
    ],
)
def test_open_config_folder_leads_to_the_servers_settings(
    local_appdata, monkeypatch, manager, server, platform, folder, stopped
):
    monkeypatch.setattr(sys, "platform", platform)
    manager.autostart([server])
    if stopped:  # to edit its settings
        assert manager.toggle(manager.resolve(server)) is False

    shown = shown_folder(manager)

    assert shown == local_appdata / folder
    assert shown.is_dir()


def test_open_config_folder_follows_a_change_of_server_in_the_menu(
    local_appdata, manager
):
    python, rust = manager.modules
    manager.autostart(["aw-server"])

    manager.toggle(python)
    manager.toggle(rust)
    manager.toggle(rust)
    assert shown_folder(manager) == local_appdata / "activitywatch"

    # A server that is running counts more than one that was stopped later.
    manager.toggle(python)
    manager.toggle(rust)
    manager.toggle(rust)
    assert shown_folder(manager) == local_appdata / "activitywatch/activitywatch"


def test_open_config_folder_without_a_server(local_appdata, manager):
    manager.autostart([])

    assert shown_folder(manager) == local_appdata / "activitywatch/activitywatch"


def test_config_folder_waits_for_a_lookup_in_another_profile(
    local_appdata, monkeypatch
):
    monkeypatch.setenv("AW_PROFILE", "research")
    with ThreadPoolExecutor(1) as pool:
        with _with_profile_env("default"):
            shown = pool.submit(config_folder, True)
            wait([shown], timeout=0.2)

        assert shown.result(timeout=5) == str(local_appdata / "activitywatch-research")


@pytest.mark.parametrize("entrypoint", ["start", "toggle", "autostart", "restart"])
@pytest.mark.parametrize("failure", ["launch-error", "external-refusal"])
@pytest.mark.parametrize("python_ran", [True, False], ids=["after-python", "first"])
def test_config_folder_after_an_unsuccessful_start(
    local_appdata, monkeypatch, entrypoint, failure, python_ran
):
    with patch.object(Manager, "discover_modules"):
        manager = Manager()
    python, rust = manager.modules = [
        Module(name, Path("/bundled") / name, "bundled")
        for name in ("aw-server", "aw-server-rust")
    ]
    monkeypatch.setattr("subprocess.STARTUPINFO", MagicMock(), raising=False)
    monkeypatch.setattr("subprocess.STARTF_USESHOWWINDOW", 1, raising=False)
    process = MagicMock(returncode=None)
    process.terminate.side_effect = lambda: setattr(process, "returncode", 0)
    with patch.object(Module, "_probe_external_server", return_value=False), patch(
        "subprocess.Popen", return_value=process
    ):
        if python_ran:
            manager.start("aw-server")
            manager.toggle(python)
    assert not python.started
    assert shown_folder(manager) == local_appdata / "activitywatch/activitywatch"

    with patch.object(
        Module, "_probe_external_server", return_value=failure == "external-refusal"
    ), patch.object(
        Module, "_inspect_external_server", return_value=("different datastore", None)
    ), patch(
        "subprocess.Popen", side_effect=OSError("executable missing")
    ):
        rust._external_server_port = 5600
        if entrypoint == "autostart":
            manager.autostart([rust.name])  # Logs launch errors rather than raising.
        else:
            def launch():
                if entrypoint == "start":
                    manager.start(rust.name)
                else:
                    getattr(manager, entrypoint)(rust)

            if failure == "launch-error":
                with pytest.raises(OSError, match="executable missing"):
                    launch()
            else:
                launch()

    assert not rust.started
    if python_ran and failure == "launch-error":
        assert manager.server_name == python.name
        assert shown_folder(manager) == local_appdata / "activitywatch/activitywatch"
    else:
        # The refusal message asks for another port in this server's config.
        assert manager.server_name == rust.name
        assert shown_folder(manager) == local_appdata / "activitywatch"


@pytest.mark.parametrize("cancel", ["superseded", "shutdown", "blocked"])
def test_cancelled_start_keeps_the_last_servers_config_folder(
    local_appdata, manager, cancel
):
    python, rust = manager.modules
    manager.start(python.name)
    manager.toggle(python)
    with manager._notify_lock:
        claim = manager._take_start_locked(rust.name)
        assert claim is not None
        if cancel == "superseded":
            manager._starting.pop(rust.name)
        elif cancel == "shutdown":
            manager._shutting_down = True
        else:
            rust.foreign_server_port = 5600
    manager._spawn_claimed(claim)

    assert not rust.started
    assert manager.server_name == python.name
    assert shown_folder(manager) == local_appdata / "activitywatch/activitywatch"


@pytest.fixture
def fake_info_server():
    """Start a real local HTTP server serving /api/0/info."""
    import json
    import threading
    import urllib.request
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    # Pre-initialize urllib's default opener on the real host OS before
    # local_appdata patches sys.platform = "win32" on Linux.
    if urllib.request._opener is None:
        urllib.request.install_opener(urllib.request.build_opener())

    servers = []

    def _start(payload: dict):
        body = json.dumps(payload).encode()

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                if self.path == "/api/0/info":
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.end_headers()
                    self.wfile.write(body)
                else:
                    self.send_response(404)
                    self.end_headers()

            def log_message(self, format, *args):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        servers.append(server)
        return server

    yield _start
    for server in servers:
        server.shutdown()
        server.server_close()


def _write_device_id(root: Path, server: str, device_id: str) -> None:
    folder = root / server
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "device_id").write_text(device_id)


@pytest.mark.parametrize(
    "configured, datastore_owners, payload, expected_impl, expected_folder",
    [
        (
            "aw-server",
            ["aw-server-rust"],
            {"device_id": "rust-dev-1", "hostname": "my-host"},
            "aw-server-rust",
            "activitywatch",
        ),
        (
            "aw-server-rust",
            ["aw-server"],
            {"device_id": "py-dev-1", "hostname": "my-host"},
            "aw-server",
            "activitywatch/activitywatch",
        ),
        (
            "aw-server-rust",
            [],
            {"device_id": "remote-dev-1", "hostname": "other-host"},
            None,
            "activitywatch/activitywatch",
        ),
        (
            "aw-server-rust",
            ["aw-server", "aw-server-rust"],
            {"device_id": "shared-dev-1", "hostname": "my-host"},
            None,
            "activitywatch/activitywatch",
        ),
    ],
    ids=[
        "python-configured-rust-listening",
        "rust-configured-python-listening",
        "unidentified-no-local-datastore",
        "unidentified-ambiguous-datastore",
    ],
)
def test_adopted_external_server_follows_listener_implementation(
    fake_info_server,
    local_appdata,
    monkeypatch,
    configured,
    datastore_owners,
    payload,
    expected_impl,
    expected_folder,
):
    server = fake_info_server(payload)
    port = server.server_port
    for owner in datastore_owners:
        root = (
            local_appdata / "activitywatch"
            if owner == "aw-server-rust"
            else local_appdata / "activitywatch" / "activitywatch"
        )
        _write_device_id(root, owner, payload["device_id"])

    with patch.object(Manager, "discover_modules"):
        mgr = Manager()
    mgr.modules = [
        Module(name, Path("/bundled") / name, "bundled")
        for name in ("aw-server", "aw-server-rust")
    ]
    monkeypatch.setattr(Module, "_get_server_port", lambda self, testing: port)

    mgr.autostart([configured])
    mod = mgr.resolve(configured)
    assert mod is not None
    assert mod.started
    assert mod.adopted_external_server
    assert mgr.server_name == expected_impl
    assert shown_folder(mgr) == local_appdata / expected_folder

    # Stopping an adopted server detaches without terminating it and retains choice.
    assert mgr.toggle(mod) is False
    assert not mod.started
    assert mgr.server_name == expected_impl
    assert shown_folder(mgr) == local_appdata / expected_folder


def test_adopted_rust_server_non_windows_keeps_platform_folder(
    local_appdata, monkeypatch, fake_info_server
):
    monkeypatch.setattr(sys, "platform", "linux")
    payload = {"device_id": "rust-linux-1", "hostname": "my-host"}
    server = fake_info_server(payload)
    _write_device_id(
        local_appdata / "activitywatch" / "activitywatch",
        "aw-server-rust",
        payload["device_id"],
    )

    with patch.object(Manager, "discover_modules"):
        mgr = Manager()
    mgr.modules = [
        Module(name, Path("/bundled") / name, "bundled")
        for name in ("aw-server", "aw-server-rust")
    ]
    monkeypatch.setattr(
        Module, "_get_server_port", lambda self, testing: server.server_port
    )

    mgr.autostart(["aw-server"])
    assert mgr.server_name == "aw-server-rust"
    assert shown_folder(mgr) == local_appdata / "activitywatch/activitywatch"


def _manager_with_both_servers() -> Manager:
    with patch.object(Manager, "discover_modules"):
        mgr = Manager()
    mgr.modules = [
        Module(name, Path("/bundled") / name, "bundled")
        for name in ("aw-server", "aw-server-rust")
    ]
    return mgr


def test_failed_launch_after_an_unidentified_adoption_keeps_the_default_folder(
    fake_info_server, local_appdata, monkeypatch
):
    # An adopted listener nobody can identify has no config folder of its own,
    # which is not the same as no server having been tried yet.
    server = fake_info_server({"device_id": "remote-dev-1", "hostname": "other-host"})
    mgr = _manager_with_both_servers()
    monkeypatch.setattr(
        Module, "_get_server_port", lambda self, testing: server.server_port
    )
    mgr.autostart(["aw-server"])
    python = mgr.resolve("aw-server")
    assert python.started and python.adopted_external_server
    assert mgr.toggle(python) is False
    assert shown_folder(mgr) == local_appdata / "activitywatch/activitywatch"

    monkeypatch.setattr("subprocess.STARTUPINFO", MagicMock(), raising=False)
    monkeypatch.setattr("subprocess.STARTF_USESHOWWINDOW", 1, raising=False)
    with patch.object(Module, "_probe_external_server", return_value=False), patch(
        "subprocess.Popen", side_effect=OSError("executable missing")
    ):
        with pytest.raises(OSError, match="executable missing"):
            mgr.start("aw-server-rust")

    assert not mgr.resolve("aw-server-rust").started
    assert mgr.server_name is None
    assert shown_folder(mgr) == local_appdata / "activitywatch/activitywatch"


def test_adopted_server_that_stops_answering_keeps_its_config_folder(
    fake_info_server, local_appdata, monkeypatch
):
    # The tray polls is_alive() before it decides to restart; in between, the
    # folder must not flip to the configured server's.
    payload = {"device_id": "rust-dev-1", "hostname": "my-host"}
    server = fake_info_server(payload)
    _write_device_id(local_appdata / "activitywatch", "aw-server-rust", "rust-dev-1")
    mgr = _manager_with_both_servers()
    monkeypatch.setattr(
        Module, "_get_server_port", lambda self, testing: server.server_port
    )
    mgr.autostart(["aw-server"])
    python = mgr.resolve("aw-server")
    assert shown_folder(mgr) == local_appdata / "activitywatch"

    server.shutdown()
    server.server_close()
    python._external_server_probe_cache_at = 0.0
    assert python.is_alive() is False
    assert python.started

    assert mgr.server_name == "aw-server-rust"
    assert shown_folder(mgr) == local_appdata / "activitywatch"

    # Detaching it forgets the adoption; the configured server is shown again.
    python.stop()
    assert python.effective_server_name == "aw-server"


def test_refused_restart_after_a_lapsed_adoption_shows_the_launchers_folder(
    fake_info_server, local_appdata, monkeypatch
):
    # The refusal message asks for another port in the launcher's own config.
    server = fake_info_server({"device_id": "py-dev-1", "hostname": "my-host"})
    _write_device_id(
        local_appdata / "activitywatch" / "activitywatch", "aw-server", "py-dev-1"
    )
    mgr = _manager_with_both_servers()
    monkeypatch.setattr(
        Module, "_get_server_port", lambda self, testing: server.server_port
    )
    mgr.autostart(["aw-server-rust"])
    rust = mgr.resolve("aw-server-rust")
    assert mgr.server_name == "aw-server"

    server.shutdown()
    server.server_close()
    rust._external_server_probe_cache_at = 0.0
    assert rust.is_alive() is False

    with patch.object(Module, "_probe_external_server", return_value=True), patch.object(
        Module, "_inspect_external_server", return_value=("different datastore", None)
    ):
        mgr.start("aw-server-rust")

    assert rust.foreign_server_port is not None
    assert mgr.server_name == "aw-server-rust"
    assert shown_folder(mgr) == local_appdata / "activitywatch"


def test_overlapping_start_does_not_clobber_adopted_server_impl(
    local_appdata, monkeypatch
):
    """A stale overlapping Module.start() must not wipe the admitted thread's adopted impl."""
    import threading
    from contextlib import contextmanager
    import aw_qt.manager as manager_mod

    mod = Module("aw-server", Path("/fake/aw-server"), "bundled")
    monkeypatch.setattr(Module, "_probe_external_server", lambda self, testing, timeout=1.0: True)
    mod._external_server_port = 5600

    stale_in_identity = threading.Event()
    release_stale = threading.Event()
    identity_calls = 0

    def fake_listener_identity(port: int):
        nonlocal identity_calls
        identity_calls += 1
        if identity_calls == 2:
            # Stale worker has entered _refusal_reason / _inspect_external_server.
            stale_in_identity.set()
            assert release_stale.wait(timeout=5.0)
        return ("rust-device-id", "localhost")

    monkeypatch.setattr(manager_mod, "_listener_identity", fake_listener_identity)
    monkeypatch.setattr(
        manager_mod,
        "_own_device_id_owners",
        lambda testing: {"rust-device-id": {"aw-server-rust"}},
    )

    @contextmanager
    def stale_guard():
        yield False

    stale_thread = threading.Thread(
        target=mod.start, args=(False, stale_guard), daemon=True
    )

    @contextmanager
    def admitted_guard():
        # Start the stale worker right before the admitted thread commits adoption.
        stale_thread.start()
        assert stale_in_identity.wait(timeout=5.0)
        yield True

    try:
        mod.start(False, admitted_guard)
    finally:
        release_stale.set()
        stale_thread.join(timeout=5.0)

    assert mod.started is True
    assert mod.effective_server_name == "aw-server-rust"
