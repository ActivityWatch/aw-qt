"""The no-tray message must reflect a server that failed during startup."""

import os
import subprocess
import sys
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from PyQt6.QtCore import QTimer
from PyQt6.QtWidgets import QApplication, QMessageBox, QWidget

from aw_qt.manager import Manager, Module
from aw_qt.trayicon import _show_no_tray_message

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")


@pytest.fixture(scope="module")
def qapp():
    app = QApplication.instance() or QApplication([])
    yield app


@pytest.fixture
def server(tmp_path, monkeypatch):
    # Run the real autostart/Module.start/Popen/status path, with an isolated
    # synthetic server instead of touching a user's database or listener.
    monkeypatch.setattr(Manager, "discover_modules", lambda self: None)
    monkeypatch.setattr(Module, "_probe_external_server", lambda *a, **kw: False)
    monkeypatch.setattr(Module, "_get_server_port", lambda *a: None)
    manager = Manager(testing=True)
    script = tmp_path / "aw-server-rust"
    # Windows cannot execute a shebang file. Use the current interpreter for
    # this synthetic executable on every platform; Module.start still launches
    # and publishes the real Popen handle that the status path polls.
    real_popen = subprocess.Popen

    def launch_fixture(command, **kwargs):
        return real_popen([sys.executable, str(script), *command[1:]], **kwargs)

    monkeypatch.setattr("aw_qt.manager.subprocess.Popen", launch_fixture)
    module = Module("aw-server-rust", script, "system")
    manager.modules = [module]

    def start(body):
        script.write_text(f"#!{sys.executable}\n{body}\n")
        script.chmod(0o755)
        manager.autostart([module.name])
        return manager, module

    yield start
    manager.stop_all()


def show(manager):
    parent = QWidget()
    tray = SimpleNamespace(manager=manager, root_url="http://localhost:5600", _refusal_text=lambda: "Port is in use; choose another port")
    with patch("aw_qt.trayicon.QSystemTrayIcon.isSystemTrayAvailable", return_value=False):
        _show_no_tray_message(tray, parent)
    box = parent.findChild(QMessageBox)
    assert box is not None
    return parent, box


def test_failed_server_does_not_claim_recording(qapp, server):
    manager, module = server("import sys; print('database disk image is malformed'); sys.exit(1)")
    assert module._process is not None
    module._process.wait(timeout=5)
    assert module.started  # desired state is not evidence that the server lives
    assert manager.get_module_status(module) is False
    parent, box = show(manager)
    try:
        text = box.text() + " " + box.informativeText()
        assert "still recorded" not in text
        assert "not running" in text
        assert "not being recorded" in text
        dashboard = next(b for b in box.buttons() if b.text() == "Open Dashboard")
        assert not dashboard.isEnabled()
    finally:
        parent.close()


def test_live_server_offers_dashboard_without_claiming_watcher_health(qapp, server):
    manager, module = server("import time; time.sleep(60)")
    assert manager.get_module_status(module) is True
    parent, box = show(manager)
    try:
        assert "not running" not in box.text()
        assert "still recorded" not in box.informativeText()
        assert "Open Dashboard" in [b.text() for b in box.buttons()]
    finally:
        parent.close()


def test_open_message_updates_when_server_exits(qapp, server):
    manager, module = server("import time; time.sleep(60)")
    parent, box = show(manager)
    try:
        module.stop()
        box.findChild(QTimer).timeout.emit()
        assert "not running" in box.text()
        assert "not being recorded" in box.informativeText()
    finally:
        parent.close()


def test_no_managed_server_does_not_claim_to_record_or_to_have_failed(qapp, server):
    manager, _module = server("import time; time.sleep(60)")
    manager.stop_all()
    manager.modules = []
    manager._chosen_server = None
    parent, box = show(manager)
    try:
        assert "not running" not in box.text()
        assert "still recorded" not in box.informativeText()
        assert "check whether activity is being recorded" in box.informativeText()
    finally:
        parent.close()


@pytest.mark.parametrize("failed_at_startup", [True, False])
def test_stopped_server_warning_survives_late_tray_until_recovery(qapp, server, failed_at_startup):
    manager, module = server("import sys; sys.exit(1)" if failed_at_startup else "import time; time.sleep(60)")
    if failed_at_startup:
        assert module._process is not None
        module._process.wait(timeout=5)
    parent, box = show(manager)
    try:
        if not failed_at_startup:
            module.stop()
        # Exercise the actual tray timer callback before the slower status
        # refresh fires: a tray appearing must not hide a stopped server.
        tray_check = next(timer for timer in box.findChildren(QTimer) if timer.interval() == 1000)
        with patch("aw_qt.trayicon.QSystemTrayIcon.isSystemTrayAvailable", return_value=True):
            tray_check.timeout.emit()
            assert box.isVisible()
            assert "not running" in box.text()
            dashboard = next(b for b in box.buttons() if b.text() == "Open Dashboard")
            assert not dashboard.isEnabled()
            # Once the server recovers, the tray really can replace the box.
            module.stop()
            server("import time; time.sleep(60)")
            assert manager.get_module_status(module) is True
            tray_check.timeout.emit()
            assert not box.isVisible()
    finally:
        parent.close()


def test_runtime_port_refusal_stays_visible_when_a_tray_appears(qapp, server):
    manager, module = server("import time; time.sleep(60)")
    parent, box = show(manager)
    try:
        module.foreign_server_port = 5600
        box.findChild(QTimer).timeout.emit()
        assert "not recording" in box.text()
        assert "Port is in use" in box.informativeText()
        with patch("aw_qt.trayicon.QSystemTrayIcon.isSystemTrayAvailable", return_value=True):
            next(timer for timer in box.findChildren(QTimer) if timer.interval() == 1000).timeout.emit()
        assert box.isVisible()
    finally:
        parent.close()
