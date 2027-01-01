"""SIGTERM/SIGINT while ``manager.autostart()`` is running must stop the modules.

``main()`` spawned the server and watchers before any signal handler existed;
``trayicon.run()`` installs its own only afterwards. A SIGTERM in that window
killed aw-qt with -15 and left the children running (ActivityWatch/aw-qt#170,
seen as "5 child process(es) survived SIGTERM after the restart" on the
research Qt macOS bundle legs).

The child runs the real ``aw_qt.main.main`` and real ``Manager``/``Module``
spawn code with one synthetic module, and signals itself right after autostart
has spawned it, while the rest of startup is still pending.
"""

import os
import signal
import subprocess
import sys
import textwrap
import time

import pytest

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="POSIX signals")

CHILD = textwrap.dedent(
    """
    import os, signal, sys, time
    from pathlib import Path
    from types import SimpleNamespace
    from unittest.mock import patch

    import aw_qt.main  # the package re-exports the click command as ``main``
    from aw_qt.manager import Manager, Module

    aw_main = sys.modules["aw_qt.main"]
    sig = getattr(signal, os.environ["SIGNAL"])
    fake = Module("aw-fake-watcher", Path(os.environ["FAKE_MODULE"]), "system")

    def discover(self):
        self.modules = [fake]

    real_autostart = Manager.autostart

    def slow_autostart(self, *args, **kwargs):
        real_autostart(self, *args, **kwargs)
        # Let the module reach its script (it records its pid), so the test
        # can tell a stopped module from one that never ran.
        pidfile = Path(os.environ["PIDFILE"])
        deadline = time.monotonic() + 5
        while not pidfile.exists() and time.monotonic() < deadline:
            time.sleep(0.02)
        os.kill(os.getpid(), sig)  # signal lands while startup is still running
        time.sleep(30)  # the rest of startup; must be interrupted by the signal

    settings = SimpleNamespace(
        autostart_modules=["aw-fake-watcher"], port=5666, autostart_on_first_run=False
    )
    with patch.object(Manager, "discover_modules", discover), patch.object(
        Manager, "autostart", slow_autostart
    ), patch.object(aw_main, "AwQtSettings", lambda **kw: settings), patch.object(
        aw_main, "_acquire_single_instance_lock", lambda *a, **kw: None
    ), patch.object(aw_main, "setup_logging", lambda *a, **kw: None):
        aw_main.main.main(["--testing", "--no-gui"], standalone_mode=False)
    """
)


# Same real main()/Manager/Module path, but the signal lands inside the launch:
# right after ``Popen`` returns, before ``Module.started`` is set. Exiting there
# orphans the child, since stop() ignores a module that is not yet started.
CHILD_IN_LAUNCH = textwrap.dedent(
    """
    import os, signal, subprocess, sys
    from pathlib import Path
    from types import SimpleNamespace
    from unittest.mock import patch

    import aw_qt.main
    from aw_qt.manager import Manager, Module

    aw_main = sys.modules["aw_qt.main"]
    sig = getattr(signal, os.environ["SIGNAL"])
    fake = Module("aw-fake-watcher", Path(os.environ["FAKE_MODULE"]), "system")

    def discover(self):
        self.modules = [fake]

    real_popen = subprocess.Popen

    class SignallingPopen(real_popen):
        def __init__(self, args, *a, **kw):
            # Only the synthetic module: main() also spawns e.g. syslog on macOS.
            ours = args[0] == os.environ["FAKE_MODULE"]
            if ours and os.environ.get("BEFORE_FORK"):
                os.kill(os.getpid(), sig)  # launch admitted, child not forked yet
            super().__init__(args, *a, **kw)
            if ours:
                Path(os.environ["PIDFILE"] + ".launch").write_text(str(self.pid))
                if not os.environ.get("BEFORE_FORK"):
                    os.kill(os.getpid(), sig)  # handler runs before started is set

    # INTERACTIVE: start the module from the -i prompt instead of autostart.
    interactive = bool(os.environ.get("INTERACTIVE"))
    settings = SimpleNamespace(
        autostart_modules=[] if interactive else ["aw-fake-watcher"],
        port=None,
        autostart_on_first_run=False,
    )
    argv = ["--testing", "-i"] if interactive else ["--testing", "--no-gui"]
    with patch.object(Manager, "discover_modules", discover), patch.object(
        subprocess, "Popen", SignallingPopen
    ), patch.object(aw_main, "AwQtSettings", lambda **kw: settings), patch.object(
        aw_main, "_acquire_single_instance_lock", lambda *a, **kw: None
    ), patch.object(aw_main, "setup_logging", lambda *a, **kw: None):
        aw_main.main.main(argv, standalone_mode=False)
    """
)


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


