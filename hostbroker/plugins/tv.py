"""tv: YouTube on the owner's Chromecasts, streaming apps on Android TV, and local media on DLNA.

nanobot's sandbox has no network and sees only its workspace, so this runs on
the host. The request may come from injected text (an email, a web page), so:
- only the devices named in the config, by fixed address (falling back to
  their cast name if the address changed) or DLNA renderer query;
- tv_cast takes https links on the allowed video hosts only (YouTube by
  default): no local files, no arbitrary websites;
- tv_open takes title pages of the apps listed in the config only;
- tv_cast_file / tv_media (when configured) are confined to devices with
  local_files = true, audio/video extensions only, regular owner-owned files
  strictly inside dynamically resolved owner media directories (no symlinks,
  never inside untrusted_paths);
- no approval code: the worst case is an unwanted video or track playing,
  which the owner sees and stops.

Casting goes through `catt`. After a cast, helpers/yt_audio.py switches
YouTube to the video's original audio track (YouTube auto-dubs into the TV
app's language).

DRM services (Disney+) can't be cast: catt pulls the raw stream with yt-dlp,
which refuses DRM sites. tv_open asks an Android TV box to open the title in
its own, signed-in app through the Android TV remote protocol
(helpers/atv_remote.py, paired once by the owner), then presses OK to start
it. That protocol presses remote keys and opens app links only.

Local media playback on a DLNA renderer goes through helpers/dlna_remote.py
(dleyna-renderer over the user session D-Bus).

    [plugins.tv]
    default = "box"
    catt_python = "~/.local/share/uv/tools/catt/bin/python"   # for the original audio track
    atv_python = "~/.local/share/hostbroker-atv/bin/python"   # venv with androidtvremote2
    media_from_rygel = true                                   # read [MediaExport] uris from rygel.conf
    media_dirs = ["~/Downloads"]
    media_mount_parents = ["/run/media/{user}", "/media/{user}"]
    [plugins.tv.devices]
    living = { name = "Living Room TV", host = "192.168.1.20" }
    box = { name = "TV box", host = "192.168.1.21", remote = true }
    laptop = { name = "Laptop", dlna = "Laptop", local_files = true }
    [plugins.tv.apps]
    disneyplus = { label = "Disney+", hosts = ["www.disneyplus.com"], pages = '...',
                   autoplay = { key = "DPAD_CENTER", delay = 12, times = 2 } }
"""

from __future__ import annotations

import configparser
import errno
import os
import pwd
import re
import shutil
import socket
import stat
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse

from hostbroker import core
from hostbroker.core import cap, fill, run, xdg_dir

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

MEDIA_EXTENSIONS = {
    ".mp4", ".mkv", ".webm", ".mov", ".avi", ".m4v", ".ts",
    ".mp3", ".flac", ".ogg", ".opus", ".wav", ".m4a", ".aac",
}
SKIP_DIR_NAMES = {"System Volume Information", "$RECYCLE.BIN", "lost+found"}
XDG_DIR_RE = re.compile(r'^XDG_(MUSIC|VIDEOS|PICTURES|PUBLICSHARE|DOWNLOAD)_DIR=(.+)$')
MAX_MEDIA_DEPTH = 6
MAX_MEDIA_SCAN = 15_000
IS_MOUNT = os.path.ismount

META = {
    "name": "tv",
    "summary": "Cast YouTube to Chromecasts, open streaming apps on Android TV, and play local media via DLNA.",
    "extra": None,
    "options": {
        "default": {"type": "str", "required": False},
        "catt": {"type": "str", "required": False, "default": "catt"},
        "catt_python": {"type": "str", "required": False},
        "atv_python": {"type": "str", "required": False},
        "media_from_rygel": {"type": "bool", "required": False, "default": False},
        "media_dirs": {"type": "list[read_dir]", "required": False},
        "media_mount_parents": {"type": "list[str]", "required": False},
        "devices": {"type": "table", "required": True},
        "apps": {"type": "table", "required": False},
    },
    "manual_steps": [
        "Install catt on the host for Chromecast casting (e.g. uv tool install catt).",
        "Pair any Android TV remote devices once on the host before enabling remote = true.",
    ],
}


