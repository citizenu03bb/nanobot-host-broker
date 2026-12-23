"""Hermetic tests of TV discovery: a friend's home nobody configured, simulated."""

from __future__ import annotations

import http.server
import json
import os
import sys
import threading
import unittest
import urllib.parse
from unittest import mock

from test_hostbroker import Base, call  # noqa: F401 (puts the repo on sys.path)

from hostbroker.loader import build  # noqa: E402
from hostbroker.media import DRIVERS, discover, freebox, network  # noqa: E402
from hostbroker.media.discover import Seen  # noqa: E402
from hostbroker.media.network import Network  # noqa: E402

HOME = Network("aa:aa:aa:aa:aa:aa", "Box-1234-5G", "wlan0", ("192.168.1.33",))
FRIEND = Network("bb:bb:bb:bb:bb:bb", "Friend wifi", "wlan0", ("192.168.1.40",))
POP = [Seen("mdns", "_androidtvremote2._tcp", "192.168.1.20", "Freebox Player POP", info={"bt": "P1"}),
       Seen("mdns", "_googlecast._tcp", "192.168.1.20", "x", port=8009, info={"fn": "Freebox Player POP", "id": "C1"}),
       Seen("dns", "hd1.freebox.fr", "192.168.1.20")]
CAST = [Seen("mdns", "_googlecast._tcp", "192.168.1.21", "y", port=8009, info={"fn": "Chambre d'amis", "id": "C2"})]


class Player:
    """An older Freebox player: /pub/remote_control, with a code."""

    def __init__(self):
        self.keys: list[str] = []
        player = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                url = urllib.parse.urlparse(self.path)
                q = dict(urllib.parse.parse_qsl(url.query))
                good = url.path == "/pub/remote_control" and q.get("code") == "12345678"
                if good:
                    player.keys.append(q["key"])
                self.send_response(200 if good else 403)
                self.send_header("Content-Length", "0")
                self.end_headers()

            def log_message(self, *_args):
                pass

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, args=(0.02,), daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()


