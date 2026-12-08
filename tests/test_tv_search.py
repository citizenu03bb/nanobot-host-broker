"""Hermetic tests of the tv and deepseek_search plugins: fake catt and helper
interpreters record their arguments, a local HTTP server stands in for DeepSeek."""

from __future__ import annotations

import http.server
import json
import os
import threading
import unittest
from pathlib import Path

from test_hostbroker import ROOT, Base, call  # noqa: F401 (puts the repo on sys.path)

from hostbroker.helpers import yt_audio  # noqa: E402
from hostbroker.loader import build  # noqa: E402

DISNEY_PAGES = r"/(?:[a-z]{2}-[a-z]{2}/?)?(?:(?:browse/entity-[0-9a-f-]{36}|(?:movies|series)/[a-z0-9-]+/[A-Za-z0-9]+)/?)?"
ENTITY = "https://www.disneyplus.com/fr-fr/browse/entity-a3ae7371-39a5-4c0b-a1f2-29a70b372848"


class TV(Base):
    def setUp(self):
        super().setUp()
        self.log = self.tmp / "argv.log"
        self.fakes = {}
        for name, output in (("catt", "Playing \"x\" on \"TV\"..."), ("catt-python", "audio: French (FR) original"),
                             ("atv-python", "TV box on: True")):
            path = self.tmp / name
            path.write_text("#!/bin/sh\n"
                            f"printf '%s\\n' \"{name} $*\" >> '{self.log}'\n"
                            f"echo '{output}'\n")
            os.chmod(path, 0o700)
            self.fakes[name] = path

    def broker(self, extra: str = "", original_audio: bool = True):
        body = f"""
            [plugins.tv]
            default = "living"
            catt = "{self.fakes['catt']}"
            catt_python = "{self.fakes['catt-python']}"
            atv_python = "{self.fakes['atv-python']}"
            original_audio = {str(original_audio).lower()}
            [plugins.tv.devices]
            living = {{ name = "Living Room TV", host = "10.0.0.20" }}
            box = {{ name = "TV box", host = "10.0.0.21", remote = true }}
            [plugins.tv.apps.disneyplus]
            label = "Disney+"
            hosts = ["www.disneyplus.com"]
            pages = '{DISNEY_PAGES}'
            autoplay = {{ key = "DPAD_CENTER", delay = 12, times = 2 }}
            """ + extra
        return build(self.config(body, plugins=("tv",)))

    def lines(self) -> list[str]:
        return self.log.read_text().splitlines() if self.log.exists() else []

    def test_cast_youtube_only_with_start_and_original_audio(self):
        b = self.broker()
        self.assertIn("only https links on", call(b, "tv_cast", url="https://example.com/v.mp4"))
        self.assertIn("only https links on", call(b, "tv_cast", url="http://www.youtube.com/watch?v=abc"))
        self.assertEqual(self.lines(), [])
        out = call(b, "tv_cast", url="https://www.youtube.com/watch?v=abcdefghijk&list=PL1&t=1m30s")
        self.assertIn("casting to Living Room TV", out)
        self.assertIn("audio: French (FR) original", out)
        cast, audio = self.lines()
        self.assertEqual(cast, "catt -d 10.0.0.20 cast --no-playlist --seek-to 90 "
                               "https://www.youtube.com/watch?v=abcdefghijk&list=PL1&t=1m30s")
        self.assertTrue(audio.startswith("catt-python -I "))
        self.assertTrue(audio.endswith("helpers/yt_audio.py --host 10.0.0.20"))
        self.assertIn("unknown device", call(b, "tv_cast", url="https://youtu.be/abcdefghijk", device="attic"))

    def test_original_audio_can_be_off(self):
        b = self.broker(original_audio=False)
        call(b, "tv_cast", url="https://youtu.be/abcdefghijk", device="box")
        self.assertEqual(len(self.lines()), 1)

    def test_open_title_page_with_autoplay(self):
        b = self.broker()
        out = call(b, "tv_open", url=ENTITY + "?irclickid=tracking#x")
        self.assertIn("OK pressed to start it", out)
        argv = self.lines()[-1].split()
        self.assertEqual(argv[0], "atv-python")
        self.assertTrue(argv[2].endswith("helpers/atv_remote.py"))
        self.assertEqual(argv[3:5], ["--cert-dir", str(self.conf / "atv")])
        i = argv.index("link")
        self.assertEqual(argv[i:], ["link", "--host", "10.0.0.21", "--press", "DPAD_CENTER", "--delay", "12.0",
                                    "--times", "2", "--", ENTITY])

    def test_open_home_page_without_autoplay(self):
        b = self.broker()
        self.assertIn("page sent to Disney+", call(b, "tv_open", url="https://www.disneyplus.com/fr-fr"))
        self.assertNotIn("--press", self.lines()[-1])

    def test_open_refusals(self):
        b = self.broker()
        self.assertIn("not a Disney+ title page",
                      call(b, "tv_open", url="https://www.disneyplus.com/fr-fr/search?q=Le%20Roi%20Lion"))
        self.assertIn("allowed services: Disney+", call(b, "tv_open", url="https://www.netflix.com/title/1"))
        self.assertIn("allowed services", call(b, "tv_open", url="http://www.disneyplus.com/"))
        self.assertIn("not allowed", call(b, "tv_open", url="https://www.disneyplus.com/a'b"))
        self.assertIn("works only on: box", call(b, "tv_open", url=ENTITY, device="living"))
        self.assertEqual(self.lines(), [])

    def test_control_follows_the_last_tv(self):
        b = self.broker()
        call(b, "tv_open", url=ENTITY)
        self.assertEqual(call(b, "tv_control", action="pause"), "ok")
        self.assertTrue(self.lines()[-1].endswith("key --host 10.0.0.21 -- MEDIA_PAUSE"))
        call(b, "tv_cast", url="https://youtu.be/abcdefghijk")
        call(b, "tv_control", action="volume", value=40)
        self.assertEqual(self.lines()[-1], "catt -d 10.0.0.20 volume 40")
        self.assertIn("audio:", call(b, "tv_control", action="original_audio"))
        self.assertIn("action must be one of", call(b, "tv_control", action="reboot"))
        self.assertIn("between 0 and 100", call(b, "tv_control", action="volume", value=300))

    def test_devices_and_config_errors(self):
        b = self.broker()
        out = call(b, "tv_devices")
        self.assertIn("- living: Living Room TV (default)", out)
        self.assertIn("- box: TV box (Android TV: also tv_open)", out)
        self.assertIn("tv_open: Disney+ (www.disneyplus.com)", out)
        with self.assertRaises(Exception):
            build(self.config('[plugins.tv]\ndefault = "attic"\n[plugins.tv.devices]\nliving = { host = "10.0.0.20" }\n',
                              plugins=("tv",)))
        with self.assertRaises(Exception):
            build(self.config('[plugins.tv.devices]\nbox = { host = "10.0.0.21", remote = true }\n'
                              '[plugins.tv.apps.x]\nhosts = ["x.com"]\nautoplay = { key = "OK; rm -rf" }\n',
                              plugins=("tv",)))


