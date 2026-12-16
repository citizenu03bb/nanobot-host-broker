"""Rolling taint window tracking recent untrusted external reads.

Off by default ([broker] taint_window_s = 0). When enabled, tools declared with
trust="untrusted" record their name and timestamp in <state_dir>/taint.json
(mode 0600, serialized with taint.lock). audit.py tags subsequent calls with
tainted_by, approvals.py adds a contextual warning on Telegram approval cards,
and outward tools like gmail_draft_create can step up to approval while tainted.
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


def mark(tool: str) -> None:
    """Record a recent untrusted read. No-op when taint_window_s <= 0."""
    window = settings.taint_window_s
    if window <= 0:
        return
    _mark_locked(tool, window)


@_serialized
def _mark_locked(tool: str, window: int) -> None:
    now = time.time()
    entries, _ = _load_valid(now, window)
    entries = [e for e in entries if e["tool"] != tool]
    entries.append({"tool": tool, "ts": now})
    core.write_json(_file(), entries)


def active() -> list[dict]:
    """Return active untrusted sources within taint_window_s, newest first."""
    window = settings.taint_window_s
    if window <= 0:
        return []
    return _active_locked(window)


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
