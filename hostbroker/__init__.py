"""nanobot-host-broker: a host-side MCP server for a sandboxed nanobot.

nanobot's shell can run inside bwrap, seeing only /usr and its workspace. This
server runs outside the sandbox, started by the nanobot gateway as a stdio MCP
server, and exposes a fixed set of tools. Tools come from plugins: built-in
ones in hostbroker.plugins and local ones from folders named in the config.
"""

__version__ = "0.1.0"
