"""Unit tests for OS-level autostart (login item) management.

The OS layer is mocked throughout, so these tests never touch the real home
directory or registry and run on any platform.
"""

import contextlib
import plistlib
import subprocess
import sys
import types
from pathlib import Path
from unittest.mock import patch

import pytest

from aw_qt import autostart


REAL_SUBPROCESS_RUN = subprocess.run

# A Windows temp path (C:\...) splits at the drive colon. The Linux backend
# never runs on Windows.
needs_posix_xdg_dirs = pytest.mark.skipif(
    sys.platform == "win32",
    reason="$XDG_CONFIG_DIRS is colon-separated and cannot hold a Windows path",
)


@pytest.fixture
def fake_home(tmp_path, monkeypatch):
    """Point the autostart module at a throwaway home directory."""
    home = tmp_path / "home"
    home.mkdir()
    # Isolate XDG dirs so no real system entries leak into tests.
    empty_xdg = tmp_path / "empty_xdg"
    empty_xdg.mkdir()
    monkeypatch.setenv("XDG_CONFIG_DIRS", str(empty_xdg))
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    monkeypatch.delenv("AW_PROFILE", raising=False)
    monkeypatch.delenv("APPIMAGE", raising=False)
    # Never ask the host's systemd: a dev box with aw-qt.service enabled would
    # otherwise make the Linux backend tests see "enabled". Tests that exercise
    # the systemd probe patch subprocess.run themselves.
    not_enabled = subprocess.CompletedProcess([], 1, stdout="disabled\n", stderr="")
    monkeypatch.setattr(autostart.subprocess, "run", lambda *a, **k: not_enabled)
    with patch.object(autostart, "_home", return_value=home):
        yield home


class TestPlatformSelection:
    """Tests for mapping sys.platform onto a backend."""

    @pytest.mark.parametrize(
        "platform_name,expected",
        [
            ("linux", "linux"),
            ("linux2", "linux"),
            ("freebsd13", "linux"),
            ("darwin", "darwin"),
            ("win32", "windows"),
        ],
    )
    def test_supported_platforms(self, platform_name, expected):
        assert autostart._platform_key(platform_name) == expected
        assert autostart.is_supported(platform_name)

    @pytest.mark.parametrize("platform_name", ["aix", "emscripten", "cygwin", ""])
    def test_unsupported_platforms(self, platform_name):
        assert autostart._platform_key(platform_name) is None
        assert not autostart.is_supported(platform_name)

    def test_backend_functions_match_platform(self):
        assert autostart._get_backend("linux").enable is autostart._linux_enable
        assert autostart._get_backend("darwin").enable is autostart._macos_enable
        assert autostart._get_backend("win32").enable is autostart._windows_enable

    def test_default_platform_is_current(self):
        import sys

        assert autostart._platform_key() == autostart._platform_key(sys.platform)

    def test_enable_raises_on_unsupported_platform(self):
        with patch.object(autostart, "_get_backend", return_value=None):
            with pytest.raises(autostart.AutostartError):
                autostart.enable()
            with pytest.raises(autostart.AutostartError):
                autostart.disable()
            # is_enabled must never raise
            assert autostart.is_enabled() is False


class TestPublicApiErrorHandling:
    def test_is_enabled_never_raises(self):
        backend = autostart._Backend(
            is_enabled=lambda: (_ for _ in ()).throw(OSError("boom")),
            enable=lambda: None,
            disable=lambda: None,
            release_tauri=lambda: False,
        )
        with patch.object(autostart, "_get_backend", return_value=backend):
            assert autostart.is_enabled() is False

    def test_backend_errors_become_autostart_errors(self):
        def _boom():
            raise OSError("read-only file system")

        backend = autostart._Backend(
            is_enabled=lambda: False,
            enable=_boom,
            disable=_boom,
            release_tauri=lambda: False,
        )
        with patch.object(autostart, "_get_backend", return_value=backend):
            with pytest.raises(autostart.AutostartError, match="read-only"):
                autostart.enable()
            with pytest.raises(autostart.AutostartError, match="read-only"):
                autostart.disable()


