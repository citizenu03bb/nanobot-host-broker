"""Read the TOML config, set up the core and load the plugins it names.

[broker]
  plugins        built-in plugins (hostbroker/plugins/<name>.py), in order
  local_plugins  your own plugins: <name>.py in one of plugin_paths
  plugin_paths   folders of local plugins, relative to the config file
  audit          true: log every tool call and approval event (audit.py);
                 audit_dir (default <state_dir>/audit), audit_preview (result
                 characters kept, default 0)
  untrusted_paths  folders the agent can write (its workspace): no config,
                 plugin or plugin folder may be inside one

Plugins run outside the agent's sandbox, so the loader refuses one whose file
or folder the agent could have written: inside an untrusted path, or
writable by other users (group-writable only for a private group with no
other members). Local plugins are imported from their file under their own
module name (hostbroker_local.<name>), so they can't shadow other modules.
"""

from __future__ import annotations

import grp
import importlib
import importlib.machinery
import importlib.metadata
import importlib.util
import os
import pwd
import stat
import sys
import tomllib
from pathlib import Path

from hostbroker.core import Broker, settings, xdg_dir


class ConfigError(Exception):
    pass


ENTRY_POINT_GROUP = "hostbroker.plugins"


def _expand(value: str, base: Path | None = None) -> Path:
    path = Path(os.path.expanduser(os.path.expandvars(value)))
    if not path.is_absolute() and base is not None:
        path = base / path
    return path


def _safe(path: Path, untrusted: list[Path], what: str) -> None:
    """Refuse a file or folder the agent or another user could have written."""
    real = path.resolve()
    for bad in untrusted:
        if real == bad or bad in real.parents:
            raise ConfigError(f"{what} {path} is inside {bad}, which the agent can write")
    st = real.stat()
    if st.st_uid not in (os.getuid(), 0):
        raise ConfigError(f"{what} {path} belongs to another user")
    if st.st_mode & stat.S_IWOTH:
        raise ConfigError(f"{what} {path} is writable by every user")
    if st.st_mode & stat.S_IWGRP:
        try:
            group = grp.getgrgid(st.st_gid)
            me = pwd.getpwuid(os.getuid()).pw_name
        except KeyError:
            group, me = None, ""
        private = (group is not None and st.st_gid == os.getgid()
                   and set(group.gr_mem) <= {me})
        if not private:
            raise ConfigError(f"{what} {path} is writable by group {group.gr_name if group else st.st_gid}")


def _safe_tree(folder: Path, untrusted: list[Path]) -> None:
    _safe(folder, untrusted, "plugin folder")
    for dirpath, dirnames, filenames in os.walk(folder):
        dirnames[:] = [d for d in dirnames if d != "__pycache__"]
        for name in dirnames:
            _safe(Path(dirpath) / name, untrusted, "plugin folder")
        for name in filenames:
            if name.endswith(".py"):
                _safe(Path(dirpath) / name, untrusted, "plugin")


def read_config(path: Path) -> dict:
    try:
        with open(path, "rb") as fh:
            return tomllib.load(fh)
    except OSError as exc:
        raise ConfigError(f"cannot read {path}: {exc.strerror or exc}") from exc
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(f"{path}: {exc}") from exc


