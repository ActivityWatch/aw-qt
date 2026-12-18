import importlib
import sqlite3
from pathlib import Path

import aw_core.dirs

from aw_qt.main import other_server_data_notice

main = importlib.import_module("aw_qt.main")


def _create_rust_db(path: Path, with_event: bool) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(path) as conn:
        conn.execute("CREATE TABLE events (id INTEGER PRIMARY KEY, data TEXT)")
        if with_event:
            conn.execute("INSERT INTO events (data) VALUES ('{}')")
        conn.commit()


def test_notice_returned_when_rust_db_has_events(tmp_path, monkeypatch):
    _create_rust_db(tmp_path / "sqlite.db", with_event=True)
    monkeypatch.setattr(main, "_rust_server_data_dir", lambda: tmp_path)

    notice = other_server_data_notice("default", ["aw-server", "aw-watcher-afk"])
    assert notice is not None
    assert "aw-server-rust" in notice


def test_no_notice_when_running_aw_server_rust(tmp_path, monkeypatch):
    _create_rust_db(tmp_path / "sqlite.db", with_event=True)
    monkeypatch.setattr(main, "_rust_server_data_dir", lambda: tmp_path)

    assert other_server_data_notice("default", ["aw-server-rust", "aw-watcher-afk"]) is None


def test_no_notice_when_rust_db_missing_or_empty(tmp_path, monkeypatch):
    monkeypatch.setattr(main, "_rust_server_data_dir", lambda: tmp_path)
    assert other_server_data_notice("default", ["aw-server"]) is None

    _create_rust_db(tmp_path / "sqlite.db", with_event=False)
    assert other_server_data_notice("default", ["aw-server"]) is None


def test_notice_uses_profile_suffix(tmp_path, monkeypatch):
    """Each profile reads its own database, even when another profile's DB has events."""
    _create_rust_db(tmp_path / "sqlite.db", with_event=False)
    _create_rust_db(tmp_path / "sqlite-research.db", with_event=True)
    monkeypatch.setattr(main, "_rust_server_data_dir", lambda: tmp_path)

    assert other_server_data_notice("default", ["aw-server"]) is None
    notice = other_server_data_notice("research", ["aw-server"])
    assert notice is not None
    assert "aw-server-rust" in notice


def test_no_notice_when_python_server_did_not_start(tmp_path, monkeypatch):
    """An adopted external server may be aw-server-rust, so the claim is unverifiable."""
    _create_rust_db(tmp_path / "sqlite.db", with_event=True)
    monkeypatch.setattr(main, "_rust_server_data_dir", lambda: tmp_path)

    assert (
        other_server_data_notice(
            "default", ["aw-server"], python_server_started=False
        )
        is None
    )


def test_windows_data_dir_drops_the_appauthor_component(monkeypatch):
    """aw-server-rust stores data in %LOCALAPPDATA%\\activitywatch, not ...\\activitywatch\\activitywatch."""
    calls = []

    def fake_user_data_dir(appname, appauthor=None):
        calls.append((appname, appauthor))
        return "/local/activitywatch"

    monkeypatch.setattr(main.sys, "platform", "win32")
    monkeypatch.setattr(main.platformdirs, "user_data_dir", fake_user_data_dir)

    assert main._rust_server_data_dir() == Path("/local/activitywatch/aw-server-rust")
    assert calls == [(aw_core.dirs._get_appname(), False)]


def test_non_windows_data_dir_uses_aw_core(tmp_path, monkeypatch):
    monkeypatch.setattr(main.sys, "platform", "linux")
    monkeypatch.setattr(aw_core.dirs, "get_data_dir", lambda name: str(tmp_path / name))

    assert main._rust_server_data_dir() == tmp_path / "aw-server-rust"


def test_python_server_started_by_us_checks_every_aw_server_copy(tmp_path):
    """A stopped system copy listed first must not hide the bundled copy aw-qt launched."""
    from types import SimpleNamespace

    def module(started):
        return SimpleNamespace(
            name="aw-server", started=started, adopted_external_server=False
        )

    stopped, launched = module(False), module(True)
    assert main._python_server_started_by_us(SimpleNamespace(modules=[stopped, launched]))
    assert main._python_server_started_by_us(SimpleNamespace(modules=[launched, stopped]))
    assert not main._python_server_started_by_us(SimpleNamespace(modules=[stopped]))
