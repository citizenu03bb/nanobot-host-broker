"""Declarative plugin metadata, option schema validation, and safe catalog discovery.

Used by the opt-in ``extensions`` plugin (Phase 2 read-only catalog and Phase 3
approval-gated configuration) without mutating live broker settings or importing
unsafe third-party entry points.
"""

from __future__ import annotations

import importlib
import importlib.metadata
import os
import re
import sys
from pathlib import Path
from typing import Any

from hostbroker import loader
from hostbroker.core import settings

NON_MANAGED_PLUGINS: frozenset[str] = frozenset({"root", "extensions", "codetask"})

# Helper modules in hostbroker/plugins/ that are not MCP plugins.
_NON_PLUGIN_MODULES: frozenset[str] = frozenset({"__init__", "codechecks"})

_SENSITIVE_SYSTEM_PATHS: tuple[Path, ...] = (
    Path("/etc"),
    Path("/usr"),
    Path("/bin"),
    Path("/sbin"),
    Path("/lib"),
    Path("/lib64"),
    Path("/boot"),
    Path("/proc"),
    Path("/sys"),
    Path("/dev"),
    Path("/root"),
)

_SENSITIVE_HOME_REL: tuple[str, ...] = (
    ".ssh",
    ".gnupg",
    ".config",
    ".local/share/keyrings",
    ".nanobot/config.json",
    ".aws",
    ".kube",
    ".netrc",
    ".env",
)

SENSITIVE_PATH_DENYLIST: tuple[str, ...] = (
    "/",
    "~",
    *(f"~/{rel}" for rel in _SENSITIVE_HOME_REL),
    *(str(p) for p in _SENSITIVE_SYSTEM_PATHS),
)

_LOOPBACK_URL_RE = re.compile(
    r"^https?://(?:127\.0\.0\.1|localhost|\[::1\])(?::([0-9]{1,5}))?(?:/[^\s]*)?$"
)

_SECRET_KEY_RE = re.compile(r"(?:token|secret|password|passwd|api_key|apikey|private_key)", re.IGNORECASE)


class ValidationError(ValueError):
    """Raised when a plugin option fails schema or path-safety validation."""


def is_sensitive_path(path: Path | str, *, untrusted: list[Path] | None = None) -> str | None:
    """Return a refusal reason if ``path`` points to a sensitive or untrusted location."""
    raw = Path(os.path.expanduser(str(path)))
    if not raw.is_absolute():
        return f"path {path!r} must be absolute"
    real = raw.resolve()
    home = Path.home().resolve()

    if real == Path("/"):
        return "root directory '/' is not allowed"
    if real == home:
        return "home directory '~' itself is not allowed"

    for sys_path in _SENSITIVE_SYSTEM_PATHS:
        sreal = sys_path.resolve()
        if real == sreal or sreal in real.parents:
            return f"system path {sys_path} is not allowed"

    for rel in _SENSITIVE_HOME_REL:
        sreal = (home / rel).resolve()
        if real == sreal or sreal in real.parents or real in sreal.parents:
            return f"sensitive path ~/{rel} is not allowed"

    untrusted_list = settings.untrusted_paths if untrusted is None else untrusted
    for bad in untrusted_list:
        breal = Path(bad).expanduser().resolve()
        if real == breal or breal in real.parents or real in breal.parents:
            return f"path {path!r} overlaps untrusted path {bad}"

    return None


def _validate_loopback_url(name: str, value: Any) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValidationError(f"option {name!r} must be a non-empty loopback URL string")
    m = _LOOPBACK_URL_RE.fullmatch(value.strip())
    if not m:
        raise ValidationError(
            f"option {name!r} must be an http(s) loopback URL (127.0.0.1, localhost, or [::1])"
        )
    if m.group(1) is not None and not (1 <= int(m.group(1)) <= 65535):
        raise ValidationError(f"option {name!r} has an invalid port number")
    return value.strip()


def _validate_config_filename(
    name: str,
    value: Any,
    spec: dict,
    *,
    config_dir: Path | None,
    untrusted: list[Path] | None,
) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValidationError(f"option {name!r} must be a non-empty filename")
    clean = value.strip()
    if "/" in clean or "\\" in clean or "\x00" in clean or clean in (".", "..") or Path(clean).name != clean:
        raise ValidationError(
            f"option {name!r} must be a plain filename inside config_dir (no slashes or '..')"
        )
    if config_dir is not None:
        root = config_dir.resolve()
        candidate = (root / clean).resolve()
        if candidate.parent != root:
            raise ValidationError(f"option {name!r} escapes config_dir")
        untrusted_list = settings.untrusted_paths if untrusted is None else untrusted
        if candidate.exists() or candidate.is_symlink():
            if not candidate.is_file():
                raise ValidationError(f"option {name!r}: {candidate} is not a regular file")
            try:
                loader._safe(candidate, untrusted_list, f"config file {clean!r}")
            except loader.ConfigError as exc:
                raise ValidationError(str(exc)) from exc
        elif spec.get("must_exist"):
            raise ValidationError(f"option {name!r}: {clean!r} does not exist in {config_dir}")
    return clean


