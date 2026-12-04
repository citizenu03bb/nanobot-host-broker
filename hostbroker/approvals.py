"""One-time approval codes sent to the owner on Telegram, shared by every gated tool.

request() stores a pending request (the code only as a salted hash) and sends
the owner the code together with its request_id and the exact reply to type,
so a code pasted into any chat with the agent can be matched to its request
even when the request came from another session. pending() lists open
requests (never the code); check() validates a code once and returns the
stored payload.
"""

from __future__ import annotations

import hashlib
import hmac
import secrets
import time
from pathlib import Path

from hostbroker import core
from hostbroker.core import fill, settings, t

TTL_S = 2 * 3600
MAX_ATTEMPTS = 3


class ApprovalError(ValueError):
    pass


def _file() -> Path:
    return settings.state_dir / "approvals.json"


def _load() -> dict:
    data = core.read_json(_file(), {})
    return {k: v for k, v in data.items() if v.get("expires", 0) > time.time()}


def _hash(salt: str, code: str) -> str:
    return hashlib.sha256(f"{salt}:{code}".encode()).hexdigest()


def request(kind: str, payload: dict, summary: str, what: str, send=None) -> str:
    """Create a request and send the owner its code. Returns the request_id.

    summary: short English excerpt shown by pending(). what: the description of
    the action that opens the message, in the owner's language (core.t).
    send: the function that delivers the message (default: core.telegram_send).
    """
    send = send or core.telegram_send
    rid = secrets.token_hex(4)
    code = f"{secrets.randbelow(10**6):06d}"
    salt = secrets.token_hex(8)
    data = _load()
    data[rid] = {"kind": kind, "payload": payload, "summary": summary[:300],
                 "salt": salt, "hash": _hash(salt, code), "created": time.time(),
                 "expires": time.time() + TTL_S, "attempts": 0}
    core.write_json(_file(), data)
    try:
        template = fill(t(
            en=("@WHAT@\n\nIf you agree, reply to {agent} (in any chat):\n@REPLY@\n\n"
                "Valid for 2 hours, once. Otherwise, ignore this message."),
            fr=("@WHAT@\n\nSi tu es d'accord, réponds à {agent} (dans n'importe quelle conversation) :\n"
                "@REPLY@\n\nValable 2 h, une seule fois. Sinon, ignore ce message.")))
        send(template.replace("@REPLY@", f"{kind} {rid} {code}").replace("@WHAT@", what))
    except Exception as exc:  # noqa: BLE001 - report any delivery failure to the agent
        data.pop(rid, None)
        core.write_json(_file(), data)
        raise ApprovalError(fill("could not send the approval code to {owner}") + f": {exc}") from exc
    return rid


def pending(kind: str = "") -> str:
    rows = []
    for rid, v in sorted(_load().items(), key=lambda kv: kv[1].get("created", 0)):
        if kind and v["kind"] != kind:
            continue
        mins = int((v["expires"] - time.time()) / 60)
        rows.append(f"- {v['kind']} request_id={rid} (expires in {mins} min): {v['summary']}")
    return "\n".join(rows) or "no pending approval request"


def check(kind: str, request_id: str, code: str) -> dict:
    """Validate a code once; returns the payload and deletes the request."""
    request_id = (request_id or "").strip()
    data = _load()
    req = data.get(request_id)
    if not req or req["kind"] != kind:
        raise ApprovalError(f"unknown or expired {kind} request_id: call approval_pending, "
                            f"or request it again")
    req["attempts"] = req.get("attempts", 0) + 1
    if req["attempts"] > MAX_ATTEMPTS:
        data.pop(request_id, None)
        core.write_json(_file(), data)
        raise ApprovalError("too many wrong codes: this request is cancelled")
    if not hmac.compare_digest(req["hash"], _hash(req["salt"], (code or "").strip())):
        core.write_json(_file(), data)
        raise ApprovalError(fill("wrong code: ask {owner} for the code sent on Telegram"))
    data.pop(request_id, None)
    core.write_json(_file(), data)
    return req["payload"]


def peek(kind: str, request_id: str) -> dict | None:
    req = _load().get(request_id)
    return req["payload"] if req and req["kind"] == kind else None