class TestLinuxBackend:
    def test_uses_xdg_config_home(self, fake_home, monkeypatch, tmp_path):
        monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
        assert autostart._linux_desktop_path() == (
            tmp_path / "xdg" / "autostart" / "aw-qt.desktop"
        )

    def test_falls_back_to_dot_config(self, fake_home):
        assert autostart._linux_desktop_path() == (
            fake_home / ".config" / "autostart" / "aw-qt.desktop"
        )

    def test_enable_creates_desktop_file(self, fake_home):
        assert not autostart._linux_is_enabled()

        autostart._linux_enable()

        path = autostart._linux_desktop_path()
        assert path.is_file()
        contents = path.read_text()
        assert "[Desktop Entry]" in contents
        assert "Type=Application" in contents
        assert any(line.startswith("Exec=") for line in contents.splitlines())
        assert autostart._linux_is_enabled()

    def test_enable_is_idempotent(self, fake_home):
        autostart._linux_enable()
        first = autostart._linux_desktop_path().read_text()
        autostart._linux_enable()
        assert autostart._linux_desktop_path().read_text() == first
        assert autostart._linux_is_enabled()

    def test_disable_removes_desktop_file(self, fake_home):
        autostart._linux_enable()
        autostart._linux_disable()
        assert not autostart._linux_desktop_path().exists()
        assert not autostart._linux_is_enabled()

    def test_disable_is_idempotent(self, fake_home):
        # Disabling when nothing is enabled must not raise
        autostart._linux_disable()
        autostart._linux_disable()
        assert not autostart._linux_is_enabled()

    def test_enable_reenables_hidden_entry(self, fake_home):
        """A desktop environment may disable the entry with Hidden=true."""
        path = autostart._linux_desktop_path()
        path.parent.mkdir(parents=True)
        path.write_text("[Desktop Entry]\nType=Application\nExec=aw-qt\nHidden=true\n")
        assert not autostart._linux_is_enabled()

        autostart._linux_enable()

        assert autostart._linux_is_enabled()
        assert "Hidden=false" in path.read_text()

    def test_gnome_autostart_disabled_reads_as_disabled(self, fake_home):
        path = autostart._linux_desktop_path()
        path.parent.mkdir(parents=True)
        path.write_text(
            "[Desktop Entry]\nType=Application\nExec=aw-qt\n"
            "X-GNOME-Autostart-enabled=false\n"
        )
        assert not autostart._linux_is_enabled()

    def test_reuses_packaged_desktop_file(self, fake_home, tmp_path):
        packaged = tmp_path / "aw-qt.desktop"
        packaged.write_text(
            "[Desktop Entry]\nName=ActivityWatch\nExec=aw-qt\nIcon=activitywatch\n"
        )
        with patch.object(autostart, "_bundled_desktop_file", return_value=packaged):
            with patch.object(
                autostart, "_command", return_value=["/opt/aw/aw-qt", "--flag"]
            ):
                autostart._linux_enable()

        contents = autostart._linux_desktop_path().read_text()
        assert "Icon=activitywatch" in contents
        assert "Exec=/opt/aw/aw-qt --flag" in contents

    def test_simple_arguments_are_not_quoted(self):
        with patch.object(autostart, "_command", return_value=["/opt/aw/aw-qt", "-v"]):
            assert autostart._desktop_exec_value() == "/opt/aw/aw-qt -v"

    def test_exec_value_uses_desktop_entry_quoting(self):
        """Desktop Entry Exec quoting is not POSIX shell quoting."""
        with patch.object(
            autostart, "_command", return_value=["/path with space/aw-qt"]
        ):
            # Double quotes, not the single quotes shlex.quote() would produce
            assert autostart._desktop_exec_value() == '"/path with space/aw-qt"'

    @pytest.mark.parametrize(
        "command",
        [
            ["/opt/aw/aw-qt"],
            ["/opt/aw/aw-qt", "--testing"],
            ["/home/me/My Apps/aw-qt"],
            ["/opt/a$b/aw-qt", "--flag=a b"],
            ["/opt/back\\slash/aw-qt"],
            ["/opt/aw/aw-qt", 'quote"d'],
            ["/opt/100%/aw-qt"],
            ["/usr/bin/python3", "-m", "aw_qt"],
        ],
    )
    def test_exec_value_round_trips_through_a_parser(self, command):
        """The written Exec value must parse back to the exact command."""
        with patch.object(autostart, "_command", return_value=command):
            value = autostart._desktop_exec_value()
        assert parse_desktop_exec(value) == command

    # ------------------------------------------------------------------
    # System-wide XDG entry detection (item 1 of aw-qt#136)
    # ------------------------------------------------------------------

    @needs_posix_xdg_dirs
    def test_system_wide_entry_is_detected_when_no_user_entry(
        self, fake_home, tmp_path, monkeypatch
    ):
        """_linux_is_enabled() returns True when a system-wide .desktop exists."""
        sys_dir = tmp_path / "xdg_system" / "autostart"
        sys_dir.mkdir(parents=True)
        (sys_dir / "aw-qt.desktop").write_text(
            "[Desktop Entry]\nType=Application\nExec=aw-qt\nHidden=false\n"
        )
        monkeypatch.setenv("XDG_CONFIG_DIRS", str(tmp_path / "xdg_system"))
        assert autostart._linux_is_enabled()

    @needs_posix_xdg_dirs
    def test_system_wide_disabled_entry_is_not_enabled(
        self, fake_home, tmp_path, monkeypatch
    ):
        """A system-wide Hidden=true entry reads as disabled."""
        sys_dir = tmp_path / "xdg_system" / "autostart"
        sys_dir.mkdir(parents=True)
        (sys_dir / "aw-qt.desktop").write_text(
            "[Desktop Entry]\nType=Application\nExec=aw-qt\nHidden=true\n"
        )
        monkeypatch.setenv("XDG_CONFIG_DIRS", str(tmp_path / "xdg_system"))
        assert not autostart._linux_is_enabled()

    @needs_posix_xdg_dirs
    def test_user_hidden_overrides_system_wide_entry(
        self, fake_home, tmp_path, monkeypatch
    ):
        """A user-level Hidden=true suppresses an enabled system-wide entry."""
        sys_dir = tmp_path / "xdg_system" / "autostart"
        sys_dir.mkdir(parents=True)
        (sys_dir / "aw-qt.desktop").write_text(
            "[Desktop Entry]\nType=Application\nExec=aw-qt\nHidden=false\n"
        )
        monkeypatch.setenv("XDG_CONFIG_DIRS", str(tmp_path / "xdg_system"))
        # Write a user-level override
        user_path = autostart._linux_desktop_path()
        user_path.parent.mkdir(parents=True, exist_ok=True)
        user_path.write_text("[Desktop Entry]\nHidden=true\n")
        assert not autostart._linux_is_enabled()

    @needs_posix_xdg_dirs
    def test_disable_writes_hidden_override_when_system_entry_exists(
        self, fake_home, tmp_path, monkeypatch
    ):
        """disable() writes Hidden=true when a system-wide entry owns autostart."""
        sys_dir = tmp_path / "xdg_system" / "autostart"
        sys_dir.mkdir(parents=True)
        (sys_dir / "aw-qt.desktop").write_text(
            "[Desktop Entry]\nType=Application\nExec=aw-qt\nHidden=false\n"
        )
        monkeypatch.setenv("XDG_CONFIG_DIRS", str(tmp_path / "xdg_system"))
        assert autostart._linux_is_enabled()

        autostart._linux_disable()

        user_path = autostart._linux_desktop_path()
        assert user_path.is_file(), "user override must be written"
        assert "Hidden=true" in user_path.read_text()
        assert not autostart._linux_is_enabled()

    @needs_posix_xdg_dirs
    def test_enable_removes_hidden_override_when_system_entry_exists(
        self, fake_home, tmp_path, monkeypatch
    ):
        """enable() removes a Hidden=true override when a system entry is present."""
        sys_dir = tmp_path / "xdg_system" / "autostart"
        sys_dir.mkdir(parents=True)
        (sys_dir / "aw-qt.desktop").write_text(
            "[Desktop Entry]\nType=Application\nExec=aw-qt\nHidden=false\n"
        )
        monkeypatch.setenv("XDG_CONFIG_DIRS", str(tmp_path / "xdg_system"))
        # Simulate a prior disable
        autostart._linux_disable()
        assert not autostart._linux_is_enabled()

        autostart._linux_enable()

        assert not autostart._linux_desktop_path().exists(), "override must be removed"
        assert autostart._linux_is_enabled()

    @needs_posix_xdg_dirs
    def test_enable_writes_user_entry_when_system_entry_is_disabled(
        self, fake_home, tmp_path, monkeypatch
    ):
        """enable() writes an enabled user entry when the system entry has Hidden=true."""
        sys_dir = tmp_path / "xdg_system" / "autostart"
        sys_dir.mkdir(parents=True)
        (sys_dir / "aw-qt.desktop").write_text(
            "[Desktop Entry]\nType=Application\nExec=aw-qt\nHidden=true\n"
        )
        monkeypatch.setenv("XDG_CONFIG_DIRS", str(tmp_path / "xdg_system"))
        assert not autostart._linux_is_enabled()

        autostart._linux_enable()

        user_path = autostart._linux_desktop_path()
        assert user_path.is_file(), "user override must be written"
        assert autostart._linux_is_enabled()

    # ------------------------------------------------------------------
    # AppImage Exec fix (item 2 of aw-qt#136)
    # ------------------------------------------------------------------

    def test_command_uses_appimage_env_when_set(self, monkeypatch):
        """When $APPIMAGE is set and sys.frozen is True, use $APPIMAGE as the exe."""
        monkeypatch.setenv("APPIMAGE", "/home/user/ActivityWatch.AppImage")
        monkeypatch.setenv("AW_PROFILE", "default")
        with patch.object(sys, "frozen", True, create=True):
            cmd = autostart._command()
        assert cmd[0] == "/home/user/ActivityWatch.AppImage"

    def test_command_falls_back_to_sys_executable_when_no_appimage(self, monkeypatch):
        """When frozen but $APPIMAGE is absent, fall back to sys.executable."""
        import sys as _sys

        monkeypatch.delenv("APPIMAGE", raising=False)
        monkeypatch.setenv("AW_PROFILE", "default")
        with patch.object(_sys, "frozen", True, create=True):
            cmd = autostart._command()
        assert cmd[0] == _sys.executable

    # ------------------------------------------------------------------
    # systemd user unit detection (Erik's design note, aw-qt#136)
    # ------------------------------------------------------------------

    def _mock_run(self, stdout: str):
        return type("_R", (), {"stdout": stdout})()

    def test_systemd_unit_enabled_detected(self, fake_home):
        """_linux_systemd_unit_is_enabled() returns True for 'enabled'."""
        with patch.object(autostart.subprocess, "run", return_value=self._mock_run("enabled\n")):
            assert autostart._linux_systemd_unit_is_enabled()

    def test_systemd_unit_enabled_runtime_detected(self, fake_home):
        """enabled-runtime is treated the same as enabled."""
        with patch.object(autostart.subprocess, "run", return_value=self._mock_run("enabled-runtime\n")):
            assert autostart._linux_systemd_unit_is_enabled()

    def test_systemd_unit_disabled_returns_false(self, fake_home):
        """_linux_systemd_unit_is_enabled() returns False for 'disabled'."""
        with patch.object(autostart.subprocess, "run", return_value=self._mock_run("disabled\n")):
            assert not autostart._linux_systemd_unit_is_enabled()

    def test_systemd_not_available_returns_false(self, fake_home):
        """When systemctl is absent, the check returns False without raising."""
        with patch.object(autostart.subprocess, "run", side_effect=FileNotFoundError()):
            assert not autostart._linux_systemd_unit_is_enabled()

    def test_is_enabled_falls_through_to_systemd(self, fake_home, monkeypatch, tmp_path):
        """_linux_is_enabled() returns True when only systemd has the unit enabled."""
        # Empty XDG dirs so no desktop files are found
        monkeypatch.setenv("XDG_CONFIG_DIRS", str(tmp_path))
        with patch.object(autostart.subprocess, "run", return_value=self._mock_run("enabled\n")):
            assert autostart._linux_is_enabled()

    def test_systemd_not_checked_when_xdg_file_found(self, fake_home, monkeypatch, tmp_path):
        """_linux_is_enabled() short-circuits on XDG; systemctl is never called."""
        autostart._linux_enable()
        assert autostart._linux_desktop_path().is_file()
        monkeypatch.setenv("XDG_CONFIG_DIRS", str(tmp_path))
        with patch.object(autostart.subprocess, "run", side_effect=AssertionError("systemctl should not be called")):
            assert autostart._linux_is_enabled()


