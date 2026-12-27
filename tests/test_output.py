"""Modules keep starting when the terminal aw-qt was started from is closed."""

import subprocess
import sys

import pytest

LAUNCHER = """
import os
import pty
import sys
import time
from pathlib import Path

from aw_qt.manager import Module

root, kind = Path(sys.argv[1]), sys.argv[2]
if kind == "terminal":
    reader, writer = pty.openpty()
else:
    reader, writer = os.pipe()
os.dup2(writer, 1)
os.dup2(writer, 2)
os.close(writer)


def start(expected):
    module.start(testing=True)
    deadline = time.monotonic() + 10
    while not (root / "runs").exists() or (root / "runs").read_text() != expected:
        if not module.is_alive():
            sys.exit(3)
        if time.monotonic() > deadline:
            sys.exit(4)
        time.sleep(0.01)


module = Module("aw-test-output", root / "aw-test-output", "system")
try:
    start("x")
    os.close(reader)
    module.stop()
    start("xx")
finally:
    module.stop()
"""


@pytest.mark.skipif(sys.platform == "win32", reason="requires POSIX file descriptors")
@pytest.mark.parametrize("kind", ["terminal", "pipe"])
def test_module_restarts_after_the_output_was_closed(tmp_path, kind):
    executable = tmp_path / "aw-test-output"
    executable.write_text(
        f"#!{sys.executable}\n"
        "import os, signal\n"
        "os.write(1, b'stdout\\n')\n"
        "os.write(2, b'stderr\\n')\n"
        f"open({str(tmp_path / 'runs')!r}, 'a').write('x')\n"
        "signal.pause()\n"
    )
    executable.chmod(0o755)

    # The exit code is the message: the launcher's own output is what breaks.
    result = subprocess.run(
        [sys.executable, "-c", LAUNCHER, str(tmp_path), kind], timeout=30
    )

    assert result.returncode == 0
