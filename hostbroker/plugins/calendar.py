"""calendar_list, calendar_event_request, calendar_event_create: the owner's primary
Google Calendar. Creating an event needs the owner's one-time code; events get
no attendees and sendUpdates=none, so nobody else is notified.

Options ([plugins.calendar]): timezone (IANA name, default UTC), used for
times given without one and for listing.
"""

from __future__ import annotations

from zoneinfo import ZoneInfo

from hostbroker.google import gmail, gwrite


def register(broker, options: dict) -> None:
    gwrite.TZ = options.get("timezone", "UTC")
    ZoneInfo(gwrite.TZ)                  # fail at start-up on a wrong name
    zone = gwrite.TZ

    def guard(fn, *args) -> str:
        try:
            return fn(*args)
        except (gwrite.GWriteError, gmail.GmailError, OSError) as exc:
            return f"Google error: {exc}"

    @broker.tool()
    def calendar_list(days: int = 7) -> str:
        """List events on {owner}'s primary Google Calendar for the next `days` days (max 60)."""
        return guard(gwrite.calendar_list, days)

    def calendar_event_request(title: str, start: str, end: str = "", location: str = "",
                               description: str = "") -> str:
        return guard(gwrite.event_request, title, start, end, location, description)

    calendar_event_request.__doc__ = f"""Ask {{owner}} to approve adding an event to their calendar (no invitees, nobody notified).

    start/end: "YYYY-MM-DDTHH:MM" ({zone} time) or "YYYY-MM-DD" for all-day; end
    defaults to one hour later (or the same day). Sends {{owner}} a one-time code on
    Telegram; when {{owner}} replies "agenda <request_id> <code>", call calendar_event_create.
    """
    broker.tool()(calendar_event_request)

    @broker.tool(effect="outward")
    def calendar_event_create(request_id: str, code: str) -> str:
        """Create an approved calendar event. Needs the code {owner} gave you. Never guess a code."""
        return guard(gwrite.event_create, request_id, code)

    broker.approval_kind("agenda", "calendar_event_create")
