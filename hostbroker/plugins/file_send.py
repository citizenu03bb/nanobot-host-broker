"""file_list, file_send_request, file_send_confirm: send local files to the owner's mobile.

Files are strictly confined to configured allowlisted directories, never follow
symlinks, reject hidden dotfiles/folders and files owned by other users, and are
never read into the agent's context.

Delivery:
- Files up to `max_telegram_bytes` (default 50 MB, Telegram Bot API limit) are
  uploaded directly to the owner's Telegram chat via `sendDocument`.
- Larger files (or when explicitly requested) fall back to:
  1. ADB (`adb push` over Wi-Fi/USB to `adb_dest`, e.g. `/sdcard/Download`) when
     configured and a device is online.
  2. `rclone` (`rclone copyto` to a private `rclone_remote` folder, e.g.
     `gdrive:Transfers`) when configured.

Every transfer requires the owner's one-time Telegram approval code, pinning the
resolved path, size, inode, SHA-256 hash, and exact transport/destination.
"""

from __future__ import annotations

import errno
import hashlib
import os
import shutil
import stat
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from hostbroker import approvals, core
from hostbroker.core import settings, t

DEFAULT_MAX_TELEGRAM_BYTES = 50_000_000
DEFAULT_MAX_FILE_BYTES = 2_000_000_000
DEFAULT_MAX_DEPTH = 4
DEFAULT_ADB_DEST = "/sdcard/Download"
DEFAULT_TRANSFER_TIMEOUT = 300
MAX_LIST_LIMIT = 100
MAX_CAPTION_LEN = 300
VALID_METHODS = ("auto", "telegram", "adb", "rclone")

META = {
    "name": "file_send",
    "summary": "Approved file delivery from allowlisted local directories to mobile via Telegram, ADB, or rclone.",
    "extra": None,
    "options": {
        "dirs": {"type": "list[read_dir]", "required": True},
        "max_telegram_bytes": {"type": "int", "min": 1, "max": 2_000_000_000, "required": False, "default": DEFAULT_MAX_TELEGRAM_BYTES},
        "max_file_bytes": {"type": "int", "min": 1, "max": 20_000_000_000, "required": False, "default": DEFAULT_MAX_FILE_BYTES},
        "max_depth": {"type": "int", "min": 0, "max": 16, "required": False, "default": DEFAULT_MAX_DEPTH},
        "adb": {"type": "str", "required": False},
        "adb_dest": {"type": "str", "required": False, "default": DEFAULT_ADB_DEST},
        "adb_serial": {"type": "str", "required": False},
        "adb_timeout": {"type": "int", "min": 10, "max": 3600, "required": False, "default": DEFAULT_TRANSFER_TIMEOUT},
        "rclone": {"type": "str", "required": False},
        "rclone_remote": {"type": "str", "required": False},
        "rclone_timeout": {"type": "int", "min": 10, "max": 3600, "required": False, "default": DEFAULT_TRANSFER_TIMEOUT},
    },
    "manual_steps": [
        "Configure one or more allowlisted directories in dirs (outside untrusted_paths and sensitive folders).",
    ],
}


def check_prereqs(options: dict) -> list[dict]:
    opts = options or {}
    raw_dirs = opts.get("dirs") or []
    dirs_ok = isinstance(raw_dirs, list) and bool(raw_dirs) and all(
        isinstance(d, str) and Path(d).expanduser().is_dir() for d in raw_dirs
    )
    checks: list[dict] = [{
        "name": "dirs",
        "ok": dirs_ok,
        "detail": f"{len(raw_dirs)} allowlisted dir(s) present" if dirs_ok else "dirs missing or not existing directories",
        "hint": "" if dirs_ok else "Configure existing directories in dirs",
    }]
    for key in ("adb", "rclone"):
        val = str(opts.get(key) or "").strip()
        if val:
            found = (Path(val).expanduser().is_file() if ("/" in val or val.startswith("~"))
                     else shutil.which(val) is not None)
            checks.append({
                "name": f"bin:{key}",
                "ok": found,
                "detail": f"{val} found" if found else f"{val} not found",
                "hint": "" if found else f"Install {key} or update the {key} option path",
            })
    return checks


