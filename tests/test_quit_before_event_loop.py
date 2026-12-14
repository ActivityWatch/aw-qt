"""SIGTERM/SIGINT must stop aw-qt even before the tray's event loop runs.

Before ``app.exec()`` starts, aw-qt can wait up to 10 s for a system tray and
then show a modal "no system tray" error. ``QApplication.quit()`` does nothing
until ``exec()`` runs, so a SIGTERM in that window stopped the modules but left
aw-qt running, holding its single-instance lock: the next start then refused
with "Another instance of aw-qt is already running". The bundle E2E restart
check hit this on Linux CI, which has no system tray.

Each case runs ``trayicon.run`` in a child process under the offscreen Qt
platform, which reports no system tray, and signals it from a timer.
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

    real_sleep = time.sleep
    # Shorten the 10 x 1 s tray wait; keep it long enough to land a signal in.
    trayicon.time.sleep = lambda s: real_sleep(float(os.environ["TRAY_WAIT_STEP"]))

    class Manager:
        stopped = 0

        def stop_all(self):
            Manager.stopped += 1

    manager = Manager()
    sig = getattr(signal, os.environ["SIGNAL"])
    threading.Timer(float(os.environ["SIGNAL_AFTER"]), os.kill, (os.getpid(), sig)).start()
    try:
        code = trayicon.run(manager, testing=True, port=5666)
    except SystemExit as e:
        code = e.code
    print(f"code={code} stopped={Manager.stopped}", flush=True)
    """
)


def run_child(sig: str, after: float, step: float) -> subprocess.CompletedProcess:
    env = dict(os.environ, QT_QPA_PLATFORM="offscreen", SIGNAL=sig)
    env.update(SIGNAL_AFTER=str(after), TRAY_WAIT_STEP=str(step))
    return subprocess.run(
        [sys.executable, "-c", CHILD],
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )


@pytest.mark.parametrize("sig", ["SIGTERM", "SIGINT"])
def test_signal_during_no_tray_dialog_exits(sig):
    # The 10 tray-wait steps take 0.1 s, so the signal lands in the dialog.
    try:
        out = run_child(sig, after=2.0, step=0.01)
    except subprocess.TimeoutExpired as e:
        pytest.fail(f"aw-qt ignored {sig} in the no-tray dialog: {e.stdout!r}")
    else:
        assert "code=0 stopped=1" in out.stdout, out


def test_sigterm_during_tray_wait_exits_without_the_dialog():
    # Each tray-wait step takes 0.5 s, so the signal lands in the wait loop.
    try:
        out = run_child("SIGTERM", after=1.0, step=0.5)
    except subprocess.TimeoutExpired as e:
        pytest.fail(f"aw-qt ignored SIGTERM in the tray wait: {e.stdout!r}")
    else:
        assert "code=0 stopped=1" in out.stdout, out
