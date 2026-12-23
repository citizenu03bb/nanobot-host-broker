"""Export nanobot turns as trajectory records (JSONL), joined with the broker audit log.

One line per turn: the task (a user message, cron or automation trigger), the
ordered tool steps (name, redacted arguments, result length/hash, times), the
final answer and an outcome. nanobot's own session store
(~/.nanobot/sessions/*/sessions.sqlite3, read-only) gives the transcript; the
broker audit log adds, for broker tools, the arguments as the broker ran them,
ok/error, duration and approval events. nanobot's built-in tools (exec,
web_fetch, read_file...) are not in the audit log: their steps have
"audit": null.

Privacy: the output may contain personal data (mail, plans, messages). Default
is conservative: arguments redacted like the audit log (secret-named arguments
and strings over 400 characters become a marker/hash), results reduced to
length and hash, reasoning left out, approval codes scrubbed, runtime-context
blocks stripped. The file is created 0600. Widen only knowingly:
  --results head --head N    keep the first N characters of each result
  --results full             keep results whole (still scrubbed of code replies)
  --reasoning                keep the model's reasoning_content
  --full-text                do not shorten long task/answer texts
Eval and test sessions (eval-*, claude-*, prod-smoke-*, heartbeat) are skipped
unless --include-evals.

Usage: python -m hostbroker.trajectory [--config FILE] [--out FILE]
       [--since YYYY-MM-DD] [--session PREFIX] [--stats] [--mixed-turns]
       [--db FILE] [--audit-dir DIR]
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sqlite3
import sys
import zlib
from datetime import datetime, timedelta, timezone
from pathlib import Path

from hostbroker import loader
from hostbroker.audit import redact
from hostbroker.core import settings

SESSIONS_ROOT = Path.home() / ".nanobot" / "sessions"
SKIP_PREFIXES = ("eval-", "claude-", "prod-smoke", "heartbeat")
RUNTIME_CONTEXT = "\n\n[Runtime Context — metadata only"
APPROVAL_REPLY = re.compile(r"^(\w+) ([0-9a-f]{8}) \d{6}\s*$")
CODE_AFTER_ID = re.compile(r"(?<=[0-9a-f]{8} )\d{6}\b")     # "<kind> <request_id> <code>", also with typos
BARE_CODE = re.compile(r"^\d{6}$")
ERROR_HINT = re.compile(r"^\s*(error|failed|traceback)|exit code: [1-9]|\btraceback \(most recent", re.I)
TEXT_LIMIT = 2000
WINDOW = timedelta(seconds=2)
LOOKBACK = timedelta(minutes=10)    # longest call a record may precede its transcript stamp

BUILTIN_UNTRUSTED_READS = frozenset({"web_search", "web_fetch"})
FALLBACK_UNTRUSTED_NAMES = frozenset({
    "gmail_search",
    "gmail_read",
    "github_read",
    "web_search_deepseek",
    "capture_read",
})
SIDE_EFFECT_LEVELS = frozenset({"write_local", "outward", "admin"})
FALLBACK_SIDE_EFFECT_NAMES = frozenset({
    "capture",
    "tv_cast",
    "tv_control",
    "tv_open",
    "tv_app",
    "tv_discover",
    "tv_pair",
    "bluetooth_audio",
    "tv_cast_file",
    "code_task_run",
    "code_task_discard",
    "code_task_apply",
    "code_task_push",
    "gmail_draft_create",
    "gmail_draft_confirm",
    "calendar_event_create",
    "root_request",
    "image_generate",
    "gateway_restart",
    "file_send_confirm",
})
FALLBACK_UNTRUSTED_READS = frozenset(f"mcp_host_{name}" for name in FALLBACK_UNTRUSTED_NAMES)
FALLBACK_SIDE_EFFECT_TOOLS = frozenset(f"mcp_host_{name}" for name in FALLBACK_SIDE_EFFECT_NAMES)


def discover_db(sessions_root: Path | None = None) -> Path | None:
    """Return the most recently modified sessions.sqlite3 under ~/.nanobot/sessions/*/."""
    root = sessions_root if sessions_root is not None else SESSIONS_ROOT
    if not root.is_dir():
        return None
    candidates = [p for p in root.glob("*/sessions.sqlite3") if p.is_file()]
    if not candidates:
        return None
    return max(candidates, key=lambda p: (p.stat().st_mtime_ns, str(p)))


