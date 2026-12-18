"""Apply, check or remove the local turn-context compatibility patch on nanobot-ai.

Usage:
    python -m hostbroker.turn_patch --apply  [--config config.toml | --turn-file PATH] [--pkg DIR]
    python -m hostbroker.turn_patch --check  [--config config.toml | --turn-file PATH] [--pkg DIR]
    python -m hostbroker.turn_patch --remove [--pkg DIR]

Tested against nanobot-ai 0.5.1. Validates every anchor in memory before writing
anything so an upstream change fails cleanly without a half-applied patch.
"""

from __future__ import annotations

import argparse
import importlib.util
import os
import py_compile
import re
import shutil
import sys
import time
from pathlib import Path

from hostbroker.core import xdg_dir
from hostbroker.loader import ConfigError, read_config

MARKER = "# LOCAL PATCH turn-context"
END_MARKER = "# END LOCAL PATCH turn-context"
_BLOCK_RE = re.compile(r"[ \t]*# LOCAL PATCH turn-context.*?# END LOCAL PATCH turn-context\n", re.S)
_DEFAULT_LINE_RE = re.compile(r"^DEFAULT_TURN_FILE = .*$", re.M)

LOOP_ANCHOR = "        with logger.contextualize(turn_id=ctx.turn_id, session_key=ctx.session_key):\n"
LOOP_PATCHED = (
    "        # LOCAL PATCH turn-context (hostbroker.turn_patch)\n"
    "        from nanobot.agent import turn_context as _turn_context\n"
    "        with _turn_context.track_turn(ctx.msg, ctx.session_key), logger.contextualize(turn_id=ctx.turn_id, session_key=ctx.session_key):\n"
    "        # END LOCAL PATCH turn-context\n"
)

EXEC_ANCHOR = "    await hook.after_execute_tool(context, tool_call, tool, params, result)\n"
EXEC_HOOK = (
    "    # LOCAL PATCH turn-context (hostbroker.turn_patch)\n"
    "    from nanobot.agent import turn_context as _turn_context\n"
    "    _turn_context.note_tool(tool_call.name)\n"
    "    # END LOCAL PATCH turn-context\n"
)

MCP_ANCHOR = (
    "    async def execute(self, **kwargs: Any) -> str:\n"
    "        result = await self._request_with_recovery(\n"
    "            lambda session: session.call_tool(self._original_name, arguments=kwargs),\n"
)
MCP_PATCHED = (
    "    async def execute(self, **kwargs: Any) -> str:\n"
    "        # LOCAL PATCH turn-context (hostbroker.turn_patch)\n"
    "        from nanobot.agent import turn_context as _turn_context\n"
    "        _tc_meta = _turn_context.mcp_meta()\n"
    "        # END LOCAL PATCH turn-context\n"
    "        result = await self._request_with_recovery(\n"
    "            lambda session: session.call_tool(self._original_name, arguments=kwargs, meta=_tc_meta),\n"
)
_MCP_STRIP_RE = re.compile(
    r"    async def execute\(self, \*\*kwargs: Any\) -> str:\n"
    r"[ \t]*# LOCAL PATCH turn-context.*?# END LOCAL PATCH turn-context\n"
    r"        result = await self\._request_with_recovery\(\n"
    r"            lambda session: session\.call_tool\(self\._original_name, arguments=kwargs, meta=_tc_meta\),\n",
    re.S,
)

TESTED_NANOBOT = "0.5.1"   # the nanobot-ai version whose anchors this patch matches
TARGET_FILES = ("agent/loop.py", "agent/tools/execution.py", "agent/tools/mcp.py")
PAYLOAD_SRC = Path(__file__).resolve().parent / "helpers" / "turn_context.py"


class PatchError(Exception):
    pass


