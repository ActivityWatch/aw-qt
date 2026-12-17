"""SIGTERM/SIGINT must stop aw-qt even before the tray's event loop runs.

Before ``app.exec()`` starts, aw-qt can wait up to 10 s for a system tray and
then show a modal "no system tray" error. ``QApplication.quit()`` does nothing
until ``exec()`` runs, so a SIGTERM in that window stopped the modules but left
aw-qt running, holding its single-instance lock: the next start then refused
with "Another instance of aw-qt is already running". The bundle E2E restart
check hit this on Linux CI, which has no system tray.

Each case runs ``trayicon.run`` in a child process under the offscreen Qt
platform, which reports no system tray, and signals it once it reaches the
state under test: the first tray-wait step, or the open dialog.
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

    real_critical = trayicon.QMessageBox.critical

    def critical(*args, **kwargs):
        # Signal only once the modal dialog's own event loop is running.
        if phase == "dialog":
            threading.Timer(0.5, send, ("dialog",)).start()
        elif phase in ("dismiss", "dismiss-then-signal"):
            # The user closes the dialog: no signal, no quit request.
            def close_dialog():
                state["sent_in"] = phase
                trayicon.QApplication.activeModalWidget().done(0)

            trayicon.QtCore.QTimer.singleShot(200, close_dialog)
        elif phase == "pre-dialog":
            # After run()'s last check, before the dialog's loop exists.
            send("pre-dialog")
        return real_critical(*args, **kwargs)

    trayicon.QMessageBox.critical = critical

    class Manager:
        stopped = 0

        def stop_all(self):
            Manager.stopped += 1
            if phase == "dismiss-then-signal" and Manager.stopped == 1:
                # systemd stop / Ctrl+C lands while the modules are stopping.
                os.kill(os.getpid(), sig)

    manager = Manager()
    try:
        code = trayicon.run(manager, testing=True, port=5666)
    except SystemExit as e:
        code = e.code
    print(f"code={code} stopped={Manager.stopped} sent_in={state['sent_in']}", flush=True)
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


def test_closing_the_no_tray_dialog_stops_the_modules():
    # The modules were autostarted before run(). Raising SystemExit here
    # skipped main()'s stop_all(), so the server and watchers kept running
    # with no aw-qt left to restart a crashed one.
    try:
        out = run_child("SIGTERM", "dismiss")
    except subprocess.TimeoutExpired as e:
        pytest.fail(f"aw-qt hung after the no-tray dialog closed: {e.stdout!r}")
    else:
        assert "code=1 stopped=1 sent_in=dismiss" in out.stdout, out


def test_signal_while_stopping_after_the_no_tray_dialog_exits_zero():
    # A quit requested during that stop is not a failed start.
    try:
        out = run_child("SIGTERM", "dismiss-then-signal")
    except subprocess.TimeoutExpired as e:
        pytest.fail(f"aw-qt hung stopping after the no-tray dialog: {e.stdout!r}")
    else:
        assert "code=0 stopped=2 sent_in=dismiss-then-signal" in out.stdout, out


def test_signal_just_before_the_no_tray_dialog_exits():
    # The signal is handled after run()'s last check but before the dialog's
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
