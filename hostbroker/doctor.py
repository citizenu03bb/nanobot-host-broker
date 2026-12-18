"""python -m hostbroker doctor --config FILE [--json] [--offline] [--nanobot-dir DIR]

Checks that the broker can work: the sandbox, nanobot's config, Telegram,
the turn-context patch, and each loaded plugin's prerequisites. Every check
gives ok, warn or fail, and a failure comes with the command that fixes it.
The same checks back the read-only MCP tool broker_doctor.

Exit code: 0 all ok, 1 at least one failure, 2 warnings only.
Never prints a secret: no token, no full chat id, no env file content.
"""

from __future__ import annotations

import argparse
import importlib.metadata
import json
import os
import shutil
import stat
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

from hostbroker.core import env_file_values, read_json, run, settings

OK, WARN, FAIL = "ok", "warn", "fail"

# A Google refresh token of an OAuth app in "Testing" mode stops working 7 days
# after consent; warn a day before.
GOOGLE_TESTING_WARN_S = 6 * 86400

BWRAP_PROBE = ["--ro-bind", "/usr", "/usr", "--symlink", "usr/lib", "/lib",
               "--symlink", "usr/lib64", "/lib64", "--symlink", "usr/bin", "/bin",
               "--unshare-all", "--die-with-parent", "/bin/true"]


def check(name: str, status: str, detail: str, hint: str = "") -> dict:
    return {"name": name, "status": status, "detail": detail, "hint": hint}


def _mask(chat_id: str) -> str:
    return chat_id[:2] + "…" + chat_id[-2:] if len(chat_id) > 4 else "…"


# ---------------------------------------------------------------- system

def check_system() -> list[dict]:
    bwrap = shutil.which("bwrap")
    if not bwrap:
        return [check("system: bwrap", FAIL, "bwrap is not installed",
                      "sudo apt install bubblewrap   (dnf/pacman/zypper: bubblewrap)")]
    code, _, err = run([bwrap, *BWRAP_PROBE], timeout=10)
    if code == 0:
        return [check("system: bwrap", OK, f"{bwrap} runs a sandbox")]
    hint = "run `bwrap --unshare-all --ro-bind / / true` to see the error"
    try:
        restricted = Path("/proc/sys/kernel/apparmor_restrict_unprivileged_userns").read_text().strip() == "1"
    except OSError:
        restricted = False
    if restricted:
        hint = ("AppArmor blocks unprivileged user namespaces "
                "(kernel.apparmor_restrict_unprivileged_userns = 1): install the AppArmor profile "
                "for /usr/bin/bwrap (Ubuntu: /etc/apparmor.d/bwrap, from the apparmor package)")
    return [check("system: bwrap", FAIL, f"bwrap is installed but cannot start a sandbox: {err.strip()[:200]}",
                  hint)]


# ---------------------------------------------------------------- nanobot

def _find_server(servers: dict, config_path: Path | None) -> tuple[str, dict, bool] | None:
    """Return (name, entry, verified): the mcpServers entry that starts this broker.

    verified: its args name this config file. An entry found only by its name
    (a custom launcher script) is returned unverified.
    """
    real = str(config_path.resolve()) if config_path else None
    for name, entry in servers.items():
        args = [str(a) for a in entry.get("args") or [] if isinstance(a, (str, os.PathLike))]
        for arg in args:
            try:
                if real and str(Path(os.path.expanduser(arg)).resolve()) == real:
                    return name, entry, True
            except OSError:
                continue
    entry = servers.get(settings.server_name)
    if isinstance(entry, dict):
        return settings.server_name, entry, False
    return None


