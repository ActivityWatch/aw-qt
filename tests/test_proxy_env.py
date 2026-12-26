"""aw-qt and its modules must reach the local server although a proxy is set."""

import importlib
import os
import threading
import urllib.request
from http.server import BaseHTTPRequestHandler, HTTPServer
from unittest.mock import MagicMock, patch

import pytest
from click.testing import CliRunner

from aw_qt.config import bypass_proxy_for_local_server
from aw_qt.manager import read_supporter, wait_for_server

LOCAL = "127.0.0.1,localhost,::1"
PROXY = "http://proxy.example:3128"


@pytest.fixture
def not_windows(monkeypatch):
    monkeypatch.setattr("aw_qt.config.sys.platform", "linux")


@pytest.mark.usefixtures("not_windows")
@pytest.mark.parametrize("name", ["http_proxy", "HTTP_PROXY", "ALL_PROXY"])
def test_local_hosts_are_excluded_from_the_proxy(name):
    env = {name: PROXY}
    bypass_proxy_for_local_server(env)
    assert env == {name: PROXY, "NO_PROXY": LOCAL, "no_proxy": LOCAL}


@pytest.mark.usefixtures("not_windows")
def test_the_users_own_exceptions_are_kept():
    env = {"http_proxy": PROXY, "NO_PROXY": "localhost, .corp.example"}
    bypass_proxy_for_local_server(env)
    assert env["NO_PROXY"] == "localhost,.corp.example,127.0.0.1,::1"
    assert env["no_proxy"] == env["NO_PROXY"]


@pytest.mark.parametrize(
    "env",
    [{}, {"http_proxy": ""}, {"NO_PROXY": "a"}],
)
def test_environment_is_left_alone_when_there_is_nothing_to_do(env):
    before = dict(env)
    bypass_proxy_for_local_server(env)
    assert env == before


@pytest.mark.usefixtures("not_windows")
@pytest.mark.parametrize("other", [{}, {"no_proxy": ".corp.example"}])
def test_a_wildcard_in_one_spelling_wins(other):
    env = {"http_proxy": PROXY, "NO_PROXY": "*", **other}
    bypass_proxy_for_local_server(env)
    assert env["NO_PROXY"] == env["no_proxy"] == "*"


def test_windows_gets_one_spelling(monkeypatch):
    monkeypatch.setattr("aw_qt.config.sys.platform", "win32")
    env = {"HTTP_PROXY": PROXY}
    bypass_proxy_for_local_server(env)
    assert env == {"HTTP_PROXY": PROXY, "NO_PROXY": LOCAL}


class _Server(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"true")

    def log_message(self, *args):
        pass


def test_aw_qt_itself_and_its_modules_reach_the_local_server(monkeypatch):
    for name in ("HTTP_PROXY", "NO_PROXY", "no_proxy"):
        monkeypatch.setenv(name, "")
    monkeypatch.setenv("AW_PROFILE", "default")
    # Nothing listens on port 9, so a request that goes to the proxy fails.
    monkeypatch.setenv("http_proxy", "http://127.0.0.1:9")
    # urllib keeps the opener, with its proxies, from an earlier test.
    monkeypatch.setattr(urllib.request, "_opener", None)
    server = HTTPServer(("127.0.0.1", 0), _Server)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    port = server.server_port
    seen = {}

    def autostart(*args, **kwargs):
        seen["server"] = wait_for_server(port, timeout=0)
        seen["supporter"] = read_supporter(port)
        seen["no_proxy"] = os.environ["no_proxy"]

    main_module = importlib.import_module("aw_qt.main")
    settings = MagicMock(autostart_modules=[], autostart_on_first_run=False, port=port)
    try:
        assert not wait_for_server(port, timeout=0)
        with patch.object(
            main_module, "AwQtSettings", return_value=settings
        ), patch.object(main_module, "Manager") as manager, patch.object(
            main_module, "_acquire_single_instance_lock"
        ), patch.object(main_module, "setup_logging"), patch.object(
            main_module.subprocess, "call"
        ), patch.object(main_module.os, "setpgrp", create=True), patch(
            "aw_qt.trayicon.run", return_value=0
        ):
            manager.return_value.autostart.side_effect = autostart
            result = CliRunner().invoke(main_module.main, [])
    finally:
        server.shutdown()
        server.server_close()
    assert result.exit_code == 0, result.output
    assert seen == {"server": True, "supporter": True, "no_proxy": LOCAL}