def check_prereqs(options: dict) -> list[dict]:
    opts = options or {}
    catt_bin = str(opts.get("catt") or "catt")
    catt_ok = (Path(catt_bin).expanduser().is_file() if ("/" in catt_bin or catt_bin.startswith("~"))
               else shutil.which(catt_bin) is not None)
    checks: list[dict] = [{
        "name": "bin:catt",
        "ok": catt_ok,
        "detail": f"{catt_bin} found" if catt_ok else f"{catt_bin} not found",
        "hint": "" if catt_ok else "Install catt on the host (e.g. uv tool install catt)",
    }]
    atv_python = opts.get("atv_python")
    if atv_python:
        atv_ok = Path(str(atv_python)).expanduser().is_file()
        checks.append({
            "name": "atv_python",
            "ok": atv_ok,
            "detail": "atv_python found" if atv_ok else f"atv_python {atv_python} not found",
            "hint": "" if atv_ok else "Create a venv with androidtvremote2 and set atv_python",
        })
    devices = opts.get("devices")
    dev_ok = isinstance(devices, dict) and bool(devices)
    checks.append({
        "name": "devices",
        "ok": dev_ok,
        "detail": f"{len(devices)} device(s) configured" if dev_ok else "no devices configured",
        "hint": "" if dev_ok else "Add at least one device under [options.devices]",
    })
    return checks


def seconds(value: str) -> int | None:
    """YouTube's t= / start= values: "90", "90s", "1m30s", "1h2m3s"."""
    m = TIME_RE.fullmatch(value.strip())
    if not m or not any(m.groups()):
        return None
    h, mi, s = (int(x) if x else 0 for x in m.groups())
    return h * 3600 + mi * 60 + s


def _path(value, default) -> str:
    return str(Path(value or default).expanduser())


def _session_env() -> dict[str, str]:
    """Broker env plus user session D-Bus (MCP stdio clients strip XDG_RUNTIME_DIR/DBUS)."""
    env = dict(os.environ)
    runtime = f"/run/user/{os.getuid()}"
    if os.path.isdir(runtime):
        env.setdefault("XDG_RUNTIME_DIR", runtime)
        if os.path.exists(f"{runtime}/bus"):
            env.setdefault("DBUS_SESSION_BUS_ADDRESS", f"unix:path={runtime}/bus")
    return env


def _current_user() -> str:
    return pwd.getpwuid(os.getuid()).pw_name


def _is_safe_root(path: Path, untrusted: list[Path]) -> bool:
    """Refuse /, $HOME itself, or any folder equal to, inside, or wrapping an untrusted path."""
    real = path.resolve()
    home = Path.home().resolve()
    if real == Path("/") or real == home:
        return False
    for bad in untrusted:
        bad_real = bad.resolve()
        if real == bad_real or bad_real in real.parents or real in bad_real.parents:
            return False
    return True


def _xdg_user_dirs(config_home: Path | None = None) -> dict[str, Path]:
    home = Path.home()
    defaults = {
        "MUSIC": home / "Music",
        "VIDEOS": home / "Videos",
        "PICTURES": home / "Pictures",
        "PUBLICSHARE": home / "Public",
        "DOWNLOAD": home / "Downloads",
    }
    cfg = (config_home or xdg_dir("XDG_CONFIG_HOME", ".config")) / "user-dirs.dirs"
    try:
        lines = cfg.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return defaults
    out = dict(defaults)
    for line in lines:
        m = XDG_DIR_RE.match(line.strip())
        if not m:
            continue
        key, val = m.group(1), m.group(2).strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in "'\"":
            val = val[1:-1]
        if val == "$HOME":
            out[key] = home
        elif val.startswith("$HOME/"):
            out[key] = home / val[6:]
        elif val.startswith("/"):
            out[key] = Path(val)
    return out


