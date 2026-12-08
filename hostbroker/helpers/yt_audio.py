#!/usr/bin/env python3
"""Switch the YouTube app on a cast device to a video's original audio track.

YouTube auto-dubs videos into the app's language: a TV whose YouTube app runs
in English plays a French video with an English AI-dubbed track. Casting
can't pick a track, but the remote-control session catt uses (YouTube's
"lounge" API) takes a setAudioTrack command, as the phone app does. The
track ids come from the video's player data (e.g. fr-FR.4 for the original,
en-US.10 for an auto-dub).

Standalone, for the tv plugin: it runs with catt's Python, which has
pychromecast, casttube and yt_dlp:
    ~/.local/share/uv/tools/catt/bin/python -I yt_audio.py --host IP [VIDEO_ID]

Without VIDEO_ID, the video playing on the device. Prints what it did.
"""

from __future__ import annotations

import argparse
import contextlib
import io
import json
import os
import re
import sys
import tempfile
import time
from pathlib import Path

TRACK_RE = re.compile(r'"audioTrack":(\{[^{}]*\})')
VIDEO_ID_RE = re.compile(r"^[A-Za-z0-9_-]{11}$")


def tracks(video_id: str) -> dict[str, dict]:
    """YouTube's audio tracks for a video, by id (e.g. fr-FR.4), from its player data."""
    from yt_dlp import YoutubeDL
    found: dict[str, dict] = {}
    with tempfile.TemporaryDirectory(prefix="yt-audio-") as tmp:
        cwd = os.getcwd()
        os.chdir(tmp)   # write_pages dumps into the current directory
        try:
            with contextlib.redirect_stdout(io.StringIO()), YoutubeDL(
                    {"skip_download": True, "write_pages": True, "quiet": True, "no_warnings": True}) as ydl:
                ydl.extract_info(f"https://www.youtube.com/watch?v={video_id}", download=False, process=False)
            for dump in Path(tmp).glob("*.dump"):
                for m in TRACK_RE.finditer(dump.read_text(errors="replace")):
                    try:
                        t = json.loads(m.group(1))
                    except ValueError:
                        continue
                    if t.get("id"):
                        found.setdefault(t["id"], t)
        finally:
            os.chdir(cwd)
    return found


def original(found: dict[str, dict]) -> dict | None:
    named = [t for t in found.values() if "original" in t.get("displayName", "").lower()]
    if named:
        return named[0]
    plain = [t for t in found.values() if not t.get("isAutoDubbed")]
    return plain[0] if len(plain) == 1 else None


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--host", required=True)
    ap.add_argument("video_id", nargs="?", default="")
    args = ap.parse_args()

    from catt.discovery import get_cast_with_ip
    from pychromecast.controllers.youtube import YouTubeController
    from casttube.YouTubeSession import BIND_URL, CVER, GSESSIONID, LOUNGE_ID_HEADER, RID, SID, VER

    cast = get_cast_with_ip(args.host)
    if cast is None:
        print(f"no cast device at {args.host}")
        return 1
    cast.wait(timeout=10)
    try:
        video_id = args.video_id
        if not video_id:
            # right after a cast, the YouTube app may still be starting (e.g. when
            # another app was in front): wait for its media status
            mc = cast.media_controller
            for _ in range(15):
                mc.update_status()
                time.sleep(1)
                if mc.status.content_type == "x-youtube/video" and mc.status.content_id:
                    break
            else:
                print("no YouTube video is playing")
                return 1
            video_id = mc.status.content_id
        if not VIDEO_ID_RE.fullmatch(video_id):
            print(f"not a YouTube video id: {video_id!r}")
            return 1
        found = tracks(video_id)
        if len(found) < 2:
            print("this video has a single audio track")
            return 0
        orig = original(found)
        if not orig:
            print("no original track found among: " + ", ".join(sorted(found)))
            return 1

        yt = YouTubeController()
        cast.register_handler(yt)
        yt.update_screen_id()
        for _ in range(20):
            if yt._screen_id:
                break
            time.sleep(0.5)
        yt.start_session_if_none()
        s = yt._session
        if s.in_session:
            s._bind()
        else:
            s._start_session()
        data = s._format_session_params({"__sc": "setAudioTrack", "_audioTrackId": orig["id"],
                                         "_videoId": video_id, "count": 1})
        s._do_post(BIND_URL, data=data, headers={LOUNGE_ID_HEADER: s._lounge_token}, session_request=True,
                   params={SID: s._sid, GSESSIONID: s._gsession_id, RID: s._rid, VER: 8, CVER: 1})
        print(f"audio: {orig.get('displayName', orig['id'])}")
        return 0
    finally:
        cast.disconnect()


if __name__ == "__main__":
    sys.exit(main())
