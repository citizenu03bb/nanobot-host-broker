"""LOCAL PATCH turn-context: publish turn metadata for nanobot-host-broker policy.

Writes turn state JSON (0600, outside the agent workspace). Format v2:

  {"v": 2,
   "turns":    {turn_id: {turn_id, session, trigger, started_at, active,
                          tainted_by, [ended_at]}},
   "sessions": {session_key: {"tainted_by": {tool: last_ts}, "cleared_at": ts}}}

Several turns can run at once (one per session), so every turn has its own
record, and the turn running in this task is held in a ContextVar. MCP tool
calls carry it as request _meta {"nanobot_turn_id": ...} (see mcp_meta()), so
the broker evaluates each call against the turn that made it, not whichever
turn started last. Subagent tasks copy the ContextVar, so their reads and
calls count for the turn (and session) that spawned them.

Native untrusted reads (UNTRUSTED_NATIVE_TOOLS) taint both the turn and its
session: the read text stays in the session history after the turn ends, so
the broker keeps the session tainted for [broker] taint_window_s after the
last read. "/new" clears the session's taint (cleared_at).

Installed by `python -m hostbroker.turn_patch --apply` into
nanobot/agent/turn_context.py.
"""

from __future__ import annotations

import fcntl
import json
import os
import re
import tempfile
import threading
import time
import uuid
from contextlib import contextmanager, suppress
from contextvars import ContextVar
from pathlib import Path
from typing import Any, Iterator, Mapping

DEFAULT_TURN_FILE = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local" / "state") / "nanobot-host-broker" / "turn.json"
# Native tools whose result is text from outside the owner's control. read_session
# and search_sessions return other sessions' history, which may hold such text.
UNTRUSTED_NATIVE_TOOLS = frozenset({"web_fetch", "web_search", "read_session", "search_sessions"})
META_KEY = "nanobot_turn_id"
STATE_VERSION = 2

ENDED_KEEP_S = 3600          # keep ended turns this long (late subagent reads still find their session)
STALE_ACTIVE_S = 6 * 3600    # an "active" turn this old belonged to a crashed gateway
SESSION_KEEP_S = 7 * 86400   # forget a session's taint record after a week of silence
MAX_TURNS = 200

_RUNTIME_CONTEXT = "\n\n[Runtime Context — metadata only"
_APPROVAL_REPLY = re.compile(r"^[\w-]+ [0-9a-f]{8} \d{6}\s*$")
_CODE_AFTER_ID = re.compile(r"(?<=[0-9a-f]{8} )\d{6}\b")
_BARE_CODE = re.compile(r"^\d{6}$")
_RESET_COMMANDS = frozenset({"/new"})

_LOCK = threading.Lock()
_CURRENT: ContextVar[tuple[str, str] | None] = ContextVar("nanobot_turn_context", default=None)


def turn_file() -> Path:
    """Return the turn state file path (overridable via NANOBOT_TURN_FILE)."""
    raw = os.environ.get("NANOBOT_TURN_FILE")
    return Path(raw).expanduser() if raw else DEFAULT_TURN_FILE


def current() -> tuple[str, str] | None:
    """(turn_id, session_key) of the turn running in this task, or None."""
    return _CURRENT.get()


def mcp_meta() -> dict[str, str] | None:
    """Request _meta for an MCP tool call made by the current turn."""
    cur = _CURRENT.get()
    return {META_KEY: cur[0]} if cur else None


@contextmanager
def _locked() -> Iterator[Path]:
    """Thread lock + flock on turn.lock: the CLI agent may run beside the gateway."""
    path = turn_file()
    parent = path.parent
    parent.mkdir(parents=True, exist_ok=True)
    with suppress(OSError):
        os.chmod(parent, 0o700)
    with _LOCK, open(parent / "turn.lock", "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            yield path
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)


def _empty() -> dict[str, Any]:
    return {"v": STATE_VERSION, "turns": {}, "sessions": {}}


def _read_state(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return _empty()
    if (not isinstance(data, dict) or data.get("v") != STATE_VERSION
            or not isinstance(data.get("turns"), dict) or not isinstance(data.get("sessions"), dict)):
        return _empty()  # v1 (single turn) or garbage: start over
    return data


def _write_state(path: Path, payload: Mapping[str, Any]) -> None:
    raw = (json.dumps(payload, ensure_ascii=False, sort_keys=False) + "\n").encode("utf-8")
    fd, tmp_name = tempfile.mkstemp(prefix=".turn.", suffix=".tmp", dir=str(path.parent))
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "wb") as handle:
            handle.write(raw)
        os.replace(tmp_name, path)
    except Exception:
        with suppress(OSError):
            os.unlink(tmp_name)
        raise


def _num(value: Any) -> float:
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else 0.0


def _prune(data: dict[str, Any], now: float) -> None:
    turns = data["turns"]
    for tid, rec in list(turns.items()):
        if not isinstance(rec, dict):
            del turns[tid]
        elif rec.get("active"):
            if now - _num(rec.get("started_at")) > STALE_ACTIVE_S:
                del turns[tid]
        elif now - _num(rec.get("ended_at") or rec.get("started_at")) > ENDED_KEEP_S:
            del turns[tid]
    if len(turns) > MAX_TURNS:
        oldest = sorted(turns, key=lambda k: _num(turns[k].get("started_at")))
        for tid in oldest[: len(turns) - MAX_TURNS]:
            del turns[tid]
    sessions = data["sessions"]
    for key, rec in list(sessions.items()):
        if not isinstance(rec, dict):
            del sessions[key]
            continue
        taints = rec.get("tainted_by") if isinstance(rec.get("tainted_by"), dict) else {}
        stamps = [_num(v) for v in taints.values()] + [_num(rec.get("cleared_at"))]
        if now - max(stamps) > SESSION_KEEP_S:
            del sessions[key]


