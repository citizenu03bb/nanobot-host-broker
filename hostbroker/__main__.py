"""python -m hostbroker --config FILE [--list-tools]
python -m hostbroker init --dir DIR [--owner NAME] [--agent NAME] [--language en|fr] [--force]
python -m hostbroker doctor --config FILE [--json] [--offline] [--nanobot-dir DIR]
python -m hostbroker setup [--dir DIR] [--plugins a,b] [--dry-run] [...]

Serves the MCP tools over stdio (how the nanobot gateway starts it), with
--list-tools prints them as JSON (name, description, input schema) and exits,
with `init` bootstraps a minimal configuration directory, or with `doctor`
checks that the broker can work (hostbroker/doctor.py), or with `setup`
installs and wires everything in one command (hostbroker/setup_cmd.py).
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys

from hostbroker.loader import ConfigError, build


def list_tools(broker) -> dict:
    tools = asyncio.run(broker.mcp.list_tools())
    return {"server": broker.mcp.name, "tools": {
        tl.name: {"description": tl.description, "inputSchema": tl.inputSchema,
                  "outputSchema": tl.outputSchema,
                  "annotations": tl.annotations.model_dump() if tl.annotations else None}
        for tl in tools}}


def main(argv: list[str] | None = None) -> int:
    args_list = sys.argv[1:] if argv is None else list(argv)
    if args_list and args_list[0] == "init":
        from hostbroker.init_cmd import run_init
        return run_init(args_list[1:])
    if args_list and args_list[0] == "setup":
        from hostbroker.setup_cmd import main as setup_main
        return setup_main(args_list[1:])
    if args_list and args_list[0] == "doctor":
        from hostbroker.doctor import main as doctor_main
        return doctor_main(args_list[1:])
    ap = argparse.ArgumentParser(prog="hostbroker", description=__doc__.splitlines()[0])
    ap.add_argument("--config", required=True)
    ap.add_argument("--list-tools", action="store_true")
    args = ap.parse_args(args_list)
    try:
        broker = build(args.config)
    except ConfigError as exc:
        print(f"hostbroker: {exc}", file=sys.stderr)
        return 64
    if args.list_tools:
        json.dump(list_tools(broker), sys.stdout, indent=1, sort_keys=True, ensure_ascii=False)
        print()
        return 0
    broker.run()
    return 0


if __name__ == "__main__":
    sys.exit(main())