def find_nanobot_pkg(explicit: str | Path | None = None) -> Path:
    """Locate the installed nanobot package without importing it."""
    if explicit:
        pkg = Path(explicit).expanduser().resolve()
        if not pkg.is_dir():
            raise PatchError(f"nanobot package directory does not exist: {pkg}")
        return pkg
    env_pkg = os.environ.get("NANOBOT_PKG")
    if env_pkg:
        pkg = Path(env_pkg).expanduser().resolve()
        if not pkg.is_dir():
            raise PatchError(f"NANOBOT_PKG directory does not exist: {pkg}")
        return pkg
    spec = importlib.util.find_spec("nanobot")
    if spec is None or not spec.submodule_search_locations:
        raise PatchError("nanobot is not installed in this Python environment (pass --pkg DIR to specify it)")
    return Path(next(iter(spec.submodule_search_locations))).resolve()


def resolve_turn_file(config_path: str | Path | None = None, turn_file: str | Path | None = None) -> Path | None:
    """Resolve an explicit turn_file path from --turn-file or --config, or None for default."""
    if turn_file:
        return Path(os.path.expanduser(os.path.expandvars(str(turn_file)))).resolve()
    if config_path:
        try:
            cfg = read_config(Path(config_path).expanduser().resolve())
        except ConfigError as exc:
            raise PatchError(str(exc)) from exc
        b = cfg.get("broker", {})
        if "turn_file" in b and str(b["turn_file"]).strip():
            return Path(os.path.expanduser(os.path.expandvars(str(b["turn_file"])))).resolve()
        if "state_dir" in b and str(b["state_dir"]).strip():
            return Path(os.path.expanduser(os.path.expandvars(str(b["state_dir"])))).resolve() / "turn.json"
        name = b.get("data_name", "nanobot-host-broker")
        return (xdg_dir("XDG_STATE_HOME", ".local/state") / name / "turn.json").resolve()
    return None


def render_payload(turn_file: Path | None = None) -> str:
    """Return the turn_context.py source, optionally stamping DEFAULT_TURN_FILE."""
    src = PAYLOAD_SRC.read_text(encoding="utf-8")
    if turn_file is not None:
        replacement = f"DEFAULT_TURN_FILE = Path({str(turn_file)!r})"
        rendered, count = _DEFAULT_LINE_RE.subn(replacement, src, count=1)
        if count != 1:
            raise PatchError("internal error: DEFAULT_TURN_FILE line missing in payload")
        return rendered
    return src


def _strip_loop(text: str) -> str:
    return _BLOCK_RE.sub(LOOP_ANCHOR, text)


def _strip_exec(text: str) -> str:
    return _BLOCK_RE.sub("", text)


def _strip_mcp(text: str) -> str:
    return _MCP_STRIP_RE.sub(MCP_ANCHOR, text)


def _plan_apply(pkg: Path) -> dict[Path, str]:
    """Read and validate all 3 targets in memory before touching disk."""
    planned: dict[Path, str] = {}
    specs = (
        ("agent/loop.py", _strip_loop, LOOP_ANCHOR, LOOP_PATCHED),
        ("agent/tools/execution.py", _strip_exec, EXEC_ANCHOR, EXEC_ANCHOR + EXEC_HOOK),
        ("agent/tools/mcp.py", _strip_mcp, MCP_ANCHOR, MCP_PATCHED),
    )
    for rel, strip_fn, anchor, replacement in specs:
        path = pkg / rel
        if not path.is_file():
            raise PatchError(f"missing expected file {path}: nanobot layout changed")
        raw = path.read_text(encoding="utf-8")
        clean = strip_fn(raw)
        if clean.count(anchor) != 1:
            raise PatchError(f"{path}: anchor not found exactly once (nanobot changed; review the patch)")
        planned[path] = clean.replace(anchor, replacement, 1)
    return planned


def _plan_remove(pkg: Path) -> dict[Path, str]:
    planned: dict[Path, str] = {}
    specs = (
        ("agent/loop.py", _strip_loop),
        ("agent/tools/execution.py", _strip_exec),
        ("agent/tools/mcp.py", _strip_mcp),
    )
    for rel, strip_fn in specs:
        path = pkg / rel
        if path.is_file():
            raw = path.read_text(encoding="utf-8")
            planned[path] = strip_fn(raw)
    return planned


