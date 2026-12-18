"""Hermetic tests for Phase 2 extension catalog, META, prereqs, and validators."""

from __future__ import annotations

import asyncio
import importlib
import importlib.metadata
import json
import os
import shutil
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from hostbroker import core, extensions_meta  # noqa: E402
from hostbroker.extensions_meta import (  # noqa: E402
    NON_MANAGED_PLUGINS,
    SENSITIVE_PATH_DENYLIST,
    ValidationError,
    is_sensitive_path,
    redact_options,
    validate_options,
)
from hostbroker.loader import ENTRY_POINT_GROUP, build  # noqa: E402


def _call_json(broker, tool: str, **args) -> dict:
    res = asyncio.run(broker.mcp.call_tool(tool, args))
    if isinstance(res, tuple):
        res = res[1]
    raw = res["result"] if isinstance(res, dict) else res[0].text
    return json.loads(raw)


def _ep(name: str, value: str) -> importlib.metadata.EntryPoint:
    return importlib.metadata.EntryPoint(name=name, value=value, group=ENTRY_POINT_GROUP)


class _CatalogBase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="hostbroker-cat-test-"))
        os.chmod(self.tmp, 0o700)
        self.state = self.tmp / "state"
        self.conf = self.tmp / "conf"
        self.conf.mkdir(mode=0o700)
        self.untrusted = self.tmp / "workspace"
        self.untrusted.mkdir(mode=0o700)
        self.site = self.tmp / "site"
        self.site.mkdir(mode=0o700)
        self.plugins_dir = self.tmp / "plugins"
        self.plugins_dir.mkdir(mode=0o700)

        self._orig_sys_path = list(sys.path)
        self._added_modules: set[str] = set()
        sys.path.insert(0, str(self.site))
        importlib.invalidate_caches()

    def tearDown(self):
        sys.path[:] = self._orig_sys_path
        for mod_name in list(sys.modules):
            if mod_name in self._added_modules or any(
                mod_name.startswith(prefix + ".") for prefix in self._added_modules
            ):
                sys.modules.pop(mod_name, None)
        importlib.invalidate_caches()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _track(self, top_name: str) -> None:
        self._added_modules.add(top_name)

    def _write_file(self, path: Path, content: str, mode: int = 0o600) -> Path:
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        path.write_text(textwrap.dedent(content))
        os.chmod(path, mode)
        return path

    def _config(
        self,
        body: str = "",
        *,
        plugins: tuple[str, ...] = ("extensions",),
        local: tuple[str, ...] = (),
        conf_dir: str | None = "conf.d",
    ) -> Path:
        conf_line = f'conf_dir = "{conf_dir}"\n' if conf_dir is not None else ""
        text = textwrap.dedent(f"""\
            [broker]
            owner = "Alex"
            state_dir = "{self.state}"
            config_dir = "{self.conf}"
            untrusted_paths = ["{self.untrusted}"]
            plugins = {json.dumps(list(plugins))}
            plugin_paths = ["plugins"]
            local_plugins = {json.dumps(list(local))}
            """) + conf_line + "\n" + textwrap.dedent(body)
        return self._write_file(self.tmp / "config.toml", text, mode=0o600)

    def _patch_eps(self, eps: list[importlib.metadata.EntryPoint]):
        def fake_entry_points(*, group=None):
            if group == ENTRY_POINT_GROUP:
                return tuple(eps)
            return ()
        return mock.patch("hostbroker.extensions_meta.importlib.metadata.entry_points", side_effect=fake_entry_points)


