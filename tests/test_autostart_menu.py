"""The "Start at login" probe must not block the tray's Qt event loop.

On Linux `autostart.is_enabled()` can fall through to `systemctl --user
is-enabled`, which may take seconds (up to its 5 s timeout) when the user
manager is slow or absent (ActivityWatch/aw-qt#158, item 3).
"""

import threading
import time
from unittest.mock import MagicMock, patch

import pytest
from PyQt6 import QtCore
from PyQt6.QtGui import QAction, QIcon
from PyQt6.QtWidgets import QApplication, QMessageBox

from aw_qt.trayicon import TrayIcon


@pytest.fixture(scope="module")
def app():
    with pytest.MonkeyPatch.context() as mp:
        mp.setenv("QT_QPA_PLATFORM", "offscreen")
        instance = QApplication.instance() or QApplication([])
        yield instance


def spin_until(app, predicate):
    deadline = QtCore.QDeadlineTimer(3000)
    while not predicate() and not deadline.hasExpired():
        app.processEvents()
        threading.Event().wait(0.001)
    assert predicate()


class SlowProbe:
    """Stands in for `autostart.is_enabled`, blocking until released."""

    def __init__(self, value: bool) -> None:
        self.value = value
        self.calls = 0
        self.release = threading.Event()

    def __call__(self) -> bool:
        self.calls += 1
        value = self.value
        self.release.wait(5)
        return value


@pytest.fixture
def tray(app):
    with patch.object(TrayIcon, "_build_rootmenu"):
        instance = TrayIcon(MagicMock(), QIcon(), port=1)
    action = QAction("Start at login", instance)
    action.setCheckable(True)
    instance._autostart_action = action
    yield instance
    instance.deleteLater()
    app.processEvents()


@pytest.mark.parametrize("enabled", [False, True])
def test_slow_probe_does_not_block_menu_open(app, tray, enabled):
    probe = SlowProbe(enabled)
    with patch("aw_qt.trayicon.autostart.is_enabled", probe):
        started = time.monotonic()
        tray._refresh_autostart_action()
        assert time.monotonic() - started < 0.5
        # Unknown must not look like an actionable "off" state.
        assert not tray._autostart_action.isEnabled()
        assert tray._autostart_action.text() == "Start at login (checking…)"
        assert not tray._autostart_action.isChecked()
        probe.release.set()
        spin_until(app, lambda: not tray._autostart_probe_running)
        assert tray._autostart_action.isChecked() == enabled
        assert tray._autostart_action.isEnabled()
        assert tray._autostart_action.text() == "Start at login"


def test_later_probe_keeps_known_state_actionable(app, tray):
    with patch("aw_qt.trayicon.autostart.is_enabled", return_value=True):
        tray._refresh_autostart_action()
        spin_until(app, lambda: not tray._autostart_probe_running)

    probe = SlowProbe(False)
    with patch("aw_qt.trayicon.autostart.is_enabled", probe):
        tray._refresh_autostart_action()
        assert tray._autostart_action.isEnabled()
        assert tray._autostart_action.isChecked()
        assert tray._autostart_action.text() == "Start at login"
        probe.release.set()
        spin_until(app, lambda: not tray._autostart_probe_running)
        assert not tray._autostart_action.isChecked()


def test_reopening_menu_during_probe_does_not_pile_up_probes(app, tray):
    probe = SlowProbe(True)
    with patch("aw_qt.trayicon.autostart.is_enabled", probe):
        for _ in range(5):
            tray._refresh_autostart_action()
        spin_until(app, lambda: probe.calls == 1)
        app.processEvents()
        assert probe.calls == 1
        probe.release.set()
        spin_until(app, tray._autostart_action.isChecked)


def test_toggle_during_probe_wins_over_stale_result(app, tray):
    received = []
    tray._autostart_probed.connect(
        lambda seq, enabled: received.append(seq),
        QtCore.Qt.ConnectionType.QueuedConnection,
    )
    # A probe started before the toggle reports the old state (disabled).
    stale = SlowProbe(False)
    with patch("aw_qt.trayicon.autostart.is_enabled", stale):
        tray._refresh_autostart_action()
        spin_until(app, lambda: stale.calls == 1)

    fresh = SlowProbe(True)
    fresh.release.set()
    tray._autostart_action.setChecked(True)  # Qt toggles before triggered
    with patch("aw_qt.trayicon.autostart.is_enabled", fresh), patch(
        "aw_qt.trayicon.autostart.enable"
    ) as enable, patch(
        "aw_qt.trayicon.autostart.take_over_from_tauri", return_value=False
    ):
        tray._on_autostart_toggled()
        enable.assert_called_once()
        spin_until(app, lambda: not tray._autostart_probe_running)
        assert tray._autostart_action.isChecked()
        # Let the stale probe finish after the fresh one was applied, and
        # wait for its queued delivery before checking it was discarded.
        stale.release.set()
        spin_until(app, lambda: 1 in received)
    assert tray._autostart_action.isChecked()


@pytest.mark.parametrize("supports_messages", [False, True])
@pytest.mark.parametrize("tauri_had_an_entry", [False, True])
def test_tick_says_that_the_tauri_app_no_longer_starts(
    app, tray, tauri_had_an_entry, supports_messages
):
    tray._autostart_action.setChecked(True)
    with (
        patch("aw_qt.trayicon.autostart") as autostart,
        patch.object(tray, "showMessage") as message,
        patch(
            "aw_qt.trayicon.QSystemTrayIcon.supportsMessages",
            return_value=supports_messages,
        ),
        patch.object(QMessageBox, "exec") as dialog,
        patch.object(tray, "_refresh_autostart_action"),
    ):
        autostart.AutostartError = RuntimeError
        autostart.take_over_from_tauri.return_value = tauri_had_an_entry
        tray._on_autostart_toggled()
        autostart.enable.assert_called_once_with()
        assert message.called == (tauri_had_an_entry and supports_messages)
        assert dialog.called == (tauri_had_an_entry and not supports_messages)

        # Unticking must not touch the other app
        autostart.take_over_from_tauri.reset_mock()
        tray._autostart_action.setChecked(False)
        tray._on_autostart_toggled()
        autostart.disable.assert_called_once_with()
        autostart.take_over_from_tauri.assert_not_called()


def test_menu_action_opens_real_notice_without_balloon_support(app, tray):
    notices = []

    def dismiss_notice():
        box = QApplication.activeModalWidget()
        if isinstance(box, QMessageBox):
            notices.append((box.text(), box.informativeText()))
            box.accept()

    with (
        patch("aw_qt.trayicon.autostart.enable") as enable,
        patch("aw_qt.trayicon.autostart.take_over_from_tauri", return_value=True),
        patch("aw_qt.trayicon.QSystemTrayIcon.supportsMessages", return_value=False),
        patch.object(tray, "showMessage") as balloon,
        patch.object(tray, "_refresh_autostart_action"),
        patch.object(tray, "_refresh_support_action"),
        patch("aw_qt.trayicon.autostart.is_supported", return_value=True),
    ):
        tray.manager.modules = []
        tray._build_rootmenu()
        tray._autostart_action.setChecked(False)
        tray._autostart_action.setEnabled(True)
        QtCore.QTimer.singleShot(0, dismiss_notice)
        tray._autostart_action.trigger()
        enable.assert_called_once()
        balloon.assert_not_called()
        assert len(notices) == 1
        assert notices[0][0] == "ActivityWatch (Tauri) no longer starts at login"
        assert (
            'turn off "Start at login" here and turn it on in the Tauri app'
            in notices[0][1]
        )