class FileSendError(ValueError):
    pass


@dataclass
class Config:
    dirs: list[Path]
    max_telegram_bytes: int = DEFAULT_MAX_TELEGRAM_BYTES
    max_file_bytes: int = DEFAULT_MAX_FILE_BYTES
    max_depth: int = DEFAULT_MAX_DEPTH
    adb: str = ""
    adb_dest: str = DEFAULT_ADB_DEST
    adb_serial: str = ""
    adb_timeout: int = DEFAULT_TRANSFER_TIMEOUT
    rclone: str = ""
    rclone_remote: str = ""
    rclone_timeout: int = DEFAULT_TRANSFER_TIMEOUT


def _expand_bin(value: str) -> str:
    value = (value or "").strip()
    if not value:
        return ""
    return os.path.expanduser(value) if ("/" in value or value.startswith("~")) else value


def _parse_config(options: dict) -> Config:
    raw_dirs = options.get("dirs") or []
    if not isinstance(raw_dirs, list):
        raise ValueError("plugins.file_send.dirs must be a list of directory paths")
    dirs: list[Path] = []
    for entry in raw_dirs:
        if not isinstance(entry, str) or not entry.strip():
            raise ValueError(f"invalid directory in plugins.file_send.dirs: {entry!r}")
        p = Path(os.path.expanduser(entry.strip()))
        if not p.is_absolute():
            raise ValueError(f"plugins.file_send.dirs entry must be absolute: {entry!r}")
        resolved = p.resolve(strict=False)
        if resolved not in dirs:
            dirs.append(resolved)

    max_tg = int(options.get("max_telegram_bytes", DEFAULT_MAX_TELEGRAM_BYTES))
    max_file = int(options.get("max_file_bytes", DEFAULT_MAX_FILE_BYTES))
    max_depth = int(options.get("max_depth", DEFAULT_MAX_DEPTH))
    if max_tg <= 0:
        raise ValueError("plugins.file_send.max_telegram_bytes must be > 0")
    if max_file < max_tg:
        raise ValueError("plugins.file_send.max_file_bytes must be >= max_telegram_bytes")
    if max_depth < 0:
        raise ValueError("plugins.file_send.max_depth must be >= 0")

    adb_dest = str(options.get("adb_dest", DEFAULT_ADB_DEST)).strip() or DEFAULT_ADB_DEST
    if not adb_dest.startswith("/"):
        raise ValueError("plugins.file_send.adb_dest must be an absolute path on the device")

    return Config(
        dirs=dirs,
        max_telegram_bytes=max_tg,
        max_file_bytes=max_file,
        max_depth=max_depth,
        adb=_expand_bin(str(options.get("adb", ""))),
        adb_dest=adb_dest.rstrip("/") or "/",
        adb_serial=str(options.get("adb_serial", "")).strip(),
        adb_timeout=max(10, int(options.get("adb_timeout", DEFAULT_TRANSFER_TIMEOUT))),
        rclone=_expand_bin(str(options.get("rclone", ""))),
        rclone_remote=str(options.get("rclone_remote", "")).strip().rstrip("/"),
        rclone_timeout=max(10, int(options.get("rclone_timeout", DEFAULT_TRANSFER_TIMEOUT))),
    )


def _human_size(n: int) -> str:
    value = float(n)
    for unit in ("B", "KB", "MB", "GB"):
        if value < 1024.0 or unit == "GB":
            return f"{int(value)} {unit}" if unit == "B" else f"{value:.1f} {unit}"
        value /= 1024.0
    return f"{n} B"


