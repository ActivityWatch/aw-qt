import socket
import sys
import time

import pytest
from PyQt6 import QtCore
from PyQt6.QtNetwork import QNetworkAccessManager, QNetworkReply, QNetworkRequest


@pytest.mark.skipif(sys.platform != "darwin", reason="probe")
@pytest.mark.parametrize("host", ["127.0.0.1", "localhost"])
def test_probe_refused_connection(host):
    from PyQt6.QtWidgets import QApplication

    app = QApplication.instance() or QApplication([])
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    net = QNetworkAccessManager()
    req = QNetworkRequest(QtCore.QUrl(f"http://{host}:{port}/api/0/settings/x"))
    req.setTransferTimeout(5000)
    reply = net.get(req)
    done = []
    reply.finished.connect(lambda: done.append(time.monotonic()))
    t0 = time.monotonic()
    while not done and time.monotonic() - t0 < 8:
        app.processEvents()
        time.sleep(0.001)
    err = reply.error()
    raise AssertionError(
        f"PROBE host={host} finished={bool(done)} after={time.monotonic()-t0:.2f}s "
        f"error={err!r} name={err.name} text={reply.errorString()!r}"
    )
