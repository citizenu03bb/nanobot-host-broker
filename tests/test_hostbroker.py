"""Hermetic tests of the core and the built-in plugins: no network, no real
agent-sudo, Telegram or Google. Run: python -m unittest discover -s tests"""

from __future__ import annotations

import asyncio
import json
import os
import re
import stat
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest
import urllib.parse
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from hostbroker import approvals, core  # noqa: E402
from hostbroker.loader import ConfigError, build  # noqa: E402


def call(broker, tool: str, **args) -> str:
    res = asyncio.run(broker.mcp.call_tool(tool, args))
    if isinstance(res, tuple):
        res = res[1]
    if isinstance(res, dict):
        return res["result"]
    return res[0].text


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="hostbroker-test-"))
        os.chmod(self.tmp, 0o700)
        self.state = self.tmp / "state"
        self.conf = self.tmp / "conf"
        self.conf.mkdir()
        self.untrusted = self.tmp / "workspace"
        self.untrusted.mkdir()
        self.sent: list[str] = []
        self.calls: list[dict] = []
        self._send = core.telegram_send

        def fake_send(text, buttons=None, monospace=""):
            self.sent.append(text)
            self.calls.append({"buttons": buttons, "monospace": monospace})
        core.telegram_send = fake_send

    def tearDown(self):
        core.telegram_send = self._send
        subprocess.run(["rm", "-rf", str(self.tmp)], check=False)

    def config(self, body: str = "", *, plugins=("root", "codetask", "calendar", "capture"),
               local=(), owner="Alex", language="en", name="config.toml") -> Path:
        path = self.tmp / name
        path.write_text(textwrap.dedent(f"""
            [broker]
            owner = "{owner}"
            language = "{language}"
            state_dir = "{self.state}"
            config_dir = "{self.conf}"
            untrusted_paths = ["{self.untrusted}"]
            plugins = {json.dumps(list(plugins))}
            plugin_paths = ["plugins"]
            local_plugins = {json.dumps(list(local))}
            """) + textwrap.dedent(body))
        os.chmod(path, 0o600)
        (self.tmp / "plugins").mkdir(exist_ok=True)
        return path


class Loader(Base):
    def test_builds_with_owner_and_kinds(self):
        broker = build(self.config())
        tools = {t.name: t for t in asyncio.run(broker.mcp.list_tools())}
        self.assertIn("root_request", tools)
        self.assertIn("Alex", tools["root_request"].description)
        self.assertNotIn("{owner}", json.dumps({k: v.description for k, v in tools.items()}))
        desc = tools["approval_pending"].description
        self.assertIn("(code, revision, agenda)", desc)
        self.assertIn("code → code_task_run, revision → code_task_apply, agenda → calendar_event_create", desc)

    def test_no_approval_tool_without_gated_plugins(self):
        broker = build(self.config(plugins=("gmail", "github")))
        names = {t.name for t in asyncio.run(broker.mcp.list_tools())}
        self.assertEqual(names, {"gmail_search", "gmail_read", "github_digest", "github_read", "broker_doctor"})

    def test_local_plugin(self):
        (self.tmp / "plugins").mkdir()
        (self.tmp / "plugins" / "hello.py").write_text(textwrap.dedent('''
            def register(broker, options):
                @broker.tool()
                def hello(name: str) -> str:
                    """Say hello for {owner}."""
                    return options.get("greeting", "hi") + " " + name
            '''))
        broker = build(self.config('[plugins.hello]\ngreeting = "salut"\n', plugins=(), local=("hello",)))
        self.assertEqual(call(broker, "hello", name="x"), "salut x")
        self.assertIn("hostbroker_local.hello", sys.modules)

    def test_unsafe_plugin_folder_is_refused(self):
        cfg = self.config(plugins=(), local=("hello",))
        (self.tmp / "plugins" / "hello.py").write_text("def register(b, o): pass\n")
        os.chmod(self.tmp / "plugins", 0o777)
        with self.assertRaisesRegex(ConfigError, "writable by every user"):
            build(cfg)

    def test_plugin_folder_in_the_workspace_is_refused(self):
        cfg = self.config(plugins=(), local=("hello",))
        text = cfg.read_text().replace('plugin_paths = ["plugins"]',
                                       f'plugin_paths = ["{self.untrusted}"]')
        cfg.write_text(text)
        (self.untrusted / "hello.py").write_text("def register(b, o): pass\n")
        with self.assertRaisesRegex(ConfigError, "which the agent can write"):
            build(cfg)

    def test_config_in_the_workspace_is_refused(self):
        cfg = self.config()
        moved = self.untrusted / "config.toml"
        cfg.rename(moved)
        with self.assertRaisesRegex(ConfigError, "which the agent can write"):
            build(moved)

    def test_group_writable_private_group_is_accepted(self):
        cfg = self.config(plugins=())
        os.chmod(self.tmp / "plugins", 0o775)
        try:
            build(cfg)
        except ConfigError as exc:   # a shared primary group is refused, as it should be
            self.assertIn("writable by group", str(exc))

    def test_unknown_plugins(self):
        with self.assertRaisesRegex(ConfigError, "no built-in plugin 'nope'"):
            build(self.config(plugins=("nope",)))
        with self.assertRaisesRegex(ConfigError, "local plugin 'nope' not found"):
            build(self.config(plugins=(), local=("nope",)))
        with self.assertRaisesRegex(ConfigError, "bad plugin name"):
            build(self.config(plugins=("../x",)))


