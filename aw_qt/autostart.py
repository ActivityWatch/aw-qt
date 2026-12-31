"""
OS-level autostart ("start at login") support for aw-qt.

This module manages *login items*: getting the operating system to launch aw-qt
when the user logs in.  It is unrelated to the ``autostart_modules`` setting in
:mod:`aw_qt.config`, which decides which ActivityWatch modules aw-qt starts once
it is already running.

Public API:

- :func:`is_enabled` -- whether aw-qt is currently registered to start at login
- :func:`enable` -- register aw-qt as a login item
- :func:`disable` -- unregister aw-qt as a login item
- :func:`take_over_from_tauri` -- remove aw-tauri's login item, so that only
  one of the two apps starts at login

(plus :func:`is_supported`, so callers can hide the option on platforms where
no backend exists)

All operations are idempotent: enabling something already enabled (or disabling
something already disabled) is a no-op and never raises.  Failures that are not
recoverable (read-only home directory, missing registry permissions, ...) raise
:class:`AutostartError` from :func:`enable`/:func:`disable`, so the caller can
show a message instead of crashing.  :func:`is_enabled` never raises; it logs
and reports ``False`` if the state cannot be determined.

Backends (stdlib only, no extra dependencies):

- Linux: ``$XDG_CONFIG_HOME/autostart/aw-qt.desktop`` (defaults to
  ``~/.config/autostart``), same location as ``scripts/config-autostart.sh``.
- macOS: a LaunchAgent plist at
  ``~/Library/LaunchAgents/net.activitywatch.aw-qt.plist`` with ``RunAtLoad``.
- Windows: the ``HKCU\\...\\CurrentVersion\\Run`` registry value, *plus*
  detection of the Startup-folder shortcut created by the installer, for this
  person or (installed as SYSTEM, by a company) for everybody.
"""

import logging
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Callable, Dict, List, NamedTuple, Optional

logger = logging.getLogger(__name__)

APP_NAME = "ActivityWatch"

# Linux
DESKTOP_FILENAME = "aw-qt.desktop"
# Characters that force an Exec argument to be quoted (Desktop Entry Spec)
_DESKTOP_RESERVED_CHARS = " \t\n\"'\\><~|&;$*?#()`"

# macOS
LAUNCH_AGENT_LABEL = "net.activitywatch.aw-qt"
LAUNCH_AGENT_FILENAME = f"{LAUNCH_AGENT_LABEL}.plist"

# Windows
WINDOWS_RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
WINDOWS_STARTUP_APPROVED_KEY = (
    r"Software\Microsoft\Windows\CurrentVersion\Explorer\StartupApproved"
)
WINDOWS_RUN_VALUE_NAME = APP_NAME
# Created by the Inno Setup installer when the user ticks
# "Start ActivityWatch when Windows starts" ({userstartup} in activitywatch-setup.iss)
WINDOWS_STARTUP_SHORTCUT_NAME = f"{APP_NAME}.lnk"
WINDOWS_EXPLORER_KEY = r"Software\Microsoft\Windows\CurrentVersion\Explorer"

# aw-tauri: entry name (`autostart_app_name` in its profile.rs), and the
# shortcut its installer creates (aw-tauri.iss)
TAURI_APP_NAME = "aw-tauri"
TAURI_STARTUP_SHORTCUT_NAME = f"{APP_NAME} (Tauri).lnk"

# Fallback used when the packaged resources/aw-qt.desktop cannot be found
_DESKTOP_TEMPLATE = """[Desktop Entry]
Name=ActivityWatch
GenericName=Time-tracking application
Comment=Open source time-tracking application with a focus on extensibility and privacy.
Exec={exec}
Hidden=false
StartupNotify=true
Terminal=false
Type=Application
X-GNOME-Autostart-enabled=true
Version=1.0
Icon=activitywatch
Categories=Utility;
"""


class AutostartError(Exception):
    """Raised when autostart could not be enabled or disabled."""


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------


def _home() -> Path:
    """Return the user's home directory (indirection makes tests easy to isolate)."""
    return Path(os.path.expanduser("~"))


def _profile() -> str:
    """Return the active named profile, or ``default`` when none is exported.

    Read under ``_spawn_env_lock``: config lookups on another thread rewrite
    ``AW_PROFILE`` temporarily via ``_with_profile_env``, and the tray's
    background "Start at login" probe would otherwise see that rewrite and
    report the default profile's login state (ActivityWatch/aw-qt#167).
    """
    from .profile import _spawn_env_lock, profile_from_env

    with _spawn_env_lock:
        return profile_from_env()


