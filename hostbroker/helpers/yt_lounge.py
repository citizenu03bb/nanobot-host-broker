#!/usr/bin/env python3
"""Drive the YouTube app of a TV or set-top box that speaks DIAL but not Google Cast.

DIAL (http://BOX:PORT/apps/YouTube) opens the app and gives its screen id; the
commands then go through YouTube's "lounge" API, as from the phone app. The
player's own state confirms them.

Standalone, for the tv plugin: it runs with catt's Python, which has casttube
(and yt_dlp, for original-audio):

    PYTHON -I yt_lounge.py play --app URL [--start S] -- VIDEO_ID
    PYTHON -I yt_lounge.py play | pause | status | original-audio --app URL
    PYTHON -I yt_lounge.py seek --app URL -- SECONDS
    PYTHON -I yt_lounge.py skip --app URL -- +/-SECONDS
"""

from __future__ import annotations

import argparse
import http.client
import importlib
import importlib.util
import json
import re
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

VIDEO_ID_RE = re.compile(r"[A-Za-z0-9_-]{11}")
SCREEN_RE = re.compile(r"<screenId>\s*([A-Za-z0-9_-]{8,200})\s*</screenId>")
STATE_RE = re.compile(r"<state>\s*(\w+)\s*</state>")
NOW_RE = re.compile(r'\["nowPlaying",(\{[^{}]*\})')
STATES = {"0": "ended", "1": "playing", "2": "paused", "3": "loading"}

_open = urllib.request.build_opener(urllib.request.ProxyHandler({})).open


def dial(url: str, launch: bool = False) -> str:
    req = urllib.request.Request(url, data=b"" if launch else None,
                                 headers={"Content-Type": "text/plain; charset=utf-8"} if launch else {})
    with _open(req, timeout=15 if launch else 5) as resp:
        return resp.read(100_000).decode("utf-8", "replace")


def screen(url: str, launch: bool, wait: float = 30) -> str:
    """The app's screen id; with launch, open the app first if needed (its id takes ~10 s)."""
    text = dial(url)
    state = STATE_RE.search(text)
    if not state or state.group(1) != "running":
        if not launch:
            raise SystemExit("YouTube is not open")
        dial(url, launch=True)
        text = ""
    end = time.monotonic() + wait
    while not (m := SCREEN_RE.search(text)):
        if time.monotonic() >= end:
            raise SystemExit("YouTube opened but did not become ready")
        time.sleep(0.5)
        text = dial(url)
    return m.group(1)


def now_playing(reply: str) -> dict:
    """The last nowPlaying event with a video in a lounge reply."""
    for raw in reversed(NOW_RE.findall(reply)):
        try:
            event = json.loads(raw)
        except ValueError:
            continue
        if VIDEO_ID_RE.fullmatch(str(event.get("videoId", ""))):
            return event
    return {}


def clock(value) -> str:
    try:
        s = int(float(value))
    except (TypeError, ValueError, OverflowError):
        return "?"
    return f"{s // 3600}:{s // 60 % 60:02}:{s % 60:02}" if s >= 3600 else f"{s // 60}:{s % 60:02}"


def describe(event: dict) -> str:
    if not event:
        return "no video is open in YouTube"
    return (f"YouTube: {STATES.get(str(event.get('state')), 'busy')} https://youtu.be/{event['videoId']} "
            f"at {clock(event.get('currentTime'))} of {clock(event.get('duration'))}")


ERRORS = (urllib.error.URLError, OSError, http.client.HTTPException, KeyError, IndexError, AttributeError,
          TypeError, ValueError, OverflowError)