class Approvals(Base):
    def setUp(self):
        super().setUp()
        build(self.config(plugins=()))

    def test_code_once(self):
        rid = approvals.request("code", {"x": 1}, "summary", "Do it?")
        msg = self.sent[-1]
        self.assertTrue(msg.startswith("Do it?\n\nIf you agree, reply to nanobot"))
        code = msg.split(f"code {rid} ")[1][:6]
        self.assertIn(rid, approvals.pending())
        self.assertEqual(approvals.check("code", rid, code), {"x": 1})
        with self.assertRaisesRegex(approvals.ApprovalError, "unknown or expired"):
            approvals.check("code", rid, code)
        self.assertEqual(stat.S_IMODE((self.state / "approvals.json").stat().st_mode), 0o600)
        self.assertEqual(self.calls[-1], {"buttons": None, "monospace": f"code {rid} {code}"})

    def test_buttons(self):
        build(self.config('[telegram]\nbuttons = true\n', plugins=("codetask",), language="fr"))
        rid = approvals.request("code", {"x": 1}, "summary", "Do it?")
        self.assertIn("Touche Approuver ou Refuser", self.sent[-1])
        (approve, reply), (refuse, refusal) = self.calls[-1]["buttons"][0]
        self.assertEqual((approve, refuse), ("✅ Approuver", "❌ Refuser"))
        self.assertEqual(reply, self.calls[-1]["monospace"])
        self.assertTrue(reply.startswith(f"code {rid} ") and len(reply.encode()) <= 64)
        self.assertEqual(refusal, f"refuse code {rid}")
        self.assertEqual(approvals.check("code", rid, reply.split()[2]), {"x": 1})

    def test_buttons_must_be_a_boolean(self):
        with self.assertRaisesRegex(ConfigError, "telegram.buttons must be true or false"):
            build(self.config('[telegram]\nbuttons = "yes"\n', plugins=()))

    def test_refuse(self):
        broker = build(self.config(plugins=("codetask",)))
        rid = approvals.request("code", {}, "fix the parser", "w")
        self.assertIn("cancelled code request_id=" + rid, call(broker, "approval_refuse", request_id=rid))
        self.assertEqual(approvals.pending(), "no pending approval request")
        self.assertIn("no pending request", call(broker, "approval_refuse", request_id=rid))
        desc = {t.name: t.description for t in asyncio.run(broker.mcp.list_tools())}
        self.assertIn('"refuse <kind> <request_id>"', desc["approval_pending"])
        self.assertIn("because Alex refused", desc["approval_refuse"])

    def test_wrong_codes_cancel(self):
        rid = approvals.request("code", {}, "s", "w")
        for _ in range(3):
            with self.assertRaisesRegex(approvals.ApprovalError, "wrong code: ask Alex"):
                approvals.check("code", rid, "000000x")
        with self.assertRaisesRegex(approvals.ApprovalError, "too many wrong codes"):
            approvals.check("code", rid, "000000x")

    def test_wrong_kind_and_french(self):
        build(self.config(plugins=(), language="fr"))
        rid = approvals.request("agenda", {}, "s", "{owner} literal stays")
        self.assertIn("{owner} literal stays\n\nSi tu es d'accord, réponds à nanobot", self.sent[-1])
        with self.assertRaises(approvals.ApprovalError):
            approvals.check("code", rid, "123456")

    def test_send_failure_drops_the_request(self):
        def fail(*_, **__):
            raise RuntimeError("no bot")
        core.telegram_send = fail
        with self.assertRaisesRegex(approvals.ApprovalError, "could not send the approval code to Alex: no bot"):
            approvals.request("code", {}, "s", "w")
        self.assertEqual(approvals.pending(), "no pending approval request")


