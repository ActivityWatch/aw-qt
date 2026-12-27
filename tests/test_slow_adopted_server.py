"""An adopted server that answers slowly is busy, not stopped."""

import http.client
import socket
import sys
import threading
import time
from contextlib import ExitStack
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from aw_qt.manager import Manager, Module
from aw_qt.trayicon import TrayIcon

from test_tray_status import enter_tray_patches, make_tray, scheduled_status_callback

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="runs shell scripts")


@pytest.fixture
def adopted(tmp_path, monkeypatch):
    """aw-qt running with a server it found on the port, whose replies we can delay."""
    state = SimpleNamespace(delay=0.0)

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            time.sleep(state.delay)
            try:
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b"{}")
            except OSError:
                pass  # the client stopped waiting

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = True
    server.block_on_close = False
    threading.Thread(target=server.serve_forever, args=(0.02,), daemon=True).start()

    def stop_server():
        server.shutdown()
        server.server_close()

    starts = tmp_path / "starts"
    starts.touch()
    script = tmp_path / "aw-server"
    script.write_text(f"#!/bin/sh\necho x >> {starts}\nexec sleep 60\n")
    script.chmod(0o755)

    monkeypatch.setattr(Module, "_get_server_port", lambda *a: server.server_port)
    module = Module("aw-server", script, "system")
    manager = Manager(testing=True)
    manager.modules = [module]
    manager.start("aw-server")
    assert module.adopted_external_server

    state.module, state.manager, state.stop_server = module, manager, stop_server
    state.launches = lambda: len(starts.read_text().splitlines())
    yield state
    manager.stop_all()
    server.server_close()


def expire_probe_cache(module):
    module._external_server_probe_cache = None


# Over the 0.2 s status check, and over the 1 s check before a restart too.
@pytest.mark.parametrize("delay", [0.4, 1.5])
def test_tray_leaves_a_slow_server_alone_and_replaces_a_stopped_one(adopted, delay):
    module = adopted.module
    tray = make_tray(module, adopted.manager)
    with ExitStack() as stack:
        single_shot = enter_tray_patches(stack, module)
        stack.enter_context(patch("aw_qt.trayicon.QPushButton"))
        box = stack.enter_context(patch("aw_qt.trayicon.QMessageBox"))
        TrayIcon._build_rootmenu(tray)
        check_status = scheduled_status_callback(single_shot)

        adopted.delay = delay
        for _ in range(4):  # one more than the restarts allowed
            expire_probe_cache(module)
            check_status()
        module.start.assert_not_called()
        tray.showMessage.assert_not_called()
        box.return_value.show.assert_not_called()
        assert tray._restart_timestamps == {}
        assert module.adopted_external_server

        adopted.stop_server()
        expire_probe_cache(module)
        check_status()
        module.start.assert_called_once()
        module._process = None  # the patched start() left a stand-in there


@pytest.mark.parametrize("delay", [0.4, 1.5])
def test_no_gui_leaves_a_slow_server_alone_and_replaces_a_stopped_one(
    adopted, delay, monkeypatch, caplog
):
    module, manager = adopted.module, adopted.manager
    checks = []
    real_probe = module._probe_external_server
    monkeypatch.setattr(
        module,
        "_probe_external_server",
        lambda *a, **k: checks.append(1) or real_probe(*a, **k),
    )
    real_cached = module._probe_external_server_cached
    monkeypatch.setattr(
        module, "_probe_external_server_cached", lambda t: real_cached(t, max_age=0)
    )
    adopted.delay = delay
    threading.Thread(target=manager.supervise, args=(0.02,), daemon=True).start()

    def wait_until(condition):
        deadline = time.monotonic() + 15
        while not condition():
            assert time.monotonic() < deadline, "timed out"
            time.sleep(0.02)

    wait_until(lambda: len(checks) >= 5)
    assert module.adopted_external_server
    assert adopted.launches() == 0
    assert "crashed" not in caplog.text

    adopted.stop_server()
    wait_until(lambda: adopted.launches() == 1)
    assert not module.adopted_external_server
    assert module.is_alive()


@pytest.mark.parametrize("error", [socket.timeout, TimeoutError])
def test_a_timeout_while_connecting_is_no_sign_of_a_server(adopted, error):
    """On Windows, a closed port can look like this."""
    with patch.object(http.client.HTTPConnection, "connect", side_effect=error()):
        assert not adopted.module._probe_external_server(True, busy_is_alive=True)
