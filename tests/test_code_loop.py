"""Local end-to-end loop. All Git endpoints, approval codes and Codex calls are fixtures."""
import json
import os
import subprocess
import time
import unittest
from unittest.mock import patch

from test_hostbroker import Base, build, call
from hostbroker import codexbox
from hostbroker.plugins import codetask as ct


class Loop(Base):
    def git(self, *args):
        return subprocess.check_output(["git", "-C", str(self.repo), "-c", "user.name=T",
                                        "-c", "user.email=t@example.org", *args], text=True).strip()

    def setUp(self):
        super().setUp()
        self.repo = self.tmp / "repo"
        self.repo.mkdir()
        self.git("init", "-q", "-b", "main")
        (self.repo / "a b").write_text("original\n")
        self.git("add", ".")
        self.git("commit", "-qm", "base")
        self.remote = str(self.tmp / "remote.git")
        self.git("clone", "--bare", "-q", ".", self.remote)
        self.git("remote", "add", "origin", self.remote)
        self.policy = dict(path=str(self.repo), allow_push=True, push_url=self.remote)
        self.configure()
        self.exe = self.tmp / "codex"
        self.exe.write_text("""#!/bin/sh
while [ "$1" != "-o" ]; do shift; done
echo added >> "a b"
echo 'summary' > "$2"
""")
        self.exe.chmod(0o700)
        # The bwrap box is covered in test_codexbox; here Codex runs unboxed.
        def argv(codex, wt, stage, prompt):
            return [str(codex), "exec", "-o", str(stage / codexbox.LAST), prompt]
        for name, fake in (("argv", argv), ("stage", lambda stage: stage.mkdir(mode=0o700))):
            patcher = patch.object(codexbox, name, fake)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.b = build(self.config(f'[telegram]\nbuttons=true\n[plugins.codetask]\ncodex="{self.exe}"\n',
                                   plugins=("codetask",)))

    def configure(self):
        (self.conf / "code-repos.json").write_text(json.dumps({"r": self.policy}))

    def tool(self, name, **args):
        return call(self.b, "code_task_" + name, **args)

    def start(self):
        self.tool("request", repo="r", task="Make a change and check it carefully." * 12)
        _, self.rid, code = self.calls[-1]["monospace"].split()
        self.assertIn("started", self.tool("run", request_id=self.rid, code=code))
        self.wait(1)

    def wait(self, rev):
        for _ in range(300):
            if self.calls[-1]["monospace"] == "" and self.info["revision"] == rev:
                return
            time.sleep(.025)
        self.fail(str(self.sent))

    @property
    def info(self):
        return ct._runs()[self.rid]

    def request(self, name, **kwargs):
        result = self.tool(name, run_id=self.rid, revision=self.info["revision"], **kwargs)
        self.assertIn("code_task_apply", result)
        kind, rid, code = self.calls[-1]["monospace"].split()
        self.assertEqual(kind, "revision")
        return dict(request_id=rid, code=code)

    def test_roundtrip(self):
        self.start()
        self.assertGreater(len(self.info["task"]), 300)
        self.assertIn(self.rid, self.tool("list"))
        self.assertIn(f"review {self.rid} 1 diff", str(self.calls[-1]))
        old = self.request("push")
        self.assertIn("without passing", self.sent[-1])
        wt = self.info["worktree"]
        self.assertIn("started", self.tool("apply", **self.request("followup", instruction="again")))
        self.wait(2)
        self.assertEqual(wt, self.info["worktree"])
        self.assertEqual(len(self.info["history"]), 2)
        self.assertIn("stale", self.tool("apply", **old))
        for scope, count in (("latest", 1), ("all", 2)):
            result = self.tool("diff", run_id=self.rid, view="patch", file="a b", scope=scope)
            self.assertEqual(result.count("+added"), count, result)
        approval = self.request("push")
        self.assertIn("pushed", self.tool("apply", **approval))
        self.assertIn("expired", self.tool("apply", **approval))
        ref = "refs/heads/" + self.info["branch"]
        self.assertIn(self.info["published"], self.git("ls-remote", self.remote, ref))
        self.assertIn("discarded", self.tool("apply", **self.request("discard")))
        self.assertFalse(os.path.exists(wt))
        self.assertIn(self.info["published"], self.git("ls-remote", self.remote, ref))
        self.assertEqual(self.git("rev-parse", self.info["recovery"]), self.info["head"])
        self.assertIn("discarded", self.tool("status", run_id=self.rid))
        self.assertEqual(self.git("status", "--porcelain"), "")

    def test_approval_drift(self):
        self.start()
        approval = self.request("push")
        self.git("remote", "set-url", "--push", "origin", str(self.tmp / "other"))
        self.assertIn("pin", self.tool("apply", **approval))
        approval = self.request("discard")
        with open(self.info["worktree"] + "/untracked", "w") as out:
            out.write("mine")
        self.assertIn("dirty", self.tool("apply", **approval))
        self.assertTrue(os.path.isdir(self.info["worktree"]))

    def test_unpublished_base(self):
        self.git("commit", "--allow-empty", "-qm", "local only")
        self.start()
        self.assertIn("base not confirmed", self.tool("apply", **self.request("push")))
        self.assertFalse(self.git("ls-remote", self.remote, self.info["branch"]))

    def test_failure_even_with_summary(self):
        with self.exe.open("a") as out:
            out.write("exit 124\n")
        self.start()
        self.assertEqual(self.info["state"], "failed")
        self.assertIn("timed out", self.sent[-1])
        self.assertIn("no publishable", self.tool("push", run_id=self.rid, revision=1))

    def test_redact_and_paginate(self):
        with self.exe.open("a") as out:
            out.write("echo 'TOKEN=hidden' >> 'a b'\nseq 1500 >> 'a b'\n")
        self.start()
        data = self.tool("diff", run_id=self.rid, view="patch")
        self.assertNotIn("hidden", data)
        self.assertIn("offset=3000", data)
        self.assertIn("+800", self.tool("diff", run_id=self.rid, view="patch", offset=3000))

    def test_stopped_watcher(self):
        with patch.object(ct, "_watch", lambda rid, rev, proc: proc.wait()):
            self.tool("request", repo="r", task="Check the original and make a change")
            _, self.rid, code = self.calls[-1]["monospace"].split()
            self.tool("run", request_id=self.rid, code=code)
            for _ in range(100):
                if not ct._alive(self.info["pid"]):
                    break
                time.sleep(.02)
        self.assertIn("ready", self.tool("status", run_id=self.rid))
        self.assertEqual(self.info["rc"], 0)
        self.assertEqual(len(self.sent), 2)
        self.assertFalse(self.info["notice_pending"])

    @unittest.skipUnless(os.getenv("TEST_CODE_BWRAP"), "requires host user namespaces")
    def test_isolated_tests(self):
        self.policy["verify"] = ["sh", "-ec", "test -f 'a b'; test ! -e .git; echo verified; touch new"]
        self.configure()
        self.start()
        self.assertIn("verified", self.tool("diff", run_id=self.rid, view="tests"))
        self.assertEqual(self.info["tests"], "passed")
        self.assertFalse(os.path.exists(self.info["worktree"] + "/new"))
        meta = ct._meta(self.rid, 1)
        for command, expected in ((["false"], "failed"), (["sleep", "5"], "timed out")):
            outcome, _ = ct._verify(self.repo, meta, dict(verify=command, verify_timeout_seconds=1))
            self.assertEqual(outcome, expected)

    def test_disabled_push_and_ignored_discard(self):
        self.policy = str(self.repo)
        self.configure()
        self.start()
        self.assertIn("push disabled", self.tool("push", run_id=self.rid, revision=1))
        with open(self.repo / ".git/info/exclude", "a") as out:
            out.write("\nsecret.cache\n")
        with open(self.info["worktree"] + "/secret.cache", "w") as out:
            out.write("mine")
        self.assertIn("ignored files", self.tool("discard", run_id=self.rid, revision=1))

    def test_second_push_and_recovery_expiry(self):
        self.start()
        first = self.rid
        self.assertIn("pushed", self.tool("apply", **self.request("push")))
        self.tool("apply", **self.request("followup", instruction="try again"))
        self.wait(2)
        self.assertIn("pushed", self.tool("apply", **self.request("push")))
        self.assertIn(self.info["published"], self.git("ls-remote", self.remote, self.info["branch"]))
        self.tool("apply", **self.request("discard"))
        records = ct._runs()
        recovery = records[first]["recovery"]
        records[first]["expires"] = 0
        ct.core.write_json(ct._runs_file(), records)
        self.start()
        self.assertIn("discarded", self.tool("apply", **self.request("discard")))
        self.assertNotIn("recovery", ct._runs()[first])
        self.assertFalse(self.git("for-each-ref", recovery))

    def test_legacy_and_missing(self):
        self.start()
        records = ct._runs()
        info = records[self.rid]
        info.pop("revision")
        info.pop("head")
        info["state"] = "done"
        ct.core.write_json(ct._runs_file(), records)
        self.assertIn("legacy read-only", self.tool("status", run_id=self.rid))
        self.assertIn("+added", self.tool("diff", run_id=self.rid, view="patch"))
        self.assertIn("read only", self.tool("discard", run_id=self.rid, revision=0))
        self.git("worktree", "remove", info["worktree"])
        self.assertIn("missing", self.tool("status", run_id=self.rid))

    def test_expired_or_refused_action(self):
        self.start()
        approval = self.request("discard")
        with patch("time.time", return_value=time.time() + 7201):
            self.assertIn("expired", self.tool("apply", **approval))
        approval = self.request("discard")
        call(self.b, "approval_refuse", request_id=approval["request_id"])
        self.assertIn("expired", self.tool("apply", **approval))
        self.assertTrue(os.path.isdir(self.info["worktree"]))

    def test_branch_drift_after_approval(self):
        self.start()
        approval = self.request("push")
        self.git("-C", self.info["worktree"], "commit", "--allow-empty", "-qm", "external edit")
        self.assertIn("branch changed", self.tool("apply", **approval))
        self.assertFalse(self.git("ls-remote", self.remote, self.info["branch"]))

    def follow(self, script):
        self.exe.write_text("#!/bin/sh\n" + script + "\n")
        rev = self.info["revision"] + 1
        self.assertIn("started", self.tool("apply", **self.request("followup", instruction="continue")))
        self.wait(rev)

    def test_only_reviewed_tree_reaches_remote(self):
        self.exe.write_text("#!/bin/sh\necho temporary > scratch.txt\n")
        self.start()
        private = self.info["head"]
        self.follow("unlink scratch.txt")
        self.assertIn("no publishable", self.tool("push", run_id=self.rid, revision=2))
        self.assertNotIn(" push", str(self.calls[-1]))
        self.follow("echo final >> 'a b'")
        approval = self.request("push")
        message = self.sent[-1]
        self.assertIn("pushed", self.tool("apply", **approval))
        public = self.info["published"]
        self.assertIn(public, message)
        self.assertEqual(self.git("rev-parse", public + "^"), self.info["base"])
        self.assertEqual(self.git("rev-parse", public + "^{tree}"), self.git("rev-parse", self.info["head"] + "^{tree}"))
        self.assertNotIn(private, self.git("--git-dir=" + self.remote, "rev-list", "--all"))
        self.follow("echo another >> 'a b'")
        patch_text = self.tool("diff", run_id=self.rid, view="patch", scope="publish")
        self.assertIn("+another", patch_text)
        self.assertNotIn("+final", patch_text)
        self.assertIn("pushed", self.tool("apply", **self.request("push")))
        self.assertEqual(self.git("rev-parse", self.info["published"] + "^"), public)

    def test_failed_noop_requires_acknowledgment(self):
        with self.exe.open("a") as out:
            out.write("exit 1\n")
        self.start()
        original = self.info["head"]
        self.follow("exit 0")
        self.assertEqual(original, self.info["head"])
        self.assertIn("unresolved failure", self.tool("push", run_id=self.rid, revision=2))
        self.request("push", acknowledge_failure=True)
        self.assertIn("failed run", self.sent[-1])
        self.assertFalse(self.git("ls-remote", self.remote, self.info["branch"]))
        self.policy["verify"] = ["true"]
        self.configure()
        with patch.object(ct, "_verify", return_value=("passed", 0)):
            self.follow("exit 0")
        self.assertNotIn("failed_revision", self.info)
        self.request("push")

    def test_push_receipt_failure_reconciles_without_second_push(self):
        self.start()
        approval = self.request("push")
        write = ct.core.write_json

        def fail_receipt(path, data):
            if path == ct._runs_file() and data[self.rid].get("published"):
                raise OSError("disk full")
            write(path, data)

        with patch.object(ct.core, "write_json", side_effect=fail_receipt):
            self.assertIn("uncertain", self.tool("apply", **approval))
        self.assertEqual(self.info["state"], "pushing")
        tip = self.info["operation"]["candidate"]
        self.assertIn(tip, self.git("ls-remote", self.remote, self.info["branch"]))
        with patch.object(ct, "_execute", side_effect=AssertionError("repeated push")):
            self.assertIn("pushed", self.tool("status", run_id=self.rid))
        self.assertEqual(self.info["published"], tip)
        self.assertIn("expired", self.tool("apply", **approval))

    def test_interrupted_discard(self):
        self.start()
        approval = self.request("discard")
        git = ct._git

        def fail_delete(repo, *args, **kwargs):
            if args[:2] == ("update-ref", "-d"):
                raise ct.CodeTaskError("ref locked")
            return git(repo, *args, **kwargs)

        with patch.object(ct, "_git", side_effect=fail_delete):
            self.assertIn("uncertain", self.tool("apply", **approval))
        self.assertEqual(self.info["state"], "discarding")
        self.assertFalse(os.path.exists(self.info["worktree"]))
        self.assertIn("discarded", self.tool("status", run_id=self.rid))
        self.assertEqual(self.git("rev-parse", self.info["recovery"]), self.info["head"])
        self.assertFalse(self.git("for-each-ref", "refs/heads/" + self.info["branch"]))

    def test_failed_launch_can_retry(self):
        self.start()
        approval = self.request("followup", instruction="do more")
        popen = subprocess.Popen

        def fail_shell(argv, *args, **kwargs):
            if argv[0] == "sh":
                raise OSError("unable to launch")
            return popen(argv, *args, **kwargs)

        with patch.object(subprocess, "Popen", side_effect=fail_shell):
            self.assertIn("launch failed", self.tool("apply", **approval))
        self.assertEqual(self.info["state"], "failed")
        self.follow("echo recovered >> 'a b'")
        self.assertEqual(self.info["revision"], 3)
        self.assertIn("+recovered", self.tool("diff", run_id=self.rid, view="patch"))

    def test_complete_approval_or_reject(self):
        task = "a" * 2500 + " check the final file"
        self.tool("request", repo="r", task=task)
        self.assertIn(task, self.sent[-1])
        self.assertIn("too long", self.tool("request", repo="r", task="🙂" * 1501))
        self.assertEqual(len(self.sent), 1)

    def test_startup_retries_missing_receipt(self):
        self.start()
        runs = ct._runs()
        runs[self.rid]["notice_pending"] = True
        ct.core.write_json(ct._runs_file(), runs)
        with patch.object(ct.core, "telegram_send", side_effect=OSError("offline")):
            ct._deliver(self.rid, 1)
        self.assertTrue(self.info["notice_pending"])
        before = len(self.sent)
        for callback in self.b.startup:
            callback()
        for _ in range(100):
            if not self.info["notice_pending"]:
                break
            time.sleep(.02)
        self.assertFalse(self.info["notice_pending"])
        self.tool("status", run_id=self.rid)
        self.assertEqual(len(self.sent), before + 1)

    def test_interruption_before_effect_requires_new_approval(self):
        self.start()
        git = ct._git

        def interrupt(repo, *args, **kwargs):
            if "push" in args or args[:2] == ("worktree", "remove"):
                raise OSError("interrupted")
            return git(repo, *args, **kwargs)

        for action in ("push", "discard"):
            approval = self.request(action)
            with patch.object(ct, "_git", side_effect=interrupt):
                self.assertIn("uncertain", self.tool("apply", **approval))
            self.assertIn("fresh approval", self.tool("status", run_id=self.rid))
            self.assertTrue(os.path.isdir(self.info["worktree"]))
            self.assertFalse(self.git("ls-remote", self.remote, self.info["branch"]))
            self.assertIn("expired", self.tool("apply", **approval))
        self.assertIn("discarded", self.tool("apply", **self.request("discard")))

    def test_remote_branch_drift_after_first_publication(self):
        self.start()
        self.tool("apply", **self.request("push"))
        self.follow("echo change >> 'a b'")
        approval = self.request("push")
        ref = "refs/heads/" + self.info["branch"]
        self.git("--git-dir=" + self.remote, "update-ref", "-d", ref)
        self.assertIn("unexpected remote branch", self.tool("apply", **approval))
        self.assertFalse(self.git("ls-remote", self.remote, ref))

    def test_interrupted_legacy_run_has_no_test_metadata(self):
        self.start()
        records = ct._runs()
        info = records[self.rid]
        for field in ("revision", "tests", "history", "head", "notice_pending"):
            info.pop(field)
        info.update(state="running", pid=-1)
        ct.core.write_json(ct._runs_file(), records)
        before = len(self.sent)
        result = self.tool("status", run_id=self.rid)
        self.assertIn("interrupted", result)
        self.assertIn("legacy read-only", result)
        self.assertEqual(len(self.sent), before)

    def test_startup_does_not_repeat_confirmed_delivery(self):
        self.start()
        with ct.core.write_lock():
            self.assertFalse(self.info["notice_pending"])
        with patch.object(ct.threading, "Thread") as thread:
            for callback in self.b.startup:
                callback()
            thread.assert_not_called()

    def test_acceptance_preview_history_and_inheritance(self):
        checks = [{"path": "a b", "op": "equals", "value": "original\nadded\n"},
                  {"path": "a b", "op": "exists"}, {"path": "missing", "op": "absent"},
                  {"path": "a b", "op": "contains", "value": "added"}]
        self.tool("request", repo="r", task="Append one line to the tracked file.", acceptance=checks)
        self.assertIn("Acceptance checks", self.sent[-1])
        self.assertIn("original\\nadded\\n", self.sent[-1])
        _, self.rid, code = self.calls[-1]["monospace"].split()
        self.tool("run", request_id=self.rid, code=code)
        self.wait(1)
        self.assertEqual(self.info["tests"], "passed")
        self.assertEqual(self.info["repo_tests"], "not verified")
        self.assertIn("criteria 4/4", self.sent[-1])
        self.follow("echo another >> 'a b'")
        self.assertEqual(self.info["tests"], "failed")
        self.assertIn("FAIL", self.tool("diff", run_id=self.rid, view="tests"))
        self.assertEqual(self.info["history"][0]["acceptance"], checks)
        self.assertIn("original\\nadded", self.sent[-2])
        approval = self.request("followup", instruction="keep everything", acceptance=checks[1:])
        self.assertNotIn("equals", self.sent[-1])
        self.tool("apply", **approval)
        self.wait(3)
        self.assertEqual(self.info["tests"], "passed")
        self.assertEqual(self.info["history"][2]["acceptance"], checks[1:])
        self.request("followup", instruction="remove expectations", acceptance=[])
        self.assertIn("Remove previous checks", self.sent[-1])

    def test_acceptance_rejects_bad_inputs_before_approval(self):
        for check in (dict(path="/tmp/x", op="exists"), dict(path="../x", op="exists"),
                      dict(path="a", op="execute"), dict(path="a", op="contains", value=""),
                      dict(path="a", op="equals", value="x"*3800),
                      dict(path="a", op="exists", command="true")):
            result = self.tool("request", repo="r", task="Check that a tracked file exists.", acceptance=[check])
            self.assertIn("error", result)
        self.assertEqual(self.sent, [])

    def test_checks_never_follow_links_or_read_worktree(self):
        (self.repo / "link").symlink_to("a b")
        self.git("add", "link")
        self.git("commit", "-qm", "link")
        (self.repo / "a b").write_text("different")
        checks = [dict(path="link", op="exists"), dict(path="link", op="contains", value="original"),
                  dict(path="a b", op="equals", value="original\n"),
                  dict(path="a b", op="equals", value="original\r\n")]
        results = ct.codechecks.evaluate(self.repo, "HEAD", checks, ct._git)
        self.assertEqual([r["passed"] for r in results], [False, False, True, False])

    def test_cache_discard_preserves_real_bytecode_only(self):
        import py_compile
        from pathlib import Path
        (self.repo / ".gitignore").write_text("__pycache__/\n")
        (self.repo / "sample.py").write_text("pass\n")
        self.git("add", ".")
        self.git("commit", "-qm", "python")
        self.start()
        wt = Path(self.info["worktree"])
        cache = Path(py_compile.compile(str(wt / "sample.py"), doraise=True))
        data = cache.read_bytes()
        approval = self.request("discard")
        self.assertIn("caches preserved", self.sent[-1])
        cache.write_bytes(b"important")
        self.assertIn("ignored files", self.tool("apply", **approval))
        self.assertTrue(cache.exists())
        cache.unlink()
        cache.symlink_to(wt / "sample.py")
        self.assertIn("ignored files", self.tool("discard", run_id=self.rid, revision=1))
        cache.unlink()
        cache.write_bytes(data)
        self.assertIn("discarded", self.tool("apply", **self.request("discard")))
        self.assertFalse(wt.exists())
        saved, = ct._meta(self.rid, 1).glob("bytecode-*/__pycache__/*.pyc")
        self.assertEqual(saved.read_bytes(), data)

    @unittest.skipUnless(os.getenv("TEST_CODE_BWRAP"), "requires host user namespaces")
    def test_suite_and_criteria_are_independent(self):
        self.policy["verify"] = ["sh", "-ec", "echo suite; echo forged > 'a b'"]
        self.configure()
        self.start()
        for rev, value, outcome in [(2, "forged", "failed"), (3, "original", "passed")]:
            req = self.request("followup", instruction="continue",
                               acceptance=[dict(path="a b", op="contains", value=value)])
            self.tool("apply", **req)
            self.wait(rev)
            self.assertEqual(self.info["repo_tests"], "passed")
            self.assertEqual(self.info["tests"], outcome)
        self.policy["verify"] = ["false"]
        self.configure()
        self.follow("exit 0")
        self.assertEqual(self.info["repo_tests"], "failed")
        self.assertEqual(self.info["tests"], "failed")
        self.assertIn("PASS", self.tool("diff", run_id=self.rid, view="tests"))
