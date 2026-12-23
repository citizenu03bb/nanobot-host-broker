"""Freebox players with a "code télécommande réseau" (Révolution, Delta, One), by HTTP.

The player takes the keys of its own remote at /pub/remote_control, with the
8-digit code its owner reads on the TV (Réglages > Système > Informations).
The Pop and the Mini 4K do not: they are Android TV boxes (androidtv.py).

Written from public descriptions of this interface, not tried on a player. It
never says what the player is doing, so nothing here claims more than "sent",
and play/pause, mute and power are one toggle each. OK and the arrows are left
out: in the player's menus a blind OK can rent a film.

    freebox = { type = "freebox", name = "Freebox", host = "192.168.1.30", code = "12345678" }
"""

from __future__ import annotations

import http.client
import re
import time
import urllib.error
import urllib.parse

from hostbroker.media.base import Driver, MediaError, answers
from hostbroker.media.discover import _open

KEYS = {"play": "play", "pause": "play", "forward": "fwd", "rewind": "bwd", "home": "home", "back": "back",
        "mute": "mute", "unmute": "mute", "power_on": "power", "power_off": "power",
        "channel_up": "prgm_inc", "channel_down": "prgm_dec"}
TOGGLES = {"play", "pause", "mute", "unmute", "power_on", "power_off"}
CODE_RE = re.compile(r"\d{8}")
WHERE = "on the TV: Réglages > Système > Informations, line \"Code télécommande réseau\" (8 digits)"


class Freebox(Driver):
    type = "freebox"
    label = "Freebox"
    actions = frozenset({*KEYS, "volume_up", "volume_down", "channel", "status"})
    mdns = ("_hid._udp",)
    names = ("hd1.freebox.fr",)
    unless = frozenset({"androidtv"})
    key_s = 0.4

    def __init__(self, key, dev, options):
        super().__init__(key, dev, options)
        if not self.host:
            raise ValueError(f"tv: device {key!r}: type freebox needs a host")
        self.port = int(dev.get("port", 80))
        self.code = str(dev.get("code", ""))
        if self.code and not CODE_RE.fullmatch(self.code):
            raise ValueError(f"tv: device {key!r}: code must be 8 digits")

    @classmethod
    def recognise(cls, seen):
        if seen.how == "dns" and answers(seen.host, 80) or (
                seen.how == "mdns" and seen.hostname.lower().startswith("freebox-player")):
            return {"name": "Freebox Player"}
        return None

    def tag(self) -> str:
        return self.label + ("" if self.code else f": needs its code first, with tv_pair ({WHERE})")

    def reachable(self) -> bool:
        return answers(self.host, self.port)

    def _press(self, key: str, code: str = "") -> None:
        code = code or self.code
        if not code:
            raise MediaError(f"{self.name} needs its remote code first: ask for it ({WHERE}), then call tv_pair")
        query = urllib.parse.urlencode({"code": code, "key": key})
        try:
            with _open(f"http://{self.host}:{self.port}/pub/remote_control?{query}", timeout=5) as resp:
                resp.read(1024)
        except urllib.error.HTTPError as exc:
            exc.close()
            if exc.code in (401, 403):
                raise MediaError(f"{self.name} refused the code: check it {WHERE}, then call tv_pair") from None
            raise MediaError(f"{self.name} refused the key (HTTP {exc.code}): it may be a model without this "
                             "remote control") from None
        except (OSError, ValueError, http.client.HTTPException):     # no cause: the address holds the code
            raise MediaError(f"{self.name} does not answer at {self.host}") from None

    def pair(self, code: str) -> str:
        code = re.sub(r"\s", "", code)
        if not CODE_RE.fullmatch(code):
            raise MediaError(f"ask for the code of {self.name}, {WHERE}, then call tv_pair with it")
        self._press("info", code)       # its information banner: harmless, and the proof is on the screen
        self.code = self.dev["code"] = code
        return (f"{self.name} did not refuse the code, and it is saved. Ask whether an information banner showed on "
                "the TV: if not, the code or the device is wrong")

    def control(self, action, value):
        if action == "status":
            return f"{self.name} {'answers' if self.reachable() else 'does not answer'}; it never says what it is doing"
        if action in ("volume_up", "volume_down"):
            times = max(1, min(10, value)) if value > 0 else 2
            keys = ["vol_inc" if action == "volume_up" else "vol_dec"] * times
        elif action == "channel":
            if not 1 <= value <= 999:
                raise MediaError("channel needs value = a channel number (1-999)")
            keys = list(str(value))
        else:
            keys = [KEYS[action]]
        for i, key in enumerate(keys):
            if i:
                time.sleep(self.key_s)
            self._press(key)
        note = "; this key switches between the two states, and the player does not say which one it is in"
        return f"{action} sent to {self.name}, not confirmed" + (note if action in TOGGLES else "")
