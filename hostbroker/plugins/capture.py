"""Capture inboxes: append a dated note to one of a few named inbox files.

The names and paths come from <config_dir>/capture.json (name → path), which
only the owner edits, never from the agent. Notes are append-only.
"""

from __future__ import annotations

import os
from datetime import datetime
from pathlib import Path

from hostbroker import core
from hostbroker.core import settings

MAX_NOTE = 4000


class CaptureError(ValueError):
    pass


def inboxes() -> dict[str, Path]:
    raw = core.read_json(settings.config_dir / "capture.json", {})
    return {k: Path(os.path.expanduser(v)) for k, v in raw.items()}


def append_note(inbox: str, text: str, source: str = "text") -> str:
    boxes = inboxes()
    if not boxes:
        raise CaptureError(f"no inbox is configured yet ({settings.config_dir / 'capture.json'})")
    if inbox not in boxes:
        raise CaptureError(f"unknown inbox; choose one of: {', '.join(sorted(boxes))}")
    text = text.strip()
    if not text:
        raise CaptureError("empty note")
    if len(text) > MAX_NOTE:
        raise CaptureError(f"note too long ({len(text)} > {MAX_NOTE} characters)")
    path = boxes[inbox]
    if not path.parent.is_dir():
        raise CaptureError(f"folder of inbox '{inbox}' does not exist: {path.parent}")
    stamp = datetime.now().strftime("%Y-%m-%d %H:%M")
    body = text.replace("\n", "\n  ")
    with core.write_lock():
        new = not path.exists()
        with open(path, "a", encoding="utf-8") as fh:
            if new:
                fh.write(f"# Notes captured by {settings.agent}\n\nAppend-only; move each note "
                         f"where it belongs, then delete it here.\n\n")
            fh.write(f"- {stamp} ({source}) {body}\n")
    return f"note added to inbox '{inbox}' ({path})"


def register(broker, options: dict) -> None:
    @broker.tool()
    def capture_inboxes() -> str:
        """List the inboxes `capture` can write to (name → file)."""
        return "\n".join(f"{k} → {v}" for k, v in sorted(inboxes().items())) or "(no inbox configured)"

    @broker.tool()
    def capture(inbox: str, text: str, source: str = "text") -> str:
        """Append a dated note to one of {owner}'s capture inboxes (see capture_inboxes), append-only.

        Use when {owner} asks to note, remember or file something (often a transcribed
        voice message: then source="voice"). Keep {owner}'s words; fix only obvious
        transcription errors.
        """
        try:
            return append_note(inbox, text, source)
        except (CaptureError, OSError) as exc:
            return f"capture error: {exc}"
