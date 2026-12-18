"""python -m hostbroker setup [--dir DIR] [--nanobot-dir DIR] [--plugins a,b] [options]

Installs and wires the broker in one command, run with the Python of nanobot's
venv on the machine that runs nanobot. Each step can be run again: what is
already in place is kept.

  0. system      bwrap installed (through sudo, after showing the command) and able to start
  1. config      config.toml, policy.toml and conf.d/ (existing files are kept)
  2. turn patch  the turn-context patch, then turn_file enabled in config.toml
  3. nanobot     ~/.nanobot/config.json: sandbox, restrictToWorkspace, the MCP entry
                 (backed up first, written atomically, other keys kept)
     telegram    the token of nanobot's bot, copied to a 0600 env file if the broker lacks it
  4. plugins     --plugins: conf.d/<name>.toml for extensions the agent may manage later,
                 [broker] plugins in config.toml for the others
  5. google      only with gmail, gmail_drafts or calendar: OAuth client and consent
  6. restart     the gateway's systemd user unit, if there is one
  7. doctor      the same checks as `python -m hostbroker doctor`

setup asks nothing itself. sudo asks for your password (step 0, only if bwrap is
missing) and Google for your consent in the browser (step 5, only for its plugins).
"""

from __future__ import annotations

import argparse
import copy
import difflib
import importlib.metadata
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import tomllib
from pathlib import Path

DONE, KEPT, SKIP, FAIL, WAIT = "done", "kept", "skip", "FAIL", "wait"
GOOGLE_PLUGINS = {"gmail": "read", "gmail_drafts": "write", "calendar": "write"}
TOOL_TIMEOUT = 660
PACKAGE_MANAGERS = (
    ("apt-get", ["apt-get", "install", "-y", "bubblewrap"]),
    ("dnf", ["dnf", "install", "-y", "bubblewrap"]),
    ("pacman", ["pacman", "-S", "--noconfirm", "bubblewrap"]),
    ("zypper", ["zypper", "--non-interactive", "install", "bubblewrap"]),
)


class Stop(Exception):
    """A step that cannot go on: setup reports it and stops."""

    def __init__(self, message: str, status: str = FAIL):
        super().__init__(message)
        self.status = status