def _profile_suffix() -> str:
    """Suffix used to give each profile its own OS autostart entry."""
    from .profile import profile_suffix

    return profile_suffix(_profile())


def _is_default_profile() -> bool:
    from .profile import DEFAULT_PROFILE

    return _profile() == DEFAULT_PROFILE


def _command() -> List[str]:
    """The command the OS should run at login, including the active profile."""
    if getattr(sys, "frozen", False):
        # PyInstaller / AppImage bundle.  Prefer $APPIMAGE when set — it points
        # to the stable .AppImage file; the fuse mount in sys.executable is an
        # ephemeral directory that disappears after the AppImage closes.
        appimage_env = os.environ.get("APPIMAGE")
        command = [appimage_env if appimage_env else sys.executable]
    else:
        import shutil

        exe = shutil.which("aw-qt")
        if exe:
            command = [exe]
        else:
            # Running from a source checkout
            command = [sys.executable, "-m", "aw_qt"]

    profile = _profile()
    if not _is_default_profile():
        command.extend(["--profile", profile])
    return command


def _write_text_atomic(path: Path, contents: str) -> None:
    """Write `contents` to `path`, replacing any existing file atomically."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmppath = tempfile.mkstemp(
        dir=str(path.parent), prefix=f".{path.name}.", suffix=".tmp"
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(contents)
        os.replace(tmppath, path)
    except BaseException:
        try:
            os.unlink(tmppath)
        except OSError:
            pass
        raise


def _remove_file(path: Path) -> None:
    """Remove `path` if it exists. Missing files are not an error (idempotency)."""
    try:
        path.unlink()
    except FileNotFoundError:
        pass


# ---------------------------------------------------------------------------
# Linux: XDG autostart .desktop file
# ---------------------------------------------------------------------------


def _linux_autostart_dir() -> Path:
    config_home = os.environ.get("XDG_CONFIG_HOME")
    if config_home:
        return Path(config_home) / "autostart"
    return _home() / ".config" / "autostart"


def _linux_desktop_path() -> Path:
    stem, extension = os.path.splitext(DESKTOP_FILENAME)
    return _linux_autostart_dir() / f"{stem}{_profile_suffix()}{extension}"


def _linux_system_desktop_paths() -> List[Path]:
    """Paths in $XDG_CONFIG_DIRS/autostart for our desktop entry (system-wide)."""
    xdg_config_dirs = os.environ.get("XDG_CONFIG_DIRS") or "/etc/xdg"
    stem, extension = os.path.splitext(DESKTOP_FILENAME)
    filename = f"{stem}{_profile_suffix()}{extension}"
    return [Path(d) / "autostart" / filename for d in xdg_config_dirs.split(":") if d]


def _desktop_entry_is_enabled(text: str) -> bool:
    """Return False when the desktop entry has Hidden=true or equivalent."""
    for line in text.splitlines():
        parts = line.split("=", 1)
        if len(parts) != 2:
            continue
        key, value = parts[0].strip().lower(), parts[1].strip().lower()
        if key == "hidden" and value == "true":
            return False
        if key == "x-gnome-autostart-enabled" and value == "false":
            return False
    return True


def _linux_system_entry_exists() -> bool:
    """Return True if a system-wide XDG desktop entry exists for our app."""
    return any(p.is_file() for p in _linux_system_desktop_paths())


def _linux_systemd_unit_name() -> str:
    """Return the systemd user unit name for aw-qt (profile-aware)."""
    stem = os.path.splitext(DESKTOP_FILENAME)[0]
    return f"{stem}{_profile_suffix()}.service"


def _linux_systemd_unit_is_enabled() -> bool:
    """Return True if a systemd user unit for aw-qt is enabled.

    Detects the 'managed elsewhere' case where a package manager or the user
    configured ActivityWatch via systemd instead of an XDG .desktop file.
    Detection only — we never write to systemd units.
    """
    unit = _linux_systemd_unit_name()
    try:
        result = subprocess.run(
            ["systemctl", "--user", "is-enabled", unit],
            capture_output=True,
            text=True,
            timeout=5,
        )
        return result.stdout.strip() in ("enabled", "enabled-runtime")
    except (FileNotFoundError, subprocess.TimeoutExpired, OSError) as e:
        logger.debug(f"systemctl check for {unit} skipped: {e}")
        return False


def _bundled_desktop_file() -> Optional[Path]:
    """Locate the shipped resources/aw-qt.desktop, if available."""
    candidates = []
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        # aw-qt.spec bundles it at the top level of the PyInstaller dir
        candidates.append(Path(meipass) / DESKTOP_FILENAME)
    candidates.append(
        Path(__file__).resolve().parent.parent / "resources" / DESKTOP_FILENAME
    )
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    return None


def _desktop_quote_arg(arg: str) -> str:
    """Quote a single Exec argument per the Desktop Entry Specification.

    Desktop entries do *not* use POSIX shell quoting (so `shlex.quote` and its
    single quotes are wrong here): arguments containing reserved characters
    must be enclosed in double quotes, within which `"`, `` ` ``, `$` and `\\`
    are escaped with a backslash.  Those backslashes are then doubled, because
    the value is additionally subject to the desktop entry string escape rules.
    A literal percent sign is written as `%%`, since `%` introduces a field code.

    See: https://specifications.freedesktop.org/desktop-entry-spec/latest/exec-variables.html
    """
    arg = arg.replace("%", "%%")
    if not arg:
        return '""'
    if not any(c in _DESKTOP_RESERVED_CHARS for c in arg):
        return arg
    quoted = "".join("\\" + c if c in '"`$\\' else c for c in arg)
    # String-value escaping: a backslash in a desktop entry value is written as `\\`
    quoted = quoted.replace("\\", "\\\\")
    return f'"{quoted}"'


