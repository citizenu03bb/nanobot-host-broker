"""Hermetic tests of `python -m hostbroker setup`: a throwaway HOME, a fake nanobot
package, no sudo, no network, no browser, no systemd.
Run: python -m unittest discover -s tests"""

from __future__ import annotations

import argparse
import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import tomllib
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from hostbroker import core, doctor, init_cmd, setup_cmd, turn_patch  # noqa: E402

TOKEN = "123456789:" + "A" * 35


def fake_nanobot_pkg(root: Path) -> Path:
    """A nanobot package with just the three anchors the turn patch needs (from test_turn_patch)."""
    from test_turn_patch import _make_fake_pkg
    return _make_fake_pkg(root)


class SetupBase(unittest.TestCase):
    def setUp(self):
        self._saved = dict(core.settings.__dict__)
        self.tmp = Path(tempfile.mkdtemp(prefix="hostbroker-setup-"))
        os.chmod(self.tmp, 0o700)
        self.home = self.tmp / "home"
        self.nanobot = self.home / ".nanobot"
        (self.nanobot / "workspace").mkdir(parents=True)
        (self.nanobot / "config.json").write_text(json.dumps(
            {"channels": {"telegram": {"enabled": True, "token": TOKEN}},
             "tools": {"exec": {"enable": True}}, "other": {"kept": 1}}, indent=2))
        (self.nanobot / "pairing.json").write_text(json.dumps({"approved": {"telegram": ["111222333"]}}))
        self.pkg = fake_nanobot_pkg(self.tmp / "pkg")
        self.env = mock.patch.dict(os.environ, {"HOME": str(self.home), "NANOBOT_PKG": str(self.pkg),
                                                "XDG_STATE_HOME": str(self.home / ".local/state"),
                                                "XDG_CONFIG_HOME": str(self.home / ".config")})
        self.env.start()
        os.environ.pop("TELEGRAM_BOT_TOKEN", None)
        self.patches = [
            mock.patch("importlib.metadata.version", return_value=turn_patch.TESTED_NANOBOT),
            mock.patch.object(doctor, "check_system",
                              return_value=[doctor.check("system: bwrap", doctor.OK, "bwrap works")]),
            mock.patch("shutil.which", side_effect=lambda b: "/usr/bin/" + b if b == "bwrap" else None),
            mock.patch.object(setup_cmd.Setup, "_list_tools", return_value=(True, "")),
        ]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in self.patches:
            p.stop()
        self.env.stop()
        core.settings.__dict__.clear()
        core.settings.__dict__.update(self._saved)
        subprocess.run(["rm", "-rf", str(self.tmp)], check=False)

    def args(self, **kw) -> argparse.Namespace:
        base = dict(dir=str(self.home / "hostbroker"), nanobot_dir=str(self.nanobot), plugins="",
                    google_client=None, owner="Alex", agent="nanobot", language="en", no_system=False,
                    no_turn_patch=False, no_restart=True, dry_run=False)
        base.update(kw)
        return argparse.Namespace(**base)

    def run_setup(self, **kw) -> tuple[int, str, setup_cmd.Setup]:
        s = setup_cmd.Setup(self.args(**kw))
        out = io.StringIO()
        with contextlib.redirect_stdout(out), \
                mock.patch.object(setup_cmd.Setup, "doctor", return_value=0):
            code = s.run()
        return code, out.getvalue(), s

    @property
    def config(self) -> dict:
        return tomllib.loads((self.home / "hostbroker" / "config.toml").read_text())

    @property
    def nanobot_cfg(self) -> dict:
        return json.loads((self.nanobot / "config.json").read_text())