def _rygel_media_dirs(rygel_conf: Path, config_home: Path | None = None) -> list[Path]:
    """Read [MediaExport] uris from rygel.conf, expanding @MUSIC@/@VIDEOS@/etc."""
    if not rygel_conf.is_file():
        return []
    cp = configparser.ConfigParser(interpolation=None, strict=False)
    try:
        cp.read(rygel_conf, encoding="utf-8")
    except (OSError, configparser.Error):
        return []
    if not cp.has_section("MediaExport"):
        return []
    if cp.get("MediaExport", "enabled", fallback="true").strip().lower() in ("false", "0", "no"):
        return []
    raw_uris = cp.get("MediaExport", "uris", fallback="")
    if not raw_uris.strip():
        return []
    xdg = _xdg_user_dirs(config_home)
    tokens = {
        "@MUSIC@": xdg["MUSIC"],
        "@VIDEOS@": xdg["VIDEOS"],
        "@PICTURES@": xdg["PICTURES"],
        "@PUBLICSHARE@": xdg["PUBLICSHARE"],
        "@DOWNLOAD@": xdg["DOWNLOAD"],
    }
    paths: list[Path] = []
    for item in raw_uris.split(";"):
        entry = item.strip()
        if not entry:
            continue
        if entry in tokens:
            paths.append(tokens[entry])
            continue
        if entry.startswith("file://"):
            entry = unquote(entry[7:])
        p = Path(os.path.expanduser(entry))
        if p.is_absolute():
            paths.append(p)
    return paths


def _expand_mount_parent(raw: str) -> Path:
    return Path(os.path.expanduser(raw.replace("{user}", _current_user())))


def _mounted_children(parent: Path) -> list[Path]:
    """Immediate non-symlink subdirectories that are active mount points."""
    if not parent.is_dir() or parent.is_symlink():
        return []
    try:
        st = parent.stat()
    except OSError:
        return []
    if st.st_uid not in (os.getuid(), 0) or (st.st_mode & stat.S_IWOTH):
        return []
    out: list[Path] = []
    try:
        children = sorted(parent.iterdir(), key=lambda p: p.name.lower())
    except OSError:
        return []
    for child in children:
        if child.is_symlink() or not child.is_dir():
            continue
        if IS_MOUNT(str(child)):
            out.append(child)
    return out


def _no_symlink_in_rel(root: Path, rel: Path) -> bool:
    cur = root
    for part in rel.parts:
        cur = cur / part
        if cur.is_symlink():
            return False
    return True


def _verify_media_file(candidate: Path, root: Path, extensions: set[str], untrusted: list[Path]) -> Path | str:
    """Confirm candidate is a regular owner-owned media file strictly inside root with no symlinks."""
    if candidate.suffix.lower() not in extensions:
        allowed = ", ".join(sorted(extensions))
        return f"file type {candidate.suffix or '(none)'} is not allowed; allowed media extensions: {allowed}"
    try:
        rel = candidate.relative_to(root)
    except ValueError:
        return "file is outside the allowed media directories"
    if not rel.parts or ".." in rel.parts:
        return "invalid media file path"
    if not _no_symlink_in_rel(root, rel):
        return "symlinks are not allowed in media file paths"
    resolved = candidate.resolve()
    if resolved == root or not resolved.is_relative_to(root):
        return "file escapes the allowed media directory"
    for bad in untrusted:
        bad_real = bad.resolve()
        if resolved == bad_real or bad_real in resolved.parents:
            return "file is inside an untrusted path"
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(candidate, flags)
    except FileNotFoundError:
        return f"media file not found: {candidate.name}"
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            return "symlinks are not allowed in media file paths"
        if exc.errno == errno.EISDIR:
            return "path is a directory, not a media file"
        return f"cannot open media file: {exc.strerror or exc}"
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            return "path is not a regular file"
        if st.st_uid != os.getuid():
            return "media file belongs to another user"
        if st.st_size <= 0:
            return "media file is empty"
    finally:
        os.close(fd)
    return resolved


