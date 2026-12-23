"""Hermetic tests of the media drivers: a simulated Orange decoder on localhost,
fake catt and helper interpreters that record their arguments."""

from __future__ import annotations

import asyncio
import contextlib
import http.server
import importlib
import io
import json
import os
import re
import socket
import subprocess
import sys
import threading
import types
import unittest
import urllib.parse
from pathlib import Path
from unittest import mock

from test_hostbroker import Base, call  # noqa: F401 (puts the repo on sys.path)

from hostbroker import media  # noqa: E402
from hostbroker.helpers import yt_lounge  # noqa: E402
from hostbroker.loader import build  # noqa: E402
from hostbroker.media import orange  # noqa: E402

CATT_PYTHON = Path.home() / ".local/share/uv/tools/catt/bin/python"
MAC = "00:11:22:33:44:55"
DIAL = '<service><name>YouTube</name><state>{}</state><additionalData>{}</additionalData></service>'


class Box:
    """A decoder that reacts to keys the way the real one was seen to."""

    def __init__(self):
        self.context, self.media, self.standby, self.muted, self.mac = "HOMEPAGE", "NA", "0", False, MAC
        self.keys: list[int] = []
        self.launched: list[str] = []
        self.digits = ""
        self.stuck = False      # takes keys, does nothing
        self.drop = 0           # number of digits still to lose
        self.bad_reply = None
        box = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def reply(self, text: str, code: int = 200):
                raw = text.encode()
                self.send_response(code)
                if code == 302:
                    self.send_header("Location", "http://127.0.0.1:9/")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_GET(self):
                url = urllib.parse.urlparse(self.path)
                q = dict(urllib.parse.parse_qsl(url.query))
                if url.path != "/remoteControl/cmd":
                    return self.reply("Not found", 404)
                if box.bad_reply is not None:
                    return self.reply(*box.bad_reply)
                data = {}
                if q["operation"] == "10":
                    data = {"osdContext": box.context, "playedMediaState": box.media, "macAddress": box.mac,
                            "activeStandbyState": box.standby}
                else:
                    box.press(int(q["key"]))
                self.reply(json.dumps({"result": {"responseCode": "0", "message": "ok", "data": data}}))

            def do_POST(self):
                self.rfile.read(int(self.headers.get("Content-Length") or 0))
                if self.path == "/RenderingControl/control":
                    return self.reply(f"<x><CurrentMute>{int(box.muted)}</CurrentMute></x>")
                box.launched.append(self.path)
                box.context = "youtube"
                self.reply("", 201)

            def log_message(self, *args):
                pass

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, args=(0.02,), daemon=True).start()
        self.port = self.server.server_address[1]

    def press(self, key: int) -> None:
        self.keys.append(key)
        if self.stuck:
            return
        if key == 139:
            self.context, self.media = "HOMEPAGE", "NA"
        elif key == 113:
            self.muted = not self.muted
        elif key == 116:
            self.standby = "0" if self.standby == "1" else "1"
        elif key == 164 and self.context == "LIVE":
            self.media = "PAUSE" if self.media == "PLAY" else "PLAY"
        elif 512 <= key <= 521 and self.drop:
            self.drop -= 1
        elif 512 <= key <= 521:
            self.digits += str(key - 512)
            self.context, self.media = ("DisneyPlus", "NA") if self.digits.endswith("68") else ("LIVE", "PLAY")


