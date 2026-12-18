"""Hermetic tests for the gateway built-in plugin and restart helper."""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from hostbroker import core  # noqa: E402
from hostbroker.helpers import gateway_restart as restart_helper  # noqa: E402
from hostbroker.loader import build, configure  # noqa: E402
from hostbroker.plugins import gateway as gateway_plugin  # noqa: E402


def call(broker, tool: str, **args) -> str:
    res = asyncio.run(broker.mcp.call_tool(tool, args))
    if isinstance(res, tuple):
        res = res[1]
    if isinstance(res, dict):
        return res["result"]
    return res[0].text


class GatewayTestBase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="hostbroker-gw-test-"))
        os.chmod(self.tmp, 0o700)
        self.state = self.tmp / "state"
        self.conf = self.tmp / "conf"
        self.conf.mkdir()
        self.untrusted = self.tmp / "workspace"
        self.untrusted.mkdir()
        self._orig_config_path = core.settings.config_path
        self._orig_server_name = core.settings.server_name

    def tearDown(self):
        core.settings.config_path = self._orig_config_path
        core.settings.server_name = self._orig_server_name
        subprocess.run(["rm", "-rf", str(self.tmp)], check=False)

    def write_config(self, extra: str = "", *, language: str = "en",
                     server_name: str = "host", plugins: tuple[str, ...] = ("gateway",)) -> Path:
        path = self.tmp / "config.toml"
        path.write_text(textwrap.dedent(f"""
            [broker]
            name = "{server_name}"
            owner = "Alex"
            language = "{language}"
            state_dir = "{self.state}"
            config_dir = "{self.conf}"
            untrusted_paths = ["{self.untrusted}"]
            plugins = {json.dumps(list(plugins))}
            """) + textwrap.dedent(extra))
        os.chmod(path, 0o600)
        return path


class CoreAndLoaderSettings(GatewayTestBase):
    def test_configure_sets_config_path_and_server_name(self):
        cfg = self.write_config(server_name="my-host", plugins=())
        configure(cfg)
        self.assertEqual(core.settings.config_path, cfg.resolve())
        self.assertEqual(core.settings.server_name, "my-host")

    def test_session_env_sets_runtime_and_bus_defaults(self):
        with patch.dict(os.environ, {"PATH": "/usr/bin"}, clear=True), \
             patch("os.getuid", return_value=1234), \
             patch("os.path.isdir", return_value=True), \
             patch("os.path.exists", return_value=True):
            env = core.session_env()
        self.assertEqual(env["XDG_RUNTIME_DIR"], "/run/user/1234")
        self.assertEqual(env["DBUS_SESSION_BUS_ADDRESS"], "unix:path=/run/user/1234/bus")

    def test_session_env_preserves_existing_values(self):
        with patch.dict(os.environ, {
            "XDG_RUNTIME_DIR": "/custom/runtime",
            "DBUS_SESSION_BUS_ADDRESS": "unix:path=/custom/bus",
        }, clear=True), \
             patch("os.getuid", return_value=1234), \
             patch("os.path.isdir", return_value=True), \
             patch("os.path.exists", return_value=True):
            env = core.session_env()
        self.assertEqual(env["XDG_RUNTIME_DIR"], "/custom/runtime")
        self.assertEqual(env["DBUS_SESSION_BUS_ADDRESS"], "unix:path=/custom/bus")


