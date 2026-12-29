"""aw-server-rust and aw-core keep settings in different folders on Windows."""

import sys
from pathlib import Path
from types import SimpleNamespace

import platformdirs
import pytest

from aw_qt.config import _read_server_rust_host, _read_server_rust_port, dashboard_auth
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


@pytest.mark.parametrize(
    "server, platform, folder",
    [
        ("aw-server-rust", "win32", "activitywatch"),
        ("aw-server", "win32", "activitywatch/activitywatch"),
        ("aw-server-rust", "linux", "activitywatch/activitywatch"),
    ],
)
def test_open_config_folder_leads_to_the_servers_settings(
    local_appdata, monkeypatch, server, platform, folder
):
    monkeypatch.setattr(sys, "platform", platform)
    modules = [
        SimpleNamespace(name=name, started=name == server)
        for name in ("aw-server", "aw-server-rust")
    ]
    tray = SimpleNamespace(manager=SimpleNamespace(modules=modules))

    shown = Path(TrayIcon._config_folder(tray))

    assert shown == local_appdata / folder
    assert shown.is_dir()
