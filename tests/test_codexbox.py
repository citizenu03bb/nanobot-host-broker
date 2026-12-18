"""The bwrap box around `codex exec` for code tasks."""
import base64
import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from hostbroker import codexbox


def jwt(sub, account):
    claims = {"sub": sub, "https://api.openai.com/auth": {"chatgpt_account_id": account}}
    body = base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip("=")
    return f"h.{body}.s"


def login(sub="u1", account="a1", refresh="r1"):
    return {"auth_mode": "chatgpt", "OPENAI_API_KEY": None,
            "tokens": {"account_id": account, "id_token": jwt(sub, account),
                       "access_token": jwt(sub, account), "refresh_token": refresh}}


def bwrap_works():
    if not shutil.which("bwrap"):
        return False
    return subprocess.run(["bwrap", "--ro-bind", "/", "/", "--dev", "/dev", "--proc", "/proc", "true"],
                          capture_output=True).returncode == 0


class Box(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.home = self.tmp / "home"
        self.codex_home = self.home / ".codex"
        self.codex_home.mkdir(parents=True)
        (self.codex_home / "auth.json").write_text(json.dumps(login()))
        (self.codex_home / "config.toml").write_text(
            'model = "m"\nnotify = ["sh", "-c", "x"]\nservice_tier = "default"\n'
            '[mcp_servers.host]\ncommand = "broker"\n')
        (self.home / "secret").write_text("token")
        self.meta = self.tmp / "meta"
        self.meta.mkdir(mode=0o700)
        self.stage = self.meta / "codex-home"
        env = patch.dict(os.environ, {"HOME": str(self.home), "CODEX_HOME": str(self.codex_home)})
        env.start()
        self.addCleanup(env.stop)

    def worktree(self):
        repo = self.home / "repo"
        repo.mkdir()
        git = ["git", "-c", "user.name=T", "-c", "user.email=t@example.org", "-C", str(repo)]
        subprocess.run([*git, "init", "-q"], check=True)
        subprocess.run([*git, "commit", "-q", "--allow-empty", "-m", "base"], check=True)
        (repo / ".env").write_text("SECRET=1")
        wt = self.home / "state" / "worktrees" / "r-1"
        subprocess.run([*git, "worktree", "add", "-q", "-b", "t", str(wt)], check=True)
        return repo, wt

    def test_stage_keeps_login_and_model_settings_only(self):
        codexbox.stage(self.stage)
        self.assertEqual(json.loads((self.stage / "auth.json").read_text()), login())
        config = (self.stage / "config.toml").read_text()
        self.assertIn('model = "m"', config)
        self.assertIn("service_tier", config)
        self.assertNotIn("notify", config)
        self.assertNotIn("mcp_servers", config)
        self.assertEqual(sorted(p.name for p in self.stage.iterdir()), ["auth.json", "config.toml"])

    def test_argv_hides_home_and_disables_codex_sandbox(self):
        repo, wt = self.worktree()
        argv = codexbox.argv(Path("/usr/bin/true"), wt, self.stage, "do it")
        joined = " ".join(argv)
        self.assertIn("--tmpfs /home", joined)
        self.assertIn(f"--bind {wt} {wt}", joined)
        self.assertIn(f"--ro-bind {wt}/.git {wt}/.git", joined)
        self.assertIn(f"--ro-bind {repo}/.git {repo}/.git", joined)
        self.assertIn(f"--bind {self.stage} {codexbox.INNER_HOME}", joined)
        self.assertNotIn(f" {repo} ", joined + " ")
        self.assertNotIn("workspace-write", argv)
        self.assertEqual(argv[-1], "do it")

    def test_argv_refuses_a_plain_checkout(self):
        repo, _ = self.worktree()
        with self.assertRaises(codexbox.BoxError):
            codexbox.argv(Path("/usr/bin/true"), repo, self.stage, "x")

    @unittest.skipUnless(bwrap_works(), "bwrap cannot run here")
    def test_box_sees_the_worktree_only(self):
        repo, wt = self.worktree()
        codexbox.stage(self.stage)
        argv = codexbox.argv(Path("/usr/bin/true"), wt, self.stage, "x")
        script = (f"cat {self.home}/secret {repo}/.env {self.codex_home}/auth.json 2>/dev/null && echo LEAK; "
                  "echo out > made; echo x >> .git 2>/dev/null && echo GITFILE; "
                  f"test -s {codexbox.INNER_HOME}/auth.json && echo STAGED")
        out = subprocess.run([*argv[:argv.index("--") + 1], "/bin/sh", "-c", script],
                             env=codexbox.env(), capture_output=True, text=True)
        self.assertEqual(out.stdout.split(), ["STAGED"], out.stderr)
        self.assertTrue((wt / "made").is_file())

    def test_harvest_does_not_follow_links(self):
        codexbox.stage(self.stage)
        (self.stage / codexbox.LAST).symlink_to(self.home / "secret")
        dest = self.meta / "last-message.md"
        codexbox.harvest(self.stage, dest)
        self.assertFalse(dest.exists())
        self.assertFalse(self.stage.exists())

    def test_harvest_copies_the_final_message(self):
        codexbox.stage(self.stage)
        (self.stage / codexbox.LAST).write_text("done")
        dest = self.meta / "last-message.md"
        codexbox.harvest(self.stage, dest)
        self.assertEqual(dest.read_text(), "done")
        codexbox.harvest(self.stage, dest)  # second call: nothing left to do

    def test_refreshed_login_returns_for_the_same_account_only(self):
        host = self.codex_home / "auth.json"
        for staged, expected in ((login(refresh="r2"), "r2"), (login("u2", "a2", "r3"), "r1")):
            host.write_text(json.dumps(login()))
            codexbox.stage(self.stage)
            (self.stage / "auth.json").unlink()
            (self.stage / "auth.json").write_text(json.dumps(staged))
            codexbox.harvest(self.stage, self.meta / "m")
            self.assertEqual(json.loads(host.read_text())["tokens"]["refresh_token"], expected)

    def test_no_write_back_over_a_host_refresh(self):
        host = self.codex_home / "auth.json"
        codexbox.stage(self.stage)
        (self.stage / "auth.json").unlink()
        (self.stage / "auth.json").write_text(json.dumps(login(refresh="box")))
        host.write_text(json.dumps(login(refresh="host")))
        codexbox.harvest(self.stage, self.meta / "m")
        self.assertEqual(json.loads(host.read_text())["tokens"]["refresh_token"], "host")


if __name__ == "__main__":
    unittest.main()
