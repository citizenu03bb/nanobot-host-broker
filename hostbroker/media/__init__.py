"""Media devices behind one interface: one driver per control protocol.

plugins/tv.py owns the tools (what an agent may ask for, and every check on it).
A driver only maps an already-checked request to its protocol. To support a new
kind of device, add a module here with a `Driver` subclass (see base.py) and
list it in DRIVERS; the tools pick it up from the device's `type` in the config.
"""

from __future__ import annotations

from hostbroker.media.androidtv import AndroidTV
from hostbroker.media.base import ACTIONS, Device, Driver, MediaError
from hostbroker.media.cast import Cast
from hostbroker.media.dlna import Dlna
from hostbroker.media.freebox import Freebox
from hostbroker.media.orange import Orange

DRIVERS: dict[str, type[Driver]] = {d.type: d for d in (AndroidTV, Cast, Dlna, Orange, Freebox)}


def driver_types(dev: dict) -> list[str]:
    """The protocols a device speaks, the preferred one first.

    `type` names them ("orange", or ["androidtv", "cast"]). Without it, they
    follow from the older keys: host or name = Cast, remote = Android TV too,
    dlna = a DLNA renderer.
    """
    kinds = dev.get("type")
    if kinds:
        return [kinds] if isinstance(kinds, str) else [str(k) for k in kinds]
    out = ["androidtv"] if dev.get("remote") and dev.get("host") else []   # the remote needs an address
    if dev.get("host") or (dev.get("name") and not dev.get("dlna")):
        out.append("cast")
    if dev.get("dlna"):
        out.append("dlna")
    return out


def build_device(key: str, dev: dict, options: dict) -> Device:
    kinds = driver_types(dev)
    if not kinds:
        raise ValueError(f"tv: device {key!r} needs a host, a name, or a dlna query")
    unknown = [k for k in kinds if k not in DRIVERS]
    if unknown:
        raise ValueError(f"tv: device {key!r}: unknown type {unknown[0]!r} (known: {', '.join(sorted(DRIVERS))})")
    if dev.get("local_files") and not dev.get("dlna"):
        raise ValueError(f"tv: device {key!r} with local_files = true requires a dlna renderer query")
    return Device(key, str(dev.get("name", key)), [DRIVERS[k](key, dev, options) for k in kinds])


__all__ = ["ACTIONS", "DRIVERS", "Device", "Driver", "MediaError", "build_device", "driver_types"]
