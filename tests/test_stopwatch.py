"""The stopwatch in the tray menu, against a small server with the same API."""

import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import MagicMock, patch

import pytest
from PyQt6 import QtCore
from PyQt6.QtCore import Qt
from PyQt6.QtGui import QIcon
from PyQt6.QtTest import QTest
from PyQt6.QtWidgets import QApplication, QComboBox, QLineEdit

from aw_qt.trayicon import TrayIcon


@pytest.fixture(scope="module")
def app():
    with pytest.MonkeyPatch.context() as env:
        env.setenv("QT_QPA_PLATFORM", "offscreen")
        instance = QApplication.instance() or QApplication([])
        # Otherwise closing the dialog ends the next event loop
        instance.setQuitOnLastWindowClosed(False)
        yield instance


@pytest.fixture
def server():
    """Holds the events of one bucket, None while there is no bucket."""
    state = {"events": None, "fail": None, "fail_read": None, "keys": [], "bucket": None}

    class Handler(BaseHTTPRequestHandler):
        def answer(self, status, body=None):
            self.send_response(status)
            content = b"" if status == 304 else json.dumps(body).encode()
            self.send_header("Content-Length", str(len(content)))
            self.end_headers()
            self.wfile.write(content)

        def do_GET(self):
            if self.path.startswith("/api/0/settings/"):
                return self.answer(404, {})  # Read by other items of the menu
            state["keys"].append(self.headers.get("Authorization"))
            if state["fail_read"]:
                return self.answer(state["fail_read"], {})
            path, _, rest = self.path.partition("/events")
            assert path == "/api/0/buckets/aw-stopwatch"
            if state["events"] is None:
                return self.answer(404, {"message": "no such bucket"})
            if rest.startswith("/"):
                found = [e for e in state["events"] if str(e["id"]) == rest[1:]]
                return self.answer(200, found[0]) if found else self.answer(404, None)
            return self.answer(
                200, sorted(state["events"], key=lambda e: e["timestamp"], reverse=True)
            )

        def do_POST(self):
            state["keys"].append(self.headers.get("Authorization"))
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            if state["fail"]:
                return self.answer(state["fail"], {})
            if self.path == "/api/0/buckets/aw-stopwatch":
                if state["events"] is not None:
                    return self.answer(304)
                state["bucket"], state["events"] = body, []
                return self.answer(200)
            assert self.path == "/api/0/buckets/aw-stopwatch/events"
            for event in body:
                if "id" in event:
                    state["events"] = [
                        e for e in state["events"] if e["id"] != event["id"]
                    ]
                else:
                    event["id"] = len(state["events"]) + 1
                state["events"].append(event)
            return self.answer(200)

        def log_message(self, *args):
            pass

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    state["port"] = httpd.server_port
    yield state
    httpd.shutdown()
    httpd.server_close()
    thread.join()


@pytest.fixture
def tray(app, server):
    manager = MagicMock(foreign_server_port=None, modules=[])
    with patch("aw_qt.trayicon.autostart.is_supported", return_value=False), patch(
        "aw_qt.trayicon.QtCore.QTimer.singleShot"
    ):
        instance = TrayIcon(manager, QIcon(), port=server["port"])
    yield instance
    if instance._stopwatch._dialog is not None:
        instance._stopwatch._dialog.reject()
    instance.deleteLater()


def settle(app, tray):
    """Run until every request, and those that follow from it, is answered."""
    deadline = time.monotonic() + 5
    while tray._stopwatch._unanswered:
        assert time.monotonic() < deadline
        app.processEvents()
        time.sleep(0.001)


def open_menu(app, tray):
    tray.contextMenu().aboutToShow.emit()
    settle(app, tray)
    return [a for a in tray.contextMenu().actions() if a.text().startswith("Stop “")]


def choose_start(tray):
    action = next(
        a for a in tray.contextMenu().actions() if a.text() == "Start stopwatch…"
    )
    action.trigger()
    return tray._stopwatch._dialog


def timer(id, label, minutes_ago, running=True, **data):
    started = QtCore.QDateTime.currentDateTimeUtc().addSecs(-60 * minutes_ago)
    # Like aw-server-rust, which sends nanoseconds
    timestamp = started.toString("yyyy-MM-ddTHH:mm:ss.zzz") + "456789Z"
    return {
        "id": id,
        "timestamp": timestamp,
        "duration": 0 if running else 60,
        "data": {"label": label, "running": running, **data},
    }