class GatewayUptime(unittest.TestCase):
    def setUp(self):
        tools = {}
        broker = Mock()
        broker.tool.return_value = lambda fn: tools.setdefault(fn.__name__, fn)
        gateway_plugin.register(broker, {})
        self.uptime = tools["gateway_uptime"]
        self.env = {"XDG_RUNTIME_DIR": "/mock"}
        self.enterContext(patch.object(gateway_plugin, "session_env", return_value=self.env))
        self.command = self.enterContext(patch.object(gateway_plugin, "run"))
        clock = self.enterContext(patch.object(gateway_plugin, "time"))
        clock.monotonic_ns.return_value = 90_062_500_000_000

    def mock_query(self, rc: int, output: str):
        self.command.return_value = rc, output + "\nEnvironment=private", "private diagnostic"

    def test_running(self):
        self.mock_query(0, "SubState=running\nActiveEnterTimestampMonotonic=1500000\nActiveState=active")
        self.assertEqual(
            self.uptime(),
            "Gateway running for 1 day, 1:01:01.\n"
            "ActiveEnterTimestampMonotonic=1500000 uptime_seconds=90061",
        )
        self.command.assert_called_once_with(
            ["systemctl", "--user", "show", "nanobot-gateway.service",
             "--property=ActiveState,SubState,ActiveEnterTimestampMonotonic"],
            timeout=5, env=self.env,
        )

    def test_custom_unit_option(self):
        tools = {}
        broker = Mock()
        broker.tool.return_value = lambda fn: tools.setdefault(fn.__name__, fn)
        gateway_plugin.register(broker, {"unit": "custom-gw.service"})
        self.mock_query(0, "SubState=running\nActiveEnterTimestampMonotonic=1500000\nActiveState=active")
        tools["gateway_uptime"]()
        self.assertEqual(self.command.call_args[0][0][3], "custom-gw.service")

    def test_transitioning_states(self):
        for state in ("activating", "deactivating", "reloading"):
            with self.subTest(state=state):
                self.mock_query(0, f"ActiveState={state}\nSubState=start")
                self.assertEqual(self.uptime(), f"Gateway uptime unavailable while {state}.")

    def test_stopped_ignores_stale_start(self):
        for state, sub in (("inactive", "dead"), ("failed", "failed"), ("active", "exited")):
            with self.subTest(state=state):
                self.mock_query(0, f"ActiveState={state}\nSubState={sub}\nActiveEnterTimestampMonotonic=1")
                result = self.uptime()
                self.assertIn("not running", result)
                self.assertNotIn("uptime_seconds", result)
                self.assertNotIn("private", result)

    def test_invalid_or_missing_data(self):
        running = "ActiveState=active\nSubState=running\nActiveEnterTimestampMonotonic="
        for output in ("", "ActiveState=private", running, running + "private",
                       running + "0", running + "90062500001"):
            with self.subTest(output=output):
                self.mock_query(0, output)
                result = self.uptime()
                self.assertIn("unavailable", result)
                self.assertNotIn("private", result)

    def test_command_failures_hide_host_details(self):
        self.mock_query(1, "ActiveState=inactive")
        for error in (None, OSError("private"), subprocess.TimeoutExpired("private", 5)):
            with self.subTest(error=error):
                self.command.side_effect = error
                self.assertEqual(self.uptime(), "Gateway uptime unavailable: could not query systemd.")


