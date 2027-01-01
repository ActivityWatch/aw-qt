"""After a build from source on Windows the modules are .cmd files, as `poetry install` makes them."""
import subprocess
import sys
from time import monotonic, sleep

import pytest

from aw_qt.manager import MODULE_STOP_TIMEOUT, Module

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason=".cmd files are for Windows")


def _wait(condition, seconds=15.0):
    end = monotonic() + seconds
    while not condition() and monotonic() < end:
        sleep(0.1)
    return condition()


def _start(tmp_path):
    """A module behind a .cmd file, and the file it writes to while it runs."""
    ticks = tmp_path / "ticks"
    program = tmp_path / "program.py"
    # Ends by itself after 30 s, so a failing test leaves nothing running.
    program.write_text(
        "import time\n"
        "for _ in range(300):\n"
        f"    open({str(ticks)!r}, 'a').write('.')\n"
        "    time.sleep(0.1)\n"
    )
    launcher = tmp_path / "aw-watcher-example.cmd"
    launcher.write_text(f'@echo off\n"{sys.executable}" "{program}" %*\n')
    module = Module("aw-watcher-example", launcher, "system")
    module.start(testing=True)
    assert _wait(ticks.exists), "the program behind the .cmd file did not start"
    return module, ticks


def test_stop_ends_the_program_behind_the_cmd_file(tmp_path):
    module, ticks = _start(tmp_path)

    module.stop()
    sleep(0.5)
    size = ticks.stat().st_size
    sleep(1)
    assert ticks.stat().st_size == size, "the program is still running after stop()"
    assert not module.is_alive()


@pytest.mark.parametrize(
    "error",
    [
        OSError("no taskkill"),
        subprocess.TimeoutExpired("taskkill", 10),
        subprocess.CalledProcessError(1, "taskkill"),
    ],
)
def test_stop_goes_on_when_taskkill_fails(tmp_path, monkeypatch, error):
    module, _ = _start(tmp_path)

    def fail(*args, **kwargs):
        raise error

    monkeypatch.setattr(subprocess, "run", fail)
    start = monotonic()
    module.stop()
    # Without terminate(), stop() kills the cmd.exe only after the full timeout.
    assert monotonic() - start < MODULE_STOP_TIMEOUT / 2
    assert not module.is_alive()
