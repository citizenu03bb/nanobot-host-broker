"""Local audio/video files a media tool may play: which folders, which files.

Shared by every driver that plays local files. The rules (docstring of
plugins/tv.py): regular, owner-owned audio/video files strictly inside the
owner's media folders, no symlinks, never inside untrusted_paths.
"""

from __future__ import annotations

import configparser
import errno
import os
import re
import stat
from pathlib import Path
from typing import Callable
from urllib.parse import unquote

from hostbroker.core import cap, xdg_dir

MEDIA_EXTENSIONS = {
    ".mp4", ".mkv", ".webm", ".mov", ".avi", ".m4v", ".ts",
    ".mp3", ".flac", ".ogg", ".opus", ".wav", ".m4a", ".aac",
}
SKIP_DIR_NAMES = {"System Volume Information", "$RECYCLE.BIN", "lost+found"}
XDG_DIR_RE = re.compile(r'^XDG_(MUSIC|VIDEOS|PICTURES|PUBLICSHARE|DOWNLOAD)_DIR=(.+)$')
MAX_MEDIA_DEPTH = 6
MAX_MEDIA_SCAN = 15_000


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


def _mounted_children(parent: Path, is_mount: Callable[[str], bool]) -> list[Path]:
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
        if is_mount(str(child)):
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


class Library:
    """The owner's active media folders: listing, searching, and resolving one file."""

    def __init__(self, options: dict, untrusted: list[Path], *, user: str, is_mount: Callable[[str], bool]):
        self.untrusted, self.is_mount = untrusted, is_mount
        self.static_dirs: list[Path] = []
        for raw_dir in options.get("media_dirs", []):
            p = Path(os.path.expanduser(str(raw_dir)))
            if not p.is_absolute():
                raise ValueError(f"tv: media_dirs entry must be absolute: {raw_dir!r}")
            if not _is_safe_root(p, untrusted):
                raise ValueError(f"tv: media_dirs entry is not allowed: {raw_dir!r}")
            self.static_dirs.append(p)
        self.from_rygel = bool(options.get("media_from_rygel", False))
        self.rygel_conf = Path(os.path.expanduser(str(
            options.get("rygel_conf") or (xdg_dir("XDG_CONFIG_HOME", ".config") / "rygel.conf"))))
        self.mount_parents: list[Path] = []
        for raw_parent in options.get("media_mount_parents", []):
            p = Path(os.path.expanduser(str(raw_parent).replace("{user}", user)))
            if not p.is_absolute() or not _is_safe_root(p, untrusted):
                raise ValueError(f"tv: media_mount_parents entry is not allowed: {raw_parent!r}")
            self.mount_parents.append(p)
        raw_exts = options.get("media_extensions")
        if raw_exts is not None:
            self.extensions = {(e.lower() if e.startswith(".") else f".{e.lower()}") for e in raw_exts if str(e).strip()}
        else:
            self.extensions = set(MEDIA_EXTENSIONS)

    def __bool__(self) -> bool:
        return bool(self.static_dirs or self.from_rygel or self.mount_parents)

    def roots(self) -> list[tuple[str, Path]]:
        """Dynamically resolve currently active, safe media directories."""
        candidates: list[Path] = []
        if self.from_rygel:
            candidates.extend(_rygel_media_dirs(self.rygel_conf, config_home=self.rygel_conf.parent))
        candidates.extend(self.static_dirs)
        for parent in self.mount_parents:
            candidates.extend(_mounted_children(parent, self.is_mount))
        seen: set[Path] = set()
        used_labels: dict[str, int] = {}
        roots: list[tuple[str, Path]] = []
        for cand in candidates:
            if not cand.is_dir():
                continue
            real = cand.resolve()
            if real in seen or not _is_safe_root(real, self.untrusted):
                continue
            seen.add(real)
            base = real.name or "media"
            low = base.lower()
            count = used_labels.get(low, 0) + 1
            used_labels[low] = count
            label = base if count == 1 else f"{base}-{count}"
            roots.append((label, real))
        return roots

    def search(self, query: str = "", root: str = "", limit: int = 30) -> str:
        """The tv_media listing: "<root>/<path>" lines, round-robin over the roots."""
        roots = self.roots()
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
                    if fpath.suffix.lower() not in self.extensions or fpath.is_symlink():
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

    def resolve(self, path: str) -> Path | str:
        """The file a tool may play ("<root>/<file>" or an absolute path), or the refusal."""
        raw = path.strip()
        if not raw or "\x00" in raw or any(ord(c) < 32 for c in raw):
            return "invalid media file path"
        roots = self.roots()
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
        return _verify_media_file(candidate, matched_root, self.extensions, self.untrusted)
