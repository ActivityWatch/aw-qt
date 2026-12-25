"""Modules must reach the server on this computer although a proxy is set."""

import subprocess
import sys

import pytest

from aw_qt.config import bypass_proxy_for_local_server
from aw_qt.manager import Module

LOCAL = "127.0.0.1,localhost,::1"
PROXY = "http://proxy.example:3128"


@pytest.fixture(autouse=True)
def not_windows(monkeypatch):
    monkeypatch.setattr("aw_qt.config.sys.platform", "linux")


@pytest.mark.parametrize("name", ["http_proxy", "HTTP_PROXY", "ALL_PROXY"])
def test_local_hosts_are_excluded_from_the_proxy(name):
    env = {name: PROXY}
    bypass_proxy_for_local_server(env)
    assert env == {name: PROXY, "NO_PROXY": LOCAL, "no_proxy": LOCAL}


def test_the_users_own_exceptions_are_kept():
    env = {"http_proxy": PROXY, "NO_PROXY": "localhost, .corp.example"}
    bypass_proxy_for_local_server(env)
    assert env["NO_PROXY"] == "localhost,.corp.example,127.0.0.1,::1"
    assert env["no_proxy"] == env["NO_PROXY"]


@pytest.mark.parametrize(
    "env",
    [{}, {"http_proxy": ""}, {"NO_PROXY": "a"}, {"http_proxy": PROXY, "no_proxy": "*"}],
)
def test_environment_is_left_alone_when_there_is_nothing_to_do(env):
    before = dict(env)
    bypass_proxy_for_local_server(env)
    assert env == before


def test_windows_gets_one_spelling(monkeypatch):
    monkeypatch.setattr("aw_qt.config.sys.platform", "win32")
    env = {"HTTP_PROXY": PROXY}
    bypass_proxy_for_local_server(env)
    assert env == {"HTTP_PROXY": PROXY, "NO_PROXY": LOCAL}


@pytest.mark.skipif(sys.platform == "win32", reason="starts a shell script")
def test_a_started_module_gets_the_exception(monkeypatch, tmp_path):
    monkeypatch.setenv("http_proxy", PROXY)
    monkeypatch.delenv("NO_PROXY", raising=False)
    monkeypatch.delenv("no_proxy", raising=False)
    seen = {}

    def popen(*args, **kwargs):
        seen.update(kwargs["env"])
        raise OSError("not started in this test")

    monkeypatch.setattr(subprocess, "Popen", popen)
    module = Module("aw-watcher-test", tmp_path / "aw-watcher-test", "system")
    with pytest.raises(OSError):
        module.start(testing=True)
    assert seen["no_proxy"] == LOCAL