def parse_desktop_exec(value):
    """Reference implementation of Desktop Entry Exec parsing.

    Applies the string-value unescaping and then the Exec quoting rules from
    https://specifications.freedesktop.org/desktop-entry-spec/latest/exec-variables.html
    """
    # Desktop entry string values: "\\" denotes a literal backslash
    unescaped = ""
    i = 0
    while i < len(value):
        if value[i] == "\\" and i + 1 < len(value) and value[i + 1] == "\\":
            unescaped += "\\"
            i += 2
        else:
            unescaped += value[i]
            i += 1

    args = []
    current = ""
    in_quotes = False
    started = False
    i = 0
    while i < len(unescaped):
        char = unescaped[i]
        if in_quotes:
            if char == "\\" and i + 1 < len(unescaped) and unescaped[i + 1] in '"`$\\':
                current += unescaped[i + 1]
                i += 2
                continue
            if char == '"':
                in_quotes = False
            else:
                current += char
        elif char == '"':
            in_quotes = True
            started = True
        elif char == " ":
            if started:
                args.append(current)
            current = ""
            started = False
        else:
            current += char
            started = True
        i += 1
    if started:
        args.append(current)

    # A literal percent sign is written as "%%"
    return [arg.replace("%%", "%") for arg in args]


class TestMacosBackend:
    def test_plist_path(self, fake_home):
        assert autostart._macos_plist_path() == (
            fake_home / "Library" / "LaunchAgents" / "net.activitywatch.aw-qt.plist"
        )

    def test_enable_writes_launch_agent(self, fake_home):
        assert not autostart._macos_is_enabled()

        with patch.object(autostart, "_command", return_value=["/opt/aw/aw-qt"]):
            autostart._macos_enable()

        path = autostart._macos_plist_path()
        assert path.is_file()
        with path.open("rb") as f:
            plist = plistlib.load(f)
        assert plist["Label"] == "net.activitywatch.aw-qt"
        assert plist["RunAtLoad"] is True
        assert plist["ProgramArguments"] == ["/opt/aw/aw-qt"]
        assert autostart._macos_is_enabled()

    def test_enable_is_idempotent(self, fake_home):
        with patch.object(autostart, "_command", return_value=["/opt/aw/aw-qt"]):
            autostart._macos_enable()
            first = autostart._macos_plist_path().read_bytes()
            autostart._macos_enable()
        assert autostart._macos_plist_path().read_bytes() == first
        assert autostart._macos_is_enabled()

    def test_disable_removes_launch_agent(self, fake_home):
        autostart._macos_enable()
        autostart._macos_disable()
        assert not autostart._macos_plist_path().exists()
        assert not autostart._macos_is_enabled()

    def test_disable_is_idempotent(self, fake_home):
        autostart._macos_disable()
        autostart._macos_disable()
        assert not autostart._macos_is_enabled()

    def test_no_launchctl_invocation(self, fake_home):
        """Loading/unloading would duplicate or kill the running instance."""
        with (
            patch("subprocess.run") as run,
            patch("subprocess.call") as call,
            patch("subprocess.Popen") as popen,
        ):
            autostart._macos_enable()
            autostart._macos_disable()
        run.assert_not_called()
        call.assert_not_called()
        popen.assert_not_called()