def _safe_filename(name: str) -> str:
    if not name or name in (".", "..") or "/" in name or "\\" in name or "\x00" in name:
        raise FileSendError(f"unsupported filename: {name!r}")
    if name.startswith("."):
        raise FileSendError(f"hidden files are not allowed: {name!r}")
    if any(ord(ch) < 32 for ch in name):
        raise FileSendError(f"control characters in filename are not allowed: {name!r}")
    return name


def _find_allowed_root(resolved: Path, cfg: Config) -> Path:
    if not cfg.dirs:
        raise FileSendError("no allowed directories configured under [plugins.file_send].dirs")
    for root in cfg.dirs:
        if resolved.is_relative_to(root):
            rel = resolved.relative_to(root)
            if not rel.parts:
                raise FileSendError(f"path points to a directory, not a file: {resolved}")
            if any(part.startswith(".") for part in rel.parts):
                raise FileSendError(f"hidden files or folders are not allowed: {resolved}")
            return root
    roots_str = ", ".join(str(d) for d in cfg.dirs)
    raise FileSendError(f"path is outside allowed directories ({roots_str}): {resolved}")


@dataclass
class FileInfo:
    path: Path
    name: str
    size: int
    sha256: str
    inode: int
    dev: int
    data: bytes | None = None


def _inspect_file(raw_path: str, cfg: Config, *, read_bytes: bool = False) -> FileInfo:
    raw = (raw_path or "").strip()
    if not raw or "\x00" in raw:
        raise FileSendError("empty or invalid file path")
    candidate = Path(os.path.expanduser(raw))
    if not candidate.is_absolute():
        raise FileSendError(f"file path must be absolute: {raw!r}")
    if candidate.is_symlink():
        raise FileSendError(f"refusing symlink: {candidate}")
    try:
        resolved = candidate.resolve(strict=True)
    except OSError as exc:
        raise FileSendError(f"cannot access file: {exc.strerror or exc}") from exc

    _find_allowed_root(resolved, cfg)
    name = _safe_filename(resolved.name)

    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(resolved, flags)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise FileSendError(f"refusing symlink: {resolved}") from exc
        if exc.errno == errno.EISDIR:
            raise FileSendError(f"not a regular file: {resolved}") from exc
        raise FileSendError(f"cannot open file: {exc.strerror or exc}") from exc

    hasher = hashlib.sha256()
    chunks: list[bytes] = []
    total = 0
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise FileSendError(f"not a regular file: {resolved}")
        if st.st_uid != os.getuid():
            raise FileSendError(f"file belongs to another user: {resolved}")
        if st.st_size <= 0:
            raise FileSendError(f"file is empty: {resolved}")
        if st.st_size > cfg.max_file_bytes:
            raise FileSendError(
                f"file exceeds max_file_bytes ({_human_size(st.st_size)} > {_human_size(cfg.max_file_bytes)})"
            )
        while True:
            chunk = os.read(fd, 1_048_576)
            if not chunk:
                break
            total += len(chunk)
            if total > cfg.max_file_bytes:
                raise FileSendError(
                    f"file grew beyond max_file_bytes ({_human_size(cfg.max_file_bytes)})"
                )
            hasher.update(chunk)
            if read_bytes:
                chunks.append(chunk)
    finally:
        os.close(fd)

    if total != st.st_size:
        raise FileSendError(f"file size changed while reading: {resolved}")

    return FileInfo(
        path=resolved,
        name=name,
        size=st.st_size,
        sha256=hasher.hexdigest(),
        inode=st.st_ino,
        dev=st.st_dev,
        data=b"".join(chunks) if read_bytes else None,
    )


def _adb_online_devices(cfg: Config) -> list[str]:
    """Return serials of currently online ADB devices, or [] if unavailable."""
    if not cfg.adb:
        return []
    rc, out, _ = core.run([cfg.adb, "devices"], timeout=5)
    if rc != 0:
        return []
    devices: list[str] = []
    for line in out.splitlines()[1:]:
        parts = line.split()
        if len(parts) >= 2 and parts[1] == "device":
            devices.append(parts[0])
    return devices


