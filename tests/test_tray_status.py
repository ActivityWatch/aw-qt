"""Exercise the tray's scheduled crash-detection callback without a Qt event loop."""

import errno
import subprocess
import time
from contextlib import ExitStack
from functools import partial
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import ANY, MagicMock, patch

import pytest

from PyQt6 import QtCore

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
            assert tray._recent_restart_count(module) == 1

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


def test_server_module_with_unavailable_port_shows_dialog():
    module, _ = make_module("aw-server", 1)
    manager = make_manager(module)
    tray = make_tray(module, manager)
    err = OSError(errno.EADDRINUSE, "in use")

    with ExitStack() as stack:
        single_shot = enter_tray_patches(stack, module)
        stack.enter_context(
            patch.object(
                module, "get_server_address", return_value=("127.0.0.1", 5600)
            )
        )
        stack.enter_context(
            patch.object(module, "_probe_external_server", return_value=False)
        )
        bind = stack.enter_context(
            patch("aw_qt.trayicon.bind_error", return_value=err)
        )
        box = stack.enter_context(patch("aw_qt.trayicon.QMessageBox"))
        stack.enter_context(patch("aw_qt.trayicon.QPushButton"))
        TrayIcon._build_rootmenu(tray)
        scheduled_status_callback(single_shot)()

        bind.assert_called_once_with(5600, host="127.0.0.1")
        module.start.assert_not_called()
        module.stop.assert_called_once_with()
        box.return_value.show.assert_called_once()
        tray.showMessage.assert_not_called()
        assert tray._restart_timestamps == {}


def test_unavailable_port_dialog_failure_still_clears_the_crash():
    """The dialog must not take the poll down, nor come back every five seconds."""
    module, _ = make_module("aw-server", 1)
    manager = make_manager(module)
    tray = make_tray(module, manager, timestamps={module: [time.monotonic()]})

    with ExitStack() as stack:
        single_shot = enter_tray_patches(stack, module)
        stack.enter_context(
            patch.object(module, "get_server_address", return_value=("127.0.0.1", 5600))
        )
        stack.enter_context(
            patch.object(module, "_probe_external_server", return_value=False)
        )
        stack.enter_context(
            patch("aw_qt.trayicon.bind_error", return_value=OSError("in use"))
        )
        stack.enter_context(
            patch("aw_qt.trayicon.QMessageBox", side_effect=RuntimeError("no dialog"))
        )
        TrayIcon._build_rootmenu(tray)
        check_status = scheduled_status_callback(single_shot)
        check_status()

        module.stop.assert_called_once_with()
        module.start.assert_not_called()
        assert tray._restart_timestamps == {}
        single_shot.assert_called_with(5000, check_status)


def test_unavailable_port_dialog_restart_reports_a_failed_launch():
    """An error in the dialog's Restart would leave a Qt slot and end the app."""
    module, _ = make_module("aw-server", 1)
    manager = make_manager(module)
    tray = make_tray(module, manager)

    with ExitStack() as stack:
        single_shot = enter_tray_patches(stack, module)
        stack.enter_context(
            patch.object(module, "get_server_address", return_value=("127.0.0.1", 5600))
        )
        stack.enter_context(
            patch.object(module, "_probe_external_server", return_value=False)
        )
        stack.enter_context(
            patch("aw_qt.trayicon.bind_error", return_value=OSError("in use"))
        )
        # A log that cannot be read must not cost the user the dialog either.
        stack.enter_context(
            patch.object(module, "read_log", side_effect=OSError("no log"))
        )
        box = stack.enter_context(patch("aw_qt.trayicon.QMessageBox"))
        button = stack.enter_context(patch("aw_qt.trayicon.QPushButton"))
        stack.enter_context(
            patch.object(manager, "restart", side_effect=FileNotFoundError("gone"))
        )
        TrayIcon._build_rootmenu(tray)
        scheduled_status_callback(single_shot)()
        box.return_value.show.assert_called_once()

        button.return_value.clicked.connect.call_args.args[0]()

        manager.restart.assert_called_once_with(module)
        assert "gone" in box.return_value.setText.call_args.args[0]


