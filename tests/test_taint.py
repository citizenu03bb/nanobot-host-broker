"""Taint tracking, trust/effect metadata, loader validation, approvals warning, and gmail_drafts step-up.
Run: python -m unittest discover -s tests"""

from __future__ import annotations

import asyncio
import json
import os
import re
import stat
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from hostbroker import approvals, audit, core, taint  # noqa: E402
from hostbroker.core import Broker, settings  # noqa: E402
from hostbroker.google import gmail, gwrite  # noqa: E402
from hostbroker.loader import ConfigError, build, configure  # noqa: E402


def call(broker, tool: str, **args):
    res = asyncio.run(broker.mcp.call_tool(tool, args))
    if isinstance(res, tuple):
        res = res[1]
    return res["result"] if isinstance(res, dict) else res[0].text


class TaintBase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="hostbroker-taint-"))
        os.chmod(self.tmp, 0o700)
        self.saved = (
            settings.state_dir,
            settings.config_dir,
            settings.audit,
            settings.audit_dir,
            settings.audit_preview,
            settings.taint_window_s,
            settings.language,
            settings.owner,
            settings.agent,
            settings.telegram_buttons,
        )
        settings.state_dir = self.tmp / "state"
        settings.config_dir = self.tmp / "config"
        settings.audit = True
        settings.audit_dir = None
        settings.audit_preview = 0
        settings.taint_window_s = 300
        settings.language = "en"
        settings.owner = "Alex"
        settings.agent = "nanobot"
        settings.telegram_buttons = False
        audit._seq = 0
        self.sent: list[str] = []
        self._orig_send = core.telegram_send
        core.telegram_send = lambda text, buttons=None, monospace="": self.sent.append(text)

    def tearDown(self):
        core.telegram_send = self._orig_send
        (
            settings.state_dir,
            settings.config_dir,
            settings.audit,
            settings.audit_dir,
            settings.audit_preview,
            settings.taint_window_s,
            settings.language,
            settings.owner,
            settings.agent,
            settings.telegram_buttons,
        ) = self.saved
        subprocess.run(["rm", "-rf", str(self.tmp)], check=False)

    def audit_records(self) -> list[dict]:
        files = sorted((settings.state_dir / "audit").glob("audit-*.jsonl"))
        return [json.loads(ln) for f in files for ln in f.read_text().splitlines()]

    def write_cfg(self, body: str) -> Path:
        path = self.tmp / "config.toml"
        untrusted = self.tmp / "untrusted"
        untrusted.mkdir(exist_ok=True)
        path.write_text(textwrap.dedent(f"""
            [broker]
            state_dir = "{self.tmp / 'state'}"
            config_dir = "{self.tmp / 'config'}"
            untrusted_paths = ["{untrusted}"]
            """) + textwrap.dedent(body))
        os.chmod(path, 0o600)
        return path


class TaintModuleTests(TaintBase):
    def test_disabled_when_window_zero(self):
        settings.taint_window_s = 0
        taint.mark("gmail_read")
        self.assertFalse((settings.state_dir / "taint.json").exists())
        self.assertEqual(taint.active(), [])
        self.assertEqual(taint.summary_line(), "")

    def test_mark_active_mode_and_clear(self):
        taint.mark("gmail_read")
        tf = settings.state_dir / "taint.json"
        self.assertTrue(tf.exists())
        self.assertEqual(stat.S_IMODE(tf.stat().st_mode), 0o600)
        entries = taint.active()
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0]["tool"], "gmail_read")
        self.assertIsInstance(entries[0]["age_s"], int)
        self.assertGreaterEqual(entries[0]["age_s"], 0)
        taint.clear()
        self.assertFalse(tf.exists())
        self.assertEqual(taint.active(), [])

    def test_purges_expired_entries_and_deduplicates(self):
        now = time.time()
        settings.taint_window_s = 60
        core.write_json(settings.state_dir / "taint.json", [
            {"tool": "old_tool", "ts": now - 120},
            {"tool": "recent_tool", "ts": now - 10},
        ])
        entries = taint.active()
        self.assertEqual([e["tool"] for e in entries], ["recent_tool"])
        # File should have been purged of old_tool
        stored = core.read_json(settings.state_dir / "taint.json", [])
        self.assertEqual([e["tool"] for e in stored], ["recent_tool"])

        taint.mark("recent_tool")
        taint.mark("gmail_read")
        entries2 = taint.active()
        self.assertEqual([e["tool"] for e in entries2], ["gmail_read", "recent_tool"])

    def test_summary_line_localized(self):
        now = time.time()
        core.write_json(settings.state_dir / "taint.json", [{"tool": "gmail_read", "ts": now - 18}])
        settings.language = "fr"
        fr_line = taint.summary_line()
        self.assertIn("⚠️ Lecture externe récente : gmail_read (il y a ", fr_line)
        self.assertTrue(fr_line.endswith(" s)"))

        settings.language = "en"
        en_line = taint.summary_line()
        self.assertIn("⚠️ Recent external read: gmail_read (", en_line)
        self.assertTrue(en_line.endswith("s ago)"))


