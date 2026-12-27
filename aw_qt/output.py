import os
import select


def ensure_output_streams() -> None:
    """Point stdout/stderr at the null device if nobody can read them any more.

    Desktop launchers can start aw-qt on a disconnected terminal or pipe, and a
    terminal can be closed while aw-qt runs. Modules inherit these descriptors,
    and aw-server exits when its first line of output fails. So this runs when
    aw-qt starts and again before each module is started.
    """
    for fd in (1, 2):
        unusable = False
        try:
            os.write(fd, b"")
            if hasattr(select, "poll"):  # not on Windows
                poller = select.poll()
                # A zero event mask still reports errors and hangups.
                poller.register(fd, 0)
                unusable = bool(poller.poll(0))
        except OSError:
            unusable = True
        if not unusable:
            continue
        devnull = os.open(os.devnull, os.O_WRONLY)
        if devnull == fd:
            os.set_inheritable(fd, True)
        else:
            try:
                os.dup2(devnull, fd)
            finally:
                os.close(devnull)
