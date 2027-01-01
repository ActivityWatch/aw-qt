"""Unit tests for the Module manager."""

import json
import os
import signal
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Optional
from unittest.mock import ANY, MagicMock, patch

import pytest

import aw_qt.manager as manager_module
from aw_qt.manager import Module


@pytest.fixture
def module():
    """Create a test module with a mock path."""
    return Module("aw-test-module", Path("/usr/bin/true"), "system")


class TestModuleToggle:
    """Tests for Module.toggle() behavior, especially with crashed processes."""

    def test_toggle_starts_stopped_module(self, module):
        """Toggle should start a module that was never started."""
        assert not module.started
        assert not module.is_alive()

        with patch.object(module, "start") as mock_start:
            module.toggle(testing=True)
            mock_start.assert_called_once_with(True)

    def test_toggle_stops_running_module(self, module):
        """Toggle should stop a module that is running."""
        # Simulate a running process
        mock_proc = MagicMock(spec=subprocess.Popen)
        mock_proc.returncode = None  # None means still running

        # After terminate+wait, process should report as dead
        def fake_wait(timeout=None):
            mock_proc.returncode = -15  # SIGTERM

        mock_proc.wait.side_effect = fake_wait
        module._process = mock_proc
        module.started = True

        module.toggle(testing=True)
        assert not module.started
        assert module._process is None

    def test_toggle_restarts_crashed_module(self, module):
        """Toggle should restart a module that crashed (started=True, process dead).

        This is the key fix: previously, toggle checked `self.started` instead of
        `self.is_alive()`, so the first click would only call stop() (cleaning up
        state) without starting, requiring a second click to actually start.
        """
        # Simulate a crashed process: started=True but process exited
        mock_proc = MagicMock(spec=subprocess.Popen)
        mock_proc.returncode = 1  # Non-zero = exited
        module._process = mock_proc
        module.started = True

        assert not module.is_alive()  # Process is dead
        assert module.started  # But flag says started

        with patch.object(module, "start") as mock_start:
            module.toggle(testing=True)
            # Should have cleaned up and started in one toggle
            mock_start.assert_called_once_with(True)
            assert not module.started  # stop() was called to clean up


class TestModuleServerProbe:
    def test_aw_server_uses_python_server_port(self):
        mod = Module("aw-server", Path("/usr/bin/aw-server"), "system")

        with (
            patch("aw_qt.config._read_aw_server_port", return_value=5601),
            patch("aw_qt.config._read_server_rust_port", return_value=6601),
        ):
            assert mod._get_server_port(testing=False) == 5601

    def test_aw_server_rust_uses_rust_server_port(self):
        mod = Module("aw-server-rust", Path("/usr/bin/aw-server-rust"), "system")

        with (
            patch("aw_qt.config._read_aw_server_port", return_value=5601),
            patch("aw_qt.config._read_server_rust_port", return_value=6601),
        ):
            assert mod._get_server_port(testing=False) == 6601

    def test_aw_server_uses_python_server_host(self):
        mod = Module("aw-server", Path("/usr/bin/aw-server"), "system")

        with (
            patch("aw_qt.config._read_aw_server_host", return_value="::1"),
            patch("aw_qt.config._read_server_rust_host", return_value="127.0.0.2"),
        ):
            assert mod._get_server_host(testing=False) == "::1"

    def test_server_host_defaults(self):
        aw = Module("aw-server", Path("/usr/bin/aw-server"), "system")
        rust = Module("aw-server-rust", Path("/usr/bin/aw-server-rust"), "system")

        assert aw._get_server_host(testing=True) == "localhost"
        assert rust._get_server_host(testing=True) == "127.0.0.1"

    def test_server_address_combines_host_and_port(self):
        mod = Module("aw-server", Path("/usr/bin/aw-server"), "system")

        with (
            patch.object(mod, "_get_server_port", return_value=5600),
            patch.object(mod, "_get_server_host", return_value="::1"),
        ):
            assert mod.get_server_address(testing=False) == ("::1", 5600)

    def test_non_server_module_has_no_server_address(self):
        mod = Module("aw-watcher-afk", Path("/usr/bin/aw-watcher-afk"), "system")

        assert mod.get_server_address(testing=False) is None

    def test_probe_external_server_closes_response(self):
        mod = Module("aw-server", Path("/usr/bin/aw-server"), "system")
        response = MagicMock()

        with (
            patch.object(mod, "_get_server_port", return_value=5600),
            patch.object(manager_module, "_server_info", return_value=response) as info,
        ):
            assert mod._probe_external_server(testing=False) is True

        info.assert_called_once_with(5600, 0.2)
        response.__enter__.assert_called_once_with()
        response.__exit__.assert_called_once()

    def test_probe_external_server_allows_custom_timeout(self):
        mod = Module("aw-server", Path("/usr/bin/aw-server"), "system")
        response = MagicMock()

        with (
            patch.object(mod, "_get_server_port", return_value=5600),
            patch.object(manager_module, "_server_info", return_value=response) as info,
        ):
            assert mod._probe_external_server(testing=False, timeout=1.0) is True

        info.assert_called_once_with(5600, 1.0)

    def test_probe_external_server_cached_reuses_recent_result(self):
        mod = Module("aw-server", Path("/usr/bin/aw-server"), "system")

        with (
            patch("aw_qt.manager.monotonic", side_effect=[10.0, 10.4]),
            patch.object(mod, "_probe_external_server", return_value=True) as probe,
        ):
            assert mod._probe_external_server_cached(testing=True, max_age=1.0) is True
            assert mod._probe_external_server_cached(testing=True, max_age=1.0) is True

        assert probe.call_count == 1

    def test_probe_external_server_cached_refreshes_after_ttl(self):
        mod = Module("aw-server", Path("/usr/bin/aw-server"), "system")

        with (
            patch("aw_qt.manager.monotonic", side_effect=[10.0, 10.4, 11.5]),
            patch.object(mod, "_probe_external_server", side_effect=[True, False]) as probe,
        ):
            assert mod._probe_external_server_cached(testing=True, max_age=1.0) is True
            assert mod._probe_external_server_cached(testing=True, max_age=1.0) is True
            assert mod._probe_external_server_cached(testing=True, max_age=1.0) is False

        assert probe.call_count == 2


