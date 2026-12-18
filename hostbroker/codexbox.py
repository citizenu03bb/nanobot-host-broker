"""Run `codex exec` for a code task inside bwrap.

Codex's own Linux sandbox reads the whole home directory (the broker state with
pending approvals, ~/.nanobot/config.json and every other token), and its
permission profiles cannot reopen a directory under a denied one: on Linux the
denied directory becomes an empty mode-000 tmpfs. Its sandbox does not start
nested inside bwrap on Ubuntu 24.04 (AppArmor denies the inner user namespace).
So Codex runs with its sandbox off and this bwrap is the boundary, as in quorum.

Inside: a read-only /, homes and runtime dirs hidden, the worktree read-write,
the repository's git dir read-only, the toolchains read-only, and a disposable
CODEX_HOME holding a copy of the Codex login and a few model settings. The
network stays shared: Codex must reach its API, so its commands can too. What
they can reach is the worktree, the repository history and that OpenAI token.

The final message is written inside the stage and copied out without following
links. A refreshed token goes back to the host only for the same account.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import shutil
import stat
import subprocess
import tempfile
from pathlib import Path

HIDDEN = ("/home", "/root", "/run", "/tmp", "/var/tmp", "/var/log", "/var/mail", "/var/spool",
          "/var/crash", "/var/snap", "/var/lib/snapd", "/srv", "/media", "/mnt", "/opt/containerd")
# Read-only toolchains under $HOME. Never a directory holding credentials
# (~/.cargo has credentials.toml, ~/.config and ~/.local/share hold tokens).
TOOLCHAINS = ("~/.local/bin", "~/.local/lib", "~/.local/opt", "~/.local/share/uv", "~/.npm-global",
              "~/.nvm", "~/.cargo/bin", "~/.rustup", "~/.bun/bin", "~/go", "~/.deno/bin", "~/.pyenv")
CONFIG_KEYS = ("model", "model_reasoning_effort", "model_reasoning_summary", "model_verbosity",
               "service_tier", "personality")
INNER_HOME = "/tmp/codex-home"
LAST = "last-message.md"
MAX_MESSAGE = 1 << 20


class BoxError(ValueError):
    pass


def _codex_home() -> Path:
    return Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")


def _under(path: Path, root: Path) -> bool:
    return path == root or root in path.parents


def _write_private(path: Path, data: bytes) -> None:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "wb") as handle:
        handle.write(data)


def _jwt_claims(token) -> dict:
    """Unverified payload, only to compare identities: the provider rejects a forged token."""
    if not isinstance(token, str) or token.count(".") != 2:
        return {}
    payload = token.split(".")[1]
    try:
        claims = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
    except (ValueError, TypeError):
        return {}
    return claims if isinstance(claims, dict) else {}


def _identity(auth) -> tuple | None:
    tokens = auth.get("tokens") if isinstance(auth, dict) else None
    if not isinstance(tokens, dict) or not tokens.get("account_id"):
        return None
    ids = []
    for name in ("id_token", "access_token"):
        claims = _jwt_claims(tokens.get(name))
        openai = claims.get("https://api.openai.com/auth")
        account = openai.get("chatgpt_account_id") if isinstance(openai, dict) else None
        if not claims.get("sub") or not account:
            return None
        ids.append((claims["sub"], account))
    return (auth.get("auth_mode"), auth.get("OPENAI_API_KEY"), tokens["account_id"], *ids)


def stage(stage_dir: Path) -> None:
    """Create the disposable CODEX_HOME: the login and a few model settings, nothing else."""
    real = _codex_home()
    stage_dir.mkdir(mode=0o700)
    try:
        host = (real / "auth.json").read_bytes()
    except OSError as exc:
        raise BoxError("no Codex login on the host (codex login)") from exc
    _write_private(stage_dir / "auth.json", host)
    (stage_dir.parent / "auth.sha256").write_text(hashlib.sha256(host).hexdigest())
    kept = []
    try:
        lines = (real / "config.toml").read_text(encoding="utf-8").splitlines()
    except OSError:
        lines = []
    for line in lines:
        if line.lstrip().startswith("["):
            break  # tables: MCP servers, plugins, hooks, projects, profiles
        key = line.split("=", 1)[0].strip()
        if key in CONFIG_KEYS and "\n" not in line:
            kept.append(line)
    _write_private(stage_dir / "config.toml", ("\n".join(kept) + "\n").encode())


def _bindable(path: Path, protected: list[Path]) -> bool:
    return not any(_under(p, path) for p in protected)


def argv(codex: Path, worktree: Path, stage_dir: Path, prompt: str, *, bwrap: str = "bwrap") -> list[str]:
    """The bwrap + codex exec command line. `worktree` must be a linked git worktree."""
    home = Path.home().resolve()
    wt = worktree.resolve()
    gitfile = wt / ".git"
    if not gitfile.is_file() or gitfile.is_symlink():
        raise BoxError("worktree has no .git file")
    probe = subprocess.run(["git", "-C", str(wt), "rev-parse", "--path-format=absolute", "--git-common-dir"],
                           capture_output=True, text=True, timeout=60, stdin=subprocess.DEVNULL)
    common = Path(probe.stdout.strip() or ".")
    if not common.is_absolute() or not (common / "objects").is_dir():
        raise BoxError("cannot locate the repository's git dir")
    exe = codex.resolve()
    protected = [home, _codex_home().resolve(), wt.parent, stage_dir.parent, common.parent]
    # A release dir (…/<version>/bin/codex) or the npm package; else the binary alone.
    install = exe.parent.parent if exe.parent.name == "bin" else exe.parent
    if not _bindable(install, protected):
        install = exe

    cmd = [bwrap, "--new-session", "--die-with-parent", "--unshare-pid", "--unshare-ipc",
           "--unshare-uts", "--unshare-cgroup-try", "--ro-bind", "/", "/", "--dev", "/dev", "--proc", "/proc"]
    for hidden in HIDDEN:
        if Path(hidden).is_dir() and not Path(hidden).is_symlink():
            cmd += ["--tmpfs", hidden]
    resolv = Path("/etc/resolv.conf").resolve()
    if resolv.is_file() and any(_under(resolv, Path(h)) for h in HIDDEN):
        cmd += ["--ro-bind", str(resolv), str(resolv)]
    for entry in TOOLCHAINS:
        path = Path(os.path.expanduser(entry))
        if path.is_dir() and not path.is_symlink() and _bindable(path, protected[1:]):
            cmd += ["--ro-bind", str(path), str(path)]
    if _under(install, home):
        cmd += ["--ro-bind", str(install), str(install)]
    cmd += ["--ro-bind", str(common), str(common),
            "--bind", str(wt), str(wt),
            "--ro-bind", str(gitfile), str(gitfile),
            "--bind", str(stage_dir), INNER_HOME,
            "--setenv", "CODEX_HOME", INNER_HOME, "--setenv", "HOME", str(home),
            "--setenv", "GIT_OPTIONAL_LOCKS", "0", "--setenv", "TMPDIR", "/tmp",
            "--chdir", str(wt), "--",
            str(exe), "exec", "-s", "danger-full-access", "-C", str(wt),
            "-o", f"{INNER_HOME}/{LAST}", prompt]
    return cmd


def env() -> dict:
    """The environment Codex starts with: no tokens from the broker's own environment."""
    keep = ("PATH", "LANG", "LC_ALL", "TERM", "USER", "LOGNAME", "SHELL", "TZ")
    out = {k: os.environ[k] for k in keep if k in os.environ}
    out.setdefault("PATH", "/usr/local/bin:/usr/bin:/bin")
    return out


