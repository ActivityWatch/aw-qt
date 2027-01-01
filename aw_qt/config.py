import logging
import os
import sys
import tempfile
from collections.abc import Mapping, MutableMapping, Sequence
from contextlib import contextmanager
from typing import Any, Dict, Iterator, List, Optional, Tuple

import platformdirs
import tomlkit
from aw_core import dirs
from aw_core.config import load_config_toml

from .profile import (
    DEFAULT_PROFILE,
    ENV_VAR,
    TESTING_PROFILE,
    _spawn_env_lock,
    is_testing,
)
from .wayland import WAYLAND_WATCHERS, _WAYLAND_REPLACED_MODULES, _is_wayland

logger = logging.getLogger(__name__)

default_config = """
[aw-qt]
autostart_modules = ["aw-server", "aw-watcher-afk", "aw-watcher-window"]
# Enable OS-level start-at-login on first launch (Research Edition builds
# flip this to true; the user can still disable it from the tray afterwards).
autostart_on_first_run = false

[aw-qt-testing]
autostart_modules = ["aw-server", "aw-watcher-afk", "aw-watcher-window"]
autostart_on_first_run = false
""".strip()


# A child process inherits the environment it is spawned with, and aw-qt spawns
# modules from a background thread while the tray thread may be resolving
# another profile's paths. `_with_profile_env` rewrites AW_PROFILE for the
# duration of that resolution, so an unserialized spawn would hand the child the
# wrong profile and point `aw-sync` at another instance
# (ActivityWatch/aw-qt#144). Every temporary mutation and every environment
# snapshot therefore share one lock, making a snapshot wholly-before or
# wholly-after a mutation, never during one. The lock lives in ``profile`` so
# ``autostart`` can share it without importing ``aw_core``.


def child_environment() -> Dict[str, str]:
    """Snapshot the environment for a child process.

    Always use this instead of reading ``os.environ`` directly before a spawn:
    it cannot observe a temporary ``AW_PROFILE`` rewrite performed by
    :func:`_with_profile_env` on another thread.
    """
    with _spawn_env_lock:
        return dict(os.environ)


_LOCAL_HOSTS = ("127.0.0.1", "localhost", "::1")

# awatcher's own default. aw-qt passes --port only for another one.
AWATCHER_DEFAULT_PORT = 5600


def bypass_proxy_for_local_server(env: "MutableMapping[str, str]") -> None:
    """Reach the server on this computer although a proxy is set.

    With ``http_proxy`` set, many HTTP libraries send requests for 127.0.0.1 to
    the proxy too, which can't answer them: modules record nothing, and aw-qt
    itself takes the server for down. Servers elsewhere are still reached through
    the proxy. Applied to ``os.environ`` at startup, so modules inherit it.
    """
    names = {name.lower() for name, value in env.items() if value}
    # Without a proxy variable, leave the environment alone: on Windows and macOS,
    # NO_PROXY alone makes Python ignore the proxy from the system settings.
    if not names & {"http_proxy", "https_proxy", "all_proxy"}:
        return
    # Programs differ in which spelling they read first, so keep both the same.
    # Windows doesn't tell them apart.
    spellings = ("NO_PROXY",) if sys.platform == "win32" else ("NO_PROXY", "no_proxy")
    current = [
        host.strip()
        for name in spellings
        for host in env.get(name, "").split(",")
        if host.strip()
    ]
    # "*" in one spelling must not be undone by a narrower list in the other.
    value = (
        "*" if "*" in current else ",".join(dict.fromkeys([*current, *_LOCAL_HOSTS]))
    )
    for name in spellings:
        env[name] = value