class OrangeTests(Base):
    def setUp(self):
        super().setUp()
        self.box = Box()
        self.log = self.tmp / "argv.log"
        self.python = self.fake("catt-python", "YouTube: playing https://youtu.be/abcdefghijk at 0:01 of 0:19")
        for name in ("pause_s", "poll_s", "key_s"):
            patch = mock.patch.object(orange.Orange, name, 0.01)
            patch.start()
            self.addCleanup(patch.stop)
        patch = mock.patch.object(orange.Orange, "app_wait_s", 0.3)
        patch.start()
        self.addCleanup(patch.stop)

    def tearDown(self):
        self.box.server.shutdown()
        self.box.server.server_close()
        super().tearDown()

    def fake(self, name: str, output: str, code: int = 0):
        path = self.tmp / name
        path.write_text(f"#!/bin/sh\nprintf '%s\\n' \"{name} $*\" >> '{self.log}'\necho '{output}'\nexit {code}\n")
        os.chmod(path, 0o700)
        return path

    def lines(self) -> list[str]:
        return self.log.read_text().splitlines() if self.log.exists() else []

    def broker(self, dev: str = "", extra: str = "", top: str = ""):
        p = self.box.port
        return build(self.config(f"""
            [plugins.tv]
            default = "decoder"
            catt_python = "{self.python}"
            original_audio = false
            {top}
            [plugins.tv.devices.decoder]
            type = "orange"
            name = "Decoder"
            host = "127.0.0.1"
            mac = "{MAC}"
            port = {p}
            dial_port = {p}
            upnp_port = {p}
            profile_delay = 0
            {dev}
            {extra}
            """, plugins=("tv",)))

    def test_disneyplus_opens_by_channel_from_an_app(self):
        self.box.context = "youtube"
        b = self.broker()
        out = call(b, "tv_app", app="Disney+")
        self.assertIn("Disney+ is open on Decoder (the decoder confirms it)", out)
        self.assertIn("who is watching", out)
        self.assertEqual(self.box.keys, [139, 518, 520])    # home first, or the app gets the digits
        self.assertIn("already open", call(b, "tv_app", app="disney plus"))
        self.assertEqual(len(self.box.keys), 3)

    def test_a_lost_digit_is_entered_again(self):
        self.box.drop = 1
        self.assertIn("Disney+ is open", call(self.broker(), "tv_app", app="disneyplus"))
        self.assertEqual(self.box.keys, [518, 520, 518, 520])

    def test_profile_keys(self):
        b = self.broker(extra='[plugins.tv.devices.decoder.profiles.disneyplus]\nAlice = ["RIGHT", "OK"]')
        self.assertIn("Disney+ profiles: alice", call(b, "tv_devices"))
        self.assertIn("known: alice", call(b, "tv_app", app="disneyplus", profile="Bob"))
        self.assertIn("known: none", call(b, "tv_app", app="youtube", profile="Alice"))
        self.assertEqual(self.box.keys, [])
        self.assertIn("keys sent to pick the profile 'alice'", call(b, "tv_app", app="disneyplus", profile="Alice"))
        self.assertEqual(self.box.keys, [518, 520, 106, 352])

    def test_youtube_opens_by_dial(self):
        b = self.broker()
        self.assertIn("YouTube is open", call(b, "tv_app", app="youtube"))
        self.assertEqual((self.box.launched, self.box.keys), (["/apps/YouTube"], []))

    def test_app_that_does_not_open_is_an_error(self):
        self.box.stuck = True
        self.assertEqual(call(self.broker(), "tv_app", app="disneyplus"),
                         "asked Decoder to open Disney+, but it is on its home screen")
        self.assertIn("unknown app 'netflix' on Decoder; it opens: YouTube, Disney+",
                      call(self.broker(), "tv_app", app="netflix"))

    def test_cast_goes_to_the_youtube_app(self):
        b = self.broker()
        out = call(b, "tv_cast", url="https://youtu.be/abcdefghijk?t=1m30s")
        self.assertIn("casting to Decoder: YouTube: playing", out)
        self.assertTrue(self.lines()[-1].endswith(
            f"helpers/yt_lounge.py play --app http://127.0.0.1:{self.box.port}/apps/YouTube --start 90 -- abcdefghijk"))
        n = len(self.lines())
        self.assertIn("one video", call(b, "tv_cast", url="https://www.youtube.com/playlist?list=PL123"))
        self.assertEqual(len(self.lines()), n)

    def test_video_ids(self):
        for url in ("https://www.youtube.com/watch?v=abcdefghijk&list=PL1", "https://youtu.be/abcdefghijk",
                    "https://www.youtube.com/shorts/abcdefghijk", "https://youtube.com/live/abcdefghijk?x=1"):
            self.assertEqual(orange.video_id(url), "abcdefghijk", url)
        for url in ("https://www.youtube.com/", "https://youtu.be/short", "https://www.youtube.com/@somebodyyy",
                    "https://www.youtube.com/watch?v=abcdefghij%22"):
            self.assertIsNone(orange.video_id(url), url)

    def test_youtube_playback_uses_the_player(self):
        self.box.context = "youtube"
        b = self.broker()
        for action, value, tail in (("pause", -1, "pause --app {}"), ("play", -1, "play --app {}"),
                                    ("seek", 90, "seek --app {} -- 90"), ("rewind", -1, "skip --app {} -- -30"),
                                    ("forward", 15, "skip --app {} -- 15"),
                                    ("original_audio", -1, "original-audio --app {}")):
            self.assertIn("YouTube: playing", call(b, "tv_control", action=action, value=value))
            url = f"http://127.0.0.1:{self.box.port}/apps/YouTube"
            self.assertTrue(self.lines()[-1].endswith("yt_lounge.py " + tail.format(url)), self.lines()[-1])
        self.assertIn("Decoder is showing YouTube", call(b, "tv_control", action="status"))
        self.assertEqual(self.box.keys, [])

    def test_live_tv_is_not_paused_by_default(self):
        b = self.broker()
        call(b, "tv_control", action="channel", value=2)
        for action in ("pause", "play", "forward", "rewind"):
            self.assertIn("switched off on live TV", call(b, "tv_control", action=action))
        self.assertEqual(self.box.keys, [514])

    def test_live_tv(self):
        b = self.broker(dev="live_pause = true")
        self.assertIn("nothing to pause: Decoder is on its home screen", call(b, "tv_control", action="pause"))
        self.assertIn("not live TV", call(b, "tv_control", action="channel_up"))
        self.assertEqual(self.box.keys, [])
        self.assertEqual(call(b, "tv_control", action="channel", value=2),
                         "channel 2 entered; Decoder is showing live TV")
        self.assertEqual(call(b, "tv_control", action="play"), "already playing")
        self.assertEqual(call(b, "tv_control", action="pause"), "paused")
        self.assertIn("live TV (paused)", call(b, "tv_control", action="status"))
        call(b, "tv_control", action="channel_up")
        self.assertEqual(self.box.keys, [514, 164, 402])
        self.assertIn("only works in YouTube", call(b, "tv_control", action="seek", value=5))
        for bad in (-1, 0, 1000):
            self.assertIn("1 to 999", call(b, "tv_control", action="channel", value=bad))
        self.assertEqual(call(b, "tv_control", action="stop"), "Decoder is on its home screen")

    def test_menu_keys_only_inside_listed_apps(self):
        b = self.broker()
        for context in ("HOMEPAGE", "LIVE", "VOD", "PROMO_TV"):
            self.box.context = context
            for action in orange.NAV:
                self.assertIn("could rent a film", call(b, "tv_control", action=action))
        self.assertEqual(self.box.keys, [])
        self.box.context = "DisneyPlus"
        self.assertEqual(call(b, "tv_control", action="right", value=2), "right sent")
        self.assertEqual(call(b, "tv_control", action="ok", value=9), "ok sent")
        self.assertEqual(self.box.keys, [106, 106, 352])

    def test_other_apps_get_a_toggle_and_no_claim(self):
        self.box.context = "DisneyPlus"
        out = call(self.broker(), "tv_control", action="pause")
        self.assertIn("can't say whether it plays", out)
        self.assertEqual(self.box.keys, [164])

    def test_mute_and_volume(self):
        b = self.broker()
        self.assertEqual(call(b, "tv_control", action="unmute"), "already unmuted")
        self.assertEqual(call(b, "tv_control", action="mute"), "muted")
        self.assertIn("sound muted", call(b, "tv_control", action="status"))
        self.assertEqual(self.box.keys, [113])
        self.assertIn("x10 (the decoder does not report", call(b, "tv_control", action="volume_up", value=50))
        self.assertEqual(self.box.keys[1:], [115] * 10)
        self.assertIn("volume is not supported on Orange TV device Decoder",
                      call(b, "tv_control", action="volume", value=20))

    def test_standby(self):
        self.box.standby = "1"
        b = self.broker()
        for tool, args in (("tv_app", {"app": "youtube"}), ("tv_cast", {"url": "https://youtu.be/abcdefghijk"}),
                           ("tv_control", {"action": "volume_up"})):
            self.assertIn("in standby: use power_on", call(b, tool, **args))
        self.assertEqual((self.box.keys, self.box.launched, self.lines()), ([], [], []))
        self.assertIn("already in standby", call(b, "tv_control", action="power_off"))
        self.assertEqual(call(b, "tv_control", action="power_on"), "Decoder is on")
        self.assertIn("already on", call(b, "tv_control", action="power_on"))
        self.assertEqual(self.box.keys, [116])

    def asleep(self, wakes: bool = True) -> list:
        """The box has left the network; the wake-up signal brings it back to standby."""
        self.box.standby, signals, real, gone = "1", [], orange._open, [True]

        def wake(mac, host):
            signals.append((mac, host))
            gone[0] = not (wakes and len(signals) == 2)     # the first one is lost

        def answer(*args, **kwargs):
            if gone[0]:
                raise OSError("no route to host")
            return real(*args, **kwargs)

        for patch in (mock.patch.object(orange, "_open", answer), mock.patch.object(orange.network, "wake", wake),
                      mock.patch.object(orange.Orange, "wake_s", 0.05)):
            patch.start()
            self.addCleanup(patch.stop)
        return signals

    def test_deep_standby(self):
        signals = self.asleep()
        b = self.broker()
        for tool, args in (("tv_app", {"app": "youtube"}), ("tv_control", {"action": "status"}),
                           ("tv_control", {"action": "power_off"})):
            self.assertIn("deep standby (tv_control power_on wakes it)", call(b, tool, **args))
        self.assertEqual(signals, [])       # only power_on wakes it
        self.assertEqual(call(b, "tv_control", action="power_on"), "Decoder is on")
        self.assertEqual(signals, [(MAC.replace(":", ""), "127.0.0.1")] * 2)
        self.assertEqual(self.box.keys, [116])

    def test_a_box_that_does_not_wake(self):
        signals = self.asleep(wakes=False)
        self.assertIn("sent the wake-up signal twice", call(self.broker(), "tv_control", action="power_on"))
        self.assertEqual((len(signals), self.box.keys), (2, []))

    def test_wake_up_signal(self):
        with mock.patch.object(orange.network.socket, "socket") as sock, mock.patch.object(orange.network.time, "sleep"):
            sock.return_value.__enter__.return_value.getsockname.return_value = ("192.168.1.33", 5)
            orange.network.wake(MAC, "192.168.1.14")
            sent = sock.return_value.__enter__.return_value
        packet, to = sent.sendto.call_args.args
        self.assertEqual((packet, to), (b"\xff" * 6 + bytes.fromhex("001122334455") * 16, ("255.255.255.255", 9)))
        sent.bind.assert_called_once_with(("192.168.1.33", 0))

    def test_another_box_at_the_address_gets_nothing(self):
        self.box.mac = "66:77:88:99:AA:BB"
        b = self.broker(extra='[plugins.tv.devices.living]\nname = "Living"\nhost = "10.0.0.20"',
                        top='default_order = ["decoder", "living"]')
        with mock.patch("hostbroker.media.cast.answers", return_value=True):
            devs = call(b, "tv_devices")
        self.assertRegex(devs, r"- decoder: .*does not answer now")
        self.assertIn("- living: Living (default)", devs)
        for tool, args in (("tv_app", {"app": "disneyplus", "device": "decoder"}),
                           ("tv_cast", {"url": "https://youtu.be/abcdefghijk", "device": "decoder"}),
                           ("tv_control", {"action": "mute", "device": "decoder"}),
                           ("tv_control", {"action": "power_off", "device": "decoder"})):
            self.assertIn("another MAC address", call(b, tool, **args))
        self.assertEqual((self.box.keys, self.box.launched, self.lines()), ([], [], []))

    def test_unusable_replies(self):
        b = self.broker()
        for reply, text in ((("<html>router</html>",), "is not an Orange TV decoder"),
                            (('{"result": {"responseCode": "0", "data": {}}}',), "is not an Orange TV decoder"),
                            (("[]",), "is not an Orange TV decoder"),
                            (('{"result": {"responseCode": "0", "data": []}}',), "is not an Orange TV decoder"),
                            (("[" * 60_000,), "is not an Orange TV decoder"),
                            (('{"result": {"responseCode": "-22"}}',), "refused the command"),
                            (("", 302), "HTTP 302"), (("", 500), "HTTP 500")):
            self.box.bad_reply = reply
            self.assertIn(text, call(b, "tv_control", action="mute"), reply)
        self.box.server.shutdown()
        self.box.server.server_close()
        self.assertIn("does not answer at 127.0.0.1", call(b, "tv_control", action="mute"))

    def test_a_frozen_box_says_how_to_recover(self):
        self.box.context = "LIVE"
        self.box.stuck = True
        with mock.patch("hostbroker.media.orange.Orange._wait", return_value=None):
            self.assertIn("power_off, then power_on", call(self.broker(), "tv_control", action="home"))

    def test_android_tv_power(self):
        for out, answer in (("in standby", "Box is in standby"), ("already in standby", "Box is already in standby")):
            box = media.build_device("box", {"name": "Box", "host": "10.0.0.21", "remote": True},
                                     {"atv_python": str(self.fake("atv", out))})
            self.assertEqual(box.control("power_off"), answer)
        box = media.build_device("box", {"name": "Box", "host": "10.0.0.21", "remote": True},
                                 {"atv_python": str(self.fake("atv", "tried the power key, but no", 1))})
        with self.assertRaisesRegex(media.base.MediaError, "tried the power key, but no"):
            box.control("power_on")
        cast_only = media.build_device("s", {"name": "S", "host": "10.0.0.22"}, {})
        with self.assertRaisesRegex(media.base.MediaError, "not supported"):
            cast_only.control("power_off")

    def test_a_missed_poll_after_a_key_is_not_a_failure(self):
        b = self.broker()
        press = self.box.press

        def press_then_hiccup(key):
            press(key)
            self.box.bad_reply = ("", 500)
            threading.Timer(0.1, lambda: setattr(self.box, "bad_reply", None)).start()

        self.box.press = press_then_hiccup
        self.box.context = "LIVE"
        self.assertEqual(call(b, "tv_control", action="home"), "Decoder is on its home screen")

    def test_a_device_that_is_not_http(self):
        with socket.create_server(("127.0.0.1", 0)) as server:
            def banner():
                conn, _ = server.accept()
                with conn:
                    conn.recv(1000)
                    conn.sendall(b"SSH-2.0-something\r\n")
            threading.Thread(target=banner, daemon=True).start()
            dev = media.build_device("d", {"type": "orange", "host": "127.0.0.1", "port": server.getsockname()[1]}, {})
            self.assertFalse(dev.reachable())

    def test_title_links_go_to_a_box_that_answers(self):
        atv = self.fake("atv", "ok")
        b = self.broker(extra='''[plugins.tv.devices.box]
            name = "Box"
            host = "10.0.0.21"
            remote = true
            [plugins.tv.apps.x]
            label = "X"
            hosts = ["x.com"]''', top=f'default_order = ["decoder", "box"]\natv_python = "{atv}"')
        with mock.patch("hostbroker.media.androidtv.answers", return_value=True):
            self.assertIn("page sent to X on Box", call(b, "tv_open", url="https://x.com/"))

    def test_default_follows_the_network(self):
        b = self.broker(extra='[plugins.tv.devices.living]\nname = "Living"\nhost = "10.0.0.20"\nremote = true',
                        top='default_order = ["decoder", "living"]')
        call(b, "tv_control", action="volume_up", value=1)
        self.assertEqual(self.box.keys, [115])
        # a title link with no device: the TV that is here can't take it, and says what can be done
        self.assertIn("tv_app opens the app itself", call(b, "tv_open", url="https://www.disneyplus.com/"))

    def test_config_errors(self):
        for dev in ('mac2 = 1\n[plugins.tv.devices.x]\ntype = "nope"\nhost = "h"',
                    '[plugins.tv.devices.x]\ntype = "orange"',
                    '[plugins.tv.devices.x]\ntype = "orange"\nhost = "h"\nmac = "12"',
                    '[plugins.tv.devices.x]\ntype = "orange"\nhost = "h"\napps = { a = { context = "A", channel = 0 } }',
                    '[plugins.tv.devices.x]\ntype = "orange"\nhost = "h"\napps = { a = { context = "A", dial = "../x" } }',
                    '[plugins.tv.devices.x]\ntype = "orange"\nhost = "h"\nprofiles = { disneyplus = { a = ["POWER"] } }',
                    '[plugins.tv.devices.x]\ntype = "orange"\nhost = "h"\nprofiles = { nope = { a = ["OK"] } }'):
            with self.assertRaises(Exception, msg=dev):
                self.broker(extra=dev)