def configure(path: Path) -> tuple[dict, list[Path]]:
    """Read the config and set core.settings; returns it and the untrusted paths."""
    path = Path(path).resolve()
    cfg = read_config(path)
    b = cfg.get("broker", {})
    untrusted = [_expand(p).resolve() for p in b.get("untrusted_paths", ["~/.nanobot/workspace"])]
    _safe(path, untrusted, "config")
    settings.config_path = path
    settings.server_name = b.get("name", "host")
    settings.untrusted_paths = list(untrusted)
    name = b.get("data_name", "nanobot-host-broker")
    settings.owner = b.get("owner", "the user")
    settings.agent = b.get("agent", "nanobot")
    settings.language = b.get("language", "en")
    if settings.language not in ("en", "fr"):
        raise ConfigError(f"{path}: language must be en or fr")
    settings.state_dir = (_expand(b["state_dir"]) if "state_dir" in b
                          else xdg_dir("XDG_STATE_HOME", ".local/state") / name)
    settings.config_dir = (_expand(b["config_dir"]) if "config_dir" in b
                           else xdg_dir("XDG_CONFIG_HOME", ".config") / name)
    settings.max_output = int(b.get("max_output", 20_000))
    settings.audit = b.get("audit", False)
    if not isinstance(settings.audit, bool):
        raise ConfigError(f"{path}: broker.audit must be true or false")
    settings.audit_dir = _expand(b["audit_dir"]) if "audit_dir" in b else None
    settings.audit_preview = int(b.get("audit_preview", 0))
    taint_window_s = b.get("taint_window_s", 0)
    if isinstance(taint_window_s, bool) or not isinstance(taint_window_s, int) or taint_window_s < 0:
        raise ConfigError(f"{path}: broker.taint_window_s must be an integer >= 0")
    settings.taint_window_s = taint_window_s
    if "policy_file" in b:
        raw_pf = b["policy_file"]
        if not isinstance(raw_pf, str) or not raw_pf.strip():
            raise ConfigError(f"{path}: broker.policy_file must be a non-empty path string")
        pf = _expand(raw_pf, path.parent)
        if not pf.is_file():
            raise ConfigError(f"{path}: policy_file {pf} does not exist")
        _safe(pf, untrusted, "policy file")
        from hostbroker import policy
        try:
            policy.load(pf)
        except policy.PolicyError as exc:
            raise ConfigError(str(exc)) from exc
        settings.policy_file = pf.resolve()
    else:
        settings.policy_file = None
    if "turn_file" in b:
        raw_tf = b["turn_file"]
        if not isinstance(raw_tf, str) or not raw_tf.strip():
            raise ConfigError(f"{path}: broker.turn_file must be a non-empty path string")
        tf = _expand(raw_tf)
        real_tf = tf.resolve()
        for bad in untrusted:
            if real_tf == bad or bad in real_tf.parents:
                raise ConfigError(f"turn_file {tf} is inside {bad}, which the agent can write")
        settings.turn_file = tf
    else:
        settings.turn_file = None
    turn_ttl_s = b.get("turn_ttl_s", 600)
    if isinstance(turn_ttl_s, bool) or not isinstance(turn_ttl_s, int) or turn_ttl_s < 1:
        raise ConfigError(f"{path}: broker.turn_ttl_s must be an integer >= 1")
    settings.turn_ttl_s = turn_ttl_s
    if "conf_dir" in b:
        raw_cd = b["conf_dir"]
        if not isinstance(raw_cd, str) or not raw_cd.strip():
            raise ConfigError(f"{path}: broker.conf_dir must be a non-empty path string")
        cd = _expand(raw_cd, path.parent)
        real_cd = cd.resolve()
        for bad in untrusted:
            if real_cd == bad or bad in real_cd.parents:
                raise ConfigError(f"conf_dir {cd} is inside {bad}, which the agent can write")
        if cd.exists() or cd.is_symlink():
            if not cd.is_dir():
                raise ConfigError(f"{path}: conf_dir {cd} is not a directory")
            _safe(cd, untrusted, "conf_dir")
        settings.conf_dir = real_cd
    else:
        settings.conf_dir = None
    tg = cfg.get("telegram", {})
    settings.env_file = _expand(tg["env_file"]) if tg.get("env_file") else None
    settings.telegram_token_var = tg.get("token_var", "TELEGRAM_BOT_TOKEN")
    settings.telegram_chat_id = str(tg.get("chat_id", ""))
    settings.pairing_file = _expand(tg.get("pairing_file", "~/.nanobot/pairing.json"))
    settings.telegram_buttons = tg.get("buttons", False)
    if not isinstance(settings.telegram_buttons, bool):
        raise ConfigError(f"{path}: telegram.buttons must be true or false")
    return cfg, untrusted


def _resolve_component_spec(dotted: str, search_locations: list[str] | None):
    """Find a module's ModuleSpec without executing parent packages when possible."""
    try:
        if search_locations is None:
            return importlib.util.find_spec(dotted)
        spec = importlib.machinery.PathFinder.find_spec(dotted, search_locations)
        if spec is None:
            spec = importlib.util.find_spec(dotted)
        return spec
    except (ModuleNotFoundError, ValueError) as exc:
        raise ConfigError(f"cannot locate module {dotted!r}: {exc}") from exc