@contextmanager
def _with_profile_env(profile: str) -> Iterator[None]:
    """Resolve dirs for ``profile`` even if the caller has not exported it.

    aw-core keys isolation off ``AW_PROFILE``. Lookup functions take a
    profile argument, so they must set the env for the duration of the
    path computation — otherwise a test or a probe for a sibling profile
    would read the process's current root.

    The rewrite is held under ``_spawn_env_lock`` so a concurrent spawn cannot
    inherit this temporary value.
    """
    with _spawn_env_lock:
        old = os.environ.get(ENV_VAR)
        if profile == DEFAULT_PROFILE:
            os.environ.pop(ENV_VAR, None)
        else:
            os.environ[ENV_VAR] = profile
        try:
            yield
        finally:
            if old is None:
                os.environ.pop(ENV_VAR, None)
            else:
                os.environ[ENV_VAR] = old


def _using_legacy_testing_root() -> bool:
    """True when testing data still lives on the shared ``activitywatch/`` root.

    Isolated roots (including new-style ``activitywatch-testing/``) use bare
    filenames; ``config-testing.toml`` / ``[server-testing]`` stay legacy-only.
    """
    try:
        from aw_core.dirs import using_legacy_testing_root

        return using_legacy_testing_root()
    except ImportError:
        # aw-core < 0.5.18: no testing-root helper. Testing still shares the
        # default root and uses suffixed names.
        return os.environ.get(ENV_VAR) == TESTING_PROFILE


def port_config_names(profile: str) -> Tuple[str, str, str]:
    """Where ``profile`` reads its port from: the file name of aw-server-rust,
    the table in ``aw-server.toml`` and the table in ``aw-client.toml``.

    aw-client reads ``[server-testing]`` in testing, whatever the root.
    """
    with _with_profile_env(profile):
        legacy = _using_legacy_testing_root()
    return (
        f"config-{TESTING_PROFILE}.toml" if legacy else "config.toml",
        f"server-{TESTING_PROFILE}" if legacy else "server",
        f"server-{TESTING_PROFILE}" if is_testing(profile) else "server",
    )


def _is_named_profile(profile: str) -> bool:
    """True for sibling profiles that isolate under ``activitywatch-<name>/``."""
    return profile not in (DEFAULT_PROFILE, TESTING_PROFILE)


def _shared_root_config_dir(module: str) -> str:
    """Config dir under the bare ``activitywatch/`` root, ignoring AW_PROFILE.

    Only used to look for pre-isolation files, so it must not create the dir:
    aw-core's ``get_config_dir`` does, and a named profile (e.g. the Research
    Edition) would otherwise leave an empty ``activitywatch/`` tree behind.
    """
    get_config_dir = getattr(dirs.get_config_dir, "__wrapped__", dirs.get_config_dir)
    with _with_profile_env(DEFAULT_PROFILE):
        return get_config_dir(module)


def _rust_config_dir() -> str:
    """Where aw-server-rust reads its config for the current profile.

    aw-core's config dir on Windows is %LOCALAPPDATA%\\activitywatch\\activitywatch
    (appauthor defaults to the appname), but aw-server-rust uses
    %LOCALAPPDATA%\\activitywatch. Linux and macOS layouts already agree. The dir
    is not created: an empty one invites settings, and the server makes its own.
    """
    return os.path.join(
        platformdirs.user_config_dir(dirs._get_appname(), appauthor=False),
        "aw-server-rust",
    )


def config_folder(rust_server: bool) -> str:
    """The folder to show somebody who wants to change settings.

    With aw-server-rust on Windows that is the parent of aw-core's config dir:
    it holds the server's folder and, one level down, everybody else's.
    """
    with _spawn_env_lock:  # a start in the background may be rewriting AW_PROFILE
        config_dir = dirs.get_config_dir(None)
        if rust_server and sys.platform == "win32":
            return os.path.dirname(_rust_config_dir())
        return config_dir


def _shared_root_rust_config(profile: str) -> str:
    """Pre-isolation ``config-<profile>.toml`` under the bare ``activitywatch/`` root."""
    with _with_profile_env(DEFAULT_PROFILE):
        return os.path.join(_rust_config_dir(), f"config-{profile}.toml")


def _read_toml_port(path: str) -> Optional[int]:
    if not os.path.isfile(path):
        return None
    try:
        with open(path) as f:
            config = tomlkit.parse(f.read())
        if "port" in config:
            return int(str(config["port"]))
    except Exception as e:
        logger.warning("Failed to read %s: %s", path, e)
    return None


