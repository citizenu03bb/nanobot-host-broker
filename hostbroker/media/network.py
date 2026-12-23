"""Which home network this computer is on.

Two homes often use the same address range (192.168.1.x), so an address alone
does not name a device. The router's hardware address tells networks apart.
"""

from __future__ import annotations

import json
import re
import socket
import time
from typing import NamedTuple

from hostbroker.core import run

MAC_RE = re.compile(r"[0-9a-f]{2}(:[0-9a-f]{2}){5}")
# the same box's other radio ("Box-1234-5G"), or NetworkManager's second profile for it ("Box-1234 1")
VARIANT_RE = re.compile(r"([ _-]?(2|2\.4|5|6)g(hz)?)?( \d{1,2})?", re.I)
CACHE_S = 10.0


class Network(NamedTuple):
    id: str = ""                    # the router's MAC address, "" when unknown
    name: str = ""                  # the connection's name (usually the wifi's)
    interface: str = ""
    addresses: tuple[str, ...] = ()     # this computer's own

    def matches(self, wanted: str) -> bool:
        """wanted: a router's MAC address, or the wifi's name ("Box-1234" also covers "Box-1234-5G").

        It tells the owner's homes apart; it is no protection against someone who copies a name."""
        wanted, name = wanted.strip().casefold(), self.name.casefold()
        return bool(wanted) and (wanted == self.id or (
            name.startswith(wanted) and VARIANT_RE.fullmatch(name[len(wanted):]) is not None))


_cache: tuple[float, Network] = (0.0, Network())


def _ip(*args: str) -> list[dict]:
    rc, out, _ = run(["ip", "-j", "-4", *args], timeout=5)
    try:
        data = json.loads(out) if rc == 0 and out.strip() else []
    except ValueError:
        return []
    return [d for d in data if isinstance(d, dict)] if isinstance(data, list) else []


def hardware(host: str, dev: str) -> str:
    """The MAC address behind a local address, "" when nothing there answers."""
    for attempt in range(2):
        for n in _ip("neigh", "show", host, "dev", dev):
            mac = str(n.get("lladdr", "")).lower()
            if MAC_RE.fullmatch(mac) and "FAILED" not in (n.get("state") or []):
                return mac
        if not attempt:     # not talked to yet: one ping fills the table, answered or not
            run(["ping", "-c1", "-W1", host], timeout=4)
    return ""


def current(fresh: bool = False) -> Network:
    global _cache
    if not fresh and _cache[0] and time.monotonic() - _cache[0] < CACHE_S:
        return _cache[1]
    routes = sorted((r for r in _ip("route", "show", "default") if r.get("gateway") and r.get("dev")),
                    key=lambda r: r.get("metric", 0))
    net = Network()
    for route in routes:
        gateway, dev = str(route["gateway"]), str(route["dev"])
        mac = hardware(gateway, dev)
        if not mac:         # a VPN has no hardware address: the home network is behind another route
            continue
        rc, out, _ = run(["nmcli", "-t", "-e", "no", "-f", "DEVICE,NAME", "connection", "show", "--active"], timeout=5)
        name = next((line.split(":", 1)[1] for line in out.splitlines() if line.startswith(dev + ":")), "") if rc == 0 else ""
        own = tuple(str(a.get("local")) for link in _ip("addr", "show", "dev", dev) for a in link.get("addr_info", []))
        net = Network(mac, name[:60], dev, own)
        break
    _cache = (time.monotonic(), net)
    return net


def wake(mac: str, host: str) -> None:
    """Wake-on-LAN: a signal a sleeping device's network card still hears. Nothing answers it."""
    packet = b"\xff" * 6 + bytes.fromhex(re.sub(r"[^0-9a-fA-F]", "", mac)) * 16
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
        probe.connect((host, 9))            # sends nothing: tells which of our addresses faces the device
        own = probe.getsockname()[0]
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        sock.bind((own, 0))
        for _ in range(3):
            sock.sendto(packet, ("255.255.255.255", 9))
            time.sleep(0.1)