def _desktop_exec_value() -> str:
    return " ".join(_desktop_quote_arg(arg) for arg in _command())


def _desktop_entry_contents() -> str:
    """Build the .desktop entry, reusing the packaged one when we can find it."""
    exec_value = _desktop_exec_value()
    source = _bundled_desktop_file()
    if source is not None:
        try:
            text = source.read_text(encoding="utf-8")
        except OSError as e:
            logger.warning(f"Could not read {source}, using built-in template: {e}")
        else:
            return _with_exec(text, exec_value)
    return _DESKTOP_TEMPLATE.format(**{"exec": exec_value})


def _with_exec(desktop_entry: str, exec_value: str) -> str:
    """Return `desktop_entry` with Exec= pointing at our command and Hidden=false."""
    lines = []
    has_exec = False
    for line in desktop_entry.splitlines():
        key = line.split("=", 1)[0].strip().lower()
        if key == "exec":
            lines.append(f"Exec={exec_value}")
            has_exec = True
        elif key == "hidden":
            # Desktop environments write Hidden=true to disable an entry
            lines.append("Hidden=false")
        else:
            lines.append(line)
    if not has_exec:
        lines.append(f"Exec={exec_value}")
    return "\n".join(lines) + "\n"


def _linux_is_enabled() -> bool:
    # User-level file takes precedence over system-wide entries (XDG spec).
    path = _linux_desktop_path()
    if path.is_file():
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError as e:
            logger.warning(f"Could not read {path}: {e}")
            return True
        return _desktop_entry_is_enabled(text)

    # Fall through to system-wide XDG dirs (installed by .deb, AUR, etc.).
    for system_path in _linux_system_desktop_paths():
        if system_path.is_file():
            try:
                text = system_path.read_text(encoding="utf-8", errors="replace")
            except OSError as e:
                logger.warning(f"Could not read {system_path}: {e}")
                return True
            return _desktop_entry_is_enabled(text)

    # Fall through to systemd user units — some distros/packages configure
    # ActivityWatch via systemd instead of (or alongside) XDG autostart.
    if _linux_systemd_unit_is_enabled():
        return True

    return False


def _linux_enable() -> None:
    if _linux_system_entry_exists():
        # Check whether the system entry itself is disabled (Hidden=true).
        # If so, just removing the user file leaves startup off — write an
        # enabled user entry to override the system entry instead.
        system_enabled = True
        for system_path in _linux_system_desktop_paths():
            if system_path.is_file():
                try:
                    text = system_path.read_text(encoding="utf-8", errors="replace")
                    system_enabled = _desktop_entry_is_enabled(text)
                except OSError:
                    pass  # unreadable → assume enabled
                break
        if system_enabled:
            # System entry is active; remove any Hidden=true user override.
            _remove_file(_linux_desktop_path())
        else:
            # System entry is disabled; write an enabled user entry to override it.
            _write_text_atomic(_linux_desktop_path(), _desktop_entry_contents())
    else:
        _write_text_atomic(_linux_desktop_path(), _desktop_entry_contents())


