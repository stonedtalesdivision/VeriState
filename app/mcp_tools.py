"""Pure-stdlib MCP tool schemas shared by HTTP and stdio transports."""

from typing import Any, Dict, List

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
