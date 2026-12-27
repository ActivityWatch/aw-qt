import importlib
import sqlite3
from pathlib import Path
from unittest.mock import MagicMock, patch

import aw_core.dirs
import pytest

from aw_qt.main import other_server_data_notice

main = importlib.import_module("aw_qt.main")


def _create_rust_db(path: Path, with_event: bool) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(path) as conn:
        conn.execute("CREATE TABLE events (id INTEGER PRIMARY KEY, data TEXT)")
        if with_event:
            conn.execute("INSERT INTO events (data) VALUES ('{}')")
        conn.commit()


@pytest.fixture(autouse=True)
def aw_qt_data_dir(tmp_path, monkeypatch):
    path = tmp_path / "aw-qt-data"
    path.mkdir()
    monkeypatch.setattr(aw_core.dirs, "get_data_dir", lambda name: str(path))
    return path


def test_notice_returned_when_rust_db_has_events(tmp_path, monkeypatch):
    _create_rust_db(tmp_path / "sqlite.db", with_event=True)
    monkeypatch.setattr(main, "_rust_server_data_dir", lambda: tmp_path)

    notice = other_server_data_notice("default", ["aw-server", "aw-watcher-afk"])
    assert notice is not None
    assert "new ActivityWatch app" in notice[0]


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
    assert "new ActivityWatch app" in notice[0]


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


def test_notice_comes_once_until_the_other_database_records_again(tmp_path, monkeypatch):
    db = tmp_path / "sqlite.db"
    _create_rust_db(db, with_event=True)
    monkeypatch.setattr(main, "_rust_server_data_dir", lambda: tmp_path)

    # Not seen yet (no tray, say): it comes again.
    assert other_server_data_notice("default", ["aw-server"]) is not None
    notice = other_server_data_notice("default", ["aw-server"])
    assert notice is not None
    notice[1]()
    assert other_server_data_notice("default", ["aw-server"]) is None

    # Opening the other app without recording anything only touches the file.
    with sqlite3.connect(db) as conn:
        conn.execute("CREATE TABLE key_value (key TEXT)")
    assert other_server_data_notice("default", ["aw-server"]) is None

    with sqlite3.connect(db) as conn:
        conn.execute("INSERT INTO events (data) VALUES ('{}')")
    assert other_server_data_notice("default", ["aw-server"]) is not None


def test_seen_notice_counts_for_its_own_profile_only(tmp_path, monkeypatch):
    _create_rust_db(tmp_path / "sqlite.db", with_event=True)
    _create_rust_db(tmp_path / "sqlite-testing.db", with_event=True)
    monkeypatch.setattr(main, "_rust_server_data_dir", lambda: tmp_path)

    notice = other_server_data_notice("default", ["aw-server"])
    assert notice is not None
    notice[1]()
    assert other_server_data_notice("default", ["aw-server"]) is None
    assert other_server_data_notice("testing", ["aw-server"]) is not None


def test_unusable_state_file_does_not_stop_the_start(tmp_path, monkeypatch, aw_qt_data_dir):
    _create_rust_db(tmp_path / "sqlite.db", with_event=True)
    monkeypatch.setattr(main, "_rust_server_data_dir", lambda: tmp_path)
    (aw_qt_data_dir / "other-server-notice.txt").mkdir()

    notice = other_server_data_notice("default", ["aw-server"])
    assert notice is not None
    notice[1]()


@pytest.mark.parametrize("can_show", [True, False])
def test_notice_counts_as_seen_only_when_a_tray_showed_it(can_show):
    from aw_qt import trayicon

    mark_seen = MagicMock()
    with patch.object(trayicon, "QApplication"), patch.object(
        trayicon, "TrayIcon"
    ) as tray, patch.object(trayicon, "QSystemTrayIcon") as system_tray, patch.object(
        trayicon.QtCore.QTimer, "singleShot"
    ) as single_shot, patch.object(trayicon, "QIcon"), patch.object(
        trayicon, "QWidget"
    ), patch.object(trayicon.signal, "signal"):
        system_tray.supportsMessages.return_value = can_show
        trayicon.run(MagicMock(), startup_notice=("text", mark_seen))
        for call in single_shot.call_args_list:
            if call.args[1].__name__ == "show_startup_notice":
                call.args[1]()

    assert tray.return_value.showMessage.called is can_show
    assert mark_seen.called is can_show
