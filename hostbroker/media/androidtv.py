"""Android TV remote protocol: media keys and app links (helpers/atv_remote.py)."""

from __future__ import annotations

import socket

from hostbroker import core
from hostbroker.core import cap, fill, run
from hostbroker.media.base import HELPERS, Driver, MediaError, answers, path_option

KEYS = {"play": "MEDIA_PLAY", "pause": "MEDIA_PAUSE", "stop": "MEDIA_STOP",
        "forward": "MEDIA_FAST_FORWARD", "rewind": "MEDIA_REWIND", "home": "HOME"}


class AndroidTV(Driver):
    type = "androidtv"
    label = "Android TV"
    actions = frozenset({*KEYS, "volume_up", "volume_down", "mute", "unmute", "status", "power_on", "power_off"})
    features = frozenset({"link"})

    def __init__(self, key, dev, options):
        super().__init__(key, dev, options)
        if not self.host:
            raise ValueError(f"tv: device {key!r}: the Android TV remote needs a host")
        self.python = path_option(options.get("atv_python"), "~/.local/share/hostbroker-atv/bin/python")
        self.cert_dir = path_option(options.get("cert_dir"), core.settings.config_dir / "atv")
        self.client = str(options.get("client_name", f"{core.settings.agent} ({socket.gethostname()})"))

    def tag(self) -> str:
        return "Android TV: also tv_open"

    def reachable(self) -> bool:
        return answers(self.host, 6466)

    def _remote(self, cmd: str, arg: str = "", opts: tuple[str, ...] | list[str] = (), timeout: int = 40) -> str:
        """Run the helper; the key name or link goes after "--"."""
        argv = [self.python, "-I", str(HELPERS / "atv_remote.py"), "--cert-dir", self.cert_dir,
                "--client-name", self.client, cmd, "--host", self.host, *opts]
        rc, out, err = run(argv + (["--", arg] if arg else []), timeout=timeout)
        text = (out + err).strip()
        if "atv_remote.py pair" in text:
            text += fill(f". {{owner}} pairs it in a terminal: {self.python} -I {HELPERS / 'atv_remote.py'} "
                         f"--cert-dir {self.cert_dir} pair --host {self.host}")
        if rc != 0:
            raise MediaError(text)
        return text

    def control(self, action, value):
        if action == "status":
            return cap(self._remote("status", timeout=25), 400)
        try:
            if action in KEYS:
                self._remote("key", KEYS[action])
                return "ok"
            if action in ("volume_up", "volume_down"):
                step = max(1, min(10, value)) if value > 0 else 2
                name = "VOLUME_UP" if action == "volume_up" else "VOLUME_DOWN"
                self._remote("key", name, opts=["--times", str(step)])
                return f"ok ({name} x{step})"
            if action in ("power_on", "power_off"):
                state = self._remote("power", opts=["--state", action.removeprefix("power_")], timeout=60)
                return f"{self.name} is {cap(state, 200)}"
            return cap(self._remote("mute", opts=["--state", action]) or "ok", 400)
        except MediaError as exc:
            raise MediaError(f"failed: {cap(str(exc), 400)}") from exc

    def open_link(self, url, press):
        opts = []
        if press:
            opts = ["--press", press["key"], "--delay", str(float(press.get("delay", 12))),
                    "--times", str(int(press.get("times", 1)))]
        self._remote("link", url, opts=opts, timeout=90)