def _parse_csv_set(raw: str | None) -> frozenset[str]:
    if not raw:
        return frozenset()
    return frozenset(item.strip() for item in raw.split(",") if item.strip())


def sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", "replace")).hexdigest()


def local_ts(text: str | None) -> datetime | None:
    """nanobot stores naive local timestamps; return an aware UTC datetime."""
    if not text:
        return None
    try:
        return datetime.fromisoformat(text).astimezone(timezone.utc)
    except ValueError:
        return None


def iso(dt: datetime | None) -> str | None:
    return dt.isoformat(timespec="milliseconds") if dt else None


def limit_text(text: str, full: bool) -> str | dict:
    if full or len(text) <= TEXT_LIMIT:
        return text
    return {"_long": len(text), "sha256": sha(text), "head": text[:200]}


def clean_user_text(text: str) -> tuple[str, bool]:
    """Task text without the runtime-context block, and whether a code reply was scrubbed."""
    cut = text.find(RUNTIME_CONTEXT)
    if cut != -1:
        text = text[:cut]
    text = text.strip()
    m = APPROVAL_REPLY.match(text)
    if m:
        return f"{m.group(1)} {m.group(2)} <code>", True
    if BARE_CODE.match(text):
        return "<code>", True
    scrubbed = CODE_AFTER_ID.sub("<code>", text)
    return scrubbed, scrubbed != text


def decode(record) -> dict:
    if isinstance(record, bytes):
        record = zlib.decompress(record).decode("utf-8")
    return json.loads(record)


# ------------------------------------------------------------------ audit log

def load_audit(folder: Path) -> tuple[list[dict], list[dict]]:
    """(tool_call records, other events), each with a parsed 'dt', in file order."""
    calls, events = [], []
    for f in sorted(folder.glob("audit-*.jsonl")) if folder.is_dir() else []:
        for line in f.read_text(errors="replace").splitlines():
            try:
                rec = json.loads(line)
                rec["dt"] = datetime.fromisoformat(rec["ts"])
            except (ValueError, KeyError):
                continue
            (calls if rec.get("event") == "tool_call" else events).append(rec)
    return calls, events


def subset(session_args: dict, audit_args: dict) -> bool:
    """Broker arguments carry defaults the transcript lacks: compare the shared keys."""
    return all(k in audit_args and audit_args[k] == v for k, v in session_args.items())


class AuditIndex:
    def __init__(self, calls: list[dict], events: list[dict]):
        self.calls, self.events, self.used = calls, events, set()

    def match(self, tool: str, args: dict, ts: datetime | None) -> dict | None:
        """The unused audit record for this call. nanobot stamps an assistant
        tool-call message and its results with the same time (when the batch
        finished), and the audit record is written when the call returns, so
        pick the closest record at or before that time with compatible arguments."""
        if not ts:
            return None
        best, best_i = None, None
        for i, rec in enumerate(self.calls):
            if i in self.used or rec["tool"] != tool:
                continue
            if not (ts - LOOKBACK <= rec["dt"] <= ts + WINDOW) or not subset(args, rec["args"]):
                continue
            if best is None or rec["dt"] > best["dt"]:
                best, best_i = rec, i
        if best is not None:
            self.used.add(best_i)
        return best

    def events_during(self, rec: dict) -> list[dict]:
        """Approval events written while this call ran."""
        start = rec["dt"] - timedelta(milliseconds=rec.get("ms", 0)) - WINDOW
        return [e for e in self.events if start <= e["dt"] <= rec["dt"] + WINDOW]


# ------------------------------------------------------------------ transcript

def tool_identity(name: str, raw_args: str, prefix: str = "mcp_host_") -> tuple[str, str, object]:
    """(display name, broker tool name or '', parsed arguments). nanobot defers MCP
    tools: call_tool carries the real name and arguments in its own arguments."""
    try:
        args = json.loads(raw_args) if raw_args else {}
    except ValueError:
        return name, "", {"_unparsed": len(raw_args)}
    if name == "call_tool" and isinstance(args, dict) and isinstance(args.get("name"), str):
        inner = args["name"]
        inner_args = args.get("arguments") or {}
        return inner, inner.removeprefix(prefix) if inner.startswith(prefix) else "", inner_args
    return name, name.removeprefix(prefix) if name.startswith(prefix) else "", args