class TestModuleStart:
    def test_start_uses_longer_timeout_for_external_server_probe(self):
        mod = Module("aw-server", Path("/usr/bin/aw-server"), "system")

        with (
            patch.object(mod, "_probe_external_server", return_value=True) as probe,
            patch.object(mod, "_get_server_port", return_value=5600),
        ):
            mod.start(testing=False)

        probe.assert_called_once_with(False, timeout=1.0)
        assert mod.started is True
        assert mod._external_server is True


class TestModuleIsAlive:
    """Tests for Module.is_alive() behavior."""

    def test_is_alive_no_process(self, module):
        assert not module.is_alive()

    def test_is_alive_running(self, module):
        mock_proc = MagicMock(spec=subprocess.Popen)
        mock_proc.returncode = None
        module._process = mock_proc
        assert module.is_alive()

    def test_is_alive_exited(self, module):
        mock_proc = MagicMock(spec=subprocess.Popen)
        mock_proc.returncode = 0
        module._process = mock_proc
        assert not module.is_alive()

    def test_is_alive_reprobes_external_server(self):
        mod = Module("aw-server", Path("/usr/bin/aw-server"), "system")
        mod._external_server = True
        mod._external_server_testing = True
        mod.started = True

        with (
            patch("aw_qt.manager.monotonic", side_effect=[10.0, 11.5]),
            patch.object(mod, "_probe_external_server", side_effect=[True, False]) as probe,
        ):
            assert mod.is_alive()
            assert mod.is_alive() is False
            assert mod.started is True
            assert mod._external_server is False
            assert mod._external_server_testing is False

        assert probe.call_args_list[0].args == (True,)
        assert probe.call_args_list[1].args == (True,)

    def test_stop_external_server_resets_state_without_terminating_process(self):
        mod = Module("aw-server", Path("/usr/bin/aw-server"), "system")
        mod.started = True
        mod._external_server = True
        mod._external_server_testing = True
        mock_proc = MagicMock(spec=subprocess.Popen)
        mod._process = mock_proc
        mod._last_process = None
        mod._external_server_probe_cache = True
        mod._external_server_probe_cache_at = 10.0

        mod.stop()

        mock_proc.terminate.assert_not_called()
        mock_proc.wait.assert_not_called()
        assert mod.started is False
        assert mod._external_server is False
        assert mod._external_server_testing is False
        assert mod._external_server_probe_cache is None
        assert mod._external_server_probe_cache_at == 0.0
        assert mod._last_process is None
        assert mod._process is mock_proc


