"""aw-qt must not adopt a server that serves another datastore.

On a multiuser machine, user B's aw-qt finds user A's server on the shared
default port. Adopting it sends B's watcher data into A's database
(ActivityWatch/activitywatch#75). The listener's ``/api/0/info`` device_id
identifies its datastore, so a mismatch with B's own datastore is refused.
"""

import json
import socket
import threading
from contextlib import nullcontext
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from types import SimpleNamespace
from typing import Optional
from unittest.mock import patch

import aw_core.dirs
import pytest
from aw_core.config import _comment_out_toml

from aw_qt.config import _read_server_port, _with_profile_env
from aw_qt.manager import Manager, Module, NOTIFY_MODULE, _local_server_device_ids
from aw_qt.trayicon import TrayIcon


class _InfoHandler(BaseHTTPRequestHandler):
    device_id: Optional[str] = None
    hostname = "host"
    on_info = None  # called before answering
    body: Optional[bytes] = None  # sent as is instead of the info object

    def do_GET(self):
        if self.path != "/api/0/info":
            self.send_response(404)
            self.end_headers()
            return
        if _InfoHandler.on_info:
            _InfoHandler.on_info()
        info = {"hostname": self.hostname, "version": "v0.14.1", "testing": False}
        if self.device_id is not None:
            info["device_id"] = self.device_id
        body = self.body or json.dumps(info).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


