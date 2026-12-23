"""Orange (France) "Décodeur TV UHD": the box's own HTTP remote, no account or pairing.

Observed on a WHD94 decoder (2026-12):
- :8080/remoteControl/cmd?operation=10 says what is on screen (osdContext: HOMEPAGE,
  LIVE, or the app's name), what live TV is doing, whether the box is in standby,
  and its MAC address;
- operation=01 presses a remote key, by number. The box takes any key in any
  state and answers "ok", so this driver reads the state before and after;
- YouTube opens through DIAL (:52235/apps/YouTube) and is then driven like a
  phone does (helpers/yt_lounge.py): real play, pause and seek, with the
  player's own confirmation. Disney+ has no such entry: its channel number
  opens it, and only the remote's keys act in it;
- after a while in standby it leaves the network altogether: no key reaches it
  then. Wake-on-LAN brings it back to standby in about 10 s (although it says
  wolSupport 0), and the power key works again. That needs its `mac`;
- the mute state can be read (UPnP, :42300); the volume level it reports there
  does not follow the volume keys, so it is not shown.

The remote has no password: this driver's limits are the only ones.
- `mac` in the config pins the box: home networks share address ranges, and on
  another one this address can be somebody else's device.
- Arrows, OK and back only work inside the listed apps. In Orange's own menus
  a blind OK can rent a film.
- There is no way to send an arbitrary key or operation.
- Play, pause, forward and rewind are off on live TV unless `live_pause = true`:
  right after a pause there, the decoder it was tried on stopped reacting to
  most keys (seen once; a channel change alone did not do it). Standby and
  back (`power_off`, `power_on`) cleared it.

    decoder = { type = "orange", name = "Décodeur TV", host = "192.168.1.22", mac = "00:11:22:33:44:55" }
    [plugins.tv.devices.decoder.profiles.disneyplus]   # optional: keys that pick a profile
    alice = ["RIGHT", "OK"]                            # once the app is open
"""

from __future__ import annotations

import http.client
import json
import re
import time
import urllib.error
import urllib.parse
import urllib.request

from hostbroker.core import cap, run
from hostbroker.media import network
from hostbroker.media.base import HELPERS, Driver, MediaError, path_option

# seen once: only status, mute and the power key still worked, and standby and back cleared it
FROZEN = "it may be frozen. tv_control power_off, then power_on, brings it back (unplug it only if that fails)"
KEYS = {"power": 116, "home": 139, "back": 158, "ok": 352, "up": 103, "down": 108, "left": 105, "right": 106,
        "volume_up": 115, "volume_down": 114, "mute": 113, "channel_up": 402, "channel_down": 403,
        "play_pause": 164, "forward": 159, "rewind": 168}
DIGITS = {str(d): 512 + d for d in range(10)}
NAV = ("up", "down", "left", "right", "ok", "back")
# How each app opens, and the osdContext that proves it did.
APPS = {
    "youtube": {"label": "YouTube", "dial": "YouTube", "context": "youtube"},
    "disneyplus": {"label": "Disney+", "channel": 68, "context": "DisneyPlus"},
}
NAME_RE = re.compile(r"[A-Za-z0-9_+.-]{1,40}")
VIDEO_ID_RE = re.compile(r"[A-Za-z0-9_-]{11}")
MAX_REPLY = 100_000


class NoAnswer(MediaError):
    """Nothing at that address: the box sleeps, is unplugged, or is on another network."""


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


# straight to the box: no proxy from the environment, no redirect to elsewhere
_open = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect).open


def app_key(name: str) -> str:
    """"Disney+", "disney plus" -> "disneyplus"."""
    return re.sub(r"[^a-z0-9]", "", name.lower().replace("+", "plus"))


def video_id(url: str) -> str | None:
    """The single video a YouTube link names, if any."""
    p = urllib.parse.urlparse(url)
    parts = [s for s in p.path.split("/") if s]
    found = (urllib.parse.parse_qs(p.query).get("v") or [""])[0]
    if not found and parts:
        if (p.hostname or "").lower() == "youtu.be":
            found = parts[0]
        elif len(parts) > 1 and parts[0] in ("shorts", "live", "embed"):
            found = parts[1]
    return found if VIDEO_ID_RE.fullmatch(found) else None


