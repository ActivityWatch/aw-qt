"""aw-qt must not leave its modules behind when the X server goes away (logout)."""

import os
import signal
import subprocess
import sys

import pytest
from PyQt6 import QtCore

from aw_qt import trayicon
from aw_qt.manager import Manager, Module

# What Qt's xcb plugin logs right before it calls exit(1).
X_SERVER_GONE = "The X11 connection broke (error 1). Did the X11 server die?"


@pytest.fixture
def manager(tmp_path):
    """A manager with one real child process that needs a moment to stop."""
    ready = tmp_path / "ready"
    code = (
        "import pathlib, signal, sys, time\n"
        "signal.signal(signal.SIGTERM, lambda *_: (time.sleep(0.5), sys.exit(0)))\n"
        f"pathlib.Path({str(ready)!r}).touch()\n"
        "time.sleep(60)\n"
    )
    module = Module("aw-test-module", tmp_path / "aw-test-module", "bundled")
    module._process = subprocess.Popen([sys.executable, "-c", code])
    module.started = True
    while not ready.exists():
        assert module.is_alive()
    manager = Manager()
    manager.modules = [module]
    process = module._process
    yield manager
    process.kill()
    process.wait()


@pytest.fixture
def qt_messages(manager):
    old = {s: signal.getsignal(s) for s in (signal.SIGTERM, signal.SIGINT)}
    QtCore.qInstallMessageHandler(
        lambda kind, _context, text: trayicon._handle_qt_message(manager, kind, text)
    )
    yield
    QtCore.qInstallMessageHandler(None)
    for sig, handler in old.items():
        signal.signal(sig, handler)


def test_modules_are_stopped_when_the_x_server_is_gone(manager, qt_messages):
    QtCore.qWarning(X_SERVER_GONE.encode())
    assert not manager.modules[0].is_alive()


def test_other_qt_messages_are_only_logged(manager, qt_messages, caplog):
    QtCore.qWarning(b"QSystemTrayIcon::setVisible: No Icon set")
    assert manager.modules[0].is_alive()
    assert "No Icon set" in caplog.text


@pytest.mark.skipif(sys.platform == "win32", reason="needs POSIX signals")
def test_sigterm_during_the_stop_does_not_hang(manager, qt_messages):
    # At logout the session sends SIGTERM while aw-qt already waits for modules.
    calls = []
    signal.signal(signal.SIGTERM, lambda *_: calls.append("exit"))
    killer = subprocess.Popen(
        [
            sys.executable,
            "-c",
            f"import os, time; time.sleep(0.2); os.kill({os.getpid()}, {int(signal.SIGTERM)})",
        ]
    )
    QtCore.qWarning(X_SERVER_GONE.encode())
    killer.wait()
    assert calls == []
    assert not manager.modules[0].is_alive()