def _linux_disable() -> None:
    if _linux_system_entry_exists():
        # We cannot delete a system-wide entry; write a user-level Hidden=true
        # override so desktop environments skip the system entry (XDG spec).
        _write_text_atomic(_linux_desktop_path(), "[Desktop Entry]\nHidden=true\n")
    else:
        _remove_file(_linux_desktop_path())


# ---------------------------------------------------------------------------
# macOS: LaunchAgent plist
#
# NOTE: we deliberately do *not* call `launchctl load/unload`.
#   - `launchctl load -w` would immediately start a second aw-qt (because of
#     RunAtLoad), which the single-instance lock then kills off again.
#   - `launchctl unload` would terminate the running instance that launchd
#     started at login -- i.e. quitting the app the user just clicked in.
# launchd scans ~/Library/LaunchAgents at every login, so writing/removing the
# plist is enough for the setting to take effect from the next login onwards,
# which is exactly the semantics of a login item.
# ---------------------------------------------------------------------------


def _macos_launch_agent_label() -> str:
    return f"{LAUNCH_AGENT_LABEL}{_profile_suffix()}"


def _macos_plist_path() -> Path:
    return _home() / "Library" / "LaunchAgents" / f"{_macos_launch_agent_label()}.plist"


def _macos_plist_contents() -> bytes:
    import plistlib

    return plistlib.dumps(
        {
            "Label": _macos_launch_agent_label(),
            "ProgramArguments": _command(),
            "RunAtLoad": True,
            # aw-qt manages its own subprocesses and should not be respawned by
            # launchd when the user quits it from the tray
            "KeepAlive": False,
            "ProcessType": "Interactive",
        }
    )


def _macos_is_enabled() -> bool:
    return _macos_plist_path().is_file()


def _macos_enable() -> None:
    path = _macos_plist_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    contents = _macos_plist_contents()
    fd, tmppath = tempfile.mkstemp(
        dir=str(path.parent), prefix=f".{path.name}.", suffix=".tmp"
    )
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(contents)
        os.replace(tmppath, path)
    except BaseException:
        try:
            os.unlink(tmppath)
        except OSError:
            pass
        raise


def _macos_disable() -> None:
    _remove_file(_macos_plist_path())


# ---------------------------------------------------------------------------
# Windows: HKCU Run key + installer Startup shortcut
#
# Precedence: the installer's Startup-folder shortcut counts as "enabled".
# If it is present we do *not* also write the Run key (that would start aw-qt
# twice), and disabling removes both, otherwise the toggle would appear to do
# nothing for everyone who ticked the installer checkbox.
#
# An installation as SYSTEM (Intune, SCCM, Group Policy) puts the shortcut into
# the Startup folder for all users instead. It counts as "enabled" too, but only
# an administrator can turn it off: Windows reads the switch of Task Manager for
# that folder from HKLM and ignores the one in HKCU.
# ---------------------------------------------------------------------------


def _windows_startup_dir() -> Optional[Path]:
    """The user's Startup folder, or None if it cannot be determined."""
    if sys.platform == "win32":
        import winreg

        try:
            with winreg.OpenKey(
                winreg.HKEY_CURRENT_USER,
                r"Software\Microsoft\Windows\CurrentVersion\Explorer\Shell Folders",
            ) as key:
                value, _type = winreg.QueryValueEx(key, "Startup")
            if value:
                return Path(str(value))
        except OSError as e:
            logger.debug(f"Could not read Startup folder from registry: {e}")

        appdata = os.environ.get("APPDATA")
        if appdata:
            return Path(
                appdata, "Microsoft", "Windows", "Start Menu", "Programs", "Startup"
            )
    return None


def _windows_startup_shortcut(
    name: str = WINDOWS_STARTUP_SHORTCUT_NAME,
) -> Optional[Path]:
    """Path to the installer-created Startup shortcut, if it exists."""
    startup_dir = _windows_startup_dir()
    if startup_dir is None:
        return None
    shortcut = startup_dir / name
    try:
        if shortcut.is_file():
            return shortcut
    except OSError as e:
        logger.debug(f"Could not stat {shortcut}: {e}")
    return None