class Setup:
    def __init__(self, args: argparse.Namespace):
        self.args = args
        self.dry = args.dry_run
        self.dir = Path(os.path.expanduser(args.dir)).resolve()
        self.config = self.dir / "config.toml"
        self.nanobot_dir = Path(os.path.expanduser(args.nanobot_dir)).resolve()
        self.plugins = [p.strip() for p in (args.plugins or "").split(",") if p.strip()]
        self.results: list[tuple[str, str, str]] = []
        self.backup: Path | None = None

    def say(self, step: str, status: str, message: str) -> None:
        self.results.append((step, status, message))
        print(f"{status:<4}  {step}: {message}", flush=True)

    # ------------------------------------------------------------ step 0

    def system(self) -> None:
        from hostbroker import doctor

        if shutil.which("bwrap") is None:
            if self.args.no_system:
                raise Stop("bwrap is missing; install it (" + self._install_hint() + "), then rerun")
            argv = self._install_command()
            if argv is None:
                raise Stop("bwrap is missing and no known package manager was found: "
                           "install the bubblewrap package, then rerun")
            shown = "sudo " + " ".join(argv)
            if self.dry:
                self.say("system", SKIP, f"would run: {shown}")
                return
            print(f"      bwrap is missing; running: {shown} (sudo may ask for your password)", flush=True)
            if subprocess.run(["sudo", *argv]).returncode != 0:
                raise Stop(f"the install failed or was refused; run it yourself: {shown}")
            installed = True
        else:
            installed = False
        check = doctor.check_system()[0]
        if check["status"] != doctor.OK:
            raise Stop(f"{check['detail']}. {check['hint']}".strip())
        self.say("system", DONE if installed else KEPT, check["detail"])

    def _install_command(self) -> list[str] | None:
        for binary, argv in PACKAGE_MANAGERS:
            if shutil.which(binary):
                return argv
        return None

    def _install_hint(self) -> str:
        argv = self._install_command()
        return "sudo " + " ".join(argv) if argv else "the bubblewrap package"

    # ------------------------------------------------------------ step 1

    def broker_config(self) -> None:
        from hostbroker import init_cmd

        if self.config.exists():
            self.say("config", KEPT, f"{self.config} already exists")
            return
        if self.dry:
            self.say("config", SKIP, f"would create {self.config}, policy.toml and conf.d/")
            return
        self.dir.mkdir(parents=True, exist_ok=True)
        os.chmod(self.dir, 0o700)
        conf_d = self.dir / "conf.d"
        conf_d.mkdir(exist_ok=True)
        os.chmod(conf_d, 0o700)
        text = init_cmd._render_config(owner=self.args.owner, agent=self.args.agent,
                                       language=self.args.language, config_path=self.config)
        default_nanobot = Path("~/.nanobot").expanduser().resolve()
        if self.nanobot_dir != default_nanobot:
            text = text.replace('untrusted_paths = ["~/.nanobot/workspace"]',
                                f"untrusted_paths = [{json.dumps(str(self.nanobot_dir / 'workspace'))}]")
            text = text.replace('# pairing_file = "~/.nanobot/pairing.json"',
                                f"pairing_file = {json.dumps(str(self.nanobot_dir / 'pairing.json'))}")
        tomllib.loads(text)
        init_cmd._write_file_0600(self.config, text)
        policy = self.dir / "policy.toml"
        if not policy.exists():
            init_cmd._write_file_0600(policy, init_cmd._render_policy())
        self.say("config", DONE, f"created {self.config}")

    # ------------------------------------------------------------ step 2

    def turn_patch(self) -> None:
        from hostbroker import turn_patch

        if self.args.no_turn_patch:
            self.say("turn patch", SKIP, "--no-turn-patch: the policy uses one global taint window")
            return
        version = importlib.metadata.version("nanobot-ai")
        if version != turn_patch.TESTED_NANOBOT:
            self.say("turn patch", SKIP, f"nanobot-ai {version} is not the tested {turn_patch.TESTED_NANOBOT}: "
                     "patch left out, the policy uses one global taint window")
            return
        if self.dry and not self.config.exists():
            self.say("turn patch", SKIP, "would apply the patch and enable turn_file")
            return
        turn_file = turn_patch.resolve_turn_file(self.config)
        pkg = turn_patch.find_nanobot_pkg()
        applied = not turn_patch.check_patch(pkg, turn_file=turn_file)
        enabled = "turn_file" in tomllib.loads(self.config.read_text()).get("broker", {})
        if applied and enabled:
            self.say("turn patch", KEPT, f"installed in nanobot-ai {version}, turn_file enabled")
            return
        if self.dry:
            self.say("turn patch", SKIP, "would " + ("enable turn_file" if applied else
                                                     "apply the patch and enable turn_file"))
            return
        if not applied:
            turn_patch.apply_patch(pkg, turn_file=turn_file,
                                   backup_root=self.nanobot_dir / "backups" / "turn-context")
        turn_file.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        if not enabled:
            self._set_broker_key("turn_file", str(turn_file), comment_pattern=r"^#\s*turn_file\s*=.*$")
        what = "turn_file enabled (patch already in place)" if applied else f"applied to nanobot-ai {version}"
        self.say("turn patch", DONE, f"{what}, turn_file = {turn_file}")

    def _set_broker_key(self, key: str, value, *, comment_pattern: str | None = None) -> None:
        """Set a key of [broker] in config.toml, replacing its commented-out line if there is one."""
        text = self.config.read_text()
        line = f"{key} = {json.dumps(value, ensure_ascii=False)}"
        if comment_pattern and re.search(comment_pattern, text, flags=re.M):
            text = re.sub(comment_pattern, line, text, count=1, flags=re.M)
        else:
            m = re.search(r"^\[broker\][^\n]*\n", text, flags=re.M)
            if not m:
                raise Stop(f"{self.config} has no [broker] table")
            text = text[:m.end()] + line + "\n" + text[m.end():]
        tomllib.loads(text)
        self._write_private(self.config, text)

    # ------------------------------------------------------------ step 3

    def nanobot_config(self) -> None:
        from hostbroker import doctor
        from hostbroker.core import settings
        from hostbroker.init_cmd import build_mcp_snippet

        path = self.nanobot_dir / "config.json"
        if not path.is_file():
            raise Stop(f"{path} does not exist: set up nanobot first, or pass --nanobot-dir")
        old_text = path.read_text()
        try:
            old = json.loads(old_text)
        except ValueError as exc:
            raise Stop(f"{path} is not valid JSON: {exc}") from exc
        new = copy.deepcopy(old)
        tools = new.setdefault("tools", {})
        tools.setdefault("exec", {})["sandbox"] = "bwrap"
        tools["restrictToWorkspace"] = True
        servers = tools.setdefault("mcpServers", {})
        name = self._server_name()
        settings.server_name = name
        found = doctor._find_server(servers, self.config)
        note = ""
        if found is None:
            servers[name] = build_mcp_snippet(self.config)["tools"]["mcpServers"]["host"]
        else:
            found_name, entry, verified = found
            if verified:
                timeout = entry.get("toolTimeout")
                if not isinstance(timeout, (int, float)) or timeout < TOOL_TIMEOUT:
                    entry["toolTimeout"] = TOOL_TIMEOUT
            else:
                note = f"; kept your own tools.mcpServers.{found_name} (custom launcher)"
        if new == old:
            self.say("nanobot", KEPT, f"{path} already set" + note)
            return
        new_text = json.dumps(new, indent=2, ensure_ascii=False) + "\n"
        if self.dry:
            diff = difflib.unified_diff(json.dumps(old, indent=2, ensure_ascii=False).splitlines(),
                                        new_text.splitlines(), "config.json", "config.json (after)",
                                        lineterm="", n=1)
            self.say("nanobot", SKIP, f"would change {path}" + note)
            print("\n".join("      " + line for line in diff), flush=True)
            return
        self.backup = path.with_name(f"config.json.bak-{time.strftime('%Y%m%d-%H%M%S')}")
        shutil.copy2(path, self.backup)
        self._write_atomic(path, new_text, mode=path.stat().st_mode & 0o777)
        self.say("nanobot", DONE, f"updated {path} (backup {self.backup.name})" + note)

    def _server_name(self) -> str:
        try:
            return tomllib.loads(self.config.read_text()).get("broker", {}).get("name", "host")
        except (OSError, tomllib.TOMLDecodeError):
            return "host"

    # ------------------------------------------------------------ step 3b

    def telegram(self) -> None:
        """Give the broker the token of nanobot's own Telegram bot, without printing it."""
        from hostbroker.core import env_file_values, settings
        from hostbroker.loader import configure

        if self.dry and not self.config.exists():
            self.say("telegram", SKIP, "would find the token of nanobot's Telegram bot")
            return
        configure(self.config)
        var = settings.telegram_token_var
        if os.environ.get(var) or env_file_values().get(var):
            self.say("telegram", KEPT, f"{var} found")
            return
        try:
            nb = json.loads((self.nanobot_dir / "config.json").read_text())
        except (OSError, ValueError):
            nb = {}
        tg = ((nb.get("channels") or {}).get("telegram") or {})
        token = tg.get("token") if isinstance(tg.get("token"), str) else ""
        ref = re.fullmatch(r"\$\{?([A-Za-z_][A-Za-z0-9_]*)\}?", token or "")
        if ref:
            raise Stop(f"nanobot reads its bot token from ${ref.group(1)}, which the broker cannot see: "
                       f"put {var}=<token> in {settings.env_file or '~/.env'} (mode 600), then rerun")
        if not re.fullmatch(r"\d+:[A-Za-z0-9_-]{30,}", token or ""):
            raise Stop("no Telegram bot token found (nanobot's channels.telegram.token is empty): "
                       "set up nanobot's Telegram channel first, then rerun")
        env_file = self.dir / "telegram.env"
        if self.dry:
            self.say("telegram", SKIP, f"would copy nanobot's bot token to {env_file} (mode 600)")
            return
        self._write_private(env_file, f"{var}={token}\n")
        text = self.config.read_text()
        m = re.search(r"^env_file\s*=.*$", text, flags=re.M)
        line = f"env_file = {json.dumps(str(env_file))}"
        if m:
            text = text[:m.start()] + line + text[m.end():]
        else:
            m = re.search(r"^\[telegram\][^\n]*\n", text, flags=re.M)
            text = (text[:m.end()] + line + "\n" + text[m.end():]) if m else text + f"\n[telegram]\n{line}\n"
        tomllib.loads(text)
        self._write_private(self.config, text)
        self.say("telegram", DONE, f"copied nanobot's bot token to {env_file} (mode 600)")

    # ------------------------------------------------------------ step 4

    def plugins_step(self) -> None:
        from hostbroker import extensions_meta, loader
        from hostbroker.core import settings
        from hostbroker.plugins.extensions import dump_extension_toml

        if not self.plugins:
            self.say("plugins", SKIP, "none asked: choose them later, e.g. ask your bot "
                     "\"show me the extensions\"")
            return
        if self.dry and not self.config.exists():
            self.say("plugins", SKIP, "would enable " + ", ".join(self.plugins))
            return
        cfg, _ = loader.configure(self.config)
        b = cfg.get("broker", {})
        declared = set(b.get("plugins", [])) | set(b.get("local_plugins", [])) | set(cfg.get("plugins", {}))
        conf_d = settings.conf_dir or (self.dir / "conf.d")
        entries = extensions_meta.discover_extensions()
        to_config: list[str] = []
        to_conf_d: dict[str, str] = {}
        notes: list[str] = []
        for name in self.plugins:
            entry = entries.get(name)
            if entry is None:
                raise Stop(f"unknown plugin {name!r}; known: {', '.join(sorted(entries))}")
            if not entry["safe"]:
                raise Stop(f"plugin {name!r} failed its safety check: {entry['error']}")
            if name in declared or (conf_d / f"{name}.toml").exists():
                notes.append(f"{name} already enabled")
                continue
            meta = entry["meta"]
            if isinstance(meta, dict) and name not in extensions_meta.NON_MANAGED_PLUGINS \
                    and settings.conf_dir is not None:
                try:
                    options = extensions_meta.validate_options(
                        {}, meta.get("options") or {}, config_dir=settings.config_dir,
                        untrusted=settings.untrusted_paths, require_required=True)
                except extensions_meta.ValidationError as exc:
                    notes.append(f"{name} left out ({exc}): set it in conf.d/{name}.toml, "
                                 "or ask your bot to configure it")
                    continue
                to_conf_d[name] = dump_extension_toml(True, options)
            else:
                to_config.append(name)
        added = sorted(to_conf_d) + to_config
        if not added:
            self.say("plugins", KEPT, "; ".join(notes))
            return
        if self.dry:
            self.say("plugins", SKIP, "would enable " + ", ".join(added) + ("; " + "; ".join(notes) if notes else ""))
            return
        old_config = self.config.read_text()
        written: list[Path] = []
        try:
            for name, text in to_conf_d.items():
                target = conf_d / f"{name}.toml"
                self._write_private(target, text)
                written.append(target)
            if to_config:
                self._add_broker_plugins(to_config)
            ok, detail = self._list_tools()
            if not ok:
                raise Stop(f"the broker does not start with {', '.join(added)}: {detail[-400:]}")
        except BaseException:
            for target in written:
                target.unlink(missing_ok=True)
            self._write_private(self.config, old_config)
            raise
        self.say("plugins", DONE, "enabled " + ", ".join(added) + ("; " + "; ".join(notes) if notes else ""))

    def _add_broker_plugins(self, names: list[str]) -> None:
        text = self.config.read_text()
        current = tomllib.loads(text).get("broker", {}).get("plugins")
        if current is None:
            self._set_broker_key("plugins", names)
            return
        m = re.search(r"^plugins\s*=\s*\[[^\]\n]*\][^\n]*$", text, flags=re.M)
        if not m:
            raise Stop(f"cannot edit the [broker] plugins list of {self.config} (not on one line): "
                       f"add {', '.join(names)} yourself")
        line = f"plugins = {json.dumps(list(current) + names)}"
        text = text[:m.start()] + line + text[m.end():]
        tomllib.loads(text)
        self._write_private(self.config, text)

    def _list_tools(self) -> tuple[bool, str]:
        p = subprocess.run([sys.executable, "-m", "hostbroker", "--config", str(self.config), "--list-tools"],
                           capture_output=True, text=True, timeout=60)
        return p.returncode == 0, (p.stderr or p.stdout).strip()

    # ------------------------------------------------------------ step 5

    def google(self) -> None:
        wanted = [p for p in self.plugins if p in GOOGLE_PLUGINS]
        if not wanted:
            return                          # no Google plugin asked: no Google step, no mention
        from hostbroker.google import gmail, gwrite
        from hostbroker.loader import configure

        if self.dry and not self.config.exists():
            self.say("google", SKIP, "would ask for Google consent in the browser")
            return
        configure(self.config)
        client = gmail.client_file()
        if self.args.google_client:
            src = Path(os.path.expanduser(self.args.google_client))
            try:
                data = json.loads(src.read_text())
            except (OSError, ValueError) as exc:
                raise Stop(f"cannot read the OAuth client {src}: {exc}") from exc
            if "installed" not in data:
                raise Stop(f"{src} is not a Desktop app OAuth client (no \"installed\" key)")
            if not self.dry:
                gmail.save_private_json(client, data)
        elif not client.is_file():
            raise Stop("no Google OAuth client yet: create one (docs/google-client.md in the "
                       "nanobot-host-broker repository), then rerun setup with --google-client FILE", WAIT)
        modes = sorted({GOOGLE_PLUGINS[p] for p in wanted})
        files = {"read": gmail.token_file(), "write": gwrite.token_file()}
        missing = [m for m in modes if not files[m].is_file()]
        if not missing:
            self.say("google", KEPT, "tokens already present (doctor checks they still work)")
            return
        if self.dry:
            self.say("google", SKIP, "would open the browser for consent: " + ", ".join(missing))
            return
        from hostbroker.google import auth
        for mode in missing:
            if auth.consent(mode) != 0:
                raise Stop(f"Google consent ({mode}) did not finish; rerun setup to try again")
        self.say("google", DONE, "consent recorded: " + ", ".join(missing)
                 + ". If your OAuth app stays in Testing mode, renew weekly: "
                 f"{sys.executable} -m hostbroker.google.auth --config {self.config} --all")

    # ------------------------------------------------------------ step 6

    def restart(self) -> None:
        from hostbroker.core import run, session_env
        from hostbroker.plugins.gateway import DEFAULT_UNIT

        if self.args.no_restart:
            self.say("restart", SKIP, "--no-restart: restart nanobot's gateway yourself")
            return
        if shutil.which("systemctl") is None or \
                run(["systemctl", "--user", "cat", DEFAULT_UNIT], timeout=15, env=session_env())[0] != 0:
            self.say("restart", SKIP, f"no systemd user unit {DEFAULT_UNIT}: restart nanobot's gateway yourself")
            return
        if self.dry:
            self.say("restart", SKIP, f"would run: systemctl --user restart {DEFAULT_UNIT}")
            return
        code, _, err = run(["systemctl", "--user", "restart", DEFAULT_UNIT], timeout=60, env=session_env())
        if code != 0:
            raise Stop(f"systemctl --user restart {DEFAULT_UNIT} failed: {err.strip()[:200]}")
        self.say("restart", DONE, f"{DEFAULT_UNIT} restarted")

    # ------------------------------------------------------------ step 7

    def doctor(self) -> int:
        from hostbroker import doctor
        from hostbroker.loader import ConfigError, build

        if self.dry:
            return 0
        try:
            broker = build(self.config)
            checks = doctor.run_checks(broker, config_path=self.config, nanobot_dir=self.nanobot_dir)
        except ConfigError as exc:
            checks = [doctor.check("broker: config", doctor.FAIL, str(exc))]
        code = doctor.exit_code(checks)
        status = DONE if code == 0 else FAIL if code == 1 else "warn"
        self.say("doctor", status, doctor.summary(checks))
        problems = doctor.format_text(checks, problems_only=True).splitlines()[:-1]
        for line in problems:
            print("      " + line, flush=True)
        return code

    # ------------------------------------------------------------ helpers

    @staticmethod
    def _write_atomic(path: Path, text: str, *, mode: int = 0o600) -> None:
        fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
        try:
            os.chmod(tmp, mode)
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(text)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, path)
        except BaseException:
            Path(tmp).unlink(missing_ok=True)
            raise

    def _write_private(self, path: Path, text: str) -> None:
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        self._write_atomic(path, text, mode=0o600)

    # ------------------------------------------------------------ run

    def run(self) -> int:
        steps = [("system", self.system), ("config", self.broker_config), ("turn patch", self.turn_patch),
                 ("nanobot", self.nanobot_config), ("telegram", self.telegram),
                 ("plugins", self.plugins_step), ("google", self.google),
                 ("restart", self.restart)]
        for name, step in steps:
            try:
                step()
            except Stop as exc:
                self.say(name, exc.status, str(exc))
                return self._end(1, waiting=exc.status == WAIT)
            except Exception as exc:  # report, keep what was done, let a rerun resume
                self.say(name, FAIL, f"{type(exc).__name__}: {exc}")
                return self._end(1)
        return self._end(self.doctor())

    def _end(self, code: int, *, waiting: bool = False) -> int:
        if self.backup:
            print(f"      nanobot's previous config: {self.backup}")
        if self.dry:
            print("Dry run: nothing was written.")
        elif waiting:
            print("Do the step above, then run setup again: it resumes where it stopped.")
        elif code == 1:
            print("Fix what failed, then run setup again: it resumes where it stopped.")
        else:
            print("Ready. Write to your bot, e.g. \"show me the extensions\" or \"run broker_doctor\".")
        return 1 if code == 1 else 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="hostbroker setup", description=__doc__.splitlines()[0])
    ap.add_argument("--dir", default="~/hostbroker", help="the broker's config folder (default ~/hostbroker)")
    ap.add_argument("--nanobot-dir", default="~/.nanobot", help="nanobot's folder (default ~/.nanobot)")
    ap.add_argument("--plugins", default="", help="plugins to enable, comma-separated (e.g. root,file_send)")
    ap.add_argument("--google-client", help="Google Desktop OAuth client JSON, for gmail, gmail_drafts, calendar")
    ap.add_argument("--owner", default="the user", help="who approves, as tool descriptions name them")
    ap.add_argument("--agent", default="nanobot", help="the agent's name in approval messages")
    ap.add_argument("--language", choices=("en", "fr"), default="en", help="language of approval messages")
    ap.add_argument("--no-system", action="store_true", help="never run sudo: stop if bwrap is missing")
    ap.add_argument("--no-turn-patch", action="store_true", help="leave nanobot's code unpatched")
    ap.add_argument("--no-restart", action="store_true", help="do not restart nanobot's gateway")
    ap.add_argument("--dry-run", action="store_true", help="show what would change; write nothing, run no sudo")
    args = ap.parse_args(argv)
    try:
        importlib.metadata.version("nanobot-ai")
    except importlib.metadata.PackageNotFoundError:
        print(f"hostbroker setup: nanobot-ai is not installed in {sys.executable}; run setup with the "
              "Python of nanobot's venv, e.g. ~/.nanobot/venv/bin/python -m hostbroker setup",
              file=sys.stderr)
        return 1
    return Setup(args).run()


__all__ = ["Setup", "main"]