def _read_toml_address(path: str) -> Optional[str]:
    if not os.path.isfile(path):
        return None
    try:
        with open(path) as f:
            config = tomlkit.parse(f.read())
        if "address" in config:
            return str(config["address"])
    except Exception as e:
        logger.warning("Failed to read %s: %s", path, e)
    return None


def _read_section_port(path: str, section: str) -> Optional[int]:
    if not os.path.isfile(path):
        return None
    try:
        with open(path) as f:
            config = tomlkit.parse(f.read())
    except Exception as e:
        logger.warning("Failed to read %s: %s", path, e)
        return None
    try:
        section_data = config.get(section, {})
        if not isinstance(section_data, Mapping):
            raise TypeError("expected a table")
        if "port" in section_data:
            return int(str(section_data["port"]))
    except (TypeError, ValueError) as e:
        # A malformed port must not crash startup; fall back like
        # _read_toml_port does for the Rust config.
        logger.warning("Invalid port in [%s] of %s: %s", section, path, e)
    return None


def _read_section_host(path: str, section: str) -> Optional[str]:
    if not os.path.isfile(path):
        return None
    try:
        with open(path) as f:
            config = tomlkit.parse(f.read())
    except Exception as e:
        logger.warning("Failed to read %s: %s", path, e)
        return None
    section_data = config.get(section, {})
    if not isinstance(section_data, Mapping):
        # `server = "hostname"` is a key, not a section.
        logger.warning("Invalid host in [%s] of %s: expected a table", section, path)
        return None
    if "host" in section_data:
        return str(section_data["host"])
    return None


def _raw_toml_section(path: str, section: str) -> Optional[Any]:
    """Return ``section`` only if the file has uncommented keys in it."""
    if not os.path.isfile(path):
        return None
    try:
        with open(path) as f:
            parsed = tomlkit.parse(f.read())
    except Exception as e:
        logger.warning("Failed to read %s: %s", path, e)
        return None
    data = parsed.get(section)
    if data is None:
        return None
    # `aw-qt-<profile> = "foo"` is a key, not a section. Ignore it rather than
    # let a caller spread a string or array into the settings dict.
    if not isinstance(data, Mapping):
        logger.warning("Ignoring %s in %s: not a table", section, path)
        return None
    if len(data) == 0:
        return None
    return data


def _read_server_rust_port(profile: str) -> Optional[int]:
    """Read port from aw-server-rust config, returns None if not found/set.

    Isolated profile roots (and a fresh ``activitywatch-testing/``) use bare
    ``config.toml`` — matching aw-server-rust#652. ``config-testing.toml`` is
    only read in the legacy shared-root testing layout. A pre-isolation
    ``config-<profile>.toml`` is a fallback for named profiles, looked up in
    the shared ``activitywatch/`` root so an old file is not silently ignored.
    """
    with _with_profile_env(profile):
        config_dir = _rust_config_dir()
        if _using_legacy_testing_root():
            return _read_toml_port(
                os.path.join(config_dir, f"config-{TESTING_PROFILE}.toml")
            )
        port = _read_toml_port(os.path.join(config_dir, "config.toml"))
        if port is not None:
            return port
    if _is_named_profile(profile):
        return _read_toml_port(_shared_root_rust_config(profile))
    return None


def _read_server_rust_host(profile: str) -> Optional[str]:
    """Read the bind address from aw-server-rust config, None if not set."""
    with _with_profile_env(profile):
        config_dir = _rust_config_dir()
        if _using_legacy_testing_root():
            return _read_toml_address(
                os.path.join(config_dir, f"config-{TESTING_PROFILE}.toml")
            )
        host = _read_toml_address(os.path.join(config_dir, "config.toml"))
        if host is not None:
            return host
    if _is_named_profile(profile):
        return _read_toml_address(_shared_root_rust_config(profile))
    return None


