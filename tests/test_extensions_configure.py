"""Hermetic tests for Phase 3 approval-gated extension configuration."""

from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import stat
import sys
import tempfile
import textwrap
import time
import tomllib
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from hostbroker import approvals, core, policy  # noqa: E402
from hostbroker.loader import build  # noqa: E402
from hostbroker.plugins import extensions as ext_plugin  # noqa: E402
from hostbroker.plugins.extensions import dump_extension_toml  # noqa: E402


def _call(broker, tool: str, **args) -> str:
    res = asyncio.run(broker.mcp.call_tool(tool, args))
    if isinstance(res, tuple):
        res = res[1]
    if isinstance(res, dict):
        return res["result"]
    return res[0].text


def _extract_code(telegram_msg: str) -> tuple[str, str]:
    m = re.search(r"extension ([0-9a-f]{8}) ([0-9]{6})", telegram_msg)
    assert m is not None, f"approval code not found in:\n{telegram_msg}"
    return m.group(1), m.group(2)


class TomlSerializerTests(unittest.TestCase):
    def test_round_trip_nested_tables_and_scalars(self):
        options = {
            "default": "living",
            "media_from_rygel": True,
            "timeout_seconds": 540,
            "media_dirs": ["~/Videos", "~/Music"],
            "devices": {
                "living": {"name": "Living Room TV", "host": "192.168.1.20"},
                "box": {"name": "TV box", "host": "192.168.1.21", "remote": True},
            },
            "apps": {
                "stream": {
                    "label": "Stream+",
                    "hosts": ["www.stream.example"],
                    "autoplay": {"key": "DPAD_CENTER", "delay": 12, "times": 2},
                }
            },
        }
        text = dump_extension_toml(True, options)
        self.assertTrue(text.startswith("# Managed by nanobot-host-broker extensions plugin\n"))
        parsed = tomllib.loads(text)
        self.assertEqual(parsed, {"enabled": True, "options": options})

    def test_round_trip_disabled_empty_options(self):
        text = dump_extension_toml(False, {})
        self.assertEqual(tomllib.loads(text), {"enabled": False})

    def test_quoted_keys_and_escaped_strings(self):
        options = {"weird.key": 'line1\n"quoted"\\path'}
        text = dump_extension_toml(True, options)
        self.assertEqual(tomllib.loads(text), {"enabled": True, "options": options})


