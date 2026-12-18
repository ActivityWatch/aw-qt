"""Exercise the tray's scheduled crash-detection callback without a Qt event loop."""

import subprocess
import time
from contextlib import ExitStack
from functools import partial
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import ANY, MagicMock, patch

import pytest

from aw_qt.manager import Manager, Module
from aw_qt.trayicon import TrayIcon


def make_tray(module, manager, timestamps=None):
    """Build a TrayIcon stand-in carrying the attributes _build_rootmenu uses."""
    tray = SimpleNamespace(
        manager=manager,
        _parent=None,
        profile="default",
        port=5600,
        root_url="http://localhost:5600",
        testing=True,
        _build_modulemenu=MagicMock(),
        _on_notify_toggled=MagicMock(),
        _refresh_notify_action=MagicMock(),
        _refresh_support_action=MagicMock(),
        setContextMenu=MagicMock(),
        showMessage=MagicMock(),
        _restart_timestamps=dict(timestamps or {}),
        MAX_AUTO_RESTARTS=TrayIcon.MAX_AUTO_RESTARTS,
        RESTART_WINDOW_SECONDS=TrayIcon.RESTART_WINDOW_SECONDS,
    )
    tray._recent_restart_count = partial(TrayIcon._recent_restart_count, tray)
    tray._record_restart = partial(TrayIcon._record_restart, tray)
    return tray


def enter_tray_patches(stack, module):
    """Enter the Qt and aw-notify surfaces _build_rootmenu touches."""
    stack.enter_context(patch("aw_qt.trayicon.QMenu"))
    stack.enter_context(patch("aw_qt.trayicon.QIcon"))
    stack.enter_context(patch("aw_qt.trayicon.autostart.is_supported", return_value=False))
    stack.enter_context(patch("aw_qt.trayicon.read_notify_enabled", return_value=False))

    def start(testing, launch_guard):
        with launch_guard() as allowed:
            if allowed:
                module._process = MagicMock(spec=subprocess.Popen)
                module._process.returncode = None
                module.started = True

    stack.enter_context(patch.object(module, "start", side_effect=start))
    stack.enter_context(patch.object(module, "stop", wraps=module.stop))
    single_shot = stack.enter_context(
        patch("aw_qt.trayicon.QtCore.QTimer.singleShot")
    )
    return single_shot


def scheduled_status_callback(single_shot):
    """Return the callback scheduled on the 5s status-check timer."""
    callbacks = [
        call.args[1] for call in single_shot.call_args_list if call.args[0] == 5000
    ]
    assert len(callbacks) == 1
    return callbacks[0]


def make_module(name, returncode):
    module = Module(name, Path(f"/bundled/{name}"), "bundled")
    process = MagicMock(spec=subprocess.Popen)
    process.returncode = returncode
    module._process = process
    module.started = True
    return module, process


def make_manager(module):
    with patch.object(Manager, "discover_modules"):
        manager = Manager(testing=True)
    manager.modules = [module]
    return manager


@pytest.mark.parametrize("returncode", [0, 1, -15])
def test_status_check_only_restarts_crashes(returncode):
    module, process = make_module("aw-notify", returncode)
    manager = make_manager(module)
    tray = make_tray(module, manager)

    with ExitStack() as stack:
        single_shot = enter_tray_patches(stack, module)
        TrayIcon._build_rootmenu(tray)
        check_status = scheduled_status_callback(single_shot)
        check_status()

        if returncode == 0:
            module.start.assert_not_called()
            module.stop.assert_not_called()
            tray.showMessage.assert_not_called()
            assert tray._restart_timestamps == {}
        else:
            module.stop.assert_called_once_with()
            module.start.assert_called_once_with(True, launch_guard=ANY)
            tray.showMessage.assert_called_once()
            assert tray._recent_restart_count(module.name) == 1

        assert module.started is (returncode != 0)
        if returncode == 0:
            assert module._process is None
        else:
            assert module.is_alive()
        assert module._last_process is process
        single_shot.assert_called_with(5000, check_status)
        # The cleared process must not be handled again on the next poll.
        check_status()
        assert module.start.call_count == (0 if returncode == 0 else 1)


def test_clean_exit_resets_restart_history():
    """A clean exit ends the crash episode.

    If the restart history survived a clean exit, a module that had already
    used its auto-restart budget would, on its next single crash, look like a
    repeated failure and be stopped instead of restarted.
    """
    module, _process = make_module("aw-notify", 0)
    manager = make_manager(module)
    now = time.monotonic()
    tray = make_tray(
        module,
        manager,
        timestamps={module.name: [now] * TrayIcon.MAX_AUTO_RESTARTS},
    )
    assert tray._recent_restart_count(module.name) == TrayIcon.MAX_AUTO_RESTARTS

    with ExitStack() as stack:
        single_shot = enter_tray_patches(stack, module)
        TrayIcon._build_rootmenu(tray)
        scheduled_status_callback(single_shot)()

        assert tray._restart_timestamps.get(module.name) is None
        module.start.assert_not_called()
    assert tray._recent_restart_count(module.name) == 0


