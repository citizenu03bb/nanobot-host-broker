"""The devices the tools can use: those of the config, and those found on the current network.

A found device is remembered with the network it was seen on (its router's
MAC address), so it is only offered there, and a code its owner gave stays with
it. A configured device may name its `network` too; away from it, the device
counts as absent, whatever answers at its address.
"""

from __future__ import annotations

import re
import time
import unicodedata

from hostbroker import core
from hostbroker.media import DRIVERS, build_device, discover, network
from hostbroker.media.base import Device

RESCAN_S = 60.0     # an automatic search is not repeated before that
SAVED = ("type", "host", "name", "ids", "mac", "remote", "code")


def same_device(new: dict, old: dict) -> bool:
    """By the identity each protocol gives; by address when they share none."""
    ids, known = new.get("ids") or {}, old.get("ids") or {}
    shared = [(ids[t], known[t]) for t in ids if ids[t] and known.get(t)]
    return any(a == b for a, b in shared) if shared else new["host"] == old["host"]


def slug(name: str) -> str:
    plain = unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode().lower()
    return re.sub(r"[^a-z0-9]+", "-", plain).strip("-")[:30].strip("-") or "tv"


class Registry(dict):
    """key -> Device, as a dict the tools read; refresh() follows the network."""

    def __init__(self, options: dict):
        super().__init__()
        self.options = options
        self.configured = {k.lower(): v for k, v in options.get("devices", {}).items()}
        self.discovery = bool(options.get("discover", False))
        self.found: dict[str, dict] = {}
        self.net = network.Network()
        self._loaded = None
        self._scanned = (0.0, "")
        for key, dev in self.configured.items():
            self[key] = build_device(key, dev, options)
        self._scoped = {k for k, d in self.configured.items() if d.get("network")}

    # --- where we are ---

    def refresh(self, fresh: bool = False) -> None:
        if not (self.discovery or self._scoped):
            return
        self.net = network.current(fresh)
        if self.discovery and self._loaded != self.net.id:
            self._loaded = self.net.id
            saved = core.read_json(self._file(), {}) if self.net.id else {}
            entry = saved.get(self.net.id) if isinstance(saved, dict) else None
            self._use(entry.get("devices", {}) if isinstance(entry, dict) else {})

    def away(self, key: str) -> str:
        """Why this configured device can't be used from here ("" when it can)."""
        if key not in self._scoped:
            return ""
        wanted = self.configured[key]["network"]
        wanted = [wanted] if isinstance(wanted, str) else [str(w) for w in wanted]
        if any(self.net.matches(w) for w in wanted):
            return ""
        return f"{self[key].name} is on another network ({wanted[0]}): nothing was sent"

    def answers(self, key: str) -> bool:
        return not self.away(key) and self[key].reachable()

    # --- what is here ---

    def _file(self):
        return core.settings.state_dir / "tv-found.json"

    def _use(self, devices: dict[str, dict]) -> None:
        for key in self.found:
            self.pop(key, None)
        self.found = {}
        for key, dev in devices.items():
            if key in self.configured:
                continue
            try:
                device: Device = build_device(key, dict(dev), self.options)
            except (ValueError, TypeError, AttributeError):     # written by another version
                continue
            self[key], self.found[key] = device, dev

    def save(self) -> None:
        if not self.net.id:
            return
        data = core.read_json(self._file(), {})
        data = data if isinstance(data, dict) else {}
        for key in self.found:      # a code given with tv_pair is on the driver's config
            for driver in self[key].drivers:
                if driver.dev.get("code"):
                    self.found[key]["code"] = driver.dev["code"]
        data[self.net.id] = {"name": self.net.name, "devices": {
            k: {f: d[f] for f in SAVED if d.get(f)} for k, d in self.found.items()}}
        core.write_json(self._file(), data)

    def scan(self) -> tuple[list[str], list[str]]:
        """(keys of the devices heard now, names of players no driver knows)."""
        self.refresh(fresh=True)
        drivers = list(DRIVERS.values())
        heard, other = discover.recognise(discover.listen(
            sorted({s for d in drivers for s in d.mdns}), sorted({n for d in drivers for n in d.names}), self.net), drivers)
        self._scanned = (time.monotonic(), self.net.id)
        by_host = {d["host"]: k for k, d in self.configured.items() if d.get("host") and not self.away(k)}
        kept, now = dict(self.found), []
        for host, dev in heard.items():
            moved = next((k for k, d in self.configured.items() if dev.get("mac") and not self.away(k)
                          and str(d.get("mac", "")).lower() == dev["mac"].lower() and d.get("host") != host), "")
            if moved:       # the internet box gave it another address
                self[moved] = build_device(moved, {**self.configured[moved], "host": host}, self.options)
                now.append(moved)
                continue
            if host in by_host:
                now.append(by_host[host])
                continue
            same = next((k for k, old in kept.items() if same_device(dev, old)), "")
            if same:        # one protocol may have gone unheard this time: keep what is known
                old = kept[same]
                types = [t for t in DRIVERS if t in dev["type"] or (t in old["type"] and old["host"] == host)]
                dev = {**old, **dev, "type": types, "ids": {**(old.get("ids") or {}), **dev["ids"]}}
            else:       # another device now has this address
                kept = {k: old for k, old in kept.items() if old["host"] != host}
                base = same = slug(dev["name"])
                n = 2
                while same in kept or same in self.configured:
                    same, n = f"{base}-{n}", n + 1
            kept[same] = dev
            now.append(same)
        self._use(kept)
        self.save()
        return now, other

    def look(self) -> None:
        """Search by itself, when nothing known answers here."""
        self.refresh()
        when, where = self._scanned
        if self.discovery and (not when or where != self.net.id or time.monotonic() - when > RESCAN_S):
            self.scan()
