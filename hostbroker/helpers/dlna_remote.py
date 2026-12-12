#!/usr/bin/env python3
"""UPnP/DLNA MediaRenderer controller via dleyna-renderer session D-Bus, for the tv plugin.

Standalone: it imports nothing from hostbroker and runs with system Python
(which has PyGObject / gi.repository.Gio):

    /usr/bin/python3 -I dlna_remote.py status --device "Renderer"
    /usr/bin/python3 -I dlna_remote.py push --device "Renderer" -- /path/to/file.mp4
    /usr/bin/python3 -I dlna_remote.py play|pause|stop --device "Renderer"
    /usr/bin/python3 -I dlna_remote.py volume --device "Renderer" -- 50
    /usr/bin/python3 -I dlna_remote.py volume-step --device "Renderer" -- -10
    /usr/bin/python3 -I dlna_remote.py mute --device "Renderer" -- true|false
    /usr/bin/python3 -I dlna_remote.py seek --device "Renderer" -- 30
    /usr/bin/python3 -I dlna_remote.py seek-abs --device "Renderer" -- 120

Requires XDG_RUNTIME_DIR and DBUS_SESSION_BUS_ADDRESS in the environment, and
dleyna-renderer running (ideally with never-quit=true so PushHost keeps serving
local files in the background after push exits).
"""

from __future__ import annotations

import argparse
import os
import sys
import time

BUS_NAME = "com.intel.dleyna-renderer"
ROOT_PATH = "/com/intel/dLeynaRenderer"
MGR_IF = "com.intel.dLeynaRenderer.Manager"
DEV_IF = "com.intel.dLeynaRenderer.RendererDevice"
PLAYER_IF = "org.mpris.MediaPlayer2.Player"
PUSH_IF = "com.intel.dLeynaRenderer.PushHost"
PROPS_IF = "org.freedesktop.DBus.Properties"


def _gi():
    try:
        from gi.repository import Gio, GLib
    except ImportError as exc:
        raise SystemExit(f"PyGObject (python3-gi) is not available: {exc}") from exc
    return Gio, GLib


def _proxy(Gio, bus, path: str, iface: str):
    return Gio.DBusProxy.new_sync(bus, Gio.DBusProxyFlags.NONE, None, BUS_NAME, path, iface, None)


def _props(Gio, GLib, bus, path: str, iface: str) -> dict:
    p = _proxy(Gio, bus, path, PROPS_IF)
    return p.call_sync("GetAll", GLib.Variant("(s)", (iface,)), Gio.DBusCallFlags.NONE, -1, None).unpack()[0]


def _discover(Gio, GLib, bus, rescan: bool = False) -> list[tuple[str, dict, dict]]:
    mgr = _proxy(Gio, bus, ROOT_PATH, MGR_IF)
    paths = mgr.call_sync("GetRenderers", None, Gio.DBusCallFlags.NONE, -1, None).unpack()[0]
    if rescan or not paths:
        mgr.call_sync("Rescan", None, Gio.DBusCallFlags.NONE, -1, None)
        time.sleep(1.5)
        paths = mgr.call_sync("GetRenderers", None, Gio.DBusCallFlags.NONE, -1, None).unpack()[0]
    items: list[tuple[str, dict, dict]] = []
    for path in paths:
        try:
            items.append((path, _props(Gio, GLib, bus, path, DEV_IF), _props(Gio, GLib, bus, path, PLAYER_IF)))
        except Exception:
            continue
    return items


def _select(Gio, GLib, bus, query: str) -> tuple[str, dict, dict]:
    items = _discover(Gio, GLib, bus)
    if not items:
        raise SystemExit("no UPnP/DLNA renderer found (is the local renderer service running?)")
    q = query.strip().lower()
    if not q:
        return items[0]
    for item in items:
        path, dev, _ = item
        if (q in str(dev.get("FriendlyName", "")).lower()
                or q in str(dev.get("UDN", "")).lower()
                or q == path.lower()):
            return item
    # Retry once with an explicit rescan in case the renderer just came up
    items = _discover(Gio, GLib, bus, rescan=True)
    for item in items:
        path, dev, _ = item
        if (q in str(dev.get("FriendlyName", "")).lower()
                or q in str(dev.get("UDN", "")).lower()
                or q == path.lower()):
            return item
    names = ", ".join(str(d.get("FriendlyName")) for _, d, _ in items) or "(none)"
    raise SystemExit(f"DLNA renderer matching {query!r} not found (available: {names})")


def parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    p_list = sub.add_parser("list")
    p_list.add_argument("--rescan", action="store_true")
    for name in ("status", "play", "pause", "stop"):
        sub.add_parser(name).add_argument("--device", required=True)
    p_push = sub.add_parser("push")
    p_push.add_argument("--device", required=True)
    p_push.add_argument("file")
    p_vol = sub.add_parser("volume")
    p_vol.add_argument("--device", required=True)
    p_vol.add_argument("level", type=int)
    p_vstep = sub.add_parser("volume-step")
    p_vstep.add_argument("--device", required=True)
    p_vstep.add_argument("delta", type=int)
    p_mute = sub.add_parser("mute")
    p_mute.add_argument("--device", required=True)
    p_mute.add_argument("state", choices=("true", "false"))
    p_seek = sub.add_parser("seek")
    p_seek.add_argument("--device", required=True)
    p_seek.add_argument("delta", type=float)
    p_sabs = sub.add_parser("seek-abs")
    p_sabs.add_argument("--device", required=True)
    p_sabs.add_argument("position", type=float)
    return ap


