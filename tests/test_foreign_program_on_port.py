"""Another program on the server's port reads as "no server", not as an error."""

import errno
import socket
import threading
from pathlib import Path
from unittest.mock import patch

import pytest

from aw_qt import manager
from aw_qt.manager import Module
from aw_qt.serverport import bind_error, describe_bind_error


@pytest.fixture
def port():
    """A listener that answers every request, but not in HTTP."""
    with socket.create_server(("127.0.0.1", 0)) as listener:

        def serve():
            while True:
                try:
                    conn, _ = listener.accept()
                except OSError:
                    return
                with conn:
                    conn.recv(4096)
                    conn.sendall(b"SSH-2.0-other\r\n\r\n")

        threading.Thread(target=serve, daemon=True).start()
        yield listener.getsockname()[1]
        listener.shutdown(socket.SHUT_RDWR)


def test_no_server_is_found(port):
    module = Module("aw-server", Path("/bundled/aw-server"), "bundled")
    with patch.object(module, "_get_server_port", return_value=port):
        assert module._probe_external_server(testing=False) is False
    assert manager.wait_for_server(port, timeout=0) is False


def test_settings_read_as_unreachable(port):
    assert manager.read_notify_settings(port) == {}
    assert manager.read_notify_enabled_or_none(port) is None
    assert manager.write_notify_enabled(port, True) is False
    assert manager.read_supporter(port) is False


def test_port_out_of_range_is_a_bind_error():
    err = bind_error(99999)
    assert err is not None and err.errno == errno.EINVAL
    assert "between 1 and 65535" in describe_bind_error(99999, err)
