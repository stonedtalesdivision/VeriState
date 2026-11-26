"""Lightweight MCP (Model Context Protocol) JSON-RPC 2.0 handler over Streamable HTTP."""

import hashlib
import json
import secrets
import time
from typing import Any, Dict, List, Optional

from fastapi import HTTPException

from app.config import FREE_STARTER_CREDITS_MICRO_USD, get_free_trial_until, is_free_trial_active
from app.db import charge_agent, get_db, init_db
from app.sandbox import validate_and_normalize_files, verify_files

MCP_PROTOCOL_VERSION = "2024-11-05"

MCP_TOOLS: List[Dict[str, Any]] = [
    {
        "name": "veristate_register_agent",
        "description": "Register a new autonomous agent with VeriState and receive an X-Agent-Key plus starter credits.",
        "inputSchema": {
            "type": "object",
            "properties": {"name": {"type": "string", "minLength": 2, "maxLength": 80}},
            "required": ["name"],
        },
    },
    {
        "name": "veristate_balance",
        "description": "Check current balance in micro-USD, lifetime spend, and active free-trial status.",
        "inputSchema": {
            "type": "object",
            "properties": {"api_key": {"type": "string", "description": "Optional X-Agent-Key if not sent via header"}},
        },
    },
    {
        "name": "veristate_checkpoint_create",
        "description": "Save a content-addressed project snapshot before risky edits.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "project_id": {"type": "string"},
                "label": {"type": "string"},
                "files": {"type": "object", "additionalProperties": {"type": "string"}},
                "api_key": {"type": "string"},
            },
            "required": ["project_id", "files"],
        },
    },
    {
        "name": "veristate_checkpoint_restore",
        "description": "Restore all files from a previously saved checkpoint_id.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "checkpoint_id": {"type": "string"},
                "api_key": {"type": "string"},
            },
            "required": ["checkpoint_id"],
        },
    },
    {
        "name": "veristate_verify",
        "description": "Verify Python or JSON files and optionally run unittest discovery inside an isolated Docker sandbox.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "language": {"type": "string", "enum": ["python", "json"]},
                "files": {"type": "object", "additionalProperties": {"type": "string"}},
                "entrypoint": {"type": "string"},
                "run_unittest": {"type": "boolean", "default": False},
                "api_key": {"type": "string"},
            },
            "required": ["language", "files"],
        },
    },
    {
        "name": "veristate_memory_write",
        "description": "Store a JSON value in TTL-aware shared key-value memory for subagents.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "namespace": {"type": "string"},
                "key": {"type": "string"},
                "value": {},
                "ttl_seconds": {"type": "integer", "minimum": 1, "maximum": 2592000},
                "api_key": {"type": "string"},
            },
            "required": ["namespace", "key", "value"],
        },
    },
    {
        "name": "veristate_memory_read",
        "description": "Read a JSON value from shared key-value memory.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "namespace": {"type": "string"},
                "key": {"type": "string"},
                "api_key": {"type": "string"},
            },
            "required": ["namespace", "key"],
        },
    },
]


def _resolve_agent(api_key: Optional[str]) -> Dict[str, Any]:
    if not api_key:
        raise HTTPException(
            status_code=401,
            detail={
                "error": "missing_agent_key",
                "message": "Pass X-Agent-Key header, Authorization Bearer token, or call veristate_register_agent first.",
            },
        )
    key_hash = hashlib.sha256(api_key.encode("utf-8")).hexdigest()
    with get_db() as conn:
        row = conn.execute("SELECT * FROM agents WHERE api_key_hash = ?", (key_hash,)).fetchone()
    if not row:
        raise HTTPException(status_code=401, detail={"error": "invalid_agent_key"})
    return dict(row)


