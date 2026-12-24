"""On GNOME, aw-awatcher records no windows without an extension; the tray says so."""

from unittest.mock import MagicMock, patch

import pytest
from PyQt6 import QtDBus
from PyQt6.QtGui import QIcon
from PyQt6.QtWidgets import QApplication

from aw_qt import trayicon, wayland

UNKNOWN_METHOD = "org.freedesktop.DBus.Error.UnknownMethod"


@pytest.fixture(scope="module")
def app():
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("QT_QPA_PLATFORM", "offscreen")
        yield QApplication.instance() or QApplication([])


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
def test_gnome_extension_missing(monkeypatch, desktop, display, error, missing):
    monkeypatch.setenv("XDG_CURRENT_DESKTOP", desktop)
    monkeypatch.setenv("WAYLAND_DISPLAY", display)
    monkeypatch.setenv("XDG_SESSION_TYPE", "wayland" if display else "x11")
    with patch.object(QtDBus.QDBusConnection, "sessionBus") as bus:
        bus.return_value.call.return_value.errorName.return_value = error
        assert wayland.gnome_extension_missing() is missing


@pytest.mark.parametrize("started, missing", [(True, True), (True, False), (False, True)])
def test_tray_offers_the_extension(app, monkeypatch, started, missing):
    awatcher = MagicMock(started=started, location="bundled")
    awatcher.name = "aw-awatcher"
    manager = MagicMock(modules=[awatcher], modules_bundled=[awatcher], modules_system=[])
    monkeypatch.setattr(trayicon, "gnome_extension_missing", lambda: missing)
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