def _validate_dir_path(name: str, value: Any, *, untrusted: list[Path] | None) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValidationError(f"option {name!r} must be a non-empty directory path string")
    clean = value.strip()
    reason = is_sensitive_path(clean, untrusted=untrusted)
    if reason:
        raise ValidationError(f"option {name!r}: {reason}")
    return clean


def validate_option(
    name: str,
    value: Any,
    spec: dict,
    *,
    config_dir: Path | None = None,
    untrusted: list[Path] | None = None,
) -> Any:
    """Validate a single option value against its declarative META schema entry."""
    opt_type = spec.get("type", "str")
    if opt_type == "str":
        if not isinstance(value, str):
            raise ValidationError(f"option {name!r} must be a string")
        if spec.get("non_empty") and not value.strip():
            raise ValidationError(f"option {name!r} must be non-empty")
        choices = spec.get("choices")
        if choices is not None and value not in choices:
            raise ValidationError(f"option {name!r} must be one of {list(choices)}")
        return value

    if opt_type == "int":
        if isinstance(value, bool) or not isinstance(value, int):
            raise ValidationError(f"option {name!r} must be an integer")
        if "min" in spec and value < spec["min"]:
            raise ValidationError(f"option {name!r} must be >= {spec['min']}")
        if "max" in spec and value > spec["max"]:
            raise ValidationError(f"option {name!r} must be <= {spec['max']}")
        return value

    if opt_type == "bool":
        if not isinstance(value, bool):
            raise ValidationError(f"option {name!r} must be a boolean")
        return value

    if opt_type == "list[str]":
        if not isinstance(value, list) or not all(isinstance(x, str) for x in value):
            raise ValidationError(f"option {name!r} must be a list of strings")
        return value

    if opt_type == "list[read_dir]":
        if not isinstance(value, list):
            raise ValidationError(f"option {name!r} must be a list of directory paths")
        return [_validate_dir_path(f"{name}[{i}]", item, untrusted=untrusted) for i, item in enumerate(value)]

    if opt_type == "table":
        if not isinstance(value, dict):
            raise ValidationError(f"option {name!r} must be a table (object)")
        return value

    if opt_type == "loopback_url":
        return _validate_loopback_url(name, value)

    if opt_type == "config_filename":
        return _validate_config_filename(name, value, spec, config_dir=config_dir, untrusted=untrusted)

    if opt_type in ("output_dir", "read_dir"):
        return _validate_dir_path(name, value, untrusted=untrusted)

    raise ValidationError(f"option {name!r} has unsupported schema type {opt_type!r}")


def validate_options(
    options: dict,
    schema: dict[str, dict],
    *,
    config_dir: Path | None = None,
    untrusted: list[Path] | None = None,
    require_required: bool = True,
) -> dict:
    """Validate an options mapping against ``META['options']``."""
    if not isinstance(options, dict):
        raise ValidationError("options must be a table (object)")
    unknown = set(options) - set(schema)
    if unknown:
        raise ValidationError(f"unknown option(s): {', '.join(sorted(unknown))}")
    validated: dict[str, Any] = {}
    for key, spec in schema.items():
        if key in options:
            validated[key] = validate_option(
                key,
                options[key],
                spec,
                config_dir=config_dir,
                untrusted=untrusted,
            )
        elif require_required and spec.get("required") and "default" not in spec:
            raise ValidationError(f"missing required option {key!r}")
    return validated


def redact_options(options: dict, meta: dict | None) -> dict:
    """Return a copy of ``options`` with sensitive values replaced by ``{'present': bool}``."""
    schema = (meta or {}).get("options") or {}
    out: dict[str, Any] = {}
    for key, val in (options or {}).items():
        spec = schema.get(key) if isinstance(schema, dict) else None
        is_sensitive = bool(isinstance(spec, dict) and spec.get("sensitive")) or bool(_SECRET_KEY_RE.search(key))
        if is_sensitive:
            out[key] = {"present": bool(val)}
        elif isinstance(val, dict):
            out[key] = redact_options(val, None)
        else:
            out[key] = val
    return out