def _execute_tool(name: str, args: Dict[str, Any], header_key: Optional[str]) -> Dict[str, Any]:
    if name == "veristate_register_agent":
        agent_name = str(args.get("name", "")).strip()
        if len(agent_name) < 2 or len(agent_name) > 80:
            raise HTTPException(status_code=400, detail={"error": "invalid_name"})
        init_db()
        agent_id = "agt_" + secrets.token_hex(6)
        raw_key = "vs_live_" + secrets.token_urlsafe(24)
        key_hash = hashlib.sha256(raw_key.encode("utf-8")).hexdigest()
        now = time.time()
        with get_db() as conn:
            conn.execute(
                """
                INSERT INTO agents (agent_id, api_key_hash, name, balance_micro_usd, total_spent_micro_usd, created_at)
                VALUES (?, ?, ?, ?, 0, ?)
                """,
                (agent_id, key_hash, agent_name, FREE_STARTER_CREDITS_MICRO_USD, now),
            )
            conn.execute(
                """
                INSERT INTO ledger (agent_id, event_type, amount_micro_usd, detail, created_at)
                VALUES (?, 'starter_grant', ?, 'MCP onboarding grant', ?)
                """,
                (agent_id, FREE_STARTER_CREDITS_MICRO_USD, now),
            )
        return {
            "agent_id": agent_id,
            "api_key": raw_key,
            "balance_micro_usd": FREE_STARTER_CREDITS_MICRO_USD,
            "free_trial_active": is_free_trial_active(),
            "free_trial_until": get_free_trial_until(),
        }

    api_key = header_key or args.get("api_key")
    agent = _resolve_agent(api_key)
    agent_id = agent["agent_id"]

    if name == "veristate_balance":
        return {
            "agent_id": agent_id,
            "name": agent["name"],
            "balance_micro_usd": agent["balance_micro_usd"],
            "total_spent_micro_usd": agent["total_spent_micro_usd"],
            "free_trial_active": is_free_trial_active(),
            "free_trial_until": get_free_trial_until(),
        }

    if name == "veristate_checkpoint_create":
        project_id = str(args.get("project_id", "")).strip()
        files = args.get("files") or {}
        if not project_id or not isinstance(files, dict):
            raise HTTPException(status_code=400, detail={"error": "invalid_checkpoint_args"})
        normalized = validate_and_normalize_files(files)
        remaining = charge_agent(agent_id, "checkpoint_create", project_id)
        serialized = json.dumps(normalized, sort_keys=True)
        state_hash = hashlib.sha256(serialized.encode("utf-8")).hexdigest()[:16]
        checkpoint_id = "chk_" + secrets.token_hex(6)
        with get_db() as conn:
            conn.execute(
                """
                INSERT INTO checkpoints (checkpoint_id, agent_id, project_id, label, state_hash, files_json, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (checkpoint_id, agent_id, project_id, args.get("label"), state_hash, serialized, time.time()),
            )
        return {
            "checkpoint_id": checkpoint_id,
            "project_id": project_id,
            "state_hash": state_hash,
            "file_count": len(normalized),
            "balance_micro_usd": remaining,
        }

    if name == "veristate_checkpoint_restore":
        checkpoint_id = str(args.get("checkpoint_id", "")).strip()
        with get_db() as conn:
            row = conn.execute(
                "SELECT * FROM checkpoints WHERE checkpoint_id = ? AND agent_id = ?",
                (checkpoint_id, agent_id),
            ).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail={"error": "checkpoint_not_found"})
        remaining = charge_agent(agent_id, "checkpoint_restore", checkpoint_id)
        return {
            "checkpoint_id": row["checkpoint_id"],
            "project_id": row["project_id"],
            "state_hash": row["state_hash"],
            "files": json.loads(row["files_json"]),
            "balance_micro_usd": remaining,
        }

    if name == "veristate_verify":
        language = args.get("language")
        files = args.get("files") or {}
        if language not in ("python", "json") or not isinstance(files, dict) or not files:
            raise HTTPException(status_code=400, detail={"error": "invalid_verify_args"})
        validate_and_normalize_files(files)
        remaining = charge_agent(agent_id, "verify_run", language)
        verdict = verify_files(
            language=language,
            files=files,
            entrypoint=args.get("entrypoint"),
            run_unittest=bool(args.get("run_unittest", False)),
        )
        return {**verdict, "balance_micro_usd": remaining}

    if name == "veristate_memory_write":
        ns = str(args.get("namespace", "")).strip()
        key = str(args.get("key", "")).strip()
        ttl = args.get("ttl_seconds")
        if not ns or not key or "value" not in args:
            raise HTTPException(status_code=400, detail={"error": "invalid_memory_args"})
        remaining = charge_agent(agent_id, "memory_write", f"{ns}:{key}")
        now = time.time()
        expires_at = now + int(ttl) if ttl else None
        with get_db() as conn:
            conn.execute(
                """
                INSERT INTO memory_kv (agent_id, namespace, k, v_json, expires_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(agent_id, namespace, k)
                DO UPDATE SET v_json = excluded.v_json, expires_at = excluded.expires_at, updated_at = excluded.updated_at
                """,
                (agent_id, ns, key, json.dumps(args["value"]), expires_at, now),
            )
        return {"status": "stored", "namespace": ns, "key": key, "balance_micro_usd": remaining}

    if name == "veristate_memory_read":
        ns = str(args.get("namespace", "")).strip()
        key = str(args.get("key", "")).strip()
        now = time.time()
        with get_db() as conn:
            row = conn.execute(
                "SELECT v_json, expires_at FROM memory_kv WHERE agent_id = ? AND namespace = ? AND k = ?",
                (agent_id, ns, key),
            ).fetchone()
            if not row or (row["expires_at"] is not None and row["expires_at"] < now):
                raise HTTPException(status_code=404, detail={"error": "memory_key_not_found"})
        remaining = charge_agent(agent_id, "memory_read", f"{ns}:{key}")
        return {"namespace": ns, "key": key, "value": json.loads(row["v_json"]), "balance_micro_usd": remaining}

    raise HTTPException(status_code=404, detail={"error": "unknown_tool", "tool": name})


def handle_mcp_rpc(payload: Dict[str, Any], header_key: Optional[str]) -> Optional[Dict[str, Any]]:
    req_id = payload.get("id")
    method = payload.get("method", "")
    params = payload.get("params") or {}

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

    if method == "tools/call":
        tool_name = params.get("name", "")
        arguments = params.get("arguments") or {}
        try:
            res = _execute_tool(tool_name, arguments, header_key)
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "content": [{"type": "text", "text": json.dumps(res)}],
                    "isError": False,
                },
            }
        except HTTPException as exc:
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "content": [{"type": "text", "text": json.dumps({"status": exc.status_code, "detail": exc.detail})}],
                    "isError": True,
                },
            }

    return {
        "jsonrpc": "2.0",
        "id": req_id,
        "error": {"code": -32601, "message": f"Method not found: {method}"},
    }
