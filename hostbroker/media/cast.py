"""Google Cast (Chromecast, or a TV with it built in), through `catt`."""

from __future__ import annotations

import shutil

from hostbroker.core import cap, run
from hostbroker.media.base import HELPERS, Driver, MediaError, answers, path_option

SIMPLE = {"play": ["play"], "pause": ["pause"], "stop": ["stop"], "status": ["status"],
          "mute": ["volumemute", "true"], "unmute": ["volumemute", "false"]}
# catt's words for "nothing at this address": worth a second try by cast name
NOT_THERE = ("not found", "no device found", "unable to connect", "timed out")


class Cast(Driver):
    type = "cast"
    label = "Cast"
    actions = frozenset({*SIMPLE, "volume", "volume_up", "volume_down", "seek", "forward", "rewind", "original_audio"})
    features = frozenset({"cast"})

    mdns = ("_googlecast._tcp",)

    @classmethod
    def recognise(cls, seen):
        # a group of speakers has its own port, which an address alone does not reach
        if seen.service != cls.mdns[0] or seen.port != 8009:
            return None
        return {"name": seen.info.get("fn") or seen.model or seen.name, "id": seen.info.get("id", "")}

    def __init__(self, key, dev, options):
        super().__init__(key, dev, options)
        self.catt = path_option(options.get("catt"), shutil.which("catt") or "~/.local/bin/catt")
        self.catt_python = path_option(options.get("catt_python"), "~/.local/share/uv/tools/catt/bin/python")

    def reachable(self) -> bool:
        return not self.host or answers(self.host, 8009)

    def _catt(self, args: list[str], timeout: int = 45) -> str:
        out = err = ""
        # the fixed address first (fast, no discovery); the cast name if DHCP moved it
        for target in [t for t in (self.host, self.dev.get("name")) if t]:
            rc, out, err = run([self.catt, "-d", target, *args], timeout=timeout)
            if rc == 0:
                return cap(out.strip() or "ok")
            low = (out + err).lower()
            if not any(s in low for s in NOT_THERE):
                break
        raise MediaError(f"catt failed on {self.name}: {cap((err or out).strip(), 600)}")

    def cast(self, url, *, video_only, start):
        return self._catt(["cast", *(["--no-playlist"] if video_only else []),
                           *(["--seek-to", str(start)] if start else []), url], timeout=90)

    def control(self, action, value):
        if action == "original_audio":
            return self.original_audio()
        if action == "status":
            return self._catt(SIMPLE["status"], timeout=25)
        if action in SIMPLE:
            return self._catt(SIMPLE[action])
        if action == "volume":
            res = self._catt(["volume", str(value)])
            if self.dev.get("remote"):
                res += " (Cast volume; for native Android TV apps, use volume_up / volume_down)"
            return res
        if action in ("volume_up", "volume_down"):
            return self._catt(["volumeup" if action == "volume_up" else "volumedown",
                               str(value if 1 <= value <= 50 else 10)])
        if action == "seek":
            return self._catt(["seek", str(value)])
        return self._catt(["ffwd" if action == "forward" else "rewind", str(value if value > 0 else 30)])

    def original_audio(self) -> str:
        """Switch the YouTube video playing to its original audio track."""
        if not self.host:
            return "original audio: this device needs a fixed host in the config"
        rc, out, err = run([self.catt_python, "-I", str(HELPERS / "yt_audio.py"), "--host", self.host], timeout=60)
        text = (out + err).strip()
        return cap(text.splitlines()[-1] if text else f"original audio: exit {rc}", 300)