def safe_entry_point_spec(ep, untrusted: list[Path]):
    """Validate every module component of an EntryPoint on disk before importing it.

    Checks every dotted component of ``ep.module`` (e.g. ``pkg``, ``pkg.sub``,
    ``pkg.sub.mod``), refuses missing specs or non-file origins, and runs
    ``_safe()`` on each origin file and parent package directory before any
    import happens. Returns the final ``ModuleSpec`` for ``ep.module``.
    """
    module_name = getattr(ep, "module", "")
    ep_name = getattr(ep, "name", module_name)
    if not isinstance(module_name, str) or not module_name:
        raise ConfigError(f"entry point {ep_name!r} has an invalid module name {module_name!r}")
    parts = module_name.split(".")
    if any(not p.isidentifier() for p in parts):
        raise ConfigError(f"entry point {ep_name!r} has an invalid module name {module_name!r}")

    search_locations: list[str] | None = None
    spec = None
    for idx in range(len(parts)):
        dotted = ".".join(parts[: idx + 1])
        spec = _resolve_component_spec(dotted, search_locations)
        if spec is None:
            raise ConfigError(f"entry point {ep_name!r}: module {dotted!r} not found")
        if not spec.has_location or not spec.origin:
            raise ConfigError(
                f"entry point {ep_name!r}: module {dotted!r} has no file on disk"
            )
        origin = Path(spec.origin)
        if not origin.is_file():
            raise ConfigError(
                f"entry point {ep_name!r}: module {dotted!r} origin {origin} is not a file"
            )
        _safe(origin, untrusted, f"entry point plugin {ep_name!r}")
        if origin.name == "__init__.py" or spec.submodule_search_locations is not None:
            _safe(origin.parent, untrusted, f"entry point package {ep_name!r}")
            for loc in spec.submodule_search_locations or ():
                loc_path = Path(loc)
                if loc_path.exists():
                    _safe(loc_path, untrusted, f"entry point package {ep_name!r}")
        else:
            _safe(origin.parent, untrusted, f"entry point folder {ep_name!r}")

        if idx < len(parts) - 1:
            if spec.submodule_search_locations is None:
                raise ConfigError(
                    f"entry point {ep_name!r}: {dotted!r} is not a package"
                )
            search_locations = list(spec.submodule_search_locations)

    return spec


def load_entry_point_module(ep, untrusted: list[Path]):
    """Safely validate and import the module referenced by an EntryPoint."""
    safe_entry_point_spec(ep, untrusted)
    return importlib.import_module(ep.module)


def _find_entry_point(name: str):
    matches = [
        ep for ep in importlib.metadata.entry_points(group=ENTRY_POINT_GROUP)
        if ep.name == name
    ]
    if len(matches) > 1:
        vals = ", ".join(sorted(getattr(ep, "value", str(ep)) for ep in matches))
        raise ConfigError(f"duplicate entry point for plugin {name!r}: {vals}")
    return matches[0] if matches else None


def _resolve_entry_point_register(ep, untrusted: list[Path]):
    module = load_entry_point_module(ep, untrusted)
    attr = getattr(ep, "attr", None)
    if attr:
        target = module
        for part in attr.split("."):
            try:
                target = getattr(target, part)
            except AttributeError as exc:
                raise ConfigError(
                    f"entry point {ep.name!r}: {ep.module!r} has no attribute {attr!r}"
                ) from exc
    else:
        try:
            target = getattr(module, "register")
        except AttributeError as exc:
            raise ConfigError(
                f"entry point {ep.name!r}: {ep.module!r} has no 'register' function"
            ) from exc
    if not callable(target):
        raise ConfigError(f"entry point {ep.name!r}: register target is not callable")
    return target


def _load_plugin_register(name: str, untrusted: list[Path]):
    if not isinstance(name, str) or not name.isidentifier():
        raise ConfigError(f"bad plugin name {name!r}")
    try:
        module = importlib.import_module(f"hostbroker.plugins.{name}")
    except ModuleNotFoundError as exc:
        if exc.name != f"hostbroker.plugins.{name}":
            raise
        ep = _find_entry_point(name)
        if ep is None:
            raise ConfigError(f"no built-in plugin {name!r}") from exc
        return _resolve_entry_point_register(ep, untrusted)
    return module.register


