"""Android TV remote protocol: media keys and app links (helpers/atv_remote.py)."""

from __future__ import annotations

import atexit
import contextlib
import os
import re
import select
import socket
import subprocess
import time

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

    mdns = ("_androidtvremote2._tcp",)
    pairing: dict[str, subprocess.Popen] = {}   # host -> the helper that waits for the code on the TV

    @classmethod
    def recognise(cls, seen):
        return {"name": seen.name, "id": seen.info.get("bt", ""), "remote": True} if seen.service == cls.mdns[0] else None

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
            if self.options.get("discover"):
                raise MediaError(f"{self.name} does not know this computer yet: call tv_pair for it, the TV then "
                                 "shows a code")
            text += fill(f". {{owner}} pairs it in a terminal: {self.python} -I {HELPERS / 'atv_remote.py'} "
                         f"--cert-dir {self.cert_dir} pair --host {self.host}")
        if rc != 0:
            raise MediaError(text)
        return text

    def _answer(self, helper: subprocess.Popen, seconds: float) -> str:
        """The helper's next line, or "" when it says nothing or has ended."""
        end, line = time.monotonic() + seconds, b""
        while (left := end - time.monotonic()) > 0 and select.select([helper.stdout], [], [], left)[0]:
            byte = os.read(helper.stdout.fileno(), 1)
            if byte in (b"", b"\n"):
                break
            line += byte
        return line.decode("utf-8", "replace").strip()

    def _stop_pairing(self) -> None:
        helper = self.pairing.pop(self.host, None)
        if helper:
            helper.kill()
            helper.wait()
            helper.stdin.close()
            helper.stdout.close()

    def pair(self, code):
        code = re.sub(r"\s", "", code).upper()
        if not code:
            self._stop_pairing()
            helper = subprocess.Popen(
                [self.python, "-I", str(HELPERS / "atv_remote.py"), "--cert-dir", self.cert_dir,
                 "--client-name", self.client, "pair-code", "--host", self.host],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
            self.pairing[self.host] = helper
            said = self._answer(helper, 30)
            if said == "ready":
                return (f"{self.name} now shows a 6-character code: ask for it, then call tv_pair again with it "
                        "(within 5 minutes; O is never used, it is a zero)")
            self._stop_pairing()
            raise MediaError(f"{self.name} did not show a code: {cap(said or 'no answer', 200)}")
        if not re.fullmatch(r"[0-9A-F]{6}", code):
            raise MediaError("the code has 6 characters, 0-9 and A-F: ask again what the TV shows")
        helper = self.pairing.get(self.host)
        if not helper or helper.poll() is not None:
            self._stop_pairing()
            raise MediaError("the TV no longer waits for a code: call tv_pair without a code to show a new one")
        with contextlib.suppress(OSError):
            helper.stdin.write(code.encode() + b"\n")
            helper.stdin.flush()
        said = self._answer(helper, 20)
        if said == "wrong code":
            raise MediaError("the TV says this code is wrong: ask again what it shows")
        self._stop_pairing()
        if said != "paired":
            raise MediaError(f"not paired: {cap(said or 'the TV gave no answer', 200)}. Call tv_pair without a code to "
                             "show a new one")
        return f"{self.name} is paired: tv_control can use it now"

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


@atexit.register
def _stop_helpers() -> None:
    for helper in AndroidTV.pairing.values():
        helper.kill()
