"""Hermetic unit tests for hostbroker.plugins.file_send and core.telegram_send_document."""

from __future__ import annotations

import io
import json
import os
import re
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from hostbroker import approvals, core
from hostbroker.core import settings
from hostbroker.plugins import file_send


class _FakeHTTPResponse:
    def __init__(self, payload: dict):
        self._raw = json.dumps(payload).encode("utf-8")

    def read(self) -> bytes:
        return self._raw

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False


class TelegramSendDocumentTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="tg-doc-")
        self.tmp = Path(self._tmp.name)
        self._old_chat = settings.telegram_chat_id
        self._old_api = settings.telegram_api
        settings.telegram_chat_id = "12345"
        settings.telegram_api = "https://api.telegram.test"

    def tearDown(self):
        settings.telegram_chat_id = self._old_chat
        settings.telegram_api = self._old_api
        self._tmp.cleanup()

    def test_multipart_upload_and_error(self):
        sample = self.tmp / 'report "final".pdf'
        sample.write_bytes(b"%PDF-1.7 hello")
        captured = {}

        def fake_urlopen(req, timeout=None):
            captured["url"] = req.full_url
            captured["content_type"] = req.get_header("Content-type")
            captured["body"] = req.data
            captured["timeout"] = timeout
            return _FakeHTTPResponse({"ok": True, "result": {"message_id": 7}})

        with patch.dict(os.environ, {"TELEGRAM_BOT_TOKEN": "tok123"}), \
             patch("urllib.request.urlopen", side_effect=fake_urlopen):
            res = core.telegram_send_document(sample, caption="Here it is")

        self.assertTrue(res["ok"])
        self.assertEqual(captured["url"], "https://api.telegram.test/bottok123/sendDocument")
        self.assertIn("multipart/form-data; boundary=hostbroker-", captured["content_type"])
        self.assertIn(b'name="chat_id"\r\n\r\n12345\r\n', captured["body"])
        self.assertIn(b'name="caption"\r\n\r\nHere it is\r\n', captured["body"])
        self.assertIn(b'filename="report _final_.pdf"', captured["body"])
        self.assertIn(b"%PDF-1.7 hello", captured["body"])

        with patch.dict(os.environ, {"TELEGRAM_BOT_TOKEN": "tok123"}), \
             patch("urllib.request.urlopen", return_value=_FakeHTTPResponse({"ok": False, "description": "too big"})):
            with self.assertRaisesRegex(RuntimeError, "too big"):
                core.telegram_send_document(sample)


class FileSendPluginTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="file-send-")
        self.tmp = Path(self._tmp.name)
        self.downloads = self.tmp / "Downloads"
        self.docs = self.tmp / "Documents"
        self.outside = self.tmp / "Outside"
        self.downloads.mkdir()
        self.docs.mkdir()
        self.outside.mkdir()

        self._old_state = settings.state_dir
        self._old_lang = settings.language
        self._old_buttons = settings.telegram_buttons
        settings.state_dir = self.tmp / "state"
        settings.language = "en"
        settings.telegram_buttons = True

        self.cfg = file_send._parse_config({
            "dirs": [str(self.downloads), str(self.docs)],
            "max_telegram_bytes": 100,
            "max_file_bytes": 1000,
            "max_depth": 2,
            "adb": "/usr/bin/adb",
            "adb_dest": "/sdcard/Download",
            "rclone": "/usr/bin/rclone",
            "rclone_remote": "gdrive:Transfers",
        })

    def tearDown(self):
        settings.state_dir = self._old_state
        settings.language = self._old_lang
        settings.telegram_buttons = self._old_buttons
        self._tmp.cleanup()

    def _capture_code(self, fn, *args, **kwargs):
        sent = {}

        def fake_send(text, buttons=None, monospace=""):
            sent["text"] = text
            sent["buttons"] = buttons
            sent["monospace"] = monospace

        with patch("hostbroker.core.telegram_send", side_effect=fake_send):
            note = fn(*args, **kwargs)
        m = re.search(r"file ([0-9a-f]+) (\d{6})", sent["monospace"])
        self.assertIsNotNone(m, f"approval code not found in {sent!r}")
        return note, sent, m.group(1), m.group(2)

    def test_file_list_filters_hidden_symlinks_and_depth(self):
        f1 = self.downloads / "older.pdf"
        f2 = self.downloads / "newer.pdf"
        hidden = self.downloads / ".secret"
        hidden_dir = self.downloads / ".ssh"
        hidden_dir.mkdir()
        (hidden_dir / "id_ed25519").write_bytes(b"key")
        sub = self.downloads / "sub"
        sub.mkdir()
        f3 = sub / "nested.txt"
        deep = sub / "d2" / "d3"
        deep.mkdir(parents=True)
        (deep / "too_deep.txt").write_bytes(b"deep")
        ext = self.outside / "leak.txt"
        ext.write_bytes(b"outside")
        (self.downloads / "link.txt").symlink_to(ext)

        f1.write_bytes(b"a" * 10)
        f2.write_bytes(b"b" * 150)  # > max_telegram_bytes -> fallback
        hidden.write_bytes(b"hidden")
        f3.write_bytes(b"c" * 20)
        os.utime(f1, (1_700_000_000, 1_700_000_000))
        os.utime(f2, (1_700_000_200, 1_700_000_200))
        os.utime(f3, (1_700_000_100, 1_700_000_100))

        with patch("hostbroker.core.run", return_value=(0, "List of devices attached\n", "")):
            out = file_send.list_files(self.cfg)

        self.assertIn("newer.pdf", out)
        self.assertIn("older.pdf", out)
        self.assertIn("nested.txt", out)
        self.assertNotIn(".secret", out)
        self.assertNotIn("id_ed25519", out)
        self.assertNotIn("too_deep.txt", out)
        self.assertNotIn("link.txt", out)
        self.assertLess(out.index("newer.pdf"), out.index("nested.txt"))
        self.assertLess(out.index("nested.txt"), out.index("older.pdf"))
        self.assertIn("fallback", out)
        self.assertIn("telegram", out)

        with patch("hostbroker.core.run", return_value=(0, "List of devices attached\n", "")):
            filtered = file_send.list_files(self.cfg, folder="Downloads", query="older")
        self.assertIn("older.pdf", filtered)
        self.assertNotIn("newer.pdf", filtered)

    def test_confinement_rejects_outside_symlink_hidden_and_empty(self):
        outside_file = self.outside / "secret.txt"
        outside_file.write_bytes(b"nope")
        with self.assertRaisesRegex(file_send.FileSendError, "outside allowed directories"):
            file_send._inspect_file(str(outside_file), self.cfg)

        sym = self.downloads / "escape.txt"
        sym.symlink_to(outside_file)
        with self.assertRaisesRegex(file_send.FileSendError, "symlink"):
            file_send._inspect_file(str(sym), self.cfg)

        hidden = self.downloads / ".env"
        hidden.write_bytes(b"KEY=1")
        with self.assertRaisesRegex(file_send.FileSendError, "hidden"):
            file_send._inspect_file(str(hidden), self.cfg)

        empty = self.downloads / "empty.txt"
        empty.write_bytes(b"")
        with self.assertRaisesRegex(file_send.FileSendError, "empty"):
            file_send._inspect_file(str(empty), self.cfg)

        huge = self.downloads / "huge.bin"
        huge.write_bytes(b"x" * 1001)
        with self.assertRaisesRegex(file_send.FileSendError, "max_file_bytes"):
            file_send._inspect_file(str(huge), self.cfg)

    def test_small_file_sends_via_telegram_after_approval(self):
        doc = self.docs / "invoice.pdf"
        doc.write_bytes(b"%PDF-1.4 small")

        note, sent, rid, code = self._capture_code(
            file_send.send_request, self.cfg, str(doc), "auto", "My invoice"
        )
        self.assertIn(f"request_id={rid}", note)
        self.assertIn("Via: Telegram", sent["text"])
        self.assertIn("invoice.pdf", sent["text"])

        with patch("hostbroker.core.telegram_send_document", return_value={"ok": True}) as mock_send:
            res = file_send.send_confirm(self.cfg, rid, code)

        self.assertIn("Sent invoice.pdf", res)
        mock_send.assert_called_once()
        _, kwargs = mock_send.call_args
        self.assertEqual(kwargs["data"], b"%PDF-1.4 small")
        self.assertEqual(kwargs["caption"], "My invoice")
        self.assertEqual(kwargs["filename"], "invoice.pdf")

    def test_large_file_falls_back_to_adb_when_online(self):
        big = self.downloads / "video.mp4"
        big.write_bytes(b"0" * 200)

        adb_devices = "List of devices attached\n192.168.1.35:36597\tdevice product:panther\n"
        with patch("hostbroker.core.run", return_value=(0, adb_devices, "")):
            _, sent, rid, code = self._capture_code(
                file_send.send_request, self.cfg, str(big), "auto", ""
            )

        self.assertIn("ADB (192.168.1.35:36597) -> /sdcard/Download/video.mp4", sent["text"])

        with patch("hostbroker.core.run", return_value=(0, "1 file pushed", "")) as mock_run:
            res = file_send.send_confirm(self.cfg, rid, code)

        self.assertIn("Pushed video.mp4", res)
        mock_run.assert_called_once_with(
            ["/usr/bin/adb", "-s", "192.168.1.35:36597", "push", str(big.resolve()), "/sdcard/Download/video.mp4"],
            timeout=300,
        )

    def test_large_file_falls_back_to_rclone_when_adb_offline(self):
        big = self.downloads / "archive.zip"
        big.write_bytes(b"Z" * 200)

        with patch("hostbroker.core.run", return_value=(0, "List of devices attached\n", "")):
            _, sent, rid, code = self._capture_code(
                file_send.send_request, self.cfg, str(big), "auto", ""
            )

        self.assertIn("rclone -> gdrive:Transfers/archive.zip", sent["text"])

        with patch("hostbroker.core.run", return_value=(0, "", "")) as mock_run:
            res = file_send.send_confirm(self.cfg, rid, code)

        self.assertIn("Uploaded archive.zip", res)
        self.assertIn("no public link created", res)
        mock_run.assert_called_once_with(
            ["/usr/bin/rclone", "copyto", "--", str(big.resolve()), "gdrive:Transfers/archive.zip"],
            timeout=300,
        )

    def test_explicit_telegram_rejects_oversized_file(self):
        big = self.downloads / "big.iso"
        big.write_bytes(b"B" * 200)
        with self.assertRaisesRegex(file_send.FileSendError, "too large for Telegram"):
            file_send.send_request(self.cfg, str(big), "telegram", "")

    def test_toctou_file_modified_after_approval_is_refused(self):
        doc = self.docs / "note.txt"
        doc.write_bytes(b"original content")

        _, _, rid, code = self._capture_code(file_send.send_request, self.cfg, str(doc), "auto", "")
        doc.write_bytes(b"tampered content")

        with patch("hostbroker.core.telegram_send_document") as mock_send:
            with self.assertRaisesRegex(file_send.FileSendError, "changed since approval"):
                file_send.send_confirm(self.cfg, rid, code)
        mock_send.assert_not_called()


if __name__ == "__main__":
    unittest.main()