def test_server_module_with_available_port_auto_restarts():
    module, _ = make_module("aw-server", 1)
    manager = make_manager(module)
    tray = make_tray(module, manager)

    with ExitStack() as stack:
        single_shot = enter_tray_patches(stack, module)
        stack.enter_context(
            patch.object(
                module, "get_server_address", return_value=("127.0.0.1", 5600)
            )
        )
        stack.enter_context(
            patch.object(module, "_probe_external_server", return_value=False)
        )
        stack.enter_context(patch("aw_qt.trayicon.bind_error", return_value=None))
        TrayIcon._build_rootmenu(tray)
        scheduled_status_callback(single_shot)()

        module.start.assert_called_once_with(True, launch_guard=ANY)
        tray.showMessage.assert_called_once()
        assert tray._recent_restart_count(module) == 1


def test_port_held_by_a_running_activitywatch_server_is_adopted_again():
    module, _ = make_module("aw-server", None)
    module._process = None  # adopted: aw-qt never started it
    manager = make_manager(module)
    tray = make_tray(module, manager)

    with ExitStack() as stack:
        single_shot = enter_tray_patches(stack, module)
        # Too busy for the periodic check, but it answers when asked again.
        stack.enter_context(
            patch.object(module, "_probe_external_server", return_value=True)
        )
        bind = stack.enter_context(patch("aw_qt.trayicon.bind_error"))
        box = stack.enter_context(patch("aw_qt.trayicon.QMessageBox"))
        TrayIcon._build_rootmenu(tray)
        scheduled_status_callback(single_shot)()

        bind.assert_not_called()
        box.return_value.show.assert_not_called()
        module.start.assert_called_once_with(True, launch_guard=ANY)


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
        timestamps={module: [now] * TrayIcon.MAX_AUTO_RESTARTS},
    )
    assert tray._recent_restart_count(module) == TrayIcon.MAX_AUTO_RESTARTS

    with ExitStack() as stack:
        single_shot = enter_tray_patches(stack, module)
        TrayIcon._build_rootmenu(tray)
        scheduled_status_callback(single_shot)()

        assert tray._restart_timestamps.get(module) is None
        module.start.assert_not_called()
    assert tray._recent_restart_count(module) == 0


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
        timestamps={module: [now] * TrayIcon.MAX_AUTO_RESTARTS} if manual else None,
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
def test_failed_auto_restart_keeps_status_check_scheduled():
    # A module whose binary can no longer be executed (e.g. its shebang
    # interpreter was removed) raises from start(). That must not stop the
    # 5 s status check, or no module is ever restarted or reported again.
    module, _ = make_module("aw-watcher-afk", 1)
    manager = make_manager(module)
    tray = make_tray(module, manager)

    with ExitStack() as stack:
        single_shot = enter_tray_patches(stack, module)
        module.start.side_effect = OSError("Exec format error")
        box = stack.enter_context(patch("aw_qt.trayicon.QMessageBox"))
        stack.enter_context(patch("aw_qt.trayicon.QPushButton"))
        stack.enter_context(patch.object(module, "read_log", return_value="log"))
        TrayIcon._build_rootmenu(tray)
        check_status = scheduled_status_callback(single_shot)
        single_shot.reset_mock()
        check_status()

        single_shot.assert_called_once_with(5000, check_status)
        # The failed relaunch uses up an attempt; the next polls use the others
        # before the dialog, although stop() cleared `started`.
        assert module.started is False
        assert tray._recent_restart_count(module) == 1
        check_status()
        box.return_value.show.assert_not_called()
        check_status()
        box.return_value.show.assert_called_once_with()
        assert "Exec format error" in box.return_value.setInformativeText.call_args.args[0]
        box.return_value.setAttribute.assert_called_once_with(
            QtCore.Qt.WidgetAttribute.WA_DeleteOnClose
        )
        assert module.start.call_count == TrayIcon.MAX_AUTO_RESTARTS
        check_status()  # given up: left alone until the next try is due
        assert module.start.call_count == TrayIcon.MAX_AUTO_RESTARTS