def _load_conf_dir(
    conf_dir: Path,
    untrusted: list[Path],
    declared: set[str],
    config_name: str,
) -> list[tuple[str, dict]]:
    """Read and validate sorted conf.d/*.toml files; return active (name, options)."""
    if not conf_dir.is_dir():
        raise ConfigError(f"conf_dir {conf_dir} is not a directory")
    _safe(conf_dir, untrusted, "conf_dir")
    active: list[tuple[str, dict]] = []
    for file in sorted(conf_dir.glob("*.toml")):
        if not file.is_file():
            raise ConfigError(f"plugin config {file} is not a file")
        _safe(file, untrusted, "plugin config")
        name = file.stem
        if not name.isidentifier():
            raise ConfigError(f"{file}: bad plugin name {name!r}")
        if name in declared:
            raise ConfigError(
                f"{file}: plugin {name!r} is already declared in {config_name}"
            )
        data = read_config(file)
        unknown = set(data) - {"enabled", "options"}
        if unknown:
            raise ConfigError(
                f"{file}: unknown key(s): {', '.join(sorted(unknown))}"
            )
        if "enabled" not in data or not isinstance(data["enabled"], bool):
            raise ConfigError(f"{file}: 'enabled' must be true or false")
        opts = data.get("options", {})
        if not isinstance(opts, dict):
            raise ConfigError(f"{file}: 'options' must be a table")
        if data["enabled"]:
            active.append((name, opts))
    return active


def _import_local(name: str, folders: list[Path]):
    for folder in folders:
        file = folder / f"{name}.py"
        if file.is_file():
            spec = importlib.util.spec_from_file_location(f"hostbroker_local.{name}", file)
            module = importlib.util.module_from_spec(spec)
            sys.modules[spec.name] = module
            spec.loader.exec_module(module)
            return module
    raise ConfigError(f"local plugin {name!r} not found in {', '.join(map(str, folders))}")


def build(path: Path) -> Broker:
    path = Path(path).resolve()
    cfg, untrusted = configure(path)
    b = cfg.get("broker", {})
    _safe_tree(Path(__file__).resolve().parent, untrusted)      # the core itself
    folders = [_expand(p, path.parent).resolve() for p in b.get("plugin_paths", [])]
    for folder in folders:
        if not folder.is_dir():
            raise ConfigError(f"plugin folder {folder} does not exist")
        _safe_tree(folder, untrusted)
    options = cfg.get("plugins", {})
    if not isinstance(options, dict):
        raise ConfigError(f"{path}: [plugins] must be a table")
    plugins_list = b.get("plugins", [])
    local_list = b.get("local_plugins", [])
    declared = set(plugins_list) | set(local_list) | set(options.keys())
    conf_d_plugins: list[tuple[str, dict]] = []
    if settings.conf_dir is not None and (settings.conf_dir.exists() or settings.conf_dir.is_symlink()):
        conf_d_plugins = _load_conf_dir(settings.conf_dir, untrusted, declared, path.name)
    broker = Broker(b.get("name", "host"))
    for name in plugins_list:
        register = _load_plugin_register(name, untrusted)
        register(broker, options.get(name, {}))
        broker.plugins.append((name, options.get(name, {}), sys.modules.get(register.__module__)))
    for name, opts in conf_d_plugins:
        register = _load_plugin_register(name, untrusted)
        register(broker, opts)
        broker.plugins.append((name, opts, sys.modules.get(register.__module__)))
    for name in local_list:
        if not isinstance(name, str) or not name.isidentifier():
            raise ConfigError(f"bad plugin name {name!r}")
        module = _import_local(name, folders)
        module.register(broker, options.get(name, {}))
        broker.plugins.append((name, options.get(name, {}), module))
    if settings.policy_file is not None:
        from hostbroker import policy
        bad = policy.check_confirm_handlers(broker.tool_meta)
        if bad:
            raise ConfigError(f"{settings.policy_file}: \"confirm\" for tools without an approval step "
                              f"(would refuse instead): {', '.join(bad)}; use \"deny\" or \"allow\"")
    broker.finish()
    return broker


__all__ = [
    "ConfigError",
    "ENTRY_POINT_GROUP",
    "build",
    "configure",
    "load_entry_point_module",
    "read_config",
    "safe_entry_point_spec",
]