class DiscoveryTests(Base):
    def setUp(self):
        super().setUp()
        self.net, self.air, self.up, self.scans = FRIEND, [], set(), 0
        self.log = self.tmp / "argv.log"
        for name in ("catt", "atv"):
            self.script(name, f"#!/bin/sh\nprintf '%s\\n' \"{name} $*\" >> '{self.log}'\necho ok\n")

        def listen(_services, _names, _net):
            self.scans += 1
            return list(self.air)

        def answers(host, _port, timeout=1.0):
            return host in (self.up or {s.host for s in self.air})

        for patch in (mock.patch.object(network, "current", lambda fresh=False: self.net),
                      mock.patch.object(discover, "listen", listen),
                      mock.patch("hostbroker.media.androidtv.answers", answers),
                      mock.patch("hostbroker.media.cast.answers", answers),
                      mock.patch("hostbroker.media.freebox.answers", answers)):
            patch.start()
            self.addCleanup(patch.stop)

    def script(self, name: str, text: str):
        (self.tmp / name).write_text(text)
        os.chmod(self.tmp / name, 0o700)

    def broker(self, discover_on: bool = True):
        return build(self.config(f"""
            [plugins.tv]
            default = "salon"
            default_order = ["salon"]
            discover = {str(discover_on).lower()}
            original_audio = false
            catt = "{self.tmp / 'catt'}"
            atv_python = "{self.tmp / 'atv'}"
            [plugins.tv.devices]
            salon = {{ name = "Salon", host = "192.168.1.21", network = "Box-1234" }}
            """, plugins=("tv",)))

    def lines(self) -> list[str]:
        return self.log.read_text().splitlines() if self.log.exists() else []

    def test_a_home_never_seen(self):
        self.air = POP
        b = self.broker()
        out = call(b, "tv_discover")
        self.assertIn("on Friend wifi:\n- freebox-player-pop: Freebox Player POP (Android TV", out)
        self.assertNotIn("controllable:", out)
        self.assertIn("ok", call(b, "tv_control", action="pause"))      # the only one here: no name needed
        self.assertIn("key --host 192.168.1.20 -- MEDIA_PAUSE", self.lines()[-1])
        call(b, "tv_cast", url="https://youtu.be/abcdefghijk")
        self.assertIn("catt -d 192.168.1.20 cast", self.lines()[-1])

    def test_finds_by_itself_and_remembers_per_network(self):
        self.air = POP
        call(self.broker(), "tv_control", action="pause")
        self.assertEqual(self.scans, 1)
        b = self.broker()       # the broker restarted
        call(b, "tv_control", action="pause")
        self.assertEqual(self.scans, 1)
        self.net, self.air = HOME, CAST
        self.assertNotIn("freebox-player-pop", call(b, "tv_devices"))
        self.assertIn("unknown device", call(b, "tv_control", action="pause", device="freebox-player-pop"))
        self.net, self.air = FRIEND, POP
        self.assertIn("freebox-player-pop", call(b, "tv_devices"))

    def test_same_address_in_another_home(self):
        self.air = CAST         # at the address of the owner's own TV
        b = self.broker()
        self.assertIn("on another network (Box-1234): nothing was sent", call(b, "tv_control", action="pause", device="salon"))
        self.assertEqual(self.lines(), [])
        self.assertIn("- chambre-d-amis: Chambre d'amis", call(b, "tv_discover"))
        self.net = HOME
        self.assertNotIn("chambre", call(b, "tv_discover"))
        call(b, "tv_control", action="pause")
        self.assertIn("catt -d 192.168.1.21 pause", self.lines()[-1])

    def test_several_tvs_ask_which(self):
        self.air = POP + CAST
        b = self.broker()
        self.assertIn("ask which one", call(b, "tv_control", action="pause"))
        self.assertEqual(self.lines(), [])
        call(b, "tv_control", action="pause", device="chambre-d-amis")
        call(b, "tv_cast", url="https://youtu.be/abcdefghijk", device="chambre-d-amis")
        call(b, "tv_control", action="stop")        # the one last played on
        self.assertIn("catt -d 192.168.1.21 stop", self.lines()[-1])

    def test_follows_a_device_not_its_address(self):
        self.air = POP
        b = self.broker()
        call(b, "tv_discover")
        moved = [Seen(s.how, s.service, "192.168.1.77", s.name, port=s.port, info=s.info) for s in POP]
        other = [Seen("mdns", "_googlecast._tcp", "192.168.1.20", "z", port=8009, info={"fn": "Cuisine", "id": "C9"})]
        self.air = moved + other
        out = call(b, "tv_discover")
        self.assertIn("- cuisine:", out)
        call(b, "tv_control", action="pause", device="freebox-player-pop")
        self.assertIn("--host 192.168.1.77", self.lines()[-1])
        self.air = [moved[1]]       # its remote service unheard this time
        call(b, "tv_discover")
        call(b, "tv_control", action="pause", device="freebox-player-pop")
        self.assertIn("atv ", self.lines()[-1])

    def test_nothing_here(self):
        b = self.broker()
        self.assertIn("guest one", call(b, "tv_discover"))
        self.air = [Seen("upnp", "urn:schemas-upnp-org:device:MediaRenderer:1", "192.168.1.50", "Ampli <b>x</b>")]
        self.assertIn("not controllable: Ampli b x b", call(b, "tv_discover"))
        tools = {t for t in self.broker(discover_on=False).tool_meta}
        self.assertFalse({"tv_discover", "tv_pair", "tv_app"} & tools)

    def test_freebox_code(self):
        player = Player()
        self.addCleanup(player.close)
        self.air = [Seen("dns", "hd1.freebox.fr", "127.0.0.1")]
        with mock.patch.object(freebox.Freebox, "key_s", 0), \
                mock.patch.object(freebox, "_open", lambda url, timeout: discover._open(
                    url.replace(":80/", f":{player.port}/"), timeout=timeout)):
            b = self.broker()
            self.assertIn("needs its code first", call(b, "tv_discover"))
            self.assertIn("call tv_pair", call(b, "tv_control", action="pause"))
            self.assertIn("8 digits", call(b, "tv_pair", device="freebox-player", code="12"))
            wrong = call(b, "tv_pair", device="freebox-player", code="87654321")
            self.assertIn("refused the code", wrong)
            self.assertNotIn("87654321", wrong)
            self.assertIn("accepted", call(b, "tv_pair", device="freebox-player", code="1234 5678"))
            b = self.broker()       # remembered
            self.assertIn("not confirmed; this key switches", call(b, "tv_control", action="pause"))
            call(b, "tv_control", action="channel", value=12)
            call(b, "tv_control", action="volume_up")
            self.assertIn("not supported", call(b, "tv_control", action="ok"))
        self.assertEqual(player.keys, ["info", "play", "1", "2", "vol_inc", "vol_inc"])
        self.assertEqual((self.tmp / "state" / "tv-found.json").stat().st_mode & 0o777
                         if (self.tmp / "state" / "tv-found.json").exists() else 0o600, 0o600)

    def test_android_tv_pairing(self):
        self.air = POP
        self.script("atv", f"#!{sys.executable}\nimport sys\n"
                    "if 'pair-code' not in sys.argv:\n    sys.exit('not paired: the owner must run atv_remote.py pair')\n"
                    "print('ready', flush=True)\n"
                    "for line in sys.stdin:\n"
                    "    print('paired' if line.strip() == 'A1B2C3' else 'wrong code', flush=True)\n"
                    "    if line.strip() == 'A1B2C3': break\n")
        b = self.broker()
        call(b, "tv_discover")
        self.assertIn("call tv_pair", call(b, "tv_control", action="pause"))
        self.assertIn("no longer waits", call(b, "tv_pair", device="freebox-player-pop", code="A1B2C3"))
        self.assertIn("now shows a 6-character code", call(b, "tv_pair", device="freebox-player-pop"))
        self.assertIn("wrong", call(b, "tv_pair", device="freebox-player-pop", code="000000"))
        self.assertIn("6 characters", call(b, "tv_pair", device="freebox-player-pop", code="hello!"))
        self.assertIn("is paired", call(b, "tv_pair", device="freebox-player-pop", code="a1b2 c3"))
        self.assertEqual(DRIVERS["androidtv"].pairing, {})


