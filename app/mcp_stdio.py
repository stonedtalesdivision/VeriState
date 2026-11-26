"""Stdio JSON-RPC 2.0 transport for VeriState MCP server (zero-dependency fallback supported)."""

import json
import os
import sys
import urllib.error
import urllib.request
from typing import Any, Dict, Optional

from app.mcp_tools import MCP_PROTOCOL_VERSION, MCP_TOOLS


def _remote_mcp_rpc(payload: Dict[str, Any], api_key: Optional[str]) -> Optional[Dict[str, Any]]:
    req_id = payload.get("id")
    method = payload.get("method", "")

    if method == "notifications/initialized" or (req_id is None and method.startswith("notifications/")):
        return None
    if method == "initialize":
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "protocolVersion": MCP_PROTOCOL_VERSION,
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "veristate", "version": "1.1.0"},
            },
        }
    if method == "ping":
        return {"jsonrpc": "2.0", "id": req_id, "result": {}}
    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": MCP_TOOLS}}

    base_url = os.environ.get("VERISTATE_BASE_URL", "https://veristate.texvic.tech").rstrip("/")
    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["X-Agent-Key"] = api_key
    req = urllib.request.Request(
        f"{base_url}/mcp",
        data=json.dumps(payload).encode("utf-8"),
        headers=headers,
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            raw = resp.read().decode("utf-8")
            return json.loads(raw) if raw.strip() else None
    except urllib.error.HTTPError as exc:
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {"content": [{"type": "text", "text": exc.read().decode("utf-8", errors="replace")}], "isError": True},
        }
    except Exception as exc:
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {"content": [{"type": "text", "text": json.dumps({"error": str(exc)})}], "isError": True},
        }


def _build_handler():
    try:
        from app.db import init_db
        from app.mcp import handle_mcp_rpc

        if not os.path.exists("/var/run/docker.sock"):
            os.environ["VERISTATE_VERIFY_MODE"] = "auto"
        init_db()
        return handle_mcp_rpc
    except ImportError:
        return _remote_mcp_rpc


def main() -> None:
    handler = _build_handler()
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
            resp = handler(payload, api_key)
            if resp is not None:
                sys.stdout.write(json.dumps(resp) + "\n")
                sys.stdout.flush()


if __name__ == "__main__":
    main()
