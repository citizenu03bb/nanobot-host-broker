"""Audit log: records, redaction, approval events, no change to tool schemas.
Run: python -m unittest discover -s tests"""

from __future__ import annotations

import asyncio
import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from hostbroker import approvals, audit, core  # noqa: E402
from hostbroker.core import Broker, settings  # noqa: E402


def call(broker, tool: str, **args):
    res = asyncio.run(broker.mcp.call_tool(tool, args))
    if isinstance(res, tuple):
        res = res[1]
    return res["result"] if isinstance(res, dict) else res[0].text


class AuditCase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="hostbroker-audit-"))
        os.chmod(self.tmp, 0o700)
        self.saved = (settings.state_dir, settings.audit, settings.audit_dir,
                      settings.audit_preview, settings.telegram_buttons)
        settings.state_dir = self.tmp / "state"
        settings.audit, settings.audit_dir, settings.audit_preview = True, None, 0
        audit._seq = 0
        self._send = core.telegram_send
        core.telegram_send = lambda text, buttons=None, monospace="": None

    def tearDown(self):
        core.telegram_send = self._send
        (settings.state_dir, settings.audit, settings.audit_dir,
         settings.audit_preview, settings.telegram_buttons) = self.saved
        subprocess.run(["rm", "-rf", str(self.tmp)], check=False)

    def records(self) -> list[dict]:
        files = sorted((settings.state_dir / "audit").glob("audit-*.jsonl"))
        return [json.loads(ln) for f in files for ln in f.read_text().splitlines()]

    def broker(self) -> Broker:
        b = Broker()

        @b.tool()
        def echo(text: str, code: str = "", count: int = 1) -> str:
            """Echo."""
            if text == "boom":
                raise RuntimeError("exploded")
            return f"echo {text}"

        return b


class Calls(AuditCase):
    def test_call_is_recorded(self):
        b = self.broker()
        self.assertEqual(call(b, "echo", text="hi", count=2), "echo hi")
        (rec,) = self.records()
        self.assertEqual(rec["event"], "tool_call")
        self.assertEqual(rec["tool"], "echo")
        self.assertEqual(rec["args"], {"text": "hi", "code": "[redacted]", "count": 2})
        self.assertTrue(rec["ok"])
        self.assertEqual(rec["result_len"], len("echo hi"))
        self.assertEqual(len(rec["result_sha256"]), 64)
        self.assertNotIn("result_head", rec)
        self.assertEqual((rec["v"], rec["seq"], rec["run"]), (1, 1, audit.RUN_ID))
        self.assertTrue(rec["ts"].endswith("+00:00"))

    def test_secrets_and_bulk_text_are_not_stored(self):
        b = self.broker()
        call(b, "echo", text="x" * 1000, code="123456")
        raw = (settings.state_dir / "audit").glob("*.jsonl").__next__().read_text()
        self.assertNotIn("123456", raw)
        self.assertNotIn("xxxxxxxxxx", raw)
        (rec,) = self.records()
        self.assertEqual(rec["args"]["code"], "[redacted]")
        self.assertEqual(rec["args"]["text"]["_long"], 1000)

    def test_failure_is_recorded_and_still_raised(self):
        b = self.broker()
        with self.assertRaises(Exception):
            call(b, "echo", text="boom")
        (rec,) = self.records()
        self.assertFalse(rec["ok"])
        self.assertIn("RuntimeError: exploded", rec["error"])
        self.assertNotIn("result_len", rec)

    def test_preview_is_opt_in_and_capped(self):
        settings.audit_preview = 4
        call(self.broker(), "echo", text="hello")
        self.assertEqual(self.records()[0]["result_head"], "echo")

    def test_files_are_private_and_append_only_per_month(self):
        b = self.broker()
        call(b, "echo", text="a")
        call(b, "echo", text="b")
        (f,) = (settings.state_dir / "audit").glob("audit-*.jsonl")
        self.assertEqual(stat.S_IMODE(f.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(f.parent.stat().st_mode), 0o700)
        self.assertEqual([r["seq"] for r in self.records()], [1, 2])

    def test_off_by_default_writes_nothing(self):
        settings.audit = False
        b = self.broker()
        call(b, "echo", text="hi")
        self.assertFalse((settings.state_dir / "audit").exists())

    def test_tool_schema_is_unchanged_by_the_log(self):
        def schema(on: bool):
            settings.audit = on
            return {t.name: (t.description, t.inputSchema)
                    for t in asyncio.run(self.broker().mcp.list_tools())}
        self.assertEqual(schema(True), schema(False))

    def test_unwritable_log_does_not_break_the_tool(self):
        settings.audit_dir = Path("/proc/nope/audit")
        audit._warned = True  # keep the test quiet
        self.assertEqual(call(self.broker(), "echo", text="hi"), "echo hi")


class Approvals(AuditCase):
    def test_stored_hash_needs_the_in_memory_key(self):
        import hashlib
        from unittest.mock import patch
        rid = approvals.request("code", {"x": 1}, "run the thing", "what")
        stored = core.read_json(settings.state_dir / "approvals.json", {})[rid]
        self.assertNotIn(stored["hash"], {hashlib.sha256(f"{stored['salt']}:{g:06d}".encode()).hexdigest()
                                          for g in range(10**6)})
        with patch.object(approvals, "_KEY_ID", "restarted"):
            self.assertNotIn(rid, approvals.pending())
            with self.assertRaisesRegex(approvals.ApprovalError, "unknown or expired"):
                approvals.check("code", rid, "000000")

    def test_lifecycle_events_never_hold_the_code(self):
        rid = approvals.request("code", {"x": 1}, "run the thing", "what")
        with self.assertRaises(approvals.ApprovalError):
            approvals.check("code", rid, "000000")
        code = None
        # find the real code through the stored hash
        data = core.read_json(settings.state_dir / "approvals.json", {})
        for guess in range(10**6):
            if approvals._hash(data[rid]["salt"], f"{guess:06d}") == data[rid]["hash"]:
                code = f"{guess:06d}"
                break
        self.assertEqual(approvals.check("code", rid, code), {"x": 1})
        rid2 = approvals.request("code", {}, "second", "what")
        approvals.cancel(rid2)
        events = [(r["event"], r["request_id"]) for r in self.records()]
        self.assertEqual(events, [("approval_requested", rid), ("approval_wrong_code", rid),
                                  ("approval_granted", rid), ("approval_requested", rid2),
                                  ("approval_refused", rid2)])
        raw = "".join(f.read_text() for f in (settings.state_dir / "audit").glob("*.jsonl"))
        self.assertNotIn(code, raw)


if __name__ == "__main__":
    unittest.main()