@pytest.mark.parametrize("choice", [None, "start and stop", "stop", "other copy"])
def test_failed_auto_restart_is_tried_again_at_the_next_check(choice):
    # E.g. an upgrade was replacing the program when the module crashed.
    module, _ = make_module("aw-watcher-afk", 1)
    manager = make_manager(module)
    tray = make_tray(module, manager)

    with ExitStack() as stack:
        single_shot = enter_tray_patches(stack, module)
        launch = module.start.side_effect
        module.start.side_effect = FileNotFoundError("being replaced")
        box = stack.enter_context(patch("aw_qt.trayicon.QMessageBox"))
        TrayIcon._build_rootmenu(tray)
        check_status = scheduled_status_callback(single_shot)
        check_status()
        assert not module.started
        module.start.side_effect = launch

        if choice == "start and stop":
            assert manager.toggle(module) is True
            process = module._process
            process.terminate.side_effect = lambda: setattr(process, "returncode", 0)
            assert manager.toggle(module) is False
        elif choice == "stop":
            manager.stop(module.name)
        elif choice == "other copy":
            other, _ = make_module(module.name, None)
            manager.modules.append(other)
        module.start.reset_mock()
        check_status()

        assert module.started is (choice is None)
        assert module.start.call_count == (1 if choice is None else 0)
        box.return_value.show.assert_not_called()


@pytest.mark.parametrize("failure", ["restart", "log", "decode", "dialog"])
def test_failed_module_does_not_block_later_crash_recovery(failure):
    first, _ = make_module("aw-watcher-afk", 1)
    second, _ = make_module("aw-watcher-window", 1)
    manager = make_manager(first)
    manager.modules.append(second)
    # "restart" fails at the last attempt, the others have none left.
    attempts = TrayIcon.MAX_AUTO_RESTARTS - (failure == "restart")
    tray = make_tray(first, manager, timestamps={first: [time.monotonic()] * attempts})

    with ExitStack() as stack:
        single_shot = enter_tray_patches(stack, first)
        stack.enter_context(patch.object(second, "start"))
        box = stack.enter_context(patch("aw_qt.trayicon.QMessageBox"))
        stack.enter_context(patch("aw_qt.trayicon.QPushButton"))
        if failure == "restart":
            first.start.side_effect = OSError("Exec format error")
            stack.enter_context(patch.object(first, "read_log", return_value="log"))
        elif failure in ("log", "decode"):
            error = (
                PermissionError("log denied")
                if failure == "log"
                else UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid byte")
            )
            stack.enter_context(patch.object(first, "read_log", side_effect=error))
        else:
            box.side_effect = RuntimeError("dialog unavailable")
        TrayIcon._build_rootmenu(tray)
        check_status = scheduled_status_callback(single_shot)
        single_shot.reset_mock()
        check_status()

        second.start.assert_called_once_with(True, launch_guard=ANY)
        assert first.started is False
        assert first._process is None
        single_shot.assert_called_once_with(5000, check_status)
        if failure in ("log", "decode"):
            box.return_value.show.assert_called_once_with()
            assert "log" in box.return_value.setDetailedText.call_args.args[0].lower()
        # The first crash is over: a later poll neither restarts nor reports it again.
        launches, dialogs = first.start.call_count, box.call_count
        check_status()
        assert first.start.call_count == launches
        assert box.call_count == dialogs