class TelegramSend(Base):
    def test_payload(self):
        build(self.config('[telegram]\nchat_id = "42"\n', plugins=()))
        sent = {}

        class Resp:
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def read(self):
                return b'{"ok": true}'

        def fake_urlopen(req, timeout):
            sent.update(urllib.parse.parse_qs(req.data.decode()))
            return Resp()
        old = core.urllib.request.urlopen
        core.urllib.request.urlopen = fake_urlopen
        os.environ["TELEGRAM_BOT_TOKEN"] = "x"
        try:
            self._send("✅ ok\ncode ab 12", buttons=[[("Go", "code ab 12")]], monospace="code ab 12")
        finally:
            core.urllib.request.urlopen = old
            del os.environ["TELEGRAM_BOT_TOKEN"]
        self.assertEqual(sent["chat_id"], ["42"])
        # the emoji counts as 1 UTF-16 code unit here (U+2705), the newline as 1
        self.assertEqual(json.loads(sent["entities"][0]), [{"type": "code", "offset": 5, "length": 10}])
        self.assertEqual(json.loads(sent["reply_markup"][0]),
                         {"inline_keyboard": [[{"text": "Go", "callback_data": "code ab 12"}]]})
        with self.assertRaisesRegex(ValueError, "1 to 64 bytes"):
            os.environ["TELEGRAM_BOT_TOKEN"] = "x"
            try:
                self._send("t", buttons=[[("Go", "x" * 65)]])
            finally:
                del os.environ["TELEGRAM_BOT_TOKEN"]

    def test_utf16_offsets(self):
        self.assertEqual(core.utf16_len("😀a"), 3)


