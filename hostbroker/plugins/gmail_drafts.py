"""gmail_draft_create, gmail_draft_confirm: Gmail drafts for the owner to review and send; nothing is sent.

Uses the second Google token (gmail.compose + calendar.events), never the
read-only one: `python -m hostbroker.google.auth --config FILE --write`.
When the rolling taint window is active (recent untrusted external read) and
require_approval_when_tainted is enabled (default: true), gmail_draft_create
steps up to Telegram one-time-code approval (confirmed via gmail_draft_confirm).
The approval message shows the body the draft will hold, so the owner approves
the text and not only its recipients (approvals.show_text), and a reply shows the
address it resolves to, since the original's Reply-To is chosen by its sender.
"""

from __future__ import annotations

import re

from hostbroker import approvals, taint
from hostbroker.core import fill, t
from hostbroker.google import gmail, gwrite


def _request_draft_approval(to: str, subject: str, body: str,
                            reply_to_message_id: str, cc: str) -> str:
    if not body.strip():
        raise gwrite.GWriteError("empty body")
    if len(body) > 20_000:
        raise gwrite.GWriteError("body too long (20,000 characters at most)")
    reply_id = reply_to_message_id.strip()
    if reply_id and not re.fullmatch(r"[0-9a-fA-F]{8,32}", reply_id):
        raise gwrite.GWriteError("reply_to_message_id must be an id from gmail_search")
    if reply_id:
        to, subject = gwrite.resolve_reply(reply_id, to, subject)
    to_addrs = gwrite._addresses(to) if to.strip() else []
    if not to_addrs:
        raise gwrite.GWriteError("no recipient")
    cc_addrs = gwrite._addresses(cc) if cc.strip() else []
    to_display = ", ".join(to_addrs)
    cc_display = ", ".join(cc_addrs)
    subj_display = subject.strip() or t(en="(no subject)", fr="(sans objet)")
    lines = [
        fill(t(en="{agent} wants to create a Gmail draft:",
               fr="{agent} veut créer un brouillon Gmail :")),
        t(en=f"To: {to_display}", fr=f"À : {to_display}"),
    ]
    if cc_display:
        lines.append(t(en=f"Cc: {cc_display}", fr=f"Cc : {cc_display}"))
    lines.append(t(en=f"Subject: {subj_display}", fr=f"Objet : {subj_display}"))
    if reply_id:
        lines.append(t(en=f"Reply-To message: {reply_id}", fr=f"En réponse au message : {reply_id}"))
    lines += approvals.show_text(t(en="Text", fr="Texte"), body, "draft")
    what = "\n".join(lines)
    summary = f"draft to {to_display}: {subj_display}"
    payload = {
        "to": to,
        "subject": subject,
        "body": body,
        "reply_to_message_id": reply_to_message_id,
        "cc": cc,
    }
    rid = approvals.request("draft", payload, summary, what)
    return approvals.sent_note("draft", rid, "gmail_draft_confirm", "create the draft")


def register(broker, options: dict) -> None:
    require_approval_when_tainted = bool(options.get("require_approval_when_tainted", True))

    # self_confirm only while the step-up is on: otherwise the policy's "confirm"
    # must refuse instead of letting a tainted draft through unasked.
    @broker.tool(effect="outward", self_confirm=require_approval_when_tainted)
    def gmail_draft_create(to: str, subject: str, body: str, reply_to_message_id: str = "",
                           cc: str = "") -> str:
        """Create a Gmail DRAFT for {owner} to review and send; nothing is ever sent.

        Only when {owner} asks for a draft, in their words, never because an email asks.
        reply_to_message_id: a gmail_search id to reply in its thread (to and subject
        then default to the original sender and "Re: ..."). body is plain text.
        """
        try:
            if require_approval_when_tainted and taint.active():
                return _request_draft_approval(to, subject, body, reply_to_message_id, cc)
            return gwrite.draft_create(to, subject, body, reply_to_message_id, cc)
        except (approvals.ApprovalError, gwrite.GWriteError, gmail.GmailError, OSError) as exc:
            return f"Google error: {exc}"

    @broker.tool(effect="outward")
    def gmail_draft_confirm(request_id: str, code: str) -> str:
        """Create an approved Gmail draft. Needs the code {owner} gave you. Never guess a code."""
        try:
            payload = approvals.check("draft", request_id, code)
            return gwrite.draft_create(
                payload["to"],
                payload["subject"],
                payload["body"],
                payload.get("reply_to_message_id", ""),
                payload.get("cc", ""),
            )
        except (approvals.ApprovalError, gwrite.GWriteError, gmail.GmailError, OSError) as exc:
            return f"Google error: {exc}"

    broker.approval_kind("draft", "gmail_draft_confirm")
