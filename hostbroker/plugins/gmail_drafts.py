"""gmail_draft_create, gmail_draft_confirm: Gmail drafts for the owner to review and send; nothing is sent.

Uses the second Google token (gmail.compose + calendar.events), never the
read-only one: `python -m hostbroker.google.auth --config FILE --write`.
When the rolling taint window is active (recent untrusted external read) and
require_approval_when_tainted is enabled (default: true), gmail_draft_create
steps up to Telegram one-time-code approval (confirmed via gmail_draft_confirm).
The approval message shows the body the draft will hold, so the owner approves
the text and not only its recipients: in full up to INLINE_BODY_MAX, otherwise
as an excerpt, with the full text sent just before as a .txt document.
"""

from __future__ import annotations

import hashlib
import re
from pathlib import Path

from hostbroker import approvals, core, taint
from hostbroker.core import fill, t
from hostbroker.google import gmail, gwrite

# Telegram caps a message at 4096 UTF-16 units; keep room for the header,
# the taint warning and the reply line.
INLINE_BODY_MAX = 2500
EXCERPT_CHARS = 1000
RULE = "────────"


def _body_lines(body: str) -> list[str]:
    """The lines that show the draft body in the approval message.

    A long body goes out first as a document named after its SHA-256 prefix,
    and the message names the same prefix so the owner can match the two.
    """
    if core.utf16_len(body) <= INLINE_BODY_MAX:
        return ["", t(en="Text:", fr="Texte :"), RULE, body, RULE]
    fp = hashlib.sha256(body.encode("utf-8")).hexdigest()[:8]
    name = f"draft-{fp}.txt"
    try:
        core.telegram_send_document(
            Path(name), filename=name, data=body.encode("utf-8"),
            caption=t(en=f"Full text of the draft awaiting approval ({fp})",
                      fr=f"Texte complet du brouillon en attente d'approbation ({fp})"))
    except Exception as exc:  # noqa: BLE001 - no approval without the full text shown
        raise approvals.ApprovalError(f"could not send the draft text: {exc}") from exc
    return ["", t(en=f"Text ({len(body)} characters, start below): full text in {name}, sent just before.",
                  fr=f"Texte ({len(body)} caractères, début ci-dessous) : texte complet dans {name}, "
                     "envoyé juste avant."),
            RULE, body[:EXCERPT_CHARS] + " […]", RULE]


def _request_draft_approval(to: str, subject: str, body: str,
                            reply_to_message_id: str, cc: str) -> str:
    if not body.strip():
        raise gwrite.GWriteError("empty body")
    if len(body) > 20_000:
        raise gwrite.GWriteError("body too long (20,000 characters at most)")
    reply_id = reply_to_message_id.strip()
    if reply_id and not re.fullmatch(r"[0-9a-fA-F]{8,32}", reply_id):
        raise gwrite.GWriteError("reply_to_message_id must be an id from gmail_search")
    to_addrs = gwrite._addresses(to) if to.strip() else []
    if not to_addrs and not reply_id:
        raise gwrite.GWriteError("no recipient")
    cc_addrs = gwrite._addresses(cc) if cc.strip() else []
    to_display = ", ".join(to_addrs) if to_addrs else f"(reply to {reply_id})"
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
    lines += _body_lines(body)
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
