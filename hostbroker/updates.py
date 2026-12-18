"""Updates of the Python distributions that provide broker plugins.

Standard library only: host checks can run it outside the broker
(``python -m hostbroker.updates --check``), and the ``extensions`` plugin uses
it for ``extension_update_check`` / ``extension_update_request`` /
``extension_update_apply``.

Model:

- A plugin distribution is any installed distribution with an entry point in
  the ``hostbroker.plugins`` group. Its source is a *local git repository*: the
  repo of an editable install, or the ``git+file://`` URL a pinned install was
  made from. Nothing is ever looked up on a package index by name: a name on
  PyPI can belong to someone else.
- The update candidate is the tip of the repo's ``origin`` default branch (what
  was published), fetched over https for GitHub remotes. Only a descendant of
  the installed commit is offered as an update; an explicit older published
  commit is a rollback.
- Installing pins the distribution to one commit, non-editable:
  ``pip install --no-deps --force-reinstall "<dist> @ git+file://<repo>@<sha>"``.
  ``--no-deps`` keeps pip from resolving anything by name; ``pip check`` must
  not get worse, or the previous install is restored.
"""

from __future__ import annotations

import argparse
import configparser
import glob
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from urllib.parse import unquote, urlparse

GROUP = "hostbroker.plugins"
CORE_DIST = "nanobot-host-broker"
SHA_RE = re.compile(r"^[0-9a-f]{40}$")
_GITHUB_SSH = re.compile(r"^(?:ssh://)?git@github\.com[:/](?P<path>[\w.-]+/[\w.-]+?)(?:\.git)?/?$")


def _norm(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def _git(repo: Path, *args: str, timeout: int = 30) -> tuple[int, str, str]:
    env = {k: v for k, v in os.environ.items() if k in ("HOME", "PATH", "LANG", "USER", "LOGNAME")}
    env.update(GIT_TERMINAL_PROMPT="0", GIT_ASKPASS="/bin/false", LC_ALL="C")
    try:
        p = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True,
                           timeout=timeout, env=env, stdin=subprocess.DEVNULL)
        return p.returncode, p.stdout.strip(), p.stderr.strip()
    except subprocess.TimeoutExpired:
        return 124, "", f"git {args[0]} timed out after {timeout}s"
    except OSError as exc:
        return 127, "", str(exc)


# --------------------------------------------------------------------------- discovery

def site_dirs(prefix: str | Path | None = None) -> list[Path]:
    """site-packages of a venv (default: the running interpreter's)."""
    root = Path(prefix) if prefix else Path(sys.prefix)
    return [Path(p) for p in sorted(glob.glob(str(root / "lib" / "python3*" / "site-packages")))]


def _read_metadata(dist_info: Path) -> tuple[str, str]:
    name = version = ""
    try:
        for line in (dist_info / "METADATA").read_text(errors="replace").splitlines():
            if not line.strip():
                break
            if line.startswith("Name:"):
                name = line.split(":", 1)[1].strip()
            elif line.startswith("Version:"):
                version = line.split(":", 1)[1].strip()
    except OSError:
        pass
    return name, version


def _entry_points(dist_info: Path) -> list[str]:
    f = dist_info / "entry_points.txt"
    if not f.is_file():
        return []
    cp = configparser.ConfigParser(delimiters=("=",), interpolation=None)
    cp.optionxform = str
    try:
        cp.read_string(f.read_text())
    except (configparser.Error, OSError):
        return []
    return sorted(cp.options(GROUP)) if cp.has_section(GROUP) else []


def _source(dist_info: Path) -> dict:
    """kind (editable / vcs / other), local repo path, installed commit."""
    try:
        du = json.loads((dist_info / "direct_url.json").read_text())
    except (OSError, ValueError):
        return {"kind": "index", "repo": None, "commit": None, "url": None}
    url = du.get("url", "")
    parsed = urlparse(url)
    path = Path(unquote(parsed.path)) if parsed.scheme == "file" else None
    if (du.get("dir_info") or {}).get("editable"):
        return {"kind": "editable", "repo": path, "commit": None, "url": url}
    vcs = du.get("vcs_info") or {}
    if vcs.get("vcs") == "git":
        return {"kind": "vcs", "repo": path, "commit": vcs.get("commit_id"), "url": url}
    return {"kind": "other", "repo": path, "commit": None, "url": url}


def installed(prefix: str | Path | None = None) -> list[dict]:
    """Every distribution with a hostbroker.plugins entry point, plus the core."""
    out = []
    for sp in site_dirs(prefix):
        for dist_info in sorted(sp.glob("*.dist-info")):
            name, version = _read_metadata(dist_info)
            plugins = _entry_points(dist_info)
            core = _norm(name) == CORE_DIST
            if not plugins and not core:
                continue
            entry = {"dist": name, "version": version, "plugins": plugins, "core": core,
                     "dist_info": str(dist_info), **_source(dist_info)}
            if entry["kind"] == "editable" and entry["repo"]:
                rc, head, _ = _git(entry["repo"], "rev-parse", "HEAD")
                entry["commit"] = head if rc == 0 else None
            entry["repo"] = str(entry["repo"]) if entry["repo"] else None
            out.append(entry)
    return out