class CastTests(Base):
    def test_name_is_tried_when_nothing_is_at_the_address(self):
        log, catt = self.tmp / "argv.log", self.tmp / "catt"
        catt.write_text(f"#!/bin/sh\necho \"$2\" >> '{log}'\n"
                        "[ \"$2\" = 10.0.0.20 ] && { echo 'Error: No device found at 10.0.0.20' >&2; exit 1; }\necho ok\n")
        os.chmod(catt, 0o700)
        b = build(self.config(f'[plugins.tv]\ncatt = "{catt}"\n[plugins.tv.devices]\n'
                              'living = { name = "Living", host = "10.0.0.20" }\nattic = { name = "Attic" }\n',
                              plugins=("tv",)))
        self.assertEqual(call(b, "tv_control", action="pause"), "ok")
        self.assertEqual(log.read_text().split(), ["10.0.0.20", "Living"])
        # a device known by name only: the cast works, and the audio switch says why it can't
        self.assertIn("needs a fixed host", call(b, "tv_cast", url="https://youtu.be/abcdefghijk", device="attic"))

    def test_a_failed_open_does_not_move_the_controls(self):
        log = self.tmp / "argv.log"
        for name, code in (("catt", 0), ("atv", 1)):
            (self.tmp / name).write_text(f"#!/bin/sh\necho \"{name} $*\" >> '{log}'\nexit {code}\n")
            os.chmod(self.tmp / name, 0o700)
        b = build(self.config(f'[plugins.tv]\ndefault = "living"\ncatt = "{self.tmp / "catt"}"\n'
                              f'atv_python = "{self.tmp / "atv"}"\n[plugins.tv.devices]\n'
                              'living = { name = "L", host = "10.0.0.20" }\n'
                              'box = { name = "B", host = "10.0.0.21", remote = true }\n'
                              '[plugins.tv.apps.x]\nlabel = "X"\nhosts = ["x.com"]\n', plugins=("tv",)))
        self.assertIn("did not open the link", call(b, "tv_open", url="https://x.com/"))
        call(b, "tv_control", action="pause")
        self.assertEqual(log.read_text().splitlines()[-1], "catt -d 10.0.0.20 pause")

    def test_types(self):
        self.assertEqual(media.driver_types({"host": "h", "remote": True}), ["androidtv", "cast"])
        self.assertEqual(media.driver_types({"name": "n", "remote": True}), ["cast"])
        self.assertEqual(media.driver_types({"name": "n", "dlna": "q"}), ["dlna"])
        self.assertEqual(media.driver_types({"type": ["androidtv"], "host": "h"}), ["androidtv"])
        for driver in media.DRIVERS.values():
            self.assertLessEqual(driver.actions, set(media.ACTIONS), driver.type)

    def test_every_option_read_is_declared(self):
        from hostbroker.plugins import tv
        root = media.__path__[0]
        read = set()
        for path in [tv.__file__, *(os.path.join(root, f) for f in os.listdir(root) if f.endswith(".py"))]:
            with open(path) as fh:
                read |= set(re.findall(r'\boptions\.get\("(\w+)"', fh.read()))
        self.assertEqual(read - set(tv.META["options"]), set())


