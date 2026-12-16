"""Append-only audit log of every tool call and approval event.

Off by default; [broker] audit = true turns it on. One JSON object per line in
<state_dir>/audit/audit-YYYY-MM.jsonl (folder 0700, files 0600, never rotated
away or deleted by the broker). The log answers "what did the agent ask this
broker to do, with what, and what happened" without trusting the agent's own
transcript, and its records join to that transcript by tool name, arguments
hash and time, so a trajectory dataset (task, tool calls, results, outcome)
can be derived later without changing the broker again.

A call record (event "tool_call"):
  v, ts (UTC, ms), run (one id per broker process), seq (per process), pid,
  tool, args (redacted), args_sha256 (of the redacted form), ok, error
  (exception type and message, when ok is false), ms, result_len,
  result_sha256 and, when [broker] audit_preview > 0, result_head.
Approval events ("approval_requested", "approval_granted",
"approval_wrong_code", "approval_cancelled", "approval_refused") carry kind
and request_id, never the code.

Redaction: arguments named like a secret (code, token, password, stdin, ...)
become "[redacted]"; any string over 400 characters (mail bodies, file
contents) is replaced by its length and SHA-256. Results are never stored,
only their length and hash, unless audit_preview asks for a short head.
A failure to write the log never fails the tool and never prints to stdout
(stdout is the MCP channel).
"""

from __future__ import annotations

import fcntl
import functools
import hashlib
import inspect
import json
import os
import re
import sys
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

from hostbroker import taint
from hostbroker.core import CURRENT_TURN, settings

LONG_STRING = 400
MAX_DEPTH = 6
RUN_ID = uuid.uuid4().hex[:12]

_SECRET_NAME = re.compile(
    r"^(code|otp|totp|password|passwd|pwd|token|secret|api_?key|authorization|cookie|stdin)$"
    r"|(_token|_secret|_password|_key)$", re.I)

_seq = 0
_warned = False


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", "replace")).hexdigest()


def redact(value, name: str = "", depth: int = 0):
    """A JSON-safe copy of a tool argument with secrets and bulk text removed."""
    if name and _SECRET_NAME.search(name):
        return "[redacted]"
    if depth > MAX_DEPTH:
        return "[too deep]"
    if isinstance(value, str):
        if len(value) > LONG_STRING:
            return {"_long": len(value), "sha256": _sha(value)}
        return value
    if isinstance(value, dict):
        return {str(k): redact(v, str(k), depth + 1) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [redact(v, "", depth + 1) for v in value]
    if value is None or isinstance(value, (bool, int, float)):
        return value
    return redact(str(value), "", depth + 1)


def audit_dir() -> Path:
    return settings.audit_dir or settings.state_dir / "audit"


def _path(now: datetime) -> Path:
    return audit_dir() / f"audit-{now:%Y-%m}.jsonl"


def _write(record: dict) -> None:
    global _warned
    try:
        now = datetime.now(timezone.utc)
        folder = audit_dir()
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        line = json.dumps({"v": 1, "ts": now.isoformat(timespec="milliseconds"), "run": RUN_ID,
                           "pid": os.getpid(), **record},
                          ensure_ascii=False, separators=(",", ":"), default=str) + "\n"
        fd = os.open(_path(now), os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            os.write(fd, line.encode("utf-8"))
        finally:
            os.close(fd)
    except Exception as exc:  # noqa: BLE001 - auditing must never break a tool
        if not _warned:
            _warned = True
            print(f"hostbroker: audit log not written: {exc}", file=sys.stderr)


def event(name: str, **fields) -> None:
    """Record a non-call event (approvals). Does nothing when the log is off."""
    if settings.audit:
        _write({"event": name, **{k: redact(v, k) for k, v in fields.items()}})


def _result_fields(out) -> dict:
    text = out if isinstance(out, str) else json.dumps(out, default=str, ensure_ascii=False)
    fields = {"result_len": len(text), "result_sha256": _sha(text)}
    if settings.audit_preview > 0:
        fields["result_head"] = text[:settings.audit_preview]
    return fields


def _args(fn, a, kw) -> dict:
    try:
        bound = inspect.signature(fn).bind_partial(*a, **kw)
        raw = dict(bound.arguments)
    except TypeError:
        raw = {"_args": list(a), **kw}
    return {k: redact(v, k) for k, v in raw.items()}


def _record(tool: str, args: dict, t0: float, out=None, exc: BaseException | None = None,
            *, trust: str = "trusted", effect: str = "read",
            tainted_by: list[str] | None = None) -> None:
    global _seq
    _seq += 1
    rec = {"event": "tool_call", "seq": _seq, "tool": tool, "trust": trust, "effect": effect,
           "args": args,
           "args_sha256": _sha(json.dumps(args, sort_keys=True, ensure_ascii=False, default=str)),
           "ok": exc is None, "ms": int((time.monotonic() - t0) * 1000)}
    if tainted_by:
        rec["tainted_by"] = tainted_by
    turn_id = CURRENT_TURN.get()
    if turn_id:
        rec["turn_id"] = turn_id
    if exc is not None:
        rec["error"] = f"{type(exc).__name__}: {str(exc)[:300]}"
    else:
        rec.update(_result_fields(out))
    _write(rec)


def wrap(name: str, fn, *, trust: str = "trusted", effect: str = "read"):
    """fn with every call recorded; fn unchanged when the log is off. Keeps the
    signature and name, so the tool schema the agent sees does not change."""
    if not settings.audit:
        return fn
    if inspect.iscoroutinefunction(fn):
        @functools.wraps(fn)
        async def awrapper(*a, **kw):
            t0 = time.monotonic()
            args = _args(fn, a, kw)
            tainted_by = [e["tool"] for e in taint.active()]
            try:
                out = await fn(*a, **kw)
            except BaseException as exc:
                _record(name, args, t0, exc=exc, trust=trust, effect=effect, tainted_by=tainted_by)
                raise
            _record(name, args, t0, out=out, trust=trust, effect=effect, tainted_by=tainted_by)
            return out
        return awrapper

    @functools.wraps(fn)
    def wrapper(*a, **kw):
        t0 = time.monotonic()
        args = _args(fn, a, kw)
        tainted_by = [e["tool"] for e in taint.active()]
        try:
            out = fn(*a, **kw)
        except BaseException as exc:
            _record(name, args, t0, exc=exc, trust=trust, effect=effect, tainted_by=tainted_by)
            raise
        _record(name, args, t0, out=out, trust=trust, effect=effect, tainted_by=tainted_by)
        return out
    return wrapper
