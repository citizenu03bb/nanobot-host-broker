"""Policy engine, per-turn context (turn.json), per-turn taint, and Broker gating.
Run: python -m unittest discover -s tests"""

from __future__ import annotations

import asyncio
import json
import os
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

from hostbroker import audit, core, policy, taint  # noqa: E402
from hostbroker.core import Broker, settings  # noqa: E402
from hostbroker.google import gwrite  # noqa: E402
from hostbroker.loader import ConfigError, build, configure  # noqa: E402
from hostbroker.policy import PolicyError  # noqa: E402


def call(broker, tool: str, **args):
    res = asyncio.run(broker.mcp.call_tool(tool, args))
    if isinstance(res, tuple):
        res = res[1]
    return res["result"] if isinstance(res, dict) else res[0].text


class PolicyBase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="hostbroker-policy-"))
        os.chmod(self.tmp, 0o700)
        self.saved = (
            settings.state_dir,
            settings.config_dir,
            settings.audit,
            settings.audit_dir,
            settings.audit_preview,
            settings.taint_window_s,
            settings.policy_file,
            settings.turn_file,
            settings.turn_ttl_s,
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
        settings.taint_window_s = 0
        settings.policy_file = None
        settings.turn_file = None
        settings.turn_ttl_s = 600
        settings.language = "en"
        settings.owner = "Alex"
        settings.agent = "nanobot"
        settings.telegram_buttons = False
        audit._seq = 0
        policy.clear_cache()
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
            settings.policy_file,
            settings.turn_file,
            settings.turn_ttl_s,
            settings.language,
            settings.owner,
            settings.agent,
            settings.telegram_buttons,
        ) = self.saved
        policy.clear_cache()
        subprocess.run(["rm", "-rf", str(self.tmp)], check=False)

    def audit_records(self) -> list[dict]:
        files = sorted((settings.state_dir / "audit").glob("audit-*.jsonl"))
        return [json.loads(ln) for f in files for ln in f.read_text().splitlines()]

    def write_policy(self, body: str, name: str = "policy.toml") -> Path:
        path = self.tmp / name
        path.write_text(textwrap.dedent(body))
        os.chmod(path, 0o600)
        return path

    def write_turn(self, payload: dict | str, name: str = "turn.json") -> Path:
        path = self.tmp / name
        if isinstance(payload, str):
            path.write_text(payload)
        else:
            path.write_text(json.dumps(payload))
        os.chmod(path, 0o600)
        return path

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


class LoaderPolicyTests(PolicyBase):
    def test_defaults_when_omitted(self):
        configure(self.write_cfg(""))
        self.assertIsNone(settings.policy_file)
        self.assertIsNone(settings.turn_file)
        self.assertEqual(settings.turn_ttl_s, 600)

    def test_valid_policy_turn_and_ttl(self):
        pf = self.write_policy("""
            [defaults]
            when_clean = "allow"
            """)
        tf = self.tmp / "turn.json"
        configure(self.write_cfg(f"""
            policy_file = "policy.toml"
            turn_file = "{tf}"
            turn_ttl_s = 120
            """))
        self.assertEqual(settings.policy_file, pf.resolve())
        self.assertEqual(settings.turn_file, tf)
        self.assertEqual(settings.turn_ttl_s, 120)

    def test_missing_policy_file_raises(self):
        with self.assertRaises(ConfigError):
            configure(self.write_cfg('policy_file = "missing.toml"\n'))

    def test_policy_file_inside_untrusted_raises(self):
        untrusted = self.tmp / "untrusted"
        untrusted.mkdir(exist_ok=True)
        bad_pf = untrusted / "policy.toml"
        bad_pf.write_text("[defaults]\n")
        os.chmod(bad_pf, 0o600)
        with self.assertRaises(ConfigError):
            configure(self.write_cfg(f'policy_file = "{bad_pf}"\n'))

    def test_policy_file_world_writable_raises(self):
        pf = self.write_policy("[defaults]\n")
        os.chmod(pf, 0o666)
        with self.assertRaises(ConfigError):
            configure(self.write_cfg('policy_file = "policy.toml"\n'))

    def test_turn_file_inside_untrusted_raises(self):
        bad_tf = self.tmp / "untrusted" / "turn.json"
        with self.assertRaises(ConfigError):
            configure(self.write_cfg(f'turn_file = "{bad_tf}"\n'))

    def test_invalid_policy_file_or_turn_file_types(self):
        for line in ('policy_file = ""', "policy_file = 123", 'turn_file = ""', "turn_file = false"):
            with self.subTest(line=line):
                with self.assertRaises(ConfigError):
                    configure(self.write_cfg(line + "\n"))

    def test_invalid_turn_ttl_s_raises(self):
        for bad in ("true", "false", "0", "-10", '"600"', "1.5"):
            with self.subTest(bad=bad):
                with self.assertRaises(ConfigError):
                    configure(self.write_cfg(f"turn_ttl_s = {bad}\n"))

    def test_invalid_policy_toml_content_raises_config_error(self):
        self.write_policy("""
            [tools.sample]
            when_clean = "maybe"
            """)
        with self.assertRaises(ConfigError):
            configure(self.write_cfg('policy_file = "policy.toml"\n'))