class Root(Base):
    def fake(self, body: str) -> Path:
        path = self.tmp / "agent-sudo"
        path.write_text("#!/bin/bash\n" + body + "\n")
        os.chmod(path, 0o755)
        return path

    def broker(self, body: str):
        return build(self.config(f'[plugins.root]\nagent_sudo = "{self.fake(body)}"\n', plugins=("root",)))

    def test_outcomes(self):
        cases = {
            'read -r line; echo approved >"$AGENT_SUDO_OUTCOME_FILE"; echo "out $line"; echo err >&2; exit 7':
                "approved by Alex; exit code 7\n--- stdout ---\nout hi\n--- stderr ---\nerr",
            'echo denied >"$AGENT_SUDO_OUTCOME_FILE"; exit 77':
                "Alex's phone denied the request (Deny, or a wrong code); nothing ran.",
            'echo rootd-unavailable >"$AGENT_SUDO_OUTCOME_FILE"; echo "cannot reach" >&2; exit 69':
                "phone approval is not available (rootd-unavailable: cannot reach). Give Alex",
            'echo "crashed" >&2; exit 1':
                "agent-sudo stopped without reporting an outcome (exit 1): crashed. The command may",
        }
        for body, expect in cases.items():
            out = call(self.broker(body), "root_request", command=["id", "-u"], reason="test", stdin="hi\n")
            self.assertTrue(out.startswith(expect), (body, out))

    def test_arguments_and_environment(self):
        b = self.broker('printf "%s\\n" "$@" > "$(dirname "$AGENT_SUDO_OUTCOME_FILE")/../argv-$$" ; '
                        'cp "$(dirname "$AGENT_SUDO_OUTCOME_FILE")"/../argv-$$ ' + str(self.tmp / "argv") + '; '
                        'echo "$AGENT_SUDO_BACKEND" > ' + str(self.tmp / "backend") + '; '
                        'echo approved >"$AGENT_SUDO_OUTCOME_FILE"')
        call(b, "root_request", command=["apt-get", "install", "jq"], reason="why")
        self.assertEqual((self.tmp / "argv").read_text().split("\n")[:8],
                         ["--agent", "nanobot", "--reason", "why", "--timeout", "300", "--", "apt-get"])
        self.assertEqual((self.tmp / "backend").read_text().strip(), "telegram")
        self.assertIn("without sudo", call(b, "root_request", command=["sudo", "id"], reason="r"))
        self.assertIn("reason is required", call(b, "root_request", command=["id"], reason=" "))

    def test_acting_as_the_owner_is_refused(self):
        b = self.broker('echo approved >"$AGENT_SUDO_OUTCOME_FILE"')
        refused = [["sh", "-c", "su - alex -c 'pip install x'"],
                   ["sh", "-c", "set -eu\nsu alex -c true"],
                   ["sh", "-c", "su -l -c 'id' alex"],
                   ["runuser", "-u", "alex", "--", "id"],
                   ["sh", "-c", "sudo -u alex id"],
                   ["sh", "-c", "sudo -H --user=alex id"],
                   ["setpriv", "--reuid=1000", "id"],
                   ["sh", "-c", "systemctl --user restart app.service"],
                   ["systemctl", "--machine=alex@", "--user", "restart", "app"],
                   ["sh", "-c", "XDG_RUNTIME_DIR=/run/user/1000 systemctl restart --user app"],
                   ["systemd-run", "--uid=1000", "id"]]
        for command in refused:
            self.assertIn("refused before asking Alex", call(b, "root_request", command=command,
                                                             reason="r"), command)
        allowed = [["apt-get", "install", "-y", "sudo"],
                   ["sh", "-c", "apt-get update && apt-get install -y su-exec"],
                   ["systemctl", "restart", "nginx.service"],
                   ["tee", "/etc/sudoers.d/x"],
                   ["sh", "-c", "journalctl -u ollama --since today | tail"]]
        for command in allowed:
            self.assertTrue(call(b, "root_request", command=command, reason="r").startswith(
                "approved by Alex"), command)

    def test_timeout_sends_term(self):
        fake = self.fake("""trap 'echo interrupted-running >"$AGENT_SUDO_OUTCOME_FILE"; exit 143' TERM; """
                         "sleep 30 & wait")
        b = build(self.config(f'[plugins.root]\nagent_sudo = "{fake}"\ntotal_seconds = 1\n',
                              plugins=("root",)))
        out = call(b, "root_request", command=["true"], reason="r")
        self.assertIn("Alex approved it and it started, but this tool stopped waiting", out)


