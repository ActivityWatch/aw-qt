"""aw-server-rust and aw-core keep settings in different folders on Windows."""

import sys
from concurrent.futures import ThreadPoolExecutor, wait
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import platformdirs
import pytest

from aw_qt.config import (
    _read_server_rust_host,
    _read_server_rust_port,
    _with_profile_env,
    config_folder,
    dashboard_auth,
)
from aw_qt.manager import Manager, Module
from aw_qt.trayicon import TrayIcon

SETTINGS = 'address = "{}"\nport = {}\n[auth]\napi_key = "{}"\n'


@pytest.fixture
def local_appdata(tmp_path, monkeypatch):
    """platformdirs as on Windows: a folder for the author unless told not to."""

    def windows_dir(appname, appauthor=None, *args, **kwargs):
        author = [] if appauthor is False else [appauthor or appname]
        return str(tmp_path.joinpath(*author, appname))

    for kind in ("config", "data", "cache"):
        monkeypatch.setattr(platformdirs, f"user_{kind}_dir", windows_dir)
    monkeypatch.setattr(sys, "platform", "win32")
    return tmp_path


def write(folder: Path, filename: str, address: str, port: int, key: str) -> None:
    folder.mkdir(parents=True, exist_ok=True)
    (folder / filename).write_text(SETTINGS.format(address, port, key))


@pytest.mark.parametrize(
    "profile, appname, filename",
    [
        ("default", "activitywatch", "config.toml"),
        ("research", "activitywatch-research", "config.toml"),
        ("research", "activitywatch", "config-research.toml"),
    ],
)
def test_settings_are_read_where_the_server_reads_them(
    local_appdata, profile, appname, filename
):
    write(local_appdata / appname / "aw-server-rust", filename, "::1", 5601, "secret")
    # In aw-core's folder the server ignores them, so aw-qt must, too.
    write(
        local_appdata / appname / appname / "aw-server-rust",
        filename,
        "127.0.0.1",
        5602,
        "unused",
    )

    assert _read_server_rust_port(profile) == 5601
    assert _read_server_rust_host(profile) == "::1"
    assert dashboard_auth(profile, 5601) == ("::1", "secret")


def test_no_empty_folder_is_left_where_the_server_does_not_look(local_appdata):
    assert _read_server_rust_port("default") is None

    assert not list(local_appdata.rglob("aw-server-rust"))


@pytest.fixture
def manager(monkeypatch):
    """Both servers are installed, as in the bundle, and neither is running."""

    def start(module, testing, launch_guard=None):
        process = MagicMock(returncode=None)
        process.terminate.side_effect = lambda: setattr(process, "returncode", 0)
        module._process = process
        module.started = True

    monkeypatch.setattr(Module, "start", start)
    with patch.object(Manager, "discover_modules"):
        manager = Manager()
    manager.modules = [
        Module(name, Path("/bundled") / name, "bundled")
        for name in ("aw-server", "aw-server-rust")
    ]
    return manager


def shown_folder(manager) -> Path:
    return Path(TrayIcon._config_folder(SimpleNamespace(manager=manager)))


@pytest.mark.parametrize("stopped", [False, True], ids=["running", "stopped"])
@pytest.mark.parametrize(
    "server, platform, folder",
    [
        ("aw-server-rust", "win32", "activitywatch"),
        ("aw-server", "win32", "activitywatch/activitywatch"),
        ("aw-server-rust", "linux", "activitywatch/activitywatch"),
    ],
)
def test_open_config_folder_leads_to_the_servers_settings(
    local_appdata, monkeypatch, manager, server, platform, folder, stopped
):
    monkeypatch.setattr(sys, "platform", platform)
    manager.autostart([server])
    if stopped:  # to edit its settings
        assert manager.toggle(manager.resolve(server)) is False

    shown = shown_folder(manager)

    assert shown == local_appdata / folder
    assert shown.is_dir()


