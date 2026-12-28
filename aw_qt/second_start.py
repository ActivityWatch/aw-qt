"""Starting aw-qt again while it runs opens the dashboard.

aw-qt has no window, and Windows hides new tray icons. Somebody who starts it from
the menu and sees nothing starts it again. The second process cannot run next to the
first one; it leaves a request, and the running one opens the dashboard: only that
one knows the port in use and whether the server is ours.
"""

import logging
import os
from pathlib import Path

from aw_core import dirs

from .profile import profile_suffix

logger = logging.getLogger(__name__)

# Two login entries (the installer's Startup shortcut and our own) start aw-qt twice
# at every login. Nobody asked for the dashboard then, so the first request in this
# time is ignored.
LOGIN_SECONDS = 60


def _request_file(profile: str) -> Path:
    return Path(
        dirs.get_data_dir("aw-qt"), f"open-dashboard{profile_suffix(profile)}.request"
    )


def _own_unit() -> str:
    """The systemd unit this process runs in, e.g. ``activitywatch.service``."""
    try:
        return Path("/proc/self/cgroup").read_text().strip().rsplit("/", 1)[-1]
    except OSError:
        return ""


def _started_by_a_service() -> bool:
    # The variable is inherited, so only the unit's main process has its own PID in it.
    if os.environ.get("SYSTEMD_EXEC_PID") != str(os.getpid()):
        return False
    # KDE runs each app that is started from its menu in a unit "app-NAME@ID.service"
    return not _own_unit().startswith("app-")


def request_dashboard(profile: str) -> None:
    """Ask the running aw-qt to open the dashboard."""
    # A service that restarts aw-qt would open one tab after the other
    if _started_by_a_service():
        return
    try:
        _request_file(profile).touch()
    except OSError:
        logger.warning("Could not ask the running aw-qt for the dashboard", exc_info=True)


def take_request(profile: str) -> bool:
    """Whether a second start asked for the dashboard since the last call."""
    try:
        _request_file(profile).unlink()
    except OSError:
        # Normally there is none. One that Windows still holds open is taken next time.
        return False
    return True
