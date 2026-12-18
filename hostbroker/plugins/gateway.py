"""Gateway lifecycle tools: read systemd user unit uptime and schedule a delayed restart."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path

from hostbroker import core
from hostbroker.core import cap, run, session_env, settings

DEFAULT_UNIT = "nanobot-gateway.service"
DEFAULT_HEALTH_URL = "http://127.0.0.1:18790/health"
DEFAULT_DELAY_S = 30
DEFAULT_MIN_GAP_S = 600

META = {
    "name": "gateway",
    "summary": "Read systemd user gateway uptime and schedule delayed gateway restarts.",
    "extra": None,
    "options": {
        "unit": {"type": "str", "required": False, "default": DEFAULT_UNIT},
        "health_url": {"type": "loopback_url", "required": False, "default": DEFAULT_HEALTH_URL},
        "delay_s": {"type": "int", "min": 1, "max": 3600, "required": False, "default": DEFAULT_DELAY_S},
        "min_gap_s": {"type": "int", "min": 0, "max": 86400, "required": False, "default": DEFAULT_MIN_GAP_S},
        "check_turn_patch": {"type": "bool", "required": False, "default": False},
    },
    "manual_steps": [
        "Run the gateway under systemd --user (default unit: nanobot-gateway.service).",
    ],
}


def check_prereqs(options: dict) -> list[dict]:
    checks: list[dict] = []
    for binary in ("systemctl", "systemd-run"):
        found = shutil.which(binary) is not None
        checks.append({
            "name": f"bin:{binary}",
            "ok": found,
            "detail": f"{binary} found in PATH" if found else f"{binary} not found in PATH",
            "hint": "" if found else "Requires systemd user session tools",
        })
    bus = Path(f"/run/user/{os.getuid()}/bus")
    bus_ok = bus.exists()
    checks.append({
        "name": "systemd_user_bus",
        "ok": bus_ok,
        "detail": "user D-Bus socket present" if bus_ok else "user D-Bus socket not found",
        "hint": "" if bus_ok else "Ensure systemd --user session is active",
    })
    return checks


def schedule_restart(
    reason: str,
    *,
    expect_version: str = "",
    unit: str = DEFAULT_UNIT,
    health_url: str = DEFAULT_HEALTH_URL,
    delay_s: int = DEFAULT_DELAY_S,
    min_gap_s: int = DEFAULT_MIN_GAP_S,
    config_path: Path | None = None,
    restart_script: Path | str | None = None,
    server_name: str = "",
    check_turn_patch: bool = False,
) -> str:
    """Schedule a transient systemd user timer to restart the gateway.

    Exported so local plugins (such as an update runner) can reuse the same
    rate-limiting and `systemd-run` logic without duplicating it.
    """
    cfg = config_path or settings.config_path
    if cfg is None:
        return "could not schedule the restart: broker config path is not set"
    restart_state = settings.state_dir / "gateway-restart.json"
    state = core.read_json(restart_state, {})
    now = time.time()
    last = state.get("scheduled", 0)
    if now - last < min_gap_s and state.get("status") in ("scheduled", "done"):
        mins = int((min_gap_s - (now - last)) / 60) + 1
        return (f"a restart was already scheduled {int((now - last) / 60)} min ago "
                f"(status: {state.get('status')}); wait {mins} min")

    transient = f"nanobot-gateway-restart-{datetime.now():%Y%m%d-%H%M%S}"
    argv = [
        "systemd-run", "--user",
        f"--unit={transient}",
        f"--on-active={delay_s}s",
        "--collect", "--quiet",
        sys.executable, "-I",
    ]
    if restart_script is not None:
        argv.append(str(restart_script))
    else:
        argv.extend(["-m", "hostbroker.helpers.gateway_restart"])
    argv.extend([
        "--config", str(cfg),
        "--health-url", health_url,
        "--reason", reason[:200],
    ])
    if restart_script is None:
        argv.extend(["--unit", unit])
        if server_name:
            argv.extend(["--server-name", server_name])
        if check_turn_patch:
            argv.append("--check-turn-patch")
    if expect_version:
        argv.extend(["--expect-version", expect_version])

    rc, out, err = run(argv, timeout=30, env=session_env())
    if rc != 0:
        return f"could not schedule the restart (exit {rc}): {cap((out + err).strip(), 500)}"
    core.write_json(restart_state, {
        "scheduled": now,
        "unit": transient,
        "status": "scheduled",
        "reason": reason[:200],
        "expect_version": expect_version,
    })
    return (f"The gateway restarts in {delay_s} s (systemd unit {transient}). That stops this "
            f"conversation's turn: write your final reply NOW, with no further tool calls. "
            f"{settings.owner} gets a Telegram message once the gateway is back, with its version "
            f"and checks.")


def register(broker, options: dict) -> None:
    unit = str(options.get("unit", DEFAULT_UNIT))
    health_url = str(options.get("health_url", DEFAULT_HEALTH_URL))
    delay_s = int(options.get("delay_s", DEFAULT_DELAY_S))
    min_gap_s = int(options.get("min_gap_s", DEFAULT_MIN_GAP_S))
    check_turn_patch = bool(options.get("check_turn_patch", False))

    @broker.tool(effect="read")
    def gateway_uptime() -> str:
        """Read {agent} gateway uptime without changing the systemd user service.

        When running, includes ActiveEnterTimestampMonotonic (microseconds)
        and uptime_seconds (whole seconds since the service became active).
        """
        unavailable = "Gateway uptime unavailable: could not query systemd."
        try:
            rc, out, _ = run(
                ["systemctl", "--user", "show", unit,
                 "--property=ActiveState,SubState,ActiveEnterTimestampMonotonic"],
                timeout=5, env=session_env())
        except (OSError, subprocess.SubprocessError, TimeoutError):
            return unavailable
        if rc:
            return unavailable

        fields = dict(line.split("=", 1) for line in out.splitlines() if "=" in line)
        state = fields.get("ActiveState")
        if state in ("activating", "deactivating", "reloading"):
            return f"Gateway uptime unavailable while {state}."
        if state in ("inactive", "failed"):
            return f"Gateway is not running (systemd: {state})."
        if state == "active" and fields.get("SubState") == "exited":
            return "Gateway is not running (systemd: active/exited)."
        if state != "active" or fields.get("SubState") != "running":
            return "Gateway uptime unavailable: unexpected service state."

        # systemd reports CLOCK_MONOTONIC in microseconds, independent of wall-clock changes.
        start = fields.get("ActiveEnterTimestampMonotonic", "")
        now_us = time.monotonic_ns() // 1000
        if not re.fullmatch(r"[0-9]{1,20}", start) or not 0 < int(start) <= now_us:
            return "Gateway uptime unavailable: invalid systemd start time."
        seconds = (now_us - int(start)) // 1_000_000
        return (f"Gateway running for {timedelta(seconds=seconds)}.\n"
                f"ActiveEnterTimestampMonotonic={start} uptime_seconds={seconds}")

    @broker.tool(effect="admin")
    def gateway_restart(reason: str) -> str:
        """Restart {agent}'s own gateway (the systemd user unit) after a short delay, so this turn can still answer.

        For a config change or an update that needs it; only when {owner} asks
        or a task of theirs needs it. Rate-limited to prevent restart loops.
        After calling it, write your final reply at once with no more tool calls
        (the restart ends the turn); {owner} gets a Telegram message when the
        gateway is back. Never restart through root_request, `nanobot gateway
        restart` or systemctl in any other way.
        """
        if not reason.strip():
            return "reason is required"
        return schedule_restart(
            reason.strip(),
            unit=unit,
            health_url=health_url,
            delay_s=delay_s,
            min_gap_s=min_gap_s,
            check_turn_patch=check_turn_patch,
        )