def _read_broker_state() -> dict[str, Any]:
    """Read current config.toml and conf.d/ state without mutating core.settings."""
    cfg_plugins: list[str] = []
    cfg_local: list[str] = []
    cfg_options: dict[str, dict] = {}
    conf_d_entries: dict[str, dict[str, Any]] = {}

    if settings.config_path and settings.config_path.is_file():
        try:
            cfg = loader.read_config(settings.config_path)
            b = cfg.get("broker", {})
            cfg_plugins = list(b.get("plugins", []))
            cfg_local = list(b.get("local_plugins", []))
            opts = cfg.get("plugins", {})
            if isinstance(opts, dict):
                cfg_options = {k: v for k, v in opts.items() if isinstance(v, dict)}
        except loader.ConfigError:
            pass

    conf_dir = settings.conf_dir
    if conf_dir is not None and conf_dir.is_dir():
        try:
            loader._safe(conf_dir, settings.untrusted_paths, "conf_dir")
            for file in sorted(conf_dir.glob("*.toml")):
                if not file.is_file() or not file.stem.isidentifier():
                    continue
                try:
                    loader._safe(file, settings.untrusted_paths, "plugin config")
                    data = loader.read_config(file)
                except loader.ConfigError:
                    continue
                if isinstance(data.get("enabled"), bool):
                    opts = data.get("options", {})
                    conf_d_entries[file.stem] = {
                        "enabled": data["enabled"],
                        "options": opts if isinstance(opts, dict) else {},
                        "file": str(file),
                    }
        except loader.ConfigError:
            pass

    return {
        "cfg_plugins": cfg_plugins,
        "cfg_local": cfg_local,
        "cfg_options": cfg_options,
        "conf_d": conf_d_entries,
    }


def _run_check_prereqs(mod: Any, active_options: dict) -> list[dict]:
    fn = getattr(mod, "check_prereqs", None)
    if not callable(fn):
        return []
    try:
        res = fn(active_options)
        if isinstance(res, list):
            return res
        return [{"name": "check_prereqs", "ok": False, "detail": "invalid return type", "hint": ""}]
    except Exception as exc:  # pragma: no cover - defensive against faulty third-party plugins
        return [{"name": "check_prereqs", "ok": False, "detail": f"check failed: {exc}", "hint": ""}]


def _install_hint(meta: dict | None, source: str) -> str | None:
    if not isinstance(meta, dict):
        return None
    extra = meta.get("extra")
    if extra and source == "builtin":
        return f"pip install 'nanobot-host-broker[{extra}]'"
    if extra:
        return f"pip install '{extra}'"
    return None


def _build_entry(
    *,
    name: str,
    source: str,
    state: dict[str, Any],
    mod: Any = None,
    safe: bool = True,
    error: str | None = None,
) -> dict[str, Any]:
    cfg_plugins = state["cfg_plugins"]
    cfg_local = state["cfg_local"]
    cfg_options = state["cfg_options"]
    conf_d = state["conf_d"]

    if name in cfg_plugins or name in cfg_local:
        enabled = True
        managed_by = "config.toml"
        active_options = cfg_options.get(name, {})
    elif name in cfg_options:
        enabled = False
        managed_by = "config.toml"
        active_options = cfg_options.get(name, {})
    elif name in conf_d:
        enabled = bool(conf_d[name]["enabled"])
        managed_by = "conf.d"
        active_options = conf_d[name]["options"]
    else:
        enabled = False
        managed_by = "none"
        active_options = {}

    raw_meta = getattr(mod, "META", None) if (mod is not None and safe) else None
    meta = dict(raw_meta) if isinstance(raw_meta, dict) else None

    summary = ""
    if meta and isinstance(meta.get("summary"), str):
        summary = meta["summary"]
    elif mod is not None and safe and getattr(mod, "__doc__", None):
        summary = mod.__doc__.strip().splitlines()[0]

    prereqs = _run_check_prereqs(mod, active_options) if (mod is not None and safe) else []
    prereqs_ok = False if not safe else all(bool(p.get("ok")) for p in prereqs)

    configurable = (
        safe
        and source != "local"
        and name not in NON_MANAGED_PLUGINS
        and meta is not None
        and managed_by != "config.toml"
    )

    return {
        "name": name,
        "source": source,
        "enabled": enabled,
        "managed_by": managed_by,
        "configurable": configurable,
        "safe": safe,
        "error": error,
        "summary": summary,
        "prereqs_ok": prereqs_ok,
        "prereqs": prereqs,
        "meta": meta,
        "active_options": redact_options(active_options, meta),
        "install_hint": _install_hint(meta, source),
    }


