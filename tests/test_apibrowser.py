"""\"Open API Browser\" must not end in a 404: only the Python server has that page."""

import socket
import urllib.request
from http.server import BaseHTTPRequestHandler, HTTPServer
from threading import Thread

import pytest
from aw_qt import trayicon


@pytest.fixture
def opened(monkeypatch):
    urls = []
    monkeypatch.setattr(trayicon, "open_url", urls.append)
    return urls


@pytest.fixture
def serve():
    servers = []

    def start(status):
        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                # Like aw-server: /api redirects to /api/. A proxy gets the whole URL.
                self.send_response(status if self.path.endswith("/api/") else 308)
                self.send_header("Content-Length", "0")
                self.end_headers()

            def log_message(self, *args):
                pass

        server = HTTPServer(("127.0.0.1", 0), Handler)
        servers.append(server)
        Thread(target=server.serve_forever, daemon=True).start()
        return f"http://127.0.0.1:{server.server_port}"

    yield start
    for server in servers:
        server.shutdown()
        server.server_close()


def test_python_server_opens_its_api_browser(opened, serve):
    url = serve(200)
    trayicon.open_apibrowser(url)
    assert opened == [url + "/api"]


@pytest.mark.parametrize("status", [404, 401])
def test_rust_server_opens_the_documentation(opened, serve, status):
    trayicon.open_apibrowser(serve(status))
    assert opened == [trayicon.API_DOCS_URL]


def test_a_failing_server_is_not_hidden(opened, serve):
    url = serve(500)
    trayicon.open_apibrowser(url)
    assert opened == [url + "/api"]


def test_no_server_opens_the_local_page(opened):
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))  # bound, not listening: refuses connections
        url = f"http://127.0.0.1:{sock.getsockname()[1]}"
        trayicon.open_apibrowser(url)
    assert opened == [url + "/api"]


def test_a_proxy_is_not_asked(opened, serve, monkeypatch):
    url = serve(200)
    monkeypatch.setenv("http_proxy", serve(404))
    monkeypatch.delenv("no_proxy", raising=False)
    monkeypatch.delenv("NO_PROXY", raising=False)
    # urlopen() keeps the proxy settings of its first call
    monkeypatch.setattr(urllib.request, "_opener", None)
    trayicon.open_apibrowser(url)
    assert opened == [url + "/api"]


def test_a_reply_that_is_not_http_opens_the_local_page(opened):
    with socket.create_server(("127.0.0.1", 0)) as sock:

        def answer():
            conn, _ = sock.accept()
            with conn:
                conn.recv(1024)
                conn.sendall(b"SSH-2.0-OpenSSH_9.9\r\n")

        Thread(target=answer, daemon=True).start()
        url = f"http://127.0.0.1:{sock.getsockname()[1]}"
        trayicon.open_apibrowser(url)
    assert opened == [url + "/api"]