def _resolve_adb_serial(cfg: Config) -> str | None:
    devices = _adb_online_devices(cfg)
    if cfg.adb_serial:
        return cfg.adb_serial if cfg.adb_serial in devices else None
    if len(devices) == 1:
        return devices[0]
    return None


def _pick_transport(info: FileInfo, method: str, cfg: Config) -> tuple[str, str, str]:
    """Choose (method, destination_label, adb_serial) for the transfer."""
    m = (method or "auto").strip().lower()
    if m not in VALID_METHODS:
        raise FileSendError(f"unknown method {method!r}; choose one of: {', '.join(VALID_METHODS)}")

    if m == "telegram":
        if info.size > cfg.max_telegram_bytes:
            raise FileSendError(
                f"file is too large for Telegram ({_human_size(info.size)} > "
                f"{_human_size(cfg.max_telegram_bytes)}); use method='auto', 'adb', or 'rclone'"
            )
        return "telegram", "Telegram", ""

    if m == "adb":
        if not cfg.adb:
            raise FileSendError("ADB fallback is not configured ([plugins.file_send].adb)")
        devices = _adb_online_devices(cfg)
        if cfg.adb_serial:
            if cfg.adb_serial not in devices:
                raise FileSendError(f"ADB device {cfg.adb_serial!r} is not online")
            serial = cfg.adb_serial
        elif len(devices) == 1:
            serial = devices[0]
        elif len(devices) > 1:
            raise FileSendError(
                f"multiple ADB devices online ({', '.join(devices)}); set [plugins.file_send].adb_serial"
            )
        else:
            raise FileSendError("no ADB device is currently online")
        dest = f"{cfg.adb_dest}/{info.name}"
        return "adb", f"ADB ({serial}) -> {dest}", serial

    if m == "rclone":
        if not cfg.rclone or not cfg.rclone_remote:
            raise FileSendError("rclone fallback is not configured ([plugins.file_send].rclone / rclone_remote)")
        dest = f"{cfg.rclone_remote}/{info.name}"
        return "rclone", f"rclone -> {dest}", ""

    # method == "auto"
    if info.size <= cfg.max_telegram_bytes:
        return "telegram", "Telegram", ""

    if cfg.adb:
        serial = _resolve_adb_serial(cfg)
        if serial:
            dest = f"{cfg.adb_dest}/{info.name}"
            return "adb", f"ADB ({serial}) -> {dest}", serial

    if cfg.rclone and cfg.rclone_remote:
        dest = f"{cfg.rclone_remote}/{info.name}"
        return "rclone", f"rclone -> {dest}", ""

    raise FileSendError(
        f"file exceeds Telegram limit ({_human_size(info.size)} > {_human_size(cfg.max_telegram_bytes)}) "
        f"and no fallback transport is available (ADB offline/unconfigured, rclone unconfigured)"
    )