def check_nanobot(nanobot_dir: Path, tool_meta: dict, config_path: Path | None) -> list[dict]:
    from hostbroker.loader import ConfigError, _safe

    cfg_file = nanobot_dir / "config.json"
    try:
        cfg = json.loads(cfg_file.read_text())
    except OSError as exc:
        return [check("nanobot: config.json", FAIL, f"cannot read {cfg_file}: {exc.strerror or exc}",
                      "pass --nanobot-dir if nanobot keeps its config elsewhere")]
    except ValueError as exc:
        return [check("nanobot: config.json", FAIL, f"{cfg_file} is not valid JSON: {exc}")]
    out: list[dict] = []
    tools = cfg.get("tools") or {}
    exec_cfg = tools.get("exec") or {}
    sandbox = exec_cfg.get("sandbox")
    if sandbox == "bwrap":
        out.append(check("nanobot: sandbox", OK, 'tools.exec.sandbox is "bwrap"'))
    else:
        out.append(check("nanobot: sandbox", FAIL, f"tools.exec.sandbox is {sandbox!r}, not \"bwrap\": "
                         "the agent's shell can reach the whole machine",
                         f'set "tools": {{"exec": {{"sandbox": "bwrap"}}}} in {cfg_file}'))
    if tools.get("restrictToWorkspace") is True:
        out.append(check("nanobot: workspace", OK, "tools.restrictToWorkspace is true"))
    else:
        out.append(check("nanobot: workspace", FAIL, "tools.restrictToWorkspace is not true",
                         f'set "tools": {{"restrictToWorkspace": true}} in {cfg_file}'))
    launcher = exec_cfg.get("sandboxLauncher")
    if launcher:
        path = Path(os.path.expanduser(launcher))
        if not (path.is_file() and os.access(path, os.X_OK)):
            out.append(check("nanobot: sandbox launcher", FAIL, f"{path} is missing or not executable",
                             "install it (see examples/nanobot-bwrap) or remove tools.exec.sandboxLauncher"))
        else:
            try:
                _safe(path, settings.untrusted_paths, "sandbox launcher")
                out.append(check("nanobot: sandbox launcher", OK, str(path)))
            except ConfigError as exc:
                out.append(check("nanobot: sandbox launcher", FAIL, str(exc),
                                 f"sudo install -o root -g root -m 0755 {path} {path}"))

    servers = tools.get("mcpServers") or {}
    found = _find_server(servers, config_path)
    if found is None:
        from hostbroker.init_cmd import build_mcp_snippet
        snippet = build_mcp_snippet(config_path) if config_path else {}
        out.append(check("nanobot: MCP server", FAIL,
                         f"no entry in tools.mcpServers of {cfg_file} starts this broker",
                         "add under tools.mcpServers: "
                         + json.dumps(snippet.get("tools", {}).get("mcpServers", {}))))
        return out
    name, entry, verified = found
    command = entry.get("command") or ""
    cmd_path = Path(os.path.expanduser(command)) if command else None
    if not cmd_path or not (cmd_path.is_file() and os.access(cmd_path, os.X_OK)):
        out.append(check("nanobot: MCP server", FAIL, f"tools.mcpServers.{name}.command {command!r} "
                         "is not an executable file",
                         f"use the Python of nanobot's venv: {sys.executable}"))
    elif verified:
        out.append(check("nanobot: MCP server", OK, f"tools.mcpServers.{name} starts this config"))
    else:
        out.append(check("nanobot: MCP server", WARN, f"tools.mcpServers.{name} uses a custom launcher: "
                         "cannot verify it loads this config",
                         "fine if your launcher passes this config; the standard entry is "
                         f"\"args\": [\"-m\", \"hostbroker\", \"--config\", \"{config_path}\"]"))
    if "root_request" in tool_meta:
        timeout = entry.get("toolTimeout")
        if not isinstance(timeout, (int, float)) or timeout <= 630:
            out.append(check("nanobot: toolTimeout", FAIL,
                             f"tools.mcpServers.{name}.toolTimeout is {timeout!r}: root_request "
                             "waits up to 630 s and nanobot would cut it off",
                             f"set tools.mcpServers.{name}.toolTimeout to 660"))
        else:
            out.append(check("nanobot: toolTimeout", OK, f"{timeout} s, enough for root_request"))
    if settings.telegram_buttons:
        tg = (cfg.get("channels") or {}).get("telegram") or {}
        if tg.get("inlineKeyboards") is True:
            out.append(check("nanobot: approval buttons", OK, "channels.telegram.inlineKeyboards is true"))
        else:
            out.append(check("nanobot: approval buttons", FAIL,
                             "[telegram] buttons = true, but nanobot's channels.telegram.inlineKeyboards "
                             "is not true: a tap would do nothing",
                             f'set "channels": {{"telegram": {{"inlineKeyboards": true}}}} in {cfg_file}'))
    return out


# ---------------------------------------------------------------- telegram

