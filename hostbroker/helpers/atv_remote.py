#!/usr/bin/env python3
"""Android TV remote protocol (the one Google's TV remote app uses), for the tv plugin.

Standalone: it imports nothing from hostbroker and runs in its own Python
environment, so androidtvremote2 and its protobuf stay out of nanobot's:

    python3 -m venv ~/.local/share/hostbroker-atv
    ~/.local/share/hostbroker-atv/bin/pip install androidtvremote2
    ~/.local/share/hostbroker-atv/bin/python -I atv_remote.py --cert-dir DIR pair --host IP

    pair   --host IP           once, by the owner in a terminal: the TV shows a code
    pair-code --host IP        the same for a program: prints "ready" once the TV shows the
                               code, reads codes on stdin, prints "paired" or "wrong code"
    key    --host IP [--times N --interval S] -- NAME
                               a remote key: MEDIA_PLAY, MEDIA_PAUSE, HOME, VOLUME_UP...
    mute   --host IP --state mute|unmute
                               mute/unmute via VOLUME_MUTE (idempotent if the TV reports mute state)
    power  --host IP --state on|off
                               POWER only if the TV is not already so, then the state it reports
    link   --host IP [--press KEY --delay S --times N] -- URL
                               open an app link (the app that handles it opens it), then
                               press KEY N times on the same connection, S seconds later
    status --host IP           power, foreground app, volume (when the TV reports them)

The client certificate the TV trusts after pairing lives in --cert-dir (0600
files in a 0700 folder). The protocol presses remote keys and opens app links
only: no shell, no app installs.
"""

from __future__ import annotations

import argparse
import asyncio
import os
import socket
import sys
from pathlib import Path

from androidtvremote2 import AndroidTVRemote, CannotConnect, ConnectionClosed, InvalidAuth


def remote_for(args) -> AndroidTVRemote:
    cert_dir = Path(args.cert_dir).expanduser()
    cert_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(cert_dir, 0o700)
    return AndroidTVRemote(args.client_name, str(cert_dir / "cert.pem"), str(cert_dir / "key.pem"),
                           args.host, enable_ime=False)


async def pair(args) -> int:
    remote = remote_for(args)
    if await remote.async_generate_cert_if_missing():
        for name in ("cert.pem", "key.pem"):
            os.chmod(Path(args.cert_dir).expanduser() / name, 0o600)
    name, mac = await remote.async_get_name_and_mac()
    print(f"Pairing with {name} ({mac}). A code appears on the TV.")
    await remote.async_start_pairing()
    for _ in range(3):
        code = input("Code shown on the TV: ").strip()
        try:
            await remote.async_finish_pairing(code)
            print("Paired: the tv_* tools can now use this TV.")
            return 0
        except InvalidAuth:
            print("Wrong code, try again.")
        except ConnectionClosed:
            print("The TV closed the pairing; run pair again.")
            return 1
    return 1


async def pair_code(args) -> int:
    """Three tries, five minutes. Every answer is one line."""
    try:
        remote = remote_for(args)
        if await remote.async_generate_cert_if_missing():
            for name in ("cert.pem", "key.pem"):
                os.chmod(Path(args.cert_dir).expanduser() / name, 0o600)
        await asyncio.wait_for(remote.async_start_pairing(), timeout=20)
    except (CannotConnect, ConnectionClosed, asyncio.TimeoutError) as exc:
        print(f"cannot reach the TV at {args.host}: {exc or type(exc).__name__}", flush=True)
        return 1
    print("ready", flush=True)
    codes = asyncio.StreamReader()
    await asyncio.get_running_loop().connect_read_pipe(lambda: asyncio.StreamReaderProtocol(codes), sys.stdin)
    try:
        for _ in range(3):
            code = (await asyncio.wait_for(codes.readline(), timeout=300)).decode().strip()
            if not code:
                return 1
            try:
                await remote.async_finish_pairing(code)
                print("paired", flush=True)
                return 0
            except InvalidAuth:
                print("wrong code", flush=True)
    except (ConnectionClosed, asyncio.TimeoutError):
        print("the TV closed the pairing", flush=True)
    finally:
        remote.disconnect()
    return 1


async def connected(args) -> AndroidTVRemote:
    if not (Path(args.cert_dir).expanduser() / "cert.pem").exists():
        raise SystemExit(f"not paired: the owner must run atv_remote.py pair --host {args.host} once")
    remote = remote_for(args)
    try:
        await asyncio.wait_for(remote.async_connect(), timeout=15)
    except InvalidAuth:
        raise SystemExit("the TV no longer trusts this computer: the owner must run atv_remote.py pair again")
    except (CannotConnect, ConnectionClosed, asyncio.TimeoutError) as exc:
        raise SystemExit(f"cannot reach the TV at {args.host}: {exc or type(exc).__name__}")
    return remote


async def says(remote: AndroidTVRemote, on: bool, seconds: int) -> bool:
    """Whether the TV reports that state within that many seconds."""
    for _ in range(seconds * 4):
        await asyncio.sleep(0.25)
        if remote.is_on == on:
            return True
    return False


