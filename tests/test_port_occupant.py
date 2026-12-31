"""Any program can hold the server's port. It must not hang or break aw-qt."""

import socket
import threading
import time
from pathlib import Path
from unittest.mock import patch

import pytest

from aw_qt.manager import Manager, Module, _listener_identity, wait_for_server

OK = b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"


@pytest.fixture
def listen():
    """Start a listener that answers each request with the given chunks."""
    listeners = []
    done = threading.Event()

    def start(chunks, pause=0.0):
        listener = socket.create_server(("127.0.0.1", 0))
        listeners.append(listener)

        def answer(conn):
            with conn:
                try:
                    conn.recv(4096)
                    for chunk in chunks:
                        conn.sendall(chunk)
                        if done.wait(pause):
                            return
                except OSError:
                    pass  # the client gave up

        def accept():
            while True:
                try:
                    conn, _ = listener.accept()
                except OSError:
                    return
                threading.Thread(target=answer, args=(conn,), daemon=True).start()

        threading.Thread(target=accept, daemon=True).start()
        return listener.getsockname()[1]

    yield start
    done.set()
    for listener in listeners:
        listener.close()


def _server_module():
    return Module("aw-server", Path("/bundled/aw-server"), "bundled")


def test_program_that_does_not_speak_http_is_no_server(listen):
    port = listen([b"SSH-2.0-OpenSSH_9.6\r\n"])
    module = _server_module()
    with patch.object(module, "_get_server_port", return_value=port):
        assert module._probe_external_server(testing=True) is False
    assert _listener_identity(port) is None
    assert wait_for_server(port, timeout=0) is False


def test_server_is_launched_although_the_port_is_taken(listen):
    # It then fails to bind, and the tray's crash check names the taken port.
    # When the probe raised instead, nothing was launched and nobody was told.
    port = listen([b"SSH-2.0-OpenSSH_9.6\r\n"])
    module = _server_module()
    with patch.object(Manager, "discover_modules"):
        manager = Manager(testing=True)
    manager.modules = [module]
    with (
        patch.object(module, "_get_server_port", return_value=port),
        patch("aw_qt.manager.subprocess.Popen") as popen,
    ):
        popen.return_value.returncode = 1
        manager._autostart_one("aw-server")
        popen.assert_called_once()
        assert manager.get_unexpected_stops() == [module]


@pytest.mark.parametrize("start", [b"HTTP/1.1 200 OK\r\nX-Slow: ", b"HTTP/1."])
def test_trickling_headers_do_not_outlast_the_timeout(listen, start):
    port = listen([start] + [b"x"] * 60, pause=0.05)  # 3 s in all
    module = _server_module()
    with patch.object(module, "_get_server_port", return_value=port):
        began = time.monotonic()
        assert module._probe_external_server(testing=True, timeout=0.3) is False
        assert time.monotonic() - began < 1.5


def test_trickling_body_does_not_outlast_the_timeout(listen):
    port = listen([OK + b"Content-Length: 60\r\n\r\n"] + [b" "] * 60, pause=0.05)
    began = time.monotonic()
    assert _listener_identity(port, timeout=0.3) is None
    assert time.monotonic() - began < 1.5


def test_a_server_that_answers_in_pieces_in_time_is_read(listen):
    body = b'{"hostname": "h", "device_id": "own"}'
    head = OK + b"Content-Length: %d\r\n\r\n" % len(body)
    port = listen([head[:20], head[20:], body[:9], body[9:]], pause=0.02)
    module = _server_module()
    with patch.object(module, "_get_server_port", return_value=port):
        assert module._probe_external_server(testing=True, timeout=2.0) is True
    assert _listener_identity(port) == ("own", "h")