def dashboard_auth(profile: str, port: int) -> Optional[Tuple[str, str]]:
    """Read the numeric address and key for this profile's local Rust endpoint.

    Do not include parser exceptions in logs: malformed input can contain
    the credential itself. Missing or invalid auth must leave the URL plain.
    """
    with _with_profile_env(profile):
        config_dir = _rust_config_dir()
        filename = (
            f"config-{TESTING_PROFILE}.toml"
            if _using_legacy_testing_root()
            else "config.toml"
        )
        paths = [os.path.join(config_dir, filename)]
    if _is_named_profile(profile):
        paths.append(_shared_root_rust_config(profile))
    for path in paths:
        if not os.path.isfile(path):
            continue
        try:
            with open(path, encoding="utf-8") as f:
                config = tomlkit.parse(f.read())
            default_port = 5666 if is_testing(profile) else 5600
            configured_port = int(str(config.get("port", default_port)))
            if configured_port != port:
                return None
            address = config.get("address", "127.0.0.1")
            # Keep the exact address family: localhost could resolve to a different
            # listener on the same port. Rust requires a numeric bind address too.
            if address not in ("127.0.0.1", "::1"):
                return None
            key = config.get("auth", {}).get("api_key")
            return (str(address), str(key)) if isinstance(key, str) and key else None
        except Exception:
            logger.warning("Could not read dashboard authentication configuration")
            return None
    return None


def _read_aw_server_port(profile: str) -> Optional[int]:
    """Read port from aw-server (Python) config, returns None if not found/set.

    Isolated roots use the ``[server]`` section (the directory already
    isolates). ``[server-testing]`` is legacy-only, matching the same
    3-rule as aw-core#152 / aw-server-rust#652. ``[server-<profile>]``
    remains a fallback for pre-isolation named-profile files in the
    shared ``activitywatch/`` root.
    """
    with _with_profile_env(profile):
        config_path = os.path.join(dirs.get_config_dir("aw-server"), "aw-server.toml")
        if _using_legacy_testing_root():
            return _read_section_port(config_path, f"server-{TESTING_PROFILE}")
        port = _read_section_port(config_path, "server")
        if port is not None:
            return port
    if _is_named_profile(profile):
        shared_path = os.path.join(
            _shared_root_config_dir("aw-server"), "aw-server.toml"
        )
        return _read_section_port(shared_path, f"server-{profile}")
    return None


def _read_aw_server_host(profile: str) -> Optional[str]:
    """Read the bind host from aw-server (Python) config, None if not set."""
    with _with_profile_env(profile):
        config_path = os.path.join(dirs.get_config_dir("aw-server"), "aw-server.toml")
        if _using_legacy_testing_root():
            return _read_section_host(config_path, f"server-{TESTING_PROFILE}")
        host = _read_section_host(config_path, "server")
        if host is not None:
            return host
    if _is_named_profile(profile):
        shared_path = os.path.join(
            _shared_root_config_dir("aw-server"), "aw-server.toml"
        )
        return _read_section_host(shared_path, f"server-{profile}")
    return None


def _read_aw_server_api_key(profile: str) -> Optional[str]:
    """Read ``api_key`` from aw-server (Python) config, None if not set."""
    with _with_profile_env(profile):
        config_path = os.path.join(dirs.get_config_dir("aw-server"), "aw-server.toml")
        legacy_testing = _using_legacy_testing_root()
    section = f"server-{TESTING_PROFILE}" if legacy_testing else "server"
    if _is_named_profile(profile) and not os.path.isfile(config_path):
        config_path = os.path.join(
            _shared_root_config_dir("aw-server"), "aw-server.toml"
        )
        section = f"server-{profile}"
    auth = (_raw_toml_section(config_path, section) or {}).get("auth")
    key = auth.get("api_key") if isinstance(auth, Mapping) else None
    # aw-server ignores a key that is not a string, too.
    return str(key) if isinstance(key, str) and key else None


