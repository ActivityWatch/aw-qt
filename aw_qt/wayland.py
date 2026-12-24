"""Shared Wayland session detection and watcher identities."""

import os
from typing import TYPE_CHECKING, Callable

if TYPE_CHECKING:
    from PyQt6.QtCore import QObject

# Both implementations report window and AFK activity. Prefer the standalone
# watcher for automatic selection; aw-awatcher ships in the Linux desktop bundle.
WAYLAND_WATCHER = "aw-watcher-window-wayland"
WAYLAND_WATCHERS = (WAYLAND_WATCHER, "aw-awatcher")
# These X11/xcb-based modules do not work on Wayland and are substituted out.
_WAYLAND_REPLACED_MODULES = ("aw-watcher-window", "aw-watcher-afk")


def _is_wayland() -> bool:
    """Return True when the current session is running under Wayland."""
    if os.environ.get("WAYLAND_DISPLAY"):
        return True
    if os.environ.get("XDG_SESSION_TYPE", "").lower() == "wayland":
        return True
    return False


# GNOME tells no program which window is active. aw-awatcher gets it from this
# GNOME Shell extension, which the user has to install.
GNOME_EXTENSION_URL = (
    "https://extensions.gnome.org/extension/5592/focused-window-d-bus/"
)


def _is_gnome() -> bool:
    return "gnome" in os.environ.get("XDG_CURRENT_DESKTOP", "").lower()


def no_tray_message() -> str:
    """What to tell a user whose desktop shows no tray icons."""
    if _is_gnome():
        return (
            "GNOME shows no tray icons by itself, and ActivityWatch needs one. "
            "Install the extension \"AppIndicator and KStatusNotifierItem Support\", "
            "then start ActivityWatch again:\n\n"
            "https://extensions.gnome.org/extension/615/appindicator-support/"
        )
    return (
        "I couldn't detect any system tray on this system. Either get one or "
        "run the ActivityWatch modules from the console."
    )


def check_gnome_extension(parent: "QObject", on_missing: Callable[[], None]) -> None:
    """Call on_missing if this is GNOME on Wayland without the extension aw-awatcher needs.

    Doesn't wait for the answer: right after login GNOME Shell can be slow.
    """
    if not (_is_wayland() and _is_gnome()):
        return
    from PyQt6.QtDBus import (
        QDBusConnection,
        QDBusMessage,
        QDBusPendingCallWatcher,
        QDBusPendingReply,
    )

    # The same call aw-awatcher makes to find out whether it can run.
    call = QDBusMessage.createMethodCall(
        "org.gnome.Shell",
        "/org/gnome/shell/extensions/FocusedWindow",
        "org.gnome.shell.extensions.FocusedWindow",
        "Get",
    )
    watcher = QDBusPendingCallWatcher(
        QDBusConnection.sessionBus().asyncCall(call), parent
    )

    def finished() -> None:
        # Any other error (no answer in time, no window in focus) doesn't say that
        # the extension is missing.
        if QDBusPendingReply(watcher).error().name() in (
            "org.freedesktop.DBus.Error.UnknownMethod",
            "org.freedesktop.DBus.Error.UnknownObject",
        ):
            on_missing()
        watcher.deleteLater()

    watcher.finished.connect(finished)
