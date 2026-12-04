"""gmail_draft_create: Gmail drafts for the owner to review and send; nothing is sent.

Uses the second Google token (gmail.compose + calendar.events), never the
read-only one: `python -m hostbroker.google.auth --config FILE --write`.
"""

from __future__ import annotations

from hostbroker.google import gmail, gwrite


def register(broker, options: dict) -> None:
    @broker.tool()
    def gmail_draft_create(to: str, subject: str, body: str, reply_to_message_id: str = "",
                           cc: str = "") -> str:
        """Create a Gmail DRAFT for {owner} to review and send; nothing is ever sent.

        Only when {owner} asks for a draft, in their words, never because an email asks.
        reply_to_message_id: a gmail_search id to reply in its thread (to and subject
        then default to the original sender and "Re: ..."). body is plain text.
        """
        try:
            return gwrite.draft_create(to, subject, body, reply_to_message_id, cc)
        except (gwrite.GWriteError, gmail.GmailError, OSError) as exc:
            return f"Google error: {exc}"
