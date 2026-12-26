import os
import sys
import logging
import subprocess
import platform
import signal
import select
import threading
from typing import Optional
from time import sleep

import click
from PyQt6.QtCore import QLockFile
from aw_core.log import setup_logging

from . import autostart
from .manager import Manager
from .config import (
    AwQtSettings,
    SERVER_MODULES,
    _read_server_port,
    bypass_proxy_for_local_server,
)
from .profile import (
    DEFAULT_PROFILE,
    export_profile,
    is_testing,
    profile_suffix,
    resolve_profile,
)

logger = logging.getLogger(__name__)


def _ensure_output_streams() -> None:
    # Desktop launchers can leave stdout/stderr on a disconnected terminal or pipe.
    # Repair unusable descriptors before either aw-qt or its modules write.
    for fd in (1, 2):
        unusable = False
        try:
            os.write(fd, b"")
            if sys.platform != "win32":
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


def _install_startup_signal_handlers(manager: Manager) -> threading.Event:
    """Stop the modules on SIGTERM/SIGINT from the moment they can exist.

    ``trayicon.run()`` installs its own handlers, but only after autostart has
    spawned the server and watchers. A signal in that window used Python's
    default handler: aw-qt died with -15 and its children kept running
    (ActivityWatch/aw-qt#170). Raising SystemExit from the handler unwinds
    ``main()`` wherever it was, including the --no-gui wait. Shutdown is
    shutdown-aware (``Manager._shutting_down``), so a module being spawned
    right now is retired instead of orphaned.

    A signal landing while this thread is inside a module launch (after
    ``Popen`` returned, before the module is marked started) cannot stop that
    child yet. There the handler only stops everything else and records the
    request in the returned event; the launch retires its own child when it
    finishes and ``main()`` exits right after autostart.
    """
    exit_requested = threading.Event()
    handling = False

    def _handler(signum: int, _frame: object) -> None:
        nonlocal handling
        # A repeated signal must not re-enter and cut the shutdown short. Do
        # not use SIG_IGN for this: children inherit ignored dispositions
        # across exec, and a module spawned after it would ignore SIGTERM.
        if handling:
            return
        handling = True
        # Do not log from here. A signal can land while this thread is inside a
        # log write, and any log call now raises "reentrant call inside
        # BufferedWriter" until the handler returns. stop_all() and
        # Module.stop() log too, so silence logging for the shutdown instead of
        # letting that exception skip the stop.
        logging.disable(logging.CRITICAL)
        try:
            manager.stop_all()
        finally:
            logging.disable(logging.NOTSET)
        if manager.defer_exit_if_launching():
            exit_requested.set()
            return
        sys.exit(0)

    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, _handler)
    return exit_requested


def _acquire_single_instance_lock(profile: str) -> QLockFile:
    """Ensure only one instance of aw-qt runs at a time.

    Uses QLockFile for cross-platform single-instance enforcement.
    The returned lock must be kept alive for the duration of the process.
    Exits with code 1 if another instance is already running.
    """
    import aw_core.dirs

    data_dir = aw_core.dirs.get_data_dir("aw-qt")
    lock_path = os.path.join(data_dir, f"aw-qt{profile_suffix(profile)}.lock")

    lock = QLockFile(lock_path)
    lock.setStaleLockTime(0)  # Only release when the process explicitly unlocks

    if not lock.tryLock(100):
        if lock.error() == QLockFile.LockError.LockFailedError:
            _ok, pid, _hostname, _appname = lock.getLockInfo()
            msg = f"Another instance of aw-qt is already running (PID {pid}). Exiting."
        else:
            msg = f"Failed to acquire instance lock ({lock.error()}). Exiting."
        logger.warning(msg)
        print(msg)
        sys.exit(1)

    return lock