def harvest(stage_dir: Path, dest: Path) -> None:
    """Copy the final message out without following links, write back a refreshed
    login for the same account, then delete the stage. Safe to call twice."""
    if not stage_dir.is_dir() or stage_dir.is_symlink():
        return
    try:
        fd = os.open(stage_dir / LAST, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as handle:
            if stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
                data = handle.read(MAX_MESSAGE)
                if not dest.exists():
                    _write_private(dest, data)
    except OSError:
        pass
    try:
        _write_back(stage_dir)
    finally:
        shutil.rmtree(stage_dir, ignore_errors=True)


def _write_back(stage_dir: Path) -> None:
    """Return a token Codex refreshed inside the box, only if the host file is
    unchanged since staging and the new token is for the same account, so a task
    cannot swap in another account's login for later unsandboxed sessions."""
    host = _codex_home() / "auth.json"
    try:
        fd = os.open(stage_dir / "auth.json", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as handle:
            new = json.loads(handle.read(MAX_MESSAGE))
        host_bytes = host.read_bytes()
        expected = (stage_dir.parent / "auth.sha256").read_text().strip()
        old = json.loads(host_bytes)
    except (OSError, ValueError):
        return
    if hashlib.sha256(host_bytes).hexdigest() != expected or new == old:
        return
    identity = _identity(old)
    if identity is None or _identity(new) != identity:
        return
    fd, tmp = tempfile.mkstemp(prefix=".auth.json.", dir=host.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(new, handle, indent=2)
        os.chmod(tmp, 0o600)
        os.replace(tmp, host)
    except OSError:
        Path(tmp).unlink(missing_ok=True)