def list_files(cfg: Config, folder: str = "", query: str = "", limit: int = 30) -> str:
    if not cfg.dirs:
        return "No allowed directories configured under [plugins.file_send].dirs."

    cap_limit = max(1, min(int(limit), MAX_LIST_LIMIT))
    q = (query or "").strip().lower()
    folder_filter = (folder or "").strip()

    roots = cfg.dirs
    if folder_filter:
        expanded = Path(os.path.expanduser(folder_filter)).resolve(strict=False)
        matched = [
            d for d in cfg.dirs
            if d == expanded or d.name.lower() == folder_filter.lower()
        ]
        if not matched:
            avail = ", ".join(str(d) for d in cfg.dirs)
            raise FileSendError(f"unknown folder {folder_filter!r}; allowed: {avail}")
        roots = matched

    uid = os.getuid()
    entries: list[tuple[float, int, Path]] = []
    for root in roots:
        if not root.is_dir():
            continue
        root_depth = len(root.parts)
        for cur, dirnames, filenames in os.walk(root, followlinks=False):
            cur_path = Path(cur)
            depth = len(cur_path.parts) - root_depth
            # Prune hidden directories, symlinks, and anything beyond max_depth.
            dirnames[:] = [
                d for d in dirnames
                if not d.startswith(".")
                and depth < cfg.max_depth
                and not (cur_path / d).is_symlink()
            ]
            for fname in filenames:
                if fname.startswith("."):
                    continue
                fpath = cur_path / fname
                try:
                    st = fpath.lstat()
                except OSError:
                    continue
                if not stat.S_ISREG(st.st_mode) or st.st_uid != uid or st.st_size <= 0:
                    continue
                rel = str(fpath.relative_to(root))
                if q and q not in fname.lower() and q not in rel.lower():
                    continue
                entries.append((st.st_mtime, st.st_size, fpath))

    entries.sort(key=lambda item: item[0], reverse=True)

    transports = [f"telegram (<={_human_size(cfg.max_telegram_bytes)})"]
    if cfg.adb:
        serial = _resolve_adb_serial(cfg)
        transports.append(f"adb (online: {serial})" if serial else "adb (offline)")
    if cfg.rclone and cfg.rclone_remote:
        transports.append(f"rclone ({cfg.rclone_remote})")

    header = f"Allowed dirs: {', '.join(str(d) for d in roots)} | Transports: {', '.join(transports)}"
    if not entries:
        return f"{header}\n(no matching files)"

    lines = [header]
    for mtime, size, fpath in entries[:cap_limit]:
        stamp = datetime.fromtimestamp(mtime).strftime("%Y-%m-%d %H:%M")
        tag = "telegram" if size <= cfg.max_telegram_bytes else "fallback"
        lines.append(f"- {fpath}  ({_human_size(size)}, {stamp}, {tag})")
    if len(entries) > cap_limit:
        lines.append(f"[... {len(entries) - cap_limit} more file(s); narrow with query or folder]")
    return "\n".join(lines)


def send_request(cfg: Config, path: str, method: str = "auto", caption: str = "") -> str:
    info = _inspect_file(path, cfg, read_bytes=False)
    chosen, dest_label, adb_serial = _pick_transport(info, method, cfg)
    clean_caption = " ".join((caption or "").split())[:MAX_CAPTION_LEN]

    payload = {
        "path": str(info.path),
        "name": info.name,
        "size": info.size,
        "sha256": info.sha256,
        "inode": info.inode,
        "dev": info.dev,
        "method": chosen,
        "dest_label": dest_label,
        "adb_serial": adb_serial,
        "caption": clean_caption,
    }
    summary = f"send {info.name} ({_human_size(info.size)}) via {dest_label}"
    what = t(
        en=(
            f"Send local file to your mobile?\n"
            f"File: {info.name}\n"
            f"Path: {info.path}\n"
            f"Size: {_human_size(info.size)}\n"
            f"SHA-256: {info.sha256[:12]}\n"
            f"Via: {dest_label}"
        ),
        fr=(
            f"Envoyer ce fichier local vers ton mobile ?\n"
            f"Fichier : {info.name}\n"
            f"Chemin : {info.path}\n"
            f"Taille : {_human_size(info.size)}\n"
            f"SHA-256 : {info.sha256[:12]}\n"
            f"Via : {dest_label}"
        ),
    )
    if clean_caption and chosen == "telegram":
        what += t(en=f"\nCaption: {clean_caption}", fr=f"\nLégende : {clean_caption}")

    rid = approvals.request("file", payload, summary, what)
    return approvals.sent_note("file", rid, "file_send_confirm", "send a file")