class PolicyLoadTests(PolicyBase):
    def test_load_rejects_unknown_sections_and_keys(self):
        cases = [
            '[tool.foo]\nwhen_clean = "allow"\n',
            '[defaults]\nwhen_magic = "allow"\n',
            '[defaults.read]\nwhen_clean = "nope"\n',
            '[tools.foo]\nwhen_other = "deny"\n',
        ]
        for idx, body in enumerate(cases):
            with self.subTest(idx=idx):
                pf = self.write_policy(body, name=f"bad_{idx}.toml")
                with self.assertRaises(PolicyError):
                    policy.load(pf)

    def test_check_coverage(self):
        pf = self.write_policy("""
            [tools.alpha]
            when_clean = "allow"
            [tools.beta]
            when_clean = "allow"
            """)
        settings.policy_file = pf
        self.assertEqual(policy.check_coverage(["beta", "alpha"]), [])
        self.assertEqual(policy.check_coverage(["gamma", "alpha", "delta"]), ["delta", "gamma"])

        settings.policy_file = None
        self.assertEqual(policy.check_coverage(["b", "a"]), ["a", "b"])


class TurnTaintTests(PolicyBase):
    def test_merges_turn_json_and_broker_taint_without_mutating_turn_file(self):
        now = time.time()
        tf = self.write_turn({
            "turn_id": "turn-1",
            "session": "telegram:1",
            "trigger": "user",
            "started_at": now - 5,
            "active": True,
            "tainted_by": ["web_fetch", "web_search"],
        })
        settings.turn_file = tf
        settings.taint_window_s = 0  # per-turn taint works even when rolling window is 0

        # Before any broker mark, turn.json tainted_by is visible
        tools = {e["tool"] for e in taint.active()}
        self.assertEqual(tools, {"web_fetch", "web_search"})

        # Mark a broker untrusted read; turn.json stays untouched
        before_raw = tf.read_text()
        taint.mark("gmail_read")
        self.assertEqual(tf.read_text(), before_raw)

        entries = taint.active()
        self.assertEqual(entries[0]["tool"], "gmail_read")
        self.assertEqual({e["tool"] for e in entries}, {"gmail_read", "web_fetch", "web_search"})

        # taint.json carries turn_id
        stored = core.read_json(settings.state_dir / "taint.json", [])
        self.assertEqual(len(stored), 1)
        self.assertEqual(stored[0]["turn_id"], "turn-1")

    def test_new_turn_ignores_previous_turn_taint_when_window_is_zero(self):
        now = time.time()
        tf = self.write_turn({
            "turn_id": "turn-1",
            "session": "telegram:1",
            "trigger": "user",
            "started_at": now - 2,
            "active": True,
            "tainted_by": [],
        })
        settings.turn_file = tf
        taint.mark("gmail_read")
        self.assertEqual([e["tool"] for e in taint.active()], ["gmail_read"])

        # Next clean turn starts
        self.write_turn({
            "turn_id": "turn-2",
            "session": "telegram:1",
            "trigger": "user",
            "started_at": now,
            "active": True,
            "tainted_by": [],
        })
        self.assertEqual(taint.active(), [])
        # The entry is kept (until max(window, turn_ttl_s)) but no longer counts
        self.assertEqual(len(core.read_json(settings.state_dir / "taint.json", [])), 1)

    def test_inactive_or_expired_turn_returns_empty_taint(self):
        now = time.time()
        tf = self.write_turn({
            "turn_id": "turn-1",
            "session": "telegram:1",
            "trigger": "user",
            "started_at": now - 10,
            "active": False,
            "tainted_by": ["web_fetch"],
        })
        settings.turn_file = tf
        taint.mark("gmail_read")
        self.assertEqual(taint.active(), [])

        # Active but expired
        settings.turn_ttl_s = 60
        self.write_turn({
            "turn_id": "turn-2",
            "session": "telegram:1",
            "trigger": "user",
            "started_at": now - 120,
            "active": True,
            "tainted_by": ["web_fetch"],
        })
        self.assertEqual(taint.active(), [])

    def test_rolling_window_unchanged_when_turn_file_none(self):
        settings.turn_file = None
        settings.taint_window_s = 300
        taint.mark("gmail_read")
        self.assertEqual([e["tool"] for e in taint.active()], ["gmail_read"])


