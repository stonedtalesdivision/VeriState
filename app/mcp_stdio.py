"""Stdio JSON-RPC 2.0 transport for VeriState MCP server (for Glama & local MCP clients)."""

import json
import os
import sys

from app.db import init_db
from app.mcp import handle_mcp_rpc


def main() -> None:
    if not os.path.exists("/var/run/docker.sock"):
        os.environ["VERISTATE_VERIFY_MODE"] = "auto"
    init_db()
    api_key = os.environ.get("VERISTATE_API_KEY", "").strip() or None

    for raw_line in sys.stdin:
        line = raw_line.strip()
        if not line:
            continue
        try:
            payload = json.loads(line)
        except json.JSONDecodeError:
            err = {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}}
            sys.stdout.write(json.dumps(err) + "\n")
            sys.stdout.flush()
            continue

        if isinstance(payload, dict):
            resp = handle_mcp_rpc(payload, api_key)
            if resp is not None:
                sys.stdout.write(json.dumps(resp) + "\n")
                sys.stdout.flush()


if __name__ == "__main__":
    main()
