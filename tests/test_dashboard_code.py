"""Every "Open Dashboard" asks the server for a new one-time code.

The API key itself must not end up in the browser's command line and history.
"""

import gc
import json
import logging
import socket
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import RLock
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from aw_core import dirs
from PyQt6 import QtCore
from PyQt6.QtGui import QIcon
from PyQt6.QtNetwork import QNetworkProxy
from PyQt6.QtWidgets import QApplication, QSystemTrayIcon

from aw_qt import trayicon
from aw_qt.config import _with_profile_env
from aw_qt.trayicon import TrayIcon

KEY = "s3cret &key"
TOKEN_QUERY = "?token=s3cret+%26key"


@pytest.fixture(scope="module")
def app():
    with pytest.MonkeyPatch.context() as patch_env:
        patch_env.setenv("QT_QPA_PLATFORM", "offscreen")
        yield QApplication.instance() or QApplication([])


class CodeServer:
    """Answers POST requests like aw-server-rust; tests replace ``answer``."""

    def __init__(self):
        self.requests = []
        self.release = threading.Event()
        self.release.set()
        self.answer = lambda n: (200, json.dumps({"code": f"code{n}"}), {})
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                outer.requests.append((self.path, self.headers.get("Authorization")))
                status, body, headers = outer.answer(len(outer.requests))
                outer.release.wait(5)
                try:
                    self.send_response(status)
                    for name, value in headers.items():
                        self.send_header(name, value)
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body.encode())
                except OSError:
                    pass  # The client gave up waiting

            do_GET = do_POST

            def log_message(self, *args):
                pass

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.httpd.server_port
        self.url = f"http://127.0.0.1:{self.port}"
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def close(self):
        self.release.set()
        self.httpd.shutdown()
        self.httpd.server_close()


@pytest.fixture
def server():
    instance = CodeServer()
    yield instance
    instance.close()


@pytest.fixture
def make_tray(app):
    trays = []

    def make(port, profile="default"):
        with _with_profile_env(profile):
            config = Path(dirs.get_config_dir("aw-server-rust")) / "config.toml"
        config.write_text(f'port = {port}\n[auth]\napi_key = "{KEY}"\n')
        module = SimpleNamespace(
            name="aw-server-rust",
            location="bundled",
            started=True,
            is_alive=lambda: True,
            dashboard_endpoint=(profile, "127.0.0.1", port),
        )
        manager = SimpleNamespace(
            _notify_lock=RLock(),
            _starting={},
            modules=[module],
            modules_bundled=[module],
            modules_system=[],
            foreign_server_port=None,
        )
        # These read the server and the system on their own
        with patch.object(TrayIcon, "_refresh_support_action"), patch.object(
            TrayIcon, "_refresh_notify_action"
        ), patch.object(TrayIcon, "_refresh_autostart_action"), patch.object(
            TrayIcon, "_build_modulemenu"
        ):
            tray = TrayIcon(manager, QIcon(), port=port, profile=profile)
        trays.append(tray)
        return tray

    yield make
    for tray in trays:
        tray.deleteLater()
    app.processEvents()


@pytest.fixture
def opened(monkeypatch):
    urls = []
    monkeypatch.setattr(trayicon, "open_url", urls.append)
    return urls


def spin_until(app, predicate, seconds=5):
    end = time.monotonic() + seconds
    while not predicate() and time.monotonic() < end:
        app.processEvents()
        time.sleep(0.001)
    assert predicate()


def click_menu(tray):
    (action,) = [
        a for a in tray.contextMenu().actions() if a.text() == "Open Dashboard"
    ]
    action.trigger()


def double_click(tray):
    tray.activated.emit(QSystemTrayIcon.ActivationReason.DoubleClick)


@pytest.mark.parametrize("profile", ["default", "testing"])
def test_menu_and_double_click_each_get_a_new_code(
    app, server, make_tray, opened, profile
):
    tray = make_tray(server.port, profile)
    for number, click in enumerate((click_menu, double_click, click_menu), 1):
        click(tray)
        spin_until(app, lambda: len(opened) == number)
    assert opened == [f"{server.url}/#code=code{n}" for n in (1, 2, 3)]
    assert server.requests == [("/api/0/auth/code", f"Bearer {KEY}")] * 3


@pytest.mark.parametrize("status", [404, 405])
def test_a_server_without_codes_gets_the_key_in_the_address(
    app, server, make_tray, opened, status
):
    server.answer = lambda n: (status, "", {})
    click_menu(make_tray(server.port))
    spin_until(app, lambda: opened)
    assert opened == [server.url + TOKEN_QUERY]