def turns_v2(*turns: dict, sessions: dict | None = None) -> dict:
    return {"v": 2, "turns": {t["turn_id"]: t for t in turns}, "sessions": sessions or {}}


def turn(turn_id: str, session: str, *, trigger: str = "user", age: float = 1.0,
         active: bool = True, tainted_by: list[str] | None = None) -> dict:
    return {"turn_id": turn_id, "session": session, "trigger": trigger,
            "started_at": time.time() - age, "active": active, "tainted_by": tainted_by or []}


class ConcurrentTurnTests(PolicyBase):
    """turn.json v2: several turns at once, each call names its own (MCP _meta)."""

    def as_turn(self, turn_id):
        token = core.CURRENT_TURN.set(turn_id)
        self.addCleanup(core.CURRENT_TURN.reset, token)

    def test_call_is_judged_by_its_own_turn(self):
        settings.turn_file = self.write_turn(turns_v2(
            turn("A", "telegram:1", tainted_by=["web_fetch"]),
            turn("B", "cron:daily", trigger="cron"),
        ))
        self.as_turn("A")
        self.assertEqual(policy.read_turn()["trigger"], "user")
        self.assertEqual([e["tool"] for e in taint.active()], ["web_fetch"])
        core.CURRENT_TURN.set("B")
        self.assertEqual(policy.current_trigger(), "cron")
        self.assertEqual(taint.active(), [])

    def test_newer_turn_of_another_session_does_not_launder_taint(self):
        settings.taint_window_s = 3600
        tf = self.write_turn(turns_v2(turn("A", "telegram:1")))
        settings.turn_file = tf
        self.as_turn("A")
        taint.mark("gmail_read")
        # A clean turn starts in another session while A is still running
        self.write_turn(turns_v2(turn("A", "telegram:1"), turn("B", "websocket:9", age=0)))
        self.assertEqual([e["tool"] for e in taint.active()], ["gmail_read"])
        core.CURRENT_TURN.set("B")
        self.assertEqual(taint.active(), [])

    def test_no_turn_id_with_several_active_turns_is_unknown(self):
        settings.turn_file = self.write_turn(turns_v2(turn("A", "s1"), turn("B", "s2")))
        turn_rec, reason = policy._read_turn_status()
        self.assertIsNone(turn_rec)
        self.assertIn("2 turns are active", reason)
        # A single active turn is still matched without an id (older gateway patch)
        settings.turn_file = self.write_turn(turns_v2(turn("A", "s1"), turn("B", "s2", active=False)))
        self.assertEqual(policy.read_turn()["turn_id"], "A")

    def test_unknown_turn_id_is_unknown(self):
        settings.turn_file = self.write_turn(turns_v2(turn("A", "s1")))
        self.as_turn("Z")
        self.assertIsNone(policy.read_turn())
        self.assertEqual(policy.current_trigger(), "unknown")

    def test_session_stays_tainted_across_turns_within_window(self):
        settings.taint_window_s = 3600
        settings.turn_file = self.write_turn(turns_v2(turn("A", "telegram:1")))
        self.as_turn("A")
        taint.mark("gmail_read")
        # A ends; the owner's next message ("ok, draft it") is a new turn of the same session
        settings.turn_file = self.write_turn(turns_v2(
            turn("A", "telegram:1", active=False), turn("C", "telegram:1", age=0)))
        core.CURRENT_TURN.set("C")
        self.assertEqual([e["tool"] for e in taint.active()], ["gmail_read"])

    def test_gateway_session_taint_and_new_clears_it(self):
        settings.taint_window_s = 3600
        now = time.time()
        sessions = {"telegram:1": {"tainted_by": {"web_search": now - 60}, "cleared_at": 0}}
        settings.turn_file = self.write_turn(turns_v2(turn("C", "telegram:1"), sessions=sessions))
        self.as_turn("C")
        self.assertEqual([e["tool"] for e in taint.active()], ["web_search"])
        # Outside the window it no longer counts
        settings.taint_window_s = 30
        self.assertEqual(taint.active(), [])
        # /new after the read clears it, also for broker-marked reads
        settings.taint_window_s = 3600
        taint.mark("gmail_read")
        sessions["telegram:1"]["cleared_at"] = time.time() + 1
        settings.turn_file = self.write_turn(turns_v2(turn("D", "telegram:1", age=0), sessions=sessions))
        core.CURRENT_TURN.set("D")
        self.assertEqual(taint.active(), [])

    def test_late_read_after_turn_end_taints_the_session(self):
        settings.taint_window_s = 3600
        settings.turn_file = self.write_turn(turns_v2(turn("A", "telegram:1", active=False)))
        self.as_turn("A")  # e.g. a subagent spawned by A, still reading after A ended
        taint.mark("gmail_read")
        settings.turn_file = self.write_turn(turns_v2(
            turn("A", "telegram:1", active=False), turn("E", "telegram:1", age=0)))
        core.CURRENT_TURN.set("E")
        self.assertEqual([e["tool"] for e in taint.active()], ["gmail_read"])

    def test_turn_id_comes_from_mcp_request_meta(self):
        settings.policy_file = self.write_policy("""
            [tools.send_it]
            when_clean = "allow"
            when_tainted = "deny"
            when_cron = "deny"
            when_unknown = "deny"
            """)
        settings.turn_file = self.write_turn(turns_v2(
            turn("A", "s1", tainted_by=["web_fetch"]), turn("B", "s2")))
        broker = Broker("t")
        broker.tool(name="send_it", effect="outward")(lambda: "sent")

        from mcp.types import RequestParams
        def call_as(turn_id):
            meta = RequestParams.Meta(**({core.TURN_META_KEY: turn_id} if turn_id else {}))
            ctx = mock.Mock()
            ctx.request_context.meta = meta
            with mock.patch.object(broker.mcp, "get_context", return_value=ctx):
                return call(broker, "send_it")

        self.assertEqual(call_as("B"), "sent")
        self.assertIn("when_tainted", call_as("A"))
        self.assertIn("when_unknown", call_as(None))
        rec = [r for r in self.audit_records() if r.get("event") == "tool_call"]
        self.assertEqual([r.get("turn_id") for r in rec], ["B", "A", None])


