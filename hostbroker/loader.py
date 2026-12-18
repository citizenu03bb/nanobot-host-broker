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
    tg = cfg.get("telegram", {})
    settings.env_file = _expand(tg["env_file"]) if tg.get("env_file") else None
    settings.telegram_token_var = tg.get("token_var", "TELEGRAM_BOT_TOKEN")
    settings.telegram_chat_id = str(tg.get("chat_id", ""))
    settings.pairing_file = _expand(tg.get("pairing_file", "~/.nanobot/pairing.json"))
    settings.telegram_buttons = tg.get("buttons", False)
    if not isinstance(settings.telegram_buttons, bool):
        raise ConfigError(f"{path}: telegram.buttons must be true or false")
    return cfg, untrusted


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
    broker = Broker(b.get("name", "host"))
    for name in b.get("plugins", []):
        if not name.isidentifier():
            raise ConfigError(f"bad plugin name {name!r}")
        try:
            module = importlib.import_module(f"hostbroker.plugins.{name}")
        except ModuleNotFoundError as exc:
            if exc.name != f"hostbroker.plugins.{name}":
                raise
            raise ConfigError(f"no built-in plugin {name!r}") from exc
        module.register(broker, options.get(name, {}))
    for name in b.get("local_plugins", []):
        if not name.isidentifier():
            raise ConfigError(f"bad plugin name {name!r}")
        _import_local(name, folders).register(broker, options.get(name, {}))
    if settings.policy_file is not None:
        from hostbroker import policy
        bad = policy.check_confirm_handlers(broker.tool_meta)
        if bad:
            raise ConfigError(f"{settings.policy_file}: \"confirm\" for tools without an approval step "
                              f"(would refuse instead): {', '.join(bad)}; use \"deny\" or \"allow\"")
    broker.finish()
    return broker


__all__ = ["ConfigError", "build", "configure", "read_config"]