def test_first_timer_is_started_and_stopped(app, tray, server):
    assert open_menu(app, tray) == []
    dialog = choose_start(tray)
    QTest.keyClicks(dialog.findChild(QLineEdit), " Report ")
    QTest.keyClick(dialog, Qt.Key.Key_Return)
    settle(app, tray)

    assert server["bucket"]["type"] == "general.stopwatch"
    assert server["bucket"]["hostname"] == "unknown"
    [event] = server["events"]
    assert event["data"] == {"running": True, "label": "Report", "tags": []}
    assert event["timestamp"].endswith("Z")

    [stop] = open_menu(app, tray)
    assert stop.text() == "Stop “Report” (0:00)"
    stop.trigger()
    settle(app, tray)
    assert len(server["events"]) == 1
    assert server["events"][0]["data"]["running"] is False
    assert open_menu(app, tray) == []


def test_timer_from_the_web_ui_is_stopped_with_its_whole_duration(app, tray, server):
    server["events"] = [
        timer(1, "web & mail", 62, tags=["a"], note="kept"),
        timer(2, "other", 5),
    ]
    web, other = open_menu(app, tray)
    assert other.text() == "Stop “other” (0:05)"
    assert web.text() == "Stop “web && mail” (1:02)"
    web.trigger()
    settle(app, tray)

    stopped = next(e for e in server["events"] if e["id"] == 1)
    assert stopped["duration"] == pytest.approx(62 * 60, abs=5)
    assert stopped["data"] == {
        "label": "web & mail", "running": False, "tags": ["a"], "note": "kept",
    }
    assert [a.text() for a in open_menu(app, tray)] == ["Stop “other” (0:05)"]


@pytest.mark.parametrize("elsewhere", ["stopped", "deleted"])
def test_timer_that_ended_elsewhere_is_left_alone(app, tray, server, elsewhere):
    server["events"] = [timer(1, "Report", 120)]
    [stop] = open_menu(app, tray)
    now = [timer(1, "Renamed", 120, running=False)] if elsewhere == "stopped" else []
    server["events"] = list(now)
    with patch("aw_qt.stopwatch.QMessageBox") as box:
        stop.trigger()
        settle(app, tray)
    box.assert_not_called()
    assert server["events"] == now
    assert tray._stopwatch._stop_actions == {}


def test_timer_renamed_elsewhere_keeps_its_new_name(app, tray, server):
    server["events"] = [timer(1, "Report", 120)]
    [stop] = open_menu(app, tray)
    server["events"] = [timer(1, "Renamed", 120)]
    stop.trigger()
    settle(app, tray)
    [event] = server["events"]
    assert event["data"] == {"label": "Renamed", "running": False}


def test_item_stays_with_its_timer_when_a_newer_one_appears(app, tray, server):
    server["events"] = [timer(1, "old", 9)]
    [stop] = open_menu(app, tray)
    server["events"].append(timer(2, "new", 1))
    texts = [a.text() for a in open_menu(app, tray)]
    assert texts == ["Stop “old” (0:09)", "Stop “new” (0:01)"]
    stop.trigger()
    settle(app, tray)
    running = [e["id"] for e in server["events"] if e["data"]["running"]]
    assert running == [2]


def test_enter_goes_on_with_the_last_label_and_its_tags(app, tray, server):
    server["events"] = [
        timer(1, "older", 90, running=False),
        timer(2, "last ", 60, running=False, tags=["work"]),
    ]
    open_menu(app, tray)
    dialog = choose_start(tray)
    combo = dialog.findChild(QComboBox)
    assert [combo.itemText(i) for i in range(combo.count())] == ["last ", "older"]
    QTest.keyClick(dialog, Qt.Key.Key_Return)
    settle(app, tray)
    data = server["events"][-1]["data"]
    assert data == {"running": True, "label": "last", "tags": ["work"]}


def test_running_label_is_not_offered_again(app, tray, server):
    server["events"] = [
        timer(1, "earlier", 90, running=False),
        timer(2, "Report", 60, running=False),
        timer(3, "Report", 5),
    ]
    open_menu(app, tray)
    combo = choose_start(tray).findChild(QComboBox)
    assert [combo.itemText(i) for i in range(combo.count())] == ["earlier"]


def test_typed_label_is_not_completed_to_an_earlier_one(app, tray, server):
    server["events"] = [timer(1, "Report for Bo", 60, running=False, tags=["work"])]
    open_menu(app, tray)
    dialog = choose_start(tray)
    QTest.keyClicks(dialog.findChild(QComboBox).lineEdit(), "report")
    QTest.keyClick(dialog, Qt.Key.Key_Return)
    settle(app, tray)
    data = server["events"][-1]["data"]
    assert data == {"running": True, "label": "report", "tags": []}