class ConfirmHandlerTests(PolicyBase):
    def test_confirm_needs_a_self_confirm_tool(self):
        pf = self.write_policy("""
            [defaults.outward]
            when_tainted = "confirm"
            [tools.safe_read]
            when_clean = "allow"
            """)
        meta = {
            "drafty": {"trust": "trusted", "effect": "outward", "self_confirm": True},
            "sendy": {"trust": "trusted", "effect": "outward", "self_confirm": False},
            "safe_read": {"trust": "trusted", "effect": "read", "self_confirm": False},
        }
        self.assertEqual(policy.check_confirm_handlers(meta, pf), ["sendy"])

    def test_build_refuses_such_a_policy(self):
        self.write_policy("""
            [tools.capture_inboxes]
            when_tainted = "confirm"
            """)
        cfg = self.write_cfg(f"""
            policy_file = "{self.tmp / 'policy.toml'}"
            plugins = ["capture"]
            """)
        with self.assertRaisesRegex(ConfigError, "capture_inboxes"):
            build(cfg)


class PolicyEvaluateTests(PolicyBase):
    def setUp(self):
        super().setUp()
        self.pf = self.write_policy("""
            [defaults]
            when_clean = "allow"
            when_tainted = "allow"
            when_cron = "deny"
            when_unknown = "deny"

            [defaults.read]
            when_cron = "allow"
            when_unknown = "allow"

            [defaults.write_local]
            when_unknown = "allow"

            [defaults.outward]
            when_tainted = "confirm"

            [tools.cron_allowed_write]
            when_cron = "allow"

            [tools.memory_forget]
            when_tainted = "deny"
            when_cron = "deny"
            when_unknown = "deny"
            """)

    def test_disabled_when_policy_file_none(self):
        settings.policy_file = None
        self.assertEqual(policy.evaluate("anything", "trusted", "admin"), ("allow", ""))

    def test_clean_tainted_cron_and_unknown_matrix(self):
        now = time.time()
        settings.policy_file = self.pf
        tf = self.tmp / "turn.json"
        settings.turn_file = tf

        # 1. Missing turn.json -> when_unknown (fail-closed on outward/admin)
        self.assertEqual(policy.evaluate("some_read", "trusted", "read")[0], "allow")
        self.assertEqual(policy.evaluate("some_write", "trusted", "write_local")[0], "allow")
        dec, reason = policy.evaluate("gmail_draft_create", "trusted", "outward")
        self.assertEqual(dec, "deny")
        self.assertIn("when_unknown", reason)
        self.assertIn("missing", reason)
        self.assertEqual(policy.evaluate("root_request", "trusted", "admin")[0], "deny")

        # 2. Inactive turn -> when_unknown
        self.write_turn({
            "turn_id": "t0", "session": "s", "trigger": "user",
            "started_at": now, "active": False, "tainted_by": [],
        })
        dec, reason = policy.evaluate("root_request", "trusted", "admin")
        self.assertEqual(dec, "deny")
        self.assertIn("inactive", reason)

        # 3. Expired turn -> when_unknown
        settings.turn_ttl_s = 60
        self.write_turn({
            "turn_id": "t1", "session": "s", "trigger": "user",
            "started_at": now - 120, "active": True, "tainted_by": [],
        })
        dec, reason = policy.evaluate("root_request", "trusted", "admin")
        self.assertEqual(dec, "deny")
        self.assertIn("expired", reason)

        # 4. Clean user turn -> when_clean
        self.write_turn({
            "turn_id": "t2", "session": "s", "trigger": "user",
            "started_at": now, "active": True, "tainted_by": [],
        })
        self.assertEqual(policy.evaluate("gmail_draft_create", "trusted", "outward"), ("allow", ""))
        self.assertEqual(policy.evaluate("memory_forget", "trusted", "write_local"), ("allow", ""))

        # 5. Tainted user turn via web_fetch -> when_tainted
        self.write_turn({
            "turn_id": "t3", "session": "s", "trigger": "user",
            "started_at": now, "active": True, "tainted_by": ["web_fetch"],
        })
        dec, reason = policy.evaluate("gmail_draft_create", "trusted", "outward")
        self.assertEqual(dec, "confirm")
        self.assertIn("web_fetch", reason)
        dec, reason = policy.evaluate("memory_forget", "trusted", "write_local")
        self.assertEqual(dec, "deny")
        self.assertIn("web_fetch", reason)

        # 6. Cron turn -> when_cron
        self.write_turn({
            "turn_id": "t4", "session": "cron:daily", "trigger": "cron",
            "started_at": now, "active": True, "tainted_by": [],
        })
        self.assertEqual(policy.evaluate("gmail_search", "untrusted", "read"), ("allow", ""))
        self.assertEqual(policy.evaluate("cron_allowed_write", "trusted", "write_local"), ("allow", ""))
        self.assertEqual(policy.evaluate("other_write", "trusted", "write_local")[0], "deny")
        self.assertEqual(policy.evaluate("gmail_draft_create", "trusted", "outward")[0], "deny")
        self.assertEqual(policy.evaluate("root_request", "trusted", "admin")[0], "deny")

    def test_builtin_when_unknown_defaults(self):
        # Empty policy.toml still fails closed on outward/admin when turn is unknown
        empty_pf = self.write_policy("", name="empty.toml")
        settings.policy_file = empty_pf
        settings.turn_file = self.tmp / "nonexistent_turn.json"
        self.assertEqual(policy.evaluate("r", "trusted", "read")[0], "allow")
        self.assertEqual(policy.evaluate("w", "trusted", "write_local")[0], "allow")
        self.assertEqual(policy.evaluate("o", "trusted", "outward")[0], "deny")
        self.assertEqual(policy.evaluate("a", "trusted", "admin")[0], "deny")

    def test_corrupted_policy_at_runtime_fails_closed(self):
        bad_pf = self.write_policy("[defaults\nbroken", name="corrupt.toml")
        settings.policy_file = bad_pf
        dec, reason = policy.evaluate("any_tool", "trusted", "outward")
        self.assertEqual(dec, "deny")
        self.assertIn("policy error", reason)


