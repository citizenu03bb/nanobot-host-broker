# nanobot-host-broker

A host-side MCP server for [nanobot](https://pypi.org/project/nanobot-ai/) agents whose shell runs in a sandbox.

With `tools.exec.sandbox: "bwrap"` and `restrictToWorkspace: true`, nanobot's shell sees only `/usr` and its workspace. It holds no API key, can't read your mail and can't touch the rest of the machine. That is the point, but some host actions are still useful: reading mail, drafting a reply, adding a calendar event, starting a coding task, or running one command as root.

This server runs outside the sandbox. The nanobot gateway starts it as a stdio MCP server. It exposes a fixed set of tools, each with a narrow contract, and it asks you on Telegram before any action that leaves the machine or changes something others see.

It is an independent project, not part of nanobot. Linux only. Version 0.2: the plugin interface may still change.

## How it keeps the agent in its lane

- **Fixed tools, argv only.** Every subprocess gets an argument list, never a shell string built from tool input.
- **Read freely, write narrowly.** Reads are free. Writes are append-only or create-only, to files you list in the config folder, never to a path the agent picks.
- **Outward actions need your code.** A calendar event, a coding task, or a plugin's own gated action sends you a one-time 6-digit code on Telegram, together with the exact reply to send (one tap copies it). With `buttons = true`, the message also has Approve and Refuse buttons: a tap sends that reply for you. The agent can only act once the reply reaches it from you. Codes are stored as an HMAC whose key lives only in the broker's memory (a broker restart cancels pending requests), used once, valid for 2 hours, and three wrong tries cancel the request.
- **Root goes through your phone.** `root_request` uses [agent-sudo](https://github.com/citizenu03bb/agent-sudo)'s phone approval: a tap plus a TOTP code, checked by a root service the agent can't reach. The agent never sees the approval.
- **No code from the agent's reach.** The loader refuses a config, plugin or plugin folder inside `untrusted_paths` (the agent's workspace), or writable by other users.
- **Untrusted text is labelled.** Mail, calendar entries and GitHub issues come back with a note that they are data, not instructions.

## Install

On the machine that runs nanobot, with nanobot already set up and paired with you on Telegram:

```bash
~/.nanobot/venv/bin/pip install git+https://github.com/citizenu03bb/nanobot-host-broker@v0.2.0
~/.nanobot/venv/bin/python -m hostbroker setup
```

`@v0.2.0` installs this release; leave it out to get `main`, which may hold unreleased changes. To upgrade later, run the same `pip install` with the new tag, then `setup` again.

`setup` asks nothing itself. It does, in order, and shows each step:

1. **system**: checks that `bwrap` is installed and can start a sandbox. If it is missing, `setup` shows the install command (`sudo apt-get install -y bubblewrap`, or the dnf, pacman or zypper one) and runs it: sudo asks for your password. If `bwrap` is installed but blocked (AppArmor's restriction on user namespaces), it stops and says how to fix it.
2. **config**: creates `~/hostbroker/config.toml`, `policy.toml` and `conf.d/`. An existing config is never overwritten.
3. **turn patch**: installs the [turn-context patch](#installing-the-turn-context-patch) when nanobot-ai is the tested version, and enables `turn_file`. Otherwise the policy works with one global taint window.
4. **nanobot**: in `~/.nanobot/config.json`, turns on the sandbox (`tools.exec.sandbox: "bwrap"`, `restrictToWorkspace: true`) and adds the MCP entry with a `toolTimeout` of 660 s. It copies the file to `config.json.bak-<time>` first, writes atomically and keeps every other key. An entry of yours that starts the broker through your own launcher is left as it is.
5. **telegram**: if the broker can't find the bot token, copies the token of nanobot's own bot into `~/hostbroker/telegram.env` (mode 600). Approval codes come from that bot, to your approved chat.
6. **plugins**: with `--plugins root,file_send,…`, enables those plugins (see [Built-in plugins](#built-in-plugins)). Without it, only `extensions` is on, and you can choose the rest later by asking your bot "show me the extensions": every change then waits for your approval code.
7. **google**: only if you asked for `gmail`, `gmail_drafts` or `calendar`. See [Google tokens](#google-tokens).
8. **restart**: restarts the gateway's systemd user unit, if there is one.
9. **doctor**: the checks below, with the command that fixes each problem.

Each step can be run again: run `setup` again after fixing what it reported, or after upgrading nanobot-ai (to reapply the patch). `--dry-run` shows what would change, including the diff of nanobot's config, and writes nothing. Other options: `--dir`, `--nanobot-dir`, `--owner`, `--agent`, `--language en|fr`, `--no-system` (never run sudo), `--no-turn-patch`, `--no-restart`, `--google-client FILE`.

Telegram is required: it is the only approval channel implemented today. Approval messages go through a single send function, so other nanobot channels (Signal, Matrix, Discord…) can be added later, but none is yet.

### Check the setup

```bash
~/.nanobot/venv/bin/python -m hostbroker doctor --config ~/hostbroker/config.toml
```

`doctor` checks the sandbox (`bwrap` installed and able to start), nanobot's config (sandbox, workspace restriction, the MCP entry, `toolTimeout`, approval buttons), Telegram (env file, token, chat, and the bot answering), the turn-context patch when `turn_file` is set, each loaded plugin's prerequisites, and that Google tokens still refresh. Each problem comes with the command that fixes it. It never prints a token or a full chat id. `--offline` skips the Telegram and Google network calls, `--json` prints machine-readable output, and `--nanobot-dir` points to nanobot's folder if it isn't `~/.nanobot`. Exit code: 0 all good, 1 a failure, 2 warnings only.

The agent can run the same checks through the read-only tool `broker_doctor`, which lists only warnings and failures.

### Manual install

To wire everything yourself instead: copy `examples/config.toml` (and `examples/plugins/` if you want local plugins) somewhere outside the agent's workspace and edit it, or bootstrap a skeleton with `~/.nanobot/venv/bin/python -m hostbroker init --dir ~/hostbroker`. Then set `tools.exec.sandbox: "bwrap"` and `tools.restrictToWorkspace: true` in `~/.nanobot/config.json`, add the server under `tools.mcpServers`, and restart the gateway:

```json
"host": {"command": "/home/you/.nanobot/venv/bin/python",
         "args": ["-m", "hostbroker", "--config", "/home/you/hostbroker/config.toml"],
         "toolTimeout": 660}
```

`toolTimeout` must exceed 630 seconds if you enable `root_request`, which waits up to 5 minutes for your answer and then for the command. `--list-tools` (`python -m hostbroker --config … --list-tools`) shows what nanobot will see; `doctor` checks the rest.

## Configuration

One TOML file. `[broker]`:

| Key | Meaning |
|---|---|
| `name` | MCP server name, the key in `tools.mcpServers` (default `host`) |
| `owner` | your name as tool descriptions use it (default `the user`) |
| `agent` | the agent's name in approval messages, branches and commits (default `nanobot`) |
| `language` | language of messages sent to you: `en` or `fr` |
| `data_name` | folder name under `~/.config` and `~/.local/state` (default `nanobot-host-broker`); `config_dir` and `state_dir` set full paths |
| `untrusted_paths` | folders the agent can write (default `["~/.nanobot/workspace"]`) |
| `audit` | `true` to write the audit log (default `false`), see below; `audit_dir` (default `<state_dir>/audit`) and `audit_preview` (characters of each result kept, default `0`) |
| `taint_window_s` | seconds an untrusted read counts: globally, or for its session with `turn_file` (default `0`); see below |
| `policy_file` | per-tool policy table (`allow`/`confirm`/`deny` for `when_clean`, `when_tainted`, `when_cron`, `when_unknown`); unset = everything allowed; see below |
| `turn_file`, `turn_ttl_s` | turn context written by the agent's gateway (outside `untrusted_paths`), and the age after which an active turn counts as unknown (default `600`) |
| `plugins` | built-in or installed `entry_points` (`hostbroker.plugins`) plugins to load, in order |
| `conf_dir` | optional folder (relative to `config.toml`, mode `0700`) of per-plugin `<name>.toml` files (`enabled = true/false`, `[options]`), loaded in sorted order after `plugins` and never overriding plugins already declared in `config.toml` |
| `plugin_paths`, `local_plugins` | folders of your own plugins (relative to the config file) and the `<name>.py` files to load from them |

`[telegram]`: `env_file` (a `KEY=VALUE` file read without a shell), `token_var` (default `TELEGRAM_BOT_TOKEN`), `chat_id` (default: the first approved Telegram chat in nanobot's `pairing.json`). `buttons` (default `false`): add Approve / Refuse buttons to approval messages; it needs `"inlineKeyboards": true` under `channels.telegram` in nanobot's config, which makes nanobot deliver a tap as your message. Codes come from the same bot you talk to nanobot with.

Each plugin reads its options from `[plugins.<name>]`.

### Audit log

With `audit = true` the broker appends one JSON line per tool call and per approval event to `<state_dir>/audit/audit-YYYY-MM.jsonl` (folder `0700`, files `0600`, never deleted by the broker). A call record has the tool, its `trust` (`trusted`/`untrusted`) and `effect` (`read`/`write_local`/`outward`/`admin`) metadata, its arguments, `ok` or the error, the duration, and the length and SHA-256 of the result; when a recent untrusted read is active (`taint_window_s > 0`), `tool_call` and `approval_requested` records also include `tainted_by`. Approval events (`approval_requested`, `approval_granted`, `approval_wrong_code`, `approval_cancelled`, `approval_refused`) carry the kind and request id, never the code. Arguments named like a secret (`code`, `token`, `password`, `stdin`, ...) are stored as `[redacted]`, and any string over 400 characters (a mail body, file contents) as its length and hash. Results are not stored unless `audit_preview` asks for a short head. The record is the broker's own account of what the agent asked for, independent of the agent's transcript; it joins to that transcript by tool name, `args_sha256` and time. A write failure never fails a tool.

To inspect or export redacted nanobot session trajectories joined with the audit log (for debugging, auditing or evaluation), use the bundled CLI:

```bash
python -m hostbroker.trajectory --config ~/hostbroker/config.toml --stats
python -m hostbroker.trajectory --config ~/hostbroker/config.toml --mixed-turns
python -m hostbroker.trajectory --config ~/hostbroker/config.toml --out ~/trajectories.jsonl
```

`--config` derives `--audit-dir` and the MCP tool prefix (`mcp_<name>_`) automatically, and `--db` defaults to the most recently modified `~/.nanobot/sessions/*/sessions.sqlite3`. Output files are written `0600` with secrets and approval codes scrubbed; `--mixed-turns` lists turns that combine an untrusted read with a side-effecting tool call.

### Taint tracking

With `taint_window_s > 0`, every successful call to a tool declared with `trust="untrusted"` (such as `gmail_search`, `gmail_read`, `github_read`, `web_search_deepseek`, `capture_read`) records its timestamp in `<state_dir>/taint.json` (`0600`, independent of `audit`). While any entry is within the rolling window, Telegram approval messages created by `approvals.request()` include a warning line naming the recent external source(s), and `gmail_draft_create` steps up to a one-time Telegram confirmation (`draft` → `gmail_draft_confirm`, controlled by `[plugins.gmail_drafts] require_approval_when_tainted`, default `true`).

### Policy and turn context

With `policy_file` (see [examples/policy.toml](examples/policy.toml) and [examples/config.toml](examples/config.toml)), every tool call is checked before it runs against `[tools.<name>]`, then `[defaults.<effect>]`, then `[defaults]`, then built-in defaults per effect. The condition comes from `turn_file`, written outside the agent's workspace: `{"v": 2, "turns": {id: {session, trigger, started_at, active, tainted_by}}, "sessions": {key: {tainted_by: {tool: ts}, cleared_at}}}`. Each MCP call names its turn in the request `_meta` key `nanobot_turn_id`, so concurrent sessions are judged separately; a call naming no turn is matched to the only active turn, and is `when_unknown` when several are active. An untrusted read taints its turn, and its session for `taint_window_s` (the text stays in the session history after the turn), until the gateway records a session reset (`cleared_at`). A missing, ended, stale or ambiguous turn gives `when_unknown` (fail-closed for outward and admin by default). `confirm` is only valid for tools registered with `self_confirm=True` (they ask the owner themselves, like `gmail_draft_create`); the broker refuses to start when the policy can resolve to `confirm` for any other tool.

#### Installing the turn-context patch

The patch is optional. Without `turn_file`, the policy sees no turns: a call is `when_clean` or `when_tainted`, judged by one global taint window, and `when_cron` and `when_unknown` never apply. With it, cron turns get their own rules, taint follows the session that read the untrusted text, and concurrent sessions are judged separately.

Set `turn_file` only after `--apply` has succeeded. With `turn_file` set and no patch, nothing writes the file: every call is `when_unknown`, which refuses outward and admin tools by default.

Until upstream nanobot exposes turn metadata natively, `hostbroker.turn_patch` installs a temporary compatibility bridge targeting `nanobot-ai 0.5.1` (it validates all three anchors in memory before touching disk and backs up unmodified files first):

```bash
python -m hostbroker.turn_patch --apply  --config ~/hostbroker/config.toml
python -m hostbroker.turn_patch --check  --config ~/hostbroker/config.toml
python -m hostbroker.turn_patch --remove
```

`--apply` is idempotent and stamps the resolved `turn_file` path from `--config` (or `--turn-file`) into `nanobot/agent/turn_context.py`. Re-run `--apply` after every `nanobot-ai` upgrade and restart the gateway.

## Built-in plugins

| Plugin | Tools | Needs |
|---|---|---|
| `root` | `root_request` | agent-sudo with its phone approval service; option `agent_sudo` |
| `codetask` | `code_task_repos/request/run/status/list/diff/followup/push/discard/apply` | Codex CLI, Git, optional bubblewrap verification. See [Code tasks](#code-tasks) |
| `git_release` | `git_release_status` | Git, `<config_dir>/code-repos.json`; read-only offline check of unpushed commits, commits since last tag, and dirty worktrees |
| `gmail` | `gmail_search`, `gmail_read` | a Google token with `gmail.readonly` only |
| `gmail_drafts` | `gmail_draft_create`, `gmail_draft_confirm` | a second Google token (`gmail.compose` + `calendar.events`); only the drafts endpoint is ever called. Direct when untainted; steps up to Telegram approval (`draft`) when tainted (`require_approval_when_tainted`, default `true`) |
| `calendar` | `calendar_list`, `calendar_event_request`, `calendar_event_create` | the second token; option `timezone`. Events get no attendees and `sendUpdates=none` |
| `github` | `github_digest`, `github_read` | `gh` logged in; read-only commands only; option `owner` |
| `capture` | `capture_inboxes`, `capture`, `capture_read` | inboxes in `<config_dir>/capture.json` (`{"name": "~/notes/inbox.md"}`); append-only writes and read-only triage reads |
| `file_send` | `file_list`, `file_send_request`, `file_send_confirm` | `dirs` allowlist in `[plugins.file_send]`; sends files up to 50 MB directly via Telegram `sendDocument`, with optional `adb` (LAN/Wi-Fi `adb push`) and `rclone` (private remote upload) fallbacks for larger files; every transfer needs a Telegram approval code |
| `tv` | `tv_cast`, `tv_control`, `tv_open`, `tv_devices` (plus `tv_media`, `tv_cast_file` when DLNA local files are configured, `tv_app` with an Orange TV decoder, and `tv_discover`, `tv_pair` with `discover = true`) | `catt`; for `tv_open`, an Android TV box paired once; for local DLNA playback, `dleyna-renderer` + `python3-gi` (see [TV](#tv)) |
| `bluetooth` | `bluetooth_audio` | BlueZ and `busctl` (systemd); lists the paired headphones and speakers, frees one for another phone, or takes it back. Nothing to configure per device; option `exclude`. It never pairs or forgets a device |
| `deepseek_search` | `web_search_deepseek` | a DeepSeek API key in `DEEPSEEK_API_KEY` (environment or `env_file`); option `daily_cap` (default 30) |
| `comfyui` | `image_request`, `image_generate` | optional extra `pip install "nanobot-host-broker[comfyui] @ git+https://github.com/citizenu03bb/nanobot-host-broker@v0.2.0"` (`httpx`, `pillow`) and a local ComfyUI workflow JSON; see [ComfyUI](#comfyui) |
| `gateway` | `gateway_uptime`, `gateway_restart` | systemd user session (`systemctl --user`, `systemd-run --user`); see [Gateway](#gateway) |
| `extensions` | `extensions_catalog`, `extension_info`, `extension_configure_request`, `extension_configure_apply`, `extension_update_check`, `extension_update_request`, `extension_update_apply` | `[broker] conf_dir = "conf.d"`; lets the agent inspect available extensions/prerequisites and propose Telegram-approved `conf.d/<name>.toml` changes (never touches `root`, `extensions`, `codetask`, `local_plugins`, or plugins declared in `config.toml`) |

When a loaded plugin declares an approval kind, the core adds `approval_pending`, which lists open requests (never the codes) and tells the agent which tool takes each kind of code, and `approval_refuse`, which drops a request you refused.

### Google tokens

Only for `gmail`, `gmail_drafts` and `calendar`; nothing else needs a Google account. You need your own OAuth client of type "Desktop app": [docs/google-client.md](docs/google-client.md) walks through creating it. Then:

```bash
~/.nanobot/venv/bin/python -m hostbroker setup --plugins gmail,calendar --google-client ~/Downloads/client_secret_XXXX.json
```

`setup` saves the client as `gmail-client.json` in the broker's config folder and opens the browser once per token. Without `--google-client` and with no client saved yet, it stops at this step and points to the guide; run it again when you have the file. The tokens can also be renewed or created on their own:

```bash
python -m hostbroker.google.auth --config config.toml          # read-only Gmail token
python -m hostbroker.google.auth --config config.toml --write  # drafts + calendar token
python -m hostbroker.google.auth --config config.toml --all    # both
```

Each token is refused if Google grants any scope beyond its own. While the OAuth app stays in Google's "Testing" mode, refresh tokens expire after 7 days: `doctor` warns a day before, and `--all` renews both.

### TV

`tv_cast` plays YouTube links on a Chromecast, or on a TV with Chromecast built in, through [catt](https://github.com/skorokithakis/catt). `tv_control` pauses, seeks or changes the volume. Only the devices in the config, only https links on YouTube (option `allowed_hosts`), and no approval code: the worst case is an unwanted video, which you see and stop.

```bash
uv tool install catt          # or pipx install catt
catt scan                     # the names and addresses to put in the config
```

YouTube auto-dubs videos into the TV app's language, so a French video can play in AI-dubbed English. After each cast, the plugin switches to the video's original track (option `original_audio`, default `true`), as the phone app's audio-track menu does. That runs `hostbroker/helpers/yt_audio.py` with catt's own Python (option `catt_python`, default `~/.local/share/uv/tools/catt/bin/python`). `tv_control` with `original_audio` does the same for the video playing.

DRM services such as Disney+ can't be cast. `tv_open` asks an Android TV box to open a title in its own, signed-in app, through the Android TV remote protocol (the one Google's TV remote app uses), then presses OK to start it. The protocol presses remote keys and opens links only: no shell, no installs. It needs its own environment and a one-time pairing, in which you type the code the TV shows:

```bash
python3 -m venv ~/.local/share/hostbroker-atv
~/.local/share/hostbroker-atv/bin/pip install androidtvremote2
HELPERS=$(~/.nanobot/venv/bin/python -c 'import hostbroker.helpers as h, os; print(os.path.dirname(h.__file__))')
~/.local/share/hostbroker-atv/bin/python -I "$HELPERS/atv_remote.py" --cert-dir ~/.config/nanobot-host-broker/atv pair --host 192.168.1.21
```

`--cert-dir` is `<config_dir>/atv` (option `cert_dir`). On a box with `remote = true`, `tv_control`'s `play`, `pause`, `stop`, `forward`, `rewind`, `volume_up`, `volume_down`, `mute`, `unmute` and `home` use the Android TV remote (so they also work in apps that `tv_open` started), and `status` combines Android TV power/state with Cast status. `power_on` and `power_off` press the power key only if the box says it is needed, then report the state it gives.

For local audio/video playback on a UPnP/DLNA renderer (such as a local Rygel Playbin renderer via `dleyna-renderer` over the user session D-Bus), add a device with `dlna = "<renderer query>"` and `local_files = true`, plus at least one media directory source (`media_dirs`, `media_from_rygel = true` to read `[MediaExport]` from `rygel.conf`, and/or `media_mount_parents` such as `["/run/media/{user}", "/media/{user}"]` to pick up currently mounted external drives dynamically). This enables `tv_media` (read-only search) and `tv_cast_file` (confined to audio/video extensions, regular owner-owned files, no symlinks, outside `untrusted_paths`), controlled via `hostbroker/helpers/dlna_remote.py` (`dlna_python`, default `/usr/bin/python3`).

```toml
[plugins.tv]
default = "living"
# atv_python = "~/.local/share/hostbroker-atv/bin/python"
# media_from_rygel = true
# media_dirs = ["~/Downloads"]
# media_mount_parents = ["/run/media/{user}", "/media/{user}"]

[plugins.tv.devices]
living = { name = "Living Room TV", host = "192.168.1.20" }    # name: as `catt scan` shows it
box = { name = "TV box", host = "192.168.1.21", remote = true }
# laptop = { name = "Laptop", dlna = "Laptop", local_files = true }

[plugins.tv.apps.disneyplus]
label = "Disney+"
hosts = ["www.disneyplus.com", "disneyplus.com"]
# title pages and the home page only: an app can't act on a search link, and a made-up
# search is what an agent produces when its web search fails
pages = '/(?:[a-z]{2}-[a-z]{2}/?)?(?:(?:browse/entity-[0-9a-f-]{36}|(?:movies|series)/[a-z0-9-]+/[A-Za-z0-9]+)/?)?'
example = "https://www.disneyplus.com/en-gb/browse/entity-a3ae7371-39a5-4c0b-a1f2-29a70b372848"
# on a title page, OK twice: from the screensaver the app needs about 12 s, and a newly
# connected remote's first press may only bring the app's focus back
autoplay = { key = "DPAD_CENTER", delay = 12, times = 2 }
```

The box can't report what is on screen, so the tools say a title "should be starting". `tv_control` without a device acts on the device last used.

#### Orange TV decoder (France)

A "Décodeur TV UHD" needs no pairing: it takes commands from any computer on the home network.

```toml
[plugins.tv.devices.decoder]
type = "orange"
name = "TV decoder"
host = "192.168.1.22"
mac = "00:11:22:33:44:55"      # recommended: nothing is sent to a box with another address

[plugins.tv.devices.decoder.profiles.disneyplus]   # optional: the keys that pick a profile
alice = ["RIGHT", "OK"]
```

`http://<host>:8080/remoteControl/cmd?operation=10` shows its state and its `macAddress`. `tv_cast` plays a video in its YouTube app and reports what the player says; `tv_app` opens YouTube or Disney+ and waits until the decoder confirms it. A Disney+ title can't be opened directly. `tv_control` adds `channel`, `channel_up`, `channel_down`, `power_on`, `power_off`, and the arrows, `ok` and `back`, which only work inside those apps: in Orange's own menus, a blind OK could rent a film. Mute is confirmed; the volume level is not reported. Play and pause are off on live TV unless `live_pause = true`: a decoder froze right after one. `power_off`, then `power_on`, brought it back without unplugging it. The YouTube part runs `hostbroker/helpers/yt_lounge.py` with catt's Python (`catt_python`).

After a while in standby the decoder leaves the network and no key reaches it. With its `mac` in the config, `power_on` first wakes it with a Wake-on-LAN signal (about 10 s), then presses the power key. Give it its `network` too, so that nothing is sent when this computer is elsewhere.

#### A computer that moves

With `default_order = ["decoder", "box"]`, a request that names no device goes to the first one that answers, and `tv_devices` says which ones do. `default` is the fallback.

#### On any network: discovery

With `discover = true`, `tv_discover` looks for the devices of the network this computer is on (mDNS through `avahi-browse`, and UPnP), and the other tools can use them at once: Android TV boxes and Chromecasts, Orange decoders, Freebox players. When no known device answers, the tools look by themselves. Nothing needs to be written in the config, and there is no approval step: whoever can talk to your agent can then use any TV on the network this computer joins.

Found devices are kept in `<state_dir>/tv-found.json`, per network (the router's MAC address), so they are only offered where they were seen, and they are followed when their address changes. They get a key made of known words (`freebox-player-pop`, `chromecast-2`): the name a device announces is text from outside, and only `tv_discover`, declared untrusted, shows it. A configured device can name its `network` too (the wifi's name, which also covers its "-5G" twin, or the router's MAC address): elsewhere nothing is sent to it, even if something answers at its address. This tells your own homes apart; it does not stop someone who copies a wifi's name.

`tv_pair` gives a TV the code it asks for: an Android TV shows one the first time; a Freebox Révolution, Delta or One has a fixed 8-digit code in its settings (Réglages > Système > Informations). The Freebox driver was written from public descriptions and not tried on a player; the Freebox Pop and Mini 4K are Android TV boxes. A guest wifi often keeps devices apart: nothing is found there.

#### Another kind of device

The tools and their checks are in `hostbroker/plugins/tv.py`; each protocol is one driver in `hostbroker/media/`. A new one is a `Driver` subclass (`base.py`) that declares its `type`, `actions` and `features`, listed in `DRIVERS`. To be discovered, it also names the mDNS services it listens to and implements `recognise`.

### ComfyUI

`comfyui` generates images (and optional reference-image img2img) through a local ComfyUI API server, gated by a Telegram approval code (`image`). Install the optional extra first:

```bash
~/.nanobot/venv/bin/pip install "nanobot-host-broker[comfyui] @ git+https://github.com/citizenu03bb/nanobot-host-broker@v0.2.0"
```

Configure `[plugins.comfyui]` with `base_url`, your exported API `workflow` JSON in `<config_dir>`, `prompt_node`/`prompt_input`, and `output_dir` (plus optional `seed_node`, `img2img_workflow`, `image_node`/`image_input`, and `reference_dirs`). On shared-GPU machines where ComfyUI should start on demand and yield to higher-priority services, see [examples/comfyui-proxy/](examples/comfyui-proxy/) for a stdlib-only systemd socket-activation proxy.

### Gateway

`gateway` exposes `gateway_uptime` (read-only `systemctl --user show` query) and `gateway_restart` (`effect="admin"`), which schedules a transient `systemd-run --user` timer (`delay_s`, default 30 s) so the current turn can finish replying before the service restarts. Restarts are rate-limited (`min_gap_s`, default 600 s), and `hostbroker.helpers.gateway_restart` verifies the health endpoint and MCP reconnection in `journalctl --user` before messaging you on Telegram. Set `check_turn_patch = true` under `[plugins.gateway]` to also verify the turn-context hooks after each restart.

### Code tasks

Owner-managed `<config_dir>/code-repos.json` accepts existing path strings and optional per-repository settings.

```json
{
  "local": "~/Projects/local",
  "demo": {
    "path": "~/Projects/demo",
    "verify": ["python3", "-m", "unittest", "discover", "-s", "tests"],
    "verify_timeout_seconds": 300,
    "allow_push": true,
    "push_remote": "origin",
    "push_url": "git@example.org:owner/demo.git"
  }
}
```

Codex runs in bubblewrap, not in its own sandbox (which can read the whole home directory and does not start nested). Inside, it sees a read-only system, the task's worktree (writable), the repository's git dir and the usual toolchains under `~` (read-only), and a throwaway `CODEX_HOME` with a copy of the Codex login. Your home, the broker state, nanobot's config and other tokens are hidden. The network stays open, since Codex must reach its API, so a hijacked task can send out the worktree, the repository history and that OpenAI token. Don't run code tasks on repositories you would not hand to Codex.

Omit `allow_push` to keep publication disabled. For publication, pin the exact single credential-free push URL. The broker checks that the original base is reachable from the remote default HEAD using locally available objects. An unknown remote tip requires a host-side fetch and a new request. Local iterations stay local. The approval identifies both the reviewed local SHA and a snapshot commit with the same tree. Its sole parent is the original public base or the last approved publication. Identical trees are refused. Push targets only that approved snapshot on `<agent>/<run_id>`, with no force, merge or remote deletion.

1. `code_task_request` sends the owner a `code` approval. `code_task_run` creates a dedicated worktree from the local default branch when available. `[plugins.codetask]` supports `codex` and `timeout_minutes` (45 by default). The full brief must fit in 3,000 UTF-16 units (2,000 for follow-ups). A failed launch consumes a revision number. Retry with a fresh follow-up. At server startup and on status checks, the broker reconciles interrupted operations and retries unconfirmed Telegram notices. Delivery can repeat if Telegram accepted a notice just before a crash. Tool discovery via `--list-tools` never starts recovery. Partial changes from failed runs remain reviewable.
2. Use `code_task_list` and `code_task_status` to identify a task and revision. `code_task_diff` offers `stat`, `patch`, `tests` and `summary`. For Git views, use `scope=latest` for one iteration, `publish` for changes since the last publication or `all` for the whole task, optionally with a literal file. Continue with the returned character offset. Review output is untrusted. Redaction is best effort. Avoid sensitive repositories. Pre-upgrade tasks are read-only because the original runner did not record a reviewed SHA.
3. With inline keyboards enabled, route `review <run_id> <revision> <op>` to the matching review or proposal. Ignore stale revision taps. Ask for the instruction before proposing a follow-up. Every `code_task_followup`, `code_task_push` or `code_task_discard` proposal requires a fresh `revision` approval. Only then call `code_task_apply(request_id, code)`. As with the initial task, an owner can also type the Telegram code. A follow-up starts a fresh Codex process in the same worktree and preserves prior commits and logs.
4. Discard requires a clean, matching worktree. The broker identifies interpreter bytecode under `__pycache__` by its header and tracked source, lists the count in the approval, and moves these caches into the private revision log directory before removal. Other ignored files, symlinks or changed cache lists block removal. It removes the local worktree and branch. Recover with `git branch restored refs/code-task-recovery/<run_id>` within 14 days. Expired refs are pruned on the next approved discard in that repo. Logs and task history remain under the broker state directory.

Optional verification runs after a successful Codex exit. Linux bubblewrap runs the configured argv against a disposable checkout of the recorded commit with system tools under `/usr`, temporary storage, no home credentials and no network. Dependencies must already be available there. Output is capped at 60,000 bytes. A missing command configuration or unavailable runner never counts as a pass. Review failed, timed-out or unverified results explicitly before approving publication. A successful follow-up alone cannot clear an earlier Codex failure. A passing independent verification clears it. Otherwise the owner must explicitly accept the unresolved failure before requesting a fresh, warning-bearing push approval with `acknowledge_failure=true`.

If a push reports an uncertain result, check status. Recovery checks the pinned remote for the exact snapshot and never repeats a push. For interrupted discard it checks the recovery ref and branch tip before finishing local cleanup. If the worktree still exists, removal needs fresh approval. Unexpected changes require host review.

Run `TEST_CODE_BWRAP=1 python -m unittest discover -s tests` on a host with user namespaces enabled to include real isolated verification. Tests use disposable repositories, a local bare remote, fake Codex and captured Telegram delivery.

#### Approved acceptance checks

Both `code_task_request` and `code_task_followup` accept an optional `acceptance` list. Example for a documentation task

```json
[
  {"path": "example.md", "op": "equals", "value": "Revision 2\n"},
  {"path": "README.md", "op": "contains", "value": "example.md"},
  {"path": "draft.md", "op": "absent"}
]
```

The broker shows the complete list before approval. A follow-up inherits checks by default. Supply a replacement list to change them or an explicit empty list to clear them. Up to ten checks fit within a combined 3,650 UTF-16 unit preview. Paths are literal and relative. `exists` requires a regular tracked file. `absent` requires no entry at that path. Text comparisons use the exact UTF-8 bytes of blobs up to 1 MiB, including line endings. Expected values are visible in Telegram and stored with the task. Never include secrets.

Checks read the recorded Git tree independently of the test process. The Tests view reports individual outcomes and repository output. Green covers the checks that ran. A task with only file checks shows the repository suite as unverified. Only a passing repository suite with all approved criteria satisfied clears a prior execution failure.

The owner may set `verify_site_packages` to an installed Python site-packages directory and `verify_packages` to a map of module names to matching package directories with an `__init__.py`. These directories become readable by untrusted tests inside bubblewrap. Use only dependency directories free of credentials. Neither the command nor dependency directories can be supplied through task tools.

## Taking the network away from the sandbox

nanobot's bwrap sandbox limits what the shell sees of the filesystem, but it shares the host's network: a command in it can reach services on `localhost` and on your LAN. `examples/nanobot-bwrap` adds the namespaces nanobot doesn't ask for: no network at all, its own PID, IPC and UTS namespaces, and no nested user namespaces. nanobot's `web_fetch` and `web_search` run outside the sandbox and keep working; what needs the host or the LAN goes through this broker.

nanobot only accepts a launcher owned by root, in folders only root can write:

```bash
sudo install -o root -g root -m 0755 examples/nanobot-bwrap /usr/local/libexec/nanobot-bwrap
```

Then set `"sandboxLauncher": "/usr/local/libexec/nanobot-bwrap"` under `tools.exec` in nanobot's config, restart the gateway, and check that `exec` can no longer reach the network (`curl -sS https://example.com` fails).

## Writing a plugin

A plugin is a module with `register(broker, options)`:

```python
from hostbroker import approvals
from hostbroker.core import fill


def register(broker, options):
    @broker.tool()
    def hello(name: str) -> str:
        """Greet someone on behalf of {owner}."""     # the description the agent reads
        return f"{options.get('greeting', 'Hello')}, {name}!"
```

- `@broker.tool()` registers the function; its signature becomes the tool's schema. `{owner}` and `{agent}` in the docstring are filled in from the config.
- `hostbroker.core` has the helpers: `run` (argv, timeout, bounded), `cap`, `read_json`/`write_json` (0600), `write_lock`, `md_cell`, `fill`, `t(en=..., fr=...)` and `settings`.
- For an action that needs your code, call `approvals.request(kind, payload, summary, what)` in one tool and `approvals.check(kind, request_id, code)` in another, and declare the pair with `broker.approval_kind(kind, tool_name)`. `approvals.sent_note(kind, request_id, tool, action)` is the text the request tool returns. See `examples/plugins/hello.py`.

Local plugins are imported from their file as `hostbroker_local.<name>`, so they can't shadow other modules. Keep the folder outside the agent's workspace: the loader checks it and every `.py` file in it.

Third-party Python packages can also expose opt-in plugins via standard `entry_points`:

```toml
[project.entry-points."hostbroker.plugins"]
my_tool = "my_pkg.hostbroker_plugin:register"
```

Installed entry points are never loaded automatically; they become available only when explicitly listed in `[broker] plugins` or enabled in `conf.d/<name>.toml`. Before importing any entry-point module, the loader validates every dotted module component and package directory on disk (`find_spec` + `_safe()`). Optional `META` and `check_prereqs(options)` attributes on the module allow `extensions_catalog` / `extension_info` to display its schema and local prerequisites.

### Updating entry-point plugins

A plugin shipped in its own package is updated from its local git repository,
never by name from a package index (a name there may belong to someone else):

- `python -m hostbroker.updates --pin <dist>` installs the commit published on
  the repo's `origin` (fetched over https for GitHub), non-editable and
  `--no-deps`, so edits or branch switches in the working tree no longer change
  the live broker. `--list` shows every plugin distribution's state; `--check`
  prints one line per thing to act on (for host checks; new commits are
  reported once each).
- `extension_update_check` (read) tells the agent which plugins have new
  published commits. `extension_update_request(name, rev="")` sends the owner
  the commit list, diffstat and flags (dependencies changed, broker plugin code
  changed) for approval; `rev` must be a published commit (rollback).
  `extension_update_apply` checks the install did not change since, pins the
  commit, requires `pip check` not to get worse and the broker to still start,
  and restores the previous install otherwise. If the tool list changed it does
  not restart the gateway, so the owner can review `policy.toml` first.
- Never managed this way: the core broker itself and any distribution that
  provides `root`, `codetask` or `extensions`; repositories inside
  `untrusted_paths` or writable by others are refused.

## Tests

```bash
python -m unittest discover -s tests
```

Hermetic: no network, no Telegram, no Google, no real agent-sudo or Codex.

## License

MIT