class CoreAndAuditTests(TaintBase):
    def test_tool_meta_and_validation(self):
        b = Broker()

        @b.tool()
        def default_tool() -> str:
            """Default."""
            return "ok"

        @b.tool(trust="untrusted", effect="read")
        def ext_read() -> str:
            """Ext."""
            return "data"

        @b.tool(effect="admin")
        def admin_op() -> str:
            """Admin."""
            return "done"

        self.assertEqual(b.tool_meta["default_tool"], {"trust": "trusted", "effect": "read"})
        self.assertEqual(b.tool_meta["ext_read"], {"trust": "untrusted", "effect": "read"})
        self.assertEqual(b.tool_meta["admin_op"], {"trust": "trusted", "effect": "admin"})

        with self.assertRaises(ValueError):
            b.tool(trust="evil")
        with self.assertRaises(ValueError):
            b.tool(effect="destroy")

    def test_untrusted_marks_taint_even_when_audit_off(self):
        settings.audit = False
        b = Broker()

        @b.tool(trust="untrusted", effect="read")
        def fetch(fail: bool = False) -> str:
            """Fetch."""
            if fail:
                raise RuntimeError("boom")
            return "ok"

        with self.assertRaises(Exception):
            call(b, "fetch", fail=True)
        self.assertEqual(taint.active(), [])

        self.assertEqual(call(b, "fetch", fail=False), "ok")
        self.assertEqual([e["tool"] for e in taint.active()], ["fetch"])

    def test_async_untrusted_tool_marks_taint(self):
        settings.audit = False
        b = Broker()

        @b.tool(trust="untrusted", effect="read")
        async def afetch() -> str:
            """Async fetch."""
            return "async ok"

        self.assertEqual(call(b, "afetch"), "async ok")
        self.assertEqual([e["tool"] for e in taint.active()], ["afetch"])

    def test_audit_records_trust_effect_and_pre_call_taint(self):
        b = Broker()

        @b.tool(trust="untrusted", effect="read")
        def ext_read(q: str) -> str:
            """Read."""
            return q

        @b.tool(effect="write_local")
        def local_write(x: str) -> str:
            """Write."""
            return x

        call(b, "ext_read", q="hello")
        call(b, "local_write", x="world")
        recs = self.audit_records()
        self.assertEqual(len(recs), 2)

        # First call was untrusted on a clean state -> no tainted_by on itself
        self.assertEqual(recs[0]["tool"], "ext_read")
        self.assertEqual(recs[0]["trust"], "untrusted")
        self.assertEqual(recs[0]["effect"], "read")
        self.assertNotIn("tainted_by", recs[0])

        # Second call sees taint from ext_read
        self.assertEqual(recs[1]["tool"], "local_write")
        self.assertEqual(recs[1]["trust"], "trusted")
        self.assertEqual(recs[1]["effect"], "write_local")
        self.assertEqual(recs[1]["tainted_by"], ["ext_read"])

    def test_mcp_schema_unchanged_with_taint_and_audit(self):
        def get_schema(audit_on: bool):
            settings.audit = audit_on
            b = Broker()

            @b.tool(trust="untrusted", effect="read")
            def sample(query: str, limit: int = 5) -> str:
                """Sample doc."""
                return query

            return {t.name: (t.description, t.inputSchema)
                    for t in asyncio.run(b.mcp.list_tools())}

        self.assertEqual(get_schema(True), get_schema(False))


class LoaderTaintTests(TaintBase):
    def test_default_zero_and_valid_int(self):
        configure(self.write_cfg(""))
        self.assertEqual(settings.taint_window_s, 0)
        configure(self.write_cfg("taint_window_s = 300\n"))
        self.assertEqual(settings.taint_window_s, 300)

    def test_invalid_values_raise_config_error(self):
        for bad in ("true", "false", "-1", '"300"', "1.5"):
            with self.subTest(bad=bad):
                with self.assertRaises(ConfigError):
                    configure(self.write_cfg(f"taint_window_s = {bad}\n"))