def find(name: str, prefix: str | Path | None = None) -> dict | None:
    """A distribution by its name or by one of its plugin names."""
    for e in installed(prefix):
        if _norm(e["dist"]) == _norm(name) or name in e["plugins"]:
            return e
    return None


# --------------------------------------------------------------------------- upstream

def upstream_url(repo: Path) -> str | None:
    rc, url, _ = _git(repo, "remote", "get-url", "origin")
    if rc != 0 or not url:
        return None
    m = _GITHUB_SSH.match(url)
    return f"https://github.com/{m.group('path')}.git" if m else url


def fetch_upstream(repo: Path) -> tuple[str | None, str]:
    """Fetch origin's default branch over https when possible; return its sha."""
    url = upstream_url(repo)
    if not url:
        return None, "no origin remote"
    rc, _, err = _git(repo, "fetch", "--quiet", "--no-tags", url, "HEAD", timeout=60)
    if rc != 0:
        return None, f"git fetch failed: {err[-200:]}"
    rc, sha, err = _git(repo, "rev-parse", "FETCH_HEAD")
    return (sha, "") if rc == 0 and SHA_RE.match(sha) else (None, err or "no FETCH_HEAD")


def is_ancestor(repo: Path, old: str, new: str) -> bool:
    return _git(repo, "merge-base", "--is-ancestor", old, new)[0] == 0


def describe(repo: Path, sha: str) -> str:
    rc, out, _ = _git(repo, "describe", "--tags", "--always", sha)
    return out if rc == 0 else sha[:7]


def status(entry: dict, *, fetch: bool = True) -> dict:
    """Installed vs published; no commit text (that goes only to the owner)."""
    st = {k: entry[k] for k in ("dist", "version", "plugins", "core", "kind", "repo", "commit")}
    repo = Path(entry["repo"]) if entry.get("repo") else None
    if repo is None or not (repo / ".git").exists():
        st["state"] = "no-local-repo"
        return st
    if entry["kind"] == "editable":
        rc, branch, _ = _git(repo, "rev-parse", "--abbrev-ref", "HEAD")
        st["branch"] = branch if rc == 0 else "?"
        st["dirty"] = bool(_git(repo, "status", "--porcelain", "--untracked-files=no")[1])
    if not fetch:
        st["state"] = "unchecked"
        return st
    up, err = fetch_upstream(repo)
    if not up:
        st["state"], st["error"] = "fetch-failed", err
        return st
    st["upstream"] = up
    st["upstream_describe"] = describe(repo, up)
    cur = entry.get("commit")
    if not cur:
        st["state"] = "unknown-commit"
    elif cur == up:
        st["state"] = "current"
    elif is_ancestor(repo, cur, up):
        st["state"] = "update-available"
        st["behind"] = int(_git(repo, "rev-list", "--count", f"{cur}..{up}")[1] or 0)
    elif is_ancestor(repo, up, cur):
        st["state"] = "ahead-of-origin"  # installed commits not published yet
    else:
        st["state"] = "diverged"
    return st


def change_summary(repo: Path, old: str, new: str, *, max_log: int = 10) -> dict:
    """For the approval card (owner's eyes): log, diffstat, flags."""
    _, log, _ = _git(repo, "log", "--oneline", "--no-decorate", f"-{max_log}", f"{old}..{new}")
    _, stat, _ = _git(repo, "diff", "--shortstat", old, new)
    _, names, _ = _git(repo, "diff", "--name-only", old, new)
    files = names.splitlines()
    return {
        "log": log,
        "shortstat": stat,
        "deps_changed": any(Path(f).name in ("pyproject.toml", "setup.py", "setup.cfg",
                                             "requirements.txt") for f in files),
        "plugin_changed": any("hostbroker" in f for f in files),
        "files": len(files),
    }


# --------------------------------------------------------------------------- install

def pip_install(python: str, dist: str, repo: str, sha: str | None, *, editable: bool = False,
                timeout: int = 600) -> tuple[int, str]:
    if editable:
        spec = ["-e", repo]
    else:
        if not sha or not SHA_RE.match(sha):
            return 2, f"refusing to install {dist}: {sha!r} is not a full commit sha"
        spec = [f"{dist} @ git+file://{repo}@{sha}"]
    argv = [python, "-m", "pip", "install", "--disable-pip-version-check", "--no-input",
            "--no-deps", "--force-reinstall", *spec]
    try:
        p = subprocess.run(argv, capture_output=True, text=True, timeout=timeout,
                           stdin=subprocess.DEVNULL)
        return p.returncode, (p.stdout + p.stderr)[-1500:]
    except subprocess.TimeoutExpired:
        return 124, f"pip timed out after {timeout}s"