class ExtensionsCatalogTests(_CatalogBase):
    def test_tool_metadata_is_trusted_read(self):
        broker = build(self._config())
        self.assertEqual(broker.tool_meta["extensions_catalog"], {"trust": "trusted", "effect": "read"})
        self.assertEqual(broker.tool_meta["extension_info"], {"trust": "trusted", "effect": "read"})

    def test_catalog_lists_builtins_non_managed_and_excludes_helpers(self):
        broker = build(self._config())
        with self._patch_eps([]):
            data = _call_json(broker, "extensions_catalog")
        self.assertTrue(data["conf_dir_configured"])
        by_name = {row["name"]: row for row in data["extensions"]}

        # Helper modules excluded
        self.assertNotIn("__init__", by_name)
        self.assertNotIn("codechecks", by_name)

        # Core 6 META-equipped built-ins present and configurable when not in config.toml
        for name in ("comfyui", "gateway", "tv", "file_send", "gmail", "calendar"):
            self.assertIn(name, by_name)
            self.assertEqual(by_name[name]["source"], "builtin")
            self.assertFalse(by_name[name]["enabled"])
            self.assertEqual(by_name[name]["managed_by"], "none")
            self.assertTrue(by_name[name]["configurable"], f"{name} should be configurable")
            self.assertTrue(by_name[name]["summary"])

        # NON_MANAGED_PLUGINS are never configurable
        for name in NON_MANAGED_PLUGINS:
            self.assertIn(name, by_name)
            self.assertFalse(by_name[name]["configurable"], f"{name} must never be configurable")

        # Built-in without META is read-only (configurable=False)
        self.assertIn("github", by_name)
        self.assertFalse(by_name["github"]["configurable"])

    def test_local_plugins_are_listed_read_only(self):
        self._track("hostbroker_local")
        self._write_file(
            self.plugins_dir / "custom_local.py",
            """\
            \"\"\"Custom local helper plugin.\"\"\"

            def register(broker, options):
                @broker.tool()
                def custom_ping() -> str:
                    \"\"\"Ping.\"\"\"
                    return "pong"
            """,
        )
        broker = build(self._config(local=("custom_local",)))
        with self._patch_eps([]):
            data = _call_json(broker, "extensions_catalog")
            info = _call_json(broker, "extension_info", name="custom_local")
        by_name = {row["name"]: row for row in data["extensions"]}
        self.assertIn("custom_local", by_name)
        row = by_name["custom_local"]
        self.assertEqual(row["source"], "local")
        self.assertTrue(row["enabled"])
        self.assertEqual(row["managed_by"], "config.toml")
        self.assertFalse(row["configurable"])
        self.assertEqual(info["source"], "local")
        self.assertFalse(info["configurable"])

    def test_conf_d_managed_extension_and_info_redaction(self):
        self._track("demo_secret_mod")
        self._write_file(
            self.site / "demo_secret_mod.py",
            """\
            META = {
                "name": "demo_secret",
                "summary": "Demo extension with a sensitive option.",
                "extra": None,
                "options": {
                    "endpoint": {"type": "loopback_url", "required": True},
                    "auth_key": {"type": "str", "required": False, "sensitive": True},
                },
                "manual_steps": ["Configure auth_key locally."],
            }

            def check_prereqs(options):
                return [{"name": "endpoint", "ok": bool(options.get("endpoint")), "detail": "ok", "hint": ""}]

            def register(broker, options):
                @broker.tool()
                def demo_secret_ping() -> str:
                    \"\"\"Ping.\"\"\"
                    return "ok"
            """,
        )
        conf_d = self.tmp / "conf.d"
        conf_d.mkdir(mode=0o700)
        self._write_file(
            conf_d / "demo_secret.toml",
            """\
            enabled = true

            [options]
            endpoint = "http://127.0.0.1:9000"
            auth_key = "super-secret-value-123"
            """,
        )
        ep = _ep("demo_secret", "demo_secret_mod:register")
        with mock.patch(
            "hostbroker.loader.importlib.metadata.entry_points",
            side_effect=lambda *, group=None: (ep,) if group == ENTRY_POINT_GROUP else (),
        ):
            broker = build(self._config())

        with self._patch_eps([ep]):
            info = _call_json(broker, "extension_info", name="demo_secret")
        self.assertEqual(info["source"], "entry_point")
        self.assertTrue(info["enabled"])
        self.assertEqual(info["managed_by"], "conf.d")
        self.assertTrue(info["configurable"])
        self.assertTrue(info["prereqs_ok"])
        self.assertEqual(info["active_options"]["endpoint"], "http://127.0.0.1:9000")
        self.assertEqual(info["active_options"]["auth_key"], {"present": True})
        self.assertNotIn("super-secret-value-123", json.dumps(info))

    def test_unsafe_entry_point_never_imported_by_catalog(self):
        self._track("evil_ww_mod")
        self._track("evil_untrusted_mod")
        ww_sentinel = self.tmp / "ww_catalog.flag"
        untrusted_sentinel = self.tmp / "untrusted_catalog.flag"

        ww_file = self._write_file(
            self.site / "evil_ww_mod.py",
            f"""\
            from pathlib import Path
            Path({str(ww_sentinel)!r}).write_text("IMPORTED")
            META = {{"name": "evil_ww", "summary": "bad"}}
            """,
            mode=0o666,
        )
        os.chmod(ww_file, 0o666)

        self._write_file(
            self.untrusted / "evil_untrusted_mod.py",
            f"""\
            from pathlib import Path
            Path({str(untrusted_sentinel)!r}).write_text("IMPORTED")
            META = {{"name": "evil_untrusted", "summary": "bad"}}
            """,
            mode=0o600,
        )
        sys.path.insert(0, str(self.untrusted))
        importlib.invalidate_caches()

        eps = [
            _ep("evil_ww", "evil_ww_mod:register"),
            _ep("evil_untrusted", "evil_untrusted_mod:register"),
            _ep("dup_ext", "pkg_a:register"),
            _ep("dup_ext", "pkg_b:register"),
        ]
        broker = build(self._config())
        with self._patch_eps(eps):
            data = _call_json(broker, "extensions_catalog")
            info_ww = _call_json(broker, "extension_info", name="evil_ww")

        self.assertFalse(ww_sentinel.exists(), "world-writable entry point must NOT be imported by catalog")
        self.assertFalse(untrusted_sentinel.exists(), "untrusted entry point must NOT be imported by catalog")
        self.assertNotIn("evil_ww_mod", sys.modules)
        self.assertNotIn("evil_untrusted_mod", sys.modules)

        by_name = {row["name"]: row for row in data["extensions"]}
        for bad in ("evil_ww", "evil_untrusted", "dup_ext"):
            self.assertIn(bad, by_name)
            self.assertFalse(by_name[bad]["safe"])
            self.assertFalse(by_name[bad]["configurable"])
            self.assertFalse(by_name[bad]["prereqs_ok"])
        self.assertFalse(info_ww["safe"])
        self.assertIn("writable by every user", info_ww["error"])

    def test_extension_info_comfyui_and_unknown_name(self):
        broker = build(self._config())
        with self._patch_eps([]):
            info = _call_json(broker, "extension_info", name="comfyui")
            missing = _call_json(broker, "extension_info", name="does_not_exist")
            invalid = _call_json(broker, "extension_info", name="../bad")
        self.assertEqual(info["extra"], "comfyui")
        self.assertEqual(info["install_hint"], "pip install 'nanobot-host-broker[comfyui]'")
        self.assertIn("base_url", info["options_schema"])
        self.assertIn("workflow", info["options_schema"])
        self.assertIn("error", missing)
        self.assertIn("error", invalid)

    def test_builtin_check_prereqs_are_side_effect_free(self):
        build(self._config())
        for mod_name in ("comfyui", "gateway", "tv", "file_send", "gmail", "calendar"):
            mod = importlib.import_module(f"hostbroker.plugins.{mod_name}")
            self.assertIsInstance(mod.META, dict)
            self.assertEqual(mod.META["name"], mod_name)
            res = mod.check_prereqs({})
            self.assertIsInstance(res, list)
            self.assertTrue(len(res) >= 1, f"{mod_name}.check_prereqs returned empty list")
            for item in res:
                self.assertIn("name", item)
                self.assertIn("ok", item)
                self.assertIn("detail", item)
                self.assertIn("hint", item)
                self.assertIsInstance(item["ok"], bool)


