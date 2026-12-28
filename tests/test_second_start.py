"""Somebody who starts aw-qt and sees nothing starts it again: open the dashboard."""

import http.client
import importlib
import os
import subprocess
import sys
import textwrap
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from click.testing import CliRunner
from PyQt6 import QtCore
from PyQt6.QtGui import QIcon
from PyQt6.QtWidgets import QApplication

from aw_qt import second_start, trayicon
from aw_qt.config import AwQtSettings, is_first_start


@pytest.fixture(scope="module")
def app():
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    return QApplication.instance() or QApplication([])


@pytest.fixture
def tray(app):
    manager = MagicMock(modules=[], foreign_server_port=None)
    icon = trayicon.TrayIcon(manager, QIcon(), port=5600)
    icon._show_refusal = MagicMock()
    with patch.object(trayicon, "open_webui") as opened, patch.object(
        trayicon, "wait_for_server", return_value=True
    ) as wait:
        yield SimpleNamespace(icon=icon, opened=opened, wait=wait, manager=manager)
        for timer in icon.findChildren(QtCore.QTimer):
            timer.stop()


def run_for(app, ms):
    loop = QtCore.QEventLoop()
    QtCore.QTimer.singleShot(ms, loop.quit)
    loop.exec()


@pytest.fixture
def after_login(monkeypatch):
    monkeypatch.setattr(trayicon, "LOGIN_SECONDS", 0)


def test_second_start_opens_the_dashboard_once(app, tray, after_login):
    tray.icon.watch_for_second_start()
    run_for(app, 700)
    tray.opened.assert_not_called()

    second_start.request_dashboard("default")
    run_for(app, 1300)
    tray.opened.assert_called_once_with("http://localhost:5600")


def test_two_login_entries_do_not_open_the_dashboard(app, tray):
    tray.icon.watch_for_second_start()
    second_start.request_dashboard("default")
    run_for(app, 700)
    tray.opened.assert_not_called()

    # A person goes on trying
    second_start.request_dashboard("default")
    run_for(app, 1300)
    tray.opened.assert_called_once_with("http://localhost:5600")


def test_request_from_before_this_start_is_dropped():
    main_module = importlib.import_module("aw_qt.main")
    second_start.request_dashboard("default")
    lock = main_module._acquire_single_instance_lock("default")
    lock.unlock()
    assert not second_start.take_request("default")


def test_a_login_entry_that_comes_while_the_modules_start_counts(app, tray):
    # The server and the tray can take longer to start than the second entry
    second_start.request_dashboard("default")
    tray.icon.watch_for_second_start()
    run_for(app, 700)
    tray.opened.assert_not_called()

    # So the first try of a person opens the dashboard
    second_start.request_dashboard("default")
    run_for(app, 1300)
    tray.opened.assert_called_once_with("http://localhost:5600")


def test_no_dashboard_without_an_answer_from_the_server(app, tray):
    tray.wait.return_value = False
    tray.icon.open_dashboard_when_ready()
    run_for(app, 200)
    tray.opened.assert_not_called()


def test_the_server_of_somebody_else_is_not_opened(app, tray):
    tray.manager.foreign_server_port = 5600
    tray.icon.open_dashboard_when_ready()
    run_for(app, 200)
    tray.opened.assert_not_called()
    tray.icon._show_refusal.assert_called_once_with()


def test_the_server_turns_out_to_be_somebody_elses_during_the_wait(app, tray):
    def wait(port):
        tray.manager.foreign_server_port = port
        return True

    tray.wait.side_effect = wait
    tray.icon.open_dashboard_when_ready()
    run_for(app, 200)
    tray.opened.assert_not_called()
    tray.icon._show_refusal.assert_called_once_with()


def test_a_failed_wait_does_not_block_the_next_request(app, tray):
    tray.wait.side_effect = [http.client.BadStatusLine("x"), True]
    tray.icon.open_dashboard_when_ready()
    run_for(app, 200)
    tray.opened.assert_not_called()
    tray.icon.open_dashboard_when_ready()
    run_for(app, 200)
    tray.opened.assert_called_once_with("http://localhost:5600")


def test_profiles_do_not_see_each_others_requests():
    second_start.request_dashboard("testing")
    assert not second_start.take_request("default")
    assert second_start.take_request("testing")


def test_a_restarting_systemd_unit_does_not_open_tabs(monkeypatch):
    monkeypatch.setenv("SYSTEMD_EXEC_PID", str(os.getpid()))
    monkeypatch.setattr(second_start, "_own_unit", lambda: "activitywatch.service")
    second_start.request_dashboard("default")
    assert not second_start.take_request("default")

    # KDE's menu starts each app in a unit of its own
    unit = "app-aw\\x2dqt@0c5b6e2f.service"
    monkeypatch.setattr(second_start, "_own_unit", lambda: unit)
    second_start.request_dashboard("default")
    assert second_start.take_request("default")

    # GNOME is a unit itself: what it starts inherits its variable
    monkeypatch.setenv("SYSTEMD_EXEC_PID", str(os.getppid()))
    second_start.request_dashboard("default")
    assert second_start.take_request("default")


def test_first_start_is_the_one_without_a_config_file():
    assert is_first_start("default")
    AwQtSettings()
    assert not is_first_start("default")


@pytest.mark.parametrize("args, asked", [([], True), (["--no-gui"], False)])
def test_the_second_process_asks_the_first(tmp_path, monkeypatch, args, asked):
    monkeypatch.setenv("AW_PROFILE", "default")
    main_module = importlib.import_module("aw_qt.main")
    lock_dir = tmp_path / "data" / "activitywatch" / "aw-qt"
    lock_dir.mkdir(parents=True, exist_ok=True)
    # QLockFile lets one process take its own lock twice on some systems
    holder = subprocess.Popen(
        [
            sys.executable,
            "-c",
            textwrap.dedent(
                """
                import sys, time
                from PyQt6.QtCore import QLockFile
                lock = QLockFile(sys.argv[1]); lock.setStaleLockTime(0)
                print(lock.tryLock(0), flush=True); time.sleep(60)
                """
            ),
            str(lock_dir / "aw-qt.lock"),
        ],
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        assert holder.stdout.readline().strip() == "True"
        with patch.object(main_module, "setup_logging"), patch.object(
            main_module.subprocess, "call"
        ):
            result = CliRunner().invoke(main_module.main, args)
    finally:
        holder.kill()
        holder.wait()
    assert result.exit_code == 1
    assert "already running" in result.output
    assert second_start.take_request("default") is asked
