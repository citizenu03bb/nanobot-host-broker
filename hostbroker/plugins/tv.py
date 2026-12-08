"""tv: YouTube on the owner's Chromecasts, and streaming apps on an Android TV box.

nanobot's sandbox has no network, so this runs on the host. The request may
come from injected text (an email, a web page), so:
- only the devices named in the config, by fixed address (falling back to
  their cast name if the address changed);
- tv_cast takes https links on the allowed video hosts only (YouTube by
  default): no local files, no arbitrary websites;
- tv_open takes title pages of the apps listed in the config only;
- no approval code: the worst case is an unwanted video on the TV, which the
  owner sees and stops.

Casting goes through `catt`. After a cast, helpers/yt_audio.py switches
YouTube to the video's original audio track (YouTube auto-dubs into the TV
app's language).

DRM services (Disney+) can't be cast: catt pulls the raw stream with yt-dlp,
which refuses DRM sites. tv_open asks an Android TV box to open the title in
its own, signed-in app through the Android TV remote protocol
(helpers/atv_remote.py, paired once by the owner), then presses OK to start
it. That protocol presses remote keys and opens app links only.

    [plugins.tv]
    default = "living"
    catt_python = "~/.local/share/uv/tools/catt/bin/python"   # for the original audio track
    atv_python = "~/.local/share/hostbroker-atv/bin/python"   # venv with androidtvremote2
    [plugins.tv.devices]
    living = { name = "Living Room TV", host = "192.168.1.20" }
    box = { name = "TV box", host = "192.168.1.21", remote = true }
    [plugins.tv.apps]
    disneyplus = { label = "Disney+", hosts = ["www.disneyplus.com"], pages = '...',
                   autoplay = { key = "DPAD_CENTER", delay = 12, times = 2 } }
"""

from __future__ import annotations

import re
import shutil
import socket
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from hostbroker import core
from hostbroker.core import cap, fill, run

ALLOWED_HOSTS = {"youtube.com", "www.youtube.com", "m.youtube.com", "music.youtube.com", "youtu.be"}
SIMPLE = {"play": ["play"], "pause": ["pause"], "stop": ["stop"], "status": ["status"],
          "mute": ["volumemute", "true"], "unmute": ["volumemute", "false"]}
# What a tv_open link may contain: a plain page link, nothing for an app to misread.
SAFE_URL_RE = re.compile(r"^https://[A-Za-z0-9.-]+(/[A-Za-z0-9/._~%-]*)?(\?[A-Za-z0-9=&._~%-]*)?$")
# The remote's media keys, for TVs with `remote = true`.
KEYS = {"play": "MEDIA_PLAY", "pause": "MEDIA_PAUSE", "stop": "MEDIA_STOP",
        "forward": "MEDIA_FAST_FORWARD", "rewind": "MEDIA_REWIND", "home": "HOME"}
KEY_NAME_RE = re.compile(r"^[A-Z0-9_]{1,40}$")
HELPERS = Path(__file__).resolve().parent.parent / "helpers"
TIME_RE = re.compile(r"^(?:(\d+)h)?(?:(\d+)m)?(?:(\d+)s?)?$")
HOME_PATH_RE = re.compile(r"/?(?:[a-z]{2}-[a-z]{2}/?)?")   # "/", "/fr-fr": an app's home page


def seconds(value: str) -> int | None:
    """YouTube's t= / start= values: "90", "90s", "1m30s", "1h2m3s"."""
    m = TIME_RE.fullmatch(value.strip())
    if not m or not any(m.groups()):
        return None
    h, mi, s = (int(x) if x else 0 for x in m.groups())
    return h * 3600 + mi * 60 + s


def _path(value, default) -> str:
    return str(Path(value or default).expanduser())