def test_manual_restart_of_unlaunchable_module_reports_instead_of_raising():
    # The failure dialog's Restart button runs in a Qt slot: if the module
    # still cannot launch, the error must be shown, not escape and abort aw-qt.
    module, _ = make_module("aw-watcher-afk", 1)
    manager = make_manager(module)
    tray = make_tray(module, manager, timestamps={module: [time.monotonic()] * (TrayIcon.MAX_AUTO_RESTARTS - 1)})

    with ExitStack() as stack:
        single_shot = enter_tray_patches(stack, module)
        module.start.side_effect = OSError("Exec format error")
        failed_dialog, warning = MagicMock(), MagicMock()
        stack.enter_context(
            patch("aw_qt.trayicon.QMessageBox", side_effect=[failed_dialog, warning])
        )
        button = stack.enter_context(patch("aw_qt.trayicon.QPushButton"))
        stack.enter_context(patch.object(module, "read_log", return_value="log"))
        TrayIcon._build_rootmenu(tray)
        scheduled_status_callback(single_shot)()
        failed_dialog.show.assert_called_once_with()

        on_restart = button.return_value.clicked.connect.call_args.args[0]
        on_restart()

        warning.show.assert_called_once_with()
        warning.setAttribute.assert_called_once_with(
            QtCore.Qt.WidgetAttribute.WA_DeleteOnClose
        )
        assert "Exec format error" in warning.setText.call_args.args[0]
        assert module.started is False
        assert module in manager._given_up  # still tried again later


@pytest.mark.parametrize("first_exit", [0, 1])
def test_same_name_copies_have_independent_restart_budgets(first_exit):
    first, _ = make_module("aw-watcher-afk", first_exit)
    second, _ = make_module("aw-watcher-afk", 1)
    second.path = Path("/system/aw-watcher-afk")
    second.type = "system"
    manager = make_manager(first)
    manager.modules.append(second)
    tray = make_tray(first, manager)
    # The working copy has one attempt left. A failed restart (or clean exit)
    # of the other copy must neither spend nor reset that budget.
    tray._record_restart(second)
    tray._record_restart(second)
    tray._record_restart(first)
    with ExitStack() as stack:
        single_shot = enter_tray_patches(stack, first)
        first.start.side_effect = OSError("missing executable")
        stack.enter_context(patch.object(first, "read_log", return_value="log"))
        stack.enter_context(patch.object(second, "start"))
        stack.enter_context(patch("aw_qt.trayicon.QMessageBox"))
        stack.enter_context(patch("aw_qt.trayicon.QPushButton"))
        TrayIcon._build_rootmenu(tray)
        scheduled_status_callback(single_shot)()
        second.start.assert_called_once_with(True, launch_guard=ANY)
        assert tray._recent_restart_count(second) == 3
        assert tray._recent_restart_count(first) == (0 if first_exit == 0 else 2)


def test_menu_refresh_isolates_status_errors_and_keeps_polling():
    first, _ = make_module("aw-server", 1)
    second, _ = make_module("aw-watcher-afk", 1)
    manager = make_manager(first)
    manager.modules.append(second)
    tray = make_tray(first, manager)

    with ExitStack() as stack:
        single_shot = enter_tray_patches(stack, first)
        menu = stack.enter_context(patch("aw_qt.trayicon.QMenu"))
        first_action, second_action = MagicMock(), MagicMock()
        first_action.data.return_value = first
        second_action.data.return_value = second
        menu.return_value.addMenu.return_value.actions.return_value = [
            first_action,
            second_action,
        ]
        stack.enter_context(
            patch.object(first, "is_alive", side_effect=ValueError("bad port"))
        )
        stack.enter_context(patch.object(second, "is_alive", return_value=False))
        TrayIcon._build_rootmenu(tray)
        refresh = next(
            call.args[1] for call in single_shot.call_args_list if call.args[0] == 2000
        )
        single_shot.reset_mock()

        refresh()

        first_action.setChecked.assert_not_called()
        second_action.setChecked.assert_called_once_with(False)
        single_shot.assert_called_once_with(2000, refresh)


