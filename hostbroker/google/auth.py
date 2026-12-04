#!/usr/bin/env python3
"""Consent for the broker's Google tokens (run by the owner, in a desktop session).

Opens Google's consent page in the browser, receives the answer on a loopback
port, and stores the refresh token in the broker's config folder.

Two separate tokens, so the read path can never carry a write scope:
  (default)  gmail-token.json         gmail.readonly only
  --write    google-write-token.json  gmail.compose + calendar.events (drafts, calendar)
  --all      both, one consent page after the other (the weekly renewal)
Each token is refused if Google grants anything other than its scopes.

Usage: python -m hostbroker.google.auth --config FILE [--write|--all] [--setup-client]

--setup-client asks for the OAuth client ID and secret (hidden input) and writes
the client file, for when the console's "Download JSON" is not available.
"""

from __future__ import annotations

import base64
import getpass
import hashlib
import http.server
import secrets
import sys
import threading
import urllib.parse
import webbrowser
from pathlib import Path

from hostbroker.core import t
from hostbroker.google import gmail, gwrite
from hostbroker.loader import ConfigError, configure


def setup_client() -> None:
    client_id = input("Client ID: ").strip()
    secret = getpass.getpass("Client secret (hidden): ").strip()
    if not client_id.endswith(".apps.googleusercontent.com") or not secret:
        raise SystemExit("That does not look like a Desktop OAuth client ID and secret.")
    gmail.save_private_json(gmail.client_file(), {"installed": {
        "client_id": client_id, "client_secret": secret,
        "auth_uri": "https://accounts.google.com/o/oauth2/auth",
        "token_uri": gmail.TOKEN_URL, "redirect_uris": ["http://localhost"],
    }})
    print(f"Saved {gmail.client_file()}")


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if "--config" not in args or args.index("--config") + 1 >= len(args):
        print(__doc__)
        return 64
    try:
        configure(Path(args[args.index("--config") + 1]))
    except ConfigError as exc:
        print(f"hostbroker: {exc}", file=sys.stderr)
        return 64
    if "--setup-client" in args:
        setup_client()
    modes = ["read", "write"] if "--all" in args else ["write"] if "--write" in args else ["read"]
    for mode in modes:
        rc = consent(mode)
        if rc:
            return rc
    return 0


def consent(mode: str) -> int:
    if mode == "write":
        scopes, token_file = gwrite.SCOPES, gwrite.token_file()
        print("\n== Drafts + calendar token (gmail.compose, calendar.events) ==")
    else:
        scopes, token_file = [gmail.SCOPE], gmail.token_file()
        print("\n== Read-only Gmail token (gmail.readonly) ==")
    try:
        client = gmail.load_client()
    except gmail.GmailError as exc:
        print(f"{exc}\nDownload the Desktop OAuth client JSON from Google Cloud and save it there.")
        return 1

    verifier = secrets.token_urlsafe(64)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    state = secrets.token_urlsafe(16)
    result: dict = {}

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            if qs.get("state", [""])[0] != state:
                self.send_response(400)
                self.end_headers()
                return
            result.update({k: v[0] for k, v in qs.items()})
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            msg = (t(en="Done, you can close this tab.", fr="C'est fait, tu peux fermer cet onglet.")
                   if "code" in result else t(en="Refused, or an error.", fr="Refusé ou erreur."))
            self.wfile.write(f"<p>{msg}</p>".encode())
            threading.Thread(target=self.server.shutdown, daemon=True).start()

        def log_message(self, *args):
            pass

    server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
    redirect = f"http://127.0.0.1:{server.server_address[1]}/"
    url = "https://accounts.google.com/o/oauth2/v2/auth?" + urllib.parse.urlencode({
        "client_id": client["client_id"], "redirect_uri": redirect, "response_type": "code",
        "scope": " ".join(scopes), "access_type": "offline", "prompt": "consent",
        "state": state, "code_challenge": challenge, "code_challenge_method": "S256",
    })
    print("Opening Google's consent page. If no browser opens, paste this URL:\n" + url)
    webbrowser.open(url)
    server.serve_forever()

    if "code" not in result:
        print(f"No authorisation: {result.get('error', 'unknown error')}")
        return 1
    token = gmail._post_form(gmail.TOKEN_URL, {
        "client_id": client["client_id"], "client_secret": client["client_secret"],
        "code": result["code"], "code_verifier": verifier, "redirect_uri": redirect,
        "grant_type": "authorization_code",
    })
    granted = token.get("scope", "").split()
    if sorted(granted) != sorted(scopes):
        print(f"Refusing: granted scopes are {granted}, expected exactly {scopes}")
        return 1
    if not token.get("refresh_token"):
        print("Google returned no refresh token; revoke the app's access in your Google account and retry.")
        return 1
    gmail.save_private_json(token_file, {"refresh_token": token["refresh_token"], "scope": " ".join(scopes)})
    if mode == "write":
        gwrite._cache.clear()
        print(f"OK: drafts + calendar token saved to {token_file}; calendar check: {gwrite.calendar_probe()}")
        return 0
    gmail._cache.clear()
    profile = gmail._get("profile")
    print(f"OK: read-only access to {profile.get('emailAddress')} "
          f"({profile.get('messagesTotal')} messages). Token saved to {gmail.token_file()}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