def _windows_starts_for_all_users() -> bool:
    """Whether the installer's shortcut for all users is there and switched on."""
    if sys.platform == "win32":
        import winreg

        try:
            with winreg.OpenKey(
                winreg.HKEY_LOCAL_MACHINE, rf"{WINDOWS_EXPLORER_KEY}\Shell Folders"
            ) as key:
                folder, _type = winreg.QueryValueEx(key, "Common Startup")
            if not Path(str(folder), WINDOWS_STARTUP_SHORTCUT_NAME).is_file():
                return False
        except OSError as e:
            logger.debug(f"Could not look into the Startup folder for all users: {e}")
            return False
        try:
            with winreg.OpenKey(
                winreg.HKEY_LOCAL_MACHINE,
                rf"{WINDOWS_EXPLORER_KEY}\StartupApproved\StartupFolder",
            ) as key:
                switch, _type = winreg.QueryValueEx(key, WINDOWS_STARTUP_SHORTCUT_NAME)
        except OSError:
            return True  # never switched
        # An odd first byte means off
        return not (switch and switch[0] % 2 == 1)
    return False


def _windows_run_value_name() -> str:
    suffix = _profile_suffix()
    return APP_NAME if not suffix else f"{APP_NAME} ({_profile()})"


def _windows_run_value(name: Optional[str] = None) -> Optional[str]:
    """An HKCU Run value (ours for the active profile), or None if it is not set."""
    if sys.platform == "win32":
        import winreg

        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, WINDOWS_RUN_KEY) as key:
                value, _type = winreg.QueryValueEx(
                    key, name or _windows_run_value_name()
                )
        except FileNotFoundError:
            return None
        except OSError as e:
            raise AutostartError(f"Could not read the registry: {e}") from e
        return str(value)
    return None


def _windows_set_run_value(command: str) -> None:
    if sys.platform == "win32":
        import winreg

        try:
            with winreg.CreateKeyEx(
                winreg.HKEY_CURRENT_USER, WINDOWS_RUN_KEY, 0, winreg.KEY_SET_VALUE
            ) as key:
                winreg.SetValueEx(
                    key, _windows_run_value_name(), 0, winreg.REG_SZ, command
                )
        except OSError as e:
            raise AutostartError(f"Could not write to the registry: {e}") from e


def _windows_delete_run_value(name: Optional[str] = None) -> None:
    if sys.platform == "win32":
        import winreg

        try:
            with winreg.OpenKey(
                winreg.HKEY_CURRENT_USER, WINDOWS_RUN_KEY, 0, winreg.KEY_SET_VALUE
            ) as key:
                winreg.DeleteValue(key, name or _windows_run_value_name())
        except FileNotFoundError:
            # Key or value is already gone
            pass
        except OSError as e:
            raise AutostartError(f"Could not write to the registry: {e}") from e


def _windows_delete_startup_shortcut(
    name: str = WINDOWS_STARTUP_SHORTCUT_NAME,
) -> None:
    shortcut = _windows_startup_shortcut(name)
    if shortcut is None:
        return
    try:
        shortcut.unlink()
    except FileNotFoundError:
        pass
    except OSError as e:
        raise AutostartError(f"Could not remove {shortcut}: {e}") from e


def _windows_is_enabled() -> bool:
    if _is_default_profile() and (
        _windows_startup_shortcut() is not None or _windows_starts_for_all_users()
    ):
        return True
    return _windows_run_value() is not None


def _windows_enable() -> None:
    if _is_default_profile() and (
        _windows_startup_shortcut() is not None or _windows_starts_for_all_users()
    ):
        # The installer's shortcut belongs to the default profile. Adding its
        # Run key too would launch that profile twice.
        logger.info("Autostart already enabled via the Startup folder shortcut")
        return
    _windows_set_run_value(subprocess.list2cmdline(_command()))


def _windows_disable() -> None:
    _windows_delete_run_value()
    # The installer-created shortcut is the legacy default-profile entry. A
    # named profile must never disable it while removing its own Run value.
    if _is_default_profile():
        _windows_delete_startup_shortcut()
        if _windows_starts_for_all_users():
            raise AutostartError(
                "ActivityWatch was installed to start for everybody who uses this "
                "computer. Only an administrator can turn that off, in Task Manager "
                "under Startup apps."
            )


