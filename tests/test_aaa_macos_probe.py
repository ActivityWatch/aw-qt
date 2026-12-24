"""Temporary diagnostic, removed before merge: why the tray's reads fail on macOS."""

import platform
import socket
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from PyQt6 import QtCore
from PyQt6.QtNetwork import (
    QNetworkAccessManager,
    QNetworkProxy,
    QNetworkProxyFactory,
    QNetworkProxyQuery,
    QNetworkRequest,
)
from PyQt6.QtWidgets import QApplication


@pytest.mark.skipif(sys.platform != "darwin", reason="macOS diagnostic")
def test_probe(monkeypatch):
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    app = QApplication.instance() or QApplication([])
    lines = [f"{platform.platform()} Qt {QtCore.qVersion()}"]

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            hits.append(time.monotonic())
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"true")

        def log_message(self, *args):
            pass

    hits = []
    t = time.monotonic()
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    lines.append(f"server bind {time.monotonic() - t:.3f}s")
    port = httpd.server_port
    threading.Thread(target=httpd.serve_forever, daemon=True).start()

    for _ in range(2):
        t = time.monotonic()
        try:
            info = [a[4][0] for a in socket.getaddrinfo("localhost", port, type=1)]
        except OSError as e:
            info = repr(e)
        lines.append(f"getaddrinfo {info} {time.monotonic() - t:.3f}s")
    for host in ("127.0.0.1", "::1"):
        t = time.monotonic()
        try:
            socket.create_connection((host, port), timeout=5).close()
            result = "ok"
        except OSError as e:
            result = repr(e)
        lines.append(f"connect {host} {result} {time.monotonic() - t:.3f}s")
    t = time.monotonic()
    query = QNetworkProxyQuery(QtCore.QUrl(f"http://localhost:{port}/"))
    proxies = QNetworkProxyFactory.systemProxyForQuery(query)
    lines.append(
        f"proxy {[(p.type().name, p.hostName()) for p in proxies]} "
        f"{time.monotonic() - t:.3f}s"
    )

    def get(manager, host, limit):
        hits.clear()
        start = time.monotonic()
        reply = manager.get(QNetworkRequest(QtCore.QUrl(f"http://{host}:{port}/x")))
        QtCore.QTimer.singleShot(limit, reply.abort)
        while not reply.isFinished() and time.monotonic() - start < 12:
            app.processEvents()
            time.sleep(0.001)
        reached = f"{hits[0] - start:.3f}s" if hits else "never"
        return (
            f"{reply.error().name} {reply.errorString()!r} "
            f"done {time.monotonic() - start:.3f}s reached {reached}"
        )

    for noproxy in (False, True):
        for host in ("localhost", "127.0.0.1"):
            manager = QNetworkAccessManager()
            if noproxy:
                manager.setProxy(QNetworkProxy(QNetworkProxy.ProxyType.NoProxy))
            for limit in (500, 8000, 500):
                lines.append(
                    f"GET {host} noproxy={noproxy} limit={limit}ms: "
                    + get(manager, host, limit)
                )
    httpd.shutdown()
    httpd.server_close()
    pytest.fail("PROBE\n" + "\n".join(lines), pytrace=False)