class Lounge(unittest.TestCase):
    REPLY = ('62\n[[5,["nowPlaying",{}]],[6,["nowPlaying",{"videoId":"abcdefghijk","currentTime":"4.4",'
             '"duration":"3700.2","state":"1"}]],[7,["onVolumeChanged",{"volume":"100"}]]]')

    def test_state(self):
        event = yt_lounge.now_playing(self.REPLY)
        self.assertEqual(yt_lounge.describe(event), "YouTube: playing https://youtu.be/abcdefghijk at 0:04 of 1:01:40")
        self.assertEqual(yt_lounge.now_playing('[["nowPlaying",{"videoId":"<script>"}]]'), {})
        self.assertIn("no video", yt_lounge.describe({}))

    def test_screen_id(self):
        replies = [DIAL.format("stopped", ""), "", DIAL.format("running", ""),
                   DIAL.format("running", "<screenId>abc123def456</screenId>")]
        with mock.patch.object(yt_lounge, "dial", side_effect=replies) as dial, mock.patch("time.sleep"):
            self.assertEqual(yt_lounge.screen("http://box/apps/YouTube", launch=True), "abc123def456")
        self.assertEqual([c.kwargs.get("launch", False) for c in dial.call_args_list], [False, True, False, False])
        with mock.patch.object(yt_lounge, "dial", return_value=DIAL.format("stopped", "")), \
                self.assertRaises(SystemExit):
            yt_lounge.screen("http://box/apps/YouTube", launch=False)

    @unittest.skipUnless(CATT_PYTHON.exists(), "catt is not installed")
    def test_casttube_has_what_the_player_uses(self):
        code = ("import sys; sys.path.insert(0, sys.argv[1]); import yt_lounge; p = yt_lounge.Player('x'); a = p.api; "
                "[getattr(a, n) for n in 'BIND_URL LOUNGE_ID_HEADER SID GSESSIONID VER CVER RID TYPE AID CI BIND_DATA'.split()]; "
                "[getattr(p.session, n) for n in '_bind _start_session _do_post _format_session_params in_session'.split()]")
        subprocess.run([str(CATT_PYTHON), "-I", "-c", code, os.path.dirname(yt_lounge.__file__)], check=True, timeout=30)

    def test_state_that_comes_late(self):
        player = object.__new__(yt_lounge.Player)
        player.api = mock.Mock(TYPE="TYPE", AID="AID", CI="CI", BIND_DATA={})
        with mock.patch.object(player, "_bind", create=True) as bind, mock.patch("time.sleep"), \
                mock.patch.object(player, "_post", side_effect=["", '[["nowPlaying",{}]]', self.REPLY]):
            self.assertEqual(player.now()["state"], "1")
        bind.assert_called_once()
        with mock.patch.object(player, "_bind", create=True), mock.patch("time.sleep"), \
                mock.patch.object(player, "_post", return_value=""):
            self.assertEqual(player.now(), {})

    def test_a_failed_look_after_a_command_is_not_a_refusal(self):
        player = object.__new__(yt_lounge.Player)
        with mock.patch.object(player, "now", create=True, side_effect=ConnectionError), mock.patch("time.sleep"):
            self.assertEqual(player.wait(lambda e: True, 0.01), (False, {}))

    def test_parser(self):
        a = yt_lounge.parser().parse_args(["play", "--app", "u", "--start", "90", "--", "-bcdefghijk"])
        self.assertEqual((a.cmd, a.start, a.video_id), ("play", 90, "-bcdefghijk"))
        self.assertEqual(yt_lounge.parser().parse_args(["skip", "--app", "u", "--", "-30"]).seconds, -30)