@click.command("aw-qt", help="A trayicon and service manager for ActivityWatch")
@click.option(
    "--testing", is_flag=True, help="Run the trayicon and services in testing mode"
)
@click.option(
    "--profile",
    "profile_name",
    default=None,
    help=(
        "Run an isolated instance under this profile name (data, config, port "
        "and lockfile are separate). --testing is an alias for --profile testing."
    ),
)
@click.option("-v", "--verbose", is_flag=True, help="Run with debug logging")
@click.option(
    "--autostart-modules",
    help="A comma-separated list of modules to autostart, or just `none` to not autostart anything.",
)
@click.option(
    "--no-gui",
    is_flag=True,
    help="Start aw-qt without a graphical user interface (terminal output only)",
)
@click.option(
    "-i",
    "--interactive",
    "interactive_cli",
    is_flag=True,
    help="Start aw-qt in interactive cli mode (forces --no-gui)",
)
def main(
    testing: bool,
    profile_name: Optional[str],
    verbose: bool,
    autostart_modules: Optional[str],
    no_gui: bool,
    interactive_cli: bool,
) -> None:
    _ensure_output_streams()

    # Since the .app can crash when started from Finder for unknown reasons, we send a syslog message here to make debugging easier.
    if platform.system() == "Darwin":
        subprocess.call("syslog -s 'aw-qt started'", shell=True)

    try:
        profile = resolve_profile(profile_name, testing)
    except ValueError as e:
        raise click.UsageError(str(e)) from e
    testing = is_testing(profile)
    # Modules are spawned as subprocesses and inherit the profile from here.
    export_profile(profile)
    # Before anything talks to the local server or starts a module.
    bypass_proxy_for_local_server(os.environ)

    setup_logging("aw-qt", testing=testing, verbose=verbose, log_file=True)
    logger.info("Started aw-qt...")
    if profile != DEFAULT_PROFILE:
        logger.info(f"Running with profile: {profile}")

    # Since the .app can crash when started from Finder for unknown reasons, we send a syslog message here to make debugging easier.
    if platform.system() == "Darwin":
        subprocess.call("syslog -s 'aw-qt successfully started logging'", shell=True)

    # Prevent multiple instances from running simultaneously
    _lock = _acquire_single_instance_lock(profile)  # noqa: F841 (must stay alive)

    # Create a process group, become its leader
    # TODO: This shouldn't go here
    if sys.platform != "win32":
        # Running setpgrp when the python process is a session leader fails,
        # such as in a systemd service. See:
        # https://stackoverflow.com/a/51005084/1014208
        try:
            os.setpgrp()
        except PermissionError:
            pass

    config = AwQtSettings(profile=profile)
    # With --autostart-modules this run isn't using the configured list, so
    # tray toggles only change what is running and don't touch the config.
    autostart_overridden = bool(autostart_modules)
    _autostart_modules = (
        [m.strip() for m in autostart_modules.split(",") if m and m.lower() != "none"]
        if autostart_modules
        else config.autostart_modules
    )

    # A CLI override can select a different server type with its own port.
    # Keep the startup wait and tray URL on that effective server endpoint.
    # Without a server selection, retain the configured external server port.
    port = (
        _read_server_port(profile, _autostart_modules)
        if autostart_overridden
        and any(name in SERVER_MODULES for name in _autostart_modules)
        else config.port
    )

    if config.autostart_on_first_run and not testing:
        autostart.ensure_enabled_on_first_run()

    manager = Manager(testing=testing)
    startup_exit_requested = _install_startup_signal_handlers(manager)
    manager.autostart(_autostart_modules, port=port)
    if autostart_modules is None:
        # An explicit --autostart-modules list overrides the opt-in notify path too
        manager.autostart_notify_if_enabled(port)
    if startup_exit_requested.is_set():
        # A startup signal arrived mid-launch; the launch retired its child.
        sys.exit(0)

    if not no_gui and not interactive_cli:
        from . import trayicon  # pylint: disable=import-outside-toplevel

        # run the trayicon, wait for signal to quit
        error_code = trayicon.run(
            manager,
            testing=testing,
            port=port,
            profile=profile,
            persist_toggles=not autostart_overridden,
        )
    elif interactive_cli:
        # just an experiment, don't really see the use right now
        _interactive_cli(manager, startup_exit_requested)
        error_code = 0
    else:
        # wait for signal to quit
        if sys.platform == "win32":
            # Windows doesn't support signals, so we just sleep until interrupted
            try:
                sleep(threading.TIMEOUT_MAX)
            except KeyboardInterrupt:
                pass
        else:
            signal.pause()

        error_code = 0

    manager.stop_all()
    sys.exit(error_code)


def _interactive_cli(manager: Manager, exit_requested: threading.Event) -> None:
    while not exit_requested.is_set():
        answer = input("> ")
        if answer == "q":
            break

        tokens = answer.split(" ")
        t = tokens[0]
        if t == "start":
            if len(tokens) == 2:
                manager.start(tokens[1])
            else:
                print("Usage: start <module>")
        elif t == "stop":
            if len(tokens) == 2:
                manager.stop(tokens[1])
            else:
                print("Usage: stop <module>")
        elif t in ["s", "status"]:
            if len(tokens) == 1:
                manager.print_status()
            elif len(tokens) == 2:
                manager.print_status(tokens[1])
        elif not t.strip():
            # if t was empty string, or just whitespace, pretend like we didn't see that
            continue
        else:
            print(f"Unknown command: {t}")