class FullRun(SetupBase):
    def test_fresh_install(self):
        code, out, s = self.run_setup()
        self.assertEqual(code, 0, out)
        cfg = self.nanobot_cfg
        self.assertEqual(cfg["tools"]["exec"]["sandbox"], "bwrap")
        self.assertTrue(cfg["tools"]["restrictToWorkspace"])
        entry = cfg["tools"]["mcpServers"]["host"]
        self.assertEqual(entry["args"][-1], str(self.home / "hostbroker" / "config.toml"))
        self.assertEqual(entry["toolTimeout"], 660)
        self.assertEqual(cfg["other"], {"kept": 1})
        self.assertTrue(s.backup and s.backup.is_file())
        broker = self.config["broker"]
        self.assertIn("turn_file", broker)
        self.assertEqual(turn_patch.check_patch(self.pkg, turn_file=Path(broker["turn_file"])), [])
        env_file = Path(self.config["telegram"]["env_file"])
        self.assertEqual(env_file.stat().st_mode & 0o777, 0o600)
        self.assertNotIn(TOKEN, out)

    def test_second_run_changes_nothing(self):
        self.run_setup()
        before = ((self.home / "hostbroker" / "config.toml").read_text(), (self.nanobot / "config.json").read_text())
        backups = sorted(self.nanobot.glob("config.json.bak-*"))
        code, out, _ = self.run_setup()
        self.assertEqual(code, 0, out)
        after = ((self.home / "hostbroker" / "config.toml").read_text(), (self.nanobot / "config.json").read_text())
        self.assertEqual(before, after)
        self.assertEqual(sorted(self.nanobot.glob("config.json.bak-*")), backups)
        self.assertNotIn("done", [line.split()[0] for line in out.splitlines() if line.strip()])

    def test_dry_run_writes_nothing(self):
        before = (self.nanobot / "config.json").read_text()
        with mock.patch("subprocess.run") as sudo:
            code, out, _ = self.run_setup(dry_run=True, plugins="root")
        sudo.assert_not_called()
        self.assertEqual(code, 0, out)
        self.assertFalse((self.home / "hostbroker").exists())
        self.assertEqual((self.nanobot / "config.json").read_text(), before)
        self.assertIn('"sandbox": "bwrap"', out)
        self.assertIn("Dry run", out)

    def test_custom_nanobot_dir_is_used(self):
        other = self.tmp / "nb"
        self.nanobot.rename(other)
        self.nanobot = other
        code, out, _ = self.run_setup(nanobot_dir=str(other))
        self.assertEqual(code, 0, out)
        b = self.config
        self.assertEqual(b["broker"]["untrusted_paths"], [str(other / "workspace")])
        self.assertEqual(b["telegram"]["pairing_file"], str(other / "pairing.json"))


class Steps(SetupBase):
    def test_existing_config_is_kept(self):
        d = self.home / "hostbroker"
        d.mkdir()
        (d / "config.toml").write_text('[broker]\nname = "host"\nuntrusted_paths = ["~/.nanobot/workspace"]\n'
                                       '\n[telegram]\nenv_file = "~/.env"\n')
        os.chmod(d / "config.toml", 0o600)
        code, out, _ = self.run_setup(no_turn_patch=True)
        self.assertIn("kept  config", out)
        self.assertEqual(self.config["broker"]["name"], "host")

    def test_custom_launcher_entry_is_kept(self):
        cfg = self.nanobot_cfg
        cfg["tools"]["mcpServers"] = {"host": {"command": sys.executable, "args": ["/x/broker.py"],
                                               "toolTimeout": 660}}
        (self.nanobot / "config.json").write_text(json.dumps(cfg))
        code, out, _ = self.run_setup()
        self.assertEqual(self.nanobot_cfg["tools"]["mcpServers"]["host"]["args"], ["/x/broker.py"])
        self.assertIn("custom launcher", out)

    def test_untested_nanobot_skips_the_patch(self):
        with mock.patch("importlib.metadata.version", return_value="9.9.9"):
            code, out, _ = self.run_setup()
        self.assertEqual(code, 0, out)
        self.assertIn("skip  turn patch", out)
        self.assertNotIn("turn_file", self.config["broker"])

    def test_plugins_go_to_conf_d_or_config(self):
        code, out, _ = self.run_setup(plugins="root,gateway,capture")
        self.assertEqual(code, 0, out)
        self.assertEqual(self.config["broker"]["plugins"], ["extensions", "root", "capture"])
        conf = tomllib.loads((self.home / "hostbroker" / "conf.d" / "gateway.toml").read_text())
        self.assertTrue(conf["enabled"])

    def test_unknown_plugin_stops(self):
        code, out, _ = self.run_setup(plugins="nope")
        self.assertEqual(code, 1)
        self.assertIn("unknown plugin 'nope'", out)

    def test_failing_plugin_is_rolled_back(self):
        with mock.patch.object(setup_cmd.Setup, "_list_tools", return_value=(False, "boom")):
            code, out, _ = self.run_setup(plugins="root,gateway")
        self.assertEqual(code, 1)
        self.assertIn("does not start", out)
        self.assertEqual(self.config["broker"]["plugins"], ["extensions"])
        self.assertFalse((self.home / "hostbroker" / "conf.d" / "gateway.toml").exists())

    def test_token_reference_is_explained(self):
        cfg = self.nanobot_cfg
        cfg["channels"]["telegram"]["token"] = "${MY_BOT}"
        (self.nanobot / "config.json").write_text(json.dumps(cfg))
        code, out, _ = self.run_setup()
        self.assertEqual(code, 1)
        self.assertIn("$MY_BOT", out)

    def test_missing_nanobot_config_stops(self):
        (self.nanobot / "config.json").unlink()
        code, out, _ = self.run_setup()
        self.assertEqual(code, 1)
        self.assertIn("set up nanobot first", out)


