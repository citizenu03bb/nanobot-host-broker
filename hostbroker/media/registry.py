"""The devices the tools can use: those of the config, and those found on the current network.

A found device is remembered with the network it was seen on (its router's
MAC address), so it is only offered there, and a code its owner gave stays with
it. It is known by its hardware address, or by the identity its protocol gives,
never by an address alone: those are handed out again. A configured device may
name its `network` too; away from it, the device counts as absent, whatever
answers at its address.

A name a found device announces is text from outside. Only tv_discover shows
it; the key every other answer uses is made of the known words below.
"""

from __future__ import annotations

import re
import time
import unicodedata

from hostbroker import core
from hostbroker.media import DRIVERS, build_device, discover, network

RESCAN_S = 60.0         # an automatic search is not repeated before that
ANSWERS_S = 5.0         # how long "who answers" stays true
KEEP_S = 60 * 86400     # a device not heard for that long is forgotten
SAVED = ("type", "host", "ids", "mac", "remote", "code", "announced", "heard")
WORDS = frozenset("""tv television box player decodeur chromecast google nest hub android ultra freebox pop mini 4k
    revolution delta one livebox orange bbox bouygues sfr shield nvidia bravia sony samsung philips tcl hisense lg xiaomi
    mi stick projecteur projector salon sejour chambre cuisine bureau cave garage terrasse enfants parents amis entree
    living room bedroom kitchen office den basement kids guest cinema home 2 3""".split())
VAGUE = frozenset("tv television box player one 4k 2 3".split())      # these alone name nothing
LABELS = {"androidtv": "android-tv", "cast": "chromecast", "orange": "decodeur-orange", "freebox": "freebox-player"}


def label(dev: dict) -> str:
    """A key for a found device: the known words of its name, else its kind."""
    plain = unicodedata.normalize("NFKD", str(dev.get("announced", ""))).encode("ascii", "ignore").decode().lower()
    words = [w for w in re.findall(r"[a-z0-9]+", plain) if w in WORDS][:4]
    kind = next((LABELS[t] for t in dev["type"] if t in LABELS), "tv")
    return "-".join(words) if set(words) - VAGUE else kind