class TestModuleStop:
    """Module.stop() kills a module that doesn't exit after terminate()."""

    def test_kills_module_that_outlives_the_timeout(self, module):
        mock_proc = MagicMock(spec=subprocess.Popen)
        mock_proc.returncode = None

        def fake_wait(timeout=None):
            if not mock_proc.kill.called:
                raise subprocess.TimeoutExpired("aw-test-module", timeout)
            mock_proc.returncode = -9

        mock_proc.wait.side_effect = fake_wait
        module._process = mock_proc
        module.started = True

        module.stop()

        mock_proc.terminate.assert_called_once_with()
        mock_proc.wait.assert_any_call(timeout=manager_module.MODULE_STOP_TIMEOUT)
        mock_proc.kill.assert_called_once_with()
        assert not module.started
        assert module._process is None

    @pytest.mark.skipif(
        os.name == "nt", reason="terminate() is already a hard kill on Windows"
    )
    def test_stops_a_child_that_ignores_sigterm(self, module, monkeypatch):
        monkeypatch.setattr(manager_module, "MODULE_STOP_TIMEOUT", 0.5)
        ignore_sigterm = (
            "import signal, sys, time\n"
            "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
            "print('ready', flush=True)\n"
            "time.sleep(60)\n"
        )
        proc = subprocess.Popen(
            [sys.executable, "-c", ignore_sigterm],
            stdout=subprocess.PIPE,
            universal_newlines=True,
        )
        try:
            assert proc.stdout is not None
            assert proc.stdout.readline() == "ready\n"
            module._process = proc
            module.started = True

            module.stop()

            assert proc.returncode == -signal.SIGKILL
            assert not module.started
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait()
            if proc.stdout is not None:
                proc.stdout.close()


class TestGetUnexpectedStops:
    """Tests for Manager.get_unexpected_stops()."""

    def test_detects_crashed_module(self):
        from aw_qt.manager import Manager

        with patch.object(Manager, "discover_modules"):
            mgr = Manager(testing=True)

        mod = Module("aw-test", Path("/usr/bin/true"), "system")
        mock_proc = MagicMock(spec=subprocess.Popen)
        mock_proc.returncode = 1
        mod._process = mock_proc
        mod.started = True
        mgr.modules = [mod]

        unexpected = mgr.get_unexpected_stops()
        assert len(unexpected) == 1
        assert unexpected[0].name == "aw-test"

    def test_failed_status_check_does_not_hide_later_crashes(self, caplog):
        from aw_qt.manager import Manager

        with patch.object(Manager, "discover_modules"):
            mgr = Manager(testing=True)
        server = Module("aw-server", Path("/system/aw-server"), "system")
        watcher = Module("aw-watcher-afk", Path("/bundled/aw-watcher-afk"), "bundled")
        server.started = watcher.started = True
        mgr.modules = [server, watcher]
        with patch.object(server, "is_alive", side_effect=ValueError("invalid port")):
            assert mgr.get_unexpected_stops() == [watcher]
            assert mgr.get_unexpected_stops() == [watcher]
        assert server.started is True  # Unknown status is not a confirmed crash.
        assert "aw-server" in caplog.text
        assert "invalid port" in caplog.text

    def test_ignores_intentionally_stopped(self):
        from aw_qt.manager import Manager

        with patch.object(Manager, "discover_modules"):
            mgr = Manager(testing=True)

        mod = Module("aw-test", Path("/usr/bin/true"), "system")
        mod.started = False  # Intentionally stopped
        mgr.modules = [mod]

        unexpected = mgr.get_unexpected_stops()
        assert len(unexpected) == 0


