"""Start and stop the web UI's stopwatch from the tray menu.

The timers are the same events that the web UI's Stopwatch page writes: one
event per timer in the bucket `aw-stopwatch`, with `running: true` until it is
stopped and its duration is filled in.
"""

import json
import logging
import threading
from typing import Any, Callable, Dict, List, Optional, Tuple

from PyQt6 import QtCore
from PyQt6.QtGui import QAction
from PyQt6.QtNetwork import QNetworkAccessManager, QNetworkReply, QNetworkRequest
from PyQt6.QtWidgets import QComboBox, QInputDialog, QMenu, QMessageBox, QWidget

logger = logging.getLogger(__name__)

BUCKET_ID = "aw-stopwatch"
# How many of the newest timers are looked at, for running ones and for labels
EVENT_LIMIT = 100
MAX_RUNNING_SHOWN = 5
MAX_RECENT_LABELS = 20
MAX_LABEL_LENGTH = 40
READ_TIMEOUT_MS = 500
WRITE_TIMEOUT_MS = 5000

_ISO = QtCore.Qt.DateFormat.ISODateWithMs


def _seconds_since(timestamp: str) -> float:
    started = QtCore.QDateTime.fromString(timestamp, _ISO)
    return max(0, started.msecsTo(QtCore.QDateTime.currentDateTimeUtc()) / 1000)


def _label(event: Dict[str, Any]) -> str:
    return str(event["data"].get("label") or "")


