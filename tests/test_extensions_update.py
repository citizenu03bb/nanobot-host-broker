"""Hermetic tests for plugin-distribution updates (hostbroker.updates + extension_update_*)."""

from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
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

from hostbroker import core, policy, updates  # noqa: E402
from hostbroker.loader import build  # noqa: E402

GIT_ENV = {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.invalid",
           "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.invalid"}


def git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True,
                          text=True, env={**os.environ, **GIT_ENV}).stdout.strip()


def _call(broker, tool: str, **args) -> str:
    res = asyncio.run(broker.mcp.call_tool(tool, args))
    if isinstance(res, tuple):
        res = res[1]
    if isinstance(res, dict):
        return res["result"]
    return res[0].text


def _extract_code(msg: str) -> tuple[str, str]:
    m = re.search(r"extension-update ([0-9a-f]{8}) ([0-9]{6})", msg)
    assert m is not None, f"approval code not found in:\n{msg}"
    return m.group(1), m.group(2)


class Fixture(unittest.TestCase):
    """A plugin distribution 'toolpkg' (plugin 'tool') installed pinned from a
    local clone whose origin is a bare repo in the same temp dir."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="hostbroker-upd-test-"))
        os.chmod(self.tmp, 0o700)
        self.origin = self.tmp / "origin.git"
        subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(self.origin)], check=True)
        self.repo = self.tmp / "toolpkg"
        subprocess.run(["git", "clone", "-q", str(self.origin), str(self.repo)], check=True,
                       capture_output=True)
        git(self.repo, "checkout", "-q", "-b", "main")
        self.c1 = self.commit("first", "hostbroker_plugin.py")
        git(self.repo, "push", "-q", "origin", "main")
        os.chmod(self.repo, 0o700)
        os.chmod(self.repo / ".git" / "config", 0o600)
        self.site = self.tmp / "venv" / "lib" / "python3.12" / "site-packages"
        self.site.mkdir(parents=True)
        self.install(self.c1)
        self.state = self.tmp / "cache"

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def commit(self, msg: str, fname: str = "README") -> str:
        f = self.repo / fname
        f.write_text(f.read_text() + msg + "\n" if f.exists() else msg + "\n")
        git(self.repo, "add", fname)
        git(self.repo, "commit", "-q", "-m", msg)
        return git(self.repo, "rev-parse", "HEAD")

    def publish(self, msg: str, fname: str = "README") -> str:
        sha = self.commit(msg, fname)
        git(self.repo, "push", "-q", "origin", "main")
        return sha

    def install(self, sha: str | None, *, editable: bool = False, dist: str = "toolpkg",
                plugins: str = "tool = toolpkg.hostbroker_plugin:register") -> None:
        di = self.site / f"{dist}-1.0.dist-info"
        di.mkdir(exist_ok=True)
        (di / "METADATA").write_text(f"Metadata-Version: 2.1\nName: {dist}\nVersion: 1.0\n\nbody\n")
        (di / "entry_points.txt").write_text(f"[hostbroker.plugins]\n{plugins}\n" if plugins else "")
        url = f"file://{self.repo}"
        du = ({"url": url, "dir_info": {"editable": True}} if editable
              else {"url": url, "vcs_info": {"vcs": "git", "commit_id": sha}})
        (di / "direct_url.json").write_text(json.dumps(du))

    def prefix(self) -> Path:
        return self.tmp / "venv"


class UpdatesModuleTests(Fixture):
    def test_discovery_and_states(self):
        e, = updates.installed(self.prefix())
        self.assertEqual((e["dist"], e["plugins"], e["kind"], e["commit"]), ("toolpkg", ["tool"], "vcs", self.c1))
        self.assertEqual(updates.status(e)["state"], "current")
        c2 = self.publish("second")
        st = updates.status(e)
        self.assertEqual((st["state"], st["behind"], st["upstream"]), ("update-available", 1, c2))

    def test_local_unpublished_commit_is_not_an_update(self):
        self.commit("local only")  # not pushed
        e, = updates.installed(self.prefix())
        self.assertEqual(updates.status(e)["state"], "current")
        self.install(git(self.repo, "rev-parse", "HEAD"))
        e, = updates.installed(self.prefix())
        self.assertEqual(updates.status(e)["state"], "ahead-of-origin")

    def test_github_ssh_remote_is_fetched_over_https(self):
        git(self.repo, "remote", "set-url", "origin", "git@github.com:someone/toolpkg.git")
        self.assertEqual(updates.upstream_url(self.repo), "https://github.com/someone/toolpkg.git")

    def test_check_lines_once_per_published_commit(self):
        self.publish("second")
        lines = updates.check_lines(self.prefix(), self.state, fetch=True)
        self.assertEqual(len(lines), 1)
        self.assertIn("tool (toolpkg): 1 new commit(s) published", lines[0])
        self.assertIn('extension_update_request("tool")', lines[0])
        self.assertEqual(updates.check_lines(self.prefix(), self.state, fetch=True), [])
        self.publish("third")
        self.assertEqual(len(updates.check_lines(self.prefix(), self.state, fetch=True)), 1)

    def test_check_lines_editable_and_reinstalled_after_gateway_start(self):
        self.install(None, editable=True)
        lines = updates.check_lines(self.prefix(), self.state, fetch=False,
                                    gateway_started=time.time() - 60)
        self.assertEqual(len(lines), 2)
        self.assertIn("reinstalled after the gateway started", lines[0])
        self.assertIn("runs editable from", lines[1])
        self.assertIn("--pin toolpkg", lines[1])

    def test_pip_install_refuses_anything_but_a_full_sha(self):
        rc, out = updates.pip_install(sys.executable, "toolpkg", str(self.repo), "main")
        self.assertEqual(rc, 2)
        self.assertIn("not a full commit sha", out)

    def test_change_summary_flags(self):
        c2 = self.publish("deps", "pyproject.toml")
        s = updates.change_summary(self.repo, self.c1, c2)
        self.assertTrue(s["deps_changed"])
        self.assertFalse(s["plugin_changed"])
        self.assertIn("deps", s["log"])


class UpdateToolTests(Fixture):
    def setUp(self):
        super().setUp()
        self._saved_settings = dict(core.settings.__dict__)
        self._saved_send = core.telegram_send
        self._saved_policy_cache = getattr(policy, "_cache", None)
        self.sent: list[str] = []
        core.telegram_send = lambda text, buttons=None, monospace="": self.sent.append(text)
        self.pip_calls: list[tuple] = []
        self.pip_check_results = [set(), set()]

        def fake_pip_install(python, dist, repo, sha, *, editable=False, timeout=600):
            self.pip_calls.append((dist, sha, editable))
            if not editable and not updates.SHA_RE.match(sha or ""):
                return 2, "bad sha"
            self.install(sha, editable=editable)
            return 0, "ok"

        site = self.site
        self.patches = [
            mock.patch.object(updates, "site_dirs", lambda prefix=None: [site]),
            mock.patch.object(updates, "pip_install", fake_pip_install),
            mock.patch.object(updates, "pip_check", lambda python: self.pip_check_results.pop(0)),
        ]
        for p in self.patches:
            p.start()
        (self.tmp / "conf").mkdir(mode=0o700)
        (self.tmp / "workspace").mkdir(mode=0o700)

    def tearDown(self):
        for p in self.patches:
            p.stop()
        core.telegram_send = self._saved_send
        core.settings.__dict__.clear()
        core.settings.__dict__.update(self._saved_settings)
        if hasattr(policy, "_cache"):
            policy._cache = self._saved_policy_cache
        super().tearDown()

    def config(self, extra: str = "") -> Path:
        path = self.tmp / "config.toml"
        path.write_text(textwrap.dedent(f"""\
            [broker]
            owner = "Alex"
            state_dir = "{self.tmp / 'state'}"
            config_dir = "{self.tmp / 'conf'}"
            untrusted_paths = ["{self.tmp / 'workspace'}"]
            plugins = ["extensions"]
            conf_dir = "conf.d"
            {extra}
            """))
        os.chmod(path, 0o600)
        return path

    def test_request_then_apply_installs_the_published_commit(self):
        c2 = self.publish("fix the tool", "hostbroker_plugin.py")
        broker = build(self.config())
        check = json.loads(_call(broker, "extension_update_check", name="tool"))
        self.assertEqual(check[0]["state"], "update-available")
        self.assertNotIn("fix the tool", json.dumps(check), "commit text only goes to the owner")

        out = _call(broker, "extension_update_request", name="tool")
        self.assertIn("request_id=", out)
        card = self.sent[-1]
        self.assertIn("fix the tool", card)
        self.assertIn("broker plugin code changed", card)
        rid, code = _extract_code(card)
        res = _call(broker, "extension_update_apply", request_id=rid, code=code)
        self.assertIn("Installed toolpkg", res, res)
        self.assertEqual(self.pip_calls, [("toolpkg", c2, False)])

    def test_apply_refuses_when_the_install_changed_since_the_request(self):
        c2 = self.publish("second")
        broker = build(self.config())
        _call(broker, "extension_update_request", name="tool")
        rid, code = _extract_code(self.sent[-1])
        self.install(c2)  # changed behind the approval's back
        res = _call(broker, "extension_update_apply", request_id=rid, code=code)
        self.assertIn("changed since the approval was requested", res)
        self.assertEqual(self.pip_calls, [])

    def test_worse_pip_check_restores_the_previous_commit(self):
        self.publish("needs a new dependency", "pyproject.toml")
        self.pip_check_results = [set(), {"toolpkg 1.0 requires newdep, which is not installed."}]
        broker = build(self.config())
        _call(broker, "extension_update_request", name="tool")
        self.assertIn("dependencies changed", self.sent[-1])
        rid, code = _extract_code(self.sent[-1])
        res = _call(broker, "extension_update_apply", request_id=rid, code=code)
        self.assertIn("pip check got worse", res)
        self.assertIn("previous install restored", res)
        self.assertEqual(self.pip_calls[-1], ("toolpkg", self.c1, False))
        self.assertEqual(updates.installed()[0]["commit"], self.c1)

    def test_rollback_to_an_older_published_commit(self):
        self.publish("second")
        c3 = self.publish("third")
        self.install(c3)
        broker = build(self.config())
        out = _call(broker, "extension_update_request", name="tool", rev=self.c1)
        self.assertIn("request_id=", out)
        self.assertIn("rollback", out.lower() + self.sent[-1].lower())

    def test_refusals(self):
        broker = build(self.config())
        unpublished = self.commit("local only")
        out = _call(broker, "extension_update_request", name="tool", rev=unpublished)
        self.assertIn("not a published commit", out)
        out = _call(broker, "extension_update_request", name="tool", rev="main")
        self.assertIn("full 40-character", out)
        out = _call(broker, "extension_update_request", name="tool")
        self.assertIn("No change", out)
        self.install(self.c1, dist="nanobot-host-broker", plugins="")
        out = _call(broker, "extension_update_request", name="nanobot-host-broker")
        self.assertIn("core broker is updated by hand", out)
        self.install(self.c1, dist="sneaky", plugins="root = sneaky:register")
        out = _call(broker, "extension_update_request", name="root")
        self.assertIn("security-critical", out)
        self.assertEqual(self.sent, [])

    def test_repo_the_agent_can_write_is_refused(self):
        self.publish("second")
        cfg = self.config()
        text = cfg.read_text().replace(str(self.tmp / "workspace"), str(self.repo))
        cfg.write_text(text)
        broker = build(cfg)
        out = _call(broker, "extension_update_request", name="tool")
        self.assertIn("Refused", out)
        self.assertIn("agent can write", out)

    def test_policy_denies_request_and_apply_under_taint_and_cron(self):
        pol = self.tmp / "policy.toml"
        shutil.copy(ROOT / "examples" / "policy.toml", pol)
        os.chmod(pol, 0o600)
        state = self.tmp / "state"
        state.mkdir(mode=0o700, exist_ok=True)
        turn_file = state / "turn.json"
        broker = build(self.config(f'policy_file = "{pol}"\nturn_file = "{turn_file}"'))
        self.publish("second")
        for trigger, tainted in (("user", True), ("cron", False)):
            now = time.time()
            turn_file.write_text(json.dumps({"v": 2, "sessions": {}, "turns": {"t1": {
                "session": "s1", "trigger": trigger, "started_at": now, "active": True,
                "tainted_by": {"gmail_read": now} if tainted else {}}}}))
            os.chmod(turn_file, 0o600)
            for tool, args in (("extension_update_request", {"name": "tool"}),
                               ("extension_update_apply", {"request_id": "12345678", "code": "000000"})):
                self.assertIn("Refused by broker policy", _call(broker, tool, **args), (tool, trigger))
        self.assertEqual(self.sent, [])


if __name__ == "__main__":
    unittest.main()
