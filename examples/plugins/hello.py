"""A minimal local plugin: one read-only tool and one tool behind an approval code."""

from hostbroker import approvals
from hostbroker.core import fill, t


def register(broker, options):
    greeting = options.get("greeting", "Hello")

    @broker.tool()
    def hello(name: str) -> str:
        """Greet someone on behalf of {owner}."""
        return f"{greeting}, {name}!"

    @broker.tool()
    def shout_request(text: str) -> str:
        """Ask {owner} to approve shouting `text`. Sends {owner} a one-time code on Telegram."""
        what = fill(t(en="{agent} wants to shout: ", fr="{agent} veut crier : ")) + text[:200]
        try:
            rid = approvals.request("shout", {"text": text}, text[:100], what)
        except approvals.ApprovalError as exc:
            return str(exc)
        return f"request_id={rid}. " + fill("Ask {owner} for the code, then call shout_run.")

    @broker.tool()
    def shout_run(request_id: str, code: str) -> str:
        """Shout an approved text. Needs the code {owner} gave you. Never guess a code."""
        try:
            payload = approvals.check("shout", request_id, code)
        except approvals.ApprovalError as exc:
            return str(exc)
        return payload["text"].upper()

    broker.approval_kind("shout", "shout_run")