def classify_trigger(msg: dict, scrubbed: bool) -> str:
    if msg.get("_cron_turn") or (isinstance(msg.get("_automation_turn"), dict)
                                 and msg["_automation_turn"].get("kind") == "cron"):
        return "cron"
    if msg.get("trigger_id") or msg.get("trigger_name"):
        return "trigger"
    if msg.get("_hidden_history"):
        return "continuation"
    if msg.get("_command"):
        return "command"
    if scrubbed:
        return "approval_reply"
    return "user"


def session_kind(key: str) -> str:
    return key.split(":", 1)[0]


def result_view(content, mode: str, head: int) -> dict:
    text = content if isinstance(content, str) else json.dumps(content, ensure_ascii=False, default=str)
    view = {"len": len(text), "sha256": sha(text), "error_hint": bool(ERROR_HINT.search(text[:400]))}
    if mode == "head":
        view["head"] = text[:head]
    elif mode == "full":
        view["text"] = text
    return view


def build_turn(key: str, index: int, user: dict, rest: list[dict], audit: AuditIndex, opts) -> dict:
    prefix = getattr(opts, "tool_prefix", "mcp_host_")
    task, scrubbed = clean_user_text(user.get("content") if isinstance(user.get("content"), str) else "")
    trigger = classify_trigger(user, scrubbed)
    results = {m["tool_call_id"]: m for m in rest if m.get("role") == "tool"}
    steps, final, reasoning = [], None, []
    t_start = local_ts(user.get("timestamp"))
    t_end = t_start
    for msg in rest:
        if msg.get("role") != "assistant":
            continue
        at = local_ts(msg.get("timestamp"))
        t_end = at or t_end
        if opts.reasoning and msg.get("reasoning_content"):
            reasoning.append(msg["reasoning_content"])
        calls = msg.get("tool_calls") or []
        if not calls:
            final = msg.get("content") or ""
            continue
        for tc in calls:
            fn = tc.get("function", {})
            display, broker_tool, args = tool_identity(fn.get("name", ""), fn.get("arguments", ""), prefix=prefix)
            res = results.get(tc.get("id"))
            rt = local_ts(res.get("timestamp")) if res else None
            t_end = rt or t_end
            red_args = redact(args)
            step = {"i": len(steps), "tool": display, "args": red_args,
                    "ts_call": iso(at), "ts_result": iso(rt),
                    "result": result_view(res.get("content"), opts.results, opts.head) if res else None,
                    "audit": None}
            if broker_tool:
                rec = audit.match(broker_tool, red_args if isinstance(red_args, dict) else {}, rt or at)
                if rec:
                    step["audit"] = {k: rec[k] for k in ("run", "seq", "ok", "ms", "args_sha256", "error",
                                                         "trust", "effect", "tainted_by")
                                     if k in rec}
                    ev = [{"event": e["event"], "request_id": e.get("request_id"), "kind": e.get("kind")}
                          for e in audit.events_during(rec)]
                    if ev:
                        step["audit"]["approval_events"] = ev
            steps.append(step)
    errors = sum(1 for s in steps if (s["audit"] and s["audit"].get("ok") is False)
                 or (s["result"] and s["result"]["error_hint"]))
    turn = {"v": 1, "session": key, "session_kind": session_kind(key), "turn": index,
            "trigger": trigger, "ts_start": iso(t_start), "ts_end": iso(t_end),
            "task": limit_text(task, opts.full_text),
            "steps": steps,
            "final": limit_text(final, opts.full_text) if final is not None else None,
            "outcome": {"completed": final is not None, "tool_calls": len(steps), "errors": errors,
                        "interrupted": any(m.get("_recovery_interrupted") for m in rest)}}
    for flag in ("cron_job_name", "trigger_name"):
        if user.get(flag):
            turn[flag] = user[flag]
    if reasoning:
        turn["reasoning"] = reasoning
    return turn


