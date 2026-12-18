"""Hermetic tests of `python -m hostbroker doctor` and the broker_doctor tool:
no network, no real bwrap run, no real nanobot. Run: python -m unittest discover -s tests"""

from __future__ import annotations

import asyncio
import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from hostbroker import core, doctor, turn_patch  # noqa: E402
from hostbroker.loader import build  # noqa: E402

TOKEN = "123456:SECRET-test-token-value"


def by_name(checks: list[dict], name: str) -> dict:
    found = [c for c in checks if c["name"] == name]
    if not found:
        raise AssertionError(f"no check {name!r} in {[c['name'] for c in checks]}")
    return found[0]


class DoctorBase(unittest.TestCase):
    def setUp(self):
        self._saved = dict(core.settings.__dict__)
        self.tmp = Path(tempfile.mkdtemp(prefix="hostbroker-doctor-"))
        os.chmod(self.tmp, 0o700)
        self.nanobot = self.tmp / "nanobot"
        self.nanobot.mkdir()
        self.workspace = self.nanobot / "workspace"
        self.workspace.mkdir()
        self.env = self.tmp / "env"
        self.env.write_text(f"TELEGRAM_BOT_TOKEN={TOKEN}\n")
        os.chmod(self.env, 0o600)
        (self.nanobot / "pairing.json").write_text(json.dumps({"approved": {"telegram": ["987654321"]}}))
        self.env_patch = mock.patch.dict(os.environ, {}, clear=False)
        self.env_patch.start()
        os.environ.pop("TELEGRAM_BOT_TOKEN", None)
        os.environ.pop("NANOBOT_PKG", None)

    def tearDown(self):
        self.env_patch.stop()
        core.settings.__dict__.clear()
        core.settings.__dict__.update(self._saved)
        subprocess.run(["rm", "-rf", str(self.tmp)], check=False)

    def config(self, body: str = "", *, plugins=("capture",)) -> Path:
        path = self.tmp / "config.toml"
        path.write_text(textwrap.dedent(f"""
            [broker]
            state_dir = "{self.tmp / 'state'}"
            config_dir = "{self.tmp / 'conf'}"
            untrusted_paths = ["{self.workspace}"]
            plugins = {json.dumps(list(plugins))}

            [telegram]
            env_file = "{self.env}"
            pairing_file = "{self.nanobot / 'pairing.json'}"
            """) + textwrap.dedent(body))
        os.chmod(path, 0o600)
        (self.tmp / "conf").mkdir(exist_ok=True)
        return path

    def nanobot_config(self, *, sandbox="bwrap", restrict=True, args=None, name="host",
                       timeout=660, inline=None) -> None:
        cfg = {"tools": {"exec": {"sandbox": sandbox}, "restrictToWorkspace": restrict,
                         "mcpServers": {name: {"command": sys.executable,
                                               "args": args if args is not None else
                                               ["-m", "hostbroker", "--config", str(self.tmp / "config.toml")],
                                               "toolTimeout": timeout}}}}
        if inline is not None:
            cfg["channels"] = {"telegram": {"inlineKeyboards": inline}}
        (self.nanobot / "config.json").write_text(json.dumps(cfg))

    def checks(self, broker, **kw) -> list[dict]:
        with mock.patch.object(doctor, "check_system", return_value=[]):
            return doctor.run_checks(broker, online=False, nanobot_dir=self.nanobot, **kw)


