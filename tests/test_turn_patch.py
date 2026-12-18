"""Hermetic unit tests for hostbroker.turn_patch."""

from __future__ import annotations

import contextlib
import io
import os
import stat
import tempfile
import unittest
from pathlib import Path

from hostbroker import policy, turn_patch

SAMPLE_LOOP = """\
class AgentLoop:
    async def _process_message(self, ctx, logger):
        with logger.contextualize(turn_id=ctx.turn_id, session_key=ctx.session_key):
            return await self._run(ctx)
"""

SAMPLE_EXEC = """\
async def run_tool(hook, context, tool_call, tool, params):
    result = await tool.execute(**params)
    await hook.after_execute_tool(context, tool_call, tool, params, result)
    return result
"""

SAMPLE_MCP = """\
from typing import Any


class MCPTool:
    async def execute(self, **kwargs: Any) -> str:
        result = await self._request_with_recovery(
            lambda session: session.call_tool(self._original_name, arguments=kwargs),
        )
        return str(result)
"""


def _make_fake_pkg(root: Path) -> Path:
    pkg = root / "nanobot"
    (pkg / "agent" / "tools").mkdir(parents=True)
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "agent" / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "agent" / "tools" / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "agent" / "loop.py").write_text(SAMPLE_LOOP, encoding="utf-8")
    (pkg / "agent" / "tools" / "execution.py").write_text(SAMPLE_EXEC, encoding="utf-8")
    (pkg / "agent" / "tools" / "mcp.py").write_text(SAMPLE_MCP, encoding="utf-8")
    return pkg


def _run_cli(*argv: str) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        rc = turn_patch.main(list(argv))
    return rc, out.getvalue(), err.getvalue()


class TurnPatchTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="turn-patch-test-")
        self.root = Path(self._tmp.name)
        self.pkg = _make_fake_pkg(self.root)
        self.backup_root = self.root / "backups"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_apply_idempotent_and_backup_before_first_edit(self) -> None:
        rc, out, err = _run_cli(
            "--apply", "--pkg", str(self.pkg), "--backup-dir", str(self.backup_root),
        )
        self.assertEqual(rc, 0, err)
        self.assertEqual(out.strip(), "applied")

        # Pre-patch backup contains exact original copies of all 3 targets.
        backup_dirs = list(self.backup_root.iterdir())
        self.assertEqual(len(backup_dirs), 1)
        bdir = backup_dirs[0]
        self.assertEqual((bdir / "agent" / "loop.py").read_text("utf-8"), SAMPLE_LOOP)
        self.assertEqual((bdir / "agent" / "tools" / "execution.py").read_text("utf-8"), SAMPLE_EXEC)
        self.assertEqual((bdir / "agent" / "tools" / "mcp.py").read_text("utf-8"), SAMPLE_MCP)

        # Payload installed with 0644 and markers present in all 3 files.
        payload = self.pkg / "agent" / "turn_context.py"
        self.assertTrue(payload.is_file())
        self.assertEqual(stat.S_IMODE(payload.stat().st_mode), 0o644)
        self.assertEqual(payload.read_text("utf-8"), turn_patch.render_payload(None))
        for rel in turn_patch.TARGET_FILES:
            text = (self.pkg / rel).read_text("utf-8")
            self.assertIn(turn_patch.MARKER, text, rel)
            self.assertIn(turn_patch.END_MARKER, text, rel)

        first_pass = {
            rel: (self.pkg / rel).read_bytes()
            for rel in (*turn_patch.TARGET_FILES, "agent/turn_context.py")
        }

        # Second --apply is a byte-for-byte no-op and does not create another backup.
        rc2, out2, err2 = _run_cli(
            "--apply", "--pkg", str(self.pkg), "--backup-dir", str(self.backup_root),
        )
        self.assertEqual(rc2, 0, err2)
        self.assertEqual(out2.strip(), "applied")
        self.assertEqual(list(self.backup_root.iterdir()), backup_dirs)
        for rel, expected in first_pass.items():
            self.assertEqual((self.pkg / rel).read_bytes(), expected, rel)

    def test_check_ok_missing_hook_stale_payload_and_turn_file_mismatch(self) -> None:
        tf_a = self.root / "state-a" / "turn.json"
        tf_b = self.root / "state-b" / "turn.json"
        cfg_a = self.root / "broker-a.toml"
        cfg_b = self.root / "broker-b.toml"
        cfg_a.write_text(f'[broker]\nturn_file = "{tf_a}"\n', encoding="utf-8")
        cfg_b.write_text(f'[broker]\nturn_file = "{tf_b}"\n', encoding="utf-8")

        # Unpatched -> exit 1
        rc, _, err = _run_cli("--check", "--pkg", str(self.pkg), "--turn-file", str(tf_a))
        self.assertEqual(rc, 1)
        self.assertIn("missing", err)

        # Apply with tf_a
        rc, _, err = _run_cli(
            "--apply", "--pkg", str(self.pkg), "--turn-file", str(tf_a),
            "--backup-dir", str(self.backup_root),
        )
        self.assertEqual(rc, 0, err)

        # Matching --turn-file and matching --config -> exit 0
        rc, out, err = _run_cli("--check", "--pkg", str(self.pkg), "--turn-file", str(tf_a))
        self.assertEqual(rc, 0, err)
        self.assertEqual(out.strip(), "ok")

        rc, out, err = _run_cli("--check", "--pkg", str(self.pkg), "--config", str(cfg_a))
        self.assertEqual(rc, 0, err)
        self.assertEqual(out.strip(), "ok")

        # Mismatched --turn-file, mismatched --config, and omitted --turn-file -> exit 1
        rc, _, err = _run_cli("--check", "--pkg", str(self.pkg), "--turn-file", str(tf_b))
        self.assertEqual(rc, 1)
        self.assertIn("turn_context.py", err)

        rc, _, err = _run_cli("--check", "--pkg", str(self.pkg), "--config", str(cfg_b))
        self.assertEqual(rc, 1)
        self.assertIn("turn_context.py", err)

        rc, _, _ = _run_cli("--check", "--pkg", str(self.pkg))
        self.assertEqual(rc, 1)

        # Stale/edited turn_context.py -> exit 1
        payload = self.pkg / "agent" / "turn_context.py"
        payload.write_text(payload.read_text("utf-8") + "# local drift\n", encoding="utf-8")
        rc, _, err = _run_cli("--check", "--pkg", str(self.pkg), "--turn-file", str(tf_a))
        self.assertEqual(rc, 1)
        self.assertIn("outdated", err)

        # Re-apply restores turn_context.py
        rc, _, err = _run_cli(
            "--apply", "--pkg", str(self.pkg), "--turn-file", str(tf_a),
            "--backup-dir", str(self.backup_root),
        )
        self.assertEqual(rc, 0, err)

        # Missing hook in any single target file -> exit 1
        originals = {
            "agent/loop.py": SAMPLE_LOOP,
            "agent/tools/execution.py": SAMPLE_EXEC,
            "agent/tools/mcp.py": SAMPLE_MCP,
        }
        for rel, orig in originals.items():
            saved = (self.pkg / rel).read_bytes()
            (self.pkg / rel).write_text(orig, encoding="utf-8")
            rc, _, err = _run_cli("--check", "--pkg", str(self.pkg), "--turn-file", str(tf_a))
            self.assertEqual(rc, 1, rel)
            self.assertIn(rel, err)
            (self.pkg / rel).write_bytes(saved)

    def test_remove_restores_exact_bytes_and_deletes_turn_context(self) -> None:
        originals = {rel: (self.pkg / rel).read_bytes() for rel in turn_patch.TARGET_FILES}

        rc, _, err = _run_cli(
            "--apply", "--pkg", str(self.pkg), "--backup-dir", str(self.backup_root),
        )
        self.assertEqual(rc, 0, err)
        self.assertTrue((self.pkg / "agent" / "turn_context.py").is_file())

        rc, out, err = _run_cli("--remove", "--pkg", str(self.pkg))
        self.assertEqual(rc, 0, err)
        self.assertEqual(out.strip(), "removed")

        for rel, expected in originals.items():
            self.assertEqual((self.pkg / rel).read_bytes(), expected, rel)
        self.assertFalse((self.pkg / "agent" / "turn_context.py").exists())

        rc, _, _ = _run_cli("--check", "--pkg", str(self.pkg))
        self.assertEqual(rc, 1)

    def test_atomic_refusal_when_one_anchor_fails(self) -> None:
        # Break the 3rd anchor (mcp.py) so loop.py and execution.py would have matched.
        broken_mcp = SAMPLE_MCP.replace("arguments=kwargs", "args=kwargs")
        (self.pkg / "agent" / "tools" / "mcp.py").write_text(broken_mcp, encoding="utf-8")
        before = {rel: (self.pkg / rel).read_bytes() for rel in turn_patch.TARGET_FILES}

        rc, _, err = _run_cli(
            "--apply", "--pkg", str(self.pkg), "--backup-dir", str(self.backup_root),
        )
        self.assertEqual(rc, 1)
        self.assertIn("anchor not found", err)

        # No file was modified, turn_context.py was not created, no backup was made.
        for rel, expected in before.items():
            self.assertEqual((self.pkg / rel).read_bytes(), expected, rel)
        self.assertFalse((self.pkg / "agent" / "turn_context.py").exists())
        self.assertFalse(self.backup_root.exists())

    def test_config_resolution(self) -> None:
        # 1. Explicit [broker] turn_file
        cfg1 = self.root / "c1.toml"
        tf1 = self.root / "explicit" / "turn.json"
        cfg1.write_text(f'[broker]\nturn_file = "{tf1}"\n', encoding="utf-8")
        self.assertEqual(turn_patch.resolve_turn_file(cfg1), tf1.resolve())

        # 2. [broker] state_dir fallback
        cfg2 = self.root / "c2.toml"
        sd2 = self.root / "custom-state"
        cfg2.write_text(f'[broker]\nstate_dir = "{sd2}"\n', encoding="utf-8")
        self.assertEqual(turn_patch.resolve_turn_file(cfg2), (sd2 / "turn.json").resolve())

        # 3. [broker] data_name + XDG_STATE_HOME fallback
        cfg3 = self.root / "c3.toml"
        cfg3.write_text('[broker]\ndata_name = "my-broker"\n', encoding="utf-8")
        xdg_state = self.root / "xdg-state"
        prev = os.environ.get("XDG_STATE_HOME")
        try:
            os.environ["XDG_STATE_HOME"] = str(xdg_state)
            self.assertEqual(
                turn_patch.resolve_turn_file(cfg3),
                (xdg_state / "my-broker" / "turn.json").resolve(),
            )
            # 4. Default data_name when unset
            cfg4 = self.root / "c4.toml"
            cfg4.write_text("[broker]\n", encoding="utf-8")
            self.assertEqual(
                turn_patch.resolve_turn_file(cfg4),
                (xdg_state / "nanobot-host-broker" / "turn.json").resolve(),
            )
        finally:
            if prev is None:
                os.environ.pop("XDG_STATE_HOME", None)
            else:
                os.environ["XDG_STATE_HOME"] = prev

        # 5. End-to-end --apply --config stamps DEFAULT_TURN_FILE
        rc, _, err = _run_cli(
            "--apply", "--pkg", str(self.pkg), "--config", str(cfg1),
            "--backup-dir", str(self.backup_root),
        )
        self.assertEqual(rc, 0, err)
        installed = (self.pkg / "agent" / "turn_context.py").read_text("utf-8")
        self.assertIn(f"DEFAULT_TURN_FILE = Path({str(tf1.resolve())!r})", installed)

    def test_upgrade_from_legacy_marker_header(self) -> None:
        # Simulate an older shell-script patch header in mcp.py and loop.py.
        legacy_mcp = SAMPLE_MCP.replace(
            turn_patch.MCP_ANCHOR,
            turn_patch.MCP_PATCHED.replace("(hostbroker.turn_patch)", "(legacy-script)"),
            1,
        )
        (self.pkg / "agent" / "tools" / "mcp.py").write_text(legacy_mcp, encoding="utf-8")

        rc, _, err = _run_cli(
            "--apply", "--pkg", str(self.pkg), "--backup-dir", str(self.backup_root),
        )
        self.assertEqual(rc, 0, err)
        self.assertIn("(hostbroker.turn_patch)", (self.pkg / "agent" / "tools" / "mcp.py").read_text("utf-8"))

        rc, _, err = _run_cli("--remove", "--pkg", str(self.pkg))
        self.assertEqual(rc, 0, err)
        self.assertEqual((self.pkg / "agent" / "tools" / "mcp.py").read_text("utf-8"), SAMPLE_MCP)

    def test_example_policy_is_valid(self) -> None:
        example = Path(__file__).resolve().parent.parent / "examples" / "policy.toml"
        data = policy.load(example)
        self.assertEqual(data["tools"]["gmail_draft_create"]["when_tainted"], "confirm")
        self.assertEqual(data["tools"]["root_request"]["when_cron"], "deny")
        self.assertEqual(data["tools"]["root_request"]["when_unknown"], "deny")
        self.assertEqual(data["tools"]["gateway_restart"]["when_cron"], "deny")
        self.assertEqual(data["tools"]["gateway_restart"]["when_unknown"], "deny")


if __name__ == "__main__":
    unittest.main()