def _backup_unpatched(pkg: Path, backup_root: Path) -> Path | None:
    stamp = time.strftime("%Y%m%d-%H%M%S")
    dest = backup_root / stamp
    copied = False
    for rel in TARGET_FILES:
        src = pkg / rel
        if src.is_file() and MARKER not in src.read_text(encoding="utf-8", errors="replace"):
            target = dest / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, target)
            copied = True
    return dest if copied else None


def apply_patch(
    pkg: Path,
    *,
    turn_file: Path | None = None,
    backup_root: Path | None = None,
) -> Path | None:
    """Apply the turn-context patch atomically (validate first, then backup and write)."""
    planned = _plan_apply(pkg)
    payload = render_payload(turn_file)
    backup_dir = None
    if backup_root is not None:
        backup_dir = _backup_unpatched(pkg, backup_root)
    for path, content in planned.items():
        path.write_text(content, encoding="utf-8")
    payload_dest = pkg / "agent" / "turn_context.py"
    payload_dest.write_text(payload, encoding="utf-8")
    os.chmod(payload_dest, 0o644)
    for path in (payload_dest, *planned):
        py_compile.compile(str(path), doraise=True)
    return backup_dir


def remove_patch(pkg: Path) -> None:
    """Remove the turn-context hooks and nanobot/agent/turn_context.py."""
    planned = _plan_remove(pkg)
    for path, content in planned.items():
        path.write_text(content, encoding="utf-8")
    payload_dest = pkg / "agent" / "turn_context.py"
    payload_dest.unlink(missing_ok=True)


def check_patch(pkg: Path, *, turn_file: Path | None = None) -> list[str]:
    """Return a list of problems (empty means the patch is fully installed and up to date)."""
    problems: list[str] = []
    for rel in TARGET_FILES:
        path = pkg / rel
        if not path.is_file():
            problems.append(f"missing file: {path}")
            continue
        text = path.read_text(encoding="utf-8", errors="replace")
        if MARKER not in text or END_MARKER not in text:
            problems.append(f"turn-context hook missing in {rel}")
    payload_dest = pkg / "agent" / "turn_context.py"
    if not payload_dest.is_file():
        problems.append("nanobot/agent/turn_context.py is missing")
    else:
        expected = render_payload(turn_file)
        actual = payload_dest.read_text(encoding="utf-8", errors="replace")
        if actual != expected:
            problems.append("nanobot/agent/turn_context.py is outdated or points to a different turn_file")
    return problems


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        prog="python -m hostbroker.turn_patch",
        description="Apply, check, or remove the nanobot-ai turn-context patch.",
    )
    action = ap.add_mutually_exclusive_group(required=True)
    action.add_argument("--apply", action="store_true", help="apply the patch (idempotent)")
    action.add_argument("--check", action="store_true", help="check patch presence and freshness (exit 0/1)")
    action.add_argument("--remove", action="store_true", help="remove the patch cleanly")
    ap.add_argument("--config", help="broker TOML config (resolves [broker] turn_file / data_name)")
    ap.add_argument("--turn-file", help="explicit turn.json path to stamp into turn_context.py")
    ap.add_argument("--pkg", help="path to the installed nanobot package (default: auto-detect)")
    ap.add_argument("--backup-dir", default="~/.nanobot/backups/turn-context",
                    help="folder for pre-patch backups (default: ~/.nanobot/backups/turn-context)")
    args = ap.parse_args(argv)

    try:
        pkg = find_nanobot_pkg(args.pkg)
        if args.remove:
            remove_patch(pkg)
            print("removed")
            return 0
        tf = resolve_turn_file(args.config, args.turn_file)
        if args.apply:
            backup_root = Path(args.backup_dir).expanduser() if args.backup_dir else None
            apply_patch(pkg, turn_file=tf, backup_root=backup_root)
            print("applied")
            return 0
        problems = check_patch(pkg, turn_file=tf)
        if problems:
            for item in problems:
                print(item, file=sys.stderr)
            return 1
        print("ok")
        return 0
    except (PatchError, OSError, py_compile.PyCompileError) as exc:
        print(f"turn_patch: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