class NanobotChecks(DoctorBase):
    def test_all_good(self):
        broker = build(self.config())
        self.nanobot_config()
        checks = self.checks(broker)
        self.assertEqual(doctor.exit_code(checks), 0, doctor.format_text(checks))
        self.assertEqual(by_name(checks, "nanobot: MCP server")["status"], doctor.OK)

    def test_sandbox_and_workspace_off(self):
        broker = build(self.config())
        self.nanobot_config(sandbox=None, restrict=False)
        checks = self.checks(broker)
        self.assertEqual(by_name(checks, "nanobot: sandbox")["status"], doctor.FAIL)
        self.assertEqual(by_name(checks, "nanobot: workspace")["status"], doctor.FAIL)
        self.assertEqual(doctor.exit_code(checks), 1)

    def test_custom_launcher_is_a_warning(self):
        broker = build(self.config())
        self.nanobot_config(args=["/somewhere/launcher.py"])
        checks = self.checks(broker)
        self.assertEqual(by_name(checks, "nanobot: MCP server")["status"], doctor.WARN)
        self.assertEqual(doctor.exit_code(checks), 2)

    def test_no_server_entry(self):
        broker = build(self.config())
        self.nanobot_config(args=["other.py"], name="other")
        check = by_name(self.checks(broker), "nanobot: MCP server")
        self.assertEqual(check["status"], doctor.FAIL)
        self.assertIn('"--config"', check["hint"])

    def test_root_request_needs_long_timeout(self):
        broker = build(self.config(plugins=("root",)))
        self.nanobot_config(timeout=120)
        self.assertEqual(by_name(self.checks(broker), "nanobot: toolTimeout")["status"], doctor.FAIL)

    def test_buttons_need_inline_keyboards(self):
        broker = build(self.config("buttons = true\n"))
        self.nanobot_config(inline=False)
        self.assertEqual(by_name(self.checks(broker), "nanobot: approval buttons")["status"], doctor.FAIL)

    def test_missing_config_json(self):
        broker = build(self.config())
        self.assertEqual(by_name(self.checks(broker), "nanobot: config.json")["status"], doctor.FAIL)


class TelegramChecks(DoctorBase):
    def test_env_file_readable_by_others(self):
        os.chmod(self.env, 0o644)
        broker = build(self.config())
        self.nanobot_config()
        self.assertEqual(by_name(self.checks(broker), "telegram: env file")["status"], doctor.WARN)

    def test_missing_token_and_chat(self):
        self.env.write_text("OTHER=1\n")
        (self.nanobot / "pairing.json").write_text("{}")
        broker = build(self.config())
        self.nanobot_config()
        checks = self.checks(broker)
        self.assertEqual(by_name(checks, "telegram: token")["status"], doctor.FAIL)
        self.assertEqual(by_name(checks, "telegram: chat")["status"], doctor.FAIL)

    def test_no_secret_in_output(self):
        broker = build(self.config())
        self.nanobot_config()
        text = doctor.format_text(self.checks(broker))
        self.assertNotIn(TOKEN, text)
        self.assertNotIn("987654321", text)

    def test_offline_skips_get_me(self):
        broker = build(self.config())
        self.nanobot_config()
        with mock.patch("urllib.request.urlopen") as urlopen:
            checks = self.checks(broker)
        urlopen.assert_not_called()
        self.assertNotIn("telegram: bot", [c["name"] for c in checks])

    def test_get_me_refused(self):
        import urllib.error
        broker = build(self.config())
        self.nanobot_config()
        err = urllib.error.HTTPError("x", 401, "Unauthorized", {}, io.BytesIO(b""))
        self.addCleanup(err.close)
        with mock.patch("urllib.request.urlopen", side_effect=err):
            checks = doctor.check_telegram(online=True)
        check = by_name(checks, "telegram: bot")
        self.assertEqual(check["status"], doctor.FAIL)
        self.assertNotIn(TOKEN, json.dumps(checks))


class TurnPatchChecks(DoctorBase):
    def test_not_enabled_is_ok(self):
        build(self.config())
        self.assertEqual(doctor.check_turn_patch()[0]["status"], doctor.OK)

    def test_turn_file_without_patch_fails(self):
        pkg = self.tmp / "fake_nanobot"
        for rel in turn_patch.TARGET_FILES:
            (pkg / rel).parent.mkdir(parents=True, exist_ok=True)
            (pkg / rel).write_text("# unpatched\n")
        os.environ["NANOBOT_PKG"] = str(pkg)
        build(self.config())
        core.settings.turn_file = self.tmp / "turn.json"
        with mock.patch("importlib.metadata.version", return_value=turn_patch.TESTED_NANOBOT):
            checks = doctor.check_turn_patch()
        self.assertEqual(checks[0]["status"], doctor.FAIL)
        self.assertIn("when_unknown", checks[0]["detail"])
        self.assertIn("turn_patch --apply", checks[0]["hint"])

    def test_other_nanobot_version_warns(self):
        build(self.config())
        core.settings.turn_file = self.tmp / "turn.json"
        with mock.patch("importlib.metadata.version", return_value="9.9.9"), \
                mock.patch.object(turn_patch, "find_nanobot_pkg", return_value=self.tmp), \
                mock.patch.object(turn_patch, "check_patch", return_value=[]):
            checks = doctor.check_turn_patch()
        self.assertEqual([c["status"] for c in checks], [doctor.OK, doctor.WARN])