class TestWindowsBackend:
    """The registry/filesystem leaves are mocked; this tests the precedence logic."""

    @pytest.fixture(autouse=True)
    def for_all_users(self):
        with patch.object(
            autostart, "_windows_starts_for_all_users", return_value=False
        ) as starts:
            yield starts

    def test_enabled_via_run_key(self):
        with patch.object(autostart, "_windows_startup_shortcut", return_value=None):
            with patch.object(
                autostart, "_windows_run_value", return_value='"C:\\aw\\aw-qt.exe"'
            ):
                assert autostart._windows_is_enabled()

    def test_enabled_via_installer_shortcut(self):
        """Users who ticked the installer checkbox must read as enabled."""
        shortcut = Path("C:/Startup/ActivityWatch.lnk")
        with patch.object(
            autostart, "_windows_startup_shortcut", return_value=shortcut
        ):
            with patch.object(
                autostart, "_windows_run_value", return_value=None
            ) as run_value:
                assert autostart._windows_is_enabled()
            run_value.assert_not_called()

    def test_disabled_when_neither_present(self):
        with patch.object(autostart, "_windows_startup_shortcut", return_value=None):
            with patch.object(autostart, "_windows_run_value", return_value=None):
                assert not autostart._windows_is_enabled()

    def test_enable_writes_run_key(self):
        with patch.object(autostart, "_windows_startup_shortcut", return_value=None):
            with patch.object(
                autostart, "_command", return_value=["C:\\aw\\aw-qt.exe"]
            ):
                with patch.object(autostart, "_windows_set_run_value") as set_value:
                    autostart._windows_enable()
        set_value.assert_called_once()
        assert "aw-qt.exe" in set_value.call_args[0][0]

    def test_enable_skips_run_key_when_shortcut_exists(self):
        """Writing both would start aw-qt twice at login."""
        shortcut = Path("C:/Startup/ActivityWatch.lnk")
        with patch.object(
            autostart, "_windows_startup_shortcut", return_value=shortcut
        ):
            with patch.object(autostart, "_windows_set_run_value") as set_value:
                autostart._windows_enable()
        set_value.assert_not_called()

    def test_disable_removes_both_locations(self):
        with patch.object(autostart, "_windows_delete_run_value") as del_value:
            with patch.object(
                autostart, "_windows_delete_startup_shortcut"
            ) as del_shortcut:
                autostart._windows_disable()
        del_value.assert_called_once()
        del_shortcut.assert_called_once()

    def test_disable_is_idempotent(self):
        """Neither location present: no errors, nothing to remove."""
        with patch.object(autostart, "_windows_startup_shortcut", return_value=None):
            with patch.object(autostart, "_windows_run_value", return_value=None):
                # The winreg-backed helpers are no-ops off Windows
                autostart._windows_disable()
                autostart._windows_disable()
                assert not autostart._windows_is_enabled()

    def test_installed_for_all_users(self, for_all_users, monkeypatch):
        """Installed as SYSTEM: on, not started twice, and not ours to turn off."""
        for_all_users.return_value = True
        monkeypatch.delenv("AW_PROFILE", raising=False)
        with (
            patch.object(autostart, "_windows_startup_shortcut", return_value=None),
            patch.object(autostart, "_windows_run_value", return_value=None),
            patch.object(autostart, "_windows_set_run_value") as set_value,
            patch.object(autostart, "_windows_delete_run_value") as del_value,
        ):
            assert autostart._windows_is_enabled()
            autostart._windows_enable()
            set_value.assert_not_called()
            with pytest.raises(autostart.AutostartError, match="administrator"):
                autostart._windows_disable()
            # An entry of their own is gone all the same
            del_value.assert_called_once()

            # The shortcut starts the default profile only
            monkeypatch.setenv("AW_PROFILE", "research")
            assert not autostart._windows_is_enabled()
            autostart._windows_enable()
            set_value.assert_called_once()
            autostart._windows_disable()


