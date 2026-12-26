"""aw-awatcher has its own config, so aw-qt must tell it which server to use."""

from pathlib import Path
from unittest.mock import patch

import pytest

from aw_qt.manager import Manager, Module

# aw-qt starts a module by its native path, so on Windows these are backslashed.
AWATCHER = str(Path("/bundled/aw-awatcher"))
AFK = str(Path("/bundled/aw-watcher-afk"))


def spawned_args(module, testing=False):
    with patch("aw_qt.manager.subprocess.Popen") as popen:
        module.start(testing)
    return popen.call_args.args[0]


def awatcher(port=None):
    module = Module("aw-awatcher", Path("/bundled/aw-awatcher"), "bundled")
    module.server_port = port
    return module


def test_gets_the_port_of_a_non_default_server():
    assert spawned_args(awatcher(5667)) == [AWATCHER, "--port", "5667"]


def test_own_config_stays_in_charge_at_the_default_port():
    # A user may have pointed awatcher at another host or port themselves.
    assert spawned_args(awatcher(5600)) == [AWATCHER]


def test_testing_passes_the_port_instead_of_an_unknown_flag():
    assert spawned_args(awatcher(5666), testing=True) == [
        AWATCHER, "--port", "5666"
    ]


def test_without_autostart_reads_the_configured_port(monkeypatch):
    profiles = []
    monkeypatch.setattr(
        "aw_qt.config._read_server_port", lambda profile: profiles.append(profile) or 5670
    )
    monkeypatch.setenv("AW_PROFILE", "study")
    assert spawned_args(awatcher()) == [AWATCHER, "--port", "5670"]
    assert profiles == ["study"]


@pytest.mark.parametrize("testing,expected", [(False, []), (True, ["--testing"])])
def test_other_watchers_are_unchanged(testing, expected):
    module = Module("aw-watcher-afk", Path("/bundled/aw-watcher-afk"), "bundled")
    module.server_port = 5667
    assert spawned_args(module, testing) == [AFK, *expected]


def test_autostart_on_wayland_passes_the_server_port():
    modules = [
        Module(name, Path("/bundled") / name, "bundled")
        for name in ("aw-server-rust", "aw-watcher-window", "aw-watcher-afk", "aw-awatcher")
    ]

    def discover(manager):
        manager.modules = modules

    with patch.object(Manager, "discover_modules", discover), patch(
        "aw_qt.manager._is_wayland", return_value=True
    ), patch.object(Module, "_probe_external_server", return_value=False), patch(
        "aw_qt.manager.wait_for_server", return_value=True
    ), patch("aw_qt.manager.subprocess.Popen") as popen:
        manager = Manager()
        thread = manager.autostart(
            ["aw-server-rust", "aw-watcher-window", "aw-watcher-afk"], port=5667
        )
        if thread is not None:
            thread.join(10)

    commands = [call.args[0] for call in popen.call_args_list]
    assert [AWATCHER, "--port", "5667"] in commands
    assert not any("aw-watcher" in command[0] for command in commands)