class ListeningTests(Base):
    def test_avahi_output(self):
        text = (r'=;wlan0;IPv4;Salon\032\195\169t\195\169\059\046x;_googlecast._tcp;local;a.local;192.168.1.5;8009;"fn=Salon \"a\"" "id=1=2" "md=Cast"'
                "\n+;wlan0;IPv4;ignored;_googlecast._tcp;local\n"
                '=;docker0;IPv4;n;_googlecast._tcp;local;b.local;172.17.0.2;8009;"id=3"\n=;wlan0;IPv4;short\n')
        (seen,) = discover.parse_avahi(text, "wlan0")
        self.assertEqual((seen.name, seen.host, seen.port, seen.model), ("Salon été;.x", "192.168.1.5", 8009, "Cast"))
        self.assertEqual((seen.info["fn"], seen.info["id"]), ('Salon "a"', "1=2"))

    def test_only_local_plain_devices(self):
        for host in ("8.8.8.8", "127.0.0.1", "169.254.1.1", "x", "::1"):
            self.assertFalse(discover.local(host), host)
        self.assertEqual(discover.clean('TV"; rm\n-rf $(x) <i>'), "TV rm -rf (x) i")
        self.assertIsNone(discover.describe("192.168.1.5", "http://192.168.1.6/x.xml"))
        self.assertIsNone(discover.describe("192.168.1.5", "file:///etc/passwd"))

    def test_network(self):
        bin_dir = self.tmp / "bin"
        bin_dir.mkdir(exist_ok=True)
        replies = {"route": [{"dst": "default", "gateway": "192.168.1.1", "dev": "wlan0", "metric": 600}],
                   "neigh": [{"dst": "192.168.1.1", "lladdr": "AA:BB:CC:DD:EE:FF"}],
                   "addr": [{"addr_info": [{"local": "192.168.1.33"}]}]}
        (bin_dir / "ip").write_text(f"#!{sys.executable}\nimport json, sys\nprint(json.dumps({replies!r}[sys.argv[3]]))\n")
        (bin_dir / "nmcli").write_text("#!/bin/sh\necho 'lo:lo'\necho 'wlan0:Box: 1234-5G'\n")
        for f in bin_dir.iterdir():
            f.chmod(0o700)
        with mock.patch.dict(os.environ, {"PATH": f"{bin_dir}:{os.environ['PATH']}"}):
            net = network.current(fresh=True)
        network._cache = (0.0, Network())
        self.assertEqual(net, Network("aa:bb:cc:dd:ee:ff", "Box: 1234-5G", "wlan0", ("192.168.1.33",)))
        self.assertTrue(net.matches("AA:BB:CC:DD:EE:FF") and net.matches("box: 1234"))
        self.assertFalse(net.matches("") or net.matches("1234"))
        self.assertEqual(json.loads(json.dumps(net.addresses)), ["192.168.1.33"])


if __name__ == "__main__":
    unittest.main()