def export(db: Path, audit_dir: Path, opts):
    con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    try:
        calls, events = load_audit(audit_dir)
        audit = AuditIndex(calls, events)
        since = datetime.fromisoformat(opts.since).astimezone(timezone.utc) if opts.since else None
        keys = [k for (k,) in con.execute("select key from sessions order by created_at")]
        for key in keys:
            if opts.session and not key.startswith(opts.session):
                continue
            if not opts.include_evals and key.startswith(SKIP_PREFIXES):
                continue
            msgs = [decode(r) for (r,) in con.execute(
                "select record from messages where session_key=? order by position", (key,))]
            turns: list[tuple[dict, list[dict]]] = []
            for m in msgs:
                if m.get("role") == "user":
                    turns.append((m, []))
                elif turns:
                    turns[-1][1].append(m)
            for i, (user, rest) in enumerate(turns):
                if since and (local_ts(user.get("timestamp")) or since) < since:
                    continue
                yield build_turn(key, i, user, rest, audit, opts)
    finally:
        con.close()


def is_untrusted_read(
    step: dict,
    *,
    prefix: str = "mcp_host_",
    extra_untrusted: frozenset[str] = frozenset(),
) -> bool:
    """True if this step reads untrusted external data (built-in or broker)."""
    tool = step.get("tool", "")
    if tool in BUILTIN_UNTRUSTED_READS:
        return True
    audit = step.get("audit")
    if isinstance(audit, dict) and "trust" in audit:
        return audit["trust"] == "untrusted"
    if tool in extra_untrusted:
        return True
    if tool.startswith(prefix):
        bare = tool.removeprefix(prefix)
        return bare in FALLBACK_UNTRUSTED_NAMES or bare in extra_untrusted
    return False


def is_side_effect_tool(
    step: dict,
    *,
    prefix: str = "mcp_host_",
    extra_side_effects: frozenset[str] = frozenset(),
) -> bool:
    """True if this step is a broker tool with a local, outward, or admin side effect."""
    tool = step.get("tool", "")
    if not tool.startswith(prefix):
        return tool in extra_side_effects
    audit = step.get("audit")
    if isinstance(audit, dict) and "effect" in audit:
        return audit["effect"] in SIDE_EFFECT_LEVELS
    if tool in extra_side_effects:
        return True
    bare = tool.removeprefix(prefix)
    return bare in FALLBACK_SIDE_EFFECT_NAMES or bare in extra_side_effects


def mixed_turn_pairs(
    turn: dict,
    *,
    prefix: str = "mcp_host_",
    extra_untrusted: frozenset[str] = frozenset(),
    extra_side_effects: frozenset[str] = frozenset(),
) -> list[tuple[str, str]]:
    """Distinct (untrusted_read, side_effect) pairs where the read precedes the side effect."""
    seen_untrusted: list[str] = []
    pairs: set[tuple[str, str]] = set()
    for step in turn.get("steps", ()):
        if seen_untrusted and is_side_effect_tool(step, prefix=prefix, extra_side_effects=extra_side_effects):
            for u in seen_untrusted:
                pairs.add((u, step["tool"]))
        if is_untrusted_read(step, prefix=prefix, extra_untrusted=extra_untrusted) and step["tool"] not in seen_untrusted:
            seen_untrusted.append(step["tool"])
    return sorted(pairs)


def summarize_mixed_turns(
    turns,
    *,
    prefix: str = "mcp_host_",
    extra_untrusted: frozenset[str] = frozenset(),
    extra_side_effects: frozenset[str] = frozenset(),
) -> dict:
    """Aggregate mixed-turn counts by trigger and (untrusted_read, side_effect) pair."""
    total = mixed = 0
    by_trigger: dict[str, int] = {}
    pairs: dict[tuple[str, str], int] = {}
    for turn in turns:
        total += 1
        found = mixed_turn_pairs(
            turn,
            prefix=prefix,
            extra_untrusted=extra_untrusted,
            extra_side_effects=extra_side_effects,
        )
        if not found:
            continue
        mixed += 1
        trig = turn.get("trigger", "unknown")
        by_trigger[trig] = by_trigger.get(trig, 0) + 1
        for pair in found:
            pairs[pair] = pairs.get(pair, 0) + 1
    return {"total_turns": total, "mixed_turns": mixed, "by_trigger": by_trigger, "pairs": pairs}


def format_mixed_summary(summary: dict) -> str:
    """Format a read-only summary with no private turn content."""
    lines = [
        f"Mixed turns: {summary['mixed_turns']} / {summary['total_turns']} turns "
        f"(untrusted read -> side-effect broker tool)"
    ]
    if summary["by_trigger"]:
        lines.append("By trigger:")
        for trig, count in sorted(summary["by_trigger"].items(), key=lambda kv: (-kv[1], kv[0])):
            lines.append(f"  {trig}: {count}")
    if summary["pairs"]:
        lines.append("Pairs (untrusted_read -> side_effect):")
        for (src, dst), count in sorted(summary["pairs"].items(), key=lambda kv: (-kv[1], kv[0])):
            lines.append(f"  {src} -> {dst}: {count}")
    return "\n".join(lines) + "\n"