class TestMacOSSystemPathDiscovery:
    """Tests for macOS-specific path augmentation in _discover_modules_system().

    When aw-qt is launched from Finder on macOS, PATH is minimal (/usr/bin:/bin:...)
    and doesn't include directories where AW modules are typically installed.
    The fix adds common macOS binary paths so modules can be found regardless
    of how aw-qt was launched.
    """

    def test_macos_adds_extra_paths_when_not_in_path(self):
        """On macOS, common install dirs are searched even if absent from PATH."""
        from aw_qt.manager import _discover_modules_system

        searched_paths: list[str] = []

        def fake_listdir(path: str) -> list[str]:
            searched_paths.append(path)
            return []  # no modules — we just want to see what paths were searched

        # Simulate minimal macOS Finder PATH
        minimal_path = ["/usr/bin", "/bin", "/usr/sbin", "/sbin"]

        with (
            patch.object(manager_module.platform, "system", return_value="Darwin"),
            patch("os.get_exec_path", return_value=list(minimal_path)),
            patch("os.path.isdir", return_value=True),
            patch("os.listdir", fake_listdir),
        ):
            _discover_modules_system()

        assert "/opt/homebrew/bin" in searched_paths, (
            "Homebrew (Apple Silicon) path should be searched on macOS"
        )
        assert "/usr/local/bin" in searched_paths, (
            "Homebrew (Intel) / pip global path should be searched on macOS"
        )
        # ~/.local/bin (expanduser result) should also be searched
        assert os.path.expanduser("~/.local/bin") in searched_paths, (
            "~/.local/bin (pip --user) should be searched on macOS"
        )

    def test_macos_does_not_duplicate_existing_path_entries(self):
        """Extra macOS paths should not be added if they're already in PATH."""
        from aw_qt.manager import _discover_modules_system

        searched_paths: list[str] = []

        def fake_listdir(path: str) -> list[str]:
            searched_paths.append(path)
            return []

        # PATH already includes the homebrew paths
        full_path = ["/usr/bin", "/bin", "/opt/homebrew/bin", "/usr/local/bin"]

        with (
            patch.object(manager_module.platform, "system", return_value="Darwin"),
            patch("os.get_exec_path", return_value=list(full_path)),
            patch("os.path.isdir", return_value=True),
            patch("os.listdir", fake_listdir),
        ):
            _discover_modules_system()

        # Each path should appear exactly once (no duplicates)
        homebrew_count = searched_paths.count("/opt/homebrew/bin")
        assert homebrew_count == 1, (
            f"/opt/homebrew/bin should appear exactly once, got {homebrew_count}"
        )

    def test_non_macos_does_not_add_extra_paths(self):
        """On non-macOS platforms, no extra paths should be added."""
        from aw_qt.manager import _discover_modules_system

        searched_paths: list[str] = []

        def fake_listdir(path: str) -> list[str]:
            searched_paths.append(path)
            return []

        minimal_path = ["/usr/bin", "/bin"]

        with (
            patch.object(manager_module.platform, "system", return_value="Linux"),
            patch("os.get_exec_path", return_value=list(minimal_path)),
            patch("os.path.isdir", return_value=True),
            patch("os.listdir", fake_listdir),
        ):
            _discover_modules_system()

        assert "/opt/homebrew/bin" not in searched_paths, (
            "Homebrew path should NOT be added on Linux"
        )


class _SettingsHandler(BaseHTTPRequestHandler):
    """Minimal aw-server stand-in serving /api/0/info and /api/0/settings/aw-notify."""

    notify_settings = None  # None => 404 (key missing)
    supporter_value = None  # None => 404 (key missing)
    settings_get_error: Optional[int] = None  # set to an HTTP status code to force an error

    def do_GET(self):
        if self.path == "/api/0/info":
            body = b"{}"
        elif self.path == "/api/0/settings/supporter":
            if self.supporter_value is None:
                self.send_response(404)
                self.end_headers()
                return
            body = json.dumps(self.supporter_value).encode()
        elif self.path == "/api/0/settings/aw-notify":
            if self.settings_get_error is not None:
                self.send_response(self.settings_get_error)
                self.end_headers()
                return
            if self.notify_settings is None:
                self.send_response(404)
                self.end_headers()
                return
            body = json.dumps(self.notify_settings).encode()
        else:
            self.send_response(404)
            self.end_headers()
            return
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        if self.path != "/api/0/settings/aw-notify":
            self.send_response(404)
            self.end_headers()
            return
        length = int(self.headers.get("Content-Length", 0))
        type(self).notify_settings = json.loads(self.rfile.read(length))
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"{}")

    def log_message(self, *args):
        pass