class System(SetupBase):
    def test_missing_bwrap_is_installed_with_sudo(self):
        which = {"apt-get": "/usr/bin/apt-get"}
        state = {"installed": False}

        def fake_which(b):
            if b == "bwrap":
                return "/usr/bin/bwrap" if state["installed"] else None
            return which.get(b)

        def fake_run(argv, *a, **kw):
            state["installed"] = True
            return subprocess.CompletedProcess(argv, 0)

        with mock.patch("shutil.which", side_effect=fake_which), \
                mock.patch("subprocess.run", side_effect=fake_run) as run:
            s = setup_cmd.Setup(self.args())
            with contextlib.redirect_stdout(io.StringIO()) as out:
                s.system()
        run.assert_called_once_with(["sudo", "apt-get", "install", "-y", "bubblewrap"])
        self.assertIn("sudo apt-get install -y bubblewrap", out.getvalue())
        self.assertEqual(s.results[-1][1], setup_cmd.DONE)

    def test_no_system_never_runs_sudo(self):
        with mock.patch("shutil.which", side_effect=lambda b: "/usr/bin/dnf" if b == "dnf" else None), \
                mock.patch("subprocess.run") as run:
            code, out, _ = self.run_setup(no_system=True)
        run.assert_not_called()
        self.assertEqual(code, 1)
        self.assertIn("sudo dnf install -y bubblewrap", out)

    def test_blocked_bwrap_stops(self):
        blocked = [doctor.check("system: bwrap", doctor.FAIL, "cannot start", "AppArmor ...")]
        with mock.patch.object(doctor, "check_system", return_value=blocked):
            code, out, _ = self.run_setup()
        self.assertEqual(code, 1)
        self.assertIn("AppArmor", out)
        self.assertFalse((self.home / "hostbroker").exists())


class Google(SetupBase):
    def test_no_google_step_without_google_plugins(self):
        code, out, _ = self.run_setup(plugins="root")
        self.assertNotIn("google", out.lower())

    def test_missing_client_waits(self):
        code, out, _ = self.run_setup(plugins="gmail")
        self.assertEqual(code, 1)
        self.assertIn("wait  google", out)
        self.assertIn("docs/google-client.md", out)
        self.assertIn("Do the step above", out)

    def test_client_is_saved_and_consent_asked_per_token(self):
        client = self.tmp / "client.json"
        client.write_text(json.dumps({"installed": {"client_id": "x.apps.googleusercontent.com",
                                                    "client_secret": "s"}}))
        from hostbroker.google import auth
        with mock.patch.object(auth, "consent", return_value=0) as consent:
            code, out, _ = self.run_setup(plugins="gmail,calendar", google_client=str(client))
        self.assertEqual(code, 0, out)
        self.assertEqual([c.args[0] for c in consent.call_args_list], ["read", "write"])
        from hostbroker.google import gmail
        self.assertEqual(gmail.client_file().stat().st_mode & 0o777, 0o600)

    def test_not_a_desktop_client(self):
        client = self.tmp / "client.json"
        client.write_text(json.dumps({"web": {}}))
        code, out, _ = self.run_setup(plugins="gmail", google_client=str(client))
        self.assertEqual(code, 1)
        self.assertIn("not a Desktop app OAuth client", out)


class InitPolicy(unittest.TestCase):
    def test_code_gated_outward_tools_do_not_need_confirm(self):
        """The policy init writes must let every built-in plugin start."""
        from hostbroker import policy
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "policy.toml"
            path.write_text(init_cmd._render_policy())
            data = policy.load(path)
        for tool in ("calendar_event_create", "gmail_draft_confirm", "file_send_confirm", "code_task_push"):
            self.assertEqual(policy._resolve(data, tool, "outward", "when_tainted"), "allow", tool)


class Cli(unittest.TestCase):
    def test_main_dispatches_setup(self):
        from hostbroker import __main__ as cli_main
        with mock.patch.object(setup_cmd, "main", return_value=0) as fake:
            self.assertEqual(cli_main.main(["setup", "--dry-run"]), 0)
        fake.assert_called_once_with(["--dry-run"])

    def test_needs_nanobot_python(self):
        import importlib.metadata
        err = io.StringIO()
        with mock.patch("importlib.metadata.version", side_effect=importlib.metadata.PackageNotFoundError), \
                contextlib.redirect_stderr(err):
            self.assertEqual(setup_cmd.main([]), 1)
        self.assertIn("nanobot's venv", err.getvalue())


if __name__ == "__main__":
    unittest.main()