def discover_extensions() -> dict[str, dict[str, Any]]:
    """Safely discover all built-in, entry_point, and configured local extensions.

    Third-party entry points are validated with ``loader.safe_entry_point_spec()``
    before any import occurs; unsafe or duplicate entry points are recorded with
    ``safe=False`` and are never imported.
    """
    state = _read_broker_state()
    entries: dict[str, dict[str, Any]] = {}

    # 1. Built-in plugins
    plugins_dir = Path(__file__).resolve().parent / "plugins"
    for file in sorted(plugins_dir.glob("*.py")):
        name = file.stem
        if name in _NON_PLUGIN_MODULES or not name.isidentifier():
            continue
        try:
            mod = importlib.import_module(f"hostbroker.plugins.{name}")
        except Exception as exc:
            entries[name] = _build_entry(
                name=name, source="builtin", state=state, mod=None, safe=False, error=str(exc)
            )
            continue
        entries[name] = _build_entry(name=name, source="builtin", state=state, mod=mod, safe=True)

    # 2. Entry points (opt-in catalog, validated BEFORE import)
    ep_groups: dict[str, list[Any]] = {}
    for ep in importlib.metadata.entry_points(group=loader.ENTRY_POINT_GROUP):
        ep_groups.setdefault(ep.name, []).append(ep)

    for name in sorted(ep_groups):
        if name in entries:
            continue  # built-in takes precedence
        eps = ep_groups[name]
        if len(eps) > 1:
            entries[name] = _build_entry(
                name=name,
                source="entry_point",
                state=state,
                mod=None,
                safe=False,
                error=f"duplicate entry point for plugin {name!r}",
            )
            continue
        ep = eps[0]
        try:
            mod = loader.load_entry_point_module(ep, settings.untrusted_paths)
        except loader.ConfigError as exc:
            entries[name] = _build_entry(
                name=name,
                source="entry_point",
                state=state,
                mod=None,
                safe=False,
                error=str(exc),
            )
            continue
        except Exception as exc:
            entries[name] = _build_entry(
                name=name,
                source="entry_point",
                state=state,
                mod=None,
                safe=False,
                error=f"import failed: {exc}",
            )
            continue
        entries[name] = _build_entry(name=name, source="entry_point", state=state, mod=mod, safe=True)

    # 3. Configured local_plugins (read-only)
    for name in state["cfg_local"]:
        if name in entries:
            continue
        mod = sys.modules.get(f"hostbroker_local.{name}")
        entries[name] = _build_entry(name=name, source="local", state=state, mod=mod, safe=True)

    return entries


def catalog_summary() -> list[dict[str, Any]]:
    """Compact catalog view returned by the ``extensions_catalog`` tool."""
    items = []
    for name, entry in sorted(discover_extensions().items()):
        row = {
            "name": name,
            "source": entry["source"],
            "enabled": entry["enabled"],
            "managed_by": entry["managed_by"],
            "configurable": entry["configurable"],
            "summary": entry["summary"],
            "prereqs_ok": entry["prereqs_ok"],
        }
        if not entry["safe"]:
            row["safe"] = False
            row["error"] = entry["error"]
        items.append(row)
    return items


def extension_detail(name: str) -> dict[str, Any] | None:
    """Detailed view returned by the ``extension_info`` tool, or None if unknown."""
    entries = discover_extensions()
    entry = entries.get(name)
    if entry is None:
        return None
    meta = entry["meta"] or {}
    detail: dict[str, Any] = {
        "name": entry["name"],
        "source": entry["source"],
        "enabled": entry["enabled"],
        "managed_by": entry["managed_by"],
        "configurable": entry["configurable"],
        "safe": entry["safe"],
        "summary": entry["summary"],
        "extra": meta.get("extra"),
        "install_hint": entry["install_hint"],
        "options_schema": meta.get("options", {}),
        "manual_steps": meta.get("manual_steps", []),
        "active_options": entry["active_options"],
        "prereqs_ok": entry["prereqs_ok"],
        "prereqs": entry["prereqs"],
    }
    if entry["error"]:
        detail["error"] = entry["error"]
    if entry["name"] in NON_MANAGED_PLUGINS:
        detail["non_managed_reason"] = "security-critical plugin; configure manually in config.toml"
    elif entry["source"] == "local":
        detail["non_managed_reason"] = "local plugin; read-only in catalog"
    elif entry["managed_by"] == "config.toml":
        detail["non_managed_reason"] = "managed manually in config.toml"
    elif entry["meta"] is None and entry["safe"]:
        detail["non_managed_reason"] = "plugin does not declare META schema"
    return detail


__all__ = [
    "NON_MANAGED_PLUGINS",
    "SENSITIVE_PATH_DENYLIST",
    "ValidationError",
    "catalog_summary",
    "discover_extensions",
    "extension_detail",
    "is_sensitive_path",
    "redact_options",
    "validate_option",
    "validate_options",
]