def _read_server_rust_api_key(profile: str) -> Optional[str]:
    """Read ``api_key`` from aw-server-rust config, None if not set."""
    with _with_profile_env(profile):
        config_dir = _rust_config_dir()
        legacy_testing = _using_legacy_testing_root()
    filename = f"config-{TESTING_PROFILE}.toml" if legacy_testing else "config.toml"
    config_path = os.path.join(config_dir, filename)
    if _is_named_profile(profile) and not os.path.isfile(config_path):
        config_path = _shared_root_rust_config(profile)
    auth = _raw_toml_section(config_path, "auth") or {}
    key = auth.get("api_key")
    return str(key) if isinstance(key, str) and key else None


# Which config to look into first if any server may be running, as in aw-client.
ANY_SERVER = ("aw-server-rust", "aw-server")


def server_api_key(
    profile: str, port: int, servers: Sequence[str] = ANY_SERVER
) -> Optional[str]:
    """The API key of this profile's local server on ``port``, if it has one.

    ``servers`` are the modules that may be that server, the likeliest first.
    Unlike ``dashboard_auth`` this does not care which address the server
    listens on: awatcher reaches it on localhost.
    """
    default_port = 5666 if is_testing(profile) else 5600
    for server in servers:
        if server == "aw-server":
            server_port = _read_aw_server_port(profile)
            key = _read_aw_server_api_key(profile)
        else:
            server_port = _read_server_rust_port(profile)
            key = _read_server_rust_api_key(profile)
        if key and (server_port or default_port) == port:
            return key
    return None


def awatcher_api_key(
    profile: str, port: int, servers: Sequence[str] = ANY_SERVER
) -> Optional[str]:
    """The key aw-awatcher needs from us to record into our server on ``port``.

    awatcher itself only looks into the config of the default aw-server-rust.
    A key we hand over wins over awatcher's own config, so there is none if the
    user gave it a key, or if it reports to another computer or another port.
    """
    if os.environ.get("AW_API_KEY"):
        return None
    config_home = os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config")
    own = (
        _raw_toml_section(os.path.join(config_home, "awatcher", "config.toml"), "server")
        or {}
    )
    if own.get("api-key") or own.get("api_key"):
        return None
    if str(own.get("host", "localhost")) not in _LOCAL_HOSTS:
        return None
    # aw-qt passes --port, which wins over the config, only for other ports.
    if port == AWATCHER_DEFAULT_PORT and str(own.get("port", port)) != str(port):
        return None
    return server_api_key(profile, port, servers)


def _read_server_port(
    profile: str, autostart_modules: Optional[List[str]] = None
) -> int:
    """Read port from server config (aw-server-rust or aw-server), falling back to defaults.

    Only `default` and `testing` have a built-in port; any other profile must
    set `port` in its own config, since two instances cannot share 5600.

    When `autostart_modules` is provided, port lookup is restricted to the
    server type(s) actually configured to run, so the tray and the manager
    always target the same endpoint.
    """
    default_port = 5666 if is_testing(profile) else 5600

    # Determine which server types are in play.  When autostart_modules is
    # None (legacy / test call-site), fall back to the original Rust-first
    # behaviour so existing callers are unaffected.
    check_rust = autostart_modules is None or "aw-server-rust" in autostart_modules
    check_python = autostart_modules is None or "aw-server" in autostart_modules

    if check_rust:
        port = _read_server_rust_port(profile)
        if port is not None:
            return port

    if check_python:
        port = _read_aw_server_port(profile)
        if port is not None:
            return port

    if profile not in (DEFAULT_PROFILE, TESTING_PROFILE):
        logger.warning(
            "Profile %s has no port configured, falling back to %s "
            "(which collides with the default instance)",
            profile,
            default_port,
        )

    return default_port


def _as_bool(value: Any) -> bool:
    """Parse a TOML flag; bool("false") is True, which would enable a declined option."""
    if isinstance(value, str):
        return value.strip().lower() in ("1", "true", "yes", "on")
    return bool(value)


def is_first_start(profile: str) -> bool:
    """Whether aw-qt never ran here: loading ``AwQtSettings`` writes its config file."""
    with _with_profile_env(profile):
        return not os.path.exists(os.path.join(dirs.get_config_dir("aw-qt"), "aw-qt.toml"))


