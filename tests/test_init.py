"""Hermetic tests for `python -m hostbroker init`."""

from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import os
import stat
import subprocess
import sys
import tempfile
import tomllib
import unittest
from pathlib import Path

from hostbroker import __main__ as cli_main
from hostbroker import core, policy
from hostbroker.init_cmd import run_init
from hostbroker.loader import configure


def _extract_json_block(text: str) -> dict:
    """Extract the first top-level JSON object printed in init stdout."""
    start = text.index("{")
    decoder = json.JSONDecoder()
    obj, _ = decoder.raw_decode(text, start)
    return obj


class TestInitCommand(unittest.TestCase):
    def setUp(self) -> None:
        self._saved_settings = dict(core.settings.__dict__)
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        policy.clear_cache()

    def tearDown(self) -> None:
        core.settings.__dict__.clear()
        core.settings.__dict__.update(self._saved_settings)
        policy.clear_cache()
        self._tmp.cleanup()

    def _run_capture(self, argv: list[str]) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = cli_main.main(argv)
        return rc, out.getvalue(), err.getvalue()

    def test_creates_layout_permissions_and_valid_files(self) -> None:
        target = self.root / "broker-home"
        rc, stdout, stderr = self._run_capture([
            "init",
            "--dir", str(target),
            "--owner", 'Alex "Admin"',
            "--agent", "helperbot",
            "--language", "fr",
        ])
        self.assertEqual(rc, 0, stderr)
        self.assertEqual(stderr, "")

        conf_dir = target / "conf.d"
        config_path = target / "config.toml"
        policy_path = target / "policy.toml"

        self.assertTrue(target.is_dir())
        self.assertTrue(conf_dir.is_dir())
        self.assertTrue(config_path.is_file())
        self.assertTrue(policy_path.is_file())

        self.assertEqual(stat.S_IMODE(target.stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(conf_dir.stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(config_path.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(policy_path.stat().st_mode), 0o600)

        cfg = tomllib.loads(config_path.read_text(encoding="utf-8"))
        broker_cfg = cfg["broker"]
        self.assertEqual(broker_cfg["owner"], 'Alex "Admin"')
        self.assertEqual(broker_cfg["agent"], "helperbot")
        self.assertEqual(broker_cfg["language"], "fr")
        self.assertEqual(broker_cfg["conf_dir"], "conf.d")
        self.assertEqual(broker_cfg["plugins"], ["extensions"])
        self.assertIs(broker_cfg["audit"], True)
        self.assertEqual(broker_cfg["policy_file"], "policy.toml")

        # loader.configure() validates config.toml + policy.toml + conf_dir permissions
        parsed_cfg, _ = configure(config_path)
        self.assertEqual(parsed_cfg["broker"]["name"], "host")

        pol = policy.load(policy_path)
        self.assertEqual(pol["defaults"]["when_cron"], "deny")
        self.assertEqual(pol["defaults"]["when_unknown"], "deny")
        self.assertEqual(pol["defaults_by_effect"]["read"]["when_cron"], "allow")
        self.assertEqual(pol["defaults_by_effect"]["write_local"]["when_cron"], "deny")
        self.assertEqual(pol["defaults_by_effect"]["outward"]["when_tainted"], "confirm")
        self.assertEqual(pol["defaults_by_effect"]["admin"]["when_tainted"], "deny")
        self.assertEqual(pol["defaults_by_effect"]["admin"]["when_cron"], "deny")
        self.assertEqual(pol["defaults_by_effect"]["admin"]["when_unknown"], "deny")

        for tool_name in (
            "extensions_catalog",
            "extension_info",
            "extension_configure_request",
            "extension_configure_apply",
        ):
            self.assertIn(tool_name, pol["tools"])

        for admin_tool in ("extension_configure_request", "extension_configure_apply"):
            rule = pol["tools"][admin_tool]
            self.assertEqual(rule["when_clean"], "allow")
            self.assertEqual(rule["when_tainted"], "deny")
            self.assertEqual(rule["when_cron"], "deny")
            self.assertEqual(rule["when_unknown"], "deny")

        # Verify stdout JSON snippet and reminders
        snippet = _extract_json_block(stdout)
        host_entry = snippet["tools"]["mcpServers"]["host"]
        self.assertEqual(host_entry["command"], sys.executable)
        self.assertEqual(
            host_entry["args"],
            ["-m", "hostbroker", "--config", str(config_path.resolve())],
        )
        self.assertIn("hostbroker.turn_patch --apply --config", stdout)
        self.assertIn("--list-tools", stdout)

    def test_refuses_overwrite_without_force_and_overwrites_with_force(self) -> None:
        target = self.root / "existing"
        rc, _, _ = self._run_capture(["init", "--dir", str(target)])
        self.assertEqual(rc, 0)

        config_path = target / "config.toml"
        policy_path = target / "policy.toml"
        config_path.write_text("# custom config\n", encoding="utf-8")
        os.chmod(config_path, 0o644)

        rc2, _, stderr2 = self._run_capture(["init", "--dir", str(target)])
        self.assertNotEqual(rc2, 0)
        self.assertIn("--force", stderr2)
        self.assertEqual(config_path.read_text(encoding="utf-8"), "# custom config\n")

        # Also refuse when only policy.toml exists
        config_path.unlink()
        policy_path.write_text("# custom policy\n", encoding="utf-8")
        rc3, _, stderr3 = self._run_capture(["init", "--dir", str(target)])
        self.assertNotEqual(rc3, 0)
        self.assertIn("policy.toml", stderr3)
        self.assertEqual(policy_path.read_text(encoding="utf-8"), "# custom policy\n")
        self.assertFalse(config_path.exists())

        # Overwrite with --force restores valid config/policy and 0600 permissions
        rc4, _, stderr4 = self._run_capture([
            "init", "--dir", str(target), "--owner", "Jordan", "--force",
        ])
        self.assertEqual(rc4, 0, stderr4)
        self.assertEqual(stat.S_IMODE(config_path.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(policy_path.stat().st_mode), 0o600)
        cfg = tomllib.loads(config_path.read_text(encoding="utf-8"))
        self.assertEqual(cfg["broker"]["owner"], "Jordan")
        policy.clear_cache()
        self.assertIn("extensions_catalog", policy.load(policy_path)["tools"])

    def test_refuses_when_dir_is_a_file(self) -> None:
        not_a_dir = self.root / "a-file"
        not_a_dir.write_text("hello\n", encoding="utf-8")
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            rc = run_init(["--dir", str(not_a_dir)])
        self.assertNotEqual(rc, 0)
        self.assertIn("not a directory", err.getvalue())

    def test_cli_subprocess_init_and_list_tools(self) -> None:
        target = self.root / "cli-e2e"
        proc = subprocess.run(
            [sys.executable, "-m", "hostbroker", "init", "--dir", str(target)],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        config_path = target / "config.toml"
        snippet = _extract_json_block(proc.stdout)
        self.assertEqual(
            snippet["tools"]["mcpServers"]["host"]["args"],
            ["-m", "hostbroker", "--config", str(config_path.resolve())],
        )

        # Test `--config ... --list-tools` backwards compatibility and bootability.
        # If the `extensions` built-in plugin is present, boot the generated config
        # verbatim; otherwise verify with plugins = [] while keeping conf_dir + policy_file.
        has_extensions = importlib.util.find_spec("hostbroker.plugins.extensions") is not None
        if not has_extensions:
            text = config_path.read_text(encoding="utf-8")
            config_path.write_text(
                text.replace('plugins = ["extensions"]', "plugins = []"),
                encoding="utf-8",
            )
            os.chmod(config_path, 0o600)

        list_proc = subprocess.run(
            [sys.executable, "-m", "hostbroker", "--config", str(config_path), "--list-tools"],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(list_proc.returncode, 0, list_proc.stderr)
        data = json.loads(list_proc.stdout)
        self.assertEqual(data["server"], "host")
        self.assertIsInstance(data["tools"], dict)
        if has_extensions:
            for name in ("extensions_catalog", "extension_info"):
                self.assertIn(name, data["tools"])


if __name__ == "__main__":
    unittest.main()
