"""``aw-qt --no-gui`` restarts crashed modules, as the tray does."""

import logging
import subprocess
import sys
import threading
import time

import pytest

from aw_qt.manager import Manager, Module, _discover_modules_in_directory

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="runs shell scripts")


@pytest.fixture
def run_supervised(tmp_path):
    """Supervise one real module running ``body``; each start adds a line to a file."""
    manager = Manager(testing=True)
    starts = tmp_path / "starts"
    starts.touch()

    def run(body: str, until):
        script = tmp_path / "aw-fake-watcher"
        script.write_text(f"#!/bin/sh\necho x >> {starts}\n{body}\n")
        script.chmod(0o755)
        module = Module("aw-fake-watcher", script, "system")
        manager.modules = [module]
        manager.start(module.name)
        thread = threading.Thread(target=manager.supervise, args=(0.02,), daemon=True)
        thread.start()

        def count():
            return len(starts.read_text().splitlines())

        deadline = time.monotonic() + 20
        while not until(module, count()):
            assert time.monotonic() < deadline, f"timed out after {count()} starts"
            time.sleep(0.02)
        time.sleep(0.3)  # further restarts would show up here
        return module, count()

    yield run
    manager.stop_all()


def test_crashed_module_is_restarted(run_supervised, tmp_path, caplog):
    caplog.set_level(logging.INFO)
    # Crashes the first time only
    marker = tmp_path / "crashed"
    body = f"[ -e {marker} ] || {{ touch {marker}; exit 1; }}\nexec sleep 60"
    module, starts = run_supervised(body, lambda m, n: n == 2 and m.is_alive())
    assert starts == 2 and module.is_alive()
    assert "aw-fake-watcher crashed, restarting" in caplog.text


def test_module_that_keeps_crashing_is_given_up_and_named(run_supervised, caplog):
    _, starts = run_supervised("exit 1", lambda m, n: n == 4 and not m.started)
    assert starts == 4  # the first start and three restarts
    assert "aw-fake-watcher keeps crashing" in caplog.text


def test_given_up_module_is_tried_again_and_stays(run_supervised, tmp_path, monkeypatch):
    # What made it crash has passed by the time of the second new try
    monkeypatch.setattr("aw_qt.manager.RESTART_WINDOW", 1.5)
    count = tmp_path / "count"
    body = f"echo x >> {count}\n[ $(wc -l < {count}) -ge 6 ] || exit 1\nexec sleep 60"
    module, starts = run_supervised(body, lambda m, n: n == 6 and m.is_alive())
    assert starts == 6 and module.is_alive()


@pytest.mark.parametrize("failures", [1, 99])
def test_failed_relaunch_uses_the_same_attempts(
    run_supervised, tmp_path, monkeypatch, caplog, failures
):
    # E.g. the binary is being replaced by an upgrade when the module dies
    marker = tmp_path / "crashed"
    body = f"[ -e {marker} ] || {{ touch {marker}; exit 1; }}\nexec sleep 60"
    real_popen = subprocess.Popen
    calls = []

    def popen(*args, **kwargs):
        calls.append(args)
        if 1 < len(calls) <= 1 + failures:
            raise FileNotFoundError("being replaced")
        return real_popen(*args, **kwargs)

    monkeypatch.setattr("aw_qt.manager.subprocess.Popen", popen)
    if failures == 1:
        module, starts = run_supervised(body, lambda m, n: n == 2 and m.is_alive())
        assert starts == 2 and len(calls) == 3
    else:
        run_supervised(body, lambda m, n: "keeps crashing" in caplog.text)
        assert len(calls) == 4  # the first start and three attempts


def test_clean_exit_is_not_restarted(run_supervised):
    _, starts = run_supervised("exit 0", lambda m, n: n == 1 and not m.started)
    assert starts == 1


def test_supervise_returns_after_shutdown():
    # A signal handler can run stop_all() during a restart and then return.
    manager = Manager(testing=True)
    manager.modules = []
    thread = threading.Thread(target=manager.supervise, args=(0.02,), daemon=True)
    thread.start()
    manager.stop_all()
    thread.join(timeout=5)
    assert not thread.is_alive()


def test_bundled_systemd_unit_is_not_reported(tmp_path, caplog):
    (tmp_path / "aw-server.service").touch()
    assert _discover_modules_in_directory(str(tmp_path)) == []
    assert caplog.text == ""