async def power(args) -> int:
    """POWER is a toggle, so it is pressed once at most, and only when the TV says it is needed."""
    want, state = args.state == "on", {True: "on", False: "in standby"}
    remote = await connected(args)
    try:
        await asyncio.sleep(0.5)
        if remote.is_on == want:
            print(f"already {state[want]}")
            return 0
        remote.send_key_command("POWER")
        if await says(remote, want, args.wait):
            print(state[want])
            return 0
    finally:
        remote.disconnect()
    # a TV may drop its connections as it goes to sleep or wakes: ask on a new one. The key itself
    # may have been lost with the connection (the library does not tell), and is not pressed again:
    # on a TV that is only slow, that would undo it
    try:
        remote = await connected(args)
    except SystemExit as exc:
        raise SystemExit(f"tried the power key, not confirmed: {exc}")
    try:
        if not await says(remote, want, args.wait):
            raise SystemExit(f"tried the power key, but the TV still says it is {state[not want]}. The key may not "
                             "have reached it, or the TV is slow: look at its status before trying again")
        print(state[want])
        return 0
    finally:
        remote.disconnect()


async def act(args) -> int:
    remote = await connected(args)
    try:
        if args.cmd == "key":
            times = max(1, min(10, args.times))
            interval = max(0.05, min(2.0, args.interval))
            for i in range(times):
                remote.send_key_command(args.name)
                if i + 1 < times:
                    await asyncio.sleep(interval)
        elif args.cmd == "mute":
            await asyncio.sleep(0.6)   # allow boxes that report volume_info to populate it
            vol = remote.volume_info or {}
            want = args.state == "mute"
            if "muted" in vol and vol.get("max"):
                if bool(vol["muted"]) == want:
                    print(f"already {'muted' if want else 'unmuted'}")
                    return 0
                remote.send_key_command("VOLUME_MUTE")
                await asyncio.sleep(0.5)
                print("muted" if want else "unmuted")
                return 0
            remote.send_key_command("VOLUME_MUTE")
            await asyncio.sleep(0.5)
            print("sent VOLUME_MUTE toggle (the TV does not report mute state)")
            return 0
        elif args.cmd == "link":
            if not remote.is_on:
                remote.send_key_command("POWER")
                await asyncio.sleep(3)
            remote.send_launch_app_command(args.url)
            if args.press:
                # Same connection: the app needs time to start (about 12 s from the
                # screensaver), and a newly connected remote's first press may only
                # bring the app's focus back.
                await asyncio.sleep(args.delay)
                for _ in range(args.times):
                    remote.send_key_command(args.press)
                    await asyncio.sleep(1.0)
        await asyncio.sleep(1.0 if args.cmd != "status" else 1.5)   # let the TV answer
        if args.cmd in ("status", "link"):
            # some TVs (operator boxes) never report the app in front or the volume
            info, vol = remote.device_info or {}, remote.volume_info or {}
            parts = [f"{info.get('model', 'TV')} on: {remote.is_on}"]
            if remote.current_app:
                parts.append(f"app: {remote.current_app}")
            if vol.get("max"):
                parts.append(f"volume: {vol['level']}/{vol['max']}{' (muted)' if vol.get('muted') else ''}")
            print("; ".join(parts) + ("" if remote.current_app else "; the TV does not say which app is in front"))
        else:
            print("ok")
        return 0
    finally:
        remote.disconnect()


def parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--cert-dir", required=True, help="where the paired client certificate lives")
    ap.add_argument("--client-name", default=f"nanobot ({socket.gethostname()})",
                    help="the name the TV shows for this remote")
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name in ("pair", "pair-code", "status"):
        sub.add_parser(name).add_argument("--host", required=True)
    k = sub.add_parser("key")
    k.add_argument("--host", required=True)
    k.add_argument("--times", type=int, default=1)
    k.add_argument("--interval", type=float, default=0.15)
    k.add_argument("name")
    m = sub.add_parser("mute")
    m.add_argument("--host", required=True)
    m.add_argument("--state", choices=("mute", "unmute"), required=True)
    p = sub.add_parser("power")
    p.add_argument("--host", required=True)
    p.add_argument("--state", choices=("on", "off"), required=True)
    p.add_argument("--wait", type=int, default=6, help="seconds the TV gets to report the change, twice")
    ln = sub.add_parser("link")
    ln.add_argument("--host", required=True)
    ln.add_argument("--press", default="")
    ln.add_argument("--delay", type=float, default=12.0)
    ln.add_argument("--times", type=int, default=1)
    ln.add_argument("url")
    return ap


def main() -> int:
    args = parser().parse_args()
    if args.cmd == "pair":
        return asyncio.run(pair(args))
    if args.cmd == "pair-code":
        return asyncio.run(pair_code(args))
    if args.cmd == "power":
        return asyncio.run(power(args))
    return asyncio.run(act(args))


if __name__ == "__main__":
    sys.exit(main())
