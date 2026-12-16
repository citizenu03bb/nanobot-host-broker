"""Declarative tool-execution policy (policy.toml) and per-turn context (turn.json).

Off by default ([broker] policy_file unset). When enabled, Broker.tool()
evaluates (tool, trigger, tainted) before calling the tool:

  [defaults]
  when_clean = "allow"
  when_tainted = "allow"
  when_cron = "deny"
  when_unknown = "deny"

  [defaults.read]
  when_cron = "allow"
  when_unknown = "allow"

  [tools.gmail_draft_create]
  when_clean = "allow"
  when_tainted = "confirm"
  when_cron = "deny"
  when_unknown = "deny"

Decisions: "allow", "confirm", "deny".
Turn context (settings.turn_file) is a JSON object written outside the agent
workspace: {turn_id, session, trigger, started_at, active, tainted_by}.
A turn is valid iff active is True and time.time() - started_at <= turn_ttl_s.
When turn_file is configured and the turn is missing, inactive, or stale,
when_unknown is evaluated (fail-closed: default "deny" for outward/admin).
"""

from __future__ import annotations

import json
import time
import tomllib
from collections.abc import Iterable
from pathlib import Path

from hostbroker.core import VALID_EFFECT, settings

VALID_DECISIONS = ("allow", "confirm", "deny")
VALID_CONDITIONS = ("when_clean", "when_tainted", "when_cron", "when_unknown")

_BUILTIN_DEFAULTS: dict[str, dict[str, str]] = {
    "read": {
        "when_clean": "allow",
        "when_tainted": "allow",
        "when_cron": "allow",
        "when_unknown": "allow",
    },
    "write_local": {
        "when_clean": "allow",
        "when_tainted": "allow",
        "when_cron": "deny",
        "when_unknown": "allow",
    },
    "outward": {
        "when_clean": "allow",
        "when_tainted": "confirm",
        "when_cron": "deny",
        "when_unknown": "deny",
    },
    "admin": {
        "when_clean": "allow",
        "when_tainted": "deny",
        "when_cron": "deny",
        "when_unknown": "deny",
    },
}

_cache: tuple[Path, int, int, dict] | None = None


class PolicyError(Exception):
    """Raised when policy.toml cannot be read or fails schema validation."""


def clear_cache() -> None:
    global _cache
    _cache = None


def _validate_rule(table: dict, where: str) -> dict[str, str]:
    if not isinstance(table, dict):
        raise PolicyError(f"{where} must be a table")
    out: dict[str, str] = {}
    for key, val in table.items():
        if key not in VALID_CONDITIONS:
            raise PolicyError(f"{where}: unknown condition {key!r} (expected one of {VALID_CONDITIONS})")
        if not isinstance(val, str) or val not in VALID_DECISIONS:
            raise PolicyError(f"{where}.{key}: invalid decision {val!r} (expected one of {VALID_DECISIONS})")
        out[key] = val
    return out


def load(path: Path) -> dict:
    """Load and validate a policy.toml file (cached by path, mtime_ns, size)."""
    global _cache
    resolved = Path(path).resolve()
    try:
        st = resolved.stat()
    except OSError as exc:
        raise PolicyError(f"cannot stat {path}: {exc.strerror or exc}") from exc
    if _cache is not None and _cache[0] == resolved and _cache[1] == st.st_mtime_ns and _cache[2] == st.st_size:
        return _cache[3]

    try:
        with open(resolved, "rb") as fh:
            raw = tomllib.load(fh)
    except OSError as exc:
        raise PolicyError(f"cannot read {path}: {exc.strerror or exc}") from exc
    except tomllib.TOMLDecodeError as exc:
        raise PolicyError(f"{path}: {exc}") from exc

    unknown_top = set(raw) - {"defaults", "tools"}
    if unknown_top:
        raise PolicyError(f"{path}: unknown top-level section(s): {', '.join(sorted(unknown_top))}")

    defaults: dict[str, str] = {}
    defaults_by_effect: dict[str, dict[str, str]] = {}
    raw_defaults = raw.get("defaults", {})
    if not isinstance(raw_defaults, dict):
        raise PolicyError(f"{path}: [defaults] must be a table")
    for key, val in raw_defaults.items():
        if key in VALID_CONDITIONS:
            if not isinstance(val, str) or val not in VALID_DECISIONS:
                raise PolicyError(
                    f"{path}: [defaults].{key}: invalid decision {val!r} (expected one of {VALID_DECISIONS})"
                )
            defaults[key] = val
        elif key in VALID_EFFECT:
            defaults_by_effect[key] = _validate_rule(val, f"{path}: [defaults.{key}]")
        else:
            raise PolicyError(
                f"{path}: [defaults]: unknown key {key!r} "
                f"(expected a condition in {VALID_CONDITIONS} or an effect in {VALID_EFFECT})"
            )

    tools: dict[str, dict[str, str]] = {}
    raw_tools = raw.get("tools", {})
    if not isinstance(raw_tools, dict):
        raise PolicyError(f"{path}: [tools] must be a table")
    for tool_name, rule in raw_tools.items():
        tools[tool_name] = _validate_rule(rule, f"{path}: [tools.{tool_name}]")

    parsed = {
        "defaults": defaults,
        "defaults_by_effect": defaults_by_effect,
        "tools": tools,
    }
    _cache = (resolved, st.st_mtime_ns, st.st_size, parsed)
    return parsed