def test_cancel_starts_nothing(app, tray, server):
    dialog = choose_start(tray)
    assert choose_start(tray) is dialog  # a second click shows the same dialog
    QTest.keyClick(dialog, Qt.Key.Key_Escape)
    settle(app, tray)
    assert server["events"] is None
    assert tray._stopwatch._dialog is None


@pytest.mark.parametrize("label, text", [("", "No label"), ("x" * 99, "x" * 39 + "…")])
def test_odd_labels_fit_in_the_menu(app, tray, server, label, text):
    server["events"] = [timer(1, label, 0)]
    assert [a.text() for a in open_menu(app, tray)] == [f"Stop “{text}” (0:00)"]


@pytest.mark.parametrize(
    "events", [{}, [1], [{"id": 1}], [{"id": 1, "timestamp": "x", "data": {"running": True}}]],
)
def test_unreadable_answers_show_no_timer(app, tray, server, events):
    with patch("aw_qt.stopwatch.json.loads", return_value=events):
        tray._stopwatch.refresh()
        server["events"] = []
        settle(app, tray)
    assert tray._stopwatch._stop_actions == {}


@pytest.mark.parametrize("status", [401, 500])
def test_timers_stay_in_the_menu_when_reading_fails(app, tray, server, status):
    server["events"] = [timer(1, "Report", 3)]
    open_menu(app, tray)
    server["fail_read"] = status
    assert [a.text() for a in open_menu(app, tray)] == ["Stop “Report” (0:03)"]


def test_failure_to_save_is_shown_and_the_timer_stays(app, tray, server):
    server["events"] = [timer(1, "Report", 3)]
    [stop] = open_menu(app, tray)
    server["fail"] = 500
    with patch("aw_qt.stopwatch.QMessageBox") as box:
        stop.trigger()
        settle(app, tray)
    box.return_value.setText.assert_called_once_with(
        "Could not stop the stopwatch. Is aw-server running?"
    )
    assert [a.text() for a in open_menu(app, tray)] == ["Stop “Report” (0:03)"]


def test_api_key_is_sent(app, tray, server):
    with patch(
        "aw_qt.trayicon._server_auth", return_value=("127.0.0.1", "secret")
    ):
        open_menu(app, tray)
        tray._stopwatch.start("Report")
        settle(app, tray)
    assert len(server["keys"]) == 4  # read, bucket, event, read
    assert set(server["keys"]) == {"Bearer secret"}


def test_slow_look_up_of_the_key_does_not_hold_up_the_menu(app, tray, server):
    server["events"] = [timer(1, "Report", 3)]
    release = threading.Event()

    def auth(*args):
        release.wait(5)

    with patch("aw_qt.trayicon._server_auth", side_effect=auth):
        begin = time.monotonic()
        tray.contextMenu().aboutToShow.emit()
        assert time.monotonic() - begin < 1
        release.set()
        settle(app, tray)
    assert len(tray._stopwatch._stop_actions) == 1


def test_key_goes_to_the_address_it_was_checked_for(tray):
    with patch("aw_qt.trayicon._server_auth", return_value=("::1", "secret")):
        url, key = tray._api_server()
    assert (url, key) == (f"http://[::1]:{tray.port}/api/0", "secret")


def test_nothing_is_written_to_another_users_server(app, tray, server):
    server["events"] = [timer(1, "theirs", 3)]
    [stop] = open_menu(app, tray)
    before = json.dumps(server["events"])
    tray.manager.foreign_server_port = server["port"]
    with patch.object(tray, "_show_refusal") as refusal:
        stop.trigger()
        assert choose_start(tray) is None
        settle(app, tray)
    assert refusal.call_count == 2
    assert json.dumps(server["events"]) == before


def test_open_dialog_does_not_write_to_another_users_server(app, tray, server):
    dialog = choose_start(tray)
    tray.manager.foreign_server_port = server["port"]
    with patch.object(tray, "_show_refusal") as refusal:
        QTest.keyClicks(dialog.findChild(QLineEdit), "Report")
        QTest.keyClick(dialog, Qt.Key.Key_Return)
        settle(app, tray)
    refusal.assert_called_once()
    assert server["events"] is None
    assert server["keys"] == []  # not even asked


def test_another_users_timers_are_not_shown(app, tray, server):
    server["events"] = [timer(1, "theirs", 3)]
    tray.manager.foreign_server_port = server["port"]
    with patch.object(tray, "_show_refusal") as refusal:
        assert open_menu(app, tray) == []
    refusal.assert_not_called()  # opening the menu is no reason for a message
    assert server["keys"] == []