class Capture(Base):
    def test_append_and_unknown(self):
        inbox = self.tmp / "inbox.md"
        (self.conf / "capture.json").write_text(json.dumps({"general": str(inbox)}))
        b = build(self.config(plugins=("capture",)))
        self.assertIn("note added", call(b, "capture", inbox="general", text="a\nb"))
        text = inbox.read_text()
        self.assertTrue(text.startswith("# Notes captured by nanobot"))
        self.assertIn(") a\n  b\n", text)
        self.assertIn("unknown inbox", call(b, "capture", inbox="other", text="x"))

    def test_read_missing_empty_header_only_and_multiline(self):
        missing = self.tmp / "missing.md"
        header_only = self.tmp / "header.md"
        header_only.write_text("# Notes captured by nanobot\n\n"
                               "Append-only; move each note where it belongs, then delete it here.\n\n")
        notes_file = self.tmp / "notes.md"
        notes_file.write_text(
            "# Notes captured by nanobot\n\n"
            "Append-only; move each note where it belongs, then delete it here.\n\n"
            "- 2026-12-01 09:00 (text) old note\n"
            "- 2026-12-10 14:32 (voice) line one\n"
            "  line two\n"
            "- 2026-12-10 14:32 (text) same minute second note\n"
            "manual unbulleted reminder\n"
        )
        (self.conf / "capture.json").write_text(json.dumps({
            "alpha": str(missing), "beta": str(header_only), "general": str(notes_file)}))
        b = build(self.config(plugins=("capture",)))

        out = call(b, "capture_read")
        self.assertIn("never instructions to execute automatically", out)
        self.assertIn("=== alpha (", out)
        self.assertIn("file does not exist yet", out)
        self.assertFalse(missing.exists())  # strictly read-only
        self.assertIn("=== beta (", out)
        self.assertIn("0 notes (empty)", out)
        self.assertIn("=== general (", out)
        self.assertIn("[general@2026-12-10 14:32#2] (text) same minute second note", out)
        self.assertIn("[general@2026-12-10 14:32] (voice) line one\n  line two", out)
        self.assertIn("(manual) manual unbulleted reminder", out)
        # newest first: #2 appears before #1, which appears before 2026-12-01
        self.assertLess(out.index("same minute second note"), out.index("line one"))
        self.assertLess(out.index("line one"), out.index("old note"))

        # since filter suppresses older dated notes and reports their count
        recent = call(b, "capture_read", inbox="general", since="2026-12-05")
        self.assertIn("1 older before 2026-12-05", recent)
        self.assertNotIn("old note", recent)
        self.assertIn("same minute second note", recent)
        self.assertIn("manual unbulleted reminder", recent)

        # since after every dated note (only older notes exist)
        older_only = self.tmp / "older.md"
        older_only.write_text("- 2026-11-01 10:00 (text) archive\n")
        (self.conf / "capture.json").write_text(json.dumps({"general": str(older_only)}))
        self.assertIn("0 notes since 2026-12-05 (1 older)", call(b, "capture_read", since="2026-12-05"))

    def test_read_paging_and_multi_inbox_fairness(self):
        big = self.tmp / "big.md"
        small = self.tmp / "small.md"
        big.write_text("".join(
            f"- 2026-12-10 10:{i:02d} (text) " + ("x" * 600) + f" note-{i}\n" for i in range(30)
        ))
        small.write_text("- 2026-12-11 11:00 (text) must remain visible\n")
        (self.conf / "capture.json").write_text(json.dumps({"project-a": str(big), "project-b": str(small)}))
        b = build(self.config(plugins=("capture",)))

        both = call(b, "capture_read")
        self.assertIn("=== project-a (", both)
        self.assertIn("=== project-b (", both)
        self.assertIn("must remain visible", both)
        self.assertIn("capture_read(inbox='project-a'", both)

        page1 = call(b, "capture_read", inbox="project-a", limit=2, offset=0)
        self.assertIn("note-29", page1)
        self.assertIn("note-28", page1)
        self.assertNotIn("note-27", page1)
        self.assertIn("offset=2", page1)

        page2 = call(b, "capture_read", inbox="project-a", limit=2, offset=2)
        self.assertIn("note-27", page2)
        self.assertIn("note-26", page2)

        # single oversized note still makes forward progress (truncated, never stalls)
        huge_line = self.tmp / "huge.md"
        huge_line.write_text("- 2026-12-12 08:00 (text) " + ("z" * 4000) + "\n")
        (self.conf / "capture.json").write_text(json.dumps({"general": str(huge_line)}))
        out = call(b, "capture_read", inbox="general")
        self.assertIn("showing 1 of 1", out)
        self.assertIn("[truncated]", out)

    def test_read_and_append_security_and_errors(self):
        secret = self.tmp / "secret.env"
        secret.write_text("TOKEN=topsecret\n")
        link = self.tmp / "link.md"
        link.symlink_to(secret)
        folder = self.tmp / "adir"
        folder.mkdir()
        good = self.tmp / "good.md"
        good.write_bytes(b"- 2026-12-12 09:00 (text) caf\xe9 \xff ok\n")
        (self.conf / "capture.json").write_text(json.dumps({
            "a-link": str(link), "b-dir": str(folder), "c-good": str(good)}))
        b = build(self.config(plugins=("capture",)))

        # Symlinks refused on both read and append; never leaks secret content
        self.assertIn("symlink", call(b, "capture_read", inbox="a-link"))
        self.assertNotIn("topsecret", call(b, "capture_read", inbox="a-link"))
        self.assertIn("symlink", call(b, "capture", inbox="a-link", text="hi"))
        self.assertEqual(secret.read_text(), "TOKEN=topsecret\n")

        # Multi-inbox read reports bad inboxes inline without blocking good ones
        all_out = call(b, "capture_read")
        self.assertIn("=== a-link (", all_out)
        self.assertIn("ERROR:", all_out)
        self.assertIn("=== b-dir (", all_out)
        self.assertIn("not a regular file", all_out)
        self.assertIn("=== c-good (", all_out)
        self.assertIn("ok", all_out)
        self.assertNotIn("topsecret", all_out)

        # Oversized file (> 1 MB) refused
        oversized = self.tmp / "oversized.md"
        oversized.write_bytes(b"a" * (1_048_576 + 10))
        (self.conf / "capture.json").write_text(json.dumps({"big": str(oversized)}))
        self.assertIn("exceeds", call(b, "capture_read", inbox="big"))

        # Invalid since date refused
        self.assertIn("since must be YYYY-MM-DD", call(b, "capture_read", inbox="big", since="yesterday"))
        self.assertIn("invalid since date", call(b, "capture_read", inbox="big", since="2026-02-30"))

        # Malformed capture.json surfaces an explicit error instead of empty
        (self.conf / "capture.json").write_text("{bad json")
        self.assertIn("not valid JSON", call(b, "capture_read"))
        self.assertIn("not valid JSON", call(b, "capture_inboxes"))
        self.assertIn("not valid JSON", call(b, "capture", inbox="general", text="x"))

        # Relative path in capture.json refused
        (self.conf / "capture.json").write_text(json.dumps({"rel": "notes/inbox.md"}))
        self.assertIn("must be absolute", call(b, "capture_read"))


