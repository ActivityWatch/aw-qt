"""Diagnostics for server modules that cannot bind their port."""

import errno
import socket
from typing import Optional


def _has_listener(host: str, port: int, family: int) -> bool:
    """Whether something is accepting connections at host:port."""
    try:
        with socket.socket(family, socket.SOCK_STREAM) as sock:
            sock.settimeout(0.25)
            return sock.connect_ex((host, port)) == 0
    except OSError:
        # The bind probe below reports socket creation failures.
        return False


def bind_error(port: int, host: str = "127.0.0.1") -> Optional[OSError]:
    """Return the error a server would get binding host:port, or None if free.

    Checks for an existing listener first: on Windows SO_REUSEADDR can let a
    bind succeed over another listening socket, so binding alone is not a
    reliable test. The bind probe then uses SO_REUSEADDR and listen() to match
    the servers' own setup (werkzeug sets allow_reuse_address), which also
    avoids false positives from TIME_WAIT sockets.
    """
    if not 0 <= port <= 65535:
        # The socket calls below raise OverflowError for it, not OSError.
        return OSError(errno.EINVAL, "a port must be between 1 and 65535")
    family = socket.AF_INET6 if ":" in host else socket.AF_INET
    connect_host = {"0.0.0.0": "127.0.0.1", "::": "::1"}.get(host, host)
    if _has_listener(connect_host, port, family):
        return OSError(errno.EADDRINUSE, f"port {port} is already in use")

    try:
        sock = socket.socket(family, socket.SOCK_STREAM)
    except OSError as e:
        return e
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind((host, port))
        sock.listen(1)
    except OSError as e:
        return e
    finally:
        sock.close()
    return None


def describe_bind_error(port: int, err: OSError) -> str:
    """Explain a failed bind in terms a user can act on."""
    if getattr(err, "winerror", None) == 10013:
        return (
            f"Windows is blocking port {port} even though nothing is listening "
            "(WinError 10013). Hyper-V/WSL often reserves ranges of ports. To "
            "reserve it for ActivityWatch, run these commands as administrator:\n"
            "    net stop winnat\n"
            f"    netsh interface ipv4 add excludedportrange protocol=tcp "
            f"startport={port} numberofports=1\n"
            "    net start winnat"
        )
    if err.errno == errno.EADDRINUSE:
        return (
            f"Another program is already using port {port}. Stop it, or choose a "
            "different port in the server and client configs."
        )
    return f"Could not bind to port {port}: {err}"