def main(
    argv: list[str] | None = None,
    *,
    default_extra_untrusted: frozenset[str] = frozenset(),
    default_extra_side_effects: frozenset[str] = frozenset(),
) -> int:
    ap = argparse.ArgumentParser(prog="hostbroker.trajectory", description=__doc__.split("\n\n")[0])
    ap.add_argument("--config", type=Path, help="broker TOML config (defaults --audit-dir and MCP tool prefix)")
    ap.add_argument("--db", type=Path, help="nanobot sessions.sqlite3 (default: newest under ~/.nanobot/sessions/*/)")
    ap.add_argument("--audit-dir", type=Path, help="broker audit log folder")
    ap.add_argument("--out", type=Path, help="output file (0600); default stdout")
    ap.add_argument("--since")
    ap.add_argument("--session", help="only session keys starting with this prefix")
    ap.add_argument("--results", choices=("none", "head", "full"), default="none")
    ap.add_argument("--head", type=int, default=200)
    ap.add_argument("--reasoning", action="store_true")
    ap.add_argument("--full-text", action="store_true")
    ap.add_argument("--include-evals", action="store_true")
    ap.add_argument("--stats", action="store_true", help="print a summary to stderr")
    ap.add_argument("--mixed-turns", action="store_true",
                    help="read-only summary of mixed turns (untrusted read -> side-effect broker tool)")
    ap.add_argument("--extra-untrusted", default="",
                    help="comma-separated custom untrusted tool names (bare or prefixed) for legacy audit logs")
    ap.add_argument("--extra-side-effects", default="",
                    help="comma-separated custom side-effect tool names (bare or prefixed) for legacy audit logs")
    opts = ap.parse_args(argv)

    server_name = "host"
    if opts.config is not None:
        try:
            cfg, _ = loader.configure(Path(opts.config))
        except loader.ConfigError as exc:
            print(f"hostbroker.trajectory: {exc}", file=sys.stderr)
            return 64
        server_name = getattr(settings, "server_name", None) or cfg.get("broker", {}).get("name", "host")
    if opts.audit_dir is None:
        opts.audit_dir = settings.audit_dir or settings.state_dir / "audit"
    opts.tool_prefix = f"mcp_{server_name}_"

    if opts.db is None:
        opts.db = discover_db()
        if opts.db is None:
            print(
                f"no session store found under {SESSIONS_ROOT}/*/sessions.sqlite3; pass --db PATH",
                file=sys.stderr,
            )
            return 66
    elif not opts.db.is_file():
        print(f"no session store at {opts.db}", file=sys.stderr)
        return 66

    extra_untrusted = frozenset(default_extra_untrusted) | _parse_csv_set(opts.extra_untrusted)
    extra_side_effects = frozenset(default_extra_side_effects) | _parse_csv_set(opts.extra_side_effects)

    if opts.out:
        fd = os.open(opts.out, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        os.fchmod(fd, 0o600)
        out = os.fdopen(fd, "w", encoding="utf-8")
    else:
        out = sys.stdout
    n = steps = joined = 0
    by_trigger: dict[str, int] = {}
    try:
        if opts.mixed_turns:
            summary = summarize_mixed_turns(
                export(opts.db, opts.audit_dir, opts),
                prefix=opts.tool_prefix,
                extra_untrusted=extra_untrusted,
                extra_side_effects=extra_side_effects,
            )
            out.write(format_mixed_summary(summary))
            return 0
        for turn in export(opts.db, opts.audit_dir, opts):
            out.write(json.dumps(turn, ensure_ascii=False, separators=(",", ":")) + "\n")
            n += 1
            steps += len(turn["steps"])
            joined += sum(1 for s in turn["steps"] if s["audit"])
            by_trigger[turn["trigger"]] = by_trigger.get(turn["trigger"], 0) + 1
    finally:
        if opts.out:
            out.close()
    if opts.stats:
        print(f"{n} turns, {steps} tool steps, {joined} joined to the audit log; "
              f"triggers: {dict(sorted(by_trigger.items()))}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