def _mac(value) -> str:
    return re.sub(r"[^0-9a-f]", "", str(value).lower())


class Orange(Driver):
    type = "orange"

    @classmethod
    def recognise(cls, seen):
        if seen.how != "upnp" or not re.match(r"d[ée]codeur tv", seen.name, re.I):
            return None
        try:
            state = cls("found", {"host": seen.host}, {})._state(timeout=2)
        except MediaError:
            return None
        mac = str(state.get("macAddress", ""))
        return {"name": "Décodeur TV Orange", **({"mac": mac, "id": _mac(mac)} if len(_mac(mac)) == 12 else {})}

    label = "Orange TV"
    actions = frozenset({"play", "pause", "stop", "status", "home", "mute", "unmute", "volume_up", "volume_down",
                         "seek", "forward", "rewind", "original_audio", "channel", "channel_up", "channel_down",
                         *NAV, "power_on", "power_off"})
    features = frozenset({"cast", "app"})
    pause_s = 1.0       # what the box needs before its state follows a key
    poll_s = 0.5
    key_s = 0.4         # between two digits
    app_wait_s = 35.0   # Disney+ took 15 s, YouTube 10 s
    power_s = 20.0
    wake_s = 15.0       # after each wake-up signal; it took 9 s

    def __init__(self, key, dev, options):
        super().__init__(key, dev, options)
        if not self.host:
            raise ValueError(f"tv: device {key!r}: type orange needs a host")
        self.mac = _mac(dev.get("mac", ""))
        if dev.get("mac") and len(self.mac) != 12:
            raise ValueError(f"tv: device {key!r}: mac must look like 00:11:22:33:44:55")
        self.remote = f"http://{self.host}:{int(dev.get('port', 8080))}/remoteControl/cmd"
        self.dial = f"http://{self.host}:{int(dev.get('dial_port', 52235))}/apps/"
        self.upnp = f"http://{self.host}:{int(dev.get('upnp_port', 42300))}/RenderingControl/control"
        self.python = path_option(options.get("catt_python"), "~/.local/share/uv/tools/catt/bin/python")
        self.apps = {k: dict(v) for k, v in {**APPS, **{app_key(k): v for k, v in dev.get("apps", {}).items()}}.items()}
        for name, app in self.apps.items():
            channel = app.get("channel")
            if not NAME_RE.fullmatch(str(app.get("context", ""))) or not (
                    NAME_RE.fullmatch(str(app.get("dial", ""))) or (type(channel) is int and 1 <= channel <= 999)):
                raise ValueError(f"tv: device {key!r}: app {name!r} needs a context, and a dial name or a channel")
        self.profiles: dict[str, dict[str, list[str]]] = {}
        for name, table in dev.get("profiles", {}).items():
            if app_key(name) not in self.apps:
                raise ValueError(f"tv: device {key!r}: profiles for unknown app {name!r}")
            for who, keys in table.items():
                if not keys or len(keys) > 20 or any(str(k).lower() not in NAV for k in keys):
                    raise ValueError(f"tv: device {key!r}: profile {who!r}: keys must be a list of "
                                     + ", ".join(k.upper() for k in NAV))
            self.profiles[app_key(name)] = {str(w).strip().lower(): [str(k).lower() for k in keys]
                                            for w, keys in table.items()}
        self.live_pause = bool(dev.get("live_pause", False))
        self.profile_delay_s = float(dev.get("profile_delay", 6))

    def tag(self) -> str:
        out = f"{self.label}: tv_app opens {', '.join(a.get('label', k) for k, a in self.apps.items())}"
        for app, table in self.profiles.items():
            out += f"; {self.apps[app].get('label', app)} profiles: {', '.join(table)}"
        return out

    # --- the box ---

    def _http(self, url: str, data: bytes | None = None, headers: dict | None = None, timeout: float = 4) -> str:
        req = urllib.request.Request(url, data=data, headers=headers or {})
        try:
            with _open(req, timeout=timeout) as resp:
                return resp.read(MAX_REPLY).decode("utf-8", "replace")
        except urllib.error.HTTPError as exc:
            exc.close()
            raise MediaError(f"{self.name} refused the request (HTTP {exc.code})") from exc
        except (OSError, ValueError, http.client.HTTPException) as exc:
            raise NoAnswer(f"{self.name} does not answer at {self.host}: it may be in deep standby"
                           + (" (tv_control power_on wakes it)" if self.mac else "")
                           + ", unplugged, or on another network") from exc

    def _cmd(self, timeout: float = 4, **params) -> dict:
        text = self._http(f"{self.remote}?{urllib.parse.urlencode(params)}", timeout=timeout)
        try:
            result = json.loads(text)["result"]
            code, data = str(result["responseCode"]), result.get("data") or {}
        except (ValueError, KeyError, TypeError, AttributeError, RecursionError) as exc:
            raise MediaError(f"the device at {self.host} is not an Orange TV decoder") from exc
        if code != "0" or not isinstance(data, dict):
            raise MediaError(f"{self.name} refused the command (code {cap(code, 20)})")
        return data

    def _state(self, timeout: float = 4) -> dict:
        """What the box says it is doing, once sure it is the right box."""
        data = self._cmd(timeout, operation=10)
        if "osdContext" not in data:
            raise MediaError(f"the device at {self.host} is not an Orange TV decoder")
        if self.mac and _mac(data.get("macAddress", "")) != self.mac:
            raise MediaError(f"the decoder at {self.host} is not {self.name} (another MAC address): "
                             "this computer is probably on another network. Nothing was sent")
        return data

    def reachable(self) -> bool:
        try:
            self._state(timeout=2)
            return True
        except MediaError:
            return False

    def _press(self, name: str, times: int = 1) -> None:
        for i in range(times):
            if i:
                time.sleep(self.poll_s / 2)
            self._cmd(operation="01", key=KEYS.get(name) or DIGITS[name], mode=0)

    def _wait(self, test, seconds: float) -> dict | None:
        """The first state that passes the test, or None after that many seconds.

        A key was just sent: a box busy with it may miss a poll."""
        end = time.monotonic() + seconds
        while True:
            try:
                state = self._state()
                if test(state):
                    return state
            except MediaError:
                pass
            if time.monotonic() >= end:
                return None
            time.sleep(self.poll_s)

    @staticmethod
    def _asleep(state: dict) -> bool:
        return str(state.get("activeStandbyState")) == "1"

    def _wake(self) -> dict:
        """The state of a box that had left the network, once back in plain standby."""
        for _ in range(2):
            try:
                network.wake(self.mac, self.host)
            except OSError as exc:
                raise MediaError(f"could not send {self.name} the wake-up signal: {exc}") from exc
            if state := self._wait(lambda s: True, self.wake_s):
                return state
        raise NoAnswer(f"{self.name} was sent the wake-up signal twice and still does not answer: it is unplugged, "
                       "on another network, or needs its own remote")

    def _awake(self) -> dict:
        state = self._state()
        if self._asleep(state):
            raise MediaError(f"{self.name} is in standby: use power_on first")
        return state

    def _app(self, state: dict) -> str | None:
        """The listed app on screen."""
        return next((k for k, a in self.apps.items() if a["context"] == state.get("osdContext")), None)

    def _app_label(self, app: str) -> str:
        return self.apps[app].get("label", app)

    def _describe(self, state: dict) -> str:
        if self._asleep(state):
            return "in standby"
        app, context = self._app(state), str(state.get("osdContext"))
        if app:
            return f"showing {self._app_label(app)}"
        if context == "HOMEPAGE":
            return "on its home screen"
        if context == "LIVE":
            return "showing live TV" + (" (paused)" if state.get("playedMediaState") == "PAUSE" else "")
        return f"showing {context if NAME_RE.fullmatch(context) else 'something else'}"

    def _go_home(self, state: dict) -> dict:
        if state.get("osdContext") == "HOMEPAGE":
            return state
        self._press("home")
        there = self._wait(lambda s: s.get("osdContext") == "HOMEPAGE", 8)
        if not there:
            raise MediaError(f"home key sent, but {self.name} is still {self._describe(self._state())}: {FROZEN}")
        return there

    def _enter_channel(self, state: dict, number: int) -> None:
        if state.get("osdContext") not in ("LIVE", "HOMEPAGE"):
            self._go_home(state)            # an app on screen would take the digits for itself
            time.sleep(2 * self.pause_s)    # the home screen drops keys while it draws
        for digit in str(number):
            self._press(digit)
            time.sleep(self.key_s)

    def _muted(self) -> bool | None:
        body = ('<?xml version="1.0"?><s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/" '
                's:encodingStyle="http://schemas.xmlsoap.org/soap/encoding/"><s:Body>'
                '<u:GetMute xmlns:u="urn:schemas-upnp-org:service:RenderingControl:1"><InstanceID>0</InstanceID>'
                '<Channel>Master</Channel></u:GetMute></s:Body></s:Envelope>').encode()
        try:
            text = self._http(self.upnp, body, {
                "Content-Type": 'text/xml; charset="utf-8"',
                "SOAPACTION": '"urn:schemas-upnp-org:service:RenderingControl:1#GetMute"'})
        except MediaError:
            return None
        m = re.search(r"<CurrentMute>\s*([01])\s*</CurrentMute>", text)
        return m.group(1) == "1" if m else None

    def _youtube(self, cmd: str, *args: str, timeout: int = 40) -> str:
        """helpers/yt_lounge.py on the YouTube app (catt's Python has the library it needs)."""
        rc, out, err = run([self.python, "-I", str(HELPERS / "yt_lounge.py"), cmd,
                            "--app", self.dial + self.apps["youtube"]["dial"], *args], timeout=timeout)
        lines = (out + err).strip().splitlines()
        text = cap(lines[-1], 300) if lines else f"exit {rc}"
        if rc != 0:
            raise MediaError(f"YouTube on {self.name}: {text}")
        return text

    # --- requests ---

    def cast(self, url, *, video_only, start):
        vid = video_id(url)
        if not vid:
            raise MediaError(f"{self.name} plays a link to one video, not a playlist or a channel")
        self._awake()
        return self._youtube("play", "--start", str(start or 0), "--", vid, timeout=75)

    def original_audio(self) -> str:
        try:
            return self._youtube("original-audio", timeout=60)
        except MediaError as exc:
            return f"original audio: {exc}"

    def open_app(self, app, profile):
        key = app_key(app)
        if key not in self.apps:
            raise MediaError(f"unknown app {cap(app, 40)!r} on {self.name}; it opens: "
                             + ", ".join(self._app_label(k) for k in self.apps))
        label, spec = self._app_label(key), self.apps[key]
        who = profile.strip().lower()
        keys = self.profiles.get(key, {}).get(who)
        if who and not keys:
            known = ", ".join(self.profiles.get(key, {})) or "none"
            raise MediaError(f"no {label} profile {cap(profile, 40)!r} in the config (known: {known}). Open the app "
                             "without a profile, then pick it with tv_control left / right / ok")
        state = self._awake()
        if self._app(state) == key:
            return f"{label} is already open on {self.name}" + (
                "; the profile was not changed" if who else "")
        if spec.get("dial"):
            try:
                self._http(self.dial + spec["dial"], b"", {"Content-Type": "text/plain; charset=utf-8"}, timeout=15)
            except MediaError as exc:
                raise MediaError(f"{self.name} answers, but did not open {label}: {FROZEN}") from exc
        else:
            self._enter_channel(state, spec["channel"])
            # the channel shows as live TV, then as a promo page, then the app starts; still on
            # live TV after 10 s, a digit was lost
            if not self._wait(lambda s: s.get("osdContext") not in ("HOMEPAGE", "LIVE"), self.app_wait_s / 3):
                self._enter_channel(self._state(), spec["channel"])
        if not self._wait(lambda s: self._app(s) == key, self.app_wait_s):
            raise MediaError(f"asked {self.name} to open {label}, but it is {self._describe(self._state())}")
        done = f"{label} is open on {self.name} (the decoder confirms it)"
        if not keys:
            return done + ". It may be asking who is watching: tv_control left / right / ok picks a profile"
        time.sleep(self.profile_delay_s)
        for k in keys:
            if self._app(self._state()) != key:
                raise MediaError(f"{label} opened, then closed before the profile was picked")
            self._press(k)
            time.sleep(self.poll_s)
        return done + f"; keys sent to pick the profile {who!r} (the decoder can't confirm which one is active)"

    def control(self, action, value):
        try:
            state = self._state()
        except NoAnswer:
            if action != "power_on" or not self.mac:
                raise
            state = self._wake()
        if action == "status":
            muted = None if self._asleep(state) else self._muted()
            text = f"{self.name} is {self._describe(state)}" + ("; sound muted" if muted else "")
            if self._app(state) == "youtube":
                try:
                    text += f"\n{self._youtube('status')}"
                except MediaError:
                    pass
            return text
        if action in ("power_on", "power_off"):
            want_on = action == "power_on"
            if self._asleep(state) != want_on:
                return f"{self.name} is already {'on' if want_on else 'in standby'}"
            self._press("power")
            if not self._wait(lambda s: self._asleep(s) != want_on, self.power_s):
                raise MediaError(f"power key sent, but {self.name} still says it is {'in standby' if want_on else 'on'}")
            return f"{self.name} is {'on' if want_on else 'in standby'}"
        if self._asleep(state):
            raise MediaError(f"{self.name} is in standby: use power_on first")
        if action in ("volume_up", "volume_down"):
            step = max(1, min(10, value)) if value > 0 else 2
            self._press(action, step)
            return f"volume key sent x{step} (the decoder does not report the level)"
        if action in ("mute", "unmute"):
            return self._mute(action == "mute")
        if action in ("home", "stop"):
            self._go_home(state)
            return f"{self.name} is on its home screen"
        if action == "channel":
            return self._channel(state, value)
        if action in ("channel_up", "channel_down"):
            if state.get("osdContext") != "LIVE":
                raise MediaError(f"{self.name} is {self._describe(state)}, not live TV: use channel with a number")
            self._press(action)
            return "channel key sent"
        if action in NAV:
            if not self._app(state):
                raise MediaError(f"arrows, ok and back only work inside {self._app_names()} (in Orange's menus they "
                                 f"could rent a film); {self.name} is {self._describe(state)}")
            self._press(action, max(1, min(10, value)) if action not in ("ok", "back") else 1)
            return f"{action} sent"
        return self._playback(state, action, value)

    def _app_names(self) -> str:
        return " or ".join(self._app_label(k) for k in self.apps)

    def _mute(self, want: bool) -> str:
        word = "muted" if want else "unmuted"
        now = self._muted()
        if now is want:
            return f"already {word}"
        self._press("mute")
        if now is None:
            return "mute key sent (it toggles, and the decoder did not say whether the sound was on)"
        time.sleep(self.pause_s)
        if self._muted() is not want:
            raise MediaError(f"mute key sent, but {self.name} does not say it is {word}")
        return word

    def _channel(self, state: dict, value: int) -> str:
        if not 1 <= value <= 999:
            raise MediaError("channel needs value = the channel number, 1 to 999")
        self._enter_channel(state, value)
        time.sleep(4 * self.pause_s)
        return f"channel {value} entered; {self.name} is {self._describe(self._state())}"

    def _playback(self, state: dict, action: str, value: int) -> str:
        app = self._app(state)
        if app == "youtube":
            if action == "original_audio":
                return self.original_audio()
            if action == "seek":
                return self._youtube("seek", "--", str(value))
            if action in ("forward", "rewind"):
                step = value if value > 0 else 30
                return self._youtube("skip", "--", str(step if action == "forward" else -step))
            return self._youtube(action)
        if action in ("seek", "original_audio"):
            raise MediaError(f"{action} only works in YouTube; {self.name} is {self._describe(state)}")
        live = state.get("playedMediaState") if state.get("osdContext") == "LIVE" else None
        if not app and not live:
            raise MediaError(f"nothing to {action}: {self.name} is {self._describe(state)}")
        if live and not self.live_pause:
            raise MediaError(f"{action} is switched off on live TV: it may have frozen a decoder. "
                             "The TV's own remote can do it")
        if action in ("forward", "rewind"):
            self._press(action)
            return f"{action} key sent (a fast {action}, not a number of seconds)"
        if live in ("PLAY", "PAUSE"):
            want = action.upper()
            if live == want:
                return "already " + ("playing" if want == "PLAY" else "paused")
            self._press("play_pause")
            if not self._wait(lambda s: s.get("playedMediaState") == want, 5):
                raise MediaError(f"{action} key sent, but {self.name} is {self._describe(self._state())}")
            return "playing" if want == "PLAY" else "paused"
        self._press("play_pause")
        return (f"play/pause key sent to {self._app_label(app) if app else 'live TV'}. The key toggles and the decoder "
                "can't say whether it plays: if it did the opposite, send it again")