@pytest.fixture
def settings_server():
    server = HTTPServer(("127.0.0.1", 0), _SettingsHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield server, _SettingsHandler
    server.shutdown()
    _SettingsHandler.notify_settings = None
    _SettingsHandler.supporter_value = None
    _SettingsHandler.settings_get_error = None


class TestSupporterFlag:
    """The honor-system supporter flag comes from the server's settings store."""

    @pytest.mark.parametrize(
        "value,expected",
        [
            (True, True),
            (False, False),
            ("true", False),  # only a real boolean true counts
            ({"supporter": True}, False),  # object is not the scalar the web UI writes
            (None, False),  # key missing (404) => not a supporter
        ],
    )
    def test_read_supporter(self, settings_server, value, expected):
        server, handler = settings_server
        handler.supporter_value = value
        assert manager_module.read_supporter(server.server_port) is expected

    def test_read_supporter_server_down(self, monkeypatch):
        def unavailable(*args, **kwargs):
            raise manager_module.urllib.error.URLError("server unavailable")

        monkeypatch.setattr(manager_module.urllib.request, "urlopen", unavailable)
        assert manager_module.read_supporter(5600, timeout=0.2) is False

    def test_supporter_key_matches_the_web_ui(self):
        # aw-webui writes POST /0/settings/supporter with a bare boolean.
        assert manager_module.SUPPORTER_SETTINGS_KEY == "supporter"


class TestNotifyOptIn:
    """aw-notify starts only when the shared `aw-notify.enabled` setting is true."""

    @pytest.mark.parametrize(
        "settings,expected",
        [
            ({"enabled": True}, True),
            ({"enabled": False}, False),
            ({"alerts": []}, False),  # missing flag => opt-in default false
            ({"enabled": "true"}, False),  # only a real boolean true counts
            (None, False),  # key missing (404)
        ],
    )
    def test_read_notify_enabled(self, settings_server, settings, expected):
        server, handler = settings_server
        handler.notify_settings = settings
        assert manager_module.read_notify_enabled(server.server_port) is expected

    def test_read_notify_enabled_server_down(self):
        assert manager_module.read_notify_enabled(1, timeout=0.2) is False

    def _manager_with_notify(self):
        mgr = manager_module.Manager(testing=True)
        notify = Module(manager_module.NOTIFY_MODULE, Path("/usr/bin/true"), "system")
        mgr.modules = [notify]
        return mgr, notify

    def _run_autostart(self, mgr, port):
        t = mgr.autostart_notify_if_enabled(port)
        t.join(timeout=5)

    def test_starts_when_enabled(self, settings_server):
        server, handler = settings_server
        handler.notify_settings = {"enabled": True}
        mgr, notify = self._manager_with_notify()
        with patch.object(notify, "start") as mock_start:
            self._run_autostart(mgr, server.server_port)
        mock_start.assert_called_once_with(True, launch_guard=ANY)

    @pytest.mark.parametrize("settings", [{"enabled": False}, {"alerts": []}, None])
    def test_does_not_start_when_disabled_or_missing(self, settings_server, settings):
        server, handler = settings_server
        handler.notify_settings = settings
        mgr, notify = self._manager_with_notify()
        with patch.object(notify, "start") as mock_start:
            self._run_autostart(mgr, server.server_port)
        mock_start.assert_not_called()

    def test_does_not_start_after_shutdown_begins(self, settings_server):
        """A late autostart thread must not start aw-notify after stop_all()."""
        server, handler = settings_server
        handler.notify_settings = {"enabled": True}
        mgr, notify = self._manager_with_notify()
        mgr._shutting_down = True
        with patch.object(notify, "start") as mock_start:
            self._run_autostart(mgr, server.server_port)
        mock_start.assert_not_called()

    def test_does_not_start_twice_when_already_running(self, settings_server):
        """A manual start must not duplicate an instance autostart already ran."""
        _server, handler = settings_server
        handler.notify_settings = {"enabled": True}
        mgr, notify = self._manager_with_notify()
        notify.started = True
        with patch.object(notify, "start") as mock_start:
            mgr.start_notify()
        mock_start.assert_not_called()

    def test_retries_transient_read_error_then_starts(self, settings_server):
        """One transient settings-read failure must not leave notifications off."""
        server, handler = settings_server
        handler.notify_settings = {"enabled": True}
        mgr, notify = self._manager_with_notify()
        real_read = manager_module._read_notify_enabled_or_raise
        calls = {"n": 0}

        def flaky(port, timeout=2.0):
            calls["n"] += 1
            if calls["n"] == 1:
                raise OSError("transient")
            return real_read(port, timeout)

        with patch.object(manager_module, "_read_notify_enabled_or_raise", flaky), patch.object(
            manager_module, "sleep", lambda _s: None
        ), patch.object(notify, "start") as mock_start:
            self._run_autostart(mgr, server.server_port)
        assert calls["n"] == 2
        mock_start.assert_called_once_with(True, launch_guard=ANY)

    def test_noop_without_installed_module(self, settings_server):
        server, handler = settings_server
        handler.notify_settings = {"enabled": True}
        mgr = manager_module.Manager(testing=True)
        mgr.modules = []
        with patch.object(mgr, "start") as mock_start:
            self._run_autostart(mgr, server.server_port)
        mock_start.assert_not_called()


class TestWriteNotifyEnabled:
    def test_sets_flag_and_preserves_other_keys(self, settings_server):
        server, handler = settings_server
        handler.notify_settings = {"alerts": [1, 2], "http_port": 5601}
        assert manager_module.write_notify_enabled(server.server_port, True) is True
        assert handler.notify_settings == {
            "alerts": [1, 2],
            "http_port": 5601,
            "enabled": True,
        }
        assert manager_module.write_notify_enabled(server.server_port, False) is True
        assert handler.notify_settings["enabled"] is False
        assert handler.notify_settings["alerts"] == [1, 2]

    def test_creates_settings_when_key_missing(self, settings_server):
        server, handler = settings_server
        handler.notify_settings = None
        assert manager_module.write_notify_enabled(server.server_port, True) is True
        assert handler.notify_settings == {"enabled": True}

    def test_returns_false_when_server_down(self):
        assert manager_module.write_notify_enabled(1, True, timeout=0.2) is False

    def test_returns_false_and_does_not_post_when_read_fails(self, settings_server):
        """A transient non-404 error during the read must abort the write.

        If we allowed the write to proceed with an empty settings dict, we would
        POST {"enabled": <value>} and destroy any other keys (alerts, http_port,
        etc.) the user had configured.
        """
        server, handler = settings_server
        handler.notify_settings = {"alerts": [1], "http_port": 5601}
        handler.settings_get_error = 500  # simulate transient server error on read
        result = manager_module.write_notify_enabled(server.server_port, True)
        assert result is False
        # settings must be unchanged — write must not have been attempted
        assert handler.notify_settings == {"alerts": [1], "http_port": 5601}


class TestCleanExitDetection:
    """A module that exits with code 0 did so intentionally.

    ``aw-notify`` exits 0 while notifications are disabled by its opt-in gate.
    Auto-restarting that is what made aw-qt restart it every poll interval, so
    the tray must be able to tell a clean exit apart from a crash.
    """

    def test_exited_cleanly_true_for_zero_returncode(self):
        mod = Module("aw-notify", Path("/usr/bin/true"), "bundled")
        proc = MagicMock(spec=subprocess.Popen)
        proc.returncode = 0
        mod._process = proc
        mod.started = True
        assert mod.exited_cleanly() is True

    def test_exited_cleanly_false_for_crash(self):
        mod = Module("aw-test", Path("/usr/bin/true"), "system")
        proc = MagicMock(spec=subprocess.Popen)
        proc.returncode = 1
        mod._process = proc
        mod.started = True
        assert mod.exited_cleanly() is False

    def test_exited_cleanly_false_when_no_process(self):
        mod = Module("aw-test", Path("/usr/bin/true"), "system")
        assert mod.exited_cleanly() is False

    def test_clear_exited_process_resets_state(self):
        mod = Module("aw-notify", Path("/usr/bin/true"), "bundled")
        proc = MagicMock(spec=subprocess.Popen)
        proc.returncode = 0
        mod._process = proc
        mod.started = True

        mod.clear_exited_process()

        assert mod.started is False
        assert mod._process is None
        assert mod._last_process is proc

    def test_clear_exited_process_keeps_running_module(self):
        mod = Module("aw-test", Path("/usr/bin/true"), "system")
        proc = MagicMock(spec=subprocess.Popen)
        proc.returncode = None  # still running
        mod._process = proc
        mod.started = True

        mod.clear_exited_process()

        assert mod.started is True
        assert mod._process is proc


class TestServerDependentAutostart:
    """aw-sync starts only once the server answers, so a login race cannot crash it."""

    def _manager(self):
        mgr = manager_module.Manager(testing=True)
        sync = Module("aw-sync", Path("/usr/bin/true"), "system")
        watcher = Module("aw-watcher-afk", Path("/usr/bin/true"), "system")
        mgr.modules = [sync, watcher]
        return mgr, sync, watcher

    def test_aw_sync_waits_for_server(self):
        mgr, sync, watcher = self._manager()
        entered = threading.Event()
        release = threading.Event()

        def wait_for_server(port):
            entered.set()
            assert release.wait(timeout=5)
            return True

        with patch.object(sync, "start") as sync_start, patch.object(
            watcher, "start"
        ) as watcher_start, patch.object(
            manager_module, "wait_for_server", side_effect=wait_for_server
        ) as wait:
            t = mgr.autostart(["aw-sync", "aw-watcher-afk"], port=5600)
            assert t is not None
            try:
                assert entered.wait(timeout=5)
                watcher_start.assert_called_once_with(True, launch_guard=ANY)
                sync_start.assert_not_called()
            finally:
                release.set()
                t.join(timeout=5)
            assert not t.is_alive()
        wait.assert_called_once_with(5600)
        sync_start.assert_called_once_with(True, launch_guard=ANY)

    @pytest.mark.parametrize("manual_action", ["start", "stop", "tray", "tray_stop"])
    def test_manual_control_cancels_pending_start(self, manual_action):
        from types import SimpleNamespace
        from aw_qt.trayicon import TrayIcon

        mgr, sync, _watcher = self._manager()
        entered = threading.Event()
        release = threading.Event()

        def wait_for_server(port):
            entered.set()
            assert release.wait(timeout=5)
            return True

        def start(testing, launch_guard):
            with launch_guard() as allowed:
                if allowed:
                    sync.started = True

        def stop():
            sync.started = False

        with patch.object(sync, "start", side_effect=start) as sync_start, patch.object(
            sync, "stop", side_effect=stop
        ), patch.object(sync, "is_alive", side_effect=lambda: sync.started), patch.object(
            manager_module, "wait_for_server", side_effect=wait_for_server
        ):
            t = mgr.autostart(["aw-sync"], port=5600)
            assert t is not None
            try:
                assert entered.wait(timeout=5)
                if manual_action == "start":
                    mgr.start("aw-sync")
                elif manual_action == "stop":
                    mgr.stop("aw-sync")
                else:
                    tray = SimpleNamespace(
                        manager=mgr, testing=True, persist_toggles=False,
                        _restart_timestamps={},
                    )
                    TrayIcon._on_module_clicked(tray, sync)
                    if manual_action == "tray_stop":
                        TrayIcon._on_module_clicked(tray, sync)
            finally:
                release.set()
                t.join(timeout=5)
            assert not t.is_alive()
        assert sync_start.call_count == (0 if manual_action == "stop" else 1)
        assert sync.started == (manual_action in ("start", "tray"))

    def test_cancelled_worker_cannot_consume_replacement_request(self):
        mgr, sync, _watcher = self._manager()
        entered = {port: threading.Event() for port in (5601, 5602)}
        release = {port: threading.Event() for port in (5601, 5602)}

        def wait_for_server(port):
            entered[port].set()
            assert release[port].wait(timeout=5)
            return True

        threads = []
        with patch.object(sync, "start") as sync_start, patch.object(
            sync, "stop"
        ), patch.object(manager_module, "wait_for_server", side_effect=wait_for_server):
            try:
                threads.append(mgr.autostart(["aw-sync"], port=5601))
                assert entered[5601].wait(timeout=5)
                mgr.stop("aw-sync")
                threads.append(mgr.autostart(["aw-sync"], port=5602))
                assert entered[5602].wait(timeout=5)
                release[5601].set()
                threads[0].join(timeout=5)
                assert not threads[0].is_alive()
                sync_start.assert_not_called()
            finally:
                for event in release.values():
                    event.set()
                for thread in threads:
                    thread.join(timeout=5)
            sync_start.assert_called_once_with(True, launch_guard=ANY)

    def test_aw_sync_starts_anyway_when_server_unreachable(self):
        mgr, sync, _watcher = self._manager()
        with patch.object(sync, "start") as sync_start, patch.object(
            manager_module, "wait_for_server", return_value=False
        ):
            t = mgr.autostart(["aw-sync"], port=1)
            assert t is not None
            t.join(timeout=5)
        sync_start.assert_called_once_with(True, launch_guard=ANY)

    def test_aw_sync_not_started_after_shutdown_begins(self, settings_server):
        server, _handler = settings_server
        mgr, sync, _watcher = self._manager()
        mgr._shutting_down = True
        with patch.object(sync, "start") as sync_start:
            t = mgr.autostart(["aw-sync"], port=server.server_port)
            assert t is not None
            t.join(timeout=5)
        sync_start.assert_not_called()

    def test_without_port_starts_synchronously(self):
        mgr, sync, _watcher = self._manager()
        with patch.object(sync, "start") as sync_start:
            assert mgr.autostart(["aw-sync"]) is None
        sync_start.assert_called_once_with(True, launch_guard=ANY)


class TestRustLogLookup:
    """On Windows, Rust modules log outside aw-core's platformdirs log dir."""

    def _fake_windows(self, monkeypatch, tmp_path):
        calls = []

        def user_log_dir(appname, appauthor=None):
            calls.append((appname, appauthor))
            # platformdirs' Windows layout: an appauthor level unless appauthor=False
            parts = [appname] if appauthor is False else [appauthor or appname, appname]
            return str(tmp_path.joinpath(*parts, "Logs"))

        monkeypatch.setattr(manager_module.sys, "platform", "win32")
        monkeypatch.setattr(manager_module.platformdirs, "user_log_dir", user_log_dir)
        monkeypatch.setattr(manager_module.aw_core.dirs, "_get_appname", lambda: "activitywatch")
        monkeypatch.setattr(
            manager_module.aw_core.log, "get_latest_log_file", lambda name, testing=False: None
        )
        return calls

    def test_reads_newest_rust_log(self, monkeypatch, tmp_path):
        calls = self._fake_windows(monkeypatch, tmp_path)
        log_dir = tmp_path / "activitywatch" / "Logs" / "aw-sync"
        log_dir.mkdir(parents=True)
        (log_dir / "aw-sync_2026-10-20T08-00-00+0200.log").write_text("old")
        (log_dir / "aw-sync_2026-10-21T08-00-00+0200.log").write_text("Error during sync cycle")
        (log_dir / "aw-sync-testing_2026-10-22T08-00-00+0200.log").write_text("testing")
        module = Module("aw-sync", Path("/usr/bin/true"), "system")
        assert module.read_log(testing=False) == "Error during sync cycle"
        assert ("activitywatch", False) in calls

    def test_no_log_anywhere(self, monkeypatch, tmp_path):
        self._fake_windows(monkeypatch, tmp_path)
        module = Module("aw-sync", Path("/usr/bin/true"), "system")
        assert module.read_log(testing=False) == "No log file found"

    def test_not_used_off_windows(self, monkeypatch, tmp_path):
        self._fake_windows(monkeypatch, tmp_path)
        monkeypatch.setattr(manager_module.sys, "platform", "linux")
        log_dir = tmp_path / "activitywatch" / "Logs" / "aw-sync"
        log_dir.mkdir(parents=True)
        (log_dir / "aw-sync_2026-10-21T08-00-00+0200.log").write_text("x")
        assert manager_module._latest_rust_log_file("aw-sync", False) is None


class TestShutdownLockOrder:
    """Spawn must not hold ``_notify_lock`` while taking ``_spawn_env_lock``.

    ActivityWatch/aw-qt#144 P2 ``05f5a4518acc``: autostart holds the notify
    lock, then ``child_environment()`` / ``dashboard_auth()`` wait on the env
    lock. A SIGTERM handler on the main thread (which may already hold the env
    lock) calls ``stop_all()`` and waits for notify. Both sides block, so
    managed children are never stopped.
    """

    def test_stop_all_does_not_deadlock_behind_env_lock(self):
        from aw_qt.config import _spawn_env_lock

        mgr = manager_module.Manager(testing=True)
        module = Module("aw-watcher-afk", Path("/usr/bin/true"), "system")
        mgr.modules = [module]

        spawn_entered = threading.Event()

        def blocking_start(testing, launch_guard):
            spawn_entered.set()
            with _spawn_env_lock:
                pass
            with launch_guard() as allowed:
                if allowed:
                    module.started = True

        with patch.object(module, "start", side_effect=blocking_start):
            _spawn_env_lock.acquire()
            try:
                starter = threading.Thread(
                    target=lambda: mgr.start("aw-watcher-afk"), daemon=True
                )
                starter.start()
                assert spawn_entered.wait(2), "start never reached spawn"
                finished = threading.Event()

                def shutdown():
                    mgr.stop_all()
                    finished.set()

                threading.Thread(target=shutdown, daemon=True).start()
                assert finished.wait(2), (
                    "stop_all deadlocked: spawn held _notify_lock while "
                    "waiting for _spawn_env_lock"
                )
            finally:
                _spawn_env_lock.release()
            starter.join(2)
            assert not starter.is_alive()


def test_bundled_modules_are_found_in_a_folder_with_brackets(tmp_path):
    # Read as a pattern, "[tools]" matches one letter and never the folder itself.
    folder = tmp_path / "[tools]" / "activitywatch"
    suffix = ".exe" if sys.platform == "win32" else ""
    for name in ("aw-server", "aw-watcher-afk"):
        (folder / name).mkdir(parents=True)
        program = folder / name / (name + suffix)
        program.touch()
        program.chmod(0o755)

    found = manager_module._discover_modules_in_directory(str(folder))
    assert {m.name for m in found} == {"aw-server", "aw-watcher-afk"}
