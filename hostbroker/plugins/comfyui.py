"""Approved local image generation using an operator-supplied ComfyUI API graph."""

from __future__ import annotations

import copy
import hashlib
import importlib.util
import io
import json
import re
import secrets
import tempfile
import time
from pathlib import Path

from hostbroker import approvals, core
from hostbroker.core import settings
from hostbroker.loader import ConfigError


MAX_REFERENCE_BYTES = 20 * 1024**2

META = {
    "name": "comfyui",
    "summary": "Approved local image generation via a loopback ComfyUI API graph.",
    "extra": "comfyui",
    "options": {
        "base_url": {"type": "loopback_url", "required": True, "default": "http://127.0.0.1:8188"},
        "workflow": {"type": "config_filename", "required": True},
        "prompt_node": {"type": "str", "required": True},
        "output_dir": {"type": "output_dir", "required": True},
        "prompt_input": {"type": "str", "required": False, "default": "text"},
        "seed_node": {"type": "str", "required": False},
        "seed_input": {"type": "str", "required": False, "default": "seed"},
        "img2img_workflow": {"type": "config_filename", "required": False},
        "image_node": {"type": "str", "required": False},
        "image_input": {"type": "str", "required": False, "default": "image"},
        "reference_dirs": {"type": "list[read_dir]", "required": False},
        "timeout_seconds": {"type": "int", "min": 1, "max": 3600, "required": False, "default": 180},
    },
    "manual_steps": [
        "Install optional dependencies on the host: pip install 'nanobot-host-broker[comfyui]'.",
        "Place your exported ComfyUI API workflow JSON in <config_dir>/<workflow> (mode 0600).",
    ],
}


def check_prereqs(options: dict) -> list[dict]:
    checks: list[dict] = []
    for mod_name, pkg_label in (("httpx", "httpx"), ("PIL", "pillow")):
        ok = importlib.util.find_spec(mod_name) is not None
        checks.append({
            "name": f"python:{pkg_label}",
            "ok": ok,
            "detail": f"{pkg_label} installed" if ok else f"{pkg_label} not installed",
            "hint": "" if ok else "pip install 'nanobot-host-broker[comfyui]'",
        })
    workflow = (options or {}).get("workflow")
    if workflow:
        wf_path = settings.config_dir / str(workflow)
        ok = wf_path.is_file() and not (wf_path.stat().st_mode & 0o022)
        checks.append({
            "name": "workflow_file",
            "ok": ok,
            "detail": f"{wf_path.name} present (0600)" if ok else f"{wf_path.name} missing or group/world-writable in config_dir",
            "hint": "" if ok else f"Place {wf_path.name} in {settings.config_dir} with mode 0600",
        })
    output_dir = (options or {}).get("output_dir")
    if output_dir:
        out_path = Path(str(output_dir)).expanduser()
        ok = out_path.is_dir()
        checks.append({
            "name": "output_dir",
            "ok": ok,
            "detail": "output_dir exists" if ok else f"output_dir {output_dir} does not exist",
            "hint": "" if ok else f"Create directory {output_dir}",
        })
    return checks


def _require_deps():
    missing = []
    try:
        import httpx
    except ImportError:
        httpx = None
        missing.append("httpx")
    try:
        from PIL import Image, ImageOps
    except ImportError:
        Image = ImageOps = None
        missing.append("pillow")
    if missing:
        raise ConfigError(
            f"comfyui plugin requires optional dependencies ({', '.join(missing)}); "
            'install with: pip install "nanobot-host-broker[comfyui]"'
        )
    return httpx, Image, ImageOps


def _upload_prefix() -> str:
    raw = getattr(settings, "agent", "") or ""
    cleaned = re.sub(r"[^a-zA-Z0-9]+", "", str(raw)).lower()[:32]
    return cleaned or "agent"


def load_reference(options, raw):
    """Return (PNG bytes, sha256 of the source file) for an allowed local image."""
    _, Image, ImageOps = _require_deps()
    path = Path(raw).expanduser()
    if not path.is_absolute():
        raise ValueError("give the reference image as an absolute path")
    path = path.resolve(strict=True)
    roots = [Path(r).expanduser().resolve() for r in options.get("reference_dirs", [])]
    if not any(path.is_relative_to(r) for r in roots) or not path.is_file():
        raise ValueError("reference image must be a file under reference_dirs")
    data = path.read_bytes()
    if len(data) > MAX_REFERENCE_BYTES:
        raise ValueError("reference image exceeds 20 MiB")
    with Image.open(io.BytesIO(data), formats=["PNG", "JPEG", "WEBP"]) as image:
        image = ImageOps.exif_transpose(image).convert("RGB")
        if image.width * image.height > 40_000_000:
            raise ValueError("reference image is too large")
        buffer = io.BytesIO()
        image.save(buffer, "PNG")  # re-encoded: no metadata, known format
    return buffer.getvalue(), hashlib.sha256(data).hexdigest()