@pytest.mark.parametrize("checked", [False, True])
@pytest.mark.parametrize("saved", [False, True])
def test_notify_toggle_retains_only_saved_state_when_refresh_fails(
    checked, saved, monkeypatch
):
    from PyQt6.QtGui import QAction
    from PyQt6.QtWidgets import QApplication

    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    app = QApplication.instance() or QApplication([])
    action = QAction("Enable notifications")
    action.setCheckable(True)
    action.setChecked(not checked)
    tray = SimpleNamespace(
        _notify_action=action,
        port=5600,
        manager=MagicMock(foreign_server_port=None),
        _parent=None,
        _notify_generation=0,
        # The async re-read is covered in test_supporter_menu.py.
        _refresh_notify_action=MagicMock(),
    )
    action.triggered.connect(lambda: TrayIcon._on_notify_toggled(tray))
    with (
        patch("aw_qt.trayicon.write_notify_enabled", return_value=saved) as write,
        patch("aw_qt.trayicon.QMessageBox"),
    ):
        action.trigger()
    write.assert_called_once_with(5600, checked)
    assert action.isChecked() == (checked if saved else not checked)
    assert tray.manager._start_notify_locked.call_count == int(saved and checked)
    assert tray.manager.stop_notify.call_count == int(saved and not checked)
    assert tray._notify_generation == 1
    assert app is not None


@pytest.mark.parametrize("manual", [False, True])
def test_restart_callback_does_not_start_after_shutdown(manual):
    module, _ = make_module("aw-watcher-afk", 1)
    manager = make_manager(module)
    now = time.monotonic()
    tray = make_tray(
        module, manager,
        timestamps={module.name: [now] * TrayIcon.MAX_AUTO_RESTARTS} if manual else None,
    )
    with ExitStack() as stack:
        single_shot = enter_tray_patches(stack, module)
        stack.enter_context(patch("aw_qt.trayicon.QMessageBox"))
        button = stack.enter_context(patch("aw_qt.trayicon.QPushButton"))
        TrayIcon._build_rootmenu(tray)
        check_status = scheduled_status_callback(single_shot)
        if manual:
            check_status()
            restart = button.return_value.clicked.connect.call_args.args[0]
            manager.stop_all()
            restart()
        else:
            original = manager.get_unexpected_stops

            def shutdown_after_snapshot():
                modules = original()
                manager.stop_all()  # Signal handler interrupted the callback.
                return modules

            stack.enter_context(patch.object(
                manager, "get_unexpected_stops", side_effect=shutdown_after_snapshot
            ))
            check_status()
        module.start.assert_not_called()
        assert not manager._starting


def test_notify_toggle_is_refused_while_server_refused(monkeypatch):
    # Writing the setting would change another user's aw-notify settings.
    from PyQt6.QtGui import QAction
    from PyQt6.QtWidgets import QApplication

    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    app = QApplication.instance() or QApplication([])
    action = QAction("Enable notifications")
    action.setCheckable(True)
    tray = SimpleNamespace(
        _notify_action=action,
        port=5600,
        manager=MagicMock(foreign_server_port=5600),
        _show_refusal=MagicMock(),
    )
    action.triggered.connect(lambda: TrayIcon._on_notify_toggled(tray))
    with patch("aw_qt.trayicon.write_notify_enabled") as write:
        action.trigger()
    write.assert_not_called()
    assert not action.isChecked()
    tray._show_refusal.assert_called_once_with()
    tray.manager._spawn_claimed.assert_not_called()
    assert app is not None


def test_refusal_found_while_polling_is_announced_once():
    # The refusal sets the adopted server's started=False (or the menu poll
    # detects it first), so get_unexpected_stops never lists it.
    server = Module("aw-server-rust", Path("/bundled/aw-server-rust"), "bundled")
    server.foreign_server_port = 5600
    manager = make_manager(server)
    tray = make_tray(server, manager)
    tray._announced_refusal_port = None
    tray._show_refusal = partial(TrayIcon._show_refusal, tray)

    with ExitStack() as stack:
        single_shot = enter_tray_patches(stack, server)
        TrayIcon._build_rootmenu(tray)
        check_status = scheduled_status_callback(single_shot)
        check_status()
        check_status()

    assert tray.showMessage.call_count == 1
    assert "5600" in tray.showMessage.call_args.args[1]


def test_notify_toggle_rechecks_refusal_after_taking_the_lock(monkeypatch):
    # A background server start can record the refusal while the Qt callback
    # waits for _notify_lock; the setting must not be written to that server.
    import threading
    from unittest.mock import PropertyMock

    from PyQt6.QtGui import QAction
    from PyQt6.QtWidgets import QApplication

    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    app = QApplication.instance() or QApplication([])
    action = QAction("Enable notifications")
    action.setCheckable(True)
    manager = MagicMock(_notify_lock=threading.RLock())
    # None at the first (unlocked) check, refused once the lock is held.
    type(manager).foreign_server_port = PropertyMock(side_effect=[None, 5600])
    tray = SimpleNamespace(
        _notify_action=action,
        port=5600,
        manager=manager,
        _notify_generation=0,
        _parent=None,
        _show_refusal=MagicMock(),
        _refresh_notify_action=MagicMock(),
    )
    action.triggered.connect(lambda: TrayIcon._on_notify_toggled(tray))
    with patch("aw_qt.trayicon.write_notify_enabled") as write:
        action.trigger()
    write.assert_not_called()
    assert not action.isChecked()
    tray._show_refusal.assert_called_once_with()
    manager._start_notify_locked.assert_not_called()
    assert app is not None
