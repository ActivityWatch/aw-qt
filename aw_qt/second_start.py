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
# at every login. Nobody asked for the dashboard then.
LOGIN_SECONDS = 60


def _request_file(profile: str) -> Path:
    return Path(
        dirs.get_data_dir("aw-qt"), f"open-dashboard{profile_suffix(profile)}.request"
    )


def request_dashboard(profile: str) -> None:
    """Ask the running aw-qt to open the dashboard."""
    # A systemd unit that restarts aw-qt would open one tab after the other. The
    # variable is inherited, so only the unit's own process has its own PID in it.
    if os.environ.get("SYSTEMD_EXEC_PID") == str(os.getpid()):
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
