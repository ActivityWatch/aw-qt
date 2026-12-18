import sqlite3
from pathlib import Path

import aw_core.dirs

from aw_qt.main import other_server_data_notice


def _create_rust_db(path: Path, with_event: bool) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(path) as conn:
        conn.execute("CREATE TABLE events (id INTEGER PRIMARY KEY, data TEXT)")
        if with_event:
            conn.execute("INSERT INTO events (data) VALUES ('{}')")
        conn.commit()


def test_notice_returned_when_rust_db_has_events(tmp_path, monkeypatch):
    _create_rust_db(tmp_path / "sqlite.db", with_event=True)
    monkeypatch.setattr(aw_core.dirs, "get_data_dir", lambda name: str(tmp_path))

    notice = other_server_data_notice("default", ["aw-server", "aw-watcher-afk"])
    assert notice is not None
    assert "aw-server-rust" in notice


def test_no_notice_when_running_aw_server_rust(tmp_path, monkeypatch):
    _create_rust_db(tmp_path / "sqlite.db", with_event=True)
    monkeypatch.setattr(aw_core.dirs, "get_data_dir", lambda name: str(tmp_path))

    assert other_server_data_notice("default", ["aw-server-rust", "aw-watcher-afk"]) is None


def test_no_notice_when_rust_db_missing_or_empty(tmp_path, monkeypatch):
    monkeypatch.setattr(aw_core.dirs, "get_data_dir", lambda name: str(tmp_path))
    assert other_server_data_notice("default", ["aw-server"]) is None

    _create_rust_db(tmp_path / "sqlite.db", with_event=False)
    assert other_server_data_notice("default", ["aw-server"]) is None


def test_notice_uses_profile_suffix(tmp_path, monkeypatch):
    _create_rust_db(tmp_path / "sqlite-research.db", with_event=True)
    monkeypatch.setattr(aw_core.dirs, "get_data_dir", lambda name: str(tmp_path))

    assert other_server_data_notice("default", ["aw-server"]) is None
    notice = other_server_data_notice("research", ["aw-server"])
    assert notice is not None
    assert "aw-server-rust" in notice


def test_no_notice_when_python_server_did_not_start(tmp_path, monkeypatch):
    """An adopted external server may be aw-server-rust, so the claim is unverifiable."""
    _create_rust_db(tmp_path / "sqlite.db", with_event=True)
    monkeypatch.setattr(aw_core.dirs, "get_data_dir", lambda name: str(tmp_path))

    assert (
        other_server_data_notice(
            "default", ["aw-server"], python_server_started=False
        )
        is None
    )