@pytest.mark.parametrize(
    "status, body",
    [
        (401, ""),
        (429, ""),
        (503, ""),
        (200, "{}"),
        (200, "[]"),
        (200, "not json"),
        # json.loads raises RecursionError here, not ValueError. The ids are short
        # because pytest puts them in an environment variable, which Windows limits.
        pytest.param(200, "[" * 4000, id="nested"),
        pytest.param(200, "[" * 100000, id="nested-and-long"),
        pytest.param(
            200, json.dumps({"code": "abc", "padding": "x" * 5000}), id="long"
        ),
        (200, '{"code": ""}'),
        (200, '{"code": 5}'),
        (200, '{"code": "a&b=c"}'),
        pytest.param(200, json.dumps({"code": "a" * 129}), id="long-code"),
    ],
)
def test_other_failures_do_not_reveal_the_key(
    app, server, make_tray, opened, caplog, status, body
):
    caplog.set_level(logging.DEBUG)
    server.answer = lambda n: (status, body, {})
    click_menu(make_tray(server.port))
    spin_until(app, lambda: opened)
    assert opened == [server.url]
    assert "s3cret" not in caplog.text


def test_a_redirect_is_not_followed(app, server, make_tray, opened):
    other = CodeServer()
    try:
        server.answer = lambda n: (307, "", {"Location": other.url + "/api/0/auth/code"})
        click_menu(make_tray(server.port))
        spin_until(app, lambda: opened)
        assert opened == [server.url]
        assert other.requests == []
    finally:
        other.close()


def test_a_proxy_never_sees_the_key(app, server, make_tray, opened):
    # Qt itself never uses a proxy for loopback addresses, the only ones that get the key
    proxy = CodeServer()
    before = QNetworkProxy.applicationProxy()
    QNetworkProxy.setApplicationProxy(
        QNetworkProxy(QNetworkProxy.ProxyType.HttpProxy, "127.0.0.1", proxy.port)
    )
    try:
        click_menu(make_tray(server.port))
        spin_until(app, lambda: opened)
        assert opened == [f"{server.url}/#code=code1"]
        assert proxy.requests == []
    finally:
        QNetworkProxy.setApplicationProxy(before)
        proxy.close()


def test_garbage_collection_does_not_lose_the_click(app, server, make_tray, opened):
    tray = make_tray(server.port)
    click_menu(tray)
    gc.collect()
    spin_until(app, lambda: opened)
    assert opened == [f"{server.url}/#code=code1"]
    assert tray._dashboard_replies == []


def test_no_answer_neither_blocks_the_tray_nor_waits_forever(
    app, server, make_tray, opened, monkeypatch
):
    monkeypatch.setattr(trayicon, "DASHBOARD_CODE_TIMEOUT_MS", 400)
    server.release.clear()
    tray = make_tray(server.port)
    ticked = []
    QtCore.QTimer.singleShot(0, lambda: ticked.append(True))
    started = time.monotonic()
    click_menu(tray)
    assert time.monotonic() - started < 0.25
    spin_until(app, lambda: ticked and server.requests)
    assert opened == []
    spin_until(app, lambda: opened)
    assert opened == [server.url]


def test_a_404_that_never_ends_does_not_reveal_the_key(
    app, make_tray, opened, monkeypatch
):
    monkeypatch.setattr(trayicon, "DASHBOARD_CODE_TIMEOUT_MS", 400)
    with socket.create_server(("127.0.0.1", 0)) as sock:
        port = sock.getsockname()[1]
        connections = []

        def answer():
            conn, _ = sock.accept()
            connections.append(conn)
            conn.recv(4096)
            conn.sendall(b"HTTP/1.1 404 Not Found\r\nContent-Length: 10\r\n\r\nabc")

        threading.Thread(target=answer, daemon=True).start()
        click_menu(make_tray(port))
        spin_until(app, lambda: opened)
        for conn in connections:
            conn.close()
    assert opened == [f"http://127.0.0.1:{port}"]


def test_nothing_listening_opens_the_plain_address(app, make_tray, opened):
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))  # bound, not listening: refuses connections
        port = sock.getsockname()[1]
        click_menu(make_tray(port))
        spin_until(app, lambda: opened)
    assert opened == [f"http://127.0.0.1:{port}"]
