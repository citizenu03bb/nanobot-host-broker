"""Find the media devices on the network this computer is on.

Three ways devices announce themselves are listened to: mDNS (through
`avahi-browse`), UPnP (SSDP), and names an internet box gives its own TV player.
What is heard is a `Seen`; each driver says whether it knows how to drive it
(`Driver.recognise`), so a new kind of device needs nothing here.

What a device says about itself is untrusted: names are reduced to plain
characters, only addresses that a machine of this network holds are kept, a
UPnP description is read only from the device that announced it, and nothing
is waited for past a deadline.
"""

from __future__ import annotations

import http.client
import ipaddress
import re
import socket
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field

from hostbroker.media import network
from hostbroker.media.network import Network

LISTEN_S = 4.0
ASK_S = 4.0         # for the questions put to what was heard
MAX_SEEN = 64
MAX_FOUND = 16
MAX_DESCRIPTION = 65536
SSDP = ("239.255.255.250", 1900)
SEARCHES = ("urn:schemas-upnp-org:device:MediaRenderer:1", "upnp:rootdevice")
TXT_RE = re.compile(r'"((?:[^"\\]|\\.)*)"')


def within(seconds: float, fn, items) -> list:
    """fn(item) for every item at once; None for those not done in time (their threads are left behind)."""
    items = list(items)
    results: list = [None] * len(items)

    def work(i: int) -> None:
        try:
            results[i] = fn(items[i])
        except Exception:  # noqa: BLE001 - one odd device must not hide the others
            results[i] = None

    threads = [threading.Thread(target=work, args=(i,), daemon=True) for i in range(len(items))]
    for t in threads:
        t.start()
    end = time.monotonic() + seconds
    for t in threads:
        t.join(max(0.0, end - time.monotonic()))
    return list(results)


@dataclass
class Seen:
    how: str                        # "mdns", "upnp" or "dns"
    service: str                    # the mDNS type, the UPnP device type, or the name looked up
    host: str
    name: str = ""
    hostname: str = ""
    port: int = 0
    model: str = ""
    info: dict[str, str] = field(default_factory=dict)      # mDNS TXT values
    mac: str = ""                   # the hardware address behind `host`


def clean(name: str, size: int = 40) -> str:
    return " ".join(re.sub(r"[^\w .'()+-]", " ", str(name)).split())[:size].strip()


def local(host: str) -> bool:
    try:
        ip = ipaddress.IPv4Address(host)
    except ValueError:
        return False
    return ip.is_private and not (ip.is_loopback or ip.is_link_local or ip.is_unspecified)


def _unescape(text: str) -> str:
    """avahi-browse -p writes a byte as \\ddd (decimal), and a special character as \\c."""
    raw = re.sub(rb"\\(\d{3}|.)", lambda m: bytes([int(m[1])]) if m[1].isdigit() and len(m[1]) == 3 and int(m[1]) < 256
                 else m[1], text.encode())
    return raw.decode("utf-8", "replace")


def parse_avahi(output: str, interface: str = "") -> list[Seen]:
    out = []
    for line in output.splitlines():
        part = line.split(";", 9)
        if len(part) < 10 or part[0] != "=" or part[2] != "IPv4" or (interface and part[1] != interface):
            continue
        info = dict(kv.split("=", 1) for kv in map(_unescape, TXT_RE.findall(part[9])) if "=" in kv)
        out.append(Seen("mdns", part[4], part[7], _unescape(part[3]), _unescape(part[6]),
                        int(part[8]) if part[8].isdigit() else 0, info.get("md", ""), info))
    return out


def _mdns(service: str, net: Network) -> list[Seen]:
    try:
        p = subprocess.Popen(["avahi-browse", "-p", "-r", "-t", service], stdin=subprocess.DEVNULL,
                             stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, errors="replace")
    except OSError:
        return []
    try:
        out, _ = p.communicate(timeout=LISTEN_S + 2)
    except subprocess.TimeoutExpired:       # one device that does not resolve holds the command back
        p.kill()
        out, _ = p.communicate()
    return parse_avahi(out, net.interface)


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *_args, **_kwargs):
        return None


_open = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect).open


