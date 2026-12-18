"""extensions_catalog, extension_info, extension_configure_request, extension_configure_apply.

Opt-in plugin allowing the agent to inspect available broker extensions and
propose approval-gated configuration changes written atomically to ``conf.d/``.
"""

from __future__ import annotations

import copy
import difflib
import hashlib
import json
import math
import os
import re
import shutil
import sys
import tempfile
import tomllib
from datetime import datetime
from pathlib import Path
from typing import Any

from hostbroker import approvals, core, extensions_meta, loader
from hostbroker.core import fill, settings, t

_BARE_KEY_RE = re.compile(r"^[A-Za-z0-9_-]+$")
_HEADER = "# Managed by nanobot-host-broker extensions plugin"


def _toml_key(key: str) -> str:
    if _BARE_KEY_RE.fullmatch(key):
        return key
    return json.dumps(key, ensure_ascii=False)


def _toml_value(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError("TOML float must be finite")
        return repr(value)
    if isinstance(value, str):
        return json.dumps(value, ensure_ascii=False)
    if isinstance(value, list):
        return "[" + ", ".join(_toml_value(item) for item in value) + "]"
    if isinstance(value, dict):
        inner = ", ".join(f"{_toml_key(k)} = {_toml_value(v)}" for k, v in value.items())
        return "{ " + inner + " }" if inner else "{}"
    raise ValueError(f"unsupported TOML value type: {type(value).__name__}")


def _emit_table(lines: list[str], path: list[str], table: dict[str, Any]) -> None:
    scalars = [(k, v) for k, v in table.items() if not isinstance(v, dict)]
    subtables = [(k, v) for k, v in table.items() if isinstance(v, dict)]
    if path and (scalars or not subtables):
        lines.append("[" + ".".join(_toml_key(p) for p in path) + "]")
    for k, v in scalars:
        lines.append(f"{_toml_key(k)} = {_toml_value(v)}")
    for k, sub in subtables:
        if lines and lines[-1] != "":
            lines.append("")
        _emit_table(lines, [*path, k], sub)


def _dump_toml_dict(data: dict[str, Any]) -> str:
    lines: list[str] = []
    _emit_table(lines, [], data)
    return "\n".join(lines).strip() + "\n"


def dump_extension_toml(enabled: bool, options: dict[str, Any]) -> str:
    """Serialize ``conf.d/<plugin>.toml`` using stdlib only and verify round-trip."""
    if not isinstance(enabled, bool):
        raise ValueError("enabled must be a boolean")
    if not isinstance(options, dict):
        raise ValueError("options must be a dict")
    lines = [_HEADER, f"enabled = {'true' if enabled else 'false'}"]
    if options:
        lines.append("")
        _emit_table(lines, ["options"], options)
    text = "\n".join(lines) + "\n"
    tomllib.loads(text)  # verify valid TOML round-trip
    return text


def _atomic_write_private(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(path.parent, 0o700)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        os.chmod(tmp_path, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, path)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise


def _run_list_tools(config_path: Path) -> tuple[bool, str]:
    rc, out, err = core.run(
        [sys.executable, "-m", "hostbroker", "--config", str(config_path), "--list-tools"],
        timeout=30,
    )
    if rc == 0:
        return True, out.strip()
    return False, (err or out or f"exit {rc}").strip()


def _dry_run_config(plugin_name: str, toml_text: str) -> tuple[bool, str]:
    """Validate candidate ``conf.d/<plugin_name>.toml`` in an isolated subprocess.

    Never mutates live ``core.settings`` or ``policy._cache``.
    """
    if settings.config_path is None or not settings.config_path.is_file():
        return False, "broker config_path is not set"
    orig_cfg = copy.deepcopy(loader.read_config(settings.config_path))
    orig_dir = settings.config_path.parent

    with tempfile.TemporaryDirectory(prefix="hostbroker-dryrun-") as tmp_dir_str:
        tmp_dir = Path(tmp_dir_str)
        os.chmod(tmp_dir, 0o700)
        tmp_conf_d = tmp_dir / "conf.d"
        tmp_conf_d.mkdir(mode=0o700)

        if settings.conf_dir is not None and settings.conf_dir.is_dir():
            for existing in sorted(settings.conf_dir.glob("*.toml")):
                if existing.name == f"{plugin_name}.toml" or not existing.is_file():
                    continue
                dest = tmp_conf_d / existing.name
                dest.write_bytes(existing.read_bytes())
                os.chmod(dest, 0o600)

        candidate = tmp_conf_d / f"{plugin_name}.toml"
        candidate.write_text(toml_text, encoding="utf-8")
        os.chmod(candidate, 0o600)

        b = orig_cfg.setdefault("broker", {})
        if isinstance(b.get("policy_file"), str) and b["policy_file"].strip():
            b["policy_file"] = str(loader._expand(b["policy_file"], orig_dir).resolve())
        if isinstance(b.get("plugin_paths"), list):
            b["plugin_paths"] = [
                str(loader._expand(str(p), orig_dir).resolve()) for p in b["plugin_paths"]
            ]
        b["conf_dir"] = str(tmp_conf_d)

        tmp_cfg = tmp_dir / "config.toml"
        tmp_cfg.write_text(_dump_toml_dict(orig_cfg), encoding="utf-8")
        os.chmod(tmp_cfg, 0o600)

        return _run_list_tools(tmp_cfg)


def _file_sha256(path: Path) -> tuple[str, str]:
    if not path.is_file():
        return "", ""
    text = path.read_text(encoding="utf-8")
    return text, hashlib.sha256(text.encode("utf-8")).hexdigest()


def _systemd_user_available() -> bool:
    return (
        shutil.which("systemd-run") is not None
        and Path(f"/run/user/{os.getuid()}/bus").exists()
    )


def register(broker, options: dict) -> None:
    auto_restart = bool((options or {}).get("auto_restart", False))

    @broker.tool(trust="trusted", effect="read")
    def extensions_catalog() -> str:
        """List available broker extensions, their status, source, and prerequisites.

        Returns JSON with each extension's name, source (builtin/entry_point/local),
        enabled flag, managed_by (config.toml/conf.d/none), configurable flag,
        summary, and prereqs_ok. Call extension_info(name) for full option schema
        and host setup instructions.
        """
        payload = {
            "conf_dir_configured": settings.conf_dir is not None,
            "extensions": extensions_meta.catalog_summary(),
        }
        return json.dumps(payload, indent=2)

    @broker.tool(trust="trusted", effect="read")
    def extension_info(name: str) -> str:
        """Inspect one broker extension: option schema, redacted options, and prerequisites.

        Returns JSON with options_schema, active_options (sensitive values redacted),
        manual_steps, optional pip install hint, and detailed check_prereqs() results.
        """
        clean = (name or "").strip()
        if not clean or not clean.isidentifier():
            return json.dumps({"error": f"invalid extension name {name!r}"}, indent=2)
        detail = extensions_meta.extension_detail(clean)
        if detail is None:
            return json.dumps({"error": f"unknown extension {clean!r}"}, indent=2)
        return json.dumps(detail, indent=2)

    @broker.tool(trust="trusted", effect="admin")
    def extension_configure_request(
        name: str,
        enabled: bool = True,
        options: dict | None = None,
    ) -> str:
        """Request {owner}'s approval to enable, disable, or reconfigure an extension in conf.d/.

        Validates options against the extension's META schema, runs an isolated
        dry-run check, and sends the exact diff to {owner} on Telegram for
        one-time-code approval (extension -> extension_configure_apply).
        Never manages root, extensions, codetask, local_plugins, or plugins
        already declared in config.toml.
        """
        if settings.conf_dir is None:
            return "Refused: [broker] conf_dir is not configured in config.toml."
        clean = (name or "").strip()
        if not clean or not clean.isidentifier():
            return f"Refused: invalid extension name {name!r}."
        if clean in extensions_meta.NON_MANAGED_PLUGINS:
            return (
                f"Refused: {clean!r} is a security-critical plugin and cannot be "
                f"configured via chat; edit config.toml manually on the host."
            )
        if not isinstance(enabled, bool):
            return "Refused: 'enabled' must be a boolean."
        opts = {} if options is None else options
        if not isinstance(opts, dict):
            return "Refused: 'options' must be a JSON object (table)."

        entries = extensions_meta.discover_extensions()
        entry = entries.get(clean)
        if entry is None:
            return f"Refused: unknown extension {clean!r}."
        if entry["source"] == "local":
            return f"Refused: {clean!r} is a local plugin and is read-only."
        if not entry["safe"]:
            return f"Refused: extension {clean!r} failed safety check ({entry['error']})."
        if entry["managed_by"] == "config.toml":
            return (
                f"Refused: extension {clean!r} is already declared in config.toml; "
                f"edit config.toml manually on the host."
            )
        meta = entry["meta"]
        if not isinstance(meta, dict):
            return f"Refused: extension {clean!r} does not declare a META schema."

        schema = meta.get("options") or {}
        try:
            validated = extensions_meta.validate_options(
                opts,
                schema,
                config_dir=settings.config_dir,
                untrusted=settings.untrusted_paths,
                require_required=enabled,
            )
            toml_text = dump_extension_toml(enabled, validated)
        except (extensions_meta.ValidationError, ValueError) as exc:
            return f"Refused: {exc}"

        ok, detail = _dry_run_config(clean, toml_text)
        if not ok:
            return f"Refused: dry-run validation failed for {clean!r}: {core.cap(detail, 800)}"

        target = settings.conf_dir / f"{clean}.toml"
        old_text, old_sha = _file_sha256(target)
        if old_text == toml_text:
            return f"No changes: conf.d/{clean}.toml already matches the requested configuration."

        diff_lines = list(
            difflib.unified_diff(
                old_text.splitlines(),
                toml_text.splitlines(),
                fromfile=f"conf.d/{clean}.toml (before)",
                tofile=f"conf.d/{clean}.toml (after)",
                lineterm="",
            )
        )
        diff_preview = core.cap("\n".join(diff_lines), 1500)
        verb_en = "enable/configure" if enabled else "disable"
        verb_fr = "activer/configurer" if enabled else "désactiver"
        op_en = "update" if old_sha else "create"
        op_fr = "mise à jour" if old_sha else "création"

        what = fill(t(
            en=f"{{agent}} wants to {verb_en} extension \"{clean}\" ({op_en} conf.d/{clean}.toml):\n{diff_preview}",
            fr=f"{{agent}} veut {verb_fr} l'extension « {clean} » ({op_fr} conf.d/{clean}.toml) :\n{diff_preview}",
        ))
        payload = {
            "name": clean,
            "enabled": enabled,
            "toml_text": toml_text,
            "expected_sha256": old_sha,
        }
        try:
            rid = approvals.request("extension", payload, f"{verb_en} extension {clean}", what)
        except approvals.ApprovalError as exc:
            return f"Error: {exc}"
        return approvals.sent_note(
            "extension", rid, "extension_configure_apply", "apply this extension configuration"
        )

    @broker.tool(trust="trusted", effect="admin")
    def extension_configure_apply(request_id: str, code: str) -> str:
        """Apply an approved extension configuration to conf.d/ using {owner}'s one-time code.

        Verifies SHA-256 integrity (TOCTOU protection), backs up any previous
        file, writes conf.d/<name>.toml atomically, re-validates via subprocess
        --list-tools (rolling back on error), and schedules a gateway restart
        when auto_restart is enabled and systemd --user is available.
        """
        if settings.conf_dir is None:
            return "Refused: [broker] conf_dir is not configured in config.toml."
        try:
            payload = approvals.check("extension", request_id, code)
        except approvals.ApprovalError as exc:
            return f"Refused: {exc}"

        name = str(payload["name"])
        enabled = bool(payload["enabled"])
        toml_text = str(payload["toml_text"])
        expected_sha = str(payload["expected_sha256"])
        target = settings.conf_dir / f"{name}.toml"

        with core.write_lock():
            if settings.conf_dir.exists():
                try:
                    loader._safe(settings.conf_dir, settings.untrusted_paths, "conf_dir")
                except loader.ConfigError as exc:
                    return f"Refused: {exc}"
            cur_text, cur_sha = _file_sha256(target)
            if cur_sha != expected_sha:
                return (
                    f"Refused: conf.d/{name}.toml changed since approval was requested "
                    f"(SHA-256 mismatch); please submit a new request."
                )

            if cur_sha:
                backup_dir = settings.state_dir / "conf-backups"
                backup_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
                backup_file = backup_dir / f"{datetime.now():%Y%m%d-%H%M%S}-{name}.toml"
                _atomic_write_private(backup_file, cur_text)

            _atomic_write_private(target, toml_text)

            ok, detail = _run_list_tools(settings.config_path)
            if not ok:
                # Roll back to previous state
                if cur_sha:
                    _atomic_write_private(target, cur_text)
                else:
                    target.unlink(missing_ok=True)
                return (
                    f"Error: post-write validation failed and changes were rolled back: "
                    f"{core.cap(detail, 800)}"
                )

        if auto_restart and _systemd_user_available():
            from hostbroker.plugins import gateway

            restart_msg = gateway.schedule_restart(
                f"extension {name} {'enabled' if enabled else 'disabled'}"
            )
            return f"Saved conf.d/{name}.toml. {restart_msg}"

        return (
            f"Saved conf.d/{name}.toml ({'enabled' if enabled else 'disabled'}). "
            f"Restart the gateway to activate the updated tools."
        )

    broker.approval_kind("extension", "extension_configure_apply")