class TestWindowsStartsForAllUsers:
    """The reader itself, with a registry made of a dict."""

    SWITCH = (
        rf"{autostart.WINDOWS_EXPLORER_KEY}\StartupApproved\StartupFolder",
        "ActivityWatch.lnk",
    )

    @pytest.fixture
    def registry(self, tmp_path, monkeypatch):
        values = {
            (rf"{autostart.WINDOWS_EXPLORER_KEY}\Shell Folders", "Common Startup"): str(
                tmp_path
            )
        }

        @contextlib.contextmanager
        def open_key(root, path):
            assert root == "HKLM"
            if not any(key == path for key, _name in values):
                raise FileNotFoundError(path)
            yield path

        def query(key, name):
            if (key, name) not in values:
                raise FileNotFoundError(name)
            return values[key, name], 1

        winreg = types.SimpleNamespace(
            HKEY_LOCAL_MACHINE="HKLM", OpenKey=open_key, QueryValueEx=query
        )
        monkeypatch.setitem(sys.modules, "winreg", winreg)
        monkeypatch.setattr(autostart.sys, "platform", "win32")
        return values

    def test_no_shortcut(self, registry):
        assert not autostart._windows_starts_for_all_users()

    def test_no_startup_folder_in_the_registry(self, registry):
        registry.clear()
        assert not autostart._windows_starts_for_all_users()

    @pytest.mark.parametrize(
        "switch, starts",
        [
            (None, True),  # never switched
            (b"\x02" + bytes(11), True),
            (b"\x06" + bytes(11), True),
            (b"\x03" + bytes(11), False),  # switched off by an administrator
        ],
    )
    def test_shortcut_and_switch(self, registry, tmp_path, switch, starts):
        (tmp_path / "ActivityWatch.lnk").touch()
        if switch is not None:
            registry[self.SWITCH] = switch
        assert autostart._windows_starts_for_all_users() is starts


class TestProfileAwareEntries:
    def test_named_profile_uses_separate_linux_entry(self, fake_home, monkeypatch):
        monkeypatch.setenv("AW_PROFILE", "research")
        assert autostart._linux_desktop_path().name == "aw-qt-research.desktop"
        with patch.object(
            autostart, "_command", return_value=["aw-qt", "--profile", "research"]
        ):
            autostart._linux_enable()
        assert (
            "Exec=aw-qt --profile research"
            in autostart._linux_desktop_path().read_text()
        )

    def test_named_profile_uses_separate_macos_entry(self, fake_home, monkeypatch):
        monkeypatch.setenv("AW_PROFILE", "research")
        assert autostart._macos_plist_path().name == (
            "net.activitywatch.aw-qt-research.plist"
        )
        assert plistlib.loads(autostart._macos_plist_contents())["Label"] == (
            "net.activitywatch.aw-qt-research"
        )

    def test_named_profile_uses_separate_windows_entry(self, monkeypatch):
        monkeypatch.setenv("AW_PROFILE", "research")
        assert autostart._windows_run_value_name() == "ActivityWatch (research)"

    def test_named_profile_does_not_claim_installer_shortcut(self, monkeypatch):
        monkeypatch.setenv("AW_PROFILE", "research")
        shortcut = Path("C:/Startup/ActivityWatch.lnk")
        with patch.object(
            autostart, "_windows_startup_shortcut", return_value=shortcut
        ):
            with patch.object(autostart, "_windows_run_value", return_value=None):
                assert not autostart._windows_is_enabled()
            with patch.object(autostart, "_windows_set_run_value") as set_value:
                autostart._windows_enable()
            set_value.assert_called_once()
            with (
                patch.object(autostart, "_windows_delete_run_value"),
                patch.object(
                    autostart, "_windows_delete_startup_shortcut"
                ) as delete_shortcut,
            ):
                autostart._windows_disable()
            delete_shortcut.assert_not_called()


