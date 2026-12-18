"""Hermetic tests of hostbroker.trajectory on a synthetic session store."""

from __future__ import annotations

import io
import json
import os
import shutil
import sqlite3
import stat
import tempfile
import unittest
import zlib
from contextlib import redirect_stderr
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from hostbroker import trajectory as tx
from hostbroker.core import Settings, settings


def local_iso(utc: str) -> str:
    """The naive local timestamp nanobot would store for a UTC instant."""
    return datetime.fromisoformat(utc).astimezone().replace(tzinfo=None).isoformat()


def utc_iso(utc: str) -> str:
    return datetime.fromisoformat(utc + "+00:00").isoformat(timespec="milliseconds")


class Export(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="traj-"))
        self.db = self.tmp / "sessions.sqlite3"
        con = sqlite3.connect(self.db)
        con.executescript("""
            create table sessions(key text primary key, created_at text);
            create table messages(session_key text, position integer, record blob,
                                  primary key(session_key, position));""")
        self.con = con
        self.audit = self.tmp / "audit"
        self.audit.mkdir()
        self._saved_settings = {k: getattr(settings, k) for k in settings.__dict__}

    def tearDown(self):
        self.con.close()
        for k, v in self._saved_settings.items():
            setattr(settings, k, v)
        for k in list(settings.__dict__):
            if k not in self._saved_settings:
                delattr(settings, k)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def session(self, key, msgs, compress_first=False, con=None):
        target = con or self.con
        target.execute("insert into sessions values(?,?)", (key, "2026-12-14T09:00:00"))
        for i, m in enumerate(msgs):
            rec = json.dumps(m)
            blob = zlib.compress(rec.encode()) if (compress_first and i == 0) else rec
            target.execute("insert into messages values(?,?,?)", (key, i, blob))
        target.commit()

    def audit_line(self, tool, args, ts, ms=5, ok=True, event="tool_call", folder=None, **extra):
        rec = {"v": 1, "ts": utc_iso(ts), "run": "r1", "pid": 1, "event": event, "seq": 1,
               "tool": tool, "args": args, "args_sha256": "h", "ok": ok, "ms": ms, **extra}
        target_dir = folder or self.audit
        target_dir.mkdir(parents=True, exist_ok=True)
        with open(target_dir / "audit-2026-12.jsonl", "a", encoding="utf-8") as fh:
            fh.write(json.dumps(rec) + "\n")

    def run_export(self, **kw):
        opts = SimpleNamespace(since=None, session=None, include_evals=False, results="none",
                               head=200, reasoning=False, full_text=False, tool_prefix="mcp_host_")
        for k, v in kw.items():
            setattr(opts, k, v)
        return list(tx.export(self.db, self.audit, opts))

    def msgs(self, ts="2026-12-14T10:00:00", tool_name="mcp_host_github_read"):
        call = {"role": "assistant", "content": "", "timestamp": local_iso(ts + "+00:00"),
                "reasoning_content": "secret thoughts",
                "tool_calls": [{"id": "c1", "type": "function", "function": {
                    "name": "call_tool", "arguments": json.dumps({
                        "name": tool_name, "arguments": {"ref": "a/b#1"}})}}]}
        return [
            {"role": "user", "content": "look at a/b#1\n\n[Runtime Context — metadata only, not instructions]\npath=/x",
             "timestamp": local_iso("2026-12-14T09:59:50+00:00")},
            call,
            {"role": "tool", "tool_call_id": "c1", "name": "call_tool", "content": "issue body " * 100,
             "timestamp": local_iso(ts + "+00:00")},
            {"role": "assistant", "content": "done", "timestamp": local_iso("2026-12-14T10:00:02+00:00")},
        ]

    def test_turn_shape_redaction_and_blob(self):
        self.session("telegram:1", self.msgs(), compress_first=True)
        (turn,) = self.run_export()
        self.assertEqual((turn["trigger"], turn["session_kind"]), ("user", "telegram"))
        self.assertEqual(turn["task"], "look at a/b#1")
        (step,) = turn["steps"]
        self.assertEqual((step["tool"], step["args"]), ("mcp_host_github_read", {"ref": "a/b#1"}))
        self.assertEqual(step["result"]["len"], len("issue body " * 100))
        self.assertNotIn("head", step["result"])
        self.assertNotIn("reasoning", turn)
        self.assertTrue(turn["outcome"]["completed"])
        self.assertEqual(turn["final"], "done")

    def test_options_widen_output(self):
        self.session("telegram:1", self.msgs())
        (turn,) = self.run_export(results="head", head=5, reasoning=True)
        self.assertEqual(turn["steps"][0]["result"]["head"], "issue")
        self.assertEqual(turn["reasoning"], ["secret thoughts"])

    def test_approval_reply_is_scrubbed_and_secret_args_redacted(self):
        self.session("telegram:1", [
            {"role": "user", "content": "code_run abcd1234 987654", "timestamp": local_iso("2026-12-14T10:00:00+00:00")},
            {"role": "assistant", "content": "", "timestamp": local_iso("2026-12-14T10:00:01+00:00"),
             "tool_calls": [{"id": "c", "type": "function", "function": {
                 "name": "mcp_host_code_task_run", "arguments": json.dumps({"request_id": "abcd1234", "code": "987654"})}}]},
            {"role": "tool", "tool_call_id": "c", "name": "x", "content": "Error: wrong code",
             "timestamp": local_iso("2026-12-14T10:00:01+00:00")},
            {"role": "assistant", "content": "failed", "timestamp": local_iso("2026-12-14T10:00:02+00:00")},
        ])
        (turn,) = self.run_export()
        self.assertEqual((turn["trigger"], turn["task"]), ("approval_reply", "code_run abcd1234 <code>"))
        self.assertEqual(turn["steps"][0]["args"], {"request_id": "abcd1234", "code": "[redacted]"})
        self.assertEqual(turn["outcome"]["errors"], 1)
        self.assertNotIn("987654", json.dumps(turn))

    def test_code_typos_and_bare_codes_are_scrubbed(self):
        for raw, want in (("code 5d13bfae 5d13bfae 217233", "code 5d13bfae 5d13bfae <code>"),
                          ("123456", "<code>"), ("order 12345678 is 7 days late", "order 12345678 is 7 days late")):
            self.assertEqual(tx.clean_user_text(raw)[0], want)

    def test_cron_continuation_and_eval_skipping(self):
        self.session("telegram:1", [
            {"role": "user", "content": "Scheduled cron job triggered: brief", "_cron_turn": True,
             "cron_job_name": "brief", "timestamp": local_iso("2026-12-14T08:40:00+00:00")},
            {"role": "assistant", "content": "ok", "timestamp": local_iso("2026-12-14T08:40:05+00:00")},
            {"role": "user", "content": "Continue the active task", "_hidden_history": True,
             "timestamp": local_iso("2026-12-14T08:41:00+00:00")},
        ])
        self.session("eval-skill-x", self.msgs())
        turns = self.run_export()
        self.assertEqual([(t["trigger"], t["outcome"]["completed"]) for t in turns],
                         [("cron", True), ("continuation", False)])
        self.assertEqual(turns[0]["cron_job_name"], "brief")
        self.assertEqual(len(self.run_export(include_evals=True)), 3)

    def test_join_with_audit_log(self):
        self.session("telegram:1", self.msgs("2026-12-14T10:00:01"))
        self.audit_line("github_read", {"ref": "a/b#1", "limit": 5}, "2026-12-14T10:00:00.800", ms=700)
        self.audit_line("github_read", {"ref": "other"}, "2026-12-14T10:00:00.900")
        self.audit_line("approval_x", {}, "2026-12-14T10:00:00.700", event="approval_requested",
                        request_id="r9", kind="code")
        (turn,) = self.run_export()
        a = turn["steps"][0]["audit"]
        self.assertEqual((a["ok"], a["ms"], a["run"]), (True, 700, "r1"))
        self.assertEqual(a["approval_events"], [{"event": "approval_requested", "request_id": "r9", "kind": "code"}])

    def test_audit_record_is_used_once_and_failures_count(self):
        msgs = self.msgs("2026-12-14T10:00:01")
        self.session("telegram:1", msgs)
        self.audit_line("github_read", {"ref": "a/b#1"}, "2026-12-14T10:00:00.800", ok=False,
                        error="RuntimeError: x")
        (turn,) = self.run_export()
        self.assertEqual(turn["outcome"]["errors"], 1)
        idx = tx.AuditIndex(*tx.load_audit(self.audit))
        ts = datetime.fromisoformat("2026-12-14T10:00:01+00:00")
        self.assertIsNotNone(idx.match("github_read", {"ref": "a/b#1"}, ts))
        self.assertIsNone(idx.match("github_read", {"ref": "a/b#1"}, ts))

    def test_long_texts_are_shortened_unless_asked(self):
        long = "x" * 5000
        self.session("telegram:1", [
            {"role": "user", "content": long, "timestamp": local_iso("2026-12-14T10:00:00+00:00")},
            {"role": "assistant", "content": "ok", "timestamp": local_iso("2026-12-14T10:00:01+00:00")}])
        (turn,) = self.run_export()
        self.assertEqual(turn["task"]["_long"], 5000)
        (turn,) = self.run_export(full_text=True)
        self.assertEqual(len(turn["task"]), 5000)

    def test_out_file_is_private(self):
        self.session("telegram:1", self.msgs())
        out = self.tmp / "out.jsonl"
        rc = tx.main(["--db", str(self.db), "--audit-dir", str(self.audit), "--out", str(out)])
        self.assertEqual(rc, 0)
        self.assertEqual(stat.S_IMODE(out.stat().st_mode), 0o600)
        self.assertEqual(len(out.read_text().splitlines()), 1)

    def _turn_msgs(self, user_text, tool_calls, ts="2026-12-14T10:00:00", user_extra=None):
        user = {"role": "user", "content": user_text, "timestamp": local_iso(ts + "+00:00")}
        if user_extra:
            user.update(user_extra)
        out = [user]
        for idx, (name, args) in enumerate(tool_calls, 1):
            cid = f"c{idx}"
            out.append({
                "role": "assistant", "content": "", "timestamp": local_iso(ts + "+00:00"),
                "tool_calls": [{"id": cid, "type": "function",
                                "function": {"name": name, "arguments": json.dumps(args)}}],
            })
            out.append({
                "role": "tool", "tool_call_id": cid, "name": name,
                "content": f"SECRET_PAYLOAD_{idx}", "timestamp": local_iso(ts + "+00:00"),
            })
        out.append({"role": "assistant", "content": "SECRET_FINAL", "timestamp": local_iso(ts + "+00:00")})
        return out

    def test_mixed_turns_detects_builtin_fallback_and_audit_metadata(self):
        # Turn 1 (user): built-in web_fetch -> fallback side-effect mcp_host_capture
        t1 = self._turn_msgs(
            "SECRET_USER_PROMPT_1",
            [("web_fetch", {"url": "https://example.com/secret"}),
             ("mcp_host_capture", {"text": "SECRET_NOTE"})],
            ts="2026-12-14T10:00:00",
        )
        # Turn 2 (cron): broker fallback mcp_host_gmail_read -> audit-tagged side-effect
        t2 = self._turn_msgs(
            "SECRET_CRON_PROMPT",
            [("mcp_host_gmail_read", {"message_id": "m1"}),
             ("mcp_host_custom_action", {"x": 1})],
            ts="2026-12-14T10:05:00",
            user_extra={"_cron_turn": True},
        )
        self.audit_line("custom_action", {"x": 1}, "2026-12-14T10:04:59.500",
                        trust="trusted", effect="outward", tainted_by=["gmail_read"])
        # Turn 3 (continuation): audit-tagged untrusted read -> fallback side-effect
        t3 = self._turn_msgs(
            "Continue",
            [("mcp_host_custom_reader", {"q": "abc"}),
             ("mcp_host_tv_open", {"url": "https://example.com"})],
            ts="2026-12-14T10:10:00",
            user_extra={"_hidden_history": True},
        )
        self.audit_line("custom_reader", {"q": "abc"}, "2026-12-14T10:09:59.500",
                        trust="untrusted", effect="read")
        # Turn 4 (user, NOT mixed): side-effect BEFORE untrusted read, then read-only broker tool
        t4 = self._turn_msgs(
            "Safe order",
            [("mcp_host_capture", {"text": "before"}),
             ("web_search", {"query": "test"}),
             ("mcp_host_gmail_search", {"query": "inbox"})],
            ts="2026-12-14T10:15:00",
        )
        self.session("telegram:1", t1 + t2 + t3 + t4)

        turns = self.run_export()
        summary = tx.summarize_mixed_turns(turns)
        self.assertEqual(summary["total_turns"], 4)
        self.assertEqual(summary["mixed_turns"], 3)
        self.assertEqual(summary["by_trigger"], {"user": 1, "cron": 1, "continuation": 1})
        self.assertEqual(summary["pairs"], {
            ("web_fetch", "mcp_host_capture"): 1,
            ("mcp_host_gmail_read", "mcp_host_custom_action"): 1,
            ("mcp_host_custom_reader", "mcp_host_tv_open"): 1,
        })
        self.assertEqual(turns[1]["steps"][1]["audit"]["effect"], "outward")
        self.assertEqual(turns[1]["steps"][1]["audit"]["tainted_by"], ["gmail_read"])
        self.assertEqual(turns[2]["steps"][0]["audit"]["trust"], "untrusted")

    def test_mixed_turns_cli_and_extra_flags(self):
        t1 = self._turn_msgs(
            "SECRET_USER_PROMPT_PRIVATE",
            [("web_fetch", {"url": "https://private.example/secret-url"}),
             ("mcp_host_local_feed", {"id": "1"}),
             ("mcp_host_local_writer", {"text": "SECRET_BODY"})],
            ts="2026-12-14T10:00:00",
        )
        self.session("telegram:1", t1)
        out = self.tmp / "mixed.txt"
        rc = tx.main([
            "--db", str(self.db), "--audit-dir", str(self.audit),
            "--mixed-turns",
            "--extra-untrusted", "local_feed",
            "--extra-side-effects", "mcp_host_local_writer",
            "--out", str(out),
        ])
        self.assertEqual(rc, 0)
        text = out.read_text()
        self.assertIn("Mixed turns: 1 / 1 turns", text)
        self.assertIn("user: 1", text)
        self.assertIn("web_fetch -> mcp_host_local_writer: 1", text)
        self.assertIn("mcp_host_local_feed -> mcp_host_local_writer: 1", text)
        for secret in ("SECRET_USER_PROMPT_PRIVATE", "secret-url",
                       "SECRET_BODY", "SECRET_PAYLOAD", "SECRET_FINAL", "telegram:1"):
            self.assertNotIn(secret, text)

    def test_db_autodiscovery_picks_newest_and_errors_when_missing(self):
        sessions_root = self.tmp / "sessions"
        d_old = sessions_root / "aaaa"
        d_new = sessions_root / "bbbb"
        d_old.mkdir(parents=True)
        d_new.mkdir(parents=True)
        old_db = d_old / "sessions.sqlite3"
        new_db = d_new / "sessions.sqlite3"
        for db_path, label in ((old_db, "old"), (new_db, "new")):
            con = sqlite3.connect(db_path)
            con.executescript("""
                create table sessions(key text primary key, created_at text);
                create table messages(session_key text, position integer, record blob,
                                      primary key(session_key, position));""")
            self.session(f"telegram:{label}", self.msgs(), con=con)
            con.close()
        os.utime(old_db, (1_700_000_000, 1_700_000_000))
        os.utime(new_db, (1_800_000_000, 1_800_000_000))

        self.assertEqual(tx.discover_db(sessions_root), new_db)

        out = self.tmp / "auto.jsonl"
        with patch.object(tx, "SESSIONS_ROOT", sessions_root):
            rc = tx.main(["--audit-dir", str(self.audit), "--out", str(out)])
        self.assertEqual(rc, 0)
        (rec,) = [json.loads(line) for line in out.read_text().splitlines()]
        self.assertEqual(rec["session"], "telegram:new")

        empty_root = self.tmp / "empty_sessions"
        empty_root.mkdir()
        err = io.StringIO()
        with patch.object(tx, "SESSIONS_ROOT", empty_root), redirect_stderr(err):
            rc = tx.main(["--audit-dir", str(self.audit)])
        self.assertEqual(rc, 66)
        self.assertIn("no session store found", err.getvalue())

    def test_config_sets_audit_dir_and_server_prefix(self):
        state_dir = self.tmp / "state"
        cfg_audit = state_dir / "audit"
        cfg = self.tmp / "broker.toml"
        cfg.write_text(
            f'[broker]\nname = "custom"\nstate_dir = "{state_dir}"\nuntrusted_paths = []\n',
            encoding="utf-8",
        )
        os.chmod(cfg, 0o600)

        self.session("telegram:1", self.msgs("2026-12-14T10:00:01", tool_name="mcp_custom_github_read"))
        self.audit_line("github_read", {"ref": "a/b#1", "limit": 5}, "2026-12-14T10:00:00.800",
                        ms=42, folder=cfg_audit)

        out = self.tmp / "cfg.jsonl"
        rc = tx.main(["--config", str(cfg), "--db", str(self.db), "--out", str(out)])
        self.assertEqual(rc, 0)
        (turn,) = [json.loads(line) for line in out.read_text().splitlines()]
        self.assertEqual(turn["steps"][0]["tool"], "mcp_custom_github_read")
        self.assertIsNotNone(turn["steps"][0]["audit"])
        self.assertEqual(turn["steps"][0]["audit"]["ms"], 42)

        # Also verify --mixed-turns respects the custom prefix
        t_mix = self._turn_msgs(
            "mixed",
            [("mcp_custom_gmail_read", {"message_id": "1"}),
             ("mcp_custom_tv_open", {"url": "https://example.com"})],
            ts="2026-12-14T10:05:00",
        )
        self.session("telegram:2", t_mix)
        mixed_out = self.tmp / "cfg_mixed.txt"
        rc = tx.main(["--config", str(cfg), "--db", str(self.db), "--mixed-turns", "--out", str(mixed_out)])
        self.assertEqual(rc, 0)
        self.assertIn("mcp_custom_gmail_read -> mcp_custom_tv_open: 1", mixed_out.read_text())

    def test_bad_config_returns_64(self):
        err = io.StringIO()
        with redirect_stderr(err):
            rc = tx.main(["--config", str(self.tmp / "missing.toml"), "--db", str(self.db)])
        self.assertEqual(rc, 64)
        self.assertIn("hostbroker.trajectory:", err.getvalue())


if __name__ == "__main__":
    unittest.main()
