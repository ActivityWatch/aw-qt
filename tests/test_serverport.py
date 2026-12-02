"""Tests for server port bind diagnostics."""

import errno
import socket

from aw_qt.serverport import bind_error, describe_bind_error


def test_bind_error_none_when_port_is_free():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]

    assert bind_error(port) is None


def test_bind_error_returns_bind_failure(monkeypatch):
    def fail_bind(self, address):
        raise OSError(errno.EADDRINUSE, "in use")

    monkeypatch.setattr(socket.socket, "bind", fail_bind)

    err = bind_error(5600)
    assert err is not None
    assert err.errno == errno.EADDRINUSE


def test_describe_bind_error_port_in_use():
    message = describe_bind_error(5600, OSError(errno.EADDRINUSE, "in use"))

    assert "5600" in message
    assert "already using" in message


def test_describe_bind_error_windows_blocked_port():
    class BlockedPortError(Exception):
        winerror = 10013
        errno = errno.EACCES

        def __str__(self):
            return "access denied"

    message = describe_bind_error(5600, BlockedPortError())

    assert "WinError 10013" in message
    assert "excludedportrange" in message