class TestTakeOverFromTauri:
    """Only one of the two apps may start at login (ActivityWatch/aw-tauri#388)."""

    # What aw-tauri v0.14.6 writes using the auto-launch 0.5.0 crate.
    ENTRY = (
        "[Desktop Entry]\nType=Application\nVersion=1.0\nName=aw-tauri\n"
        "Exec=/opt/aw-tauri \nStartupNotify=false\nTerminal=false"
    )

    @staticmethod
    def _entry(home, name="aw-tauri", contents=ENTRY):
        path = home / ".config" / "autostart" / f"{name}.desktop"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(contents)
        return path

    @pytest.fixture(autouse=True)
    def on_linux(self, monkeypatch):
        monkeypatch.setattr(sys, "platform", "linux")

    def test_removes_only_this_profiles_entry(self, fake_home, monkeypatch):
        default = self._entry(fake_home)
        research = self._entry(fake_home, "aw-tauri-research")
        assert autostart.take_over_from_tauri()
        assert not default.exists()
        assert research.exists()
        assert not autostart.take_over_from_tauri()

        self._entry(fake_home)
        monkeypatch.setenv("AW_PROFILE", "research")
        assert autostart.take_over_from_tauri()
        assert not research.exists()
        assert default.exists()

    def test_ignores_xdg_config_home_like_aw_tauri(
        self, fake_home, monkeypatch, tmp_path
    ):
        monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
        entry = self._entry(fake_home)
        assert autostart.take_over_from_tauri()
        assert not entry.exists()

    @pytest.mark.parametrize(
        "line", ["Hidden=true", "X-GNOME-Autostart-enabled=false"]
    )
    def test_leaves_an_entry_that_is_switched_off(self, fake_home, line):
        entry = self._entry(fake_home, contents=f"{self.ENTRY}\n{line}\n")
        assert not autostart.take_over_from_tauri()
        assert entry.exists()

    def test_failure_does_not_raise(self, fake_home):
        entry = self._entry(fake_home)
        with patch.object(autostart, "_remove_file", side_effect=OSError("denied")):
            assert not autostart.take_over_from_tauri()
        assert entry.exists()

    def test_first_run_takes_over(self, fake_home, tmp_path):
        entry = self._entry(fake_home)
        with patch("aw_core.dirs.get_data_dir", return_value=str(tmp_path)):
            autostart.ensure_enabled_on_first_run()
        assert not entry.exists()
        assert autostart._linux_desktop_path().is_file()

    def test_macos_removes_only_named_profiles(self, fake_home, monkeypatch):
        agents = fake_home / "Library" / "LaunchAgents"
        agents.mkdir(parents=True)
        entry = agents / "aw-tauri-research.plist"
        entry.write_text("<plist/>")
        assert not autostart._macos_release_tauri()
        monkeypatch.setenv("AW_PROFILE", "research")
        assert autostart._macos_release_tauri()
        assert not entry.exists()

    def test_macos_leaves_an_entry_that_is_switched_off(self, fake_home, monkeypatch):
        import plistlib

        monkeypatch.setenv("AW_PROFILE", "research")
        entry = fake_home / "Library" / "LaunchAgents" / "aw-tauri-research.plist"
        entry.parent.mkdir(parents=True)
        entry.write_bytes(plistlib.dumps({"RunAtLoad": True, "Disabled": True}))
        assert not autostart._macos_release_tauri()
        entry.write_bytes(plistlib.dumps({"RunAtLoad": True, "Disabled": False}))
        assert autostart._macos_release_tauri()


class TestTakeOverFromTauriOnWindows:
    """The Windows logic, with the registry and Task Manager's switches faked."""

    @pytest.fixture(autouse=True)
    def windows(self, monkeypatch, tmp_path):
        self.run = {"aw-tauri": "aw-tauri.exe"}
        self.off = set()
        self.startup = tmp_path
        monkeypatch.delenv("AW_PROFILE", raising=False)
        monkeypatch.setattr(sys, "platform", "win32")
        monkeypatch.setattr(autostart, "_command", lambda: ["aw-qt.exe"])
        monkeypatch.setattr(autostart, "_windows_startup_dir", lambda: tmp_path)
        monkeypatch.setattr(
            autostart,
            "_windows_run_value",
            lambda name=None: self.run.get(name or autostart._windows_run_value_name()),
        )
        monkeypatch.setattr(
            autostart,
            "_windows_set_run_value",
            lambda command: self.run.update(
                {autostart._windows_run_value_name(): command}
            ),
        )
        monkeypatch.setattr(
            autostart, "_windows_delete_run_value", lambda name: self.run.pop(name)
        )
        monkeypatch.setattr(
            autostart,
            "_windows_switched_off",
            lambda kind, name: (kind, name) in self.off,
        )
        self.for_all_users = False
        monkeypatch.setattr(
            autostart, "_windows_starts_for_all_users", lambda: self.for_all_users
        )

    def _first_run(self):
        with patch("aw_core.dirs.get_data_dir", return_value=str(self.startup)):
            autostart.ensure_enabled_on_first_run()

    def test_first_run_takes_over(self):
        self._first_run()
        assert set(self.run) == {"ActivityWatch"}

    def test_takes_over_when_installed_for_all_users(self):
        self.for_all_users = True
        self._first_run()
        assert self.run == {}

    def test_named_profile_ignores_the_shortcut_for_all_users(self, monkeypatch):
        self.for_all_users = True
        monkeypatch.setenv("AW_PROFILE", "work")
        self.run = {"aw-tauri-work": "aw-tauri.exe"}
        assert not autostart.take_over_from_tauri()
        assert "aw-tauri-work" in self.run

    def test_keeps_tauri_when_our_shortcut_is_switched_off(self):
        (self.startup / "ActivityWatch.lnk").write_text("lnk")
        self.off.add(("StartupFolder", "ActivityWatch.lnk"))
        self._first_run()
        assert "aw-tauri" in self.run

        self.off.clear()
        assert autostart.take_over_from_tauri()
        assert "aw-tauri" not in self.run

    def test_locked_shortcut_leaves_tauri_entries_as_they_were(self, monkeypatch):
        self.run["ActivityWatch"] = "aw-qt.exe"
        (self.startup / autostart.TAURI_STARTUP_SHORTCUT_NAME).write_text("lnk")

        def locked(name=autostart.WINDOWS_STARTUP_SHORTCUT_NAME):
            raise autostart.AutostartError(f"Could not remove {name}: locked")

        monkeypatch.setattr(autostart, "_windows_delete_startup_shortcut", locked)
        assert not autostart.take_over_from_tauri()
        assert "aw-tauri" in self.run

    def test_keeps_tauri_when_our_run_value_is_switched_off(self):
        self.off.add(("Run", "ActivityWatch"))
        self._first_run()
        assert "ActivityWatch" in self.run
        assert "aw-tauri" in self.run


