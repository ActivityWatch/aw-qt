"""aw-qt must not adopt a server that serves another datastore.

On a multiuser machine, user B's aw-qt finds user A's server on the shared
default port. Adopting it sends B's watcher data into A's database
(ActivityWatch/activitywatch#75). The listener's ``/api/0/info`` device_id
identifies its datastore, so a mismatch with B's own datastore is refused.
"""

import json
import subprocess
import sys
import threading
import time
import urllib.error
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Optional
from unittest.mock import patch

import pytest

from aw_qt.manager import Manager, Module, NOTIFY_MODULE, _local_server_device_ids


class _InfoHandler(BaseHTTPRequestHandler):
    device_id: Optional[str] = None
    status: int = 200
    truncate: bool = False

    def do_GET(self):
        if self.status != 200:
            self.send_response(self.status)  # a restarting or overloaded server
            self.end_headers()
            return
        if self.path != "/api/0/info":
            self.send_response(404)
            self.end_headers()
            return
        info = {"hostname": "host", "version": "v0.14.1", "testing": False}
        if self.device_id is not None:
            info["device_id"] = self.device_id
        body = json.dumps(info).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        # A server killed mid-response sends fewer bytes than it promised.
        self.wfile.write(body[: len(body) // 2] if self.truncate else body)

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
    _InfoHandler.status = 200
    _InfoHandler.truncate = False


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

    @pytest.mark.parametrize("error", [
        urllib.error.URLError("timeout"),
        OSError("connection reset"),
        ValueError("invalid JSON"),
    ])
    def test_failed_identity_check_refuses_adoption(
        self, error, info_server, _isolated_platform_dirs
    ):
        _write_device_id(_isolated_platform_dirs, "activitywatch", "aw-server-rust", "mine")
        with patch.object(Module, "_external_server_device_id", side_effect=error):
            mod, popen = _start_server_module(info_server.server_port)

        assert mod.started is False
        assert mod._external_server is False
        assert mod.foreign_server_port == info_server.server_port
        popen.assert_not_called()

    @pytest.mark.parametrize("body", [b"not JSON", b"[]", b"null", b"\xff"])
    def test_invalid_identity_response_is_refused(self, body, _isolated_platform_dirs):
        _write_device_id(_isolated_platform_dirs, "activitywatch", "aw-server-rust", "mine")
        from unittest.mock import MagicMock

        response = MagicMock()
        response.__enter__.return_value.status = 200
        response.__enter__.return_value.getheader.return_value = None
        response.__enter__.return_value.read.return_value = body
        response.__enter__.return_value.length = None
        with (
            patch.object(Module, "_probe_external_server", return_value=True),
            patch("aw_qt.manager.http.client.HTTPConnection"),
            patch("aw_qt.manager.http.client.HTTPResponse", return_value=response),
        ):
            # The adoption probe normally records the port on the module.
            mod = Module("aw-server-rust", Path("/server"), "system")
            mod._external_server_port = 5600
            with patch("subprocess.Popen") as popen:
                mod.start(False)

        assert not mod.started
        assert mod.foreign_server_port == 5600
        popen.assert_not_called()

    @pytest.mark.parametrize("error", [False, True])
    def test_cancelled_adoption_cannot_refuse_new_start(self, error, own_datastore):
        from contextlib import contextmanager
        from unittest.mock import MagicMock

        mod = Module("aw-server-rust", Path("/server"), "system")
        allowed = True
        replacement = MagicMock()
        replacement.poll.return_value = None

        @contextmanager
        def guard():
            yield allowed

        def old_probe(*args, **kwargs):
            nonlocal allowed
            allowed = False  # Stop cancelled this request; Start replaced it.
            mod._process = replacement
            mod.started = True
            if error:
                raise TimeoutError("old request timed out")
            return "theirs"

        mod._external_server_port = 5600
        with (
            patch.object(mod, "_probe_external_server", return_value=True),
            patch.object(mod, "_external_server_device_id", side_effect=old_probe),
        ):
            mod.start(False, launch_guard=guard)
        assert mod.foreign_server_port is None
        assert mod.started
        replacement.terminate.assert_not_called()

    def test_adopts_listener_with_own_datastore(self, info_server, _isolated_platform_dirs):
        _write_device_id(_isolated_platform_dirs, "activitywatch", "aw-server-rust", "mine")
        _InfoHandler.device_id = "mine\n"

        mod, popen = _start_server_module(info_server.server_port)

        assert mod.started is True
        assert mod._external_server is True
        assert mod.foreign_server_port is None
        popen.assert_not_called()

    @pytest.mark.parametrize("replacement", ["theirs", None])
    def test_adopted_listener_replacement_stops_dependents(
        self, replacement, info_server, own_datastore
    ):
        _InfoHandler.device_id = "mine"
        mgr, server, watcher, notify = _manager()
        with patch.object(server, "_get_server_port", return_value=info_server.server_port):
            mgr.start(server.name)
        assert server._external_server
        watcher.started = notify.started = True
        _InfoHandler.device_id = replacement
        server._external_server_probe_cache_at = 0.0

        mgr.get_unexpected_stops()

        assert server.foreign_server_port == info_server.server_port
        assert not server.started
        assert not watcher.started and not notify.started

    @pytest.mark.parametrize("error", [None, TimeoutError("busy"), ValueError("not AW")])
    def test_adopted_identity_recheck(self, error, info_server, own_datastore):
        _InfoHandler.device_id = "mine"
        mod, _ = _start_server_module(info_server.server_port)
        mod._external_server_probe_cache_at = 0.0
        read_identity = mod._external_server_device_id
        with patch.object(
            mod, "_external_server_device_id",
            side_effect=error if error else read_identity,
        ) as probe:
            expected = error is None
            assert mod.is_alive() is expected
            assert mod.is_alive() is expected
        probe.assert_called_once()
        # Failing to read an answer, for whatever reason, is merely not alive;
        # re-adoption in start() runs the full identity check.
        assert mod.foreign_server_port is None

    @pytest.mark.parametrize("fault", ["status", "truncate"])
    def test_adopted_server_transient_fault_is_not_a_refusal(
        self, fault, info_server, own_datastore
    ):
        # The user's own server answering 503 (starting, overloaded) or hanging
        # up mid-body (systemctl restart) says nothing about identity.
        _InfoHandler.device_id = "mine"
        mod, _ = _start_server_module(info_server.server_port)
        assert mod._external_server
        if fault == "status":
            _InfoHandler.status = 503
        else:
            _InfoHandler.truncate = True
        mod._external_server_probe_cache_at = 0.0

        assert mod.is_alive() is False
        assert mod.foreign_server_port is None

        # The server recovers; start() re-adopts it through the full check.
        _InfoHandler.status = 200
        _InfoHandler.truncate = False
        mod.started = False
        mod._external_server = False
        with (
            patch.object(mod, "_get_server_port", return_value=info_server.server_port),
            patch("subprocess.Popen") as popen,
        ):
            mod.start(testing=False)
        popen.assert_not_called()
        assert mod._external_server
        assert mod.foreign_server_port is None

    def test_stale_liveness_result_cannot_refuse_a_replacement_child(
        self, info_server, own_datastore
    ):
        from unittest.mock import MagicMock

        _InfoHandler.device_id = "mine"
        mod, _ = _start_server_module(info_server.server_port)
        assert mod._external_server
        replacement = MagicMock()
        replacement.poll.return_value = None
        mod._external_server_probe_cache_at = 0.0

        def old_probe(*args, **kwargs):
            # Stop + Start ran on another thread while this request was pending.
            mod._external_server = False
            mod._process = replacement
            mod.started = True
            return "theirs"

        with patch.object(mod, "_external_server_device_id", side_effect=old_probe):
            mod.is_alive()

        assert mod.foreign_server_port is None
        assert mod.started
        replacement.terminate.assert_not_called()

    def test_launch_failure_probe_cannot_refuse_a_replacement_child(self, own_datastore):
        from contextlib import contextmanager
        from unittest.mock import MagicMock

        mod = Module("aw-server-rust", Path("/server"), "system")
        replacement = MagicMock()
        replacement.poll.return_value = None
        allowed = True

        @contextmanager
        def guard():
            yield allowed

        def old_probe(*args, **kwargs):
            nonlocal allowed
            allowed = False  # Stop cancelled this request; Start replaced it.
            mod._process = replacement
            mod.started = True
            return "theirs"

        with (
            patch.object(mod, "_get_server_port", return_value=5600),
            patch.object(mod, "_probe_external_server", return_value=False),
            patch.object(mod, "_external_server_device_id", side_effect=old_probe),
            patch("subprocess.Popen", side_effect=OSError("missing interpreter")),
            patch("aw_qt.manager._port_accepts_connections", return_value=True),
            pytest.raises(OSError),
        ):
            mod.start(False, launch_guard=guard)

        assert mod.foreign_server_port is None
        assert mod.started
        replacement.terminate.assert_not_called()

    def test_adopted_server_restart_is_not_a_refusal(self, own_datastore):
        # systemctl restart aw-server: the port refuses connections for a
        # while, then our own server answers again.
        server = HTTPServer(("127.0.0.1", 0), _InfoHandler)
        port = server.server_port
        threading.Thread(target=server.serve_forever, daemon=True).start()
        _InfoHandler.device_id = "mine"
        try:
            mgr, mod, watcher, _notify = _manager()
            with patch.object(mod, "_get_server_port", return_value=port):
                mgr.start(mod.name)
                assert mod._external_server
                watcher.started = True

                server.shutdown()
                server.server_close()
                mod._external_server_probe_cache_at = 0.0
                assert mod.is_alive() is False
                assert mod.foreign_server_port is None
                mgr.get_unexpected_stops()
                assert mgr.foreign_server_port is None
                assert watcher.started

                server = HTTPServer(("127.0.0.1", port), _InfoHandler)
                threading.Thread(target=server.serve_forever, daemon=True).start()
                with patch("subprocess.Popen") as popen:
                    mgr.start(mod.name)
                assert mod.started and mod._external_server
                assert mod.foreign_server_port is None
                popen.assert_not_called()
        finally:
            server.shutdown()
            _InfoHandler.device_id = None

    def test_adopts_when_user_has_no_local_datastore(self, info_server):
        # First run, or a Docker/systemd server with its own data dir: keep
        # the existing adoption behaviour (aw-qt#123).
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


class _HangUpHandler(BaseHTTPRequestHandler):
    # A server stopping mid-request: accepts, then closes with no status line.
    def handle(self):
        self.rfile.readline()


def test_adopted_server_hanging_up_mid_request_is_not_a_refusal(
    info_server, own_datastore
):
    _InfoHandler.device_id = "mine"
    mgr, mod, watcher, _notify = _manager()
    with patch.object(mod, "_get_server_port", return_value=info_server.server_port):
        mgr.start(mod.name)
        assert mod._external_server
        watcher.started = True

        info_server.RequestHandlerClass = _HangUpHandler
        mod._external_server_probe_cache_at = 0.0
        assert mod.is_alive() is False
        assert mod.foreign_server_port is None
        mgr.get_unexpected_stops()
        assert mgr.foreign_server_port is None
        assert watcher.started


def test_dependent_stopped_by_refusal_is_not_an_unexpected_stop():
    mgr, server, watcher, _notify = _manager()
    watcher.started = True  # exited already: no live process
    server.foreign_server_port = 5600

    assert mgr.get_unexpected_stops() == []
    assert not watcher.started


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


@pytest.mark.parametrize("spawned", [False, True], ids=["adoption", "post-spawn"])
def test_missing_device_id_is_refused(spawned, info_server, own_datastore):
    # An answering listener that cannot be identified is refused on both paths.
    _InfoHandler.device_id = None
    server = Module("aw-server-rust", Path("/server"), "system")
    with (
        patch.object(server, "_get_server_port", return_value=info_server.server_port),
        patch.object(
            server, "_probe_external_server", wraps=server._probe_external_server
        ) as probe,
        patch("subprocess.Popen") as popen,
    ):
        if spawned:
            probe.side_effect = lambda *a, **k: False
            popen.return_value.poll.return_value = None
        else:
            server._external_server_port = info_server.server_port
        server.start(False)

    assert not server.started
    assert server.foreign_server_port == info_server.server_port
    assert popen.called is spawned
    if spawned:
        popen.return_value.terminate.assert_called_once_with()


def test_first_run_of_other_server_implementation_is_accepted(
    info_server, _isolated_platform_dirs
):
    # Switching from aw-server to aw-server-rust: the child writes its new
    # device_id after aw-qt snapshots the user's ids, then reports it.
    _write_device_id(_isolated_platform_dirs, "activitywatch", "aw-server", "python")
    _InfoHandler.device_id = "rust"
    server = Module("aw-server-rust", Path("/server"), "system")
    read_identity = server._external_server_device_id

    def child_initialises(*args, **kwargs):
        _write_device_id(_isolated_platform_dirs, "activitywatch", "aw-server-rust", "rust")
        return read_identity(*args, **kwargs)

    with (
        patch.object(server, "_get_server_port", return_value=info_server.server_port),
        patch.object(server, "_probe_external_server", return_value=False),
        patch.object(server, "_external_server_device_id", side_effect=child_initialises),
        patch("subprocess.Popen") as popen,
    ):
        popen.return_value.poll.return_value = None
        server.start(False)

    assert server.started
    assert server.foreign_server_port is None
    popen.return_value.terminate.assert_not_called()


@pytest.mark.parametrize("spawned", [False, True], ids=["adoption", "post-spawn"])
def test_missing_device_id_without_local_datastore_is_accepted(spawned, info_server):
    # Nothing to compare against (first run): behaviour is unchanged.
    _InfoHandler.device_id = None
    server = Module("aw-server-rust", Path("/server"), "system")
    with (
        patch.object(server, "_get_server_port", return_value=info_server.server_port),
        patch.object(
            server, "_probe_external_server", wraps=server._probe_external_server
        ) as probe,
        patch("subprocess.Popen"),
    ):
        if spawned:
            probe.side_effect = lambda *a, **k: False
        else:
            server._external_server_port = info_server.server_port
        server.start(False)

    assert server.started
    assert server.foreign_server_port is None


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


class TestSpawnedListenerVerification:
    """A spawn proves a child was created, not that it owns the port."""

    @staticmethod
    def _spawn(server, *, exit_code, listening, identity):
        with (
            patch.object(server, "_get_server_port", return_value=5600),
            patch.object(server, "_probe_external_server", return_value=False),
            patch.object(server, "_external_server_device_id", **identity),
            patch("subprocess.Popen") as popen,
            patch("aw_qt.manager._port_accepts_connections", return_value=listening),
        ):
            popen.return_value.poll.return_value = exit_code
            server.start(False)
        return popen

    @pytest.mark.parametrize(
        "exit_code,listening,refused",
        [(1, True, True), (None, True, True), (1, False, False)],
        ids=["held-by-another", "unanswering-listener", "broken-binary"],
    )
    def test_unreadable_listener(self, exit_code, listening, refused, own_datastore):
        server = Module("aw-server-rust", Path("/server"), "system")
        self._spawn(
            server,
            exit_code=exit_code,
            listening=listening,
            identity={"side_effect": urllib.error.URLError("timeout")},
        )

        assert server.foreign_server_port == (5600 if refused else None)
        assert server.started is not refused

    def test_stale_identity_result_does_not_refuse_replacement(self, own_datastore):
        server = Module("aw-server-rust", Path("/server"), "system")
        with patch("subprocess.Popen") as popen:
            old = popen.return_value
            replacement = type(old)()
            old.poll.return_value = replacement.poll.return_value = None
            server._process = old
            server.started = True

            def replaced_during_probe(*args, **kwargs):
                server._process = replacement
                return "theirs"

            with patch.object(server, "_external_server_device_id", side_effect=replaced_during_probe):
                server._verify_spawned_listener(5600, False)

        assert server.foreign_server_port is None
        assert server._process is replacement
        replacement.terminate.assert_not_called()

    def test_tcp_fallback_detects_ipv6_listener(self, own_datastore):
        import socket

        if not socket.has_ipv6:
            pytest.skip("IPv6 unavailable")
        with socket.socket(socket.AF_INET6, socket.SOCK_STREAM) as listener:
            listener.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 1)
            try:
                listener.bind(("::1", 0))
            except OSError:
                pytest.skip("IPv6 loopback unavailable")
            listener.listen()
            port = listener.getsockname()[1]
            # Isolate name resolution from the host's /etc/hosts policy.
            real_getaddrinfo = socket.getaddrinfo

            def loopback_addresses(host, service, *args, **kwargs):
                return real_getaddrinfo("::1" if host == "localhost" else host, service, *args, **kwargs)
            server = Module("aw-server-rust", Path("/server"), "system")
            with (
                patch("subprocess.Popen") as popen,
                patch.object(server, "_external_server_device_id", side_effect=TimeoutError),
                patch.object(socket, "getaddrinfo", side_effect=loopback_addresses),
            ):
                server._process = popen.return_value
                popen.return_value.poll.return_value = 1
                server._verify_spawned_listener(port, False)
            assert server.foreign_server_port == port

    @pytest.mark.parametrize("identity", ["mine", "theirs"])
    def test_readable_listener(self, identity, own_datastore):
        server = Module("aw-server-rust", Path("/server"), "system")
        self._spawn(
            server, exit_code=None, listening=True, identity={"return_value": identity}
        )

        assert server.started is (identity == "mine")

    @pytest.mark.parametrize("listening", [True, False])
    def test_autostart_after_a_launch_failure_respects_the_listener(
        self, listening, own_datastore
    ):
        mgr, server, watcher, _notify = _manager()
        watcher_calls = []
        with (
            patch.object(server, "_get_server_port", return_value=5600),
            patch.object(server, "_probe_external_server", return_value=False),
            patch.object(
                server,
                "_external_server_device_id",
                side_effect=urllib.error.URLError("timeout"),
            ),
            patch("subprocess.Popen", side_effect=OSError("missing interpreter")),
            patch("aw_qt.manager._port_accepts_connections", return_value=listening),
            patch.object(
                watcher, "start", side_effect=lambda *a, **k: watcher_calls.append(a)
            ),
        ):
            mgr.autostart([server.name, watcher.name])

        assert mgr.foreign_server_port == (5600 if listening else None)
        assert len(watcher_calls) == (0 if listening else 1)

    @pytest.mark.parametrize("launch_fails", [False, True])
    def test_probes_the_pinned_endpoint(self, launch_fails, own_datastore):
        # A child pinned to ::1 shares its port number with whatever holds
        # 127.0.0.1; both the child and dependent endpoint must be ours.
        server = Module("aw-server-rust", Path("/server"), "system")
        popen_kwargs = {"side_effect": OSError("missing")} if launch_fails else {}
        with (
            patch.object(server, "_get_server_port", return_value=5600),
            patch.object(server, "_probe_external_server", return_value=False),
            patch("aw_qt.config.dashboard_auth", return_value=("::1", "key")),
            patch.object(
                server, "_external_server_device_id", return_value="mine"
            ) as read_identity,
            patch(
                "aw_qt.manager._port_accepts_connections", return_value=True
            ) as port_probe,
            patch("subprocess.Popen", **popen_kwargs) as popen,
        ):
            popen.return_value.poll.return_value = None
            if launch_fails:
                with pytest.raises(OSError):
                    server.start(False)
                assert port_probe.call_args_list[0].kwargs["host"] == "::1"
                assert port_probe.call_args_list[-1].kwargs["host"] is None
            else:
                server.start(False)

        assert read_identity.call_args_list[0].kwargs["host"] == "::1"
        assert read_identity.call_args_list[-1].kwargs["host"] is None
        assert server.foreign_server_port is None

    @pytest.mark.parametrize("launch_fails", [False, True])
    def test_pinned_own_server_does_not_authorize_foreign_localhost(
        self, launch_fails, info_server, own_datastore
    ):
        # The pinned child is ours, but watchers and notification writes use
        # localhost. Verify that real endpoint too before releasing them.
        _InfoHandler.device_id = "theirs"
        mgr, server, watcher, _notify = _manager()
        read_identity = server._external_server_device_id

        def identity(port, timeout, host=None):
            if host == "::1":
                return "mine"
            return read_identity(port, timeout, host=host)

        popen_kwargs = {"side_effect": OSError("missing")} if launch_fails else {}
        with (
            patch.object(server, "_get_server_port", return_value=info_server.server_port),
            patch.object(server, "_probe_external_server", return_value=False),
            patch("aw_qt.config.dashboard_auth", return_value=("::1", "key")),
            patch.object(server, "_external_server_device_id", side_effect=identity),
            patch("aw_qt.manager._port_accepts_connections", return_value=True),
            patch("subprocess.Popen", **popen_kwargs) as popen,
            patch.object(watcher, "start") as watcher_start,
        ):
            popen.return_value.poll.return_value = None
            mgr.autostart([server.name, watcher.name])

        assert mgr.foreign_server_port == info_server.server_port
        assert not server.started
        watcher_start.assert_not_called()
        if not launch_fails:
            popen.return_value.terminate.assert_called_once_with()

    def test_failed_pinned_child_cannot_hide_localhost_listener(self, own_datastore):
        server = Module("aw-server-rust", Path("/server"), "system")
        with (
            patch("subprocess.Popen") as popen,
            patch.object(server, "_external_server_device_id", side_effect=TimeoutError),
            patch(
                "aw_qt.manager._port_accepts_connections",
                side_effect=lambda port, host=None: host is None,
            ),
        ):
            server._process = popen.return_value
            server.started = True
            popen.return_value.poll.return_value = 1
            server._verify_spawned_listener(5600, False, host="::1")
        assert server.foreign_server_port == 5600
        assert not server.started

    def test_identity_connection_uses_socket_form_ipv6(self):
        server = Module("aw-server-rust", Path("/server"), "system")
        with patch("aw_qt.manager.http.client.HTTPConnection") as connection:
            connection.return_value.connect.side_effect = OSError("down")
            with pytest.raises(OSError):
                server._external_server_device_id(5600, timeout=0.1, host="::1")
        connection.assert_called_once_with("::1", 5600, timeout=0.1)
        connection.return_value.close.assert_called_once_with()

    def test_refusal_terminates_spawned_child(self, own_datastore):
        server = Module("aw-server-rust", Path("/server"), "system")
        child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
        try:
            with (
                patch.object(server, "_get_server_port", return_value=5600),
                patch.object(server, "_probe_external_server", return_value=False),
                patch.object(server, "_external_server_device_id", return_value="theirs"),
                patch("subprocess.Popen", return_value=child),
            ):
                server.start(False)

            assert child.poll() is not None
            assert server._process is None
            assert server._last_process is child
            assert server.dashboard_endpoint is None
        finally:
            if child.poll() is None:
                child.kill()
            child.wait(timeout=5)

    def test_refusal_kills_child_that_ignores_termination(self):
        server = Module("aw-server-rust", Path("/server"), "system")
        with patch("subprocess.Popen") as popen:
            child = popen.return_value
            child.poll.return_value = None
            child.wait.side_effect = [subprocess.TimeoutExpired("server", 3.0), 0]
            server._process = child

            server._refuse_port(5600, "test")

        child.kill.assert_called_once_with()
        assert server._process is None


class _TrickleHandler(BaseHTTPRequestHandler):
    """Answers /api/0/info one byte at a time, never finishing quickly."""

    oversize = False
    slow_headers = False

    def do_GET(self):
        if self.slow_headers:
            try:
                self.wfile.write(b"HTTP/1.0 200 OK\r\nX-Slow: ")
                self.wfile.flush()
                for byte in b"x" * 55:
                    self.wfile.write(bytes([byte]))
                    self.wfile.flush()
                    time.sleep(0.05)
            except OSError:
                pass  # The deadline-aware client has closed the connection.
            return
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        try:
            if self.oversize:
                self.wfile.write(b" " * 10_000 + b"{}")
                return
            for _ in range(100):
                self.wfile.write(b" ")
                self.wfile.flush()
                time.sleep(0.05)
        except OSError:
            pass  # The client gave up at its deadline, which is the point.

    def log_message(self, *args):
        pass


@pytest.mark.parametrize("oversize,slow_headers", [(False, False), (True, False), (False, True)])
def test_identity_read_is_bounded(oversize, slow_headers):
    # The probed listener may be another user's: a slow or huge response must
    # not hold the Qt thread past the timeout.
    _TrickleHandler.oversize = oversize
    _TrickleHandler.slow_headers = slow_headers
    server = HTTPServer(("127.0.0.1", 0), _TrickleHandler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        mod = Module("aw-server-rust", Path("/nonexistent/aw-server-rust"), "system")
        started = time.monotonic()
        with pytest.raises((TimeoutError, ValueError)):
            mod._external_server_device_id(server.server_port, timeout=0.3)
        assert time.monotonic() - started < 2
    finally:
        server.shutdown()


def test_identity_probe_deadline_starts_after_a_slow_connect(
    info_server, _isolated_platform_dirs
):
    # Windows resolves ``localhost`` to ::1 first; a closed loopback port can
    # eat the whole timeout before the IPv4 connect succeeds. The user's own
    # server must still be identified.
    import http.client

    _InfoHandler.device_id = "mine"
    mod = Module("aw-server-rust", Path("/nonexistent/aw-server-rust"), "system")
    real_connect = http.client.HTTPConnection.connect

    def stalled_first_address(conn):
        time.sleep(0.3)
        real_connect(conn)

    with patch.object(http.client.HTTPConnection, "connect", stalled_first_address):
        assert (
            mod._external_server_device_id(info_server.server_port, timeout=0.2)
            == "mine"
        )


class TestLateBoundListener:
    @pytest.mark.parametrize("identity,refused", [("mine", False), ("theirs", True)])
    def test_listener_bound_after_the_probe_window_is_identified(
        self, identity, refused, own_datastore
    ):
        # The child binds just after the last in-window probe: the final TCP
        # check sees it, and it must be identified rather than refused unseen.
        server = Module("aw-server-rust", Path("/server"), "system")
        calls = []

        def probe(port, timeout, host=None):
            calls.append(timeout)
            if len(calls) == 1:
                raise ConnectionRefusedError
            return identity

        with (
            patch("subprocess.Popen") as popen,
            patch.object(server, "_external_server_device_id", side_effect=probe),
            patch("aw_qt.manager._port_accepts_connections", return_value=True),
        ):
            server._process = popen.return_value
            popen.return_value.poll.return_value = None
            server.started = True
            server._verify_spawned_listener(5600, False, wait=0.01)

        assert len(calls) >= 2
        assert (server.foreign_server_port == 5600) is refused
        assert server.started is not refused