class BrokerPolicyIntegrationTests(PolicyBase):
    def test_denied_tool_does_not_run_and_writes_audit_event(self):
        pf = self.write_policy("""
            [tools.danger]
            when_cron = "deny"
            [tools.async_danger]
            when_cron = "deny"
            """)
        tf = self.write_turn({
            "turn_id": "t-cron",
            "session": "cron:job",
            "trigger": "cron",
            "started_at": time.time(),
            "active": True,
            "tainted_by": [],
        })
        settings.policy_file = pf
        settings.turn_file = tf

        ran = []
        b = Broker()

        @b.tool(effect="admin")
        def danger(target: str) -> str:
            """Dangerous admin op."""
            ran.append(target)
            return "executed"

        @b.tool(effect="admin")
        async def async_danger(target: str) -> str:
            """Async dangerous op."""
            ran.append(target)
            return "executed"

        out1 = call(b, "danger", target="host")
        out2 = call(b, "async_danger", target="host")
        self.assertEqual(ran, [])
        self.assertIn("Refused by broker policy (danger)", out1)
        self.assertIn("when_cron", out1)
        self.assertIn("Refused by broker policy (async_danger)", out2)

        events = [r for r in self.audit_records() if r.get("event") == "policy_denied"]
        self.assertEqual(len(events), 2)
        self.assertEqual(events[0]["tool"], "danger")
        self.assertEqual(events[0]["effect"], "admin")
        self.assertEqual(events[0]["trigger"], "cron")
        self.assertIn("when_cron", events[0]["reason"])

    def test_confirm_on_gmail_draft_create_steps_up_when_tainted_by_web_fetch(self):
        pf = self.write_policy("""
            [tools.gmail_draft_create]
            when_clean = "allow"
            when_tainted = "confirm"
            when_cron = "deny"
            when_unknown = "deny"

            [tools.gmail_draft_confirm]
            when_tainted = "allow"
            """)
        tf = self.write_turn({
            "turn_id": "t-web",
            "session": "telegram:1",
            "trigger": "user",
            "started_at": time.time(),
            "active": True,
            "tainted_by": ["web_fetch"],
        })
        cfg = self.write_cfg(f"""
            plugins = ["gmail_drafts"]
            policy_file = "{pf}"
            turn_file = "{tf}"
            """)
        b = build(cfg)
        with mock.patch.object(gwrite, "draft_create", return_value="created") as dc:
            out = call(b, "gmail_draft_create", to="alex@example.com", subject="Hi", body="Hello")
        dc.assert_not_called()
        self.assertIn("gmail_draft_confirm", out)
        self.assertEqual(len(self.sent), 1)
        self.assertIn("web_fetch", self.sent[0])

    def test_confirm_on_tool_without_handler_denies_cleanly(self):
        pf = self.write_policy("""
            [tools.custom_outward]
            when_tainted = "confirm"
            """)
        tf = self.write_turn({
            "turn_id": "t-taint",
            "session": "telegram:1",
            "trigger": "user",
            "started_at": time.time(),
            "active": True,
            "tainted_by": ["web_fetch"],
        })
        settings.policy_file = pf
        settings.turn_file = tf

        ran = []
        b = Broker()

        @b.tool(effect="outward")
        def custom_outward() -> str:
            """Custom outward."""
            ran.append(True)
            return "sent"

        out = call(b, "custom_outward")
        self.assertEqual(ran, [])
        self.assertIn("Refused by broker policy (custom_outward)", out)
        self.assertIn("needs Alex's confirmation", out)
        self.assertIn("no approval step", out)
        events = [r for r in self.audit_records() if r.get("event") == "policy_denied"]
        self.assertEqual(len(events), 1)
        self.assertIn("confirmation required", events[0]["reason"])


if __name__ == "__main__":
    unittest.main()