def prepare(options, prompt, reference=False):
    url = options["base_url"].rstrip("/")
    if not re.fullmatch(r"https?://(?:127\.0\.0\.1|localhost|\[::1\])(?::[0-9]{1,5})?", url):
        raise ValueError("configure a loopback ComfyUI base_url")
    root = settings.config_dir.resolve()
    workflow = options["img2img_workflow"] if reference else options["workflow"]
    path = (root / workflow).resolve()
    if (path.parent != root or not path.is_file() or path.stat().st_mode & 0o022 or
            any(path.is_relative_to(Path(p).expanduser().resolve()) for p in settings.untrusted_paths)):
        raise ValueError("install a trusted ComfyUI workflow in the broker config directory")
    graph = json.loads(path.read_text(encoding="utf-8"))
    inputs = graph[str(options["prompt_node"])]["inputs"]
    field = options.get("prompt_input", "text")
    if not isinstance(inputs[field], str):
        raise ValueError("configure a literal text input for the prompt")
    inputs[field] = prompt
    seed_target = None
    if options.get("seed_node") is not None:
        seed_node = str(options["seed_node"])
        seed_input = options.get("seed_input", "seed")
        if not isinstance(seed_input, str):
            raise ValueError("configure a string seed_input")
        seed_val = graph[seed_node]["inputs"][seed_input]
        if not isinstance(seed_val, int) or isinstance(seed_val, bool):
            raise ValueError("configure an integer seed input")
        seed_target = (seed_node, seed_input)
    image_target = None
    if reference:
        image_target = (str(options["image_node"]), options.get("image_input", "image"))
        if not isinstance(graph[image_target[0]]["inputs"][image_target[1]], str):
            raise ValueError("configure a literal image input for the reference")
    directory = Path(options["output_dir"]).expanduser().resolve(strict=True)
    timeout = int(options.get("timeout_seconds", 180))
    if not directory.is_dir() or not 1 <= timeout <= 3600:
        raise ValueError("check output_dir and timeout_seconds (1–3600)")
    digest = hashlib.sha256(
        json.dumps([url, graph, str(directory), timeout, seed_target, image_target]).encode()
    ).hexdigest()
    return url, graph, directory, timeout, seed_target, image_target, digest


def download(client, item, remaining):
    _, Image, _ = _require_deps()
    name, folder = item["filename"], item.get("subfolder", "")
    if (not name or "/" in name or folder.startswith("/") or
            any("\\" in s or s in (".", "..") or "\x00" in s for s in [name, *folder.split("/")])):
        raise ValueError("invalid ComfyUI image reference")
    params = {"filename": name, "subfolder": folder, "type": "output"}
    data = bytearray()
    with client.stream("GET", "/view", params=params, timeout=remaining()) as response:
        response.raise_for_status()
        for chunk in response.iter_bytes():
            remaining()
            if len(data) + len(chunk) > 32 * 1024**2:
                raise ValueError("image exceeds 32 MiB")
            data.extend(chunk)
    with Image.open(io.BytesIO(data), formats=["PNG", "JPEG", "WEBP"]) as image:
        suffix = {"PNG": ".png", "JPEG": ".jpg", "WEBP": ".webp"}[image.format]
        image.verify()
    return data, suffix


def generate(url, graph, directory, timeout, seed_target=None, image_target=None, reference=None):
    httpx, _, _ = _require_deps()
    graph = copy.deepcopy(graph)
    if seed_target is not None:
        seed_node, seed_input = seed_target
        graph[seed_node]["inputs"][seed_input] = secrets.randbelow(2**53)
    deadline = time.monotonic() + timeout

    def remaining():
        seconds = deadline - time.monotonic()
        if seconds <= 0:
            raise TimeoutError
        return seconds

    with httpx.Client(base_url=url, trust_env=False, follow_redirects=False) as client:
        if image_target is not None:
            # Content-addressed name: a re-run overwrites instead of piling up inputs.
            name = f"{_upload_prefix()}-{hashlib.sha256(reference).hexdigest()[:24]}.png"
            reply = client.post("/upload/image", files={"image": (name, reference, "image/png")},
                                data={"type": "input", "overwrite": "true"}, timeout=remaining())
            reply.raise_for_status()
            stored = reply.json()
            if stored.get("name") != name or stored.get("subfolder", ""):
                raise ValueError("unexpected ComfyUI upload result")
            graph[image_target[0]]["inputs"][image_target[1]] = name
        reply = client.post("/prompt", json={"prompt": graph}, timeout=remaining())
        reply.raise_for_status()
        job = reply.json()["prompt_id"]
        if not re.fullmatch(r"[a-zA-Z0-9_-]+", job):
            raise ValueError("invalid ComfyUI prompt ID")
        while True:
            reply = client.get(f"/history/{job}", timeout=remaining())
            reply.raise_for_status()
            entry = reply.json().get(job)
            if entry is not None:
                status = entry.get("status", {})
                if status.get("status_str") in ("error", "failed", "interrupted"):
                    raise ValueError("ComfyUI execution failed; check the server log")
                if status.get("completed", "outputs" in entry):
                    break
            time.sleep(min(1, remaining()))

        items = [item for output in entry["outputs"].values()
                 for item in output.get("images", []) if item["type"] == "output"]
        if not 1 <= len(items) <= 8:
            raise ValueError("expected 1–8 saved output images from ComfyUI")
        paths = []
        try:
            for item in items:
                data, suffix = download(client, item, remaining)
                remaining()
                with tempfile.NamedTemporaryFile(dir=directory, prefix="comfyui-", suffix=suffix,
                                                 delete=False) as file:
                    paths.append(file.name)
                    file.write(data)
        except Exception:
            for path in paths:
                Path(path).unlink(missing_ok=True)
            raise
    return json.dumps({"media": paths})


