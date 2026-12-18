# On-demand ComfyUI socket-activation proxy

Optional `systemd --user` setup that starts ComfyUI on demand when a request
arrives on `127.0.0.1:8188`, stops it automatically after an idle period, and
optionally defers with HTTP 503 whenever higher-priority GPU services (such as
a local LLM server) are active.

`comfyui_proxy.py` uses only the Python standard library (`/usr/bin/python3`)
so virtualenv upgrades cannot break socket activation.

## Environment variables

| Variable | Default | Description |
| --- | --- | --- |
| `COMFYUI_HIGHER_PRIORITY_UNITS` | *(empty)* | Comma-separated `systemd --user` units that take GPU priority over ComfyUI. If any is active/activating/reloading, the proxy returns HTTP 503 and exits cleanly. |
| `COMFYUI_SERVER_UNIT` | `comfyui-server.service` | User unit started on demand. |
| `COMFYUI_BACKEND_HOST` | `127.0.0.1` | Host where `comfyui-server.service` listens. |
| `COMFYUI_BACKEND_PORT` | `8189` | Port where `comfyui-server.service` listens. |
| `COMFYUI_IDLE_TIME` | `10min` | Passed to `systemd-socket-proxyd --exit-idle-time`. |
| `COMFYUI_STARTUP_TIMEOUT` | `120` | Seconds to wait for `/system_stats` HTTP 200 before timing out. |

## Setup

1. Install the proxy script:

   ```bash
   install -Dm755 comfyui_proxy.py ~/.local/bin/comfyui_proxy.py
   ```

2. Copy and edit the unit files (adjust the ComfyUI paths in
   `comfyui-server.service`, and set `COMFYUI_HIGHER_PRIORITY_UNITS` in
   `comfyui-proxy.service` if you share the GPU with another service):

   ```bash
   mkdir -p ~/.config/systemd/user
   cp comfyui-proxy.socket comfyui-proxy.service comfyui-server.service ~/.config/systemd/user/
   systemctl --user daemon-reload
   systemctl --user enable --now comfyui-proxy.socket
   ```

3. Point `[plugins.comfyui]` in your broker config at the socket endpoint:

   ```toml
   [plugins.comfyui]
   base_url = "http://127.0.0.1:8188"
   ```

   When the proxy defers to a higher-priority GPU service, the `comfyui` plugin
   surfaces the HTTP 503 as a clear retry-later message to the agent.