@pytest.mark.parametrize("alive", [True, ValueError("bad port")])
def test_stale_restart_dialog_does_not_launch_another_copy(alive):
    module, _ = make_module("aw-watcher-afk", 1)
    manager = make_manager(module)
    tray = make_tray(module, manager, timestamps={module: [time.monotonic()] * (TrayIcon.MAX_AUTO_RESTARTS - 1)})
    with ExitStack() as stack:
        single_shot = enter_tray_patches(stack, module)
        module.start.side_effect = OSError("missing executable")
        message_box = stack.enter_context(patch("aw_qt.trayicon.QMessageBox"))
        button = stack.enter_context(patch("aw_qt.trayicon.QPushButton"))
        stack.enter_context(patch.object(module, "read_log", return_value="log"))
        TrayIcon._build_rootmenu(tray)
        scheduled_status_callback(single_shot)()
        on_restart = button.return_value.clicked.connect.call_args.args[0]
        module.start.reset_mock(side_effect=True)
        message_box.reset_mock()
        attempts = tray._recent_restart_count(module)
        assert attempts == TrayIcon.MAX_AUTO_RESTARTS
        # The watcher was started from Modules, or its current status cannot
        # be determined. Neither permits replacing its only process handle.
        stack.enter_context(
            patch.object(
                module, "is_alive",
                side_effect=alive if isinstance(alive, Exception) else None,
                return_value=alive,
            )
        )
        on_restart()
        module.start.assert_not_called()
        # Nothing was restarted, so no new automatic attempts are granted either.
        assert tray._recent_restart_count(module) == attempts
        texts = [c.args[0] for c in message_box.return_value.setText.call_args_list]
        if isinstance(alive, Exception):
            # An unreadable status is reported as such, never as a failed launch.
            assert len(texts) == 1
            assert "Could not check whether" in texts[0]
            assert "Could not start" not in texts[0]
        else:
            assert texts == []


@pytest.mark.parametrize("recover_from_menu", [False, True])
def test_status_polls_log_once_per_failure_episode(recover_from_menu):
    module, _ = make_module("aw-server", 1)
    manager = make_manager(module)
    tray = make_tray(module, manager)
    with ExitStack() as stack:
        single_shot = enter_tray_patches(stack, module)
        menu = stack.enter_context(patch("aw_qt.trayicon.QMenu"))
        action = MagicMock()
        action.data.return_value = module
        menu.return_value.addMenu.return_value.actions.return_value = [action]
        alive = stack.enter_context(
            patch.object(module, "is_alive", side_effect=ValueError("bad port"))
        )
        TrayIcon._build_rootmenu(tray)
        refresh = next(
            call.args[1] for call in single_shot.call_args_list if call.args[0] == 2000
        )
        check_status = scheduled_status_callback(single_shot)
        manager_log = stack.enter_context(patch("aw_qt.manager.logger.exception"))
        tray_log = stack.enter_context(patch("aw_qt.trayicon.logger.exception"))
        for _ in range(3):
            refresh()
            check_status()
        assert manager_log.call_count + tray_log.call_count == 1
        action.setChecked.assert_not_called()
        # Either poll observing success ends the shared failure episode.
        alive.side_effect = None
        alive.return_value = True
        (refresh if recover_from_menu else check_status)()
        alive.side_effect = ValueError("bad port again")
        check_status()
        refresh()
        assert manager_log.call_count + tray_log.call_count == 2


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


@pytest.fixture
def given_up():
    """A module that has just used up its restarts, the dialog about it, and a clock."""
    module, _ = make_module("aw-watcher-window", 1)
    manager = make_manager(module)
    clock = SimpleNamespace(now=10_000.0)
    tray = make_tray(
        module, manager, {module: [clock.now] * TrayIcon.MAX_AUTO_RESTARTS}
    )
    with ExitStack() as stack:
        single_shot = enter_tray_patches(stack, module)
        stack.enter_context(patch.object(module, "read_log", return_value="log"))
        box = stack.enter_context(patch("aw_qt.trayicon.QMessageBox"))
        buttons = {}

        def make_button(text, _box):
            button = MagicMock()
            button.clicked.connect.side_effect = lambda f: buttons.update({text: f})
            return button

        stack.enter_context(patch("aw_qt.trayicon.QPushButton", make_button))
        for name in ("aw_qt.manager.monotonic", "aw_qt.trayicon.time.monotonic"):
            stack.enter_context(patch(name, side_effect=lambda: clock.now))
        TrayIcon._build_rootmenu(tray)
        check = scheduled_status_callback(single_shot)

        def poll(after=0.0):
            clock.now += after
            check()

        def crash(returncode=1):
            module._process.returncode = returncode

        poll()
        assert not module.started and box.return_value.show.call_count == 1
        yield SimpleNamespace(
            module=module, manager=manager, tray=tray, box=box, buttons=buttons,
            poll=poll, crash=crash,
        )