def _stop_text(event: Dict[str, Any]) -> str:
    label = " ".join(_label(event).split()) or "No label"
    if len(label) > MAX_LABEL_LENGTH:
        label = label[: MAX_LABEL_LENGTH - 1] + "…"
    minutes = int(_seconds_since(event["timestamp"]) // 60)
    # A single & would underline the next letter instead of being shown
    label = label.replace("&", "&&")
    return f"Stop “{label}” ({minutes // 60}:{minutes % 60:02})"


def _parse_timers(body: bytes) -> Optional[List[Dict[str, Any]]]:
    """The timers in the server's answer, newest first, or None if unreadable."""
    try:
        events = json.loads(body)
    except (ValueError, RecursionError):
        return None
    if not isinstance(events, list):
        return None
    return [
        e
        for e in events
        if isinstance(e, dict)
        and isinstance(e.get("data"), dict)
        and isinstance(e.get("timestamp"), str)
        and QtCore.QDateTime.fromString(e["timestamp"], _ISO).isValid()
    ]


class StopwatchMenu(QtCore.QObject):
    """The stopwatch's items in the tray menu.

    `server` returns the URL of the API (ending in `/api/0`) and its key, if it
    has one. It is asked before every request, as both can change while the tray
    runs, and on a worker thread, as it may have to wait for the server.
    `foreign` returns True when the server on our port is not ours. `refuse`
    does, too, and tells the user.
    """

    # A function to run on the Qt thread, emitted from the worker thread
    _resolved = QtCore.pyqtSignal(object)

    def __init__(
        self,
        menu: QMenu,
        server: Callable[[], Tuple[str, Optional[str]]],
        foreign: Callable[[], bool],
        refuse: Callable[[], bool],
        parent: QtCore.QObject,
        window: Optional[QWidget] = None,
    ) -> None:
        super().__init__(parent)
        self._menu = menu
        self._server = server
        self._foreign = foreign
        self._refuse = refuse
        self._window = window
        self._network = QNetworkAccessManager(self)
        # Without a reference, garbage collection drops a request before its answer
        self._replies: List[QNetworkReply] = []
        self._unanswered = 0
        self._resolved.connect(self._run)
        self._generation = 0
        self._timers: List[Dict[str, Any]] = []
        self._stop_actions: Dict[Any, QAction] = {}  # by the id of the timer
        self._dialog: Optional[QInputDialog] = None
        menu.addAction("Start stopwatch…", self.ask_and_start)
        # Items to stop a timer go in front of this
        self._end = menu.addSeparator()
        # Timers can also be started and stopped in the web UI
        menu.aboutToShow.connect(self.refresh)

    def _send(
        self,
        path: str,
        body: Any,
        done: Callable[[Optional[int], bytes], None],
        timeout_ms: int = WRITE_TIMEOUT_MS,
    ) -> None:
        """POST `body`, or GET if it is None. `done` gets the HTTP status, if any.

        Asynchronous, so a slow server never stalls the tray.
        """
        self._unanswered += 1

        def resolve() -> None:
            api_url, key = self._server()
            try:
                self._resolved.emit(
                    lambda: self._request(api_url + path, key, body, done, timeout_ms)
                )
            except RuntimeError:
                pass  # The tray icon was deleted meanwhile.

        threading.Thread(target=resolve, name="stopwatch-server", daemon=True).start()

    def _run(self, function: Callable[[], None]) -> None:
        function()

    def _request(
        self,
        url: str,
        key: Optional[str],
        body: Any,
        done: Callable[[Optional[int], bytes], None],
        timeout_ms: int,
    ) -> None:
        # Checked before every request: the server can be replaced by another
        # user's at any time, for example while the dialog is open.
        if self._foreign():
            self._unanswered -= 1
            if body is None:
                done(404, b"")  # There are no timers of ours
            else:
                self._refuse()
            return
        request = QNetworkRequest(QtCore.QUrl(url))
        request.setHeader(
            QNetworkRequest.KnownHeaders.ContentTypeHeader, "application/json"
        )
        # Don't take the key to wherever a redirect points
        request.setAttribute(
            QNetworkRequest.Attribute.RedirectPolicyAttribute,
            QNetworkRequest.RedirectPolicy.ManualRedirectPolicy,
        )
        if key:
            request.setRawHeader(
                b"Authorization", b"Bearer " + key.encode("utf-8")  # type: ignore[arg-type]
            )
        if body is None:
            reply = self._network.get(request)
        else:
            reply = self._network.post(
                request,
                QtCore.QByteArray(json.dumps(body).encode()),  # type: ignore[call-overload]
            )
        if reply is None:
            self._unanswered -= 1
            done(None, b"")
            return
        self._replies.append(reply)
        deadline = QtCore.QTimer(reply)
        deadline.setSingleShot(True)
        deadline.timeout.connect(reply.abort)
        deadline.start(timeout_ms)

        def finished() -> None:
            deadline.stop()
            status = reply.attribute(QNetworkRequest.Attribute.HttpStatusCodeAttribute)
            if reply.error() == QNetworkReply.NetworkError.OperationCanceledError:
                status = None  # Cut off by the deadline: the answer is not complete
            content = reply.readAll().data() if status is not None else b""
            self._replies.remove(reply)
            self._unanswered -= 1
            reply.deleteLater()
            done(status, content)

        reply.finished.connect(finished)

    def refresh(self) -> None:
        self._generation += 1
        generation = self._generation

        def done(status: Optional[int], content: bytes) -> None:
            if generation != self._generation or status is None:
                return  # A newer request is on its way, or the server is too slow
            if status == 404:
                self._show([])  # No timer was ever started
                return
            # After any other error the timers may still run: keep their items
            timers = _parse_timers(content) if status == 200 else None
            if timers is not None:
                self._show(timers)

        self._send(
            f"/buckets/{BUCKET_ID}/events?limit={EVENT_LIMIT}",
            None,
            done,
            READ_TIMEOUT_MS,
        )

    def _show(self, timers: List[Dict[str, Any]]) -> None:
        self._timers = timers
        newest = [e for e in timers if e["data"].get("running") is True and "id" in e]
        running = {e["id"]: e for e in newest[:MAX_RUNNING_SHOWN]}
        # The menu is usually open while the answer arrives. An item never turns
        # into another timer, and new ones go last, so a click hits what it aims at.
        for id in [id for id in self._stop_actions if id not in running]:
            action = self._stop_actions.pop(id)
            self._menu.removeAction(action)
            action.deleteLater()
        for id, event in reversed(running.items()):
            if id not in self._stop_actions:
                action = QAction(self._menu)
                action.triggered.connect(lambda _=False, id=id: self._stop(id))
                self._menu.insertAction(self._end, action)
                self._stop_actions[id] = action
            self._stop_actions[id].setText(_stop_text(event))

    def _recent_labels(self) -> List[str]:
        """Earlier labels, newest first, without those that are running now.

        Starting one of these again would count its time twice.
        """
        running = {
            _label(e).strip() for e in self._timers if e["data"].get("running") is True
        }
        labels = [_label(e) for e in self._timers]
        return list(
            dict.fromkeys(
                label
                for label in labels
                if label.strip() and label.strip() not in running
            )
        )[:MAX_RECENT_LABELS]

    def ask_and_start(self) -> None:
        """Ask for a label, with the last one filled in, and start a timer."""
        if self._refuse():
            return
        if self._dialog is None:
            dialog = QInputDialog(self._window)
            dialog.setWindowTitle("Start stopwatch")
            dialog.setLabelText("What are you working on?")
            dialog.setOkButtonText("Start")
            labels = self._recent_labels()
            if labels:
                dialog.setComboBoxEditable(True)
                dialog.setComboBoxItems(labels)
                # Without this the last label is shown, but not what gets started
                dialog.setTextValue(labels[0])
            dialog.textValueSelected.connect(self.start)
            dialog.finished.connect(self._dialog_finished)
            dialog.resize(360, dialog.sizeHint().height())
            self._dialog = dialog
            dialog.show()
            combo = dialog.findChild(QComboBox)
            if combo is not None:
                # It would complete a new "Report" to an earlier "Report for Bo"
                combo.setCompleter(None)  # type: ignore[arg-type]
                edit = combo.lineEdit()
                if edit is not None:
                    edit.selectAll()
        # aw-qt has no other window, so the dialog could open behind others
        self._dialog.raise_()
        self._dialog.activateWindow()

    def _dialog_finished(self) -> None:
        if self._dialog is not None:
            self._dialog.deleteLater()
            self._dialog = None

    def start(self, label: str) -> None:
        label = label.strip()
        # Like "Start new" in the web UI, go on with the tags of the same timer
        same = next((e for e in self._timers if label and _label(e).strip() == label), None)
        tags = same["data"].get("tags") if same else None
        event = {
            "timestamp": QtCore.QDateTime.currentDateTimeUtc().toString(_ISO),
            "duration": 0,
            "data": {
                "running": True,
                "label": label,
                "tags": tags if isinstance(tags, list) else [],
            },
        }

        def bucket_exists(status: Optional[int], _: bytes) -> None:
            if status is None:
                self._saved("start", status)
                return
            # 304 if it was there before. If it is missing now, saving fails.
            self._save(event, "start")

        self._send(
            f"/buckets/{BUCKET_ID}",
            {
                "client": "aw-qt",
                "type": "general.stopwatch",
                "hostname": "unknown",  # As the web UI creates it
            },
            bucket_exists,
        )

    def _stop(self, id: Any) -> None:
        if self._refuse():
            return

        def done(status: Optional[int], content: bytes) -> None:
            # The web UI may have stopped, renamed or deleted it since the menu
            # was filled: change the timer as it is now, or leave it alone.
            timers = _parse_timers(b"[" + content + b"]") if status == 200 else []
            if status not in (200, 404) or timers is None:
                self._saved("stop", status)
            elif timers and timers[0]["data"].get("running") is True:
                event = timers[0]
                event["duration"] = _seconds_since(event["timestamp"])
                event["data"]["running"] = False
                # An event with an id replaces the one that has it
                self._save({**event, "id": id}, "stop")
            else:
                self.refresh()

        self._send(f"/buckets/{BUCKET_ID}/events/{id}", None, done)

    def _save(self, event: Dict[str, Any], what: str) -> None:
        self._send(
            f"/buckets/{BUCKET_ID}/events",
            [event],
            lambda status, _: self._saved(what, status),
        )

    def _saved(self, what: str, status: Optional[int]) -> None:
        if status != 200:
            logger.error(f"Could not {what} the stopwatch (HTTP status {status})")
            box = QMessageBox(self._window)
            box.setAttribute(QtCore.Qt.WidgetAttribute.WA_DeleteOnClose)
            box.setIcon(QMessageBox.Icon.Warning)
            box.setText(f"Could not {what} the stopwatch. Is aw-server running?")
            box.show()
        self.refresh()