class Registry(dict):
    """key -> Device, as a dict the tools read; refresh() follows the network."""

    def __init__(self, options: dict):
        super().__init__()
        self.options = options
        self.configured = {k.lower(): v for k, v in options.get("devices", {}).items()}
        self.discovery = bool(options.get("discover", False))
        self.found: dict[str, dict] = {}
        self.net = network.Network()
        self._loaded: str | None = None
        self._scanned = (0.0, "")
        self._answering: tuple[float, list[str]] = (0.0, [])
        self._moved: dict[str, str] = {}       # configured, by MAC address -> where it is now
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
            for key in self._moved:     # the address it had on the other network means nothing here
                self[key] = build_device(key, self.configured[key], self.options)
            self._moved.clear()
            saved = core.read_json(self._file(), {}) if self.net.id else {}
            entry = saved.get(self.net.id) if isinstance(saved, dict) else None
            self._use(entry.get("devices") if isinstance(entry, dict) else {})

    def away(self, key: str) -> str:
        """Why this configured device can't be used from here ("" when it can)."""
        if key not in self._scoped:
            return ""
        wanted = self.configured[key]["network"]
        wanted = [wanted] if isinstance(wanted, str) else [str(w) for w in wanted]
        if any(self.net.matches(w) for w in wanted):
            return ""
        return f"{self[key].name} is on another network ({wanted[0]}): nothing was sent"

    def expected(self, key: str) -> bool:
        """Whether the config says this device is on the current network, so that silence means asleep or off."""
        return key in self._scoped and not self.away(key)

    def answers(self, key: str) -> bool:
        return not self.away(key) and self[key].reachable()

    def answering(self, keys) -> dict[str, bool]:
        keys = list(keys)
        return dict(zip(keys, (bool(r) for r in discover.within(3.0, self.answers, keys))))

    def here(self) -> list[str]:
        """The found devices that answer now."""
        when, keys = self._answering
        if not when or time.monotonic() - when > ANSWERS_S:
            keys = [k for k, ok in self.answering(self.found).items() if ok]
            self._answering = (time.monotonic(), keys)
        return [k for k in keys if k in self.found]

    # --- what is here ---

    def _file(self):
        return core.settings.state_dir / "tv-found.json"

    def _use(self, devices) -> None:
        for key in self.found:
            self.pop(key, None)
        self.found, self._answering = {}, (0.0, [])
        for key, dev in (devices.items() if isinstance(devices, dict) else ()):
            try:
                if key in self.configured or not discover.local(dev["host"]) or not isinstance(dev["ids"], dict):
                    continue
                device = build_device(key, {**dev, "name": key}, self.options)
            except (ValueError, TypeError, KeyError, AttributeError):     # damaged, or written by another version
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

    def _same(self, dev: dict, old: dict, heard: dict[str, dict]) -> bool:
        """Whether a device heard now is this remembered one."""
        ids, known = dev["ids"], old["ids"]
        shared = [t for t in ids if t != "mac" and known.get(t)]
        if shared and all(ids[t] != known[t] for t in shared):
            return False
        if not ids and not known:       # nothing to go by but the address and the kind
            return dev["host"] == old["host"] and dev["type"] == old["type"]
        if ids.get("mac") and ids.get("mac") == known.get("mac"):
            return True
        if not any(ids[t] == known[t] for t in shared):
            return False
        if dev["host"] == old["host"]:
            return True
        # An identity can be copied: at another address, it counts once the old one is silent or someone else's.
        there = heard.get(old["host"])
        if there:
            return not any(there["ids"].get(t) == known[t] for t in shared)
        return not any(self[k].reachable() for k, d in self.found.items() if d is old)

    def _configured(self, dev: dict) -> str:
        """The configured device this is, if any."""
        for key, own in self.configured.items():
            if self.away(key):
                continue
            pinned, mac = str(own.get("mac", "")).lower(), dev["ids"].get("mac", "")
            if pinned:
                if pinned not in (mac, str(dev.get("mac", "")).lower()):
                    continue        # another device, whatever its address
                if self._moved.get(key, own.get("host")) != dev["host"] and not self[key].reachable():
                    self[key] = build_device(key, {**own, "host": dev["host"]}, self.options)
                    self._moved[key] = dev["host"]
                return key
            if own.get("host") == dev["host"]:
                return key
        return ""

    def scan(self) -> tuple[list[str], list[str]]:
        """(keys of the devices heard now, names of players no driver knows)."""
        self.refresh(fresh=True)
        self._scanned = (time.monotonic(), self.net.id)
        if not self.net.interface:
            return [], []
        drivers = list(DRIVERS.values())
        heard, other = discover.recognise(discover.listen(
            sorted({s for d in drivers for s in d.mdns}), sorted({n for d in drivers for n in d.names}), self.net), drivers)
        now, fresh, kept = [], {}, dict(self.found)
        for host, dev in heard.items():
            key = self._configured(dev)
            if key:
                now.append(key)
                continue
            dev["heard"] = int(time.time())
            key = next((k for k, old in kept.items() if self._same(dev, old, heard)), "")
            if key:         # one protocol may have gone unheard this time: keep what is known
                old = kept.pop(key)
                types = [t for t in DRIVERS if t in dev["type"] or t in old["type"]]
                dev = {**old, **dev, "type": types, "ids": {**old["ids"], **dev["ids"]}}
            else:
                base = key = label(dev)
                n = 2
                while key in kept or key in fresh or key in self.configured:
                    key, n = f"{base}-{n}", n + 1
            fresh[key] = dev
            now.append(key)
        taken, limit = {d["host"] for d in fresh.values()}, time.time() - KEEP_S
        silent = sorted(((k, d) for k, d in kept.items() if d["host"] not in taken and d.get("heard", 0) > limit),
                        key=lambda kv: -kv[1].get("heard", 0))
        self._use({**fresh, **dict(silent[:max(0, discover.MAX_FOUND - len(fresh))])})
        self.save()
        return now, other

    def look(self) -> None:
        """Search by itself, when nothing known answers here."""
        self.refresh()
        when, where = self._scanned
        if self.discovery and (not when or where != self.net.id or time.monotonic() - when > RESCAN_S):
            self.scan()
