"""SIGTERM/SIGINT must stop aw-qt even before the tray's event loop runs.

Before ``app.exec()`` starts, aw-qt can wait up to 10 s for a system tray. ``QApplication.quit()`` does nothing
until ``exec()`` runs, so a SIGTERM in that window stopped the modules but left
aw-qt running, holding its single-instance lock: the next start then refused
with "Another instance of aw-qt is already running". The bundle E2E restart
check hit this on Linux CI, which has no system tray.

Each case runs ``trayicon.run`` in a child process under the offscreen Qt
platform, which reports no system tray, and signals it once it reaches the
state under test: the first tray-wait step, or the open "no system tray" message.
"""

import os
import subprocess
import sys
import textwrap

import pytest

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="POSIX signals")

CHILD = textwrap.dedent(
    """
    import os, signal, sys, threading, time
    from aw_qt import trayicon

    sig = getattr(signal, os.environ["SIGNAL"])
    phase = os.environ["PHASE"]
    state = {"sent_in": None}

    def send(where):
        state["sent_in"] = where
        os.kill(os.getpid(), sig)

    real_sleep = time.sleep

    def tray_wait_sleep(s):
        # run() installs its signal handlers before the tray wait, so a signal
        # sent from the first wait step lands in the wait itself.
        if phase == "wait" and state["sent_in"] is None:
            send("wait")
        real_sleep(0.01)

    trayicon.time.sleep = tray_wait_sleep

    real_message = trayicon._show_no_tray_message
    singleShot = trayicon.QtCore.QTimer.singleShot

    def click(name):
        # Only once the modules are supervised while the message is open.
        if not Manager.checked:
            singleShot(100, lambda: click(name))
            return
        box = trayicon.QApplication.activeWindow()
        if name == "close":
            box.close()
        else:
            {b.text().replace("&", ""): b for b in box.buttons()}[name].click()
        state["stopped_after_click"] = Manager.stopped
        if name != "Quit":
            # Still running: only the signal ends it.
            singleShot(500, lambda: send(name))

    def message(*args):
        if phase == "pre-dialog":
            # After run()'s last check, before the event loop runs.
            send("pre-dialog")
        real_message(*args)
        box = args[1].findChild(trayicon.QMessageBox)
        print(box.text(), [b.text() for b in box.buttons()], flush=True)
        if phase in ("dialog", "refused"):
            # Signal only once the event loop is running.
            threading.Timer(0.5, send, (phase,)).start()
        elif phase in ("OK", "close", "Open Dashboard", "Quit"):
            singleShot(200, lambda: click(phase))

    trayicon._show_no_tray_message = message
    trayicon.autostart.is_supported = lambda: False
    trayicon.TrayIcon._open_dashboard = lambda self: state.update(dashboard=True)

    class Manager:
        stopped = 0
        checked = 0
        modules = modules_bundled = modules_system = []
        foreign_server_port = 5600 if phase == "refused" else None

        def stop_all(self):
            Manager.stopped += 1

        def retry_given_up(self):
            pass

        def get_unexpected_stops(self):
            Manager.checked += 1
            return []

    manager = Manager()
    try:
        code = trayicon.run(manager, testing=True, port=1)
    except SystemExit as e:
        code = e.code
    print(f"code={code} stopped={Manager.stopped} sent_in={state['sent_in']} "
          f"after_click={state.get('stopped_after_click')} "
          f"dashboard={state.get('dashboard', False)}", flush=True)
    """
)


def run_child(sig: str, phase: str) -> subprocess.CompletedProcess:
    env = dict(os.environ, QT_QPA_PLATFORM="offscreen", SIGNAL=sig, PHASE=phase)
    return subprocess.run(
        [sys.executable, "-c", CHILD],
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )


@pytest.mark.parametrize("sig", ["SIGTERM", "SIGINT"])
def test_signal_during_no_tray_dialog_exits(sig):
    try:
        out = run_child(sig, "dialog")
    except subprocess.TimeoutExpired as e:
        pytest.fail(f"aw-qt ignored {sig} in the no-tray dialog: {e.stdout!r}")
    else:
        assert "code=0 stopped=1 sent_in=dialog" in out.stdout, out


def test_sigterm_during_tray_wait_exits_without_the_dialog():
    try:
        out = run_child("SIGTERM", "wait")
    except subprocess.TimeoutExpired as e:
        pytest.fail(f"aw-qt ignored SIGTERM in the tray wait: {e.stdout!r}")
    else:
        assert "code=0 stopped=1 sent_in=wait" in out.stdout, out


@pytest.mark.parametrize("how", ["OK", "close", "Open Dashboard"])
def test_without_a_tray_aw_qt_goes_on_recording(how):
    # Closing the message leaves the modules running and supervised.
    try:
        out = run_child("SIGTERM", how)
    except subprocess.TimeoutExpired as e:
        pytest.fail(f"no supervision, or the signal was ignored: {e.stdout!r}")
    else:
        assert f"code=0 stopped=1 sent_in={how} after_click=0" in out.stdout, out
        assert f"dashboard={how == 'Open Dashboard'}" in out.stdout, out


def test_quit_in_the_no_tray_message_stops_the_modules():
    try:
        out = run_child("SIGTERM", "Quit")
    except subprocess.TimeoutExpired as e:
        pytest.fail(f"aw-qt went on running after Quit: {e.stdout!r}")
    else:
        assert "code=0 stopped=1 sent_in=None after_click=1" in out.stdout, out


def test_no_tray_message_does_not_claim_to_record_after_a_refusal():
    # The server on the port is another user's: nothing records, and its
    # dashboard is not ours to open.
    try:
        out = run_child("SIGTERM", "refused")
    except subprocess.TimeoutExpired as e:
        pytest.fail(f"aw-qt ignored SIGTERM: {e.stdout!r}")
    else:
        assert "ActivityWatch is not recording." in out.stdout, out
        assert "Open Dashboard" not in out.stdout, out
        assert "code=0 stopped=1 sent_in=refused" in out.stdout, out


def test_signal_just_before_the_no_tray_dialog_exits():
    # The signal is handled after run()'s last check but before the
    # event loop runs, so only the 0 ms re-check inside that loop can end it.
    try:
        out = run_child("SIGTERM", "pre-dialog")
    except subprocess.TimeoutExpired as e:
        pytest.fail(f"aw-qt ignored SIGTERM just before the no-tray dialog: {e.stdout!r}")
    else:
        assert "code=0 stopped=1 sent_in=pre-dialog" in out.stdout, out


def test_run_resets_a_quit_left_over_from_an_earlier_exit(monkeypatch):
    from aw_qt import trayicon

    monkeypatch.setattr(trayicon, "_quit_requested", True)

    class Stop(Exception):
        pass

    def stop(*args, **kwargs):
        raise Stop

    monkeypatch.setattr(trayicon, "QApplication", stop)
    with pytest.raises(Stop):
        trayicon.run(object())
    assert trayicon._quit_requested is False