class ExtensionConfigureTests(unittest.TestCase):
    def setUp(self):
        self._saved_settings = dict(core.settings.__dict__)
        self._saved_send = core.telegram_send
        self._saved_policy_cache = getattr(policy, "_cache", None)

        self.tmp = Path(tempfile.mkdtemp(prefix="hostbroker-cfg-test-"))
        os.chmod(self.tmp, 0o700)
        self.state = self.tmp / "state"
        self.conf = self.tmp / "conf"
        self.conf.mkdir(mode=0o700)
        self.untrusted = self.tmp / "workspace"
        self.untrusted.mkdir(mode=0o700)
        self.plugins_dir = self.tmp / "plugins"
        self.plugins_dir.mkdir(mode=0o700)
        self.sent: list[str] = []

        def fake_send(text, buttons=None, monospace=""):
            self.sent.append(text)

        core.telegram_send = fake_send

    def tearDown(self):
        core.telegram_send = self._saved_send
        core.settings.__dict__.clear()
        core.settings.__dict__.update(self._saved_settings)
        if hasattr(policy, "_cache"):
            policy._cache = self._saved_policy_cache
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _config(
        self,
        body: str = "",
        *,
        plugins: tuple[str, ...] = ("extensions",),
        local: tuple[str, ...] = (),
        conf_dir: str | None = "conf.d",
        policy_file: Path | None = None,
        turn_file: Path | None = None,
    ) -> Path:
        lines = [
            "[broker]",
            'owner = "Alex"',
            f'state_dir = "{self.state}"',
            f'config_dir = "{self.conf}"',
            f'untrusted_paths = ["{self.untrusted}"]',
            f"plugins = {json.dumps(list(plugins))}",
            'plugin_paths = ["plugins"]',
            f"local_plugins = {json.dumps(list(local))}",
        ]
        if conf_dir is not None:
            lines.append(f'conf_dir = "{conf_dir}"')
        if policy_file is not None:
            lines.append(f'policy_file = "{policy_file}"')
        if turn_file is not None:
            lines.append(f'turn_file = "{turn_file}"')
        path = self.tmp / "config.toml"
        path.write_text("\n".join(lines) + "\n\n" + textwrap.dedent(body), encoding="utf-8")
        os.chmod(path, 0o600)
        return path

    def test_refuses_non_managed_config_managed_and_sensitive_paths(self):
        (self.plugins_dir / "my_local.py").write_text("def register(b, o): pass\n")
        os.chmod(self.plugins_dir / "my_local.py", 0o600)
        cfg = self._config(
            plugins=("extensions", "gmail"),
            local=("my_local",),
        )
        broker = build(cfg)

        for name in ("root", "extensions", "codetask"):
            out = _call(broker, "extension_configure_request", name=name, enabled=True, options={})
            self.assertIn("security-critical", out)

        out = _call(broker, "extension_configure_request", name="gmail", enabled=True, options={})
        self.assertIn("already declared in config.toml", out)

        out = _call(broker, "extension_configure_request", name="my_local", enabled=True, options={})
        self.assertIn("local plugin", out)

        out = _call(broker, "extension_configure_request", name="github", enabled=True, options={})
        self.assertIn("META", out)

        out = _call(
            broker,
            "extension_configure_request",
            name="file_send",
            enabled=True,
            options={"dirs": ["~/.ssh"]},
        )
        self.assertIn("Refused", out)
        self.assertIn(".ssh", out)

        out = _call(
            broker,
            "extension_configure_request",
            name="gateway",
            enabled=True,
            options={"health_url": "http://example.com/health"},
        )
        self.assertIn("loopback", out)
        self.assertEqual(self.sent, [], "refused requests must never send Telegram approvals")

    def test_full_request_apply_backup_and_live_settings_untouched(self):
        cfg = self._config()
        broker = build(cfg)
        before_settings = dict(core.settings.__dict__)

        # 1. Request enabling calendar with timezone=Europe/Paris
        req_out = _call(
            broker,
            "extension_configure_request",
            name="calendar",
            enabled=True,
            options={"timezone": "Europe/Paris"},
        )
        self.assertIn("request_id=", req_out)
        self.assertEqual(len(self.sent), 1)
        self.assertIn("conf.d/calendar.toml", self.sent[-1])
        self.assertIn('timezone = "Europe/Paris"', self.sent[-1])

        # Live core.settings must be completely untouched by subprocess dry-run
        self.assertEqual(dict(core.settings.__dict__), before_settings)

        rid, code = _extract_code(self.sent[-1])
        apply_out = _call(broker, "extension_configure_apply", request_id=rid, code=code)
        self.assertIn("Saved conf.d/calendar.toml (enabled)", apply_out)
        self.assertIn("Restart the gateway", apply_out)

        target = self.tmp / "conf.d" / "calendar.toml"
        self.assertTrue(target.is_file())
        self.assertEqual(stat.S_IMODE(target.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(target.parent.stat().st_mode), 0o700)
        self.assertEqual(
            tomllib.loads(target.read_text(encoding="utf-8")),
            {"enabled": True, "options": {"timezone": "Europe/Paris"}},
        )

        # 2. Request disabling calendar -> creates backup of previous file
        req2 = _call(broker, "extension_configure_request", name="calendar", enabled=False, options={})
        self.assertIn("request_id=", req2)
        rid2, code2 = _extract_code(self.sent[-1])
        apply2 = _call(broker, "extension_configure_apply", request_id=rid2, code=code2)
        self.assertIn("Saved conf.d/calendar.toml (disabled)", apply2)
        self.assertEqual(tomllib.loads(target.read_text(encoding="utf-8")), {"enabled": False})

        backups = list((self.state / "conf-backups").glob("*-calendar.toml"))
        self.assertEqual(len(backups), 1)
        self.assertEqual(stat.S_IMODE(backups[0].stat().st_mode), 0o600)
        self.assertIn('timezone = "Europe/Paris"', backups[0].read_text(encoding="utf-8"))

    def test_long_diff_is_attached_in_full(self):
        broker = build(self._config())
        docs: list[tuple[str, bytes]] = []
        with mock.patch.object(approvals, "INLINE_TEXT_MAX", 10), \
                mock.patch.object(core, "telegram_send_document",
                                  side_effect=lambda path, **kw: docs.append((kw["filename"], kw["data"]))):
            out = _call(broker, "extension_configure_request", name="calendar", enabled=True,
                        options={"timezone": "Europe/Paris"})
        self.assertIn("request_id=", out)
        self.assertEqual(len(docs), 1)
        name, data = docs[0]
        self.assertRegex(name, r"^conf-calendar-[0-9a-f]{8}\.txt$")
        self.assertIn('timezone = "Europe/Paris"', data.decode())
        self.assertIn(name, self.sent[-1])

    def test_toctou_sha256_mismatch_refuses_write(self):
        cfg = self._config()
        broker = build(cfg)
        _call(
            broker,
            "extension_configure_request",
            name="calendar",
            enabled=True,
            options={"timezone": "UTC"},
        )
        rid, code = _extract_code(self.sent[-1])

        # Out-of-band modification between approval request and apply
        conf_d = self.tmp / "conf.d"
        conf_d.mkdir(mode=0o700, exist_ok=True)
        target = conf_d / "calendar.toml"
        target.write_text("enabled = false\n", encoding="utf-8")
        os.chmod(target, 0o600)

        out = _call(broker, "extension_configure_apply", request_id=rid, code=code)
        self.assertIn("SHA-256 mismatch", out)
        self.assertEqual(target.read_text(encoding="utf-8"), "enabled = false\n")

    def test_auto_restart_calls_gateway_when_systemd_available_and_falls_back_gracefully(self):
        cfg = self._config("[plugins.extensions]\nauto_restart = true\n")
        broker = build(cfg)

        # When systemd --user is NOT available, returns graceful restart instructions
        _call(broker, "extension_configure_request", name="calendar", enabled=True, options={"timezone": "UTC"})
        rid, code = _extract_code(self.sent[-1])
        with mock.patch.object(ext_plugin, "_systemd_user_available", return_value=False):
            out = _call(broker, "extension_configure_apply", request_id=rid, code=code)
        self.assertIn("Restart the gateway", out)

        # When systemd --user IS available, delegates to gateway.schedule_restart
        _call(broker, "extension_configure_request", name="calendar", enabled=False, options={})
        rid2, code2 = _extract_code(self.sent[-1])
        with (
            mock.patch.object(ext_plugin, "_systemd_user_available", return_value=True),
            mock.patch("hostbroker.plugins.gateway.schedule_restart", return_value="Scheduled restart unit.") as sched,
        ):
            out2 = _call(broker, "extension_configure_apply", request_id=rid2, code=code2)
        sched.assert_called_once()
        self.assertIn("Scheduled restart unit.", out2)

    def test_post_write_validation_failure_rolls_back(self):
        cfg = self._config()
        broker = build(cfg)
        _call(broker, "extension_configure_request", name="calendar", enabled=True, options={"timezone": "UTC"})
        rid, code = _extract_code(self.sent[-1])

        with mock.patch.object(ext_plugin, "_run_list_tools", return_value=(False, "simulated failure")):
            out = _call(broker, "extension_configure_apply", request_id=rid, code=code)
        self.assertIn("rolled back", out)
        self.assertFalse((self.tmp / "conf.d" / "calendar.toml").exists())

    def test_policy_denies_both_request_and_apply_under_taint_cron_and_unknown(self):
        pol = self.tmp / "policy.toml"
        shutil.copy(ROOT / "examples" / "policy.toml", pol)
        os.chmod(pol, 0o600)
        turn_file = self.state / "turn.json"
        self.state.mkdir(parents=True, exist_ok=True, mode=0o700)

        cfg = self._config(policy_file=pol, turn_file=turn_file)
        broker = build(cfg)

        def write_turn(*, trigger: str, tainted: bool):
            now = time.time()
            turn_file.write_text(
                json.dumps({
                    "v": 2,
                    "turns": {
                        "t1": {
                            "session": "s1",
                            "trigger": trigger,
                            "started_at": now,
                            "active": True,
                            "tainted_by": {"gmail_read": now} if tainted else {},
                        }
                    },
                    "sessions": {},
                }),
                encoding="utf-8",
            )
            os.chmod(turn_file, 0o600)

        # 1. Unknown turn (turn.json missing)
        turn_file.unlink(missing_ok=True)
        for tool, args in (
            ("extension_configure_request", {"name": "calendar", "enabled": True, "options": {"timezone": "UTC"}}),
            ("extension_configure_apply", {"request_id": "12345678", "code": "000000"}),
        ):
            out = _call(broker, tool, **args)
            self.assertIn("Refused by broker policy", out, f"{tool} should be denied on unknown turn")

        # 2. Tainted turn
        write_turn(trigger="user", tainted=True)
        for tool, args in (
            ("extension_configure_request", {"name": "calendar", "enabled": True, "options": {"timezone": "UTC"}}),
            ("extension_configure_apply", {"request_id": "12345678", "code": "000000"}),
        ):
            out = _call(broker, tool, **args)
            self.assertIn("Refused by broker policy", out, f"{tool} should be denied when tainted")

        # 3. Cron turn
        write_turn(trigger="cron", tainted=False)
        for tool, args in (
            ("extension_configure_request", {"name": "calendar", "enabled": True, "options": {"timezone": "UTC"}}),
            ("extension_configure_apply", {"request_id": "12345678", "code": "000000"}),
        ):
            out = _call(broker, tool, **args)
            self.assertIn("Refused by broker policy", out, f"{tool} should be denied in cron")

        self.assertEqual(self.sent, [], "denied calls must never send Telegram approvals")


if __name__ == "__main__":
    unittest.main()