def test_open_config_folder_follows_a_change_of_server_in_the_menu(
    local_appdata, manager
):
    python, rust = manager.modules
    manager.autostart(["aw-server"])

    manager.toggle(python)
    manager.toggle(rust)
    manager.toggle(rust)
    assert shown_folder(manager) == local_appdata / "activitywatch"

    # A server that is running counts more than one that was stopped later.
    manager.toggle(python)
    manager.toggle(rust)
    manager.toggle(rust)
    assert shown_folder(manager) == local_appdata / "activitywatch/activitywatch"


def test_open_config_folder_without_a_server(local_appdata, manager):
    manager.autostart([])

    assert shown_folder(manager) == local_appdata / "activitywatch/activitywatch"


def test_config_folder_waits_for_a_lookup_in_another_profile(
    local_appdata, monkeypatch
):
    monkeypatch.setenv("AW_PROFILE", "research")
    with ThreadPoolExecutor(1) as pool:
        with _with_profile_env("default"):
            shown = pool.submit(config_folder, True)
            wait([shown], timeout=0.2)

        assert shown.result(timeout=5) == str(local_appdata / "activitywatch-research")


@pytest.mark.parametrize("entrypoint", ["start", "toggle", "autostart", "restart"])
@pytest.mark.parametrize("failure", ["launch-error", "external-refusal"])
@pytest.mark.parametrize("python_ran", [True, False], ids=["after-python", "first"])
def test_config_folder_after_an_unsuccessful_start(
    local_appdata, monkeypatch, entrypoint, failure, python_ran
):
    with patch.object(Manager, "discover_modules"):
        manager = Manager()
    python, rust = manager.modules = [
        Module(name, Path("/bundled") / name, "bundled")
        for name in ("aw-server", "aw-server-rust")
    ]
    monkeypatch.setattr("subprocess.STARTUPINFO", MagicMock(), raising=False)
    monkeypatch.setattr("subprocess.STARTF_USESHOWWINDOW", 1, raising=False)
    process = MagicMock(returncode=None)
    process.terminate.side_effect = lambda: setattr(process, "returncode", 0)
    with patch.object(Module, "_probe_external_server", return_value=False), patch(
        "subprocess.Popen", return_value=process
    ):
        if python_ran:
            manager.start("aw-server")
            manager.toggle(python)
    assert not python.started
    assert shown_folder(manager) == local_appdata / "activitywatch/activitywatch"

    with patch.object(
        Module, "_probe_external_server", return_value=failure == "external-refusal"
    ), patch.object(Module, "_refusal_reason", return_value="different datastore"), patch(
        "subprocess.Popen", side_effect=OSError("executable missing")
    ):
        rust._external_server_port = 5600
        if entrypoint == "autostart":
            manager.autostart([rust.name])  # Logs launch errors rather than raising.
        else:
            def launch():
                if entrypoint == "start":
                    manager.start(rust.name)
                else:
                    getattr(manager, entrypoint)(rust)

            if failure == "launch-error":
                with pytest.raises(OSError, match="executable missing"):
                    launch()
            else:
                launch()

    assert not rust.started
    if python_ran and failure == "launch-error":
        assert manager.server_name == python.name
        assert shown_folder(manager) == local_appdata / "activitywatch/activitywatch"
    else:
        # The refusal message asks for another port in this server's config.
        assert manager.server_name == rust.name
        assert shown_folder(manager) == local_appdata / "activitywatch"


@pytest.mark.parametrize("cancel", ["superseded", "shutdown", "blocked"])
def test_cancelled_start_keeps_the_last_servers_config_folder(
    local_appdata, manager, cancel
):
    python, rust = manager.modules
    manager.start(python.name)
    manager.toggle(python)
    with manager._notify_lock:
        claim = manager._take_start_locked(rust.name)
        assert claim is not None
        if cancel == "superseded":
            manager._starting.pop(rust.name)
        elif cancel == "shutdown":
            manager._shutting_down = True
        else:
            rust.foreign_server_port = 5600
    manager._spawn_claimed(claim)

    assert not rust.started
    assert manager.server_name == python.name
    assert shown_folder(manager) == local_appdata / "activitywatch/activitywatch"