@pytest.fixture
def info_server():
    server = HTTPServer(("127.0.0.1", 0), _InfoHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield server
    server.shutdown()
    _InfoHandler.device_id = None
    _InfoHandler.hostname = "host"
    _InfoHandler.on_info = None
    _InfoHandler.body = None


@pytest.fixture(autouse=True)
def _default_profile(monkeypatch):
    monkeypatch.delenv("AW_PROFILE", raising=False)


def _write_device_id(root: Path, appname: str, server: str, device_id: str) -> None:
    path = root / "data" / appname / server / "device_id"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(device_id)


def _start_server_module(port: int) -> tuple[Module, object]:
    mod = Module("aw-server-rust", Path("/nonexistent/aw-server-rust"), "system")
    with (
        patch.object(mod, "_get_server_port", return_value=port),
        patch("subprocess.Popen") as popen,
    ):
        mod.start(testing=False)
    return mod, popen


class TestAdoption:
    def test_refuses_listener_with_another_datastore(
        self, info_server, _isolated_platform_dirs
    ):
        _write_device_id(_isolated_platform_dirs, "activitywatch", "aw-server-rust", "mine")
        _InfoHandler.device_id = "theirs"

        mod, popen = _start_server_module(info_server.server_port)

        assert mod.started is False
        assert mod._external_server is False
        assert mod.foreign_server_port == info_server.server_port
        # Spawning our own server would only fail with AddrInUse.
        popen.assert_not_called()

    @pytest.mark.parametrize("body", [None, b"not JSON", b"[]", b"\xff"])
    def test_refuses_listener_without_a_readable_device_id(
        self, body, info_server, own_datastore
    ):
        _InfoHandler.body = body  # None: a valid info object without device_id

        mod, popen = _start_server_module(info_server.server_port)

        assert mod.started is False
        assert mod.foreign_server_port == info_server.server_port
        popen.assert_not_called()

    def test_cancelled_start_records_no_refusal(self, info_server, own_datastore):
        _InfoHandler.device_id = "theirs"
        mod = Module("aw-server-rust", Path("/nonexistent/aw-server-rust"), "system")
        with patch.object(mod, "_get_server_port", return_value=info_server.server_port):
            mod.start(testing=False, launch_guard=lambda: nullcontext(False))
        assert mod.foreign_server_port is None

    def test_adopts_listener_with_own_datastore(self, info_server, _isolated_platform_dirs):
        _write_device_id(_isolated_platform_dirs, "activitywatch", "aw-server-rust", "mine")
        _InfoHandler.device_id = "mine\n"

        mod, popen = _start_server_module(info_server.server_port)

        assert mod.started is True
        assert mod._external_server is True
        assert mod.foreign_server_port is None
        popen.assert_not_called()

    def test_first_run_refuses_another_accounts_server(self, info_server):
        # The second account to log in would otherwise never get a datastore,
        # and record into the first account's for good.
        _InfoHandler.device_id = "theirs"
        _InfoHandler.hostname = socket.gethostname().upper()

        mod, popen = _start_server_module(info_server.server_port)

        assert mod.started is False
        assert mod.foreign_server_port == info_server.server_port
        popen.assert_not_called()

    def test_adopts_own_server_that_writes_its_device_id_when_asked(
        self, info_server, _isolated_platform_dirs
    ):
        # The Python aw-server creates the file on the first /api/0/info.
        _InfoHandler.device_id = "mine"
        _InfoHandler.hostname = socket.gethostname()
        _InfoHandler.on_info = lambda: _write_device_id(
            _isolated_platform_dirs, "activitywatch", "aw-server", "mine"
        )

        mod = Module("aw-server", Path("/nonexistent/aw-server"), "system")
        # Directly: start() has already asked once when it gets here.
        assert mod._refusal_reason(info_server.server_port, testing=False) is None

    def test_first_run_adopts_server_without_device_id(self, info_server):
        # An old server: nothing says that it is not this account's.
        _InfoHandler.hostname = socket.gethostname()

        mod, _popen = _start_server_module(info_server.server_port)

        assert mod.started is True

    @pytest.mark.parametrize(
        "body", [b"not JSON", b"[]", b"\xff", b'{"hostname": "cut o']
    )
    def test_first_run_refuses_a_listener_without_a_valid_answer(
        self, body, info_server
    ):
        # Nothing says whose it is: not the same as an old server's answer.
        _InfoHandler.body = body

        mod, popen = _start_server_module(info_server.server_port)

        assert mod.started is False
        assert mod.foreign_server_port == info_server.server_port
        popen.assert_not_called()

    def test_first_run_refuses_a_listener_that_times_out(self, info_server):
        mod = Module("aw-server", Path("/nonexistent/aw-server"), "system")
        with patch("aw_qt.manager.urllib.request.urlopen", side_effect=TimeoutError):
            reason = mod._refusal_reason(info_server.server_port, testing=False)
        assert reason and "no valid answer" in reason

    def test_first_run_adopts_server_on_another_host(self, info_server):
        # Docker or a tunnel to a server elsewhere: keep the existing adoption
        # behaviour (aw-qt#123).
        _InfoHandler.device_id = "theirs"

        mod, _popen = _start_server_module(info_server.server_port)

        assert mod.started is True
        assert mod._external_server is True
        assert mod.foreign_server_port is None

    def test_python_server_datastore_counts_as_own(
        self, info_server, _isolated_platform_dirs
    ):
        # A user who moved from aw-server to aw-server-rust (or runs aw-server
        # externally) owns either datastore.
        _write_device_id(_isolated_platform_dirs, "activitywatch", "aw-server-rust", "rust")
        _write_device_id(_isolated_platform_dirs, "activitywatch", "aw-server", "python")
        _InfoHandler.device_id = "python"

        mod, _popen = _start_server_module(info_server.server_port)

        assert mod.started is True
        assert mod.foreign_server_port is None


class TestLocalDeviceIds:
    def test_profile_selects_its_own_root(self, _isolated_platform_dirs):
        _write_device_id(_isolated_platform_dirs, "activitywatch", "aw-server-rust", "default")
        _write_device_id(
            _isolated_platform_dirs, "activitywatch-research", "aw-server-rust", "research"
        )

        assert _local_server_device_ids("default") == {"default"}
        assert _local_server_device_ids("research") == {"research"}

    def test_reading_does_not_create_directories(self, _isolated_platform_dirs):
        assert _local_server_device_ids("default") == set()
        assert not (_isolated_platform_dirs / "data").exists()


def _manager():
    mgr = Manager(testing=False)
    server = Module("aw-server-rust", Path("/nonexistent/aw-server-rust"), "system")
    watcher = Module("aw-watcher-afk", Path("/usr/bin/true"), "system")
    notify = Module(NOTIFY_MODULE, Path("/usr/bin/true"), "system")
    mgr.modules = [server, watcher, notify]
    return mgr, server, watcher, notify


@pytest.fixture
def own_datastore(_isolated_platform_dirs):
    _write_device_id(_isolated_platform_dirs, "activitywatch", "aw-server-rust", "mine")


class TestManagerWithForeignServer:
    def test_autostart_starts_nothing_else(self, info_server, own_datastore):
        _InfoHandler.device_id = "theirs"
        mgr, server, watcher, _notify = _manager()

        with (
            patch.object(server, "_get_server_port", return_value=info_server.server_port),
            patch("subprocess.Popen") as popen,
            patch.object(watcher, "start") as watcher_start,
        ):
            mgr.autostart(["aw-server-rust", "aw-watcher-afk"], port=None)

        assert mgr.foreign_server_port == info_server.server_port
        watcher_start.assert_not_called()
        popen.assert_not_called()

    def test_notify_not_started_after_refusal(self):
        mgr, server, _watcher, notify = _manager()
        server.foreign_server_port = 5600

        with (
            patch.object(notify, "start") as notify_start,
            patch("aw_qt.manager.wait_for_server", return_value=True),
            patch("aw_qt.manager._read_notify_enabled_or_raise", return_value=True),
        ):
            mgr.autostart_notify_if_enabled(5600).join(timeout=5)

        notify_start.assert_not_called()

    def test_refusal_stops_running_dependents_and_blocks_starts(
        self, info_server, own_datastore
    ):
        _InfoHandler.device_id = "theirs"
        mgr, server, watcher, notify = _manager()
        watcher.started = notify.started = True
        mgr._pending_autostart["aw-sync"] = object()

        with (
            patch.object(server, "_get_server_port", return_value=info_server.server_port),
            patch("subprocess.Popen") as popen,
        ):
            assert mgr.toggle(server) is None
            assert not watcher.started and not notify.started
            assert mgr._pending_autostart == {}
            mgr.start(watcher.name)
            assert mgr.toggle(watcher) is None
            assert mgr.restart(watcher) is False
            popen.assert_not_called()

    def test_refusal_lasts_until_restart(self, info_server, own_datastore):
        # Even once our own server answers on the port, nothing clears it.
        mgr, server, watcher, _notify = _manager()
        with (
            patch.object(server, "_get_server_port", return_value=info_server.server_port),
            patch.object(watcher, "start") as watcher_start,
            patch("subprocess.Popen") as popen,
        ):
            _InfoHandler.device_id = "theirs"
            mgr.start(server.name)
            _InfoHandler.device_id = "mine"
            assert mgr.toggle(server) is None
            assert mgr.restart(server) is False
            mgr.start(watcher.name)

            assert mgr.foreign_server_port == info_server.server_port
            assert not server.started
            watcher_start.assert_not_called()
            popen.assert_not_called()

    def test_another_server_copy_does_not_release_watchers(
        self, info_server, own_datastore
    ):
        _InfoHandler.device_id = "mine"
        mgr, server, watcher, _notify = _manager()
        server.foreign_server_port = 5600
        other = Module("aw-server", Path("/other/aw-server"), "bundled")
        mgr.modules.append(other)
        with (
            patch.object(other, "_get_server_port", return_value=info_server.server_port),
            patch.object(watcher, "start") as watcher_start,
        ):
            assert mgr.toggle(other) is True
            mgr.start(watcher.name)

        assert mgr.foreign_server_port == 5600
        watcher_start.assert_not_called()

    def test_watchers_start_with_own_server(self, info_server, own_datastore):
        _InfoHandler.device_id = "mine"
        mgr, server, watcher, _notify = _manager()

        with (
            patch.object(server, "_get_server_port", return_value=info_server.server_port),
            patch.object(watcher, "start") as watcher_start,
        ):
            mgr.autostart(["aw-server-rust", "aw-watcher-afk"], port=None)

        assert mgr.foreign_server_port is None
        watcher_start.assert_called_once()

    def test_crash_restart_refuses_a_listener_that_took_the_port(
        self, info_server, own_datastore
    ):
        # The first check missed the other server, so ours failed on the held
        # port. The tray's restart goes through the same check.
        _InfoHandler.device_id = "theirs"
        mgr, server, watcher, _notify = _manager()
        server.started = watcher.started = True  # our child has exited
        with (
            patch.object(server, "_get_server_port", return_value=info_server.server_port),
            patch("subprocess.Popen") as popen,
        ):
            assert server in mgr.get_unexpected_stops()
            assert mgr.restart(server) is False

        assert mgr.foreign_server_port == info_server.server_port
        assert not watcher.started
        popen.assert_not_called()


PYTHON = "aw-server/aw-server.toml"
RUST = "aw-server-rust/config.toml"
RUST_LEGACY = "aw-server-rust/config-testing.toml"


@pytest.mark.parametrize(
    "server, profile, legacy, server_file, server_table, client_table",
    [
        ("aw-server", "default", False, PYTHON, "server", "server"),
        ("aw-server", "testing", True, PYTHON, "server-testing", "server-testing"),
        # aw-client reads [server-testing] in testing also from its own root.
        ("aw-server", "testing", False, PYTHON, "server", "server-testing"),
        ("aw-server", "research", False, PYTHON, "server", "server"),
        ("aw-server-rust", "default", False, RUST, None, "server"),
        ("aw-server-rust", "testing", True, RUST_LEGACY, None, "server-testing"),
        ("aw-server-rust", "testing", False, RUST, None, "server-testing"),
    ],
)
def test_message_names_the_settings_that_are_read(
    server,
    profile,
    legacy,
    server_file,
    server_table,
    client_table,
    _isolated_platform_dirs,
):
    if legacy:
        old = _isolated_platform_dirs / "data" / "activitywatch" / server
        old.mkdir(parents=True)
        (old / "sqlite-testing.db").touch()
    port = 5666 if profile == "testing" else 5600
    refused = Module(server, Path(f"/nonexistent/{server}"), "bundled")
    refused.foreign_server_port = port
    manager = SimpleNamespace(modules=[refused], foreign_server_port=port)
    tray = SimpleNamespace(manager=manager, profile=profile)

    # Windows cuts the rest.
    text = TrayIcon._refusal_text(tray)[:255]

    client = f'[{client_table}]\nport = "{port + 1}"\n'
    if server_table is None:
        server_text = f"port = {port + 1}\n"
        assert f"write\n{server_text}at the top of {server_file}, and\n{client}" in text
    else:
        server_text = f'[{server_table}]\nport = "{port + 1}"\n'
        assert f"write\n{server_text}into {server_file}" in text
        assert client in text
    assert "aw-client/aw-client.toml." in text
    assert "If [...] is there, put port below it. Then restart." in text

    # Doing what it says moves this profile's server.
    with _with_profile_env(profile):
        path = Path(aw_core.dirs.get_config_dir(None)) / server_file
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(server_text)
    assert _read_server_port(profile, [server]) == port + 1

    # So it does in a file that is there already. aw-core comments out the keys
    # of the default one, not the tables, and a second [server] is an error.
    if server_table is None:
        path.write_text(server_text + '[auth]\napi_key = "secret"\n')
    else:
        header, port_line = server_text.splitlines(keepends=True)
        default = _comment_out_toml(
            '[server]\nport = "5600"\n\n[server-testing]\nport = "5666"\n'
        )
        assert header in default
        path.write_text(default.replace(header, header + port_line))
    assert _read_server_port(profile, [server]) == port + 1