# ---------------------------------------------------------------------------
# aw-tauri's login entry
#
# If both apps start at login, both sets of watchers write into the same
# buckets and time is counted twice (ActivityWatch/aw-tauri#388). The app that
# was switched on last owns the login entry. An entry that is switched off
# starts nothing and is left alone, and so are those of other profiles.
# ---------------------------------------------------------------------------


def _tauri_entry_name() -> str:
    return f"{TAURI_APP_NAME}{_profile_suffix()}"


def _linux_release_tauri() -> bool:
    # aw-tauri's auto-launch 0.5.0 uses home_dir()/.config/autostart in
    # src/linux.rs::get_dir(), not config_dir() or $XDG_CONFIG_HOME.
    path = _home() / ".config" / "autostart" / f"{_tauri_entry_name()}.desktop"
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except FileNotFoundError:
        return False
    if not _desktop_entry_is_enabled(text):
        return False
    _remove_file(path)
    return True


def _macos_release_tauri() -> bool:
    # Only named profiles use a LaunchAgent. The default profile is a login item
    # called after the bundle, and both apps are "ActivityWatch.app": whichever
    # is installed there is what starts, so there is nothing to remove.
    if _is_default_profile():
        return False
    import plistlib

    path = _home() / "Library" / "LaunchAgents" / f"{_tauri_entry_name()}.plist"
    try:
        contents = path.read_bytes()
    except FileNotFoundError:
        return False
    try:
        if plistlib.loads(contents).get("Disabled") is True:
            return False
    except Exception as e:
        logger.debug(f"Could not parse {path}, treating it as active: {e}")
    _remove_file(path)
    return True


def _windows_switched_off(kind: str, name: str) -> bool:
    """Whether Task Manager has switched a login entry off (an odd first byte)."""
    if sys.platform == "win32":
        import winreg

        try:
            with winreg.OpenKey(
                winreg.HKEY_CURRENT_USER, rf"{WINDOWS_STARTUP_APPROVED_KEY}\{kind}"
            ) as key:
                value, _type = winreg.QueryValueEx(key, name)
        except OSError:
            return False
        return bool(value) and value[0] % 2 == 1
    return False


def _windows_starts_at_login() -> bool:
    """Whether an entry that starts aw-qt is there and not switched off."""
    if _is_default_profile() and (
        _windows_starts_for_all_users()
        or (
            _windows_startup_shortcut(WINDOWS_STARTUP_SHORTCUT_NAME) is not None
            and not _windows_switched_off(
                "StartupFolder", WINDOWS_STARTUP_SHORTCUT_NAME
            )
        )
    ):
        return True
    return _windows_run_value() is not None and not _windows_switched_off(
        "Run", _windows_run_value_name()
    )


def _windows_release_tauri() -> bool:
    # _windows_enable() does not undo Task Manager's switch. If aw-qt's entry is
    # off there, removing aw-tauri's would leave neither app starting at login.
    if not _windows_starts_at_login():
        logger.info("aw-qt is switched off in Task Manager; keeping aw-tauri's entry")
        return False
    released = False
    name = _tauri_entry_name()
    # The shortcut is the removal that can fail (a locked file), so it goes first:
    # if it does, aw-tauri's Run value is still untouched and nothing was half done.
    # The installer's shortcut belongs to the default profile
    if _is_default_profile():
        shortcut = TAURI_STARTUP_SHORTCUT_NAME
        if _windows_startup_shortcut(
            shortcut
        ) is not None and not _windows_switched_off("StartupFolder", shortcut):
            _windows_delete_startup_shortcut(shortcut)
            released = True
    if _windows_run_value(name) is not None and not _windows_switched_off("Run", name):
        _windows_delete_run_value(name)
        released = True
    return released


# ---------------------------------------------------------------------------
# platform dispatch
# ---------------------------------------------------------------------------


class _Backend(NamedTuple):
    is_enabled: Callable[[], bool]
    enable: Callable[[], None]
    disable: Callable[[], None]
    release_tauri: Callable[[], bool]


_BACKENDS: Dict[str, _Backend] = {
    "linux": _Backend(
        _linux_is_enabled, _linux_enable, _linux_disable, _linux_release_tauri
    ),
    "darwin": _Backend(
        _macos_is_enabled, _macos_enable, _macos_disable, _macos_release_tauri
    ),
    "windows": _Backend(
        _windows_is_enabled, _windows_enable, _windows_disable, _windows_release_tauri
    ),
}