def main() -> int:
    args = parser().parse_args()
    Gio, GLib = _gi()
    try:
        bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
    except Exception as exc:
        raise SystemExit(f"cannot reach session D-Bus: {exc}") from exc

    if args.cmd == "list":
        items = _discover(Gio, GLib, bus, rescan=args.rescan)
        if not items:
            print("no UPnP/DLNA renderers found")
            return 0
        for _, dev, pl in items:
            vol = round(float(pl.get("Volume", 0.0)) * 100)
            muted = " (muted)" if pl.get("Mute") else ""
            print(f"- {dev.get('FriendlyName')} [{dev.get('ModelName')}] | "
                  f"state={pl.get('PlaybackStatus', 'Unknown')} vol={vol}%{muted} | {dev.get('UDN')}")
        return 0

    path, dev, pl = _select(Gio, GLib, bus, args.device)
    name = str(dev.get("FriendlyName") or path)
    player = _proxy(Gio, bus, path, PLAYER_IF)

    try:
        if args.cmd == "status":
            vol = round(float(pl.get("Volume", 0.0)) * 100)
            muted = " (muted)" if pl.get("Mute") else ""
            pos = int(pl.get("Position", 0)) // 1_000_000
            meta = pl.get("Metadata") or {}
            title = meta.get("xesam:title") or meta.get("xesam:url") or "-"
            print(f"Renderer: {name} ({dev.get('ModelName', 'DLNA')})\n"
                  f"State: {pl.get('PlaybackStatus', 'Unknown')} | Pos: {pos}s | Volume: {vol}%{muted}\n"
                  f"Media: {title}")
        elif args.cmd == "push":
            abspath = os.path.abspath(args.file)
            if not os.path.isfile(abspath):
                raise SystemExit(f"file not found: {abspath}")
            push = _proxy(Gio, bus, path, PUSH_IF)
            try:
                push.call_sync("RemoveFile", GLib.Variant("(s)", (abspath,)), Gio.DBusCallFlags.NONE, -1, None)
            except Exception:
                pass
            try:
                player.call_sync("Stop", None, Gio.DBusCallFlags.NONE, -1, None)
            except Exception:
                pass
            uri = push.call_sync("HostFile", GLib.Variant("(s)", (abspath,)), Gio.DBusCallFlags.NONE, -1, None).unpack()[0]
            player.call_sync("OpenUri", GLib.Variant("(s)", (uri,)), Gio.DBusCallFlags.NONE, -1, None)
            print(f"playing {os.path.basename(abspath)} on {name}")
        elif args.cmd == "play":
            player.call_sync("Play", None, Gio.DBusCallFlags.NONE, -1, None)
            print("ok")
        elif args.cmd == "pause":
            player.call_sync("Pause", None, Gio.DBusCallFlags.NONE, -1, None)
            print("ok")
        elif args.cmd == "stop":
            player.call_sync("Stop", None, Gio.DBusCallFlags.NONE, -1, None)
            print("ok")
        elif args.cmd == "volume":
            lvl = max(0, min(100, args.level))
            props = _proxy(Gio, bus, path, PROPS_IF)
            props.call_sync("Set", GLib.Variant("(ssv)", (PLAYER_IF, "Volume", GLib.Variant("d", lvl / 100.0))),
                            Gio.DBusCallFlags.NONE, -1, None)
            print(f"volume: {lvl}%")
        elif args.cmd == "volume-step":
            cur = round(float(pl.get("Volume", 0.0)) * 100)
            lvl = max(0, min(100, cur + args.delta))
            props = _proxy(Gio, bus, path, PROPS_IF)
            props.call_sync("Set", GLib.Variant("(ssv)", (PLAYER_IF, "Volume", GLib.Variant("d", lvl / 100.0))),
                            Gio.DBusCallFlags.NONE, -1, None)
            print(f"volume: {lvl}%")
        elif args.cmd == "mute":
            want = args.state == "true"
            props = _proxy(Gio, bus, path, PROPS_IF)
            props.call_sync("Set", GLib.Variant("(ssv)", (PLAYER_IF, "Mute", GLib.Variant("b", want))),
                            Gio.DBusCallFlags.NONE, -1, None)
            print("muted" if want else "unmuted")
        elif args.cmd == "seek":
            usec = int(args.delta * 1_000_000)
            player.call_sync("Seek", GLib.Variant("(x)", (usec,)), Gio.DBusCallFlags.NONE, -1, None)
            print("ok")
        elif args.cmd == "seek-abs":
            if args.position < 0:
                raise SystemExit("seek position must be >= 0")
            cur_us = int(pl.get("Position", 0))
            delta_us = int(args.position * 1_000_000) - cur_us
            player.call_sync("Seek", GLib.Variant("(x)", (delta_us,)), Gio.DBusCallFlags.NONE, -1, None)
            print("ok")
    except SystemExit:
        raise
    except Exception as exc:
        raise SystemExit(f"DLNA {args.cmd} failed on {name}: {exc}") from exc
    return 0


if __name__ == "__main__":
    sys.exit(main())