@pytest.mark.skipif(sys.platform != "win32", reason="needs the Windows registry")
class TestWindowsRegistry:
    """The registry helpers, on values that only this test uses."""

    NAME = "aw-qt-test-tauri"

    @pytest.fixture
    def set_value(self):
        import winreg

        written = []

        def key(path):
            return winreg.CreateKeyEx(
                winreg.HKEY_CURRENT_USER, path, 0, winreg.KEY_ALL_ACCESS
            )

        def set_value(path, name, kind, value):
            written.append((path, name))
            with key(path) as k:
                winreg.SetValueEx(k, name, 0, kind, value)

        yield set_value
        for path, name in written:
            with key(path) as k:
                try:
                    winreg.DeleteValue(k, name)
                except FileNotFoundError:
                    pass  # deleted by the takeover, as it should be

    def test_take_over(self, monkeypatch, tmp_path, set_value):
        import winreg

        name, lnk = self.NAME, f"{self.NAME}.lnk"
        monkeypatch.delenv("AW_PROFILE", raising=False)
        monkeypatch.setattr(autostart, "TAURI_APP_NAME", name)
        monkeypatch.setattr(autostart, "TAURI_STARTUP_SHORTCUT_NAME", lnk)
        monkeypatch.setattr(autostart, "WINDOWS_STARTUP_SHORTCUT_NAME", "ours.lnk")
        monkeypatch.setattr(autostart, "_windows_startup_dir", lambda: tmp_path)
        (tmp_path / lnk).write_text("lnk")
        (tmp_path / "ours.lnk").write_text("lnk")
        set_value(autostart.WINDOWS_RUN_KEY, name, winreg.REG_SZ, "aw-tauri.exe")

        def switch(first_byte):
            approved = autostart.WINDOWS_STARTUP_APPROVED_KEY
            for kind, value in (("Run", name), ("StartupFolder", lnk)):
                data = bytes([first_byte]) + bytes(11)
                set_value(f"{approved}\\{kind}", value, winreg.REG_BINARY, data)

        # Otherwise nothing is taken over, whatever aw-tauri's switches say
        assert autostart._windows_starts_at_login()

        switch(3)
        assert not autostart.take_over_from_tauri()
        assert (tmp_path / lnk).exists()
        assert autostart._windows_run_value(name) is not None

        switch(2)
        assert autostart.take_over_from_tauri()
        assert not (tmp_path / lnk).exists()
        assert autostart._windows_run_value(name) is None
        assert (tmp_path / "ours.lnk").exists()


class TestCommand:
    def test_frozen_bundle_uses_executable(self, monkeypatch):
        monkeypatch.delenv("APPIMAGE", raising=False)
        with patch.object(autostart.sys, "frozen", True, create=True):
            with patch.object(autostart.sys, "executable", "/Applications/aw-qt"):
                assert autostart._command() == ["/Applications/aw-qt"]

    def test_prefers_aw_qt_on_path(self):
        with patch("shutil.which", return_value="/usr/local/bin/aw-qt"):
            assert autostart._command() == ["/usr/local/bin/aw-qt"]

    def test_falls_back_to_module_invocation(self):
        with patch("shutil.which", return_value=None):
            assert autostart._command() == [autostart.sys.executable, "-m", "aw_qt"]

    def test_named_profile_is_included(self, monkeypatch):
        monkeypatch.setenv("AW_PROFILE", "research")
        with patch("shutil.which", return_value="/usr/local/bin/aw-qt"):
            assert autostart._command() == [
                "/usr/local/bin/aw-qt",
                "--profile",
                "research",
            ]