def _platform_key(platform_name: Optional[str] = None) -> Optional[str]:
    """Map a sys.platform string onto a backend name, or None if unsupported."""
    name = sys.platform if platform_name is None else platform_name
    if name.startswith("linux") or "bsd" in name:
        # The *BSDs use the same XDG autostart directory as Linux
        return "linux"
    if name == "darwin":
        return "darwin"
    if name == "win32":
        return "windows"
    return None


def _get_backend(platform_name: Optional[str] = None) -> Optional[_Backend]:
    key = _platform_key(platform_name)
    return _BACKENDS[key] if key is not None else None


def is_supported(platform_name: Optional[str] = None) -> bool:
    """Whether autostart can be managed on this platform."""
    return _get_backend(platform_name) is not None


def is_enabled() -> bool:
    """Whether aw-qt is currently registered to start at login.

    Never raises: an unsupported platform or an unreadable
    file/registry key is reported as `False`.
    """
    backend = _get_backend()
    if backend is None:
        return False
    try:
        return backend.is_enabled()
    except Exception as e:
        logger.warning(f"Could not determine autostart status: {e}")
        return False


def enable() -> None:
    """Register aw-qt to start at login. No-op if already enabled.

    Raises AutostartError if the change could not be made.
    """
    backend = _get_backend()
    if backend is None:
        raise AutostartError(f"Autostart is not supported on {sys.platform}")
    try:
        backend.enable()
    except AutostartError:
        raise
    except Exception as e:
        raise AutostartError(f"Could not enable autostart: {e}") from e
    logger.info("Enabled autostart")


def disable() -> None:
    """Unregister aw-qt from starting at login. No-op if already disabled.

    Raises AutostartError if the change could not be made.
    """
    backend = _get_backend()
    if backend is None:
        raise AutostartError(f"Autostart is not supported on {sys.platform}")
    try:
        backend.disable()
    except AutostartError:
        raise
    except Exception as e:
        raise AutostartError(f"Could not disable autostart: {e}") from e
    logger.info("Disabled autostart")


def take_over_from_tauri() -> bool:
    """Remove aw-tauri's active login entry of this profile. True if it had one.

    Call this after :func:`enable`. Never raises: aw-qt is registered by then,
    and a leftover entry of aw-tauri is no reason to report that as failed.
    """
    backend = _get_backend()
    if backend is None:
        return False
    try:
        released = backend.release_tauri()
    except Exception as e:
        logger.warning(f"Could not remove aw-tauri's login entry: {e}")
        return False
    if released:
        logger.info("Removed aw-tauri's login entry; aw-qt starts at login instead")
    return released


FIRST_RUN_MARKER = "autostart-first-run"


def _first_run_marker_name() -> str:
    """Marker filename for the active profile's autostart registration."""
    return f"{FIRST_RUN_MARKER}{_profile_suffix()}"


def ensure_enabled_on_first_run() -> None:
    """Enable start-at-login once, on the first launch that sees the setting.

    Used by builds where autostart should be on by default (e.g. the Research
    Edition, where participants' machines must survive reboots without setup
    steps). A per-profile marker file in the aw-qt data dir records that
    enabling succeeded for this profile, so a user who later unchecks "Start
    at login" is never overridden, and a later profile still gets its own
    first-run registration. On failure no marker is written, and the next
    launch retries.
    """
    if not is_supported():
        logger.debug(
            "Autostart not supported on this platform; skipping first-run enable"
        )
        return
    from aw_core import dirs  # deferred: keep this module importable without aw_core

    marker = Path(dirs.get_data_dir("aw-qt")) / _first_run_marker_name()
    if marker.exists():
        return
    try:
        enable()
    except AutostartError as e:
        logger.warning(
            f"Could not enable autostart on first run (will retry next launch): {e}"
        )
        return
    # Persist the one-time decision before changing another app's login entry.
    # If this fails, retrying must leave a user's Tauri preference alone.
    try:
        _write_text_atomic(marker, "start-at-login was enabled on first run\n")
    except OSError as e:
        logger.warning(
            f"Could not record first-run autostart (leaving Tauri unchanged): {e}"
        )
        return
    take_over_from_tauri()
    logger.info("Enabled start-at-login on first run")