def describe(host: str, location: str) -> Seen | None:
    """The UPnP description at `location`, if the device that announced it serves it."""
    try:
        if urllib.parse.urlparse(location).scheme != "http" or urllib.parse.urlparse(location).hostname != host:
            return None
        end, raw = time.monotonic() + ASK_S, b""
        with _open(location, timeout=2) as resp:
            while len(raw) < MAX_DESCRIPTION and time.monotonic() < end and (part := resp.read1(8192)):
                raw += part
        text = raw.decode("utf-8", "replace")
    except (OSError, ValueError, http.client.HTTPException):
        return None

    def tag(name: str) -> str:
        m = re.search(rf"<{name}>([^<]{{0,200}})</{name}>", text)
        return m[1].strip() if m else ""
    return Seen("upnp", tag("deviceType"), host, tag("friendlyName"), model=tag("modelName"))


def _upnp(net: Network) -> list[Seen]:
    heard: dict[tuple[str, str], None] = {}
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            if net.addresses:
                s.bind((net.addresses[0], 0))
            for what in SEARCHES * 2:       # UDP may lose one
                s.sendto(f'M-SEARCH * HTTP/1.1\r\nHOST: {SSDP[0]}:{SSDP[1]}\r\nMAN: "ssdp:discover"\r\nMX: 2\r\n'
                         f"ST: {what}\r\n\r\n".encode(), SSDP)
            end = time.monotonic() + LISTEN_S
            while (left := end - time.monotonic()) > 0 and len(heard) < MAX_SEEN:
                s.settimeout(left)
                data, (host, _port) = s.recvfrom(4096)
                m = re.search(rb"(?im)^location:[ \t]*(\S+)", data)
                if m and local(host):
                    heard[(host, m[1].decode("ascii", "replace"))] = None
    except OSError:     # the end of the wait too
        pass
    return [d for d in within(ASK_S + 1, lambda h: describe(*h), heard) if d]


def _dns(name: str) -> list[Seen]:
    """A name the internet box answers itself, with the address of its player."""
    try:
        hosts = {str(a[4][0]) for a in socket.getaddrinfo(name, None, socket.AF_INET, socket.SOCK_STREAM)}
    except OSError:
        return []
    return [Seen("dns", name, h) for h in hosts]


def listen(services: list[str], names: list[str], net: Network) -> list[Seen]:
    """Everything heard on this network, in one go."""
    jobs = [lambda: _upnp(net), *(lambda s=s: _mdns(s, net) for s in services), *(lambda n=n: _dns(n) for n in names)]
    lists = within(LISTEN_S + ASK_S + 2, lambda job: job(), jobs)
    seen = [s for heard in lists for s in (heard or [])[:MAX_SEEN] if local(s.host) and s.host not in net.addresses]
    hosts = sorted({s.host for s in seen})[:MAX_SEEN]
    macs = dict(zip(hosts, within(ASK_S, lambda h: network.hardware(h, net.interface), hosts)))
    for s in seen:
        s.mac = macs.get(s.host) or ""
    return [s for s in seen if s.mac]       # an address nobody here holds is a stale or false record


def recognise(seen: list[Seen], drivers) -> tuple[dict[str, dict], list[str]]:
    """(host -> device config, what was seen but no driver knows).

    One box may speak several protocols: their configs are merged, in the
    order of `drivers` (the preferred protocol first).
    """
    found: dict[str, dict] = {}
    behind: dict[str, set[str]] = {}
    for s in seen:
        behind.setdefault(s.mac, set()).add(s.host)
    for driver in drivers:
        for s, config in zip(seen, within(ASK_S, driver.recognise, seen)):
            if not config or driver.unless & set(found.get(s.host, {}).get("type", [])):
                continue
            if s.host not in found and len(found) >= MAX_FOUND:
                continue
            dev = found.setdefault(s.host, {"type": [], "host": s.host, 
                                            # a wifi repeater answers for everything behind it: that names nobody
                                            "ids": {"mac": s.mac} if s.mac and len(behind[s.mac]) == 1 else {}})
            if driver.type not in dev["type"]:
                dev["type"].append(driver.type)
                if config.get("id"):
                    dev["ids"][driver.type] = str(config["id"])[:64]
                for k, v in config.items():
                    if k != "id":
                        dev[k] = dev.get(k) or v
    for host, dev in found.items():
        dev["announced"] = clean(dev.pop("name", "")) or f"TV at {host}"
    other = sorted({clean(s.name) or s.host for s in seen if s.host not in found and "MediaRenderer" in s.service})
    return found, other