class TestFirstRunEnable:
    """Tests for ensure_enabled_on_first_run (Research Edition default-on)."""

    @pytest.fixture
    def data_dir(self, tmp_path):
        # The takeover would delete a real aw-tauri entry of whoever runs this
        with patch("aw_core.dirs.get_data_dir", return_value=str(tmp_path)), patch(
            "aw_qt.autostart.take_over_from_tauri"
        ):
            yield tmp_path

    def test_enables_and_writes_marker(self, data_dir):
        with (
            patch.object(autostart, "is_supported", return_value=True),
            patch.object(autostart, "enable") as mock_enable,
        ):
            autostart.ensure_enabled_on_first_run()
        mock_enable.assert_called_once()
        assert (data_dir / autostart.FIRST_RUN_MARKER).exists()

    def test_marker_prevents_reenable(self, data_dir):
        (data_dir / autostart.FIRST_RUN_MARKER).write_text("done\n")
        with (
            patch.object(autostart, "is_supported", return_value=True),
            patch.object(autostart, "enable") as mock_enable,
        ):
            autostart.ensure_enabled_on_first_run()
        mock_enable.assert_not_called()

    def test_named_profiles_have_independent_markers(self, data_dir, monkeypatch):
        (data_dir / autostart.FIRST_RUN_MARKER).write_text("done\n")
        monkeypatch.setenv("AW_PROFILE", "research")
        with (
            patch.object(autostart, "is_supported", return_value=True),
            patch.object(autostart, "enable") as mock_enable,
        ):
            autostart.ensure_enabled_on_first_run()
        mock_enable.assert_called_once()
        assert (data_dir / f"{autostart.FIRST_RUN_MARKER}-research").exists()
        assert (data_dir / autostart.FIRST_RUN_MARKER).exists()

    def test_named_profile_marker_does_not_skip_default(self, data_dir, monkeypatch):
        (data_dir / f"{autostart.FIRST_RUN_MARKER}-research").write_text("done\n")
        monkeypatch.delenv("AW_PROFILE", raising=False)
        with (
            patch.object(autostart, "is_supported", return_value=True),
            patch.object(autostart, "enable") as mock_enable,
        ):
            autostart.ensure_enabled_on_first_run()
        mock_enable.assert_called_once()
        assert (data_dir / autostart.FIRST_RUN_MARKER).exists()

    def test_failure_writes_no_marker_and_does_not_raise(self, data_dir):
        with (
            patch.object(autostart, "is_supported", return_value=True),
            patch.object(
                autostart, "enable", side_effect=autostart.AutostartError("boom")
            ),
        ):
            autostart.ensure_enabled_on_first_run()
        assert not (data_dir / autostart.FIRST_RUN_MARKER).exists()

    def test_unsupported_platform_is_noop(self, data_dir):
        with (
            patch.object(autostart, "is_supported", return_value=False),
            patch.object(autostart, "enable") as mock_enable,
        ):
            autostart.ensure_enabled_on_first_run()
        mock_enable.assert_not_called()
        assert not (data_dir / autostart.FIRST_RUN_MARKER).exists()


class _EnabledHostPopen:
    """Popen stand-in for a host whose aw-qt.service is enabled.

    It sits below subprocess.run, so the real run() reaches it unless the
    fake_home fixture has replaced run(). No temp script is executed, so the
    test does not depend on an executable temp dir or the host's systemctl.
    """

    def __init__(self, args, **kwargs):
        self.args = args
        self.returncode = 0

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def communicate(self, input=None, timeout=None):
        return "enabled\n", ""

    def poll(self):
        return self.returncode

    def wait(self, timeout=None):
        return self.returncode

    def kill(self):
        pass


def test_linux_detection_ignores_host_systemd(fake_home, monkeypatch):
    """A host with aw-qt.service enabled must not leak into the tests."""
    monkeypatch.setattr(subprocess, "Popen", _EnabledHostPopen)
    # Prove this simulated host is enabled before testing fixture isolation.
    with patch.object(autostart.subprocess, "run", REAL_SUBPROCESS_RUN):
        assert autostart._linux_systemd_unit_is_enabled()
    assert not autostart._linux_systemd_unit_is_enabled()


@pytest.mark.parametrize("profile", [None, "research"])
def test_first_run_marker_failure_keeps_tauri_entry(
    fake_home, tmp_path, monkeypatch, profile
):
    """The default-on startup path must persist its decision before taking over."""
    if profile:
        monkeypatch.setenv("AW_PROFILE", profile)
    backend = autostart._get_backend("linux")
    monkeypatch.setattr(autostart, "_get_backend", lambda platform_name=None: backend)
    data_dir = tmp_path / "data"
    marker = data_dir / autostart._first_run_marker_name()
    tauri = (
        fake_home
        / ".config"
        / "autostart"
        / f"aw-tauri{autostart._profile_suffix()}.desktop"
    )
    tauri.parent.mkdir(parents=True)
    tauri.write_text("[Desktop Entry]\nHidden=false\n")
    write = autostart._write_text_atomic

    def fail_marker(path, contents):
        if path == marker:
            raise PermissionError("marker directory is read-only")
        write(path, contents)

    with (
        patch("aw_core.dirs.get_data_dir", return_value=str(data_dir)),
        patch.object(autostart, "_write_text_atomic", side_effect=fail_marker),
    ):
        for _ in range(2):
            autostart.ensure_enabled_on_first_run()
            assert tauri.exists()
            assert not marker.exists()

    # Once recording succeeds the entry is taken over only once. Turning
    # Tauri back on afterwards must survive the next default-on startup.
    with patch("aw_core.dirs.get_data_dir", return_value=str(data_dir)):
        autostart.ensure_enabled_on_first_run()
        assert marker.exists()
        assert not tauri.exists()
        tauri.write_text("[Desktop Entry]\nHidden=false\n")
        autostart.ensure_enabled_on_first_run()
        assert tauri.exists()
