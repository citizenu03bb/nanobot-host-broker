"""calendar_list, calendar_event_request, calendar_event_create: the owner's primary
Google Calendar. Creating an event needs the owner's one-time code; events get
no attendees and sendUpdates=none, so nobody else is notified.

Options ([plugins.calendar]): timezone (IANA name, default UTC), used for
times given without one and for listing.
"""

from __future__ import annotations

from zoneinfo import ZoneInfo

from hostbroker.google import gmail, gwrite

META = {
    "name": "calendar",
    "summary": "Read and create approved events on the owner's primary Google Calendar.",
    "extra": None,
    "options": {
        "timezone": {"type": "str", "required": False, "default": "UTC"},
    },
    "manual_steps": [
        "Save a Google Desktop OAuth client JSON as <config_dir>/gmail-client.json (mode 0600).",
        "Run on the host: python -m hostbroker.google.auth --config <config.toml> --write",
    ],
}


def check_prereqs(options: dict) -> list[dict]:
    client_ok = gmail.client_file().is_file()
    token_ok = gwrite.token_file().is_file()
    tz = str((options or {}).get("timezone", "UTC"))
    try:
        ZoneInfo(tz)
        tz_ok = True
        tz_detail = f"valid timezone {tz}"
    except Exception:
        tz_ok = False
        tz_detail = f"invalid timezone {tz!r}"
    return [
        {
            "name": "oauth_client",
            "ok": client_ok,
            "detail": "gmail-client.json present" if client_ok else "gmail-client.json missing",
            "hint": "" if client_ok else "Save Desktop OAuth client JSON in config_dir/gmail-client.json (mode 0600)",
        },
        {
            "name": "oauth_write_token",
            "ok": token_ok,
            "detail": "google-write-token.json present" if token_ok else "google-write-token.json missing",
            "hint": "" if token_ok else "Run: python -m hostbroker.google.auth --config <config.toml> --write",
        },
        {
            "name": "timezone",
            "ok": tz_ok,
            "detail": tz_detail,
            "hint": "" if tz_ok else "Set timezone to a valid IANA name (e.g. UTC, Europe/Paris)",
        },
    ]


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
