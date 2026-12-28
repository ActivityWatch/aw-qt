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
from PyQt6.QtWidgets import QApplication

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


class SlowToggle:
    """Stands in for `autostart.enable`, blocking until released."""

    def __init__(self) -> None:
        self.calls = 0
        self.release = threading.Event()

    def __call__(self) -> None:
        self.calls += 1
        self.release.wait(5)


def test_toggle_does_not_block_the_event_loop(app, tray):
    """A slow systemctl inside enable() must not freeze the tray (aw-qt#200 review)."""
    slow = SlowToggle()
    tray._autostart_action.setChecked(True)
    with patch("aw_qt.trayicon.autostart.enable", slow), patch(
        "aw_qt.trayicon.autostart.is_enabled", lambda: True
    ):
        started = time.monotonic()
        tray._on_autostart_toggled()
        elapsed = time.monotonic() - started
        # The call returned while enable() is still blocked.
        assert elapsed < 1.0
        assert not tray._autostart_action.isEnabled()
        spin_until(app, lambda: slow.calls == 1)
        slow.release.set()
        # Wait for the follow-up probe too, or it outlives the patches.
        spin_until(
            app,
            lambda: tray._autostart_action.isEnabled()
            and not tray._autostart_probe_running,
        )


def test_menu_reopened_during_toggle_does_not_reenable_the_item(app, tray):
    """Neither an older probe nor a new one may allow a second, racing toggle."""
    received = []
    tray._autostart_probed.connect(
        lambda seq, enabled: received.append(seq),
        QtCore.Qt.ConnectionType.QueuedConnection,
    )
    stale = SlowProbe(False)
    with patch("aw_qt.trayicon.autostart.is_enabled", stale):
        tray._refresh_autostart_action()
        spin_until(app, lambda: stale.calls == 1)

    slow = SlowToggle()
    fresh = SlowProbe(True)
    tray._autostart_action.setChecked(True)
    with patch("aw_qt.trayicon.autostart.enable", slow), patch(
        "aw_qt.trayicon.autostart.is_enabled", fresh
    ):
        tray._on_autostart_toggled()
        spin_until(app, lambda: slow.calls == 1)
        stale.release.set()
        spin_until(app, lambda: received == [1])
        assert not tray._autostart_action.isEnabled()
        tray._refresh_autostart_action()  # the menu is opened again
        assert fresh.calls == 0
        assert not tray._autostart_action.isEnabled()
        assert tray._autostart_action.isChecked()

        slow.release.set()
        # Done, but not confirmed: still nothing to click.
        spin_until(app, lambda: fresh.calls == 1)
        assert not tray._autostart_action.isEnabled()
        fresh.release.set()
        spin_until(
            app,
            lambda: tray._autostart_action.isEnabled()
            and not tray._autostart_probe_running,
        )
        assert tray._autostart_action.isChecked()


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
    ) as enable:
        tray._on_autostart_toggled()
        spin_until(app, lambda: enable.called)
        spin_until(app, lambda: not tray._autostart_probe_running)
        assert tray._autostart_action.isChecked()
        # Let the stale probe finish after the fresh one was applied, and
        # wait for its queued delivery before checking it was discarded.
        stale.release.set()
        spin_until(app, lambda: 1 in received)
    assert tray._autostart_action.isChecked()