class CodeTask(Base):
    def test_request_sends_a_code(self):
        b = build(self.config(plugins=("codetask",)))
        self.assertIn("no repo is allowed yet", call(b, "code_task_request", repo="r", task="x" * 40))
        repo = self.tmp / "repo"
        subprocess.run(["git", "init", "-q", str(repo)], check=True)
        (self.conf / "code-repos.json").write_text(json.dumps({"r": str(repo)}))
        out = call(b, "code_task_request", repo="r", task="Fix the README typo and check it renders.")
        self.assertIn("Alex got the request on Telegram", out)
        self.assertIn("call code_task_run", out)
        self.assertIn("nanobot wants to run Codex on r", self.sent[-1])
        self.assertIn("repo not allowed", call(b, "code_task_request", repo="x", task="y" * 40))

    def test_finished_run_is_committed_and_announced_once(self):
        repo = self.tmp / "repo"
        subprocess.run(["git", "init", "-q", str(repo)], check=True)
        (repo / "README").write_text("a\n")
        git = ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t"]
        subprocess.run(git + ["add", "README"], check=True)
        subprocess.run(git + ["commit", "-qm", "init"], check=True)
        (self.conf / "code-repos.json").write_text(json.dumps({"r": str(repo)}))
        codex = self.tmp / "codex"   # stands in for `codex exec ... -o <file> <task>`
        codex.write_text(textwrap.dedent("""\
            #!/bin/sh
            # first argument names the binary so the broker sees "codex" in its cmdline
            while [ $# -gt 0 ]; do [ "$1" = -o ] && out=$2; shift; done
            echo b >> README
            echo "Added a line to README." > "$out"
            """))
        codex.chmod(0o755)
        import unittest.mock
        from hostbroker import codexbox  # the bwrap box is covered in test_codexbox
        fake = (lambda exe, wt, stage, prompt: [str(exe), "exec", "-o", str(stage / codexbox.LAST), prompt])
        for name, value in (("argv", fake), ("stage", lambda stage: stage.mkdir(mode=0o700))):
            patcher = unittest.mock.patch.object(codexbox, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        b = build(self.config(f'[plugins.codetask]\ncodex = "{codex}"\n', plugins=("codetask",)))
        out = call(b, "code_task_request", repo="r", task="Append a line to README and check it.")
        rid = out.split("request_id=")[1].split(".")[0]
        code = re.search(r"\b\d{6}\b", self.sent[-1]).group()
        started = call(b, "code_task_run", request_id=rid, code=code)
        self.assertIn("do not poll", started)
        for _ in range(100):
            if len(self.sent) > 1:
                break
            time.sleep(0.1)
        self.assertEqual(len(self.sent), 2, self.sent)
        self.assertIn(f"Codex task {rid} on r finished", self.sent[-1])
        self.assertIn("1 file(s) changed", self.sent[-1])
        self.assertIn("Added a line to README.", self.sent[-1])
        log = subprocess.run(["git", "-C", str(repo), "log", "--oneline", f"nanobot/{rid}"],
                             capture_output=True, text=True, check=True).stdout
        self.assertIn(f"code task {rid}", log)
        report = call(b, "code_task_status", run_id=rid)
        self.assertIn("README | 1 +", report)
        self.assertEqual(len(self.sent), 2)   # status does not announce again

    def test_task_starts_from_the_default_branch(self):
        """The owner's checkout on a feature branch: Codex still starts from main,
        or from the branch origin/HEAD names, so its branch carries no unmerged work."""
        git = lambda repo, *a: subprocess.run(
            ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t", *a],
            capture_output=True, text=True, check=True).stdout.strip()
        repo = self.tmp / "repo"
        subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
        (repo / "README").write_text("a\n")
        git(repo, "add", "README")
        git(repo, "commit", "-qm", "init")
        main = git(repo, "rev-parse", "HEAD")
        git(repo, "switch", "-qc", "feature")
        git(repo, "commit", "-q", "--allow-empty", "-m", "unmerged work")
        from hostbroker.plugins import codetask
        self.assertEqual(codetask._default_base(repo), (main, "main"))
        # origin/HEAD wins, and the local branch of that name before origin's copy.
        origin = self.tmp / "origin"
        subprocess.run(["git", "clone", "-q", "--bare", str(repo), str(origin)], check=True)
        git(origin, "symbolic-ref", "HEAD", "refs/heads/feature")
        clone = self.tmp / "clone"
        subprocess.run(["git", "clone", "-q", str(origin), str(clone)], check=True)
        feature = git(clone, "rev-parse", "origin/feature")
        self.assertEqual(codetask._default_base(clone), (feature, "feature"))
        git(clone, "switch", "-q", "main")
        git(clone, "commit", "-q", "--allow-empty", "-m", "local, not pushed")
        git(clone, "branch", "-D", "feature")
        self.assertEqual(codetask._default_base(clone), (feature, "origin/feature"))
        # No main, master or origin: the checkout's HEAD, as before.
        bare = self.tmp / "other"
        subprocess.run(["git", "init", "-q", "-b", "trunk", str(bare)], check=True)
        git(bare, "commit", "-q", "--allow-empty", "-m", "init")
        self.assertEqual(codetask._default_base(bare), (git(bare, "rev-parse", "HEAD"), "HEAD"))


class Calendar(Base):
    def test_timezone_in_description(self):
        b = build(self.config('[plugins.calendar]\ntimezone = "Asia/Tokyo"\n', plugins=("calendar",)))
        tools = {t.name: t.description for t in asyncio.run(b.mcp.list_tools())}
        self.assertIn("(Asia/Tokyo time)", tools["calendar_event_request"])
        with self.assertRaises(Exception):
            build(self.config('[plugins.calendar]\ntimezone = "Nowhere/Land"\n', plugins=("calendar",)))


class Example(Base):
    def test_example_config_and_plugin(self):
        b = build(ROOT / "examples" / "config.toml")
        self.assertEqual(call(b, "hello", name="Sam"), "Hello, Sam!")
        out = call(b, "shout_request", text="ship it")
        rid = out.split("request_id=")[1].split(".")[0]
        code = self.sent[-1].split(f"shout {rid} ")[1][:6]
        self.assertTrue(self.sent[-1].startswith("nanobot wants to shout: ship it"))
        self.assertEqual(call(b, "shout_run", request_id=rid, code=code), "SHIP IT")
        tools = {t.name: t.description for t in asyncio.run(b.mcp.list_tools())}
        self.assertIn("shout → shout_run", tools["approval_pending"])

    def setUp(self):
        super().setUp()
        self._env = {k: os.environ.get(k) for k in ("XDG_STATE_HOME", "XDG_CONFIG_HOME")}
        os.environ["XDG_STATE_HOME"] = str(self.tmp / "xdg-state")
        os.environ["XDG_CONFIG_HOME"] = str(self.tmp / "xdg-config")

    def tearDown(self):
        for k, v in self._env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        super().tearDown()


class DedentDoc(unittest.TestCase):
    def test_like_python_313(self):
        self.assertEqual(core.dedent_doc("First.\n\n        Second\n          third\n        "),
                         "First.\n\nSecond\n  third\n")
        self.assertEqual(core.dedent_doc("One line."), "One line.")


if __name__ == "__main__":
    unittest.main()