def _read_turn_status() -> tuple[dict | None, str]:
    """Read and validate settings.turn_file. Returns (turn_dict | None, reason)."""
    tf = settings.turn_file
    if tf is None:
        return None, ""
    try:
        raw_text = tf.read_text()
    except FileNotFoundError:
        return None, "turn file missing"
    except OSError as exc:
        return None, f"turn file unreadable: {exc.strerror or exc}"
    try:
        data = json.loads(raw_text)
    except ValueError:
        return None, "turn file invalid JSON"
    if not isinstance(data, dict):
        return None, "turn file invalid format"
    if data.get("active") is not True:
        return None, "turn inactive"
    turn_id = data.get("turn_id")
    if not isinstance(turn_id, str) or not turn_id.strip():
        return None, "turn_id missing"
    started_at = data.get("started_at")
    if isinstance(started_at, bool) or not isinstance(started_at, (int, float)):
        return None, "turn started_at invalid"
    age = time.time() - float(started_at)
    if age > settings.turn_ttl_s:
        return None, f"turn expired ({int(age)}s > {settings.turn_ttl_s}s)"
    raw_tainted = data.get("tainted_by", [])
    tainted_by = [x for x in raw_tainted if isinstance(x, str)] if isinstance(raw_tainted, list) else []
    trigger = data.get("trigger") if isinstance(data.get("trigger"), str) else ""
    session = data.get("session") if isinstance(data.get("session"), str) else ""
    return {
        "turn_id": turn_id,
        "session": session,
        "trigger": trigger,
        "started_at": float(started_at),
        "active": True,
        "tainted_by": tainted_by,
    }, ""


def read_turn() -> dict | None:
    """Return the active, non-stale turn dict from settings.turn_file, or None."""
    turn, _ = _read_turn_status()
    return turn


def current_trigger() -> str:
    """Return the current turn's trigger, 'unknown' if turn_file is set but invalid, or ''."""
    if settings.turn_file is None:
        return ""
    turn, _ = _read_turn_status()
    if turn is None:
        return "unknown"
    return turn["trigger"] or "unknown"


def _resolve(policy_data: dict, tool: str, effect: str, condition: str) -> str:
    rule = policy_data["tools"].get(tool)
    if rule and condition in rule:
        return rule[condition]
    eff_rule = policy_data["defaults_by_effect"].get(effect)
    if eff_rule and condition in eff_rule:
        return eff_rule[condition]
    if condition in policy_data["defaults"]:
        return policy_data["defaults"][condition]
    return _BUILTIN_DEFAULTS.get(effect, _BUILTIN_DEFAULTS["outward"])[condition]


def evaluate(tool: str, trust: str, effect: str) -> tuple[str, str]:
    """Evaluate policy for a tool call. Returns (decision, reason).

    decision is one of "allow", "confirm", "deny".
    When settings.policy_file is None, always returns ("allow", "").
    """
    if settings.policy_file is None:
        return "allow", ""
    try:
        policy_data = load(settings.policy_file)
    except PolicyError as exc:
        return "deny", f"policy error: {exc}"

    from hostbroker import taint

    if settings.turn_file is not None:
        turn, turn_err = _read_turn_status()
        if turn is None:
            condition = "when_unknown"
            context = turn_err
        elif turn["trigger"] == "cron":
            condition = "when_cron"
            context = "cron turn"
        else:
            tainted = taint.active()
            if tainted:
                condition = "when_tainted"
                context = "tainted by " + ", ".join(e["tool"] for e in tainted)
            else:
                condition = "when_clean"
                context = ""
    else:
        tainted = taint.active()
        if tainted:
            condition = "when_tainted"
            context = "tainted by " + ", ".join(e["tool"] for e in tainted)
        else:
            condition = "when_clean"
            context = ""

    decision = _resolve(policy_data, tool, effect, condition)
    if decision == "allow":
        return "allow", ""
    reason = f"{condition} ({context})" if context else condition
    return decision, reason


def check_coverage(registered_tools: Iterable[str], policy_path: Path | None = None) -> list[str]:
    """Return sorted list of registered tools missing an explicit [tools.<name>] entry."""
    path = policy_path or settings.policy_file
    if path is None:
        return sorted(set(registered_tools))
    policy_data = load(path)
    declared = set(policy_data["tools"])
    return sorted(tool for tool in set(registered_tools) if tool not in declared)