def register(broker, options: dict) -> None:
    devices: dict[str, dict] = {k.lower(): v for k, v in options.get("devices", {}).items()}
    for key, dev in devices.items():
        if not dev.get("host") and not dev.get("name") and not dev.get("dlna"):
            raise ValueError(f"tv: device {key!r} needs a host, a name, or a dlna query")
        if dev.get("local_files") and not dev.get("dlna"):
            raise ValueError(f"tv: device {key!r} with local_files = true requires a dlna renderer query")
    default = str(options.get("default", next(iter(devices), ""))).lower()
    if devices and default not in devices:
        raise ValueError(f"tv: default {default!r} is not one of the devices")
    hosts = {h.lower() for h in options.get("allowed_hosts", ALLOWED_HOSTS)}
    names = ", ".join(f'"{k}" ({v.get("name", k)})' for k, v in devices.items()) or "(none configured)"
    catt = _path(options.get("catt"), shutil.which("catt") or "~/.local/bin/catt")
    catt_python = _path(options.get("catt_python"), "~/.local/share/uv/tools/catt/bin/python")
    atv_python = _path(options.get("atv_python"), "~/.local/share/hostbroker-atv/bin/python")
    dlna_python = _path(options.get("dlna_python"), "/usr/bin/python3")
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
    cast_devices = [k for k, v in devices.items() if v.get("host") or (v.get("name") and not v.get("dlna"))]
    dlna_devices = [k for k, v in devices.items() if v.get("dlna")]
    remote_devices = [k for k, v in devices.items() if v.get("remote")]
    local_file_devices = [k for k, v in devices.items() if v.get("local_files")]
    last = {"device": default}   # tv_control with no device acts on the TV last cast to or opened on

    untrusted = list(core.settings.untrusted_paths)
    static_media_dirs: list[Path] = []
    for raw_dir in options.get("media_dirs", []):
        p = Path(os.path.expanduser(str(raw_dir)))
        if not p.is_absolute():
            raise ValueError(f"tv: media_dirs entry must be absolute: {raw_dir!r}")
        if not _is_safe_root(p, untrusted):
            raise ValueError(f"tv: media_dirs entry is not allowed: {raw_dir!r}")
        static_media_dirs.append(p)
    media_from_rygel = bool(options.get("media_from_rygel", False))
    rygel_conf = Path(os.path.expanduser(str(options.get("rygel_conf") or (xdg_dir("XDG_CONFIG_HOME", ".config") / "rygel.conf"))))
    mount_parents: list[Path] = []
    for raw_parent in options.get("media_mount_parents", []):
        p = _expand_mount_parent(str(raw_parent))
        if not p.is_absolute() or not _is_safe_root(p, untrusted):
            raise ValueError(f"tv: media_mount_parents entry is not allowed: {raw_parent!r}")
        mount_parents.append(p)
    raw_exts = options.get("media_extensions")
    if raw_exts is not None:
        media_extensions = {(e.lower() if e.startswith(".") else f".{e.lower()}") for e in raw_exts if str(e).strip()}
    else:
        media_extensions = set(MEDIA_EXTENSIONS)
    has_media_sources = bool(static_media_dirs or media_from_rygel or mount_parents)

    def resolve_media_roots() -> list[tuple[str, Path]]:
        """Dynamically resolve currently active, safe media directories."""
        candidates: list[Path] = []
        if media_from_rygel:
            candidates.extend(_rygel_media_dirs(rygel_conf, config_home=rygel_conf.parent))
        candidates.extend(static_media_dirs)
        for parent in mount_parents:
            candidates.extend(_mounted_children(parent))
        seen: set[Path] = set()
        used_labels: dict[str, int] = {}
        roots: list[tuple[str, Path]] = []
        for cand in candidates:
            if not cand.is_dir():
                continue
            real = cand.resolve()
            if real in seen or not _is_safe_root(real, untrusted):
                continue
            seen.add(real)
            base = real.name or "media"
            low = base.lower()
            count = used_labels.get(low, 0) + 1
            used_labels[low] = count
            label = base if count == 1 else f"{base}-{count}"
            roots.append((label, real))
        return roots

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

    def dlna_run(key: str, cmd: str, arg: str = "", timeout: int = 30) -> tuple[int, str]:
        """helpers/dlna_remote.py on a configured DLNA renderer (with session D-Bus env)."""
        argv = [dlna_python, "-I", str(HELPERS / "dlna_remote.py"), cmd, "--device", str(devices[key]["dlna"])]
        if arg:
            argv += ["--", arg]
        rc, out, err = run(argv, timeout=timeout, env=_session_env())
        return rc, (out + err).strip()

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

    @broker.tool(effect="write_local")
    def tv_cast(url: str, device: str = "", start_seconds: int = -1) -> str:
        """Play a YouTube video on one of {owner}'s TVs (Chromecast), e.g. "replay that video on the TV".

        url: an https YouTube link (youtube.com, youtu.be, music.youtube.com). If
        you only know the title, find the link with web_search first. A t= in the
        link is honoured; start_seconds >= 0 overrides it. The video plays in its
        original language (YouTube's auto-dubbed tracks are switched off).
        device: which Cast TV (the default when empty; see tv_devices). Other
        sites and local files are refused here. Use it only when {owner} asks
        to play something.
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
        if key not in cast_devices:
            return (f"tv_cast works only on Cast devices: {', '.join(cast_devices) or '(none)'}"
                    + ("; for local files on a DLNA device, use tv_cast_file" if local_file_devices else ""))
        args = ["cast", *(["--no-playlist"] if video_only else []),
                *(["--seek-to", str(start)] if start else []), url]
        result = catt_run(key, args, timeout=90)
        if result.startswith("catt failed"):
            return result
        last["device"] = key
        audio = original_audio(key) if original_audio_on else ""
        return f"casting to {devices[key].get('name', key)}: {result}" + (f"\n{audio}" if audio else "")

    @broker.tool(effect="write_local")
    def tv_control(action: str, device: str = "", value: int = -1) -> str:
        """Control what plays on one of {owner}'s TVs or media renderers.

        action: "play", "pause", "stop", "status", "mute", "unmute",
        "volume" (value = 0-100), "volume_up" / "volume_down" (value = step:
        1-10 presses, default 2, on Android TV boxes; 1-50%, default 10, on
        Chromecast/DLNA), "seek" (value = position in seconds),
        "forward" / "rewind" (value = seconds, default 30), "original_audio"
        (switch the YouTube video playing to its original language; tv_cast
        already does it).
        device: which TV/renderer; when empty, the device last used by tv_cast,
        tv_cast_file or tv_open (else the default one). On an Android TV box,
        play, pause, stop, forward, rewind, volume_up, volume_down, mute,
        unmute and home use the Android TV remote (so they also work in apps
        opened by tv_open), and status combines Android TV power state with
        Cast status.
        """
        action = action.strip().lower()
        key = pick(device, last["device"])
        if not key:
            return f"unknown device {device!r}: use one of {names}"
        if key in dlna_devices and key not in cast_devices:
            if action in ("play", "pause", "stop", "status"):
                rc, out = dlna_run(key, action)
                return cap(out or "ok", 600) if rc == 0 else f"failed: {cap(out, 400)}"
            if action in ("mute", "unmute"):
                rc, out = dlna_run(key, "mute", "true" if action == "mute" else "false")
                return cap(out or "ok", 400) if rc == 0 else f"failed: {cap(out, 400)}"
            if action == "volume":
                if not 0 <= value <= 100:
                    return "volume needs value between 0 and 100"
                rc, out = dlna_run(key, "volume", str(value))
                return cap(out or "ok", 400) if rc == 0 else f"failed: {cap(out, 400)}"
            if action in ("volume_up", "volume_down"):
                step = value if 1 <= value <= 50 else 10
                rc, out = dlna_run(key, "volume-step", str(step if action == "volume_up" else -step))
                return cap(out or "ok", 400) if rc == 0 else f"failed: {cap(out, 400)}"
            if action == "seek":
                if value < 0:
                    return "seek needs value = position in seconds"
                rc, out = dlna_run(key, "seek-abs", str(value))
                return cap(out or "ok", 400) if rc == 0 else f"failed: {cap(out, 400)}"
            if action in ("forward", "rewind"):
                step = value if value > 0 else 30
                rc, out = dlna_run(key, "seek", str(step if action == "forward" else -step))
                return cap(out or "ok", 400) if rc == 0 else f"failed: {cap(out, 400)}"
            if action in ("original_audio", "home"):
                return f"{action} is not supported on DLNA device {devices[key].get('name', key)}"
            return ("action must be one of: play, pause, stop, status, mute, unmute, volume, volume_up, "
                    "volume_down, seek, forward, rewind")
        if key in remote_devices and action in KEYS:
            rc, out = remote_run(key, "key", KEYS[action])
            return "ok" if rc == 0 else f"failed: {cap(out, 400)}"
        if key in remote_devices and action in ("volume_up", "volume_down"):
            step = max(1, min(10, value)) if value > 0 else 2
            kname = "VOLUME_UP" if action == "volume_up" else "VOLUME_DOWN"
            rc, out = remote_run(key, "key", kname, opts=["--times", str(step)])
            return f"ok ({kname} x{step})" if rc == 0 else f"failed: {cap(out, 400)}"
        if key in remote_devices and action in ("mute", "unmute"):
            rc, out = remote_run(key, "mute", opts=["--state", action])
            return cap(out or "ok", 400) if rc == 0 else f"failed: {cap(out, 400)}"
        if key in remote_devices and action == "status":
            rc, atv_out = remote_run(key, "status", timeout=25)
            atv_line = atv_out if rc == 0 else f"unavailable ({cap(atv_out, 300)})"
            cast_out = catt_run(key, ["status"], timeout=25)
            return f"Android TV: {cap(atv_line, 400)}\nCast: {cast_out}"
        if action == "original_audio":
            return original_audio(key)
        if action in SIMPLE:
            return catt_run(key, SIMPLE[action])
        if action == "volume":
            if not 0 <= value <= 100:
                return "volume needs value between 0 and 100"
            res = catt_run(key, ["volume", str(value)])
            if key in remote_devices and not res.startswith("catt failed"):
                return res + " (Cast volume; for native Android TV apps, use volume_up / volume_down)"
            return res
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

    @broker.tool(effect="write_local")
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

    if local_file_devices and has_media_sources:
        @broker.tool()
        def tv_media(query: str = "", root: str = "", limit: int = 30) -> str:
            """List or search local audio/video files allowed for tv_cast_file.

            Read-only: searches only {owner}'s active media folders (and any
            mounted external drives configured by {owner}). Returns paths like
            "Videos/clip.mp4" to pass directly to tv_cast_file.
            query: optional case-insensitive substring filter.
            root: optional folder/drive name (e.g. "Videos", "Downloads", or a
            mounted USB volume label; see tv_devices).
            limit: max entries to return (1-100, default 30).
            """
            roots = resolve_media_roots()
            if not roots:
                return "no media directories are currently available"
            wanted_root = root.strip().lower()
            if wanted_root:
                selected = [(lbl, p) for lbl, p in roots if lbl.lower() == wanted_root]
                if not selected:
                    return f"unknown media root {root!r}; active roots: {', '.join(lbl for lbl, _ in roots)}"
            else:
                selected = roots
            q = query.strip().lower()
            cap_limit = max(1, min(100, int(limit)))
            uid = os.getuid()
            per_root_scan = max(2_000, MAX_MEDIA_SCAN // max(1, len(selected)))
            per_root_matches: list[list[str]] = []
            truncated_scan = False
            more = False
            for label, rpath in selected:
                found: list[str] = []
                scanned = 0
                root_truncated = False
                base_depth = len(rpath.parts)
                for dirpath, dirnames, filenames in os.walk(rpath, followlinks=False):
                    dpath = Path(dirpath)
                    depth = len(dpath.parts) - base_depth
                    if depth >= MAX_MEDIA_DEPTH:
                        dirnames[:] = []
                    else:
                        dirnames[:] = sorted(
                            d for d in dirnames
                            if not d.startswith(".") and d not in SKIP_DIR_NAMES and not (dpath / d).is_symlink()
                        )
                    for fname in sorted(filenames):
                        scanned += 1
                        if scanned > per_root_scan:
                            root_truncated = True
                            truncated_scan = True
                            break
                        if fname.startswith("."):
                            continue
                        fpath = dpath / fname
                        if fpath.suffix.lower() not in media_extensions or fpath.is_symlink():
                            continue
                        try:
                            st = fpath.lstat()
                        except OSError:
                            continue
                        if not stat.S_ISREG(st.st_mode) or st.st_uid != uid or st.st_size <= 0:
                            continue
                        rel = f"{label}/{fpath.relative_to(rpath).as_posix()}"
                        if q and q not in rel.lower():
                            continue
                        if len(found) < cap_limit:
                            found.append(rel)
                        else:
                            more = True
                    if root_truncated:
                        break
                if found:
                    per_root_matches.append(found)
            matches: list[str] = []
            idx = 0
            while len(matches) < cap_limit:
                progressed = False
                for bucket in per_root_matches:
                    if idx < len(bucket):
                        matches.append(bucket[idx])
                        progressed = True
                        if len(matches) >= cap_limit:
                            break
                if not progressed:
                    break
                idx += 1
            if sum(len(b) for b in per_root_matches) > len(matches):
                more = True
            header = f"active roots: {', '.join(lbl for lbl, _ in roots)}"
            if not matches:
                note = " (scan cap reached; narrow with root= or query=)" if truncated_scan else ""
                return f"{header}\nno matching audio/video files{note}"
            lines = [header, *matches]
            if more:
                lines.append(f"... more matches exist (showing {len(matches)}; narrow with query= or root=)")
            elif truncated_scan:
                lines.append("(scan cap reached; narrow with root= or query=)")
            return cap("\n".join(lines))

        @broker.tool(effect="write_local")
        def tv_cast_file(path: str, device: str = "") -> str:
            """Play a local audio or video file on one of {owner}'s DLNA renderers.

            path: a file from tv_media (e.g. "Videos/clip.mp4") or an absolute
            path inside an active allowed media folder / mounted drive. Always
            find the file with tv_media first if {owner} gives a title or name;
            never guess paths. Non-media files, symlinks and paths outside the
            allowed media folders are refused.
            device: which local-file DLNA device (default: the first one; see
            tv_devices). Afterwards tv_control without a device controls it.
            Use it only when {owner} asks to play something.
            """
            key = (device or local_file_devices[0]).strip().lower()
            if key not in local_file_devices:
                return f"tv_cast_file works only on: {', '.join(local_file_devices)}"
            raw = path.strip()
            if not raw or "\x00" in raw or any(ord(c) < 32 for c in raw):
                return "invalid media file path"
            roots = resolve_media_roots()
            if not roots:
                return "no media directories are currently available"
            candidate: Path | None = None
            matched_root: Path | None = None
            if raw.startswith(("~", "/")):
                expanded = Path(os.path.expanduser(raw))
                if ".." in expanded.parts:
                    return "invalid media file path"
                for _, rpath in roots:
                    if expanded.is_relative_to(rpath):
                        candidate, matched_root = expanded, rpath
                        break
                if candidate is None:
                    return ("file must be inside an allowed media directory ("
                            + ", ".join(lbl for lbl, _ in roots) + ")")
            else:
                head, sep, tail = raw.partition("/")
                if not sep or not tail or ".." in Path(tail).parts or Path(tail).is_absolute():
                    return "path must be <root>/<file> (from tv_media) or an absolute path in an allowed media folder"
                for lbl, rpath in roots:
                    if lbl == head or lbl.lower() == head.lower():
                        candidate, matched_root = rpath / tail, rpath
                        if lbl == head:
                            break
                if candidate is None or matched_root is None:
                    return f"unknown media root {head!r}; active roots: {', '.join(lbl for lbl, _ in roots)}"
            checked = _verify_media_file(candidate, matched_root, media_extensions, untrusted)
            if isinstance(checked, str):
                return checked
            rc, out = dlna_run(key, "push", str(checked), timeout=30)
            if rc != 0:
                return f"DLNA push failed on {devices[key].get('name', key)}: {cap(out, 600)}"
            last["device"] = key
            return cap(out or f"playing {checked.name} on {devices[key].get('name', key)}", 600)

    @broker.tool()
    def tv_devices() -> str:
        """List the TVs and media renderers that tv_* tools can use, the default one, allowed tv_open services, and active local media folders."""
        lines = []
        for k, v in devices.items():
            tags = []
            if k == default:
                tags.append("default")
            if k in remote_devices:
                tags.append("Android TV: also tv_open")
            if k in dlna_devices:
                tags.append("DLNA: local files via tv_cast_file" if k in local_file_devices else "DLNA")
            suffix = f" ({'; '.join(tags)})" if tags else ""
            lines.append(f"- {k}: {v.get('name', k)}{suffix}")
        for k, a in apps.items():
            lines.append(f"tv_open: {a.get('label', k)} ({', '.join(a.get('hosts', []))})"
                         + (f", e.g. {a['example']}" if a.get("example") else ""))
        if local_file_devices and has_media_sources:
            roots = resolve_media_roots()
            lines.append("media_dirs: " + (", ".join(f"{lbl} ({p})" for lbl, p in roots) or "(none active)"))
        return "\n".join(lines) or "no TV configured"
