"""Settings, shared helpers and the Broker that plugins register their tools with.

Rules every plugin follows: subprocesses get argument lists, never shell
strings built from tool input; only code outside the agent-writable workspace
runs here; outward actions (anything another person sees, or root) need a
one-time code the owner sends back (approvals.py) or their own approval path.
"""

from __future__ import annotations

import fcntl
import functools
from contextvars import ContextVar
import inspect
import json
import os
import re
import secrets
import subprocess
import urllib.parse
import urllib.request
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path

from mcp.server.fastmcp import FastMCP


def xdg_dir(var: str, fallback: str) -> Path:
    return Path(os.environ.get(var) or Path.home() / fallback)


@dataclass
class Settings:
    """Values from the config's [broker] and [telegram] tables (see loader.py)."""
    owner: str = "the user"          # who approves, as tool descriptions name them
    agent: str = "nanobot"           # the agent, as approval messages name it
    language: str = "en"             # language of messages sent to the owner: en or fr
    state_dir: Path = field(default_factory=lambda: xdg_dir("XDG_STATE_HOME", ".local/state") / "nanobot-host-broker")
    config_dir: Path = field(default_factory=lambda: xdg_dir("XDG_CONFIG_HOME", ".config") / "nanobot-host-broker")
    max_output: int = 20_000
    env_file: Path | None = None     # KEY=VALUE file read without a shell (e.g. ~/.env)
    telegram_token_var: str = "TELEGRAM_BOT_TOKEN"
    telegram_chat_id: str = ""       # empty: the first approved chat in pairing_file
    pairing_file: Path = field(default_factory=lambda: Path.home() / ".nanobot" / "pairing.json")
    telegram_api: str = "https://api.telegram.org"
    telegram_buttons: bool = False   # approval buttons: needs nanobot's telegram.inlineKeyboards
    untrusted_paths: list[Path] = field(default_factory=list)
    audit: bool = False              # append-only log of tool calls and approvals (audit.py)
    audit_dir: Path | None = None    # default: <state_dir>/audit
    audit_preview: int = 0           # characters of each result kept in the log (0: hash only)
    taint_window_s: int = 0          # seconds an untrusted read taints (global, or its session with turn_file)
    policy_file: Path | None = None  # declarative tool policy (policy.toml); None: disabled
    turn_file: Path | None = None    # per-turn context JSON written by the gateway
    turn_ttl_s: int = 600            # max age of an active turn in seconds
    config_path: Path | None = None  # resolved path of the loaded broker TOML config
    conf_dir: Path | None = None     # optional conf.d/ directory of per-plugin TOML configs
    server_name: str = "host"        # MCP server name from [broker] name


settings = Settings()


def fill(text: str) -> str:
    """Put the owner's and the agent's names into a tool description or message."""
    return text.replace("{owner}", settings.owner).replace("{agent}", settings.agent)


def dedent_doc(doc: str) -> str:
    """Strip the common indentation of lines after the first, as Python 3.13+ does
    for docstrings at compile time, so descriptions don't depend on the version."""
    lines = doc.split("\n")
    indents = [len(ln) - len(ln.lstrip()) for ln in lines[1:] if ln.strip()]
    cut = min(indents, default=0)
    return "\n".join([lines[0]] + [ln[cut:] if ln.strip() else "" for ln in lines[1:]])


def t(en: str, fr: str) -> str:
    """Text for the owner in the configured language."""
    return fr if settings.language == "fr" else en


# ---------------------------------------------------------------- helpers

def cap(text: str, limit: int | None = None) -> str:
    limit = limit or settings.max_output
    if len(text) <= limit:
        return text
    return text[:limit] + f"\n[... truncated, {len(text) - limit} more characters]"


def run(argv: list[str], *, timeout: int, stdin: str | None = None,
        env: dict[str, str] | None = None, cwd: Path | None = None) -> tuple[int, str, str]:
    try:
        p = subprocess.run(
            argv, input=stdin, capture_output=True, text=True, timeout=timeout,
            env=env, cwd=str(cwd) if cwd else None,
            stdin=None if stdin is not None else subprocess.DEVNULL,
        )
        return p.returncode, p.stdout, p.stderr
    except subprocess.TimeoutExpired:
        return 124, "", f"timed out after {timeout}s"
    except OSError as exc:
        return 127, "", str(exc)


