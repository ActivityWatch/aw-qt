"""On GNOME, aw-awatcher records no windows without an extension; the tray says so."""

import shutil
import subprocess
from unittest.mock import MagicMock

import pytest
from PyQt6 import QtDBus
from PyQt6.QtCore import QObject, pyqtClassInfo, pyqtSlot
from PyQt6.QtGui import QIcon
from PyQt6.QtTest import QTest
from PyQt6.QtWidgets import QApplication

from aw_qt import trayicon, wayland

UNKNOWN_METHOD = "org.freedesktop.DBus.Error.UnknownMethod"


@pyqtClassInfo("D-Bus Interface", "org.gnome.shell.extensions.FocusedWindow")
class Shell(QObject):
    def __init__(self, bus):
        super().__init__()
        self.bus = bus
        self.calls = []

    @pyqtSlot(QtDBus.QDBusMessage)
    def Get(self, message):
        message.setDelayedReply(True)
        self.calls.append(QtDBus.QDBusMessage(message))  # Qt frees its own

    def answer(self, error):
        call = self.calls.pop()
        self.bus.send(call.createErrorReply(error, "") if error else call.createReply(["{}"]))


def wait_for(condition):
    for _ in range(500):
        if condition():
            return
        QTest.qWait(10)
    pytest.fail("timed out")


@pytest.fixture(scope="module")
def app():
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("QT_QPA_PLATFORM", "offscreen")
        yield QApplication.instance() or QApplication([])


@pytest.fixture
def shell(app, monkeypatch):
    """A stand-in for GNOME Shell on a private bus; answers when told to."""
    if not shutil.which("dbus-daemon"):
        pytest.skip("needs dbus-daemon")
    daemon = subprocess.Popen(
        ["dbus-daemon", "--session", "--nofork", "--print-address"],
        stdout=subprocess.PIPE,
        text=True,
    )
    address = daemon.stdout.readline().strip()
    server = QtDBus.QDBusConnection.connectToBus(address, "test-shell")
    client = QtDBus.QDBusConnection.connectToBus(address, "test-client")
    assert server.registerService("org.gnome.Shell")
    shell = Shell(server)
    assert server.registerObject(
        "/org/gnome/shell/extensions/FocusedWindow",
        shell,
        QtDBus.QDBusConnection.RegisterOption.ExportAllSlots,
    )
    monkeypatch.setattr(QtDBus.QDBusConnection, "sessionBus", lambda: client)
    yield shell
    for name in ("test-shell", "test-client"):
        QtDBus.QDBusConnection.disconnectFromBus(name)
    daemon.kill()
    daemon.wait()


@pytest.mark.parametrize(
    "desktop, display, error, missing",
    [
        ("ubuntu:GNOME", "wayland-0", UNKNOWN_METHOD, True),
        ("GNOME", "wayland-0", "", False),
        # A busy shell, or one without a focused window, has the extension or may have it
        ("GNOME", "wayland-0", "org.freedesktop.DBus.Error.NoReply", False),
        ("GNOME", "wayland-0", "org.gnome.gjs.JSError.Error", False),
        ("KDE", "wayland-0", UNKNOWN_METHOD, False),
        ("GNOME", "", UNKNOWN_METHOD, False),
    ],
)
def test_check_gnome_extension(shell, monkeypatch, desktop, display, error, missing):
    monkeypatch.setenv("XDG_CURRENT_DESKTOP", desktop)
    monkeypatch.setenv("WAYLAND_DISPLAY", display)
    monkeypatch.setenv("XDG_SESSION_TYPE", "wayland" if display else "x11")
    asks = desktop != "KDE" and bool(display)
    parent = QObject()
    found = []

    wayland.check_gnome_extension(parent, lambda: found.append(True))
    if asks:
        # It came back although the shell hasn't answered yet
        wait_for(lambda: shell.calls)
        assert not found
        shell.answer(error)
        wait_for(lambda: not parent.children())
    else:
        QTest.qWait(200)
        assert not shell.calls
    assert bool(found) is missing


@pytest.mark.parametrize("started, missing", [(True, True), (True, False), (False, True)])
def test_tray_offers_the_extension(app, monkeypatch, started, missing):
    awatcher = MagicMock(started=started, location="bundled")
    awatcher.name = "aw-awatcher"
    manager = MagicMock(modules=[awatcher], modules_bundled=[awatcher], modules_system=[])
    monkeypatch.setattr(
        trayicon, "check_gnome_extension", lambda _, on_missing: missing and on_missing()
    )
    tray = trayicon.TrayIcon(manager, QIcon())
    monkeypatch.setattr(tray, "showMessage", MagicMock())
    opened = []
    monkeypatch.setattr(trayicon, "open_url", opened.append)

    assert not tray._gnome_action.isVisible()
    tray._check_gnome_extension()

    assert tray._gnome_action.isVisible() is (started and missing)
    assert tray.showMessage.called is (started and missing)
    tray._gnome_action.trigger()
    assert opened == [wayland.GNOME_EXTENSION_URL]


@pytest.mark.parametrize("desktop, names_it", [("GNOME", True), ("sway", False), ("", False)])
def test_no_tray_message_names_the_gnome_extension(monkeypatch, desktop, names_it):
    monkeypatch.setenv("XDG_CURRENT_DESKTOP", desktop)
    assert ("AppIndicator" in wayland.no_tray_message()) is names_it