def test_given_up_module_is_tried_again_without_more_messages(given_up):
    g = given_up
    assert "every 10 minutes" in g.box.return_value.setInformativeText.call_args.args[0]
    g.poll(after=599)
    assert not g.module.started
    for tries in range(1, 4):
        g.poll(after=601)
        assert g.module.start.call_count == tries and g.module.started
        g.crash()
        g.poll(after=5)
        assert not g.module.started
    assert g.box.return_value.show.call_count == 1
    g.tray.showMessage.assert_not_called()


def test_failed_module_dialog_closes_with_esc(given_up):
    box = given_up.box.return_value
    box.button.assert_called_once_with(given_up.box.StandardButton.Close)
    box.setEscapeButton.assert_called_once_with(box.button.return_value)


def test_crash_after_a_recovery_is_handled_at_once(given_up):
    g = given_up
    g.poll(after=601)
    g.crash()
    g.poll(after=201)  # longer than a module that crashes 4 times in 10 minutes runs
    assert g.module.started and g.module.start.call_count == 2
    g.tray.showMessage.assert_called_once()


@pytest.mark.parametrize("started_by", ["a new try", "the user"])
def test_leave_it_off_in_an_old_dialog_spares_a_module_that_runs_again(
    given_up, started_by
):
    g = given_up
    if started_by == "the user":
        g.manager.toggle(g.module)
    else:
        g.poll(after=601)
        g.poll(after=201)
    g.module._process.terminate.side_effect = g.crash
    g.buttons["Leave it off"]()
    assert g.module.started
    g.module._process.terminate.assert_not_called()
    assert "is running again" in g.tray.showMessage.call_args.args[1]


@pytest.mark.parametrize(
    "choice",
    [
        "menu",
        "dialog",
        "leave off",
        "leave off, running again",
        "stop",
        "clean exit",
        "other copy",
        "shutdown",
    ],
)
def test_given_up_module_is_left_alone_after(given_up, choice):
    g = given_up
    if choice == "menu":  # started and stopped again by the user
        assert g.manager.toggle(g.module) is True
        g.module._process.terminate.side_effect = g.crash
        assert g.manager.toggle(g.module) is False
    elif choice == "dialog":
        g.buttons["Restart"]()
        g.module._process.terminate.side_effect = g.crash
        g.module.stop()
    elif choice == "leave off":
        g.buttons["Leave it off"]()
    elif choice == "leave off, running again":
        g.poll(after=601)
        g.module._process.terminate.side_effect = g.crash
        g.buttons["Leave it off"]()
        assert not g.module.started
    elif choice == "stop":
        g.manager.stop(g.module.name)
    elif choice == "clean exit":
        g.poll(after=601)
        g.crash(returncode=0)
        g.poll(after=5)
    elif choice == "other copy":
        other, _ = make_module(g.module.name, None)
        g.manager.modules.append(other)
    else:
        g.manager.stop_all()
    g.module.start.reset_mock()
    g.poll(after=601)
    g.poll(after=601)
    g.module.start.assert_not_called()


