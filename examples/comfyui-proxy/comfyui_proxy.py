#!/usr/bin/env python3
"""On-demand socket-activation wrapper for ComfyUI with optional GPU priority.

Activated by comfyui-proxy.socket (default 127.0.0.1:8188):
- If any higher-priority GPU user unit listed in COMFYUI_HIGHER_PRIORITY_UNITS
  is active or activating, drains queued client connections on the inherited
  systemd listen socket with HTTP 503 and exits 0 (no failed unit, no socket
  trigger-limit loop).
- Otherwise starts COMFYUI_SERVER_UNIT (default comfyui-server.service) on
  COMFYUI_BACKEND_HOST:COMFYUI_BACKEND_PORT (default 127.0.0.1:8189), waits for
  /system_stats HTTP 200 (still yielding if a higher-priority unit starts in
  the meantime), and execs systemd-socket-proxyd with --exit-idle-time.

Stdlib only (/usr/bin/python3) so venv upgrades cannot break socket activation.
"""

from __future__ import annotations

import os
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request

DEFAULT_SERVER_UNIT = "comfyui-server.service"
DEFAULT_BACKEND_HOST = "127.0.0.1"
DEFAULT_BACKEND_PORT = 8189
DEFAULT_IDLE_TIME = "10min"
DEFAULT_STARTUP_TIMEOUT = 120.0
DEFAULT_PROXYD = "/usr/lib/systemd/systemd-socket-proxyd"

POLL_INTERVAL = 0.5
SD_LISTEN_FDS_START = 3
BUSY_STATES = frozenset({"active", "activating", "reloading"})


def parse_units(raw: str) -> tuple[str, ...]:
    """Split a comma-separated list of systemd unit names."""
    return tuple(unit.strip() for unit in raw.split(",") if unit.strip())


def load_config(env: dict[str, str] | None = None) -> dict:
    """Read runtime configuration from environment variables."""
    source = os.environ if env is None else env
    higher_priority_units = parse_units(source.get("COMFYUI_HIGHER_PRIORITY_UNITS", ""))
    server_unit = source.get("COMFYUI_SERVER_UNIT", "").strip() or DEFAULT_SERVER_UNIT
    backend_host = source.get("COMFYUI_BACKEND_HOST", "").strip() or DEFAULT_BACKEND_HOST
    raw_port = source.get("COMFYUI_BACKEND_PORT", "").strip()
    backend_port = int(raw_port) if raw_port else DEFAULT_BACKEND_PORT
    idle_time = source.get("COMFYUI_IDLE_TIME", "").strip() or DEFAULT_IDLE_TIME
    raw_timeout = source.get("COMFYUI_STARTUP_TIMEOUT", "").strip()
    startup_timeout = float(raw_timeout) if raw_timeout else DEFAULT_STARTUP_TIMEOUT
    proxyd = source.get("COMFYUI_PROXYD", "").strip() or DEFAULT_PROXYD
    return {
        "higher_priority_units": higher_priority_units,
        "server_unit": server_unit,
        "backend_host": backend_host,
        "backend_port": backend_port,
        "health_url": f"http://{backend_host}:{backend_port}/system_stats",
        "idle_time": idle_time,
        "startup_timeout": startup_timeout,
        "proxyd": proxyd,
    }


