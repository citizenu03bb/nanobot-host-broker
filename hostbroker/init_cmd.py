"""Bootstrap a minimal nanobot-host-broker configuration directory.

Usage:
    python -m hostbroker init --dir DIR [--owner NAME] [--agent NAME] [--language en|fr] [--force]
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path


def _toml_str(value: str) -> str:
    """Encode a Python string as a TOML basic string."""
    return json.dumps(value, ensure_ascii=False)


def _render_config(
    *,
    owner: str,
    agent: str,
    language: str,
    config_path: Path,
) -> str:
    return (
        "# nanobot-host-broker configuration\n"
        "# Check the active MCP tool surface:\n"
        f"#   {sys.executable} -m hostbroker --config {config_path} --list-tools\n"
        "\n"
        "[broker]\n"
        'name = "host"\n'
        f"owner = {_toml_str(owner)}\n"
        f"agent = {_toml_str(agent)}\n"
        f"language = {_toml_str(language)}\n"
        'untrusted_paths = ["~/.nanobot/workspace"]\n'
        'conf_dir = "conf.d"\n'
        'plugins = ["extensions"]\n'
        "audit = true\n"
        "taint_window_s = 21600\n"
        'policy_file = "policy.toml"\n'
        '# turn_file = "~/.local/state/nanobot-host-broker/turn.json"  # written by hostbroker.turn_patch\n'
        "# turn_ttl_s = 600\n"
        "\n"
        "[telegram]\n"
        'env_file = "~/.env"\n'
        '# token_var = "TELEGRAM_BOT_TOKEN"\n'
        '# chat_id = "123456789"          # default: first approved chat in ~/.nanobot/pairing.json\n'
        '# pairing_file = "~/.nanobot/pairing.json"\n'
        "# buttons = true                 # Approve / Refuse buttons (needs channels.telegram.inlineKeyboards)\n"
    )


def _render_policy() -> str:
    return (
        "# Declarative tool-execution policy for nanobot-host-broker.\n"
        "# Conditions (evaluated in order: unknown -> cron -> tainted -> clean):\n"
        "#   when_clean, when_tainted, when_cron, when_unknown\n"
        "# Decisions: \"allow\", \"confirm\" (only for tools with self_confirm=True), \"deny\"\n"
        "\n"
        "[defaults]\n"
        'when_clean = "allow"\n'
        'when_tainted = "allow"\n'
        'when_cron = "deny"\n'
        'when_unknown = "deny"\n'
        "\n"
        "[defaults.read]\n"
        'when_clean = "allow"\n'
        'when_tainted = "allow"\n'
        'when_cron = "allow"\n'
        'when_unknown = "allow"\n'
        "\n"
        "[defaults.write_local]\n"
        'when_clean = "allow"\n'
        'when_tainted = "allow"\n'
        'when_cron = "deny"\n'
        'when_unknown = "allow"\n'
        "\n"
        "[defaults.outward]\n"
        'when_clean = "allow"\n'
        'when_tainted = "confirm"\n'
        'when_cron = "deny"\n'
        'when_unknown = "deny"\n'
        "\n"
        "[defaults.admin]\n"
        'when_clean = "allow"\n'
        'when_tainted = "deny"\n'
        'when_cron = "deny"\n'
        'when_unknown = "deny"\n'
        "\n"
        "# --- Core approvals ---\n"
        "\n"
        "[tools.approval_pending]\n"
        'when_clean = "allow"\n'
        'when_tainted = "allow"\n'
        'when_cron = "allow"\n'
        'when_unknown = "allow"\n'
        "\n"
        "[tools.approval_refuse]\n"
        'when_clean = "allow"\n'
        'when_tainted = "allow"\n'
        'when_cron = "deny"\n'
        'when_unknown = "allow"\n'
        "\n"
        "# --- Extensions ---\n"
        "\n"
        "[tools.extensions_catalog]\n"
        'when_clean = "allow"\n'
        'when_tainted = "allow"\n'
        'when_cron = "allow"\n'
        'when_unknown = "allow"\n'
        "\n"
        "[tools.extension_info]\n"
        'when_clean = "allow"\n'
        'when_tainted = "allow"\n'
        'when_cron = "allow"\n'
        'when_unknown = "allow"\n'
        "\n"
        "[tools.extension_configure_request]\n"
        'when_clean = "allow"\n'
        'when_tainted = "deny"\n'
        'when_cron = "deny"\n'
        'when_unknown = "deny"\n'
        "\n"
        "[tools.extension_configure_apply]\n"
        'when_clean = "allow"\n'
        'when_tainted = "deny"\n'
        'when_cron = "deny"\n'
        'when_unknown = "deny"\n'
        "\n"
        "[tools.calendar_event_create]\n"
        "# Outward; already gated by a Telegram approval code, so no extra confirm step.\n"
        'when_clean = "allow"\n'
        'when_tainted = "allow"\n'
        'when_cron = "deny"\n'
        'when_unknown = "deny"\n'
        "\n"
        "[tools.gmail_draft_confirm]\n"
        "# Outward; already gated by a Telegram approval code, so no extra confirm step.\n"
        'when_clean = "allow"\n'
        'when_tainted = "allow"\n'
        'when_cron = "deny"\n'
        'when_unknown = "deny"\n'
        "\n"
        "[tools.file_send_confirm]\n"
        "# Outward; already gated by a Telegram approval code, so no extra confirm step.\n"
        'when_clean = "allow"\n'
        'when_tainted = "allow"\n'
        'when_cron = "deny"\n'
        'when_unknown = "deny"\n'
        "\n"
        "[tools.code_task_push]\n"
        "# Outward; already gated by a Telegram approval code, so no extra confirm step.\n"
        'when_clean = "allow"\n'
        'when_tainted = "allow"\n'
        'when_cron = "deny"\n'
        'when_unknown = "deny"\n'
    )


def _write_file_0600(path: Path, content: str) -> None:
    if path.is_symlink():
        path.unlink()
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        fh = os.fdopen(fd, "w", encoding="utf-8")
    except BaseException:
        os.close(fd)
        raise
    with fh:
        fh.write(content)
    os.chmod(path, 0o600)


def build_mcp_snippet(config_path: Path, executable: str | None = None) -> dict:
    """Return the ~/.nanobot/config.json tools.mcpServers.host snippet."""
    return {
        "tools": {
            "mcpServers": {
                "host": {
                    "command": executable or sys.executable,
                    "args": ["-m", "hostbroker", "--config", str(config_path)],
                    "toolTimeout": 660,
                }
            }
        }
    }


def run_init(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(
        prog="hostbroker init",
        description="Bootstrap a minimal nanobot-host-broker configuration directory.",
    )
    ap.add_argument("--dir", required=True, help="Target directory for config.toml, policy.toml, and conf.d/")
    ap.add_argument("--owner", default="the user", help="Owner name used in tool descriptions (default: 'the user')")
    ap.add_argument("--agent", default="nanobot", help="Agent name used in approval messages (default: 'nanobot')")
    ap.add_argument("--language", choices=("en", "fr"), default="en", help="Approval message language: en or fr")
    ap.add_argument("--force", action="store_true", help="Overwrite existing config.toml and policy.toml")
    args = ap.parse_args(argv)

    target_dir = Path(os.path.expanduser(os.path.expandvars(args.dir))).resolve()
    if target_dir.exists() and not target_dir.is_dir():
        print(f"hostbroker init: {target_dir} exists and is not a directory", file=sys.stderr)
        return 1

    conf_dir = target_dir / "conf.d"
    if conf_dir.exists() and not conf_dir.is_dir():
        print(f"hostbroker init: {conf_dir} exists and is not a directory", file=sys.stderr)
        return 1

    config_path = target_dir / "config.toml"
    policy_path = target_dir / "policy.toml"

    existing = [p for p in (config_path, policy_path) if p.exists() or p.is_symlink()]
    if existing and not args.force:
        names = ", ".join(str(p) for p in existing)
        print(
            f"hostbroker init: refusing to overwrite existing file(s): {names} (pass --force to overwrite)",
            file=sys.stderr,
        )
        return 1

    target_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(target_dir, 0o700)
    conf_dir.mkdir(exist_ok=True)
    os.chmod(conf_dir, 0o700)

    _write_file_0600(
        config_path,
        _render_config(
            owner=args.owner,
            agent=args.agent,
            language=args.language,
            config_path=config_path,
        ),
    )
    _write_file_0600(policy_path, _render_policy())

    snippet = build_mcp_snippet(config_path)
    print(f"Initialized nanobot-host-broker in {target_dir}:")
    print(f"  - {config_path} (0600)")
    print(f"  - {policy_path} (0600)")
    print(f"  - {conf_dir} (0700)")
    print()
    print("Add this snippet to ~/.nanobot/config.json (under tools.mcpServers):")
    print()
    print(json.dumps(snippet, indent=2, ensure_ascii=False))
    print()
    print("Next steps:")
    print("  1. Verify exposed MCP tools:")
    print(f"       {sys.executable} -m hostbroker --config {config_path} --list-tools")
    print("  2. (Optional) Enable per-turn context tracking for policy.toml:")
    print(f"       {sys.executable} -m hostbroker.turn_patch --apply --config {config_path}")
    print(f"     Then uncomment `turn_file` in {config_path} and restart your nanobot gateway.")
    return 0


__all__ = ["build_mcp_snippet", "run_init"]