def register(broker, options: dict) -> None:
    httpx, Image, _ = _require_deps()

    @broker.tool()
    def image_request(prompt: str, reference_image: str = "") -> str:
        """Ask {owner} to approve local ComfyUI image generation for this prompt.

        Only on explicit request. To edit or restyle an existing picture (a photo
        the user attached, or an earlier result), pass its absolute local path as
        reference_image; the prompt then describes the wanted result. Wait for
        approval, then call image_generate with the request_id and one-time code.
        """
        prompt = prompt.strip()
        reference_image = reference_image.strip()
        if not 1 <= len(prompt) <= 1200:
            return "provide a prompt of 1–1200 characters"
        payload = {"prompt": prompt}
        detail = ""
        if reference_image:
            if not options.get("img2img_workflow"):
                return "reference images are not configured; ask without one"
            try:
                _, payload["reference_sha256"] = load_reference(options, reference_image)
            except (OSError, ValueError, SyntaxError, Image.DecompressionBombError) as exc:
                return f"reference image refused: {exc}"
            payload["reference_image"] = str(Path(reference_image).expanduser().resolve())
            ref_label = core.t(en="Reference image:", fr="Image de référence :")
            detail = f"\n\n{ref_label} {Path(reference_image).name}"
        try:
            *_, digest = prepare(options, prompt, reference=bool(reference_image))
            payload["digest"] = digest
            header = core.t(
                en="Generate locally with ComfyUI?",
                fr="Générer localement avec ComfyUI ?",
            )
            rid = approvals.request("image", payload, prompt[:200],
                                    f"{header}\n\n{prompt}{detail}")
        except approvals.ApprovalError as exc:
            return str(exc)
        except (KeyError, TypeError, OSError, ValueError, AttributeError):
            return ("Check [plugins.comfyui], workflow file permissions, API graph, "
                    "prompt and image inputs")
        return approvals.sent_note("image", rid, "image_generate", "generate local images")

    @broker.tool(effect="write_local")
    def image_generate(request_id: str, code: str) -> str:
        """Run an approved ComfyUI prompt once. Never guess a code.

        Returns JSON with absolute local paths in media. Use that list as message
        media to deliver the images to the requesting user.
        """
        try:
            approved = approvals.check("image", request_id, code)
            source = approved.get("reference_image")
            url, graph, directory, timeout, seed_target, image_target, digest = prepare(
                options, approved["prompt"], reference=bool(source))
            if digest != approved["digest"]:
                return "ComfyUI configuration changed; request fresh approval"
            reference = None
            if source:
                reference, sha = load_reference(options, source)
                if sha != approved["reference_sha256"]:
                    return "reference image changed; request fresh approval"
            return generate(url, graph, directory, timeout, seed_target=seed_target,
                            image_target=image_target, reference=reference)
        except approvals.ApprovalError as exc:
            return str(exc)
        except (TimeoutError, httpx.TimeoutException):
            return "ComfyUI timed out; the job may still be running"
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code == 503:
                return "ComfyUI busy or deferred to higher-priority GPU service; retry later"
            return f"ComfyUI HTTP {exc.response.status_code}; check workflow and server log"
        except httpx.HTTPError:
            return "Cannot communicate with local ComfyUI"
        except (KeyError, TypeError, AttributeError, OSError, ValueError, SyntaxError,
                Image.DecompressionBombError) as exc:
            return f"ComfyUI configuration, output or file error: {exc}"

    broker.approval_kind("image", "image_generate")