class AwQtSettings:
    def __init__(self, profile: str = DEFAULT_PROFILE):
        """
        An instance of loaded settings, containing a list of modules to autostart.
        Constructor takes the profile name as an argument.
        """
        with _with_profile_env(profile):
            isolated_path = os.path.join(dirs.get_config_dir("aw-qt"), "aw-qt.toml")
            isolated_user_section = _raw_toml_section(isolated_path, "aw-qt")
            config = load_config_toml("aw-qt", default_config)
            # Isolated roots use [aw-qt]; [aw-qt-testing] is legacy-only.
            if _using_legacy_testing_root():
                section_name = f"aw-qt-{TESTING_PROFILE}"
                if section_name not in config:
                    section_name = "aw-qt"
                config_section: Any = config[section_name]
            else:
                config_section = config["aw-qt"]

        # Pre-isolation named profiles stored [aw-qt-<profile>] in the shared
        # activitywatch/ root. Honor that when the isolated file has no
        # uncommented [aw-qt] keys yet, otherwise the profile silently
        # inherits the default module list.
        if _is_named_profile(profile) and isolated_user_section is None:
            shared_section = _raw_toml_section(
                os.path.join(_shared_root_config_dir("aw-qt"), "aw-qt.toml"),
                f"aw-qt-{profile}",
            )
            if shared_section is not None:
                # Layer the legacy section over the defaults: it may set only
                # some keys (e.g. autostart_on_first_run without a module list).
                config_section = {**config_section, **shared_section}

        self.autostart_modules: List[str] = config_section["autostart_modules"]
        self.autostart_on_first_run: bool = _as_bool(
            config_section.get("autostart_on_first_run", False)
        )
        # Pass autostart_modules so port lookup targets the actual server type,
        # keeping the tray URL and the manager's probe endpoint consistent.
        self.port: int = _read_server_port(profile, self.autostart_modules)


#: Never written by a tray toggle: stopping the server from the tray must not
#: leave ActivityWatch without one on the next start.
SERVER_MODULES = ("aw-server", "aw-server-rust")


def _autostart_location(profile: str) -> Tuple[str, str]:
    """The file and section ``AwQtSettings`` reads ``autostart_modules`` from.

    Mirrors the lookup in ``AwQtSettings.__init__``: ``[aw-qt]`` in the
    profile's ``aw-qt.toml``, ``[aw-qt-testing]`` in the legacy shared-root
    testing layout, and the pre-isolation ``[aw-qt-<profile>]`` section in the
    shared root for a named profile that still uses it.
    """
    with _with_profile_env(profile):
        path = os.path.join(dirs.get_config_dir("aw-qt"), "aw-qt.toml")
        legacy_testing = _using_legacy_testing_root()
    if legacy_testing:
        return path, f"aw-qt-{TESTING_PROFILE}"
    if _is_named_profile(profile) and _raw_toml_section(path, "aw-qt") is None:
        shared_path = os.path.join(_shared_root_config_dir("aw-qt"), "aw-qt.toml")
        shared_section = f"aw-qt-{profile}"
        if _raw_toml_section(shared_path, shared_section) is not None:
            return shared_path, shared_section
    return path, "aw-qt"


def _default_autostart_modules(section: str) -> List[str]:
    defaults = tomlkit.parse(default_config)
    table: Any = defaults.get(section, defaults["aw-qt"])
    return [str(m) for m in table["autostart_modules"]]


