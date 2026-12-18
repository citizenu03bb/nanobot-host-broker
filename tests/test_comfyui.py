"""Exercise both ComfyUI broker tools without Telegram, a GPU or a live server."""

import hashlib
import importlib.util
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

try:
    import httpx
    from PIL import Image
    HAS_COMFYUI_DEPS = True
except ModuleNotFoundError:
    httpx = None
    Image = None
    HAS_COMFYUI_DEPS = False

from hostbroker import core
from hostbroker.loader import ConfigError
from hostbroker.plugins import comfyui as plugin


@unittest.skipUnless(HAS_COMFYUI_DEPS, "comfyui extra (httpx, pillow) not installed")
class Base(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.out = root / "media"
        self.out.mkdir()
        self.workflow = root / "graph.json"
        self.graph = {"42": {"class_type": "TextEncoder", "inputs": {"caption": "old"}},
                      "9": {"inputs": {"model": "local"}}}
        self.workflow.write_text(json.dumps(self.graph))
        self.workflow.chmod(0o600)
        self.options = dict(base_url="http://127.0.0.1:8123/", workflow="graph.json",
                            prompt_node="42", prompt_input="caption", output_dir=str(self.out))
        self.enterContext(patch.object(
            plugin, "settings", config_dir=root, untrusted_paths=[self.out], agent="nanobot",
        ))
        self.enterContext(patch.object(core.settings, "language", "en"))
        self.approve = self.enterContext(patch.object(plugin.approvals, "request", return_value="rid"))
        self.check = self.enterContext(patch.object(plugin.approvals, "check"))
        self.enterContext(patch.object(plugin.approvals, "sent_note", return_value="sent"))
        broker = Mock()
        broker.tool.return_value = lambda fn: setattr(self, fn.__name__, fn) or fn
        plugin.register(broker, self.options)
        broker.approval_kind.assert_called_once_with("image", "image_generate")

        self.requests = []
        self.responses = []

        def handler(request):
            self.requests.append(request)
            return self.responses.pop(0)

        client = httpx.Client
        self.enterContext(patch.object(httpx, "Client", side_effect=lambda **kw:
                                      client(transport=httpx.MockTransport(handler), **kw)))
        self.enterContext(patch.object(plugin.time, "sleep"))
        self.item = dict(type="output", filename="same #1.png", subfolder="a/b")
        buffer = io.BytesIO()
        Image.new("RGB", (2, 2)).save(buffer, "PNG")
        self.png = buffer.getvalue()

    def request(self):
        self.assertEqual(self.image_request('a "fox"'), "sent")
        self.assertEqual(self.approve.call_args.args[0], "image")
        self.check.return_value = self.approve.call_args.args[1]
        self.assertFalse(self.requests)

    def queue(self, *items):
        self.responses = [httpx.Response(200, json={"prompt_id": "job"}),
                          httpx.Response(200, json={}),
                          httpx.Response(200, json={"job": {"outputs": {"7": {"images": items}}}})]


class ComfyUI(Base):
    def test_multiple_outputs(self):
        self.request()
        self.queue(dict(self.item, type="temp"), self.item, self.item)
        self.responses.extend(httpx.Response(200, content=self.png) for _ in range(2))
        result = self.image_generate("rid", "123456")
        self.check.assert_called_once_with("image", "rid", "123456")
        paths = [Path(p) for p in json.loads(result)["media"]]
        self.assertEqual(len(set(paths)), 2)
        for path in paths:
            self.assertEqual(path.parent, self.out)
            self.assertEqual(path.suffix, ".png")
            self.assertEqual(path.read_bytes(), self.png)
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        post = self.requests[0]
        self.assertEqual((post.method, str(post.url)), ("POST", "http://127.0.0.1:8123/prompt"))
        self.graph["42"]["inputs"]["caption"] = 'a "fox"'
        self.assertEqual(json.loads(post.content), {"prompt": self.graph})
        self.assertEqual([r.url.path for r in self.requests[1:]],
                         ["/history/job", "/history/job", "/view", "/view"])
        self.assertEqual(dict(self.requests[-1].url.params), self.item)

    def test_approval_text_bilingual(self):
        with patch.object(core.settings, "language", "en"):
            self.request()
            self.assertIn("Generate locally with ComfyUI?", self.approve.call_args.args[3])
        with patch.object(core.settings, "language", "fr"):
            self.request()
            self.assertIn("Générer localement avec ComfyUI ?", self.approve.call_args.args[3])

    def test_refused_or_changed(self):
        self.request()
        self.check.side_effect = plugin.approvals.ApprovalError("denied")
        self.assertEqual(self.image_generate("rid", "bad"), "denied")
        self.check.side_effect = None
        self.graph["9"]["inputs"]["model"] = "changed"
        self.workflow.write_text(json.dumps(self.graph))
        self.assertIn("fresh approval", self.image_generate("rid", "123456"))
        self.assertFalse(self.requests)

    def test_invalid_input(self):
        self.assertIn("prompt", self.image_request(" "))
        self.options["base_url"] = "http://example.org"
        self.assertIn("plugins.comfyui", self.image_request("fox"))
        self.approve.assert_not_called()

    def test_bad_second_image_cleans_up(self):
        self.request()
        self.queue(self.item, self.item)
        self.responses.extend([httpx.Response(200, content=self.png), httpx.Response(200, text="oops")])
        self.assertIn("error", self.image_generate("rid", "123456"))
        self.assertFalse(list(self.out.iterdir()))

    def test_bad_reference(self):
        self.request()
        self.queue(dict(self.item, subfolder="../private"))
        self.assertIn("invalid", self.image_generate("rid", "123456"))
        self.assertEqual(len(self.requests), 3)

    def test_failure_states(self):
        self.request()
        self.responses = [httpx.Response(400)]
        self.assertIn("HTTP 400", self.image_generate("rid", "123456"))
        self.queue()
        self.assertIn("saved output", self.image_generate("rid", "123456"))
        self.queue()
        self.responses[-1] = httpx.Response(200, json={"job": {"status": {"status_str": "error"}}})
        self.assertIn("execution failed", self.image_generate("rid", "123456"))

    def test_timeout(self):
        self.request()
        self.queue()
        with patch.object(plugin, "time") as clock:
            clock.monotonic.side_effect = [0, 0, 1, 200]
            self.assertIn("timed out", self.image_generate("rid", "123456"))
        self.assertEqual(len(self.requests), 2)

    def test_seed_randomization_and_digest(self):
        self.graph["3"] = {"class_type": "KSampler", "inputs": {"seed": 42}}
        self.workflow.write_text(json.dumps(self.graph))
        self.options["seed_node"] = "3"
        self.options["seed_input"] = "seed"
        self.request()
        with patch.object(plugin.secrets, "randbelow", side_effect=[11111, 22222]):
            for expected_seed in (11111, 22222):
                self.requests.clear()
                self.queue(self.item)
                self.responses.append(httpx.Response(200, content=self.png))
                result = json.loads(self.image_generate("rid", "123456"))
                self.assertEqual(len(result["media"]), 1)
                posted = json.loads(self.requests[0].content)["prompt"]
                self.assertEqual(posted["3"]["inputs"]["seed"], expected_seed)
        # Changing seed_node after approval must invalidate the digest.
        self.options["seed_node"] = "9"
        self.graph["9"]["inputs"]["seed"] = 0
        self.workflow.write_text(json.dumps(self.graph))
        self.assertIn("fresh approval", self.image_generate("rid", "123456"))

    def test_invalid_seed_config(self):
        for bad_val in (True, "42", ["10", 0]):
            with self.subTest(bad_val=bad_val):
                self.graph["3"] = {"class_type": "KSampler", "inputs": {"seed": bad_val}}
                self.workflow.write_text(json.dumps(self.graph))
                self.options["seed_node"] = "3"
                self.options["seed_input"] = "seed"
                self.assertIn("plugins.comfyui", self.image_request("fox"))
        self.approve.assert_not_called()

    def test_deferred_503(self):
        self.request()
        self.responses = [httpx.Response(503, text="ComfyUI deferred")]
        self.assertIn("higher-priority GPU service", self.image_generate("rid", "123456"))


class Reference(Base):
    def setUp(self):
        super().setUp()
        self.edit = self.workflow.parent / "edit.json"
        self.edit_graph = dict(self.graph, **{"40": {"class_type": "LoadImage", "inputs": {"image": "x.png"}}})
        self.edit.write_text(json.dumps(self.edit_graph))
        self.edit.chmod(0o600)
        self.photos = self.workflow.parent / "photos"
        self.photos.mkdir()
        self.photo = self.photos / "p.jpg"
        Image.new("RGB", (4, 3), "red").save(self.photo, "JPEG")
        self.options.update(img2img_workflow="edit.json", image_node="40",
                            reference_dirs=[str(self.photos)])

    def ref_request(self, path=None):
        self.assertEqual(self.image_request("caption it", str(path or self.photo)), "sent")
        payload = self.approve.call_args.args[1]
        self.assertIn("p.jpg", self.approve.call_args.args[3])
        self.check.return_value = payload
        return payload

    def expected_name(self, prefix="nanobot"):
        png, _ = plugin.load_reference(self.options, str(self.photo))
        return f"{prefix}-{hashlib.sha256(png).hexdigest()[:24]}.png"

    def test_upload_then_prompt(self):
        payload = self.ref_request()
        self.assertEqual(payload["reference_image"], str(self.photo))
        name = self.expected_name()
        self.queue(self.item)
        self.responses.insert(0, httpx.Response(200, json={"name": name, "subfolder": "", "type": "input"}))
        self.responses.append(httpx.Response(200, content=self.png))
        result = json.loads(self.image_generate("rid", "123456"))
        self.assertEqual(len(result["media"]), 1)
        upload, post = self.requests[0], self.requests[1]
        self.assertEqual(upload.url.path, "/upload/image")
        self.assertIn(name.encode(), upload.content)
        self.assertIn(b"\x89PNG", upload.content)
        prompt = json.loads(post.content)["prompt"]
        self.assertEqual(prompt["40"]["inputs"]["image"], name)
        self.assertEqual(prompt["42"]["inputs"]["caption"], "caption it")

    def test_upload_prefix_from_agent_setting(self):
        for agent_name, expected_prefix in (("My Bot!", "mybot"), ("---", "agent")):
            with self.subTest(agent=agent_name):
                self.requests.clear()
                plugin.settings.agent = agent_name
                self.ref_request()
                name = self.expected_name(prefix=expected_prefix)
                self.queue(self.item)
                self.responses.insert(0, httpx.Response(200, json={"name": name, "subfolder": "", "type": "input"}))
                self.responses.append(httpx.Response(200, content=self.png))
                result = json.loads(self.image_generate("rid", "123456"))
                self.assertEqual(len(result["media"]), 1)
                self.assertIn(name.encode(), self.requests[0].content)

    def test_approval_reference_text_bilingual(self):
        with patch.object(core.settings, "language", "en"):
            self.ref_request()
            text = self.approve.call_args.args[3]
            self.assertIn("Generate locally with ComfyUI?", text)
            self.assertIn("Reference image: p.jpg", text)
        with patch.object(core.settings, "language", "fr"):
            self.ref_request()
            text = self.approve.call_args.args[3]
            self.assertIn("Générer localement avec ComfyUI ?", text)
            self.assertIn("Image de référence : p.jpg", text)

    def test_changed_reference_needs_fresh_approval(self):
        self.ref_request()
        Image.new("RGB", (4, 3), "blue").save(self.photo, "JPEG")
        self.assertIn("fresh approval", self.image_generate("rid", "123456"))
        self.assertFalse(self.requests)

    def test_refused_references(self):
        outside = self.workflow.parent / "secret.png"
        Image.new("RGB", (2, 2)).save(outside, "PNG")
        (self.photos / "link.png").symlink_to(outside)
        (self.photos / "notes.txt").write_text("hello")
        for path in (outside, self.photos / "link.png", self.photos / "notes.txt",
                     self.photos / "missing.png", "p.jpg"):
            with self.subTest(path=path):
                self.assertIn("refused", self.image_request("x", str(path)))
        self.approve.assert_not_called()

    def test_not_configured(self):
        del self.options["img2img_workflow"]
        self.assertIn("not configured", self.image_request("x", str(self.photo)))
        self.approve.assert_not_called()

    def test_text_only_unchanged(self):
        self.request()
        self.assertNotIn("reference_image", self.approve.call_args.args[1])

    def test_bad_upload_result(self):
        self.ref_request()
        self.responses = [httpx.Response(200, json={"name": "../other.png", "subfolder": ""})]
        self.assertIn("upload", self.image_generate("rid", "123456"))
        self.assertEqual(len(self.requests), 1)


class OptionalDependencies(unittest.TestCase):
    def test_missing_httpx_raises_config_error(self):
        with patch.dict(sys.modules, {"httpx": None}):
            with self.assertRaises(ConfigError) as ctx:
                plugin.register(Mock(), {})
        self.assertIn("httpx", str(ctx.exception))
        self.assertIn('pip install "nanobot-host-broker[comfyui]"', str(ctx.exception))

    def test_missing_pillow_raises_config_error(self):
        with patch.dict(sys.modules, {"httpx": Mock(), "PIL": None, "PIL.Image": None, "PIL.ImageOps": None}):
            with self.assertRaises(ConfigError) as ctx:
                plugin.register(Mock(), {})
        self.assertIn("pillow", str(ctx.exception))
        self.assertIn('pip install "nanobot-host-broker[comfyui]"', str(ctx.exception))

    def test_import_without_optional_deps_succeeds(self):
        spec = importlib.util.spec_from_file_location("_test_comfyui_lazy", Path(plugin.__file__))
        mod = importlib.util.module_from_spec(spec)
        with patch.dict(sys.modules, {"httpx": None, "PIL": None, "PIL.Image": None, "PIL.ImageOps": None}):
            spec.loader.exec_module(mod)
            self.assertTrue(callable(mod.register))
            with self.assertRaises(ConfigError) as ctx:
                mod.register(Mock(), {})
        self.assertIn('pip install "nanobot-host-broker[comfyui]"', str(ctx.exception))