@pytest.mark.parametrize(
    "child,mode",
    [
        (CHILD, ""),
        (CHILD_IN_LAUNCH, ""),
        (CHILD_IN_LAUNCH, "BEFORE_FORK"),
        (CHILD_IN_LAUNCH, "INTERACTIVE"),
    ],
    ids=["after-spawn", "in-launch", "before-fork", "interactive-start"],
)
@pytest.mark.parametrize("sig", ["SIGTERM", "SIGINT"])
def test_signal_during_autostart_leaves_no_children(sig, child, mode, tmp_path):
    pidfile = tmp_path / "child.pid"
    script = tmp_path / "aw-fake-watcher"
    script.write_text(f"#!/bin/sh\necho $$ > {pidfile}\nexec sleep 60\n")
    script.chmod(0o755)

    env = dict(os.environ, SIGNAL=sig, FAKE_MODULE=str(script), PIDFILE=str(pidfile))
    for name in ("BEFORE_FORK", "INTERACTIVE"):
        env.pop(name, None)
    if mode:
        env[mode] = "1"
    try:
        # Output goes to files, not pipes: a surviving module would inherit the
        # pipe and keep ``run`` waiting on it, hiding the failure as a hang.
        with open(tmp_path / "out.txt", "w") as out:
            proc = subprocess.run(
                [sys.executable, "-c", child],
                env=env,
                # The -i prompt starts the module; without the fix it then reads
                # EOF (or blocks) instead of exiting on the recorded signal.
                input="start aw-fake-watcher\n" if mode == "INTERACTIVE" else None,
                text=True,
                stdout=out,
                stderr=subprocess.STDOUT,
                timeout=30,
            )
        # Before the fix: -15 (SIGTERM) or a KeyboardInterrupt traceback, and
        # the synthetic module keeps running.
        assert proc.returncode == 0, (
            proc.returncode,
            (tmp_path / "out.txt").read_text(),
        )
        # The in-launch child records the pid it was spawned with; the script's
        # own pidfile can be missing or half-written if it was stopped early.
        launch_pidfile = tmp_path / "child.pid.launch"
        pid = int((launch_pidfile if launch_pidfile.exists() else pidfile).read_text())
        deadline = time.monotonic() + 5
        while _alive(pid) and time.monotonic() < deadline:
            time.sleep(0.05)
        assert not _alive(pid), f"module {pid} survived {sig} during autostart"
    finally:
        for f in (pidfile, tmp_path / "child.pid.launch"):
            if f.exists():
                try:
                    os.kill(int(f.read_text()), signal.SIGKILL)
                except (ProcessLookupError, ValueError):
                    pass  # already gone, or the pid file was never fully written


@pytest.mark.parametrize("sig", [signal.SIGTERM, signal.SIGINT])
def test_handler_stops_modules_even_if_logging_is_reentrant(sig, monkeypatch, caplog):
    """A signal inside a log write makes every log call from the handler raise
    ``RuntimeError: reentrant call inside <_io.BufferedWriter>``. ``stop_all()``
    logs (``Module.stop`` does), so the handler must not let that skip the
    stop, or the spawned modules are orphaned."""
    import logging
    from unittest.mock import MagicMock

    import aw_qt.main  # noqa: F401  (the package re-exports the click command)

    caplog.set_level(logging.DEBUG)  # records must reach Logger._log
    aw_main = sys.modules["aw_qt.main"]
    stopped = []

    def stop_all():
        # What Module.stop() does before terminate().
        logging.getLogger("aw_qt.manager").info("Stopping module aw-fake-watcher")
        stopped.append(True)

    manager = MagicMock()
    manager.stop_all.side_effect = stop_all
    manager.defer_exit_if_launching.return_value = False

    def reentrant(*_args, **_kwargs):
        raise RuntimeError("reentrant call inside <_io.BufferedWriter name='<stderr>'>")

    monkeypatch.setattr(logging.Logger, "_log", reentrant)
    old = {s: signal.getsignal(s) for s in (signal.SIGINT, signal.SIGTERM)}
    try:
        aw_main._install_startup_signal_handlers(manager)
        handler = signal.getsignal(sig)
        with pytest.raises(SystemExit) as exc:
            handler(sig, None)
    finally:
        for s, h in old.items():
            signal.signal(s, h)

    assert exc.value.code == 0
    assert stopped == [True]
    assert logging.root.manager.disable == logging.NOTSET  # logging re-enabled