def check_telegram(online: bool) -> list[dict]:
    out: list[dict] = []
    var = settings.telegram_token_var
    if settings.env_file is not None:
        ef = settings.env_file
        if not ef.is_file():
            out.append(check("telegram: env file", FAIL, f"{ef} does not exist",
                             f"create it with a line {var}=<your bot token>, then chmod 600 {ef}"))
        elif ef.stat().st_mode & (stat.S_IRWXG | stat.S_IRWXO):
            out.append(check("telegram: env file", WARN, f"{ef} is readable by other users",
                             f"chmod 600 {ef}"))
        else:
            out.append(check("telegram: env file", OK, f"{ef} (0600)"))
    token = os.environ.get(var) or env_file_values().get(var)
    if not token:
        out.append(check("telegram: token", FAIL, f"{var} not found in the environment or the env file",
                         f"add {var}=<the token of nanobot's Telegram bot> to "
                         f"{settings.env_file or 'an env file set as [telegram] env_file'}"))
    else:
        out.append(check("telegram: token", OK, f"{var} is set"))
    chat = settings.telegram_chat_id
    if chat:
        out.append(check("telegram: chat", OK, f"chat_id {_mask(chat)} from the config"))
    else:
        pairing = read_json(settings.pairing_file, {})
        chats = ((pairing.get("approved") or {}).get("telegram") or []) if isinstance(pairing, dict) else []
        if chats:
            out.append(check("telegram: chat", OK,
                             f"chat {_mask(str(chats[0]))}, the first approved chat in {settings.pairing_file}"))
        else:
            out.append(check("telegram: chat", FAIL, f"no chat_id in the config and no approved Telegram "
                             f"chat in {settings.pairing_file}",
                             "send your nanobot bot a message on Telegram and approve the pairing, "
                             "or set [telegram] chat_id"))
    if online and token:
        try:
            req = urllib.request.Request(f"{settings.telegram_api}/bot{token}/getMe")
            with urllib.request.urlopen(req, timeout=15) as resp:
                body = json.loads(resp.read().decode())
            if body.get("ok"):
                user = (body.get("result") or {}).get("username", "?")
                out.append(check("telegram: bot", OK, f"the token answers as @{user}"))
            else:
                out.append(check("telegram: bot", FAIL, "Telegram refused the token",
                                 f"check {var}: it must be the token of nanobot's own bot"))
        except urllib.error.HTTPError as exc:
            out.append(check("telegram: bot", FAIL, f"Telegram answered HTTP {exc.code}",
                             f"check {var}: it must be the token of nanobot's own bot"))
        except (urllib.error.URLError, OSError, ValueError) as exc:
            reason = getattr(exc, "reason", exc)
            out.append(check("telegram: bot", WARN, f"cannot reach Telegram: {reason}",
                             "check the network; rerun with --offline to skip"))
    return out


# ---------------------------------------------------------------- turn patch

def check_turn_patch() -> list[dict]:
    from hostbroker import turn_patch

    if settings.turn_file is None:
        return [check("turn patch", OK, "turn_file not set: the policy uses one global taint window "
                      "(optional patch not needed)")]
    fix = f"{sys.executable} -m hostbroker.turn_patch --apply --config {settings.config_path}"
    out: list[dict] = []
    try:
        version = importlib.metadata.version("nanobot-ai")
    except importlib.metadata.PackageNotFoundError:
        version = None
    if version is None:
        return [check("turn patch", FAIL, "turn_file is set, but nanobot-ai is not installed in this "
                      f"Python ({sys.executable})", "run doctor with the Python of nanobot's venv")]
    try:
        pkg = turn_patch.find_nanobot_pkg()
        problems = turn_patch.check_patch(pkg, turn_file=settings.turn_file)
    except turn_patch.PatchError as exc:
        return [check("turn patch", FAIL, str(exc), fix)]
    if problems:
        out.append(check("turn patch", FAIL, "turn_file is set but the patch is not in place: every call "
                         "is judged when_unknown, so outward and admin tools are refused. "
                         + "; ".join(problems), f"{fix}, then restart the gateway"))
    else:
        out.append(check("turn patch", OK, f"installed in nanobot-ai {version}"))
    if version != turn_patch.TESTED_NANOBOT:
        out.append(check("turn patch: version", WARN, f"nanobot-ai {version}; the patch is tested against "
                         f"{turn_patch.TESTED_NANOBOT}",
                         "watch the gateway log after a restart; report anchors that no longer match"))
    return out


# ---------------------------------------------------------------- plugins

def check_plugins(plugins: list[tuple[str, dict, object]]) -> list[dict]:
    from hostbroker.extensions_meta import _run_check_prereqs

    out: list[dict] = []
    for name, options, module in plugins:
        results = _run_check_prereqs(module, options) if module is not None else []
        if not results:
            out.append(check(f"plugin {name}", OK, "loaded"))
            continue
        for res in results:
            status = OK if res.get("ok") else FAIL
            out.append(check(f"plugin {name}: {res.get('name', '?')}", status,
                             str(res.get("detail", "")), str(res.get("hint", "") or "")))
    return out