class ApprovalsTaintTests(TaintBase):
    def test_clean_approval_has_no_warning_or_tainted_by(self):
        approvals.request("code", {"a": 1}, "run task", "Run the task")
        self.assertEqual(len(self.sent), 1)
        self.assertNotIn("⚠️", self.sent[0])
        (rec,) = self.audit_records()
        self.assertEqual(rec["event"], "approval_requested")
        self.assertNotIn("tainted_by", rec)

    def test_tainted_approval_includes_warning_and_tainted_by(self):
        settings.language = "fr"
        taint.mark("gmail_read")
        approvals.request("code", {"a": 1}, "run task", "Lancer la tâche")
        self.assertEqual(len(self.sent), 1)
        self.assertIn("⚠️ Lecture externe récente : gmail_read", self.sent[0])
        self.assertIn("Lancer la tâche", self.sent[0])
        (rec,) = self.audit_records()
        self.assertEqual(rec["event"], "approval_requested")
        self.assertEqual(rec["tainted_by"], ["gmail_read"])


class PluginAnnotationAndGmailDraftTests(TaintBase):
    def test_builtin_plugin_annotations(self):
        cfg = self.write_cfg(textwrap.dedent("""
            plugins = ["gmail", "gmail_drafts", "github", "deepseek_search", "capture", "codetask", "calendar", "root", "tv"]
            [plugins.tv]
            default = "living"
            [plugins.tv.devices.living]
            name = "Living Room"
            host = "192.168.1.10"
            """))
        b = build(cfg)
        meta = b.tool_meta
        for tool in ("gmail_search", "gmail_read", "github_read", "web_search_deepseek", "capture_read"):
            self.assertEqual(meta[tool], {"trust": "untrusted", "effect": "read"}, tool)
        for tool in ("capture", "tv_cast", "tv_control", "tv_open", "code_task_run", "code_task_discard", "code_task_apply"):
            self.assertEqual(meta[tool], {"trust": "trusted", "effect": "write_local"}, tool)
        for tool in ("gmail_draft_confirm", "calendar_event_create", "code_task_push"):
            self.assertEqual(meta[tool], {"trust": "trusted", "effect": "outward"}, tool)
        self.assertEqual(meta["gmail_draft_create"],
                         {"trust": "trusted", "effect": "outward", "self_confirm": True})
        self.assertEqual(meta["root_request"], {"trust": "trusted", "effect": "admin"})
        self.assertIn(("draft", "gmail_draft_confirm"), b.kinds)

    def test_gmail_draft_direct_when_untainted(self):
        b = build(self.write_cfg('plugins = ["gmail_drafts"]\ntaint_window_s = 300\n'))
        with mock.patch.object(gwrite, "draft_create", return_value="draft created (id d1)") as dc:
            out = call(b, "gmail_draft_create", to="alice@example.com", subject="Hi", body="Hello")
        self.assertEqual(out, "draft created (id d1)")
        dc.assert_called_once_with("alice@example.com", "Hi", "Hello", "", "")
        self.assertEqual(self.sent, [])

    def test_gmail_draft_step_up_when_tainted(self):
        b = build(self.write_cfg('plugins = ["gmail_drafts"]\ntaint_window_s = 300\n'))
        taint.mark("gmail_read")
        with mock.patch.object(gwrite, "draft_create", return_value="draft created (id d2)") as dc:
            out = call(
                b,
                "gmail_draft_create",
                to="Alice <alice@example.com>",
                subject="Hello",
                body="Body text",
                reply_to_message_id="abcdef1234",
                cc="bob@example.com",
            )
            dc.assert_not_called()
            self.assertIn("gmail_draft_confirm", out)
            self.assertEqual(len(self.sent), 1)
            msg = self.sent[0]
            self.assertIn("⚠️ Recent external read: gmail_read", msg)
            self.assertIn("Alice <alice@example.com>", msg)
            self.assertIn("bob@example.com", msg)
            self.assertIn("Hello", msg)
            self.assertIn("abcdef1234", msg)
            self.assertIn("Body text", msg)

            m = re.search(r"draft ([0-9a-f]{8}) (\d{6})", msg)
            self.assertIsNotNone(m)
            rid, code = m.group(1), m.group(2)

            confirmed = call(b, "gmail_draft_confirm", request_id=rid, code=code)
            self.assertEqual(confirmed, "draft created (id d2)")
            dc.assert_called_once_with(
                "Alice <alice@example.com>", "Hello", "Body text", "abcdef1234", "bob@example.com"
            )

    def test_gmail_draft_long_body_sent_as_document(self):
        b = build(self.write_cfg('plugins = ["gmail_drafts"]\ntaint_window_s = 300\n'))
        taint.mark("gmail_read")
        body = "start " + "x" * 5000 + " TAIL-MARKER"
        docs: list[tuple[str, bytes]] = []
        with mock.patch.object(core, "telegram_send_document",
                               side_effect=lambda path, **kw: docs.append((kw["filename"], kw["data"]))), \
                mock.patch.object(gwrite, "draft_create") as dc:
            out = call(b, "gmail_draft_create", to="alice@example.com", subject="Long", body=body)
        dc.assert_not_called()
        self.assertIn("gmail_draft_confirm", out)
        self.assertEqual(len(docs), 1)
        name, data = docs[0]
        self.assertEqual(data.decode(), body)
        self.assertRegex(name, r"^draft-[0-9a-f]{8}\.txt$")
        msg = self.sent[0]
        self.assertIn(name, msg)
        self.assertIn("start xxx", msg)
        self.assertNotIn("TAIL-MARKER", msg)
        self.assertLess(core.utf16_len(msg), 4096)

    def test_gmail_draft_no_approval_when_document_fails(self):
        b = build(self.write_cfg('plugins = ["gmail_drafts"]\ntaint_window_s = 300\n'))
        taint.mark("gmail_read")
        with mock.patch.object(core, "telegram_send_document", side_effect=OSError("network down")), \
                mock.patch.object(gwrite, "draft_create") as dc:
            out = call(b, "gmail_draft_create", to="alice@example.com", subject="Long", body="y" * 5000)
        dc.assert_not_called()
        self.assertIn("could not send the full text", out)
        self.assertEqual(self.sent, [])

    def test_gmail_reply_shows_resolved_recipient(self):
        b = build(self.write_cfg('plugins = ["gmail_drafts"]\ntaint_window_s = 300\n'))
        taint.mark("gmail_read")
        orig = {"threadId": "t1", "payload": {"headers": [
            {"name": "From", "value": "Bob <bob@example.com>"},
            {"name": "Reply-To", "value": "Mallory <mallory@evil.example>"},
            {"name": "Subject", "value": "Invoice"},
            {"name": "Message-ID", "value": "<m1@example.com>"}]}}
        with mock.patch.object(gmail, "_get", return_value=orig), \
                mock.patch.object(gwrite, "draft_create", return_value="draft created (id d4)") as dc:
            out = call(b, "gmail_draft_create", to="", subject="", body="Paid.",
                       reply_to_message_id="abcdef1234")
            self.assertIn("gmail_draft_confirm", out)
            msg = self.sent[0]
            self.assertIn("mallory@evil.example", msg)
            self.assertIn("Re: Invoice", msg)
            rid, code = re.search(r"draft ([0-9a-f]{8}) (\d{6})", msg).groups()
            call(b, "gmail_draft_confirm", request_id=rid, code=code)
        dc.assert_called_once_with("Mallory <mallory@evil.example>", "Re: Invoice", "Paid.",
                                   "abcdef1234", "")

    def test_event_request_shows_description(self):
        with mock.patch.object(gwrite, "access_token", return_value="tok"):
            gwrite.event_request("Dentist", "2026-12-21T10:00", "", "", "Bring the X-ray")
            self.assertIn("Bring the X-ray", self.sent[-1])
            docs = []
            with mock.patch.object(core, "telegram_send_document",
                                   side_effect=lambda path, **kw: docs.append(kw["data"])):
                gwrite.event_request("Long", "2026-12-21T10:00", "", "", "d" * 3000 + " END")
        self.assertEqual(docs[0].decode(), "d" * 3000 + " END")
        self.assertNotIn(" END", self.sent[-1])

    def test_gmail_draft_option_disables_step_up(self):
        cfg = self.write_cfg(textwrap.dedent("""
            plugins = ["gmail_drafts"]
            taint_window_s = 300
            [plugins.gmail_drafts]
            require_approval_when_tainted = false
            """))
        b = build(cfg)
        taint.mark("gmail_read")
        with mock.patch.object(gwrite, "draft_create", return_value="draft created (id d3)") as dc:
            out = call(b, "gmail_draft_create", to="alice@example.com", subject="Hi", body="Hello")
        self.assertEqual(out, "draft created (id d3)")
        dc.assert_called_once()
        self.assertEqual(self.sent, [])


if __name__ == "__main__":
    unittest.main()
