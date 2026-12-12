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
                             ("atv-python", "TV box on: True"), ("dlna-python", "ok")):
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
            dlna_python = "{self.fakes['dlna-python']}"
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

    def test_box_volume_mute_and_combined_status(self):
        b = self.broker()
        self.assertEqual(call(b, "tv_control", action="volume_up", device="box"), "ok (VOLUME_UP x2)")
        self.assertTrue(self.lines()[-1].endswith("key --host 10.0.0.21 --times 2 -- VOLUME_UP"))
        self.assertEqual(call(b, "tv_control", action="volume_down", device="box", value=25), "ok (VOLUME_DOWN x10)")
        self.assertTrue(self.lines()[-1].endswith("key --host 10.0.0.21 --times 10 -- VOLUME_DOWN"))
        self.assertEqual(call(b, "tv_control", action="mute", device="box"), "TV box on: True")
        self.assertTrue(self.lines()[-1].endswith("mute --host 10.0.0.21 --state mute"))
        call(b, "tv_control", action="unmute", device="box")
        self.assertTrue(self.lines()[-1].endswith("mute --host 10.0.0.21 --state unmute"))
        st = call(b, "tv_control", action="status", device="box")
        self.assertIn("Android TV: TV box on: True", st)
        self.assertIn("Cast: Playing", st)
        vol = call(b, "tv_control", action="volume", device="box", value=35)
        self.assertIn("Cast volume; for native Android TV apps", vol)
        self.assertEqual(self.lines()[-1], "catt -d 10.0.0.21 volume 35")

    def test_box_status_tolerates_atv_failure(self):
        fail_atv = self.tmp / "fail-atv"
        fail_atv.write_text("#!/bin/sh\necho 'cannot reach the TV' >&2\nexit 1\n")
        os.chmod(fail_atv, 0o700)
        b = build(self.config(f"""
            [plugins.tv]
            default = "box"
            catt = "{self.fakes['catt']}"
            atv_python = "{fail_atv}"
            [plugins.tv.devices]
            box = {{ name = "TV box", host = "10.0.0.21", remote = true }}
            """, plugins=("tv",)))
        st = call(b, "tv_control", action="status", device="box")
        self.assertIn("Android TV: unavailable (cannot reach the TV)", st)
        self.assertIn("Cast: Playing", st)

    def test_dlna_dynamic_media_roots_and_cast_file(self):
        from hostbroker.plugins import tv as tv_mod

        vids = self.tmp / "Videos"
        music = self.tmp / "Music"
        dl = self.tmp / "Downloads"
        mounts = self.tmp / "mounts"
        usb1 = mounts / "USB1"
        not_mounted = mounts / "EmptyDir"
        for d in (vids, music, dl, usb1, not_mounted):
            d.mkdir(parents=True)
        (vids / "clip.mp4").write_bytes(b"video-data")
        (vids / "notes.txt").write_text("secret")
        (vids / "photo.jpg").write_bytes(b"img")
        (vids / "empty.mp4").write_bytes(b"")
        (vids / ".hidden").mkdir()
        (vids / ".hidden" / "secret.mp4").write_bytes(b"hidden")
        (music / "song.flac").write_bytes(b"audio-data")
        (dl / "podcast.mp3").write_bytes(b"mp3-data")
        (usb1 / "movie.mkv").write_bytes(b"mkv-data")
        (not_mounted / "ignored.mp4").write_bytes(b"not-mounted")

        outside = self.tmp / "outside.mp4"
        outside.write_bytes(b"outside")
        (vids / "link-out.mp4").symlink_to(outside)
        (vids / "link-in.mp4").symlink_to(vids / "clip.mp4")
        outside_dir = self.tmp / "outside_dir"
        outside_dir.mkdir()
        (outside_dir / "escape.mp4").write_bytes(b"escape")
        (vids / "dir-link").symlink_to(outside_dir)

        user_dirs = self.conf / "user-dirs.dirs"
        user_dirs.write_text(f'XDG_VIDEOS_DIR="{vids}"\nXDG_MUSIC_DIR="{music}"\n')
        rygel_conf = self.conf / "rygel.conf"
        rygel_conf.write_text("[MediaExport]\nenabled=true\nuris=@VIDEOS@;@MUSIC@;\n")

        mounted_set = {str(usb1)}
        old_is_mount = tv_mod.IS_MOUNT
        tv_mod.IS_MOUNT = lambda p: str(p) in mounted_set
        try:
            b = build(self.config(f"""
                [plugins.tv]
                default = "box"
                catt = "{self.fakes['catt']}"
                atv_python = "{self.fakes['atv-python']}"
                dlna_python = "{self.fakes['dlna-python']}"
                media_from_rygel = true
                rygel_conf = "{rygel_conf}"
                media_dirs = ["{dl}"]
                media_mount_parents = ["{mounts}"]
                [plugins.tv.devices]
                box = {{ name = "TV box", host = "10.0.0.21", remote = true }}
                laptop = {{ name = "Laptop", dlna = "Laptop", local_files = true }}
                """, plugins=("tv",)))

            devs = call(b, "tv_devices")
            self.assertIn("- laptop: Laptop (DLNA: local files via tv_cast_file)", devs)
            self.assertIn("Videos", devs)
            self.assertIn("Music", devs)
            self.assertIn("Downloads", devs)
            self.assertIn("USB1", devs)
            self.assertNotIn("EmptyDir", devs)

            # tv_media lists allowed audio/video files only, skips hidden/symlinks/non-media/empty
            listed = call(b, "tv_media")
            for good in ("Videos/clip.mp4", "Music/song.flac", "Downloads/podcast.mp3", "USB1/movie.mkv"):
                self.assertIn(good, listed)
            for bad in ("notes.txt", "photo.jpg", "empty.mp4", "secret.mp4", "link-out.mp4",
                        "link-in.mp4", "escape.mp4", "ignored.mp4"):
                self.assertNotIn(bad, listed)

            # root and query filters
            usb_only = call(b, "tv_media", root="USB1")
            self.assertIn("USB1/movie.mkv", usb_only)
            self.assertNotIn("Videos/clip.mp4", usb_only)
            self.assertIn("Downloads/podcast.mp3", call(b, "tv_media", query="PODCAST"))
            self.assertIn("unknown media root", call(b, "tv_media", root="Nope"))

            # dynamic hotplug: new mounted drive shows up without rebuilding broker
            usb2 = mounts / "USB2"
            usb2.mkdir()
            (usb2 / "live.mp4").write_bytes(b"live")
            mounted_set.add(str(usb2))
            self.assertIn("USB2/live.mp4", call(b, "tv_media", root="USB2"))
            mounted_set.remove(str(usb2))
            self.assertIn("unknown media root", call(b, "tv_media", root="USB2"))

            # tv_cast_file happy path (relative & absolute) + follow-up DLNA tv_control
            self.assertEqual(call(b, "tv_cast_file", path="Videos/clip.mp4"), "ok")
            self.assertTrue(self.lines()[-1].endswith(f"push --device Laptop -- {vids / 'clip.mp4'}"))
            self.assertEqual(call(b, "tv_cast_file", path=str(usb1 / "movie.mkv")), "ok")
            self.assertTrue(self.lines()[-1].endswith(f"push --device Laptop -- {usb1 / 'movie.mkv'}"))

            # last["device"] is now laptop, so tv_control acts on DLNA without device=
            self.assertEqual(call(b, "tv_control", action="pause"), "ok")
            self.assertTrue(self.lines()[-1].endswith("pause --device Laptop"))
            self.assertEqual(call(b, "tv_control", action="volume", value=45), "ok")
            self.assertTrue(self.lines()[-1].endswith("volume --device Laptop -- 45"))
            self.assertEqual(call(b, "tv_control", action="volume_down", value=15), "ok")
            self.assertTrue(self.lines()[-1].endswith("volume-step --device Laptop -- -15"))
            self.assertEqual(call(b, "tv_control", action="mute"), "ok")
            self.assertTrue(self.lines()[-1].endswith("mute --device Laptop -- true"))
            self.assertEqual(call(b, "tv_control", action="unmute"), "ok")
            self.assertTrue(self.lines()[-1].endswith("mute --device Laptop -- false"))
            self.assertEqual(call(b, "tv_control", action="forward", value=20), "ok")
            self.assertTrue(self.lines()[-1].endswith("seek --device Laptop -- 20"))
            self.assertEqual(call(b, "tv_control", action="rewind"), "ok")
            self.assertTrue(self.lines()[-1].endswith("seek --device Laptop -- -30"))
            self.assertEqual(call(b, "tv_control", action="seek", value=90), "ok")
            self.assertTrue(self.lines()[-1].endswith("seek-abs --device Laptop -- 90"))
            self.assertEqual(call(b, "tv_control", action="status"), "ok")
            self.assertTrue(self.lines()[-1].endswith("status --device Laptop"))
            self.assertIn("not supported on DLNA", call(b, "tv_control", action="home"))
            self.assertIn("not supported on DLNA", call(b, "tv_control", action="original_audio"))
            self.assertIn("works only on Cast devices",
                          call(b, "tv_cast", url="https://youtu.be/abcdefghijk", device="laptop"))

            # Security refusals for tv_cast_file
            before = len(self.lines())
            self.assertIn("works only on: laptop", call(b, "tv_cast_file", path="Videos/clip.mp4", device="box"))
            self.assertIn("not allowed", call(b, "tv_cast_file", path="Videos/notes.txt"))
            self.assertIn("not allowed", call(b, "tv_cast_file", path="Videos/photo.jpg"))
            self.assertIn("empty", call(b, "tv_cast_file", path="Videos/empty.mp4"))
            self.assertIn("symlinks are not allowed", call(b, "tv_cast_file", path="Videos/link-out.mp4"))
            self.assertIn("symlinks are not allowed", call(b, "tv_cast_file", path="Videos/link-in.mp4"))
            self.assertIn("symlinks are not allowed", call(b, "tv_cast_file", path="Videos/dir-link/escape.mp4"))
            self.assertIn("path must be", call(b, "tv_cast_file", path="Videos/../outside.mp4"))
            self.assertIn("allowed media directory", call(b, "tv_cast_file", path=str(outside)))
            ws_file = self.untrusted / "injected.mp4"
            ws_file.write_bytes(b"bad")
            self.assertIn("allowed media directory", call(b, "tv_cast_file", path=str(ws_file)))
            self.assertEqual(len(self.lines()), before)
        finally:
            tv_mod.IS_MOUNT = old_is_mount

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
        with self.assertRaises(Exception):
            build(self.config('[plugins.tv.devices]\nliving = { host = "10.0.0.20", local_files = true }\n',
                              plugins=("tv",)))
        with self.assertRaises(Exception):
            build(self.config('[plugins.tv]\nmedia_dirs = ["/"]\n'
                              '[plugins.tv.devices]\nlaptop = { dlna = "Laptop", local_files = true }\n',
                              plugins=("tv",)))
        with self.assertRaises(Exception):
            build(self.config(f'[plugins.tv]\nmedia_dirs = ["{self.untrusted}"]\n'
                              '[plugins.tv.devices]\nlaptop = { dlna = "Laptop", local_files = true }\n',
                              plugins=("tv",)))
        with self.assertRaises(Exception):
            build(self.config(f'[plugins.tv]\nmedia_mount_parents = ["{self.untrusted}"]\n'
                              '[plugins.tv.devices]\nlaptop = { dlna = "Laptop", local_files = true }\n',
                              plugins=("tv",)))


class Helpers(unittest.TestCase):
    def test_dlna_remote_parser(self):
        from hostbroker.helpers import dlna_remote
        ap = dlna_remote.parser()
        a = ap.parse_args(["volume-step", "--device", "Laptop", "--", "-10"])
        self.assertEqual((a.cmd, a.device, a.delta), ("volume-step", "Laptop", -10))
        b = ap.parse_args(["mute", "--device", "Laptop", "--", "true"])
        self.assertEqual((b.cmd, b.state), ("mute", "true"))
        c = ap.parse_args(["push", "--device", "Laptop", "--", "/tmp/-weird.mp4"])
        self.assertEqual((c.cmd, c.file), ("push", "/tmp/-weird.mp4"))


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
