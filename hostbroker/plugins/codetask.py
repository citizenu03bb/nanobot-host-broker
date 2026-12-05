"""Code tasks: `codex exec` in a git worktree, approved with a one-time code.

code_task_request sends the owner a one-time code on Telegram with the repo
and the task. code_task_run needs that code; it creates a worktree on a new
branch `<agent>/<id>` from the repo's HEAD and runs `codex exec -s
workspace-write` there in the background. When Codex exits, code_task_status
commits whatever changed on that branch. Nothing is ever pushed or merged: the
owner reviews the branch and merges it.

Repos must be listed in <config_dir>/code-repos.json (name → path), which only
the owner edits. Options ([plugins.codetask]): codex, the path of the codex
command (default ~/.local/bin/codex, else the one on PATH); timeout_minutes
(default 45).
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import time
from pathlib import Path

from hostbroker import approvals, core
from hostbroker.core import fill, settings, t

ID_RE = re.compile(r"^[0-9a-f]{8}$")
TASK_SUFFIX = ("\n\nWork only inside the current directory, a git worktree on its own branch. "
               "Do not commit, push, or change git configuration: the changes are committed for "
               "review after you finish. End with a short summary of what you changed and what "
               "you could not do or verify.")


class CodeTaskError(ValueError):
    pass


def _repos_file() -> Path:
    return settings.config_dir / "code-repos.json"


def _runs_file() -> Path:
    return settings.state_dir / "code-runs.json"


def _git(repo: Path, *args: str, timeout: int = 60) -> str:
    p = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True,
                       timeout=timeout, stdin=subprocess.DEVNULL)
    if p.returncode != 0:
        raise CodeTaskError(f"git {args[0]} failed: {p.stderr.strip()[:400]}")
    return p.stdout


def repos() -> dict[str, Path]:
    raw = core.read_json(_repos_file(), {})
    return {k: Path(os.path.expanduser(v)) for k, v in raw.items()}


def request(repo: str, task: str) -> str:
    known = repos()
    if not known:
        raise CodeTaskError(fill(f"no repo is allowed yet: {{owner}} lists them in {_repos_file()}"))
    if repo not in known:
        raise CodeTaskError(f"repo not allowed; allowed: {', '.join(sorted(known))}")
    if not (known[repo] / ".git").exists():
        raise CodeTaskError(f"{known[repo]} is not a git repository")
    task = task.strip()
    if len(task) < 30:
        raise CodeTaskError("task too short: say what to change, where, and how to check it")
    if len(task) > 6000:
        raise CodeTaskError("task too long (6000 characters at most)")
    excerpt = task if len(task) <= 700 else task[:700] + "…"
    what = fill(t(
        en=f"{{agent}} wants to run Codex on {repo} (new branch, nothing is pushed or merged).",
        fr=f"{{agent}} veut lancer Codex sur {repo} (nouvelle branche, rien n'est poussé ni fusionné)."))
    what += t(en="\n\nTask: ", fr="\n\nTâche : ") + excerpt
    try:
        rid = approvals.request("code", {"repo": repo, "task": task}, f"{repo}: {task[:200]}", what)
    except approvals.ApprovalError as exc:
        raise CodeTaskError(str(exc)) from exc
    return approvals.sent_note("code", rid, "code_task_run", "run the task")


def _alive(pid: int) -> bool:
    try:
        return b"codex" in Path(f"/proc/{pid}/cmdline").read_bytes()
    except OSError:
        return False


def run(request_id: str, code: str, codex: Path, timeout_s: int) -> str:
    runs = core.read_json(_runs_file(), {})
    for rid, info in runs.items():
        if info.get("state") == "running" and _alive(info.get("pid", -1)):
            raise CodeTaskError(f"a code task is already running ({rid}); wait for it")
    try:
        req = approvals.check("code", request_id, code)  # one-time code
    except approvals.ApprovalError as exc:
        raise CodeTaskError(str(exc)) from exc
    if req["repo"] not in repos():
        raise CodeTaskError("repo no longer allowed")

    repo = repos()[req["repo"]]
    branch = f"{settings.agent}/{request_id}"
    worktrees = settings.state_dir / "worktrees"
    wt = worktrees / f"{req['repo']}-{request_id}"
    worktrees.mkdir(parents=True, exist_ok=True, mode=0o700)
    base = _git(repo, "rev-parse", "HEAD").strip()
    _git(repo, "worktree", "add", "-b", branch, str(wt), base)
    meta = settings.state_dir / "code-logs" / request_id
    meta.mkdir(parents=True, exist_ok=True, mode=0o700)
    argv = ["timeout", str(timeout_s), str(codex), "exec",
            "-s", "workspace-write", "-C", str(wt), "-o", str(meta / "last-message.md"),
            req["task"] + TASK_SUFFIX]
    with open(meta / "codex.log", "w") as log:
        proc = subprocess.Popen(argv, cwd=str(wt), stdin=subprocess.DEVNULL, stdout=log,
                                stderr=subprocess.STDOUT, start_new_session=True)
    runs[request_id] = {"pid": proc.pid, "repo": req["repo"], "repo_path": str(repo),
                        "branch": branch, "worktree": str(wt), "base": base,
                        "started": time.time(), "state": "running", "task": req["task"][:300]}
    core.write_json(_runs_file(), runs)
    return (f"run_id={request_id} started on branch {branch}. Check code_task_status in a few "
            f"minutes (a task can take up to {timeout_s // 60} minutes).")


def status(run_id: str) -> str:
    if not ID_RE.fullmatch(run_id or ""):
        raise CodeTaskError("unknown run_id")
    runs = core.read_json(_runs_file(), {})
    info = runs.get(run_id)
    if not info:
        raise CodeTaskError("unknown run_id")
    meta = settings.state_dir / "code-logs" / run_id
    wt = Path(info["worktree"])
    if info["state"] == "running":
        if _alive(info["pid"]):
            mins = int((time.time() - info["started"]) / 60)
            return f"running for {mins} min on {info['branch']}"
        changed = _git(wt, "status", "--porcelain").strip()
        if changed:
            _git(wt, "add", "-A")
            _git(wt, "-c", f"user.name={settings.agent} (codex)", "-c",
                 f"user.email={settings.agent}@localhost",
                 "commit", "-q", "-m", f"{settings.agent} code task {run_id}\n\n{info['task']}")
        info["state"] = "done"
        info["finished"] = time.time()
        core.write_json(_runs_file(), runs)
    stat = _git(wt, "diff", "--stat", f"{info['base']}..HEAD").strip() or "(no change)"
    try:
        last = (meta / "last-message.md").read_text().strip()
    except OSError:
        log = (meta / "codex.log").read_text(errors="replace") if (meta / "codex.log").exists() else ""
        last = "(no final message; end of log)\n" + log[-1500:]
    repo = info["repo_path"]
    return "\n".join([
        f"done: branch {info['branch']} in {repo} (not pushed, not merged)",
        "", "Files changed:", stat, "", "Codex summary:", last[:4000], "",
        fill("For {owner} to review and merge on the host:"),
        f"  git -C {repo} diff HEAD...{info['branch']}",
        f"  git -C {repo} merge {info['branch']}",
        f"  git -C {repo} worktree remove {wt} && git -C {repo} branch -D {info['branch']}",
    ])


def _default_codex() -> Path:
    local = Path.home() / ".local" / "bin" / "codex"
    found = shutil.which("codex")
    return local if local.exists() or not found else Path(found)


def register(broker, options: dict) -> None:
    codex = Path(os.path.expanduser(options["codex"])) if "codex" in options else None
    timeout_s = int(options.get("timeout_minutes", 45)) * 60

    def guard(fn, *args) -> str:
        try:
            return fn(*args)
        except (CodeTaskError, OSError, subprocess.SubprocessError) as exc:
            return f"code task error: {exc}"

    @broker.tool()
    def code_task_repos() -> str:
        """List the repos a code task may run on (name → path)."""
        return "\n".join(f"{k} → {v}" for k, v in sorted(repos().items())) or "(no repo allowed)"

    @broker.tool()
    def code_task_request(repo: str, task: str) -> str:
        """Ask {owner} to approve a coding task for Codex on one of their repos (see code_task_repos).

        Codex works in a separate git worktree on a new branch; nothing is pushed or
        merged. task must be self-contained: what to change, where, and how to check
        it. Sends {owner} a one-time code on Telegram; when {owner} gives it in the
        chat, call code_task_run. Never guess a code. Only when {owner} asked for the change.
        Codex can change only files inside that repo: if the change belongs elsewhere
        (another repo, a config file outside any repo), tell {owner} instead of starting.
        """
        return guard(request, repo, task)

    @broker.tool()
    def code_task_run(request_id: str, code: str) -> str:
        """Start an approved code task in the background. Needs the code {owner} gave you."""
        return guard(run, request_id, code, codex or _default_codex(), timeout_s)

    @broker.tool()
    def code_task_status(run_id: str) -> str:
        """Report a code task: still running, or the branch, files changed, Codex's summary and how {owner} merges it."""
        return guard(status, run_id)

    broker.approval_kind("code", "code_task_run")
