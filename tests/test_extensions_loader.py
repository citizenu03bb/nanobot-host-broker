"""Hermetic tests for Phase 1 extension loading: opt-in entry_points and conf.d/."""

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

from hostbroker import core, loader  # noqa: E402
from hostbroker.loader import (  # noqa: E402
    ConfigError,
    ENTRY_POINT_GROUP,
    build,
    configure,
    load_entry_point_module,
    safe_entry_point_spec,
)


def _call(broker, tool: str, **args) -> str:
    res = asyncio.run(broker.mcp.call_tool(tool, args))
    if isinstance(res, tuple):
        res = res[1]
    if isinstance(res, dict):
        return res["result"]
    return res[0].text


def _ep(name: str, value: str) -> importlib.metadata.EntryPoint:
    return importlib.metadata.EntryPoint(name=name, value=value, group=ENTRY_POINT_GROUP)


class _ExtensionLoaderBase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="hostbroker-ext-test-"))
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
        plugins: tuple[str, ...] = (),
        local: tuple[str, ...] = (),
        conf_dir: str | None = None,
        extra_broker: str = "",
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
            """) + conf_line + textwrap.dedent(extra_broker) + "\n" + textwrap.dedent(body)
        return self._write_file(self.tmp / "config.toml", text, mode=0o600)

    def _patch_eps(self, eps: list[importlib.metadata.EntryPoint]):
        def fake_entry_points(*, group=None):
            if group == ENTRY_POINT_GROUP:
                return tuple(eps)
            return ()
        return mock.patch("hostbroker.loader.importlib.metadata.entry_points", side_effect=fake_entry_points)


class EntryPointLoaderTests(_ExtensionLoaderBase):
    def test_opt_in_entry_point_with_explicit_attr(self):
        self._track("demo_ext_mod")
        self._write_file(
            self.site / "demo_ext_mod.py",
            """\
            META = {"name": "demo_ext", "summary": "Demo extension"}

            def register(broker, options):
                @broker.tool()
                def demo_ping(msg: str) -> str:
                    \"\"\"Echo message.\"\"\"
                    return f"{options.get('prefix', 'ok')}:{msg}"
            """,
        )
        ep = _ep("demo_ext", "demo_ext_mod:register")
        cfg = self._config(
            '[plugins.demo_ext]\nprefix = "hi"\n',
            plugins=("demo_ext",),
        )
        with self._patch_eps([ep]):
            broker = build(cfg)
        self.assertEqual(_call(broker, "demo_ping", msg="world"), "hi:world")

    def test_opt_in_entry_point_module_without_attr(self):
        self._track("demo_bare_mod")
        self._write_file(
            self.site / "demo_bare_mod.py",
            """\
            def register(broker, options):
                @broker.tool()
                def bare_tool() -> str:
                    \"\"\"Return bare result.\"\"\"
                    return "bare-ok"
            """,
        )
        ep = _ep("demo_bare", "demo_bare_mod")
        cfg = self._config(plugins=("demo_bare",))
        with self._patch_eps([ep]):
            broker = build(cfg)
        self.assertEqual(_call(broker, "bare_tool"), "bare-ok")

    def test_entry_point_not_loaded_unless_opted_in(self):
        self._track("unused_ext_mod")
        sentinel = self.tmp / "unused_imported.flag"
        self._write_file(
            self.site / "unused_ext_mod.py",
            f"""\
            from pathlib import Path
            Path({str(sentinel)!r}).write_text("imported")

            def register(broker, options):
                pass
            """,
        )
        ep = _ep("unused_ext", "unused_ext_mod:register")
        cfg = self._config(plugins=())
        with self._patch_eps([ep]):
            build(cfg)
        self.assertFalse(sentinel.exists())
        self.assertNotIn("unused_ext_mod", sys.modules)

    def test_nested_package_entry_point_and_load_helper(self):
        self._track("fake_pkg")
        self._write_file(self.site / "fake_pkg" / "__init__.py", "")
        self._write_file(self.site / "fake_pkg" / "sub" / "__init__.py", "")
        self._write_file(
            self.site / "fake_pkg" / "sub" / "plugin.py",
            """\
            META = {"name": "nested_ext", "summary": "Nested"}

            def check_prereqs(options):
                return [{"name": "ok", "ok": True}]

            def custom_register(broker, options):
                @broker.tool()
                def nested_tool() -> str:
                    \"\"\"Nested tool.\"\"\"
                    return "nested-ok"
            """,
        )
        ep = _ep("nested_ext", "fake_pkg.sub.plugin:custom_register")
        mod = load_entry_point_module(ep, [self.untrusted])
        self.assertEqual(mod.META["name"], "nested_ext")
        self.assertEqual(mod.check_prereqs({}), [{"name": "ok", "ok": True}])

        cfg = self._config(plugins=("nested_ext",))
        with self._patch_eps([ep]):
            broker = build(cfg)
        self.assertEqual(_call(broker, "nested_tool"), "nested-ok")

    def test_refuses_world_writable_entry_point_before_import(self):
        self._track("unsafe_ww_mod")
        sentinel = self.tmp / "ww_side_effect.flag"
        mod_file = self._write_file(
            self.site / "unsafe_ww_mod.py",
            f"""\
            from pathlib import Path
            Path({str(sentinel)!r}).write_text("EXECUTED")

            def register(broker, options):
                pass
            """,
            mode=0o666,
        )
        os.chmod(mod_file, 0o666)
        ep = _ep("unsafe_ww", "unsafe_ww_mod:register")
        cfg = self._config(plugins=("unsafe_ww",))
        with self._patch_eps([ep]):
            with self.assertRaisesRegex(ConfigError, "writable by every user"):
                build(cfg)
        self.assertFalse(sentinel.exists(), "top-level code must not execute before _safe() check")
        self.assertNotIn("unsafe_ww_mod", sys.modules)

    def test_refuses_untrusted_path_entry_point_before_import(self):
        self._track("untrusted_ext_mod")
        sentinel = self.tmp / "untrusted_side_effect.flag"
        self._write_file(
            self.untrusted / "untrusted_ext_mod.py",
            f"""\
            from pathlib import Path
            Path({str(sentinel)!r}).write_text("EXECUTED")

            def register(broker, options):
                pass
            """,
            mode=0o600,
        )
        sys.path.insert(0, str(self.untrusted))
        importlib.invalidate_caches()
        ep = _ep("untrusted_ext", "untrusted_ext_mod:register")
        cfg = self._config(plugins=("untrusted_ext",))
        with self._patch_eps([ep]):
            with self.assertRaisesRegex(ConfigError, "which the agent can write"):
                build(cfg)
        self.assertFalse(sentinel.exists(), "top-level code in untrusted path must not execute")
        self.assertNotIn("untrusted_ext_mod", sys.modules)

    def test_refuses_nested_unsafe_child_without_importing_parent_or_child(self):
        self._track("nested_bad_pkg")
        parent_sentinel = self.tmp / "parent_side_effect.flag"
        child_sentinel = self.tmp / "child_side_effect.flag"
        self._write_file(
            self.site / "nested_bad_pkg" / "__init__.py",
            f"""\
            from pathlib import Path
            Path({str(parent_sentinel)!r}).write_text("PARENT_EXECUTED")
            """,
            mode=0o600,
        )
        child_file = self._write_file(
            self.site / "nested_bad_pkg" / "sub" / "mod.py",
            f"""\
            from pathlib import Path
            Path({str(child_sentinel)!r}).write_text("CHILD_EXECUTED")

            def register(broker, options):
                pass
            """,
            mode=0o666,
        )
        self._write_file(self.site / "nested_bad_pkg" / "sub" / "__init__.py", "", mode=0o600)
        os.chmod(child_file, 0o666)

        ep = _ep("nested_bad", "nested_bad_pkg.sub.mod:register")
        with self.assertRaisesRegex(ConfigError, "writable by every user"):
            safe_entry_point_spec(ep, [self.untrusted])
        self.assertFalse(parent_sentinel.exists(), "parent __init__.py must not execute during validation")
        self.assertFalse(child_sentinel.exists(), "child module must not execute during validation")
        self.assertNotIn("nested_bad_pkg", sys.modules)
        self.assertNotIn("nested_bad_pkg.sub.mod", sys.modules)

    def test_refuses_world_writable_parent_package_dir_before_import(self):
        self._track("bad_dir_pkg")
        sentinel = self.tmp / "bad_dir_side_effect.flag"
        pkg_dir = self.site / "bad_dir_pkg"
        self._write_file(
            pkg_dir / "__init__.py",
            f"""\
            from pathlib import Path
            Path({str(sentinel)!r}).write_text("EXECUTED")
            """,
            mode=0o600,
        )
        self._write_file(
            pkg_dir / "ext.py",
            "def register(broker, options): pass\n",
            mode=0o600,
        )
        os.chmod(pkg_dir, 0o777)
        try:
            ep = _ep("bad_dir_ext", "bad_dir_pkg.ext:register")
            with self.assertRaisesRegex(ConfigError, "writable by every user"):
                safe_entry_point_spec(ep, [self.untrusted])
            self.assertFalse(sentinel.exists())
            self.assertNotIn("bad_dir_pkg", sys.modules)
        finally:
            os.chmod(pkg_dir, 0o700)

    def test_refuses_missing_or_non_file_entry_point_spec(self):
        with self.assertRaisesRegex(ConfigError, "not found"):
            safe_entry_point_spec(_ep("missing", "nonexistent_demo_pkg.mod:register"), [self.untrusted])
        with self.assertRaisesRegex(ConfigError, "no file on disk"):
            safe_entry_point_spec(_ep("builtin_mod", "sys:register"), [self.untrusted])

        # Namespace package (no __init__.py) has no file origin on disk
        self._track("ns_only_pkg")
        ns_dir = self.site / "ns_only_pkg"
        ns_dir.mkdir(mode=0o700)
        self._write_file(ns_dir / "mod.py", "def register(broker, options): pass\n")
        importlib.invalidate_caches()
        with self.assertRaisesRegex(ConfigError, "no file on disk"):
            safe_entry_point_spec(_ep("ns_ext", "ns_only_pkg.mod:register"), [self.untrusted])

    def test_refuses_duplicate_entry_point_names(self):
        eps = [
            _ep("dup_ext", "pkg_a:register"),
            _ep("dup_ext", "pkg_b:register"),
        ]
        cfg = self._config(plugins=("dup_ext",))
        with self._patch_eps(eps):
            with self.assertRaisesRegex(ConfigError, "duplicate entry point for plugin 'dup_ext'"):
                build(cfg)


class ConfDirLoaderTests(_ExtensionLoaderBase):
    def test_conf_dir_absent_is_allowed_and_sets_settings(self):
        cfg = self._config(conf_dir="conf.d")
        configure(cfg)
        self.assertEqual(core.settings.conf_dir, (self.tmp / "conf.d").resolve())
        broker = build(cfg)
        self.assertIsNotNone(broker)

    def test_conf_dir_omitted_clears_settings(self):
        cfg = self._config(conf_dir=None)
        configure(cfg)
        self.assertIsNone(core.settings.conf_dir)

    def test_conf_dir_inside_untrusted_refused_even_when_missing(self):
        cfg = self._config(conf_dir=str(self.untrusted / "future_conf_d"))
        with self.assertRaisesRegex(ConfigError, "which the agent can write"):
            configure(cfg)

    def test_conf_dir_file_not_directory_refused(self):
        self._write_file(self.tmp / "not_a_dir", "hello\n", mode=0o600)
        cfg = self._config(conf_dir="not_a_dir")
        with self.assertRaisesRegex(ConfigError, "not a directory"):
            configure(cfg)

    def test_conf_dir_unsafe_permissions_refused(self):
        conf_d = self.tmp / "conf.d"
        conf_d.mkdir(mode=0o700)
        os.chmod(conf_d, 0o777)
        try:
            cfg = self._config(conf_dir="conf.d")
            with self.assertRaisesRegex(ConfigError, "writable by every user"):
                configure(cfg)
        finally:
            os.chmod(conf_d, 0o700)

    def test_conf_d_enabled_and_disabled_plugins(self):
        self._track("ext_enabled_mod")
        self._track("ext_disabled_mod")
        disabled_sentinel = self.tmp / "disabled_loaded.flag"

        self._write_file(
            self.site / "ext_enabled_mod.py",
            """\
            def register(broker, options):
                @broker.tool()
                def enabled_tool() -> str:
                    \"\"\"Enabled tool.\"\"\"
                    return f"val={options.get('count', 0)}"
            """,
        )
        self._write_file(
            self.site / "ext_disabled_mod.py",
            f"""\
            from pathlib import Path
            Path({str(disabled_sentinel)!r}).write_text("LOADED")

            def register(broker, options):
                @broker.tool()
                def disabled_tool() -> str:
                    \"\"\"Disabled tool.\"\"\"
                    return "no"
            """,
        )
        conf_d = self.tmp / "conf.d"
        conf_d.mkdir(mode=0o700)
        self._write_file(
            conf_d / "ext_enabled.toml",
            """\
            enabled = true

            [options]
            count = 7
            """,
        )
        self._write_file(
            conf_d / "ext_disabled.toml",
            """\
            enabled = false

            [options]
            count = 99
            """,
        )
        eps = [
            _ep("ext_enabled", "ext_enabled_mod:register"),
            _ep("ext_disabled", "ext_disabled_mod:register"),
        ]
        cfg = self._config(conf_dir="conf.d")
        with self._patch_eps(eps):
            broker = build(cfg)
        tools = {t.name for t in asyncio.run(broker.mcp.list_tools())}
        self.assertIn("enabled_tool", tools)
        self.assertNotIn("disabled_tool", tools)
        self.assertEqual(_call(broker, "enabled_tool"), "val=7")
        self.assertFalse(disabled_sentinel.exists())

    def test_deterministic_load_order(self):
        order_log = self.tmp / "load_order.log"

        def make_ext_mod(mod_name: str, label: str):
            self._track(mod_name)
            self._write_file(
                self.site / f"{mod_name}.py",
                f"""\
                from pathlib import Path

                def register(broker, options):
                    with open({str(order_log)!r}, "a") as fh:
                        fh.write("{label}\\n")
                """,
            )

        make_ext_mod("ord_cfg_second", "cfg:second")
        make_ext_mod("ord_cfg_first", "cfg:first")
        make_ext_mod("ord_confd_b", "confd:beta")
        make_ext_mod("ord_confd_a", "confd:alpha")
        self._write_file(
            self.plugins_dir / "local_last.py",
            f"""\
            def register(broker, options):
                with open({str(order_log)!r}, "a") as fh:
                    fh.write("local:last\\n")
            """,
        )

        conf_d = self.tmp / "conf.d"
        conf_d.mkdir(mode=0o700)
        # Write beta before alpha to ensure sorting is by filename, not mtime
        self._write_file(conf_d / "beta_ext.toml", "enabled = true\n")
        self._write_file(conf_d / "alpha_ext.toml", "enabled = true\n")

        eps = [
            _ep("cfg_second", "ord_cfg_second:register"),
            _ep("cfg_first", "ord_cfg_first:register"),
            _ep("beta_ext", "ord_confd_b:register"),
            _ep("alpha_ext", "ord_confd_a:register"),
        ]
        cfg = self._config(
            plugins=("cfg_second", "cfg_first"),
            local=("local_last",),
            conf_dir="conf.d",
        )
        with self._patch_eps(eps):
            build(cfg)
        self.assertEqual(
            order_log.read_text().splitlines(),
            ["cfg:second", "cfg:first", "confd:alpha", "confd:beta", "local:last"],
        )

    def test_conflict_with_config_toml_plugins_refused(self):
        conf_d = self.tmp / "conf.d"
        conf_d.mkdir(mode=0o700)
        self._write_file(conf_d / "gmail.toml", "enabled = false\n")
        cfg = self._config(plugins=("gmail",), conf_dir="conf.d")
        with self.assertRaisesRegex(ConfigError, "already declared"):
            build(cfg)

    def test_conflict_with_config_toml_local_plugins_refused(self):
        self._write_file(self.plugins_dir / "my_local.py", "def register(b, o): pass\n")
        conf_d = self.tmp / "conf.d"
        conf_d.mkdir(mode=0o700)
        self._write_file(conf_d / "my_local.toml", "enabled = true\n")
        cfg = self._config(local=("my_local",), conf_dir="conf.d")
        with self.assertRaisesRegex(ConfigError, "already declared"):
            build(cfg)

    def test_conflict_with_config_toml_plugin_options_table_refused(self):
        conf_d = self.tmp / "conf.d"
        conf_d.mkdir(mode=0o700)
        self._write_file(conf_d / "demo_ext.toml", "enabled = true\n")
        cfg = self._config('[plugins.demo_ext]\nkey = "val"\n', conf_dir="conf.d")
        with self.assertRaisesRegex(ConfigError, "already declared"):
            build(cfg)

    def test_conf_d_validation_errors(self):
        conf_d = self.tmp / "conf.d"
        conf_d.mkdir(mode=0o700)

        # Invalid identifier stem
        bad_stem = self._write_file(conf_d / "bad-name.toml", "enabled = true\n")
        cfg = self._config(conf_dir="conf.d")
        with self.assertRaisesRegex(ConfigError, "bad plugin name"):
            build(cfg)
        bad_stem.unlink()

        # Unknown top-level key
        unknown = self._write_file(conf_d / "demo_ext.toml", "enabled = true\nextra = 1\n")
        with self.assertRaisesRegex(ConfigError, "unknown key"):
            build(cfg)
        unknown.unlink()

        # Missing enabled
        no_enabled = self._write_file(conf_d / "demo_ext.toml", "[options]\na = 1\n")
        with self.assertRaisesRegex(ConfigError, "'enabled' must be true or false"):
            build(cfg)
        no_enabled.unlink()

        # Non-bool enabled
        bad_enabled = self._write_file(conf_d / "demo_ext.toml", 'enabled = "yes"\n')
        with self.assertRaisesRegex(ConfigError, "'enabled' must be true or false"):
            build(cfg)
        bad_enabled.unlink()

        # Non-table options
        bad_opts = self._write_file(conf_d / "demo_ext.toml", 'enabled = true\noptions = "nope"\n')
        with self.assertRaisesRegex(ConfigError, "'options' must be a table"):
            build(cfg)
        bad_opts.unlink()

    def test_conf_d_unsafe_file_permissions_refused(self):
        conf_d = self.tmp / "conf.d"
        conf_d.mkdir(mode=0o700)
        bad_file = self._write_file(conf_d / "demo_ext.toml", "enabled = false\n", mode=0o666)
        os.chmod(bad_file, 0o666)
        cfg = self._config(conf_dir="conf.d")
        with self.assertRaisesRegex(ConfigError, "writable by every user"):
            build(cfg)

    def test_conf_d_symlink_into_untrusted_refused(self):
        conf_d = self.tmp / "conf.d"
        conf_d.mkdir(mode=0o700)
        target = self._write_file(self.untrusted / "evil.toml", "enabled = false\n", mode=0o600)
        (conf_d / "demo_ext.toml").symlink_to(target)
        cfg = self._config(conf_dir="conf.d")
        with self.assertRaisesRegex(ConfigError, "which the agent can write"):
            build(cfg)


if __name__ == "__main__":
    unittest.main()