class YtAudio(unittest.TestCase):
    def test_original_track(self):
        page = ('"audioTrack":{"displayName":"English (US)","id":"en-US.10","audioIsDefault":true,"isAutoDubbed":true}'
                ' "audioTrack":{"displayName":"French (FR) original","id":"fr-FR.4","audioIsDefault":false}')
        found = {}
        for m in yt_audio.TRACK_RE.finditer(page):
            t = json.loads(m.group(1))
            found[t["id"]] = t
        self.assertEqual(yt_audio.original(found)["id"], "fr-FR.4")
        del found["fr-FR.4"]["displayName"]
        self.assertEqual(yt_audio.original(found)["id"], "fr-FR.4")   # the one not auto-dubbed
        self.assertTrue(yt_audio.VIDEO_ID_RE.fullmatch("CRQVSk64jiU"))
        self.assertFalse(yt_audio.VIDEO_ID_RE.fullmatch("../etc/passwd"))


class DeepSeekSearch(Base):
    def setUp(self):
        super().setUp()
        self.requests: list[dict] = []
        tests = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                tests.requests.append({"auth": self.headers["Authorization"], **body})
                data = {"results": [{"title": "A page", "url": "https://example.com/a", "summary": "About a."}]}
                raw = json.dumps(data).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def log_message(self, *args):
                pass

        self.server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self._key = os.environ.pop("TEST_DEEPSEEK_KEY", None)

    def tearDown(self):
        self.server.shutdown()
        os.environ.pop("TEST_DEEPSEEK_KEY", None)
        super().tearDown()

    def broker(self, cap: int = 2):
        port = self.server.server_address[1]
        return build(self.config(f'[plugins.deepseek_search]\ndaily_cap = {cap}\nkey_var = "TEST_DEEPSEEK_KEY"\n'
                                 f'url = "http://127.0.0.1:{port}/v1/tools/search"\n',
                                 plugins=("deepseek_search",)))

    def test_no_key(self):
        self.assertIn("not set up", call(self.broker(), "web_search_deepseek", query="x"))
        self.assertEqual(self.requests, [])

    def test_search_and_daily_cap(self):
        os.environ["TEST_DEEPSEEK_KEY"] = "k-test"
        b = self.broker(cap=2)
        out = call(b, "web_search_deepseek", query="lion king disneyplus.com", count=50)
        self.assertIn("paid search 1/2 today", out)
        self.assertIn("https://example.com/a", out)
        self.assertEqual(self.requests[0], {"auth": "Bearer k-test", "query": "lion king disneyplus.com",
                                            "count": 10, "need_content": False})
        self.assertIn("2/2", call(b, "web_search_deepseek", query="again"))
        self.assertIn("daily cap reached", call(b, "web_search_deepseek", query="third"))
        self.assertEqual(len(self.requests), 2)
        self.assertIn("too long", call(b, "web_search_deepseek", query="x" * 129))
        self.assertEqual(json.loads((self.state / "deepseek-search.json").read_text())["count"], 2)


if __name__ == "__main__":
    unittest.main()