class FakeRemote:
    """The remote library, on a TV that reacts to POWER the way `mode` says."""

    on, mode, keys = True, "reports", 0

    def __init__(self, *_args, **_kwargs):
        self.is_on = None

    async def async_connect(self):
        if self.mode == "vanishes" and FakeRemote.keys:
            raise OSError("no route")
        self.is_on = FakeRemote.on

    def send_key_command(self, name):
        assert name == "POWER"
        FakeRemote.keys += 1
        if self.mode != "ignores":
            FakeRemote.on = not FakeRemote.on
        if self.mode == "reports":
            self.is_on = FakeRemote.on

    def disconnect(self):
        self.is_on = None


class AndroidTVPowerTests(Base):
    def power(self, on: bool, state: str, mode: str = "reports"):
        """(what the helper says, its exit text, number of POWER presses)"""
        lib = types.SimpleNamespace(AndroidTVRemote=FakeRemote, CannotConnect=OSError,
                                    ConnectionClosed=ConnectionError, InvalidAuth=PermissionError)
        FakeRemote.on, FakeRemote.mode, FakeRemote.keys = on, mode, 0
        (self.tmp / "cert.pem").write_text("x")
        out, sleep = io.StringIO(), asyncio.sleep
        with mock.patch.dict(sys.modules, {"androidtvremote2": lib}):
            sys.modules.pop("hostbroker.helpers.atv_remote", None)
            helper = importlib.import_module("hostbroker.helpers.atv_remote")
            argv = ["x", "--cert-dir", str(self.tmp), "power", "--host", "h", "--state", state, "--wait", "1"]
            with mock.patch.object(sys, "argv", argv), contextlib.redirect_stdout(out), \
                    mock.patch.object(helper.asyncio, "sleep", lambda _s: sleep(0)):
                try:
                    helper.main()
                    error = ""
                except SystemExit as exc:
                    error = str(exc)
        sys.modules.pop("hostbroker.helpers.atv_remote", None)
        return out.getvalue().strip(), error, FakeRemote.keys

    def test_presses_only_when_needed(self):
        self.assertEqual(self.power(True, "off"), ("in standby", "", 1))
        self.assertEqual(self.power(False, "on"), ("on", "", 1))
        self.assertEqual(self.power(False, "off"), ("already in standby", "", 0))
        self.assertEqual(self.power(True, "on"), ("already on", "", 0))

    def test_state_read_again_on_a_new_connection(self):
        self.assertEqual(self.power(True, "off", "drops"), ("in standby", "", 1))

    def test_never_claims_what_the_tv_did_not_say(self):
        out, error, keys = self.power(True, "off", "ignores")
        self.assertEqual((out, keys), ("", 1))
        self.assertIn("still says it is on", error)
        self.assertIn("status before trying again", error)
        out, error, keys = self.power(True, "off", "vanishes")
        self.assertEqual((out, keys), ("", 1))
        self.assertIn("not confirmed: cannot reach the TV", error)


if __name__ == "__main__":
    unittest.main()