class Player:
    def __init__(self, screen_id: str):
        # by name: casttube/__init__.py hides this module behind the class of the same name
        lounge = importlib.import_module("casttube.YouTubeSession")
        self.api = lounge
        self.session = lounge.YouTubeSession(screen_id)

    def _bind(self) -> None:
        """A fresh session: one goes stale after ~30 s, and a new one is sent the current state."""
        self.session._bind() if self.session.in_session else self.session._start_session()

    def _post(self, data: dict | None = None, **params) -> str:
        s, api = self.session, self.api
        return s._do_post(api.BIND_URL, data=s._format_session_params(data) if data else None,
                          headers={api.LOUNGE_ID_HEADER: s._lounge_token}, session_request=True,
                          params={api.SID: s._sid, api.GSESSIONID: s._gsession_id, api.VER: 8, api.CVER: 1,
                                  api.RID: s._rid, **params}).text

    def send(self, command: str, **args) -> None:
        self._bind()
        self._post({"__sc": command, "count": 1, **{f"_{k}": v for k, v in args.items()}})

    def now(self) -> dict:
        """The video open in the player. Its state follows the session by a second or so, so an
        empty answer is asked again before it counts as "no video"."""
        api = self.api
        self._bind()
        for i in range(6):
            if i:
                time.sleep(0.5)
            event = now_playing(self._post(**{"RID": "rpc", api.TYPE: "xmlhttp", api.AID: 0, api.CI: 1, "t": 1,
                                              **api.BIND_DATA}))
            if event:
                return event
        return {}

    def wait(self, test, seconds: float) -> tuple[bool, dict]:
        end = time.monotonic() + seconds
        event: dict = {}
        while True:
            time.sleep(1)
            try:    # the command is already sent: a failed look at the state must not read as a refusal
                event = self.now()
                if test(event):
                    return True, event
            except ERRORS:
                pass
            if time.monotonic() >= end:
                return False, event


def original_audio(player: Player) -> int:
    """Undo YouTube's auto-dubbing, with the track lookup of yt_audio.py (next to this file)."""
    spec = importlib.util.spec_from_file_location("yt_audio", Path(__file__).resolve().parent / "yt_audio.py")
    yt_audio = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(yt_audio)
    video = player.now().get("videoId")
    if not video:
        print("no YouTube video is playing")
        return 1
    found = yt_audio.tracks(video)
    if len(found) < 2:
        print("this video has a single audio track")
        return 0
    track = yt_audio.original(found)
    if not track:
        print("no original track found among: " + ", ".join(sorted(found)))
        return 1
    player.send("setAudioTrack", audioTrackId=track["id"], videoId=video)
    print(f"audio: {track.get('displayName', track['id'])}")
    return 0


def parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name in ("play", "pause", "status", "original-audio", "seek", "skip"):
        p = sub.add_parser(name)
        p.add_argument("--app", required=True)
        if name == "play":
            p.add_argument("--start", type=int, default=0)
            p.add_argument("video_id", nargs="?", default="")
        elif name in ("seek", "skip"):
            p.add_argument("seconds", type=int)
    return ap


def act(args) -> int:
    if args.cmd == "play" and args.video_id:
        if not VIDEO_ID_RE.fullmatch(args.video_id):
            print(f"not a YouTube video id: {args.video_id!r}")
            return 1
        player = Player(screen(args.app, launch=True))
        player.session.play_video(args.video_id, start_time=str(max(0, args.start)))
        ok, event = player.wait(lambda e: e.get("videoId") == args.video_id and str(e.get("state")) == "1", 15)
        print(describe(event) if ok else "the video was sent to YouTube, which does not say it is playing yet "
                                         "(an ad, or a question on the TV)")
        return 0

    player = Player(screen(args.app, launch=False, wait=8))
    if args.cmd == "original-audio":
        return original_audio(player)
    event = player.now()
    if args.cmd == "status":
        print(describe(event))
        return 0
    if not event:
        print("no video is open in YouTube")
        return 1
    if args.cmd in ("play", "pause"):
        want = "1" if args.cmd == "play" else "2"
        player.send(args.cmd)
        ok, event = player.wait(lambda e: str(e.get("state")) == want, 5)
    else:
        target = args.seconds if args.cmd == "seek" else float(event.get("currentTime") or 0) + args.seconds
        target = max(0, int(target))
        player.send("seekTo", newTime=target)
        ok, event = player.wait(lambda e: abs(float(e.get("currentTime") or -99) - target) <= 10, 5)
    print(describe(event) if ok else f"{args.cmd} sent, not confirmed. {describe(event) if event else 'The state is unknown'}")
    return 0


def main() -> int:
    args = parser().parse_args()
    try:
        return act(args)
    except ERRORS as exc:
        # requests' errors are OSErrors; the others are a lounge reply casttube could not read.
        # Only the type: the message can hold a session token.
        print(f"YouTube did not accept the command ({type(exc).__name__})")
        return 1


if __name__ == "__main__":
    sys.exit(main())
