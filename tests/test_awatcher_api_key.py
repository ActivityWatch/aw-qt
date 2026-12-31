"""aw-awatcher does not read aw-server's config, so aw-qt hands it the API key."""

from pathlib import Path
from unittest.mock import patch

import pytest

from aw_core import dirs
from aw_qt.config import _shared_root_config_dir, _shared_root_rust_config
from aw_qt.manager import Manager, Module


@pytest.fixture(autouse=True)
def awatcher_config(tmp_path, monkeypatch):
    monkeypatch.delenv("AW_API_KEY", raising=False)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    path = tmp_path / "xdg" / "awatcher" / "config.toml"
    path.parent.mkdir(parents=True)
    return path


def write_server_config(module, content):
    name = "aw-server.toml" if module == "aw-server" else "config.toml"
    (Path(dirs.get_config_dir(module)) / name).write_text(content)


def spawned(port=5600, name="aw-awatcher", testing=False):
    module = Module(name, Path("/bundled") / name, "bundled")
    module.server_port = port
    with patch("aw_qt.manager.subprocess.Popen") as popen:
        module.start(testing)
    return popen.call_args


def handed_key(**kwargs):
    call = spawned(**kwargs)
    assert not any("key" in arg for arg in call.args[0])
    return call.kwargs["env"].get("AW_API_KEY")


def test_gets_the_key_of_the_python_server():
    write_server_config("aw-server", '[server.auth]\napi_key = "py-key"\n')
    assert handed_key() == "py-key"


@pytest.mark.parametrize("address", ["127.0.0.1", "0.0.0.0"])
def test_gets_the_key_of_the_rust_server_first(address):
    write_server_config("aw-server", '[server.auth]\napi_key = "py-key"\n')
    write_server_config(
        "aw-server-rust", f'address = "{address}"\n[auth]\napi_key = "rust-key"\n'
    )
    assert handed_key() == "rust-key"


def test_another_port_needs_a_server_configured_for_it():
    write_server_config(
        "aw-server", '[server]\nport = "5601"\n[server.auth]\napi_key = "py-key"\n'
    )
    assert handed_key(port=5601) == "py-key"
    assert handed_key(port=5600) is None


@pytest.mark.parametrize(
    "server,expected", [("aw-server", "py-key"), ("aw-server-rust", "rust-key")]
)
def test_gets_the_key_of_the_server_that_runs(server, expected):
    write_server_config("aw-server", '[server.auth]\napi_key = "py-key"\n')
    write_server_config("aw-server-rust", '[auth]\napi_key = "rust-key"\n')
    assert key_after_autostart(server, already_running=False) == expected
    # One that was already running is most likely the same.
    assert key_after_autostart(server, already_running=True) == expected


@pytest.mark.parametrize(
    "server,other,config",
    [
        ("aw-server-rust", "aw-server", '[server.auth]\napi_key = "key"\n'),
        ("aw-server", "aw-server-rust", '[auth]\napi_key = "key"\n'),
    ],
)
def test_a_server_that_was_already_running_can_be_the_other_one(server, other, config):
    write_server_config(other, config)
    assert key_after_autostart(server, already_running=True) == "key"
    assert key_after_autostart(server, already_running=False) is None


def key_after_autostart(server, already_running):
    modules = [
        Module(name, Path("/bundled") / name, "bundled")
        for name in ("aw-server", "aw-server-rust", "aw-awatcher")
    ]
    with patch.object(
        Manager, "discover_modules", lambda manager: setattr(manager, "modules", modules)
    ), patch.object(
        Module,
        "_probe_external_server",
        lambda module, *args, **kwargs: already_running and module.name == server,
    ), patch(
        "aw_qt.manager.wait_for_server", return_value=True
    ), patch("aw_qt.manager.subprocess.Popen") as popen:
        thread = Manager().autostart([server, "aw-awatcher"], port=5600)
        if thread is not None:
            thread.join(10)
    keys = [
        call.kwargs["env"].get("AW_API_KEY")
        for call in popen.call_args_list
        if "aw-awatcher" in call.args[0][0]
    ]
    assert len(keys) == 1
    return keys[0]


@pytest.mark.parametrize("server", ["aw-server", "aw-server-rust"])
def test_a_named_profile_can_have_its_key_in_the_shared_folder(monkeypatch, server):
    monkeypatch.setenv("AW_PROFILE", "study")
    if server == "aw-server":
        shared = Path(_shared_root_config_dir("aw-server")) / "aw-server.toml"
        shared_text = (
            '[server-study]\nport = "5670"\n[server-study.auth]\napi_key = "old"\n'
        )
        own_text = '[server]\nport = "5670"\n[server.auth]\napi_key = "own"\n'
    else:
        shared = Path(_shared_root_rust_config("study"))
        shared_text = 'port = 5670\n[auth]\napi_key = "old"\n'
        own_text = 'port = 5670\n[auth]\napi_key = "own"\n'
    shared.parent.mkdir(parents=True, exist_ok=True)
    shared.write_text(shared_text)
    assert handed_key(port=5670) == "old"
    write_server_config(server, own_text)
    assert handed_key(port=5670) == "own"


def test_testing_server_has_its_own_key(monkeypatch):
    monkeypatch.setenv("AW_PROFILE", "testing")
    monkeypatch.setattr("aw_qt.config._using_legacy_testing_root", lambda: True)
    write_server_config(
        "aw-server",
        '[server.auth]\napi_key = "py-key"\n[server-testing.auth]\napi_key = "test-key"\n',
    )
    assert handed_key(port=5666, testing=True) == "test-key"


@pytest.mark.parametrize(
    "config",
    [
        "",
        "[server]\n",
        '[server.auth]\n# api_key = ""\n',
        '[server.auth]\napi_key = ""\n',
        "[server.auth]\napi_key = true\n",
        '[server]\nauth = "py-key"\n',
        "not = valid = toml",
    ],
)
def test_no_key_in_the_server_config(config):
    write_server_config("aw-server", config)
    assert handed_key() is None


@pytest.mark.parametrize(
    "own_config,expected",
    [
        ('[server]\n# host = "127.0.0.1"\n', "py-key"),
        ('[server]\nhost = "localhost"\nport = 5600\n', "py-key"),
        ('[server]\napi-key = ""\n', "py-key"),
        ('[server]\nhost = "192.168.1.5"\n', None),
        ("[server]\nport = 5700\n", None),
        ('[server]\napi-key = "own"\n', None),
        ('[server]\napi_key = "own"\n', None),
    ],
)
def test_the_users_awatcher_config_stays_in_charge(
    awatcher_config, own_config, expected
):
    write_server_config("aw-server", '[server.auth]\napi_key = "py-key"\n')
    awatcher_config.write_text(own_config)
    assert handed_key() == expected


def test_the_users_environment_stays_in_charge(monkeypatch):
    write_server_config("aw-server", '[server.auth]\napi_key = "py-key"\n')
    monkeypatch.setenv("AW_API_KEY", "from-user")
    assert handed_key() == "from-user"


def test_other_watchers_are_not_given_a_key():
    write_server_config("aw-server", '[server.auth]\napi_key = "py-key"\n')
    assert handed_key(name="aw-watcher-afk") is None