class SystemChecks(DoctorBase):
    def test_bwrap_missing(self):
        with mock.patch("shutil.which", return_value=None):
            check = doctor.check_system()[0]
        self.assertEqual(check["status"], doctor.FAIL)
        self.assertIn("bubblewrap", check["hint"])

    def test_bwrap_blocked(self):
        with mock.patch("shutil.which", return_value="/usr/bin/bwrap"), \
                mock.patch.object(doctor, "run", return_value=(1, "", "setting up uid map: Permission denied")):
            check = doctor.check_system()[0]
        self.assertEqual(check["status"], doctor.FAIL)
        self.assertIn("Permission denied", check["detail"])

    def test_bwrap_works(self):
        with mock.patch("shutil.which", return_value="/usr/bin/bwrap"), \
                mock.patch.object(doctor, "run", return_value=(0, "", "")):
            self.assertEqual(doctor.check_system()[0]["status"], doctor.OK)


class PluginChecks(DoctorBase):
    def test_plugin_prereqs_become_checks(self):
        broker = build(self.config(plugins=("calendar",), body='\n[plugins.calendar]\ntimezone = "UTC"\n'))
        self.nanobot_config()
        checks = self.checks(broker)
        client = by_name(checks, "plugin calendar: oauth_client")
        self.assertEqual(client["status"], doctor.FAIL)
        self.assertTrue(client["hint"])

    def test_plugin_without_prereqs_is_loaded(self):
        broker = build(self.config(plugins=("capture",)))
        self.nanobot_config()
        self.assertEqual(by_name(self.checks(broker), "plugin capture")["status"], doctor.OK)

    def test_one_crashing_group_does_not_hide_others(self):
        broker = build(self.config())
        self.nanobot_config()
        with mock.patch.object(doctor, "check_telegram", side_effect=RuntimeError("boom")):
            checks = self.checks(broker)
        self.assertEqual(by_name(checks, "telegram")["status"], doctor.FAIL)
        self.assertIn("nanobot: sandbox", [c["name"] for c in checks])


class Cli(DoctorBase):
    def run_cli(self, *args) -> tuple[int, str]:
        out = io.StringIO()
        with contextlib.redirect_stdout(out), mock.patch.object(doctor, "check_system", return_value=[]):
            code = doctor.main(list(args))
        return code, out.getvalue()

    def test_json_output_and_exit_code(self):
        path = self.config()
        self.nanobot_config()
        code, out = self.run_cli("--config", str(path), "--offline", "--json",
                                 "--nanobot-dir", str(self.nanobot))
        data = json.loads(out)
        self.assertEqual(code, 0, out)
        self.assertIn("summary", data)
        self.assertNotIn(TOKEN, out)

    def test_bad_config_still_reports(self):
        path = self.tmp / "config.toml"
        path.write_text("[broker\n")
        os.chmod(path, 0o600)
        self.nanobot_config()
        code, out = self.run_cli("--config", str(path), "--nanobot-dir", str(self.nanobot))
        self.assertEqual(code, 1)
        self.assertIn("FAIL  broker: config", out)
        self.assertIn("nanobot: sandbox", out)

    def test_main_dispatches_doctor(self):
        from hostbroker import __main__ as cli_main
        with mock.patch.object(doctor, "main", return_value=0) as fake:
            self.assertEqual(cli_main.main(["doctor", "--config", "x"]), 0)
        fake.assert_called_once_with(["--config", "x"])


class Tool(DoctorBase):
    def test_broker_doctor_tool(self):
        broker = build(self.config())
        names = {t.name for t in asyncio.run(broker.mcp.list_tools())}
        self.assertIn("broker_doctor", names)
        fake = [doctor.check("x", doctor.OK, "fine"), doctor.check("y", doctor.FAIL, "broken", "do this")]
        with mock.patch.object(doctor, "run_checks", return_value=fake):
            res = asyncio.run(broker.mcp.call_tool("broker_doctor", {}))
        res = res[1]["result"] if isinstance(res, tuple) else res[0].text
        self.assertIn("FAIL  y: broken", res)
        self.assertNotIn("x: fine", res)
        self.assertIn("1 ok, 0 warning(s), 1 failure(s)", res)
        self.assertEqual(broker.tool_meta["broker_doctor"]["effect"], "read")


if __name__ == "__main__":
    unittest.main()