class GatewayRestartTool(GatewayTestBase):
    def test_tool_effects_and_empty_reason(self):
        cfg = self.write_config()
        broker = build(cfg)
        self.assertEqual(broker.tool_meta["gateway_uptime"]["effect"], "read")
        self.assertEqual(broker.tool_meta["gateway_restart"]["effect"], "admin")
        self.assertEqual(call(broker, "gateway_restart", reason="   "), "reason is required")

    def test_schedules_systemd_run_and_rate_limits(self):
        cfg = self.write_config(
            '[plugins.gateway]\n'
            'unit = "my-gw.service"\n'
            'health_url = "http://127.0.0.1:19999/health"\n'
            'delay_s = 45\n'
            'min_gap_s = 600\n'
        )
        broker = build(cfg)
        fake_env = {"XDG_RUNTIME_DIR": "/run/user/1000"}
        with patch.object(gateway_plugin, "session_env", return_value=fake_env), \
             patch.object(gateway_plugin, "run", return_value=(0, "", "")) as mock_run, \
             patch.object(gateway_plugin.time, "time", return_value=10_000.0):
            out = call(broker, "gateway_restart", reason="apply new config")
            self.assertIn("restarts in 45 s", out)
            self.assertIn("Alex gets a Telegram message", out)

            argv = mock_run.call_args[0][0]
            self.assertEqual(argv[:2], ["systemd-run", "--user"])
            self.assertIn("--on-active=45s", argv)
            self.assertIn("--collect", argv)
            self.assertIn("--quiet", argv)
            idx = argv.index(sys.executable)
            self.assertEqual(argv[idx:idx + 4], [sys.executable, "-I", "-m", "hostbroker.helpers.gateway_restart"])
            self.assertIn("--config", argv)
            self.assertEqual(argv[argv.index("--config") + 1], str(cfg.resolve()))
            self.assertEqual(argv[argv.index("--unit") + 1], "my-gw.service")
            self.assertEqual(argv[argv.index("--health-url") + 1], "http://127.0.0.1:19999/health")
            self.assertEqual(argv[argv.index("--reason") + 1], "apply new config")
            self.assertEqual(mock_run.call_args[1]["env"], fake_env)

        # Within min_gap_s: refused without calling systemd-run again.
        with patch.object(gateway_plugin, "run") as mock_run2, \
             patch.object(gateway_plugin.time, "time", return_value=10_120.0):
            refused = call(broker, "gateway_restart", reason="again")
            self.assertIn("already scheduled", refused)
            self.assertIn("wait 9 min", refused)
            mock_run2.assert_not_called()

        # After min_gap_s: allowed again.
        with patch.object(gateway_plugin, "session_env", return_value=fake_env), \
             patch.object(gateway_plugin, "run", return_value=(0, "", "")) as mock_run3, \
             patch.object(gateway_plugin.time, "time", return_value=10_601.0):
            allowed = call(broker, "gateway_restart", reason="later")
            self.assertIn("restarts in 45 s", allowed)
            mock_run3.assert_called_once()

    def test_schedule_restart_custom_script_and_expect_version(self):
        cfg = self.write_config(plugins=())
        configure(cfg)
        with patch.object(gateway_plugin, "session_env", return_value={}), \
             patch.object(gateway_plugin, "run", return_value=(0, "", "")) as mock_run, \
             patch.object(gateway_plugin.time, "time", return_value=20_000.0):
            out = gateway_plugin.schedule_restart(
                "upgrade",
                expect_version="1.2.3",
                restart_script=Path("/opt/custom/restart.py"),
            )
            self.assertIn("restarts in 30 s", out)
            argv = mock_run.call_args[0][0]
            idx = argv.index(sys.executable)
            self.assertEqual(argv[idx:idx + 3], [sys.executable, "-I", "/opt/custom/restart.py"])
            self.assertNotIn("-m", argv)
            self.assertEqual(argv[argv.index("--expect-version") + 1], "1.2.3")

    def test_schedule_restart_handles_systemd_run_failure(self):
        cfg = self.write_config()
        broker = build(cfg)
        with patch.object(gateway_plugin, "session_env", return_value={}), \
             patch.object(gateway_plugin, "run", return_value=(1, "", "bus error")):
            out = call(broker, "gateway_restart", reason="test")
        self.assertIn("could not schedule the restart (exit 1): bus error", out)
        self.assertFalse((self.state / "gateway-restart.json").exists())