def register(broker, options: dict) -> None:
    devices: dict[str, dict] = {k.lower(): v for k, v in options.get("devices", {}).items()}
    for key, dev in devices.items():
        if not dev.get("host") and not dev.get("name"):
            raise ValueError(f"tv: device {key!r} needs a host or a name")
    default = str(options.get("default", next(iter(devices), ""))).lower()
    if devices and default not in devices:
        raise ValueError(f"tv: default {default!r} is not one of the devices")
    hosts = {h.lower() for h in options.get("allowed_hosts", ALLOWED_HOSTS)}
    names = ", ".join(f'"{k}" ({v.get("name", k)})' for k, v in devices.items()) or "(none configured)"
    catt = _path(options.get("catt"), shutil.which("catt") or "~/.local/bin/catt")
    catt_python = _path(options.get("catt_python"), "~/.local/share/uv/tools/catt/bin/python")
    atv_python = _path(options.get("atv_python"), "~/.local/share/hostbroker-atv/bin/python")
    cert_dir = _path(options.get("cert_dir"), core.settings.config_dir / "atv")
    client_name = str(options.get("client_name", f"{core.settings.agent} ({socket.gethostname()})"))
    original_audio_on = bool(options.get("original_audio", True))
    apps: dict[str, dict] = options.get("apps", {})
    for key, app in apps.items():
        play = app.get("autoplay") or {}
        if play.get("key") and not KEY_NAME_RE.fullmatch(play["key"]):
            raise ValueError(f"tv: app {key!r}: autoplay key must be a remote key name like DPAD_CENTER")
        if app.get("pages"):
            re.compile(app["pages"])
    app_hosts = {h.lower(): key for key, a in apps.items() for h in a.get("hosts", [])}
    remote_devices = [k for k, v in devices.items() if v.get("remote")]
    last = {"device": default}   # tv_control with no device acts on the TV last cast to or opened on

    def remote_run(key: str, cmd: str, arg: str = "", opts: list[str] = (), timeout: int = 40) -> tuple[int, str]:
        """helpers/atv_remote.py on a configured box; the key name or link goes after "--"."""
        argv = [atv_python, "-I", str(HELPERS / "atv_remote.py"), "--cert-dir", cert_dir,
                "--client-name", client_name, cmd, "--host", devices[key]["host"], *opts]
        rc, out, err = run(argv + (["--", arg] if arg else []), timeout=timeout)
        text = (out + err).strip()
        if "atv_remote.py pair" in text:
            text += fill(f". {{owner}} pairs it in a terminal: {atv_python} -I {HELPERS / 'atv_remote.py'} "
                         f"--cert-dir {cert_dir} pair --host {devices[key]['host']}")
        return rc, text

    def original_audio(key: str) -> str:
        """Switch the YouTube video playing on a device to its original audio track."""
        rc, out, err = run([catt_python, "-I", str(HELPERS / "yt_audio.py"), "--host", devices[key]["host"]],
                           timeout=60)
        text = (out + err).strip()
        return cap(text.splitlines()[-1] if text else f"original audio: exit {rc}", 300)

    def catt_run(key: str, args: list[str], timeout: int = 45) -> str:
        dev = devices[key]
        out = err = ""
        # the fixed address first (fast, no discovery); the cast name if DHCP moved it
        for target in [t for t in (dev.get("host"), dev.get("name")) if t]:
            rc, out, err = run([catt, "-d", target, *args], timeout=timeout)
            if rc == 0:
                return cap(out.strip() or "ok")
            low = (out + err).lower()
            if not any(s in low for s in ("not found", "unable to connect", "timed out")):
                break
        return f"catt failed on {dev.get('name', key)}: {cap((err or out).strip(), 600)}"

    def pick(device: str, fallback: str) -> str | None:
        key = (device or fallback).strip().lower()
        return key if key in devices else None

    def check_url(url: str) -> tuple[str, bool, int | None] | str:
        """(url, video only?, start in seconds) or the refusal."""
        url = url.strip()
        p = urlparse(url)
        if p.scheme != "https" or (p.hostname or "").lower() not in hosts:
            return ("only https links on " + ", ".join(sorted(hosts))
                    + fill(" can be cast; for another site, tell {owner} it is not allowed"))
        q = parse_qs(p.query)
        start = (q.get("t") or q.get("start") or [""])[0]
        return url, "v" in q and "list" in q, seconds(start) if start else None

    @broker.tool()
    def tv_cast(url: str, device: str = "", start_seconds: int = -1) -> str:
        """Play a YouTube video on one of {owner}'s TVs (Chromecast), e.g. "replay that video on the TV".

        url: an https YouTube link (youtube.com, youtu.be, music.youtube.com). If
        you only know the title, find the link with web_search first. A t= in the
        link is honoured; start_seconds >= 0 overrides it. The video plays in its
        original language (YouTube's auto-dubbed tracks are switched off).
        device: which TV (the default when empty; see tv_devices). Other sites
        and local files are refused. Use it only when {owner} asks to play something.
        """
        checked = check_url(url)
        if isinstance(checked, str):
            return checked
        url, video_only, start = checked
        if start_seconds >= 0:
            start = int(start_seconds)
        key = pick(device, default)
        if not key:
            return f"unknown device {device!r}: use one of {names}"
        args = ["cast", *(["--no-playlist"] if video_only else []),
                *(["--seek-to", str(start)] if start else []), url]
        result = catt_run(key, args, timeout=90)
        if result.startswith("catt failed"):
            return result
        last["device"] = key
        audio = original_audio(key) if original_audio_on else ""
        return f"casting to {devices[key].get('name', key)}: {result}" + (f"\n{audio}" if audio else "")

    @broker.tool()
    def tv_control(action: str, device: str = "", value: int = -1) -> str:
        """Control what plays on one of {owner}'s TVs.

        action: "play", "pause", "stop", "status", "mute", "unmute",
        "volume" (value = 0-100), "volume_up" / "volume_down" (value = step,
        default 10), "seek" (value = position in seconds), "forward" / "rewind"
        (value = seconds, default 30), "original_audio" (switch the YouTube
        video playing to its original language; tv_cast already does it).
        device: which TV; when empty, the TV last used by tv_cast or tv_open
        (else the default one). On an Android TV box, play, pause, stop,
        forward and rewind are the remote's media keys (they also work for apps
        opened by tv_open), and "home" leaves the app.
        """
        action = action.strip().lower()
        key = pick(device, last["device"])
        if not key:
            return f"unknown device {device!r}: use one of {names}"
        if key in remote_devices and action in KEYS:
            rc, out = remote_run(key, "key", KEYS[action])
            return "ok" if rc == 0 else f"failed: {cap(out, 400)}"
        if action == "original_audio":
            return original_audio(key)
        if action in SIMPLE:
            return catt_run(key, SIMPLE[action])
        if action == "volume":
            if not 0 <= value <= 100:
                return "volume needs value between 0 and 100"
            return catt_run(key, ["volume", str(value)])
        if action in ("volume_up", "volume_down"):
            step = value if 1 <= value <= 50 else 10
            return catt_run(key, ["volumeup" if action == "volume_up" else "volumedown", str(step)])
        if action == "seek":
            if value < 0:
                return "seek needs value = position in seconds"
            return catt_run(key, ["seek", str(value)])
        if action in ("forward", "rewind"):
            step = value if value > 0 else 30
            return catt_run(key, ["ffwd" if action == "forward" else "rewind", str(step)])
        return ("action must be one of: play, pause, stop, status, mute, unmute, volume, volume_up, "
                "volume_down, seek, forward, rewind, original_audio"
                + (", home (Android TV boxes only)" if remote_devices else ""))

    @broker.tool()
    def tv_open(url: str, device: str = "") -> str:
        """Open a film or series in a streaming app (e.g. Disney+) on {owner}'s Android TV box.

        For services that can't be cast (DRM): the box's own, signed-in app opens
        the title's page, then the broker presses the remote's OK to start it
        (about 15 s in all). url: the title's own https page (tv_devices lists
        the allowed services, with an example link; web_search
        "<title> <service domain>" finds it), or the service's home page. Search
        pages and made-up links are refused: if you can't find the title's page,
        tell {owner} instead of guessing. The box can't report what is on screen:
        say it should be starting, and to press Play if it isn't. device: an
        Android TV box (default: the first one). YouTube goes through tv_cast.
        Use it only when {owner} asks.
        """
        key = (device or (remote_devices[0] if remote_devices else "")).strip().lower()
        if key not in remote_devices:
            return f"tv_open works only on: {', '.join(remote_devices) or '(no Android TV box configured)'}"
        parsed = urlparse(url.strip())
        host = (parsed.hostname or "").lower()
        if parsed.scheme != "https" or host not in app_hosts:
            return ("allowed services: " + (", ".join(a.get("label", k) for k, a in apps.items()) or "none")
                    + fill(f" ({', '.join(sorted(app_hosts))}); tell {{owner}} other services are not allowed"))
        # title pages need no query; links from search results carry tracking
        url = parsed._replace(query="", fragment="").geturl()
        if not SAFE_URL_RE.fullmatch(url):
            return "this link has characters that are not allowed; use the plain https page link"
        app = apps[app_hosts[host]]
        path = parsed.path or "/"
        if app.get("pages") and not re.fullmatch(app["pages"], path):
            return (f"not a {app.get('label', 'streaming')} title page: use the film's or series' own page"
                    + (f" (e.g. {app['example']})" if app.get("example") else "")
                    + fill("; if you can't find it, tell {owner} rather than opening a search"))
        play = app.get("autoplay") or {}
        press = []
        if play.get("key") and not HOME_PATH_RE.fullmatch(path):
            press = ["--press", play["key"], "--delay", str(float(play.get("delay", 12))),
                     "--times", str(int(play.get("times", 1)))]
        rc, out = remote_run(key, "link", url, opts=press, timeout=90)
        last["device"] = key
        name, label = devices[key].get("name", key), app.get("label", "the app")
        if rc != 0:
            return f"{label} did not open the link on {name}: {cap(out, 600)}"
        if press:
            return (f"title page sent to {label} on {name} and OK pressed to start it. The box "
                    + fill("can't confirm what is on screen: tell {owner} it should be starting, "
                           "and to press Play if it stays on the page"))
        return f"page sent to {label} on {name} (the box can't confirm what is on screen)"

    @broker.tool()
    def tv_devices() -> str:
        """List the TVs that tv_cast, tv_control and tv_open can use, the default one, and the services tv_open allows."""
        lines = [f"- {k}: {v.get('name', k)}{' (default)' if k == default else ''}"
                 f"{' (Android TV: also tv_open)' if k in remote_devices else ''}" for k, v in devices.items()]
        for k, a in apps.items():
            lines.append(f"tv_open: {a.get('label', k)} ({', '.join(a.get('hosts', []))})"
                         + (f", e.g. {a['example']}" if a.get("example") else ""))
        return "\n".join(lines) or "no TV configured"
