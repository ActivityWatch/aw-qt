"""Tests for server port bind diagnostics."""

import errno
import socket

import pytest

from aw_qt.serverport import bind_error, describe_bind_error


def test_bind_error_none_when_port_is_free():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]

    assert bind_error(port) is None


def test_bind_error_detects_open_listener():
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen(1)
    try:
        err = bind_error(listener.getsockname()[1])
    finally:
        listener.close()

    assert err is not None
    assert err.errno == errno.EADDRINUSE


@pytest.mark.skipif(not socket.has_ipv6, reason="IPv6 is not available")
def test_bind_error_checks_ipv6_listener():
    listener = socket.socket(socket.AF_INET6)
    try:
        listener.bind(("::1", 0))
    except OSError:
        pytest.skip("IPv6 loopback is not available")
    listener.listen(1)
    try:
        err = bind_error(listener.getsockname()[1], host="::1")
    finally:
        listener.close()

    assert err is not None
    assert err.errno == errno.EADDRINUSE


@pytest.mark.skipif(not socket.has_ipv6, reason="IPv6 is not available")
def test_ipv4_listener_does_not_block_ipv6_probe():
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen(1)
    try:
        err = bind_error(listener.getsockname()[1], host="::1")
    finally:
        listener.close()

    assert err is None


def test_bind_error_returns_bind_failure(monkeypatch):
    monkeypatch.setattr("aw_qt.serverport._has_listener", lambda *args: False)

    def fail_bind(self, address):
        raise OSError(errno.EADDRINUSE, "in use")

    monkeypatch.setattr(socket.socket, "bind", fail_bind)

    err = bind_error(5600)
    assert err is not None
    assert err.errno == errno.EADDRINUSE


def test_bind_error_returns_socket_creation_error(monkeypatch):
    def fail_socket(*args, **kwargs):
        raise OSError(errno.EAFNOSUPPORT, "Address family not supported")

    monkeypatch.setattr("aw_qt.serverport.socket.socket", fail_socket)

    err = bind_error(5600, host="::1")
    assert err is not None
    assert err.errno == errno.EAFNOSUPPORT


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
