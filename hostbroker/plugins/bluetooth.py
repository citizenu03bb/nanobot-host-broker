"""bluetooth: free or take back the headphones and speakers paired with this computer.

A Bluetooth speaker plays for one device at a time: while this computer holds
it, a phone can't use it. Nothing is configured per device: the list is read
from BlueZ at each call (`busctl`, system D-Bus).

The request may come from injected text, so the tool is narrow:
- only devices the owner already paired, and only headphones and speakers
  (they play audio, and say they are an audio device): never a phone, a
  computer, a keyboard or a mouse;
- the device is always named: "the one connected" could be another headset;
- it connects and disconnects, it never pairs, trusts, blocks or forgets one;
- no approval code: the worst case is music that stops, here or for the person
  whose phone was using the speaker.

    [plugins.bluetooth]
    exclude = ["Work headset"]      # optional: names this tool must not see
"""

from __future__ import annotations

import json
import time

from hostbroker.core import cap, run

AUDIO_SINK = "0000110b-0000-1000-8000-00805f9b34fb"   # the device plays what it is sent
WATCH_S = 6.0       # after a disconnection, some devices call back at once
POLL_S = 1.0

META = {
    "name": "bluetooth",
    "summary": "Free or take back the Bluetooth headphones and speakers paired with this computer.",
    "extra": None,
    "options": {"exclude": {"type": "list[str]", "required": False}},
    "manual_steps": ["Pair each speaker or headset with this computer once, in its Bluetooth settings."],
}


class BluetoothError(Exception):
    """What went wrong, as a sentence for the agent."""


def _bus(*args: str, timeout: int = 10) -> dict:
    rc, out, err = run(["busctl", "--system", "--json=short", f"--timeout={timeout}", "call", "org.bluez", *args],
                       timeout=timeout + 5)
    if rc != 0:
        raise BluetoothError(cap(" ".join((err or out).split()), 200) or f"busctl failed ({rc})")
    try:
        return json.loads(out) if out.strip() else {}
    except ValueError as exc:
        raise BluetoothError("BlueZ gave an answer that is not JSON") from exc


def devices(exclude: list[str]) -> list[dict]:
    """The paired audio devices: path, label, connected, playing. Connected ones first."""
    objects = (_bus("/", "org.freedesktop.DBus.ObjectManager", "GetManagedObjects").get("data") or [{}])[0]
    hidden = {str(name).casefold() for name in exclude}
    found: dict[str, dict] = {}
    for path, interfaces in objects.items():
        props = {k: v.get("data") for k, v in interfaces.get("org.bluez.Device1", {}).items()}
        name = " ".join(str(props.get("Alias") or props.get("Name") or "").split())[:60]
        audio = AUDIO_SINK in (props.get("UUIDs") or []) and str(props.get("Icon") or "audio-").startswith("audio-")
        if not (props.get("Paired") and audio) or name.casefold() in hidden:
            continue
        playing = any(p.startswith(path + "/") and t["org.bluez.MediaTransport1"].get("State", {}).get("data") == "active"
                      for p, t in objects.items() if "org.bluez.MediaTransport1" in t)
        address = str(props.get("Address", ""))
        if address not in found or props.get("Connected"):      # paired on two adapters: the one in use
            found[address] = {"path": path, "name": name, "end": address[-5:],
                              "connected": bool(props.get("Connected")), "playing": playing}
    names = [d["name"].casefold() for d in found.values()]
    for d in found.values():     # two devices of the same model: the end of the address tells them apart
        d["label"] = f"{d['name']} ({d['end']})" if names.count(d["name"].casefold()) > 1 else d["name"]
    return sorted(found.values(), key=lambda d: (not d["connected"], d["label"].casefold()))


def describe(d: dict) -> str:
    return d["label"] + (": connected, playing" if d["playing"] else ": connected" if d["connected"] else ": not connected")


def pick(found: list[dict], wanted: str) -> dict:
    wanted = " ".join(wanted.split()).casefold()
    matches = ([d for d in found if d["label"].casefold() == wanted]
               or [d for d in found if wanted and wanted in d["label"].casefold()])
    problem = ("say which device" if not wanted else f"{wanted!r} matches several devices" if matches
               else f"no paired audio device is called {wanted!r}")
    if len(matches) == 1:
        return matches[0]
    raise BluetoothError(f"{problem}. " + "; ".join(map(describe, found)))


def register(broker, options: dict) -> None:
    exclude = list(options.get("exclude") or [])

    def state(path: str) -> dict:
        return next((d for d in devices(exclude) if d["path"] == path), {"connected": False, "playing": False})

    def disconnect(d: dict) -> str:
        if not d["connected"]:
            return f"{d['label']} is not connected to this computer: nothing to disconnect"
        _bus(d["path"], "org.bluez.Device1", "Disconnect", timeout=15)
        end = time.monotonic() + WATCH_S
        gone = False
        while time.monotonic() < end:
            time.sleep(POLL_S)
            try:
                connected = state(d["path"])["connected"]
            except BluetoothError:
                continue        # the request is already sent: a missed look is not a refusal
            if not connected:
                gone = True
            elif gone:
                return (f"{d['label']} was disconnected but came back to this computer by itself. Try again when the "
                        "other phone is ready to connect")
        if not gone:
            raise BluetoothError(f"asked {d['label']} to disconnect, but it still looks connected")
        return (f"{d['label']} is disconnected from this computer, so another phone can connect to it"
                + (". It was playing: that sound may go on through this computer's own speakers" if d["playing"] else ""))

    def connect(d: dict) -> str:
        if d["connected"]:
            return f"{d['label']} is already connected to this computer"
        try:
            _bus(d["path"], "org.bluez.Device1", "Connect", timeout=30)
        except BluetoothError as exc:
            raise BluetoothError(f"{d['label']} did not connect: it is off, out of reach, or used by another device "
                                 f"({exc})") from exc
        if not state(d["path"])["connected"]:
            raise BluetoothError(f"asked {d['label']} to connect, but it is not connected")
        return f"{d['label']} is connected to this computer"

    @broker.tool(effect="write_local")
    def bluetooth_audio(action: str, device: str = "") -> str:
        """Free or take back a Bluetooth speaker or headset paired with {owner}'s computer.

        action: "list" (paired audio devices, and which are connected now),
        "disconnect" (free it, so another phone can use it) or "connect" (take
        it back: this may cut off whoever is using it, so only when {owner}
        asks for exactly that).
        device: its name, or a part of it; needed to disconnect or connect.
        Relay the answer as it is.
        """
        action = action.strip().lower()
        if action not in ("list", "disconnect", "connect"):
            return "action must be one of: list, disconnect, connect"
        try:
            found = devices(exclude)
            if not found:
                return "no Bluetooth audio device is paired with this computer"
            if action == "list":
                return "\n".join(f"- {describe(d)}" for d in found)
            d = pick(found, device)
            return disconnect(d) if action == "disconnect" else connect(d)
        except BluetoothError as exc:
            return str(exc)
