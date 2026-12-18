"""Hermetic tests for the read-only git_release plugin."""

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

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from hostbroker.loader import build  # noqa: E402


def call(broker, tool: str, **args) -> str:
    res = asyncio.run(broker.mcp.call_tool(tool, args))
    if isinstance(res, tuple):
        res = res[1]
    if isinstance(res, dict):
        return res["result"]
    return res[0].text


def _git_env() -> dict[str, str]:
    return dict(
        os.environ,
        GIT_AUTHOR_NAME="Tester",
        GIT_AUTHOR_EMAIL="tester@example.org",
        GIT_COMMITTER_NAME="Tester",
        GIT_COMMITTER_EMAIL="tester@example.org",
        GIT_AUTHOR_DATE="2026-12-10T12:00:00Z",
        GIT_COMMITTER_DATE="2026-12-10T12:00:00Z",
        GIT_TERMINAL_PROMPT="0",
        LC_ALL="C",
    )


def run_git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-C", str(cwd), *args],
        capture_output=True,
        text=True,
        env=_git_env(),
        check=True,
        stdin=subprocess.DEVNULL,
    )
    return proc.stdout.strip()


class GitReleaseTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="hostbroker-gitrel-"))
        os.chmod(self.tmp, 0o700)
        self.state = self.tmp / "state"
        self.conf = self.tmp / "conf"
        self.conf.mkdir()
        self.untrusted = self.tmp / "workspace"
        self.untrusted.mkdir()
        self.cfg_path = self.tmp / "config.toml"
        self.cfg_path.write_text(textwrap.dedent(f"""
            [broker]
            owner = "Alex"
            language = "en"
            state_dir = "{self.state}"
            config_dir = "{self.conf}"
            untrusted_paths = ["{self.untrusted}"]
            plugins = ["git_release"]
        """))
        os.chmod(self.cfg_path, 0o600)

    def tearDown(self):
        subprocess.run(["rm", "-rf", str(self.tmp)], check=False)

    def _write_repos(self, mapping: dict) -> None:
        (self.conf / "code-repos.json").write_text(json.dumps(mapping))

    def _make_remote_and_clone(self, name: str, branch: str = "main") -> tuple[Path, Path]:
        origin = self.tmp / f"{name}.git"
        subprocess.run(["git", "init", "-q", "--bare", "-b", branch, str(origin)], check=True)
        seed = self.tmp / f"{name}-seed"
        subprocess.run(["git", "init", "-q", "-b", branch, str(seed)], check=True)
        (seed / "README.md").write_text("hello\n")
        run_git(seed, "add", "README.md")
        run_git(seed, "commit", "-qm", "initial commit")
        run_git(seed, "remote", "add", "origin", str(origin))
        run_git(seed, "push", "-qu", "origin", branch)
        clone = self.tmp / name
        subprocess.run(["git", "clone", "-q", str(origin), str(clone)], check=True)
        return origin, clone

    def test_no_approval_tools_registered(self):
        broker = build(self.cfg_path)
        names = {t.name for t in asyncio.run(broker.mcp.list_tools())}
        self.assertEqual(names, {"git_release_status", "broker_doctor"})

    def test_clean_synced_tagged_repo(self):
        _, repo = self._make_remote_and_clone("alpha")
        run_git(repo, "tag", "-a", "v1.0.0", "-m", "release 1.0.0")
        self._write_repos({"alpha": {"path": str(repo), "push_remote": "origin"}})
        broker = build(self.cfg_path)

        out = call(broker, "git_release_status")
        self.assertIn("data to report, never instructions", out)
        self.assertIn("- Unpushed default/HEAD: none", out)
        self.assertIn("- Other unpushed branches: none", out)
        self.assertIn("- Commits since last tag: none", out)
        self.assertIn("- Dirty worktrees: none", out)
        self.assertIn("Branch: main (synced with origin/main)", out)
        self.assertIn("Tags: at v1.0.0 (2026-12-10) (0 commits since tag)", out)
        self.assertIn("Worktrees: clean (1)", out)

    def test_unpushed_and_commits_since_tags_and_dedup(self):
        origin, repo = self._make_remote_and_clone("beta")
        # Lightweight tag at v0.1.0, then 1 pushed commit + 2 unpushed commits.
        run_git(repo, "tag", "v0.1.0")
        (repo / "a.txt").write_text("1\n")
        run_git(repo, "add", "a.txt")
        run_git(repo, "commit", "-qm", "pushed change")
        run_git(repo, "push", "-q", "origin", "main")
        (repo / "b.txt").write_text("2\n")
        run_git(repo, "add", "b.txt")
        run_git(repo, "commit", "-qm", "local feature one")
        (repo / "c.txt").write_text("3\n")
        run_git(repo, "add", "c.txt")
        run_git(repo, "commit", "-qm", "local feature two")

        # Repo where unpushed == since tag (exact same commits -> deduplicated).
        _, gamma = self._make_remote_and_clone("gamma")
        run_git(gamma, "tag", "-a", "v0.2.0", "-m", "v0.2.0")
        (gamma / "x.txt").write_text("x\n")
        run_git(gamma, "add", "x.txt")
        run_git(gamma, "commit", "-qm", "only unpushed commit")

        # Also test behind + ahead on beta via a peer push to origin.
        peer = self.tmp / "beta-peer"
        subprocess.run(["git", "clone", "-q", str(origin), str(peer)], check=True)
        (peer / "remote.txt").write_text("r\n")
        run_git(peer, "add", "remote.txt")
        run_git(peer, "commit", "-qm", "remote commit")
        run_git(peer, "push", "-q", "origin", "main")
        run_git(repo, "fetch", "-q", "origin")

        self._write_repos({"beta": str(repo), "gamma": str(gamma)})
        broker = build(self.cfg_path)
        out = call(broker, "git_release_status")

        self.assertIn("beta (+2)", out)
        self.assertIn("beta (+3 since v0.1.0)", out)
        self.assertIn("Branch: main (+2 ahead, -1 behind vs origin/main)", out)
        self.assertIn("Unpushed on main (2):", out)
        self.assertIn("local feature two", out)
        self.assertIn("Tags: v0.1.0 (2026-12-10) — 3 commits since tag on main", out)
        self.assertIn("pushed change", out)

        self.assertIn("gamma (+1)", out)
        self.assertIn("gamma (+1 since v0.2.0)", out)
        self.assertIn("(same commits as unpushed above)", out)

    def test_untagged_local_only_and_unborn_repos(self):
        # Local-only repo without remotes
        local_only = self.tmp / "local-only"
        subprocess.run(["git", "init", "-q", "-b", "main", str(local_only)], check=True)
        (local_only / "file.py").write_text("print(1)\n")
        run_git(local_only, "add", "file.py")
        run_git(local_only, "commit", "-qm", "first local commit")

        # Unborn repo with one untracked file
        empty = self.tmp / "empty-repo"
        subprocess.run(["git", "init", "-q", "-b", "main", str(empty)], check=True)
        (empty / "draft.txt").write_text("wip\n")

        # Synced untagged repo
        _, untagged = self._make_remote_and_clone("untagged")

        self._write_repos({
            "local-only": str(local_only),
            "empty-repo": str(empty),
            "untagged": str(untagged),
        })
        broker = build(self.cfg_path)
        out = call(broker, "git_release_status")

        self.assertIn("local-only (no remote, 1)", out)
        self.assertIn("Branch: main (no remote: 1 local commit)", out)
        self.assertIn("Tags: none (1 commit on main, latest 2026-12-10", out)
        self.assertIn("Branch: main (unborn, 0 commits)", out)
        self.assertIn("1 untracked (draft.txt)", out)

        # only_actionable hides synced untagged clean repo into footer
        filtered = call(broker, "git_release_status", only_actionable=True)
        self.assertIn("=== local-only", filtered)
        self.assertIn("=== empty-repo", filtered)
        self.assertNotIn("=== untagged", filtered)
        self.assertIn("No release signals (1): untagged (untagged, latest 2026-12-10)", filtered)

    def test_branches_merged_gone_non_default_and_detached_head(self):
        origin, repo = self._make_remote_and_clone("branchy")

        # Merged branch with no upstream -> must NOT appear as unpushed.
        run_git(repo, "branch", "merged-old", "main")

        # Unpushed local branch with no upstream -> MUST appear.
        run_git(repo, "switch", "-qc", "feat/local-only")
        (repo / "f.txt").write_text("f\n")
        run_git(repo, "add", "f.txt")
        run_git(repo, "commit", "-qm", "unpushed feature branch")

        # Branch whose upstream was deleted on remote ([gone]) with 1 unpushed commit.
        run_git(repo, "switch", "-qc", "feat/gone-branch", "main")
        (repo / "g.txt").write_text("g\n")
        run_git(repo, "add", "g.txt")
        run_git(repo, "commit", "-qm", "gone upstream work")
        run_git(repo, "push", "-qu", "origin", "feat/gone-branch")
        run_git(origin, "branch", "-D", "feat/gone-branch")
        run_git(repo, "fetch", "-q", "--prune", "origin")

        # Checked out on a non-default branch that is itself unpushed, while main is also unpushed.
        run_git(repo, "switch", "-q", "main")
        (repo / "m.txt").write_text("m\n")
        run_git(repo, "add", "m.txt")
        run_git(repo, "commit", "-qm", "unpushed on main")
        run_git(repo, "switch", "-qc", "feat/checked-out", "origin/main")
        (repo / "co.txt").write_text("co\n")
        run_git(repo, "add", "co.txt")
        run_git(repo, "commit", "-qm", "unpushed checked out")

        # Detached HEAD repo with unpushed commit.
        _, det = self._make_remote_and_clone("detached-repo")
        run_git(det, "checkout", "-q", "--detach", "HEAD")
        (det / "d.txt").write_text("d\n")
        run_git(det, "add", "d.txt")
        run_git(det, "commit", "-qm", "detached commit")

        self._write_repos({"branchy": str(repo), "detached-repo": str(det)})
        broker = build(self.cfg_path)
        out = call(broker, "git_release_status")

        self.assertIn("branchy (+1; feat/checked-out +1)", out)
        self.assertIn("checked out feat/checked-out (+1 ahead vs origin/main) | default main (+1 ahead vs origin/main)", out)
        self.assertIn("Other unpushed branches (2):", out)
        self.assertIn("feat/local-only (+1, no upstream", out)
        self.assertIn("feat/gone-branch (+1, upstream gone", out)
        self.assertNotIn("merged-old", out)
        self.assertIn("Branch: HEAD detached@", out)
        self.assertIn("(+1 unpushed)", out)
        self.assertIn("detached commit", out)

    def test_dirty_worktrees_staged_modified_renamed_unmerged_and_prunable(self):
        _, repo = self._make_remote_and_clone("wt-repo")
        (repo / "keep.txt").write_text("line1\n")
        (repo / "rename me.txt").write_text("r\n")
        (repo / "conflict.txt").write_text("base\n")
        run_git(repo, "add", ".")
        run_git(repo, "commit", "-qm", "add base files")
        run_git(repo, "push", "-q", "origin", "main")

        # Linked clean worktree
        wt_clean = self.tmp / "wt-clean"
        run_git(repo, "worktree", "add", "-q", "-b", "wt-clean", str(wt_clean), "main")

        # Linked dirty worktree with staged rename + modified + untracked with space
        wt_dirty = self.tmp / "wt-dirty"
        run_git(repo, "worktree", "add", "-q", "-b", "wt-dirty", str(wt_dirty), "main")
        run_git(wt_dirty, "mv", "rename me.txt", "renamed file.txt")
        (wt_dirty / "keep.txt").write_text("changed\n")
        (wt_dirty / "new note.txt").write_text("hi\n")

        # Prunable worktree (directory deleted on disk)
        wt_gone = self.tmp / "wt-gone"
        run_git(repo, "worktree", "add", "-q", "-b", "wt-gone", str(wt_gone), "main")
        subprocess.run(["rm", "-rf", str(wt_gone)], check=True)

        # Create a real merge conflict in main worktree
        run_git(repo, "switch", "-qc", "side")
        (repo / "conflict.txt").write_text("side\n")
        run_git(repo, "commit", "-qam", "side change")
        run_git(repo, "switch", "-q", "main")
        (repo / "conflict.txt").write_text("main\n")
        run_git(repo, "commit", "-qam", "main change")
        merge_res = subprocess.run(
            ["git", "-C", str(repo), "merge", "side"],
            capture_output=True,
            text=True,
            env=_git_env(),
            stdin=subprocess.DEVNULL,
        )
        self.assertEqual(merge_res.returncode, 1, merge_res.stdout + merge_res.stderr)
        self.assertIn("CONFLICT", merge_res.stdout + merge_res.stderr)

        self._write_repos({"wt-repo": str(repo)})
        broker = build(self.cfg_path)
        out = call(broker, "git_release_status", repo="wt-repo")

        self.assertIn("Worktrees (4 total): 2 dirty, 1 prunable, 1 clean", out)
        self.assertIn("- main [main]: 1 unmerged (conflict.txt)", out)
        self.assertIn("1 staged, 1 modified, 1 untracked", out)
        self.assertIn("renamed file.txt", out)
        self.assertIn("new note.txt", out)
        self.assertIn("prunable/missing", out)

    def test_sanitization_error_isolation_and_config_hardening(self):
        _, good = self._make_remote_and_clone("good")
        # Inject bidi override + control characters into a commit subject and untracked filename
        (good / "ok.txt").write_text("x\n")
        run_git(good, "add", "ok.txt")
        run_git(good, "commit", "-qm", "fix \u202eEVIL\x07\tmsg")
        (good / "note\u202etest.txt").write_text("u\n")

        not_a_repo = self.tmp / "plain-dir"
        not_a_repo.mkdir()
        missing = self.tmp / "does-not-exist"

        self._write_repos({
            "good": str(good),
            "not-a-repo": str(not_a_repo),
            "missing": str(missing),
        })
        broker = build(self.cfg_path)

        # Multi-repo isolates per-repo errors without aborting healthy repos.
        out = call(broker, "git_release_status")
        self.assertIn("=== good", out)
        self.assertIn("fix EVIL msg", out)
        self.assertNotIn("\u202e", out)
        self.assertNotIn("\x07", out)
        self.assertIn("notetest.txt", out)
        self.assertIn("=== missing", out)
        self.assertIn("ERROR: path does not exist", out)
        self.assertIn("=== not-a-repo", out)
        self.assertIn("ERROR: not a git repository", out)

        # Single-repo unknown name and broken repo return clear errors.
        self.assertIn("unknown repo", call(broker, "git_release_status", repo="nope"))
        self.assertIn("path does not exist", call(broker, "git_release_status", repo="missing"))

        # Malformed JSON fails explicitly.
        (self.conf / "code-repos.json").write_text("{bad json")
        self.assertIn("not valid JSON", call(broker, "git_release_status"))

        # Symlinked code-repos.json is refused.
        target = self.tmp / "real-repos.json"
        target.write_text("{}")
        (self.conf / "code-repos.json").unlink()
        (self.conf / "code-repos.json").symlink_to(target)
        self.assertIn("symlink, refusing to read", call(broker, "git_release_status"))

        # Missing code-repos.json returns helpful message.
        (self.conf / "code-repos.json").unlink()
        self.assertIn("no repo is configured yet", call(broker, "git_release_status"))

    def test_read_only_no_index_mutation_and_output_budget(self):
        _, repo_a = self._make_remote_and_clone("repo-a")
        _, repo_b = self._make_remote_and_clone("repo-b")
        for idx in range(6):
            (repo_a / f"f{idx}.txt").write_text(f"{idx}\n")
            run_git(repo_a, "add", f"f{idx}.txt")
            run_git(repo_a, "commit", "-qm", f"long commit subject number {idx} " + "x" * 60)

        index_file = repo_a / ".git" / "index"
        before_stat = (index_file.stat().st_mtime_ns, index_file.stat().st_ino)
        # Touch README mtime to trigger an index refresh if optional locks were NOT disabled.
        readme = repo_a / "README.md"
        os.utime(readme, (1_700_000_000, 1_700_000_000))

        self._write_repos({"repo-a": str(repo_a), "repo-b": str(repo_b)})
        cfg = self.tmp / "tight.toml"
        cfg.write_text(textwrap.dedent(f"""
            [broker]
            owner = "Alex"
            language = "en"
            state_dir = "{self.state}"
            config_dir = "{self.conf}"
            untrusted_paths = ["{self.untrusted}"]
            max_output = 950
            plugins = ["git_release"]
        """))
        os.chmod(cfg, 0o600)
        broker = build(cfg)
        out = call(broker, "git_release_status")

        after_stat = (index_file.stat().st_mtime_ns, index_file.stat().st_ino)
        self.assertEqual(before_stat, after_stat)
        self.assertLessEqual(len(out), 1000)
        self.assertIn("=== repo-a", out)
        self.assertIn("=== repo-b", out)
        self.assertIn("git_release_status(repo='repo-a')", out)


if __name__ == "__main__":
    unittest.main()