def _msg_attr(msg: Any, name: str, default: Any = None) -> Any:
    if isinstance(msg, Mapping):
        return msg.get(name, default)
    return getattr(msg, name, default)


def _user_text(content: str) -> str:
    cut = content.find(_RUNTIME_CONTEXT)
    return (content[:cut] if cut != -1 else content).strip()


def _is_approval_reply(content: str) -> bool:
    if not content:
        return False
    text = _user_text(content)
    if not text:
        return False
    return bool(
        _APPROVAL_REPLY.match(text)
        or _BARE_CODE.match(text)
        or _CODE_AFTER_ID.search(text)
    )


def classify_trigger(msg: Any, session_key: str = "") -> str:
    """Classify the actor/origin of a turn: cron, trigger, system, approval_reply, or user."""
    meta = _msg_attr(msg, "metadata")
    if not isinstance(meta, Mapping):
        meta = msg if isinstance(msg, Mapping) else {}

    automation = meta.get("_automation_turn")
    automation_kind = automation.get("kind") if isinstance(automation, Mapping) else None

    sender_id = str(_msg_attr(msg, "sender_id", "") or "")
    channel = str(_msg_attr(msg, "channel", "") or "")
    input_role = _msg_attr(msg, "input_role", None)
    is_user_input = _msg_attr(msg, "is_user_input", None)
    content = _msg_attr(msg, "content", "")
    content_str = content if isinstance(content, str) else ""

    if (
        meta.get("_cron_trigger")
        or meta.get("_cron_turn")
        or automation_kind == "cron"
        or sender_id == "cron"
        or session_key.startswith("cron:")
    ):
        return "cron"

    if (
        meta.get("_local_trigger")
        or meta.get("trigger_id")
        or meta.get("trigger_name")
        or automation_kind in ("trigger", "local_trigger")
    ):
        return "trigger"

    if channel == "system" or input_role == "system" or is_user_input is False:
        return "system"

    if _is_approval_reply(content_str):
        return "approval_reply"

    return "user"


def _is_reset(msg: Any, trigger: str) -> bool:
    if trigger != "user":
        return False
    content = _msg_attr(msg, "content", "")
    if not isinstance(content, str):
        return False
    words = _user_text(content).split()
    return bool(words) and words[0].lower() in _RESET_COMMANDS


def begin_turn(msg: Any, session_key: str) -> str:
    """Record the start of a turn and make it current in this task. Returns its turn_id."""
    turn_id = uuid.uuid4().hex[:12]
    session_key = session_key or ""
    _CURRENT.set((turn_id, session_key))
    try:
        trigger = classify_trigger(msg, session_key)
        now = time.time()
        with _locked() as path:
            data = _read_state(path)
            _prune(data, now)
            if session_key and _is_reset(msg, trigger):
                data["sessions"][session_key] = {"tainted_by": {}, "cleared_at": now}
            data["turns"][turn_id] = {
                "turn_id": turn_id,
                "session": session_key,
                "trigger": trigger,
                "started_at": now,
                "active": True,
                "tainted_by": [],
            }
            _write_state(path, data)
    except Exception:
        pass
    return turn_id


def note_tool(tool_name: str) -> None:
    """Record a successful untrusted native read on the current turn and its session."""
    if tool_name not in UNTRUSTED_NATIVE_TOOLS:
        return
    cur = _CURRENT.get()
    if cur is None:
        return
    turn_id, session_key = cur
    try:
        now = time.time()
        with _locked() as path:
            data = _read_state(path)
            rec = data["turns"].get(turn_id)
            if isinstance(rec, dict):
                tainted = list(rec.get("tainted_by") or [])
                if tool_name not in tainted:
                    tainted.append(tool_name)
                rec["tainted_by"] = tainted
            if session_key:
                srec = data["sessions"].setdefault(session_key, {"tainted_by": {}, "cleared_at": 0})
                if not isinstance(srec.get("tainted_by"), dict):
                    srec["tainted_by"] = {}
                srec["tainted_by"][tool_name] = now
            _write_state(path, data)
    except Exception:
        pass


def end_turn(turn_id: str) -> None:
    """Mark the turn inactive (its record stays ENDED_KEEP_S for late subagent reads)."""
    if not turn_id:
        return
    try:
        with _locked() as path:
            data = _read_state(path)
            rec = data["turns"].get(turn_id)
            if not isinstance(rec, dict):
                return
            rec["active"] = False
            rec["ended_at"] = time.time()
            _write_state(path, data)
    except Exception:
        pass


@contextmanager
def track_turn(msg: Any, session_key: str) -> Iterator[str]:
    """Context manager wrapping a turn with begin_turn / end_turn."""
    token = _CURRENT.set(None)
    turn_id = begin_turn(msg, session_key)
    try:
        yield turn_id
    finally:
        end_turn(turn_id)
        _CURRENT.reset(token)