def send_confirm(cfg: Config, request_id: str, code: str) -> str:
    payload = approvals.check("file", request_id, code)
    chosen = payload["method"]
    info = _inspect_file(payload["path"], cfg, read_bytes=(chosen == "telegram"))

    if (
        info.sha256 != payload["sha256"]
        or info.size != payload["size"]
        or info.inode != payload["inode"]
        or info.dev != payload["dev"]
    ):
        raise FileSendError(
            f"file changed since approval ({info.path}); request a new approval to send it"
        )

    if chosen == "telegram":
        if info.size > cfg.max_telegram_bytes:
            raise FileSendError(
                f"file exceeds Telegram limit ({_human_size(info.size)} > {_human_size(cfg.max_telegram_bytes)})"
            )
        core.telegram_send_document(
            info.path,
            caption=payload.get("caption", ""),
            filename=info.name,
            data=info.data,
        )
        return f"Sent {info.name} ({_human_size(info.size)}, sha256={info.sha256[:12]}) to Telegram."

    if chosen == "adb":
        if not cfg.adb:
            raise FileSendError("ADB fallback is no longer configured")
        serial = payload.get("adb_serial") or ""
        if not serial:
            raise FileSendError("missing ADB serial in approval payload")
        remote_dest = f"{cfg.adb_dest}/{info.name}"
        rc, out, err = core.run(
            [cfg.adb, "-s", serial, "push", str(info.path), remote_dest],
            timeout=cfg.adb_timeout,
        )
        if rc != 0:
            detail = (err or out or f"exit {rc}").strip()
            raise FileSendError(f"adb push failed: {detail}")
        return f"Pushed {info.name} ({_human_size(info.size)}, sha256={info.sha256[:12]}) via ADB ({serial}) to {remote_dest}."

    if chosen == "rclone":
        if not cfg.rclone or not cfg.rclone_remote:
            raise FileSendError("rclone fallback is no longer configured")
        remote_dest = f"{cfg.rclone_remote}/{info.name}"
        rc, out, err = core.run(
            [cfg.rclone, "copyto", "--", str(info.path), remote_dest],
            timeout=cfg.rclone_timeout,
        )
        if rc != 0:
            detail = (err or out or f"exit {rc}").strip()
            raise FileSendError(f"rclone copyto failed: {detail}")
        return (
            f"Uploaded {info.name} ({_human_size(info.size)}, sha256={info.sha256[:12]}) "
            f"privately via rclone to {remote_dest} (no public link created)."
        )

    raise FileSendError(f"unsupported transport in approval payload: {chosen!r}")


def register(broker, options: dict) -> None:
    cfg = _parse_config(options)

    def guard(fn, *args, **kwargs) -> str:
        try:
            return fn(*args, **kwargs)
        except (FileSendError, approvals.ApprovalError, RuntimeError, OSError) as exc:
            return f"File send error: {exc}"

    # File names under ~/Downloads come from outside (any download), so listing
    # them is an untrusted read.
    @broker.tool(trust="untrusted")
    def file_list(folder: str = "", query: str = "", limit: int = 30) -> str:
        """List files in {owner}'s allowed transfer folders (metadata only: path, size, date; newest first).

        `folder`: optional folder name or path from the allowlist.
        `query`: optional case-insensitive substring filter on filename or relative path.
        Never reads file contents.
        """
        return guard(list_files, cfg, folder, query, limit)

    @broker.tool()
    def file_send_request(path: str, method: str = "auto", caption: str = "") -> str:
        """Ask {owner} to approve sending a local file from an allowed folder to their mobile.

        `path`: absolute path of a file returned by file_list.
        `method`: "auto" (Telegram up to the size limit, otherwise ADB if online else rclone),
        or explicitly "telegram", "adb", or "rclone".
        `caption`: optional short caption when sending via Telegram.
        Sends {owner} a one-time code on Telegram; when {owner} replies "file <request_id> <code>",
        call file_send_confirm.
        """
        return guard(send_request, cfg, path, method, caption)

    @broker.tool(effect="outward")
    def file_send_confirm(request_id: str, code: str) -> str:
        """Send an approved local file to {owner}'s mobile. Needs the code {owner} gave you. Never guess a code."""
        return guard(send_confirm, cfg, request_id, code)

    broker.approval_kind("file", "file_send_confirm")