def check_google(plugin_names: set[str]) -> list[dict]:
    from hostbroker.google import gmail, gwrite

    out: list[dict] = []
    wanted = []
    if "gmail" in plugin_names:
        wanted.append(("google: read token", gmail.token_file(), gmail.access_token, gmail.GmailError, ""))
    if plugin_names & {"gmail_drafts", "calendar"}:
        wanted.append(("google: write token", gwrite.token_file(), gwrite.access_token, gwrite.GWriteError,
                       "--write"))
    for name, token_file, refresh, error, flag in wanted:
        fix = f"{sys.executable} -m hostbroker.google.auth --config {settings.config_path} {flag}".rstrip()
        if not token_file.is_file():
            continue                       # the plugin's own prerequisite check reports it
        try:
            refresh()
        except (error, OSError, ValueError, KeyError) as exc:
            out.append(check(name, FAIL, f"refresh failed: {str(exc)[:200]}", fix))
            continue
        age = time.time() - token_file.stat().st_mtime
        if age >= GOOGLE_TESTING_WARN_S:
            out.append(check(name, WARN, f"works; consent given {int(age // 86400)} days ago: if your OAuth "
                             "app is in Testing mode, Google stops it at 7 days", fix))
        else:
            out.append(check(name, OK, "refresh works, scopes as expected"))
    return out


# ---------------------------------------------------------------- run

def run_checks(broker=None, *, config_path: Path | None = None, online: bool = True,
               nanobot_dir: Path | None = None) -> list[dict]:
    """All checks. broker: the loaded Broker (None if the config failed to load)."""
    config_path = config_path or settings.config_path
    nanobot_dir = nanobot_dir or settings.pairing_file.parent
    tool_meta = broker.tool_meta if broker is not None else {}
    plugins = list(getattr(broker, "plugins", []) or [])
    groups = [("broker", lambda: [check("broker: config", OK, f"{config_path} loads, "
                                        f"{len(plugins)} plugin(s), {len(tool_meta)} tool(s)")]
               if broker is not None else []),
              ("system", check_system),
              ("nanobot", lambda: check_nanobot(nanobot_dir, tool_meta, config_path))]
    if broker is not None:
        groups += [("telegram", lambda: check_telegram(online)),
                   ("turn patch", check_turn_patch),
                   ("plugins", lambda: check_plugins(plugins))]
        if online:
            groups.append(("google", lambda: check_google({p[0] for p in plugins})))
    out: list[dict] = []
    for group, fn in groups:
        try:
            out.extend(fn())
        except Exception as exc:  # one broken check must not hide the others
            out.append(check(group, FAIL, f"the check itself failed: {type(exc).__name__}: {exc}"))
    return out


def exit_code(checks: list[dict]) -> int:
    statuses = {c["status"] for c in checks}
    return 1 if FAIL in statuses else 2 if WARN in statuses else 0


def summary(checks: list[dict]) -> str:
    n = {s: sum(c["status"] == s for c in checks) for s in (OK, WARN, FAIL)}
    return f"{n[OK]} ok, {n[WARN]} warning(s), {n[FAIL]} failure(s)"


def format_text(checks: list[dict], *, problems_only: bool = False) -> str:
    label = {OK: "ok  ", WARN: "WARN", FAIL: "FAIL"}
    lines = []
    for c in checks:
        if problems_only and c["status"] == OK:
            continue
        lines.append(f"{label[c['status']]}  {c['name']}: {c['detail']}")
        if c["hint"] and c["status"] != OK:
            lines.append(f"      fix: {c['hint']}")
    lines.append(summary(checks))
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    from hostbroker.loader import ConfigError, build

    ap = argparse.ArgumentParser(prog="hostbroker doctor", description=__doc__.splitlines()[0])
    ap.add_argument("--config", required=True)
    ap.add_argument("--json", action="store_true", help="print the checks as JSON")
    ap.add_argument("--offline", action="store_true", help="skip Telegram getMe and Google token refresh")
    ap.add_argument("--nanobot-dir", help="nanobot's data folder (default: the folder of pairing_file, "
                    "~/.nanobot)")
    args = ap.parse_args(argv)
    config_path = Path(args.config).expanduser().resolve()
    nanobot_dir = Path(args.nanobot_dir).expanduser() if args.nanobot_dir else None
    try:
        broker = build(config_path)
        checks = run_checks(broker, config_path=config_path, online=not args.offline,
                            nanobot_dir=nanobot_dir)
    except ConfigError as exc:
        checks = [check("broker: config", FAIL, str(exc), "fix the config, then rerun doctor")]
        checks += run_checks(None, config_path=config_path, online=False,
                             nanobot_dir=nanobot_dir or Path.home() / ".nanobot")
    if args.json:
        json.dump({"checks": checks, "summary": summary(checks)}, sys.stdout, indent=1, ensure_ascii=False)
        print()
    else:
        print(format_text(checks))
    return exit_code(checks)


__all__ = ["check", "exit_code", "format_text", "main", "run_checks", "summary"]
