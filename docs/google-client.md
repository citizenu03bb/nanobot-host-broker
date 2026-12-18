# Google OAuth client for the Gmail and calendar plugins

Only for the `gmail`, `gmail_drafts` and `calendar` plugins. The broker installs and runs without a Google account; skip this page if you don't use those plugins.

The broker talks to Google with your own OAuth client: a small entry in a Google Cloud project that you own. Nothing goes through a third party. You create it once, then `setup` uses it to ask for your consent.

## 1. Create a project and enable the APIs

1. Open <https://console.cloud.google.com/> with the Google account whose mail and calendar the agent will use.
2. Create a project (any name, e.g. `nanobot-broker`).
3. In **APIs & Services → Library**, enable the **Gmail API**, and the **Google Calendar API** if you use `calendar`.

## 2. Configure the consent screen

1. **APIs & Services → OAuth consent screen** (also shown as **Google Auth Platform**).
2. User type: **External**. App name and support email: anything you recognise; this screen is only shown to you.
3. **Audience → Test users**: add your own Google address.

Leave the scopes empty here: the broker asks for exactly the ones it needs at consent time, and refuses any token that carries more.

## 3. Create the client

1. **APIs & Services → Credentials → Create credentials → OAuth client ID**.
2. Application type: **Desktop app**.
3. **Download JSON**. The file contains an `"installed"` key; that is how `setup` recognises a Desktop client.

## 4. Give it to setup

```bash
~/.nanobot/venv/bin/python -m hostbroker setup --plugins gmail,calendar --google-client ~/Downloads/client_secret_XXXX.json
```

`setup` copies the client into the broker's config folder (mode 600), then opens your browser once per token: a read-only token for `gmail`, and a drafts + calendar token for `gmail_drafts` and `calendar`. Google warns that the app is not verified: that is your own app, choose **Continue**.

From an SSH session no browser opens: `setup` prints the link instead. The consent page then redirects to `127.0.0.1` on the machine that runs nanobot, so open the link in a browser on that machine.

## The 7-day limit

While the consent screen's publishing status is **Testing**, Google stops a refresh token 7 days after consent. `doctor` warns a day before. To renew both tokens:

```bash
~/.nanobot/venv/bin/python -m hostbroker.google.auth --config ~/hostbroker/config.toml --all
```

Switching the publishing status to **In production** lifts the 7-day limit for tokens obtained after the switch, so consent again once you have switched. Gmail scopes are "restricted": in production Google shows an unverified-app warning, and we have not confirmed that a single-user, unverified app is always allowed through. If consent is blocked after the switch, go back to Testing and renew weekly.

A token also stops working if you revoke the app in your Google account, change your Google password (for Gmail scopes), or leave it unused for six months. `doctor` reports it, and the command above renews it.
