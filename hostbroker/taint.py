"""Rolling taint window tracking recent untrusted external reads.

Tools declared with trust="untrusted" record their name and timestamp in
<state_dir>/taint.json (mode 0600, serialized with taint.lock). audit.py tags
subsequent calls with tainted_by, approvals.py adds a contextual warning on
Telegram approval cards, and outward tools like gmail_draft_create can step up
to approval while tainted.

Without [broker] turn_file: one global rolling window of taint_window_s
seconds after any untrusted read (0: off).

With turn_file: a read taints the calling turn, and its session for
taint_window_s seconds after the read (0: the turn only). The read text stays
in the session's history after the turn ends, so a later "ok, send it" turn
of the same session is still tainted; other sessions are not. The gateway's
"/new" sets the session's cleared_at, which drops older session taint.
"""

from __future__ import annotations

import fcntl
import functools
import time
from pathlib import Path

from hostbroker import core
from hostbroker.core import settings, t


def _file() -> Path:
    return settings.state_dir / "taint.json"


def _serialized(fn):
    """Serialize taint state across concurrent MCP processes."""
    @functools.wraps(fn)
    def locked(*args, **kwargs):
        settings.state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        with (settings.state_dir / "taint.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            try:
                return fn(*args, **kwargs)
            finally:
                fcntl.flock(lock, fcntl.LOCK_UN)
    return locked


def _load_valid(now: float, window: int) -> tuple[list[dict], bool]:
    raw = core.read_json(_file(), [])
    if not isinstance(raw, list):
        return [], bool(raw)
    valid: list[dict] = []
    changed = False
    for item in raw:
        if (isinstance(item, dict) and isinstance(item.get("tool"), str)
                and isinstance(item.get("ts"), (int, float))
                and not isinstance(item.get("ts"), bool)):
            if now - float(item["ts"]) < window:
                valid.append({"tool": item["tool"], "ts": float(item["ts"])})
            else:
                changed = True
        else:
            changed = True
    return valid, changed


def _load_turn_entries(now: float) -> tuple[list[dict], bool]:
    """Turn-mode entries young enough to still matter (by turn or by session)."""
    raw = core.read_json(_file(), [])
    if not isinstance(raw, list):
        return [], bool(raw)
    keep_s = max(settings.taint_window_s, settings.turn_ttl_s)
    valid: list[dict] = []
    changed = False
    for item in raw:
        ts = item.get("ts") if isinstance(item, dict) else None
        if (isinstance(item, dict) and isinstance(item.get("tool"), str)
                and isinstance(ts, (int, float)) and not isinstance(ts, bool)
                and isinstance(item.get("turn_id"), str)
                and now - float(ts) < keep_s):
            session = item.get("session") if isinstance(item.get("session"), str) else ""
            valid.append({"tool": item["tool"], "ts": float(ts),
                          "turn_id": item["turn_id"], "session": session})
        else:
            changed = True
    return valid, changed


def mark(tool: str) -> None:
    """Record a recent untrusted read.

    When settings.turn_file is configured, records taint on the calling turn
    and its session (no-op if the turn is unknown). Otherwise uses the rolling
    taint_window_s (no-op when taint_window_s <= 0).
    """
    if settings.turn_file is not None:
        from hostbroker import policy
        turn = policy.lookup_turn()
        if turn is None:
            return
        _mark_turn_locked(tool, turn["turn_id"], turn["session"])
        return
    window = settings.taint_window_s
    if window <= 0:
        return
    _mark_locked(tool, window)


@_serialized
def _mark_turn_locked(tool: str, turn_id: str, session: str) -> None:
    now = time.time()
    entries, _ = _load_turn_entries(now)
    entries = [e for e in entries if not (e["tool"] == tool and e["turn_id"] == turn_id)]
    entries.append({"tool": tool, "ts": now, "turn_id": turn_id, "session": session})
    core.write_json(_file(), entries)


@_serialized
def _mark_locked(tool: str, window: int) -> None:
    now = time.time()
    entries, _ = _load_valid(now, window)
    entries = [e for e in entries if e["tool"] != tool]
    entries.append({"tool": tool, "ts": now})
    core.write_json(_file(), entries)


def active() -> list[dict]:
    """Return active untrusted sources, newest first.

    When settings.turn_file is configured and the calling turn is active and
    fresh, merges that turn's reads and its session's reads within
    taint_window_s (gateway-native and broker-marked). Otherwise uses the
    rolling taint_window_s.
    """
    if settings.turn_file is not None:
        from hostbroker import policy
        turn = policy.read_turn()
        if turn is None:
            return []
        return _active_turn_locked(turn)
    window = settings.taint_window_s
    if window <= 0:
        return []
    return _active_locked(window)


@_serialized
def _active_turn_locked(turn: dict) -> list[dict]:
    now = time.time()
    turn_id, session = turn["turn_id"], turn.get("session", "")
    window = settings.taint_window_s
    cleared_at = float(turn.get("cleared_at") or 0)

    def session_hit(ts: float) -> bool:
        return bool(session) and now - ts < window and ts > cleared_at

    by_tool: dict[str, float] = {}

    def add(tool_name: str, ts: float) -> None:
        if ts > by_tool.get(tool_name, float("-inf")):
            by_tool[tool_name] = ts

    path = _file()
    if path.exists():
        entries, changed = _load_turn_entries(now)
        if changed:
            core.write_json(path, entries)
        for e in entries:
            if e["turn_id"] == turn_id or (e["session"] == session and session_hit(e["ts"])):
                add(e["tool"], e["ts"])
    for tool_name in turn.get("tainted_by", []):
        add(tool_name, float(turn["started_at"]))
    for tool_name, ts in (turn.get("session_taint") or {}).items():
        if session_hit(float(ts)):
            add(tool_name, float(ts))
    ordered = sorted(by_tool.items(), key=lambda kv: (-kv[1], kv[0]))
    return [{"tool": name, "age_s": max(0, int(now - ts))} for name, ts in ordered]


@_serialized
def _active_locked(window: int) -> list[dict]:
    path = _file()
    if not path.exists():
        return []
    now = time.time()
    entries, changed = _load_valid(now, window)
    if changed:
        core.write_json(path, entries)
    entries.sort(key=lambda e: e["ts"], reverse=True)
    return [{"tool": e["tool"], "age_s": max(0, int(now - e["ts"]))} for e in entries]


def summary_line() -> str:
    """Short localized warning line for Telegram approval cards, or '' if clean."""
    entries = active()
    if not entries:
        return ""
    if settings.language == "fr":
        items = ", ".join(f"{e['tool']} (il y a {e['age_s']} s)" for e in entries)
    else:
        items = ", ".join(f"{e['tool']} ({e['age_s']}s ago)" for e in entries)
    return t(en=f"⚠️ Recent external read: {items}",
             fr=f"⚠️ Lecture externe récente : {items}")


@_serialized
def clear() -> None:
    """Clear taint state (primarily for tests)."""
    _file().unlink(missing_ok=True)