@pytest.mark.parametrize("name", ["aw-server", "aw-server-rust"])
def test_given_up_server_stays_off(name):
    # Another server may have taken over by then.
    module, _ = make_module(name, 1)
    manager = make_manager(module)
    manager.give_up(module)
    assert not module.started
    with patch("aw_qt.manager.monotonic", return_value=time.monotonic() + 10_000):
        with patch.object(manager, "restart") as restart:
            manager.retry_given_up()
    restart.assert_not_called()


def test_forgetting_a_module_while_another_is_given_up():
    # The autostart threads forget while the tray's check may give a module up.
    notify, _ = make_module("aw-notify", 1)
    watcher, _ = make_module("aw-watcher-window", 1)
    other, _ = make_module("aw-watcher-afk", 1)
    manager = make_manager(notify)

    class Name(str):
        def __eq__(self, name):  # the other thread's turn, in mid-search
            manager.give_up(other)
            return str(self) == name

        __hash__ = str.__hash__

    manager.give_up(watcher)
    manager.give_up(notify)
    watcher.name = Name(watcher.name)
    manager.forget_given_up("aw-notify")
    assert set(manager._given_up) == {watcher, other}


def test_server_whose_port_check_fails_is_reported_once():
    """A check that keeps raising must not hide the crash and fill the log."""
    server, _ = make_module("aw-server", 1)
    watcher, _ = make_module("aw-watcher-afk", 1)
    manager = make_manager(server)
    manager.modules.append(watcher)
    tray = make_tray(server, manager)

    with ExitStack() as stack:
        single_shot = enter_tray_patches(stack, server)
        server.start.side_effect = ValueError("bad config")
        stack.enter_context(
            patch.object(
                server, "_probe_external_server", side_effect=ValueError("bad config")
            )
        )
        stack.enter_context(patch.object(server, "read_log", return_value="log"))
        stack.enter_context(patch.object(watcher, "start"))
        box = stack.enter_context(patch("aw_qt.trayicon.QMessageBox"))
        stack.enter_context(patch("aw_qt.trayicon.QPushButton"))
        TrayIcon._build_rootmenu(tray)
        check_status = scheduled_status_callback(single_shot)
        log = stack.enter_context(patch("aw_qt.trayicon.logger.exception"))
        for _ in range(4):
            check_status()

        box.return_value.show.assert_called_once_with()
        assert "bad config" in box.return_value.setInformativeText.call_args.args[0]
        assert server.started is False
        watcher.start.assert_called_once_with(True, launch_guard=ANY)
        # Two for each attempt (port check and restart), none for the later polls.
        assert log.call_count == 2 * TrayIcon.MAX_AUTO_RESTARTS
        check_status()
        assert log.call_count == 2 * TrayIcon.MAX_AUTO_RESTARTS


def test_menu_is_built_when_a_module_status_cannot_be_read():
    module, _ = make_module("aw-server", 1)
    manager = make_manager(module)
    menu = MagicMock()
    with patch.object(module, "is_alive", side_effect=ValueError("bad port")):
        TrayIcon._build_modulemenu(SimpleNamespace(manager=manager), menu)
    menu.addAction.return_value.setChecked.assert_called_once_with(False)


def test_click_on_module_that_cannot_start_reports_instead_of_raising():
    """An exception escaping the menu's Qt slot ends aw-qt."""
    module = Module("aw-watcher-afk", Path("/gone/aw-watcher-afk"), "bundled")
    manager = make_manager(module)
    tray = make_tray(module, manager)
    tray.persist_toggles = True
    with ExitStack() as stack:
        box = stack.enter_context(patch("aw_qt.trayicon.QMessageBox"))
        persist = stack.enter_context(patch("aw_qt.trayicon.persist_module_autostart"))
        stack.enter_context(
            patch("aw_qt.manager.subprocess.Popen", side_effect=FileNotFoundError("gone"))
        )
        TrayIcon._on_module_clicked(tray, module)
    box.return_value.show.assert_called_once_with()
    assert "gone" in box.return_value.setText.call_args.args[0]
    persist.assert_not_called()
    assert module.started is False
    assert not manager._starting