def session_env() -> dict[str, str]:
    """The broker's environment plus the user's systemd/D-Bus session bus.

    An MCP client often starts the broker with a minimal environment (HOME,
    LOGNAME, PATH, SHELL, USER). `systemctl --user` and `journalctl --user`
    need XDG_RUNTIME_DIR and DBUS_SESSION_BUS_ADDRESS, or they fail.
    """
    env = dict(os.environ)
    runtime = f"/run/user/{os.getuid()}"
    if os.path.isdir(runtime):
        env.setdefault("XDG_RUNTIME_DIR", runtime)
        if os.path.exists(f"{runtime}/bus"):
            env.setdefault("DBUS_SESSION_BUS_ADDRESS", f"unix:path={runtime}/bus")
    return env


def env_file_values() -> dict[str, str]:
    """Parse KEY=VALUE lines of the configured env file without running it as shell."""
    values: dict[str, str] = {}
    if not settings.env_file:
        return values
    try:
        lines = settings.env_file.read_text().splitlines()
    except OSError:
        return values
    for line in lines:
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, val = line.removeprefix("export ").partition("=")
        key, val = key.strip(), val.strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in "'\"":
            val = val[1:-1]
        if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key):
            values[key] = val
    return values


def read_json(path: Path, default):
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return default


def write_json(path: Path, data) -> None:
    """Replace a private (0600) JSON file atomically, creating its folder 0700."""
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=1))
    os.chmod(tmp, 0o600)
    tmp.replace(path)


@contextmanager
def write_lock():
    """One lock for every file write the broker makes, across tools and processes."""
    settings.state_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    with open(settings.state_dir / "write.lock", "w") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fh, fcntl.LOCK_UN)


def md_cell(value: str) -> str:
    """One Markdown table cell: a single line, no pipe."""
    value = " ".join((value or "").split())
    return value.replace("|", "/") or "-"


def utf16_len(text: str) -> int:
    """Length in UTF-16 code units, the unit of Telegram's entity offsets."""
    return len(text.encode("utf-16-le")) // 2


def _telegram_creds() -> tuple[str, str]:
    """Return (bot_token, chat_id) from settings/env_file/pairing_file."""
    var = settings.telegram_token_var
    token = os.environ.get(var) or env_file_values().get(var)
    if not token:
        raise RuntimeError(f"{var} not found")
    chat = settings.telegram_chat_id
    if not chat:
        pairing = read_json(settings.pairing_file, {})
        chats = (pairing.get("approved") or {}).get("telegram") or []
        if not chats:
            raise RuntimeError(f"no approved Telegram chat in {settings.pairing_file.name}")
        chat = str(chats[0])
    return token, chat


def telegram_send(text: str, buttons: list[list[tuple[str, str]]] | None = None,
                  monospace: str = "") -> None:
    """Send a message to the owner through the agent's own Telegram bot.

    buttons: rows of (label, data) inline buttons. nanobot (with
    channels.telegram.inlineKeyboards on) turns a tap into a message from the
    owner whose text is data, so a button answers as if the owner typed it.
    monospace: a substring of text (its last occurrence) shown as code, which
    Telegram copies with one tap.
    """
    token, chat = _telegram_creds()
    fields = {"chat_id": chat, "text": text}
    if monospace and monospace in text:
        at = text.rindex(monospace)
        fields["entities"] = json.dumps([{"type": "code", "offset": utf16_len(text[:at]),
                                          "length": utf16_len(monospace)}])
    if buttons:
        for row in buttons:
            for _, data in row:
                if not 0 < len(data.encode()) <= 64:
                    raise ValueError(f"button data must be 1 to 64 bytes: {data!r}")
        fields["reply_markup"] = json.dumps({"inline_keyboard": [
            [{"text": label, "callback_data": data} for label, data in row] for row in buttons]})
    data = urllib.parse.urlencode(fields).encode()
    req = urllib.request.Request(f"{settings.telegram_api}/bot{token}/sendMessage", data=data)
    with urllib.request.urlopen(req, timeout=20) as resp:
        body = json.loads(resp.read().decode())
    if not body.get("ok"):
        raise RuntimeError(f"Telegram refused the message: {body.get('description')}")