def set_module_autostart(
    source: str, section: str, name: str, enabled: bool
) -> Optional[str]:
    """Return ``source`` with ``name`` added to or removed from ``autostart_modules``.

    Returns ``None`` when the list already is in the requested state. Raises
    ``ValueError`` when ``source`` doesn't parse or has an unexpected shape, so
    the caller never writes a file it could not read.

    The document is edited in place: comments, formatting and other keys are
    kept. Enabling appends; disabling removes every occurrence; the order of
    the remaining entries never changes. If the section doesn't set the list
    (e.g. the commented-out file aw-qt writes on first run), the effective
    default list is written out with the change applied.
    """
    try:
        doc = tomlkit.parse(source)
    except Exception as e:
        raise ValueError(f"config file does not parse: {e}") from e

    if section not in doc:
        doc.add(section, tomlkit.table())
    table: Any = doc[section]
    if not isinstance(table, dict):
        raise ValueError(f"[{section}] is not a table")

    current = table.get("autostart_modules")
    if current is None:
        modules = _default_autostart_modules(section)
        if enabled == (name in modules):
            return None
        if enabled:
            modules.append(name)
        else:
            modules = [m for m in modules if m != name]
        table["autostart_modules"] = modules
    else:
        if not isinstance(current, list) or not all(
            isinstance(m, str) for m in current
        ):
            raise ValueError(f"[{section}] autostart_modules is not a list of strings")
        if enabled == (name in current):
            return None
        if enabled:
            current.append(name)
        else:
            for i in reversed(range(len(current))):
                if current[i] == name:
                    del current[i]

    updated = doc.as_string()
    # Belt and braces: never write something we couldn't read back.
    reparsed: Any = tomlkit.parse(updated)
    if (name in reparsed[section]["autostart_modules"]) != enabled:
        raise ValueError("updated config did not round-trip")
    return updated


def persist_module_autostart(
    name: str, enabled: bool, profile: str = DEFAULT_PROFILE
) -> bool:
    """Persist a tray start/stop of ``name`` to ``autostart_modules``.

    Re-reads the config from disk right before writing, so edits made while
    aw-qt runs are kept. Server modules are never written, and a file that
    fails to parse is left untouched. Errors are logged, not raised: the module
    has already been started or stopped either way. Returns whether the file
    was changed.
    """
    if name in SERVER_MODULES:
        logger.info(
            f"Not saving tray toggle of {name}: server modules are never persisted"
        )
        return False

    path, section = _autostart_location(profile)
    try:
        # TOML is UTF-8 by spec; newline="" keeps the file's line endings.
        with open(path, encoding="utf-8", newline="") as f:
            source = f.read()
    except FileNotFoundError:
        source = ""
    except (OSError, UnicodeDecodeError) as e:
        logger.warning(
            f"Could not read {path}, not saving autostart change for {name}: {e}"
        )
        return False

    try:
        updated = set_module_autostart(source, section, name, enabled)
        # A stopped Wayland replacement must also disable the selections that
        # would recreate it on restart. Apply all removals before one atomic
        # write, preserving the profile, comments and unrelated modules.
        if not enabled and name in WAYLAND_WATCHERS and _is_wayland():
            for original in (*_WAYLAND_REPLACED_MODULES, *WAYLAND_WATCHERS):
                changed = set_module_autostart(
                    updated if updated is not None else source,
                    section,
                    original,
                    False,
                )
                if changed is not None:
                    updated = changed
    except ValueError as e:
        logger.warning(f"Not saving autostart change for {name} to {path}: {e}")
        return False
    if updated is None:
        return False

    try:
        _atomic_write(path, updated)
    except OSError as e:
        logger.warning(
            f"Could not write {path}, autostart change for {name} not saved: {e}"
        )
        return False
    logger.info(
        f"{'Added' if enabled else 'Removed'} {name} "
        f"{'to' if enabled else 'from'} [{section}] autostart_modules in {path}"
    )
    return True


def _atomic_write(path: str, content: str) -> None:
    """Write via a temp file and rename, so a crash can't leave a truncated config.

    Follows a symlinked config (e.g. one managed by a dotfiles repo) and
    replaces its target, not the link.
    """
    target = os.path.realpath(path)
    fd, tmp = tempfile.mkstemp(
        dir=os.path.dirname(target), prefix=".aw-qt.", suffix=".toml.tmp"
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as f:
            f.write(content)
            f.flush()
            os.fsync(f.fileno())
        if os.path.exists(target):
            os.chmod(tmp, os.stat(target).st_mode & 0o777)
        os.replace(tmp, target)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