class OptionValidatorTests(_CatalogBase):
    def test_sensitive_path_denylist(self):
        self.assertIn("~/.ssh", SENSITIVE_PATH_DENYLIST)
        self.assertIn("/etc", SENSITIVE_PATH_DENYLIST)
        for bad in (
            "/",
            "~",
            "~/.ssh",
            "~/.ssh/keys",
            "~/.gnupg",
            "~/.config",
            "~/.config/nanobot-host-broker",
            "~/.local/share/keyrings",
            "~/.nanobot/config.json",
            "~/.nanobot",
            "/etc",
            "/etc/hosts",
            "/usr/local/bin",
            str(self.untrusted),
            str(self.untrusted / "sub"),
        ):
            reason = is_sensitive_path(bad, untrusted=[self.untrusted])
            self.assertIsNotNone(reason, f"expected sensitive path refusal for {bad!r}")

        # Safe directories outside denylist and untrusted_paths are allowed
        safe_out = self.tmp / "generated"
        self.assertIsNone(is_sensitive_path(safe_out, untrusted=[self.untrusted]))
        self.assertIsNone(is_sensitive_path("~/.nanobot/media/generated/comfyui", untrusted=[self.untrusted]))

    def test_validate_options_all_types(self):
        wf = self._write_file(self.conf / "graph.json", "{}", mode=0o600)
        out_dir = str(self.tmp / "out")
        read_dir = str(self.tmp / "media")
        schema = {
            "text": {"type": "str", "required": True},
            "count": {"type": "int", "min": 1, "max": 10},
            "flag": {"type": "bool"},
            "tags": {"type": "list[str]"},
            "dirs": {"type": "list[read_dir]"},
            "devices": {"type": "table"},
            "url": {"type": "loopback_url", "required": True},
            "workflow": {"type": "config_filename", "required": True},
            "output_dir": {"type": "output_dir", "required": True},
            "read_dir": {"type": "read_dir"},
        }
        good = validate_options(
            {
                "text": "hello",
                "count": 5,
                "flag": True,
                "tags": ["a", "b"],
                "dirs": [read_dir],
                "devices": {"tv1": {"host": "192.168.1.20"}},
                "url": "http://127.0.0.1:8188",
                "workflow": wf.name,
                "output_dir": out_dir,
                "read_dir": read_dir,
            },
            schema,
            config_dir=self.conf,
            untrusted=[self.untrusted],
        )
        self.assertEqual(good["count"], 5)
        self.assertEqual(good["url"], "http://127.0.0.1:8188")

        # Loopback URLs: localhost and [::1] accepted; remote refused
        validate_options({"url": "https://localhost:8443/api"}, {"url": {"type": "loopback_url"}})
        validate_options({"url": "http://[::1]:8188"}, {"url": {"type": "loopback_url"}})
        with self.assertRaises(ValidationError):
            validate_options({"url": "http://192.168.1.10:8188"}, {"url": {"type": "loopback_url"}})
        with self.assertRaises(ValidationError):
            validate_options({"url": "https://example.com"}, {"url": {"type": "loopback_url"}})

        # Int bounds and bool rejection
        with self.assertRaises(ValidationError):
            validate_options({"n": True}, {"n": {"type": "int"}})
        with self.assertRaises(ValidationError):
            validate_options({"n": 0}, {"n": {"type": "int", "min": 1}})
        with self.assertRaises(ValidationError):
            validate_options({"n": 11}, {"n": {"type": "int", "max": 10}})

        # config_filename rejects traversal and world-writable files
        with self.assertRaises(ValidationError):
            validate_options({"wf": "../etc/passwd"}, {"wf": {"type": "config_filename"}}, config_dir=self.conf)
        bad_wf = self._write_file(self.conf / "bad.json", "{}", mode=0o666)
        os.chmod(bad_wf, 0o666)
        with self.assertRaises(ValidationError):
            validate_options(
                {"wf": bad_wf.name},
                {"wf": {"type": "config_filename"}},
                config_dir=self.conf,
                untrusted=[self.untrusted],
            )

        # output_dir / read_dir reject sensitive paths
        with self.assertRaises(ValidationError):
            validate_options({"d": "~/.ssh"}, {"d": {"type": "output_dir"}}, untrusted=[self.untrusted])
        with self.assertRaises(ValidationError):
            validate_options({"d": str(self.untrusted)}, {"d": {"type": "read_dir"}}, untrusted=[self.untrusted])

        # Unknown and missing required options
        with self.assertRaises(ValidationError):
            validate_options({"extra": 1}, {"known": {"type": "int"}})
        with self.assertRaises(ValidationError):
            validate_options({}, {"req": {"type": "str", "required": True}})

    def test_redact_options_hides_sensitive_and_secret_keys(self):
        meta = {"options": {"api_endpoint": {"type": "str"}, "custom_val": {"type": "str", "sensitive": True}}}
        redacted = redact_options(
            {"api_endpoint": "http://127.0.0.1:8000", "custom_val": "secret1", "bot_token": "tok2"},
            meta,
        )
        self.assertEqual(redacted["api_endpoint"], "http://127.0.0.1:8000")
        self.assertEqual(redacted["custom_val"], {"present": True})
        self.assertEqual(redacted["bot_token"], {"present": True})


if __name__ == "__main__":
    unittest.main()
