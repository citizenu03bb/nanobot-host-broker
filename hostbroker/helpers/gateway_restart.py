"""Restart the gateway systemd user unit, wait until it is ready, and notify the owner on Telegram.

Started by the gateway plugin's `gateway_restart` tool through
`systemd-run --user --on-active=30s`, so it runs in its own transient unit:
restarting the gateway kills the broker (its child), not this helper, and the
turn that asked for the restart had a short window to send its reply.

    python -I -m hostbroker.helpers.gateway_restart --config config.toml [--reason TEXT]
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

from hostbroker import core
from hostbroker.loader import configure

DEFAULT_UNIT = "nanobot-gateway.service"
DEFAULT_HEALTH_URL = "http://127.0.0.1:18790/health"


def health(url: str) -> dict:
    try:
        with urllib.request.urlopen(url, timeout=5) as resp:
            return json.loads(resp.read().decode())
    except Exception:  # noqa: BLE001 - not up yet
        return {}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        prog="python -I -m hostbroker.helpers.gateway_restart",
        description="Restart the gateway systemd user unit and report readiness on Telegram.",
    )
    ap.add_argument("--config", required=True, help="path to the broker TOML config")
    ap.add_argument("--unit", default=DEFAULT_UNIT, help="systemd user unit to restart")
    ap.add_argument("--health-url", default=DEFAULT_HEALTH_URL, help="gateway health endpoint URL")
    ap.add_argument("--server-name", default="", help="MCP server name to watch in journalctl (default: broker.name)")
    ap.add_argument("--expect-version", default="", help="expected gateway runtime version after restart")
    ap.add_argument("--reason", default="", help="human-readable reason included in the Telegram notice")
    ap.add_argument("--wait", type=int, default=120, help="seconds to wait for the health endpoint")
    ap.add_argument("--check-turn-patch", action="store_true",
                    help="verify that hostbroker.turn_patch is installed and up to date")
    args = ap.parse_args(argv)

    configure(Path(args.config))
    server_name = args.server_name or core.settings.server_name
    state_file = core.settings.state_dir / "gateway-restart.json"
    state = core.read_json(state_file, {})
    env = core.session_env()

    started = time.time()
    since = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(started))
    problems: list[str] = []
    try:
        p = subprocess.run(
            ["systemctl", "--user", "restart", args.unit],
            capture_output=True, text=True, timeout=120, env=env,
        )
        if p.returncode != 0:
            problems.append(f"systemctl restart exit {p.returncode}: {p.stderr.strip()[:300]}")
    except (OSError, subprocess.SubprocessError) as exc:
        problems.append(f"systemctl restart failed: {exc}")

    h: dict = {}
    while time.time() - started < args.wait:
        h = health(args.health_url)
        if h.get("ready"):
            break
        time.sleep(2)
    version = str(h.get("runtime", {}).get("version", ""))
    if not h.get("ready"):
        problems.append(f"gateway not ready after {args.wait} s (journalctl --user -u {args.unit})")
    if args.expect_version and version != args.expect_version:
        problems.append(f"running version is {version or '?'}, expected {args.expect_version}")

    # The broker reconnects shortly after the health endpoint reports ready.
    pattern = f"MCP server '{re.escape(server_name)}': connected"
    connected = False
    for _ in range(15):
        try:
            j = subprocess.run(
                ["journalctl", "--user", "-u", args.unit, "--since", since, "--no-pager", "-q", "-g", pattern],
                capture_output=True, text=True, timeout=30, env=env,
            )
            if j.returncode == 0 and j.stdout.strip():
                connected = True
                break
        except (OSError, subprocess.SubprocessError):
            pass
        time.sleep(2)
    if not connected:
        problems.append(f"MCP server '{server_name}' did not connect")

    if args.check_turn_patch:
        from hostbroker import turn_patch
        try:
            pkg = turn_patch.find_nanobot_pkg()
            tf = turn_patch.resolve_turn_file(config_path=args.config)
            problems.extend(turn_patch.check_patch(pkg, turn_file=tf))
        except (turn_patch.PatchError, OSError) as exc:
            problems.append(f"turn-context patch check failed: {exc}")

    why = f" ({args.reason})" if args.reason else ""
    if problems:
        header = core.t(
            en=f"⚠️ Gateway restart{why}: problem.",
            fr=f"⚠️ Redémarrage du gateway{why} : problème.",
        )
        text = header + "\n" + "\n".join(f"- {x}" for x in problems)
    else:
        elapsed = int(time.time() - started)
        ver = version or "?"
        patch_en = ", turn-context patch OK" if args.check_turn_patch else ""
        patch_fr = ", patch turn-context OK" if args.check_turn_patch else ""
        text = core.t(
            en=(f"✅ Gateway restarted{why}: version {ver}, ready in {elapsed} s, "
                f"MCP server '{server_name}' connected{patch_en}."),
            fr=(f"✅ Gateway redémarré{why} : version {ver}, prêt en {elapsed} s, "
                f"serveur MCP '{server_name}' connecté{patch_fr}."),
        )

    try:
        core.telegram_send(text)
    except Exception as exc:  # noqa: BLE001
        print(f"telegram: {exc}", file=sys.stderr)
    print(text)
    state.update({
        "status": "done" if not problems else "problem",
        "finished": time.time(),
        "version": version,
        "problems": problems,
    })
    core.write_json(state_file, state)
    return 0 if not problems else 1


if __name__ == "__main__":
    raise SystemExit(main())