class GatewayRestartHelper(GatewayTestBase):
    def _run_helper(self, cli_args: list[str], *, systemctl_rc: int = 0,
                    health_payload: dict | None = None,
                    journal_stdout: str = "MCP server 'host': connected\n",
                    check_patch_problems: list[str] | None = None) -> tuple[int, list[str], list[list[str]]]:
        sent: list[str] = []
        subproc_calls: list[list[str]] = []

        def fake_subproc(argv, **kwargs):
            subproc_calls.append(argv)
            if argv[0] == "systemctl":
                return subprocess.CompletedProcess(argv, systemctl_rc, "", "unit error" if systemctl_rc else "")
            if argv[0] == "journalctl":
                return subprocess.CompletedProcess(argv, 0, journal_stdout, "")
            raise AssertionError(f"unexpected subprocess: {argv}")

        payload = {"ready": True, "runtime": {"version": "0.5.1"}} if health_payload is None else health_payload
        patches = [
            patch.object(restart_helper.subprocess, "run", side_effect=fake_subproc),
            patch.object(restart_helper, "health", return_value=payload),
            patch.object(restart_helper.time, "sleep", return_value=None),
            patch.object(core, "telegram_send", side_effect=sent.append),
            patch.object(core, "session_env", return_value={"XDG_RUNTIME_DIR": "/mock"}),
        ]
        if check_patch_problems is not None:
            patches.append(patch("hostbroker.turn_patch.find_nanobot_pkg", return_value=self.tmp))
            patches.append(patch("hostbroker.turn_patch.resolve_turn_file", return_value=self.state / "turn.json"))
            patches.append(patch("hostbroker.turn_patch.check_patch", return_value=check_patch_problems))

        with patches[0], patches[1], patches[2], patches[3], patches[4]:
            if check_patch_problems is not None:
                with patches[5], patches[6], patches[7]:
                    rc = restart_helper.main(cli_args)
            else:
                rc = restart_helper.main(cli_args)
        return rc, sent, subproc_calls

    def test_success_english_and_default_server_name(self):
        cfg = self.write_config(language="en", server_name="broker-srv", plugins=())
        rc, sent, calls = self._run_helper(
            ["--config", str(cfg), "--reason", "config tweak"],
            journal_stdout="MCP server 'broker-srv': connected\n",
        )
        self.assertEqual(rc, 0)
        self.assertEqual(len(sent), 1)
        self.assertIn("Gateway restarted (config tweak)", sent[0])
        self.assertIn("version 0.5.1", sent[0])
        self.assertIn("MCP server 'broker-srv' connected", sent[0])
        self.assertEqual(calls[0], ["systemctl", "--user", "restart", "nanobot-gateway.service"])
        self.assertIn("MCP server 'broker\\-srv': connected", calls[1])
        state = json.loads((self.state / "gateway-restart.json").read_text())
        self.assertEqual(state["status"], "done")
        self.assertEqual(state["version"], "0.5.1")
        self.assertEqual(state["problems"], [])

    def test_success_french_with_turn_patch_check(self):
        cfg = self.write_config(language="fr", server_name="host", plugins=())
        rc, sent, _ = self._run_helper(
            ["--config", str(cfg), "--reason", "mise à jour", "--check-turn-patch"],
            check_patch_problems=[],
        )
        self.assertEqual(rc, 0)
        self.assertEqual(len(sent), 1)
        self.assertIn("Gateway redémarré (mise à jour)", sent[0])
        self.assertIn("serveur MCP 'host' connecté", sent[0])
        self.assertIn("patch turn-context OK", sent[0])

    def test_problems_reported_in_en_and_fr(self):
        for lang, expected_header in (("en", "Gateway restart (test): problem."),
                                      ("fr", "Redémarrage du gateway (test) : problème.")):
            with self.subTest(lang=lang):
                cfg = self.write_config(language=lang, plugins=())
                rc, sent, _ = self._run_helper(
                    ["--config", str(cfg), "--unit", "gw.service", "--server-name", "custom",
                     "--expect-version", "0.9.0", "--reason", "test", "--check-turn-patch"],
                    systemctl_rc=1,
                    health_payload={"ready": True, "runtime": {"version": "0.5.1"}},
                    journal_stdout="",
                    check_patch_problems=["turn-context hook missing in agent/loop.py"],
                )
                self.assertEqual(rc, 1)
                self.assertEqual(len(sent), 1)
                self.assertIn(expected_header, sent[0])
                self.assertIn("systemctl restart exit 1", sent[0])
                self.assertIn("expected 0.9.0", sent[0])
                self.assertIn("MCP server 'custom' did not connect", sent[0])
                self.assertIn("turn-context hook missing", sent[0])
                state = json.loads((self.state / "gateway-restart.json").read_text())
                self.assertEqual(state["status"], "problem")
                self.assertEqual(len(state["problems"]), 4)

    def test_health_timeout_reports_not_ready(self):
        cfg = self.write_config(language="en", plugins=())
        rc, sent, _ = self._run_helper(
            ["--config", str(cfg), "--wait", "0"],
            health_payload={},
            journal_stdout="MCP server 'host': connected\n",
        )
        self.assertEqual(rc, 1)
        self.assertIn("gateway not ready after 0 s", sent[0])


if __name__ == "__main__":
    unittest.main()