def telegram_send_document(path: Path, *, caption: str = "", filename: str = "",
                           timeout: int = 120, data: bytes | None = None) -> dict:
    """Upload a local file to the owner's Telegram chat via Bot API sendDocument.

    Uses stdlib multipart/form-data so plugins need no extra HTTP dependency.
    Pass `data` to upload pre-verified bytes read from an O_NOFOLLOW descriptor.
    """
    token, chat = _telegram_creds()
    raw = data if data is not None else path.read_bytes()
    name = (filename or path.name).replace("\r", "").replace("\n", "").replace('"', "_").replace("\\", "_")
    name = name.strip() or "file"
    boundary = f"hostbroker-{secrets.token_hex(16)}"
    crlf = b"\r\n"
    parts: list[bytes] = []

    def add_field(key: str, value: str) -> None:
        parts.append(
            f"--{boundary}\r\nContent-Disposition: form-data; name=\"{key}\"\r\n\r\n".encode("utf-8")
            + value.encode("utf-8")
            + crlf
        )

    add_field("chat_id", chat)
    if caption:
        add_field("caption", caption[:1024])
    parts.append(
        (f"--{boundary}\r\n"
         f"Content-Disposition: form-data; name=\"document\"; filename=\"{name}\"\r\n"
         f"Content-Type: application/octet-stream\r\n\r\n").encode("utf-8")
        + raw
        + crlf
    )
    parts.append(f"--{boundary}--\r\n".encode("utf-8"))
    payload = b"".join(parts)
    req = urllib.request.Request(
        f"{settings.telegram_api}/bot{token}/sendDocument",
        data=payload,
        headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        body = json.loads(resp.read().decode())
    if not body.get("ok"):
        raise RuntimeError(f"Telegram refused the document: {body.get('description')}")
    return body


# ---------------------------------------------------------------- the broker

VALID_TRUST = ("trusted", "untrusted")
VALID_EFFECT = ("read", "write_local", "outward", "admin")
TURN_META_KEY = "nanobot_turn_id"   # MCP request _meta key set by nanobot's turn-context patch

# The nanobot turn making the current tool call (from MCP request _meta), or None.
CURRENT_TURN: ContextVar[str | None] = ContextVar("hostbroker_current_turn", default=None)


def _request_turn_id(mcp) -> str | None:
    """Turn id the MCP client sent in this request's _meta, if any."""
    try:
        meta = mcp.get_context().request_context.meta
    except (LookupError, ValueError, AttributeError):
        return None
    extra = getattr(meta, "model_extra", None) or {}
    value = extra.get(TURN_META_KEY)
    return value.strip() if isinstance(value, str) and value.strip() else None


def _wrap_turn(mcp, fn):
    """Outermost wrapper: expose the calling turn (CURRENT_TURN) to audit, policy and taint."""
    if inspect.iscoroutinefunction(fn):
        @functools.wraps(fn)
        async def awrapper(*a, **kw):
            token = CURRENT_TURN.set(_request_turn_id(mcp))
            try:
                return await fn(*a, **kw)
            finally:
                CURRENT_TURN.reset(token)
        return awrapper

    @functools.wraps(fn)
    def wrapper(*a, **kw):
        token = CURRENT_TURN.set(_request_turn_id(mcp))
        try:
            return fn(*a, **kw)
        finally:
            CURRENT_TURN.reset(token)
    return wrapper


def _policy_refusal(tool_name: str, trust: str, effect: str, self_confirm: bool) -> str | None:
    from hostbroker import audit, policy, taint
    decision, reason = policy.evaluate(tool_name, trust, effect)
    if decision == "allow":
        return None
    tainted = reason.startswith("when_tainted")
    hint = (" Untrusted text is in this conversation; tell {owner} that sending /new starts a clean one."
            if tainted and settings.turn_file is not None else "")
    if decision == "confirm":
        # Only a tool with its own approval step (self_confirm) can honour "confirm":
        # it asks {owner} itself while tainted. For any other tool, confirm = deny.
        if self_confirm and taint.active():
            return None
        audit.event(
            "policy_denied",
            tool=tool_name,
            effect=effect,
            trigger=policy.current_trigger(),
            reason=f"confirmation required: {reason}",
        )
        return fill(f"Refused by broker policy ({tool_name}): needs {{owner}}'s confirmation, "
                    f"and this tool has no approval step ({reason}).{hint}")
    audit.event(
        "policy_denied",
        tool=tool_name,
        effect=effect,
        trigger=policy.current_trigger(),
        reason=reason,
    )
    return fill(f"Refused by broker policy ({tool_name}): {reason}.{hint}")


def _wrap_policy(tool_name: str, fn, *, trust: str, effect: str, self_confirm: bool = False):
    """Enforce policy.toml before executing the tool."""
    if inspect.iscoroutinefunction(fn):
        @functools.wraps(fn)
        async def awrapper(*a, **kw):
            refusal = _policy_refusal(tool_name, trust, effect, self_confirm)
            if refusal is not None:
                return refusal
            return await fn(*a, **kw)
        return awrapper

    @functools.wraps(fn)
    def wrapper(*a, **kw):
        refusal = _policy_refusal(tool_name, trust, effect, self_confirm)
        if refusal is not None:
            return refusal
        return fn(*a, **kw)
    return wrapper


def _wrap_taint(tool_name: str, fn):
    """Mark tool_name in the taint window when an untrusted tool returns cleanly."""
    from hostbroker import taint
    if inspect.iscoroutinefunction(fn):
        @functools.wraps(fn)
        async def awrapper(*a, **kw):
            out = await fn(*a, **kw)
            taint.mark(tool_name)
            return out
        return awrapper

    @functools.wraps(fn)
    def wrapper(*a, **kw):
        out = fn(*a, **kw)
        taint.mark(tool_name)
        return out
    return wrapper


class Broker:
    """What a plugin's register(broker, options) gets.

    broker.tool() registers a function as an MCP tool; its docstring is the
    description the agent reads, with {owner} and {agent} filled in.
    broker.approval_kind() declares a kind of one-time-code approval, so the
    core's approval_pending tool can tell the agent which tool takes the code.
    """

    def __init__(self, name: str = "host"):
        self.mcp = FastMCP(name, log_level="WARNING")
        self.settings = settings
        self.startup = []
        self.kinds: list[tuple[str, str]] = []
        self.tool_meta: dict[str, dict[str, str]] = {}
        self.plugins: list[tuple[str, dict, object]] = []   # (name, options, module), set by the loader

    def tool(self, name: str | None = None, *, trust: str = "trusted", effect: str = "read",
             self_confirm: bool = False):
        if trust not in VALID_TRUST:
            raise ValueError(f"invalid trust {trust!r}: expected one of {VALID_TRUST}")
        if effect not in VALID_EFFECT:
            raise ValueError(f"invalid effect {effect!r}: expected one of {VALID_EFFECT}")

        def register(fn):
            from hostbroker import audit
            tool_name = name or fn.__name__
            self.tool_meta[tool_name] = {"trust": trust, "effect": effect}
            if self_confirm:
                self.tool_meta[tool_name]["self_confirm"] = True
            inner = _wrap_taint(tool_name, fn) if trust == "untrusted" else fn
            gated = _wrap_policy(tool_name, inner, trust=trust, effect=effect, self_confirm=self_confirm)
            wrapped = _wrap_turn(self.mcp, audit.wrap(tool_name, gated, trust=trust, effect=effect))
            self.mcp.tool(name=name, description=fill(dedent_doc(fn.__doc__ or "")))(wrapped)
            return fn
        return register

    def approval_kind(self, kind: str, tool: str) -> None:
        self.kinds.append((kind, tool))

    def finish(self) -> None:
        """Register the core tools: broker_doctor, and those that depend on what the plugins declared."""
        broker = self

        def broker_doctor() -> str:
            """Check that this host broker can work, and say how to fix what doesn't.

            Covers the sandbox (bwrap), nanobot's config (sandbox, MCP entry, toolTimeout),
            Telegram (token, chat, bot), the turn-context patch and every loaded plugin's
            prerequisites, including Google tokens. Read-only; lists warnings and failures,
            each with the command that fixes it. Relay them to {owner} as they are.
            """
            from hostbroker import doctor
            checks = doctor.run_checks(broker)
            return doctor.format_text(checks, problems_only=True)

        self.tool()(broker_doctor)
        if not self.kinds:
            return
        from hostbroker import approvals
        kinds = ", ".join(k for k, _ in self.kinds)
        mapping = ", ".join(f"{k} → {tool}" for k, tool in self.kinds)

        def approval_pending(kind: str = "") -> str:
            return approvals.pending(kind.strip())

        approval_pending.__doc__ = f"""List approval requests still waiting for {{owner}}'s code ({kinds}): request_id, kind, excerpt, expiry.

            {{owner}} approves a request on Telegram with "<kind> <request_id> <code>"
            (typed, or sent by an Approve button), e.g. "{self.kinds[0][0]} 1a2b3c4d 123456":
            then call the matching tool ({mapping}) with that request_id and code.
            "refuse <kind> <request_id>" means {{owner}} refused: call approval_refuse.
            If {{owner}} sends a bare 6-digit code, call this: with a single pending
            request use it; with several, ask which one. The request may come from
            another chat: that is fine. Never shows the codes.
            """
        self.tool()(approval_pending)

        def approval_refuse(request_id: str) -> str:
            return approvals.cancel(request_id)

        approval_refuse.__doc__ = """Cancel a pending approval request because {owner} refused it.

            {owner} refuses with the Refuse button (the message "refuse <kind> <request_id>")
            or in words. Confirm to {owner} in one line that nothing will run.
            """
        self.tool()(approval_refuse)

    def run(self) -> None:
        for callback in self.startup:
            callback()
        self.mcp.run()
