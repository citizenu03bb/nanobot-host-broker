"""UPnP/DLNA renderers, through dleyna-renderer on the user's D-Bus (helpers/dlna_remote.py)."""

from __future__ import annotations

from hostbroker.core import cap, run, session_env
from hostbroker.media.base import HELPERS, Driver, MediaError, path_option


class Dlna(Driver):
    type = "dlna"
    label = "DLNA"
    actions = frozenset({"play", "pause", "stop", "status", "mute", "unmute", "volume", "volume_up",
                         "volume_down", "seek", "forward", "rewind"})

    def __init__(self, key, dev, options):
        super().__init__(key, dev, options)
        if not dev.get("dlna"):
            raise ValueError(f"tv: device {key!r}: type dlna needs a dlna renderer query")
        self.python = path_option(options.get("dlna_python"), "/usr/bin/python3")
        if dev.get("local_files"):
            self.features = frozenset({"file"})

    def tag(self) -> str:
        return "DLNA: local files via tv_cast_file" if self.features else "DLNA"

    def _dlna(self, cmd: str, arg: str = "") -> str:
        argv = [self.python, "-I", str(HELPERS / "dlna_remote.py"), cmd, "--device", str(self.dev["dlna"])]
        rc, out, err = run(argv + (["--", arg] if arg else []), timeout=30, env=session_env())
        text = (out + err).strip()
        if rc != 0:
            raise MediaError(text)
        return text

    def control(self, action, value):
        if action in ("play", "pause", "stop", "status"):
            args = (action,)
        elif action in ("mute", "unmute"):
            args = ("mute", "true" if action == "mute" else "false")
        elif action == "volume":
            args = ("volume", str(value))
        elif action in ("volume_up", "volume_down"):
            step = value if 1 <= value <= 50 else 10
            args = ("volume-step", str(step if action == "volume_up" else -step))
        elif action == "seek":
            args = ("seek-abs", str(value))
        else:
            step = value if value > 0 else 30
            args = ("seek", str(step if action == "forward" else -step))
        try:
            return cap(self._dlna(*args) or "ok", 600)
        except MediaError as exc:
            raise MediaError(f"failed: {cap(str(exc), 400)}") from exc

    def play_file(self, path):
        try:
            return cap(self._dlna("push", str(path)) or f"playing {path.name} on {self.name}", 600)
        except MediaError as exc:
            raise MediaError(f"DLNA push failed on {self.name}: {cap(str(exc), 600)}") from exc
