"""What a media driver is, and how a device picks one of its drivers.

A driver raises MediaError with a sentence the agent can relay when a request
fails; it never returns an error as if it were a result.
"""

from __future__ import annotations

import socket
from pathlib import Path

from hostbroker.core import cap

HELPERS = Path(__file__).resolve().parent.parent / "helpers"

# Every tv_control action, in the order the refusal lists them. A driver declares its own subset.
ACTIONS = ("play", "pause", "stop", "status", "mute", "unmute", "volume", "volume_up", "volume_down",
           "seek", "forward", "rewind", "original_audio", "home", "channel", "channel_up", "channel_down",
           "up", "down", "left", "right", "ok", "back", "power_on", "power_off")


class MediaError(Exception):
    """A request the device refused or could not carry out; str() is for the agent."""


def path_option(value, default) -> str:
    return str(Path(value or default).expanduser())


def answers(host: str, port: int, timeout: float = 1.0) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


class Driver:
    """One control protocol, bound to one device of the config."""

    type = ""                               # the config's `type`
    label = ""                              # shown to the agent
    actions: frozenset[str] = frozenset()   # the tv_control actions it carries out
    features: frozenset[str] = frozenset()  # "cast" (video link), "link" (title page), "app", "file"
    # How it is found on a network (discover.py):
    mdns: tuple[str, ...] = ()              # the mDNS services it announces
    names: tuple[str, ...] = ()             # the names an internet box gives it
    unless: frozenset[str] = frozenset()    # better protocols: not used on a device that speaks one

    def __init__(self, key: str, dev: dict, options: dict):
        self.key, self.dev, self.options = key, dev, options
        self.name = str(dev.get("name", key))
        self.host = str(dev.get("host") or "")

    @classmethod
    def recognise(cls, seen) -> dict | None:
        """The config (name, id...) of a device heard on the network, if this driver can drive it."""
        return None

    def pair(self, code: str) -> str:
        """Use the code the device shows; with no code, make it show one if that takes a request."""
        raise MediaError(f"{self.name} needs no code")

    def tag(self) -> str:
        """What tv_devices says about it, besides the name ("" = nothing to add)."""
        return ""

    def reachable(self) -> bool:
        """Whether the device answers right now, in a second or two at most."""
        return True

    def control(self, action: str, value: int) -> str:
        """Carry out one of `actions`. value is -1 when not given, otherwise already in range."""
        raise NotImplementedError

    # One method per feature; a driver implements those it lists in `features`.
    def cast(self, url: str, *, video_only: bool, start: int | None) -> str:
        raise NotImplementedError

    def open_link(self, url: str, press: dict) -> None:
        raise NotImplementedError

    def open_app(self, app: str, profile: str) -> str:
        raise NotImplementedError

    def play_file(self, path: Path) -> str:
        raise NotImplementedError


class Device:
    """A device of the config: its drivers, the preferred one first."""

    def __init__(self, key: str, name: str, drivers: list[Driver]):
        self.key, self.name, self.drivers = key, name, drivers

    @property
    def actions(self) -> list[str]:
        return [a for a in ACTIONS if any(a in d.actions for d in self.drivers)]

    def has(self, feature: str) -> Driver | None:
        return next((d for d in self.drivers if feature in d.features), None)

    def tags(self) -> list[str]:
        return [t for t in (d.tag() for d in self.drivers) if t]

    def reachable(self) -> bool:
        return any(d.reachable() for d in self.drivers)

    def control(self, action: str, value: int = -1) -> str:
        able = [d for d in self.drivers if action in d.actions]
        if not able:
            raise MediaError(f"{action} is not supported on {'/'.join(d.label for d in self.drivers)} device "
                             f"{self.name}; it takes: {', '.join(self.actions)}")
        if action != "status" or len(able) == 1:
            return able[0].control(action, value)
        lines = []   # every protocol knows a part of the state
        for d in able:
            try:
                lines.append(f"{d.label}: {cap(d.control(action, value), 600)}")
            except MediaError as exc:
                lines.append(f"{d.label}: unavailable ({cap(str(exc), 300)})")
        return "\n".join(lines)
