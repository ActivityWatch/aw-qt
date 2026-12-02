"""Diagnostics for server modules that cannot bind their port."""

import errno
import socket
from typing import Optional


def bind_error(port: int, host: str = "127.0.0.1") -> Optional[OSError]:
    """Return the error a server would get binding host:port, or None if free.

    The probe uses SO_REUSEADDR to match the servers' own bind behavior
    (werkzeug sets allow_reuse_address), so TIME_WAIT sockets left behind by a
    just-exited server do not cause a false positive.
    """
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    try:
        sock.bind((host, port))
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