def pip_check(python: str) -> set[str]:
    p = subprocess.run([python, "-m", "pip", "check", "--disable-pip-version-check"],
                       capture_output=True, text=True, timeout=120, stdin=subprocess.DEVNULL)
    return set() if p.returncode == 0 else {l for l in p.stdout.splitlines() if l.strip()}


# --------------------------------------------------------------------------- host check

def check_lines(prefix: str | Path | None, state_dir: Path, *, fetch: bool,
                gateway_started: float | None = None) -> list[str]:
    """One line per thing the owner should know; used by host checks."""
    lines = []
    notified_file = state_dir / "plugin-updates-notified.json"
    try:
        notified = json.loads(notified_file.read_text())
    except (OSError, ValueError):
        notified = {}
    for e in installed(prefix):
        label = f"{', '.join(e['plugins'])} ({e['dist']})" if e["plugins"] else e["dist"]
        if gateway_started and os.path.getmtime(e["dist_info"]) > gateway_started:
            lines.append(f"Broker plugin {label} was reinstalled after the gateway started: "
                         "restart it with the gateway_restart tool")
        if e["kind"] == "editable" and not e["core"]:
            st = status(e, fetch=False)
            lines.append(
                f"Broker plugin {label} runs editable from {e['repo']} (branch {st.get('branch', '?')}"
                f"{', uncommitted changes' if st.get('dirty') else ''}): an edit or branch switch there "
                f"changes the live broker. Pin it: python -m hostbroker.updates --pin {e['dist']}")
            continue
        if not fetch:
            continue
        st = status(e, fetch=True)
        if st["state"] == "update-available":
            if notified.get(e["dist"]) == st["upstream"]:
                continue
            notified[e["dist"]] = st["upstream"]
            how = ("update the core by hand (git pull, then restart the gateway)" if e["core"]
                   else f"ask nanobot to run extension_update_request(\"{e['plugins'][0]}\")")
            lines.append(f"Broker plugin {label}: {st['behind']} new commit(s) published "
                         f"(installed {e['commit'][:7]}, origin {st['upstream_describe']}): {how}")
        elif st["state"] in ("diverged", "fetch-failed", "no-local-repo") and not e["core"]:
            lines.append(f"Broker plugin {label}: cannot follow its updates ({st['state']}"
                         f"{': ' + st['error'] if st.get('error') else ''})")
    try:
        state_dir.mkdir(parents=True, exist_ok=True)
        notified_file.write_text(json.dumps(notified, indent=1, sort_keys=True))
    except OSError:
        pass
    return lines


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m hostbroker.updates", description=__doc__.splitlines()[0])
    ap.add_argument("--prefix", help="venv whose plugins to inspect (default: this interpreter's)")
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--list", action="store_true", help="JSON status of every plugin distribution")
    g.add_argument("--check", action="store_true", help="alert lines for host checks")
    g.add_argument("--pin", metavar="DIST", help="install DIST pinned to the tip published on its origin")
    ap.add_argument("--no-fetch", action="store_true", help="do not contact origin")
    ap.add_argument("--state-dir", default=str(Path(os.environ.get("XDG_CACHE_HOME")
                                                     or Path.home() / ".cache") / "hostbroker-updates"))
    ap.add_argument("--gateway-started", type=float, help="epoch seconds the gateway started")
    a = ap.parse_args(argv)
    if a.list:
        print(json.dumps([status(e, fetch=not a.no_fetch) for e in installed(a.prefix)], indent=2))
        return 0
    if a.check:
        for line in check_lines(a.prefix, Path(a.state_dir), fetch=not a.no_fetch,
                                gateway_started=a.gateway_started):
            print(line)
        return 0
    e = find(a.pin, a.prefix)
    if e is None or not e.get("repo"):
        print(f"{a.pin}: not an installed plugin distribution with a local repo", file=sys.stderr)
        return 1
    repo = Path(e["repo"])
    sha, err = fetch_upstream(repo)
    if not sha:
        print(f"{e['dist']}: cannot read origin ({err})", file=sys.stderr)
        return 1
    head = _git(repo, "rev-parse", "HEAD")[1]
    if head != sha:
        print(f"note: {repo} HEAD is {head[:12]}; pinning the published origin tip instead")
    python = str(Path(a.prefix) / "bin" / "python") if a.prefix else sys.executable
    rc, out = pip_install(python, e["dist"], str(repo), sha)
    print(out)
    if rc == 0:
        print(f"{e['dist']} pinned to {describe(repo, sha)} ({sha[:12]}); restart the gateway")
    return rc


if __name__ == "__main__":
    sys.exit(main())