def unit_states(units: tuple[str, ...]) -> dict[str, str]:
    """Query systemd user ActiveState for each unit without failing on missing units."""
    if not units:
        return {}
    try:
        proc = subprocess.run(
            ["systemctl", "--user", "show", "-p", "ActiveState", "--value", *units],
            capture_output=True, text=True, timeout=5, check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return {u: "unknown" for u in units}
    if proc.returncode != 0:
        return {u: "unknown" for u in units}
    lines = [line.strip() for line in proc.stdout.splitlines()]
    return {unit: (lines[i] if i < len(lines) else "unknown") for i, unit in enumerate(units)}


def active_higher_priority_units(units: tuple[str, ...]) -> list[str]:
    states = unit_states(units)
    return [unit for unit, state in states.items() if state in BUSY_STATES]


def inherited_fds(env: dict[str, str] | None = None) -> list[int]:
    source = os.environ if env is None else env
    raw_fds = source.get("LISTEN_FDS", "")
    if not raw_fds.isdigit():
        return []
    raw_pid = source.get("LISTEN_PID", "")
    if raw_pid.isdigit() and int(raw_pid) != os.getpid():
        return []
    return [SD_LISTEN_FDS_START + i for i in range(int(raw_fds))]


def _send_503(conn: socket.socket, body: bytes) -> None:
    response = (
        b"HTTP/1.1 503 Service Unavailable\r\n"
        b"Content-Type: text/plain; charset=utf-8\r\n"
        b"Connection: close\r\n"
        + f"Content-Length: {len(body)}\r\n\r\n".encode("ascii")
        + body
    )
    try:
        conn.settimeout(0.15)
        try:
            conn.recv(65536)
        except OSError:
            pass
        conn.sendall(response)
        try:
            conn.shutdown(socket.SHUT_WR)
        except OSError:
            pass
    except OSError:
        pass
    finally:
        conn.close()


def drain_with_503(reason: str, fds: list[int] | None = None) -> int:
    """Accept every pending connection on inherited listen FDs and reply HTTP 503."""
    body = (reason.rstrip("\n") + "\n").encode("utf-8")
    target_fds = inherited_fds() if fds is None else fds
    drained = 0
    for fd in target_fds:
        sock = socket.socket(fileno=fd)
        try:
            sock.setblocking(False)
            while True:
                try:
                    conn, _ = sock.accept()
                except BlockingIOError:
                    break
                except OSError:
                    break
                _send_503(conn, body)
                drained += 1
        finally:
            sock.detach()
    return drained


def backend_ready(url: str) -> bool:
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(url, timeout=2) as resp:
            return resp.status == 200
    except (OSError, urllib.error.URLError):
        return False


def _stop_server(server_unit: str) -> None:
    subprocess.run(
        ["systemctl", "--user", "stop", "--no-block", server_unit],
        capture_output=True, timeout=10, check=False,
    )


def main() -> int:
    cfg = load_config()
    higher_units = cfg["higher_priority_units"]
    server_unit = cfg["server_unit"]
    health_url = cfg["health_url"]

    busy = active_higher_priority_units(higher_units)
    if busy:
        names = ", ".join(busy)
        print(f"comfyui-proxy: deferring to higher-priority unit(s): {names}", file=sys.stderr)
        drain_with_503(f"ComfyUI deferred: higher-priority GPU service active ({names}).")
        return 0

    try:
        start = subprocess.run(
            ["systemctl", "--user", "start", server_unit],
            capture_output=True, text=True, timeout=30, check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        print(f"comfyui-proxy: failed to start {server_unit}: {exc}", file=sys.stderr)
        drain_with_503("ComfyUI server failed to start.")
        return 0

    if start.returncode != 0:
        msg = (start.stderr or start.stdout or "").strip()
        print(f"comfyui-proxy: {server_unit} start refused/failed: {msg}", file=sys.stderr)
        drain_with_503("ComfyUI unavailable: server start refused or deferred.")
        return 0

    deadline = time.monotonic() + cfg["startup_timeout"]
    while time.monotonic() < deadline:
        busy = active_higher_priority_units(higher_units)
        if busy:
            names = ", ".join(busy)
            print(f"comfyui-proxy: higher-priority unit(s) became active during startup ({names}); yielding",
                  file=sys.stderr)
            _stop_server(server_unit)
            drain_with_503(f"ComfyUI deferred: higher-priority GPU service became active ({names}).")
            return 0

        if backend_ready(health_url):
            for fd in inherited_fds():
                os.set_inheritable(fd, True)
            os.environ["LISTEN_PID"] = str(os.getpid())
            proxyd = cfg["proxyd"]
            target = f"{cfg['backend_host']}:{cfg['backend_port']}"
            os.execv(proxyd, [proxyd, f"--exit-idle-time={cfg['idle_time']}", target])

        state = unit_states((server_unit,)).get(server_unit, "unknown")
        if state not in BUSY_STATES:
            print(f"comfyui-proxy: {server_unit} entered state {state!r} before ready", file=sys.stderr)
            drain_with_503("ComfyUI server exited before becoming ready.")
            return 0

        time.sleep(POLL_INTERVAL)

    print(f"comfyui-proxy: timed out waiting for {health_url}", file=sys.stderr)
    _stop_server(server_unit)
    drain_with_503("ComfyUI server timed out during startup.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
