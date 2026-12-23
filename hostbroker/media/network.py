"""Which home network this computer is on.

Two homes often use the same address range (192.168.1.x), so an address alone
does not name a device. The router's hardware address tells networks apart.
"""

from __future__ import annotations

import json
import re
import time
from typing import NamedTuple

from hostbroker.core import run

MAC_RE = re.compile(r"[0-9a-f]{2}(:[0-9a-f]{2}){5}")
CACHE_S = 10.0


class Network(NamedTuple):
    id: str = ""                    # the router's MAC address, "" when unknown
    name: str = ""                  # the connection's name (usually the wifi's)
    interface: str = ""
    addresses: tuple[str, ...] = ()     # this computer's own

    def matches(self, wanted: str) -> bool:
        """wanted: a router's MAC address, or how the wifi's name starts ("Box-1234" also covers "Box-1234-5G")."""
        wanted = wanted.strip().casefold()
        return bool(wanted) and (wanted == self.id or self.name.casefold().startswith(wanted))


_cache: tuple[float, Network] = (0.0, Network())


def _ip(*args: str) -> list[dict]:
    rc, out, _ = run(["ip", "-j", "-4", *args], timeout=5)
    try:
        data = json.loads(out) if rc == 0 and out.strip() else []
    except ValueError:
        return []
    return [d for d in data if isinstance(d, dict)] if isinstance(data, list) else []


def current(fresh: bool = False) -> Network:
    global _cache
    if not fresh and _cache[0] and time.monotonic() - _cache[0] < CACHE_S:
        return _cache[1]
    routes = sorted((r for r in _ip("route", "show", "default") if r.get("gateway") and r.get("dev")),
                    key=lambda r: r.get("metric", 0))
    net = Network()
    if routes:
        gateway, dev = str(routes[0]["gateway"]), str(routes[0]["dev"])
        mac = next((str(n.get("lladdr", "")).lower() for n in _ip("neigh", "show", gateway, "dev", dev)), "")
        if not MAC_RE.fullmatch(mac):       # not talked to yet: one ping fills the table
            run(["ping", "-c1", "-W1", gateway], timeout=4)
            mac = next((str(n.get("lladdr", "")).lower() for n in _ip("neigh", "show", gateway, "dev", dev)), "")
        rc, out, _ = run(["nmcli", "-t", "-e", "no", "-f", "DEVICE,NAME", "connection", "show", "--active"], timeout=5)
        name = next((line.split(":", 1)[1] for line in out.splitlines() if line.startswith(dev + ":")), "") if rc == 0 else ""
        own = tuple(str(a.get("local")) for link in _ip("addr", "show", "dev", dev) for a in link.get("addr_info", []))
        net = Network(mac if MAC_RE.fullmatch(mac) else "", name[:60], dev, own)
    _cache = (time.monotonic(), net)
    return net
