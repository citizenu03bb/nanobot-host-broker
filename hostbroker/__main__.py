"""python -m hostbroker --config FILE [--list-tools]

Serves the MCP tools over stdio (how the nanobot gateway starts it), or with
--list-tools prints them as JSON (name, description, input schema) and exits.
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
    ap = argparse.ArgumentParser(prog="hostbroker", description=__doc__.splitlines()[0])
    ap.add_argument("--config", required=True)
    ap.add_argument("--list-tools", action="store_true")
    args = ap.parse_args(argv)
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
