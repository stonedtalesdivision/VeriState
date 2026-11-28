"""Drop-in OpenAI / generic function-calling tool wrapper for VeriState."""

import json
import os
from typing import Any, Dict

from sdk.veristate_agent import VeriStateClient


def get_client() -> VeriStateClient:
    base_url = os.environ.get("VERISTATE_BASE_URL", "https://veristate.texvic.tech")
    api_key = os.environ.get("VERISTATE_API_KEY")
    client = VeriStateClient(base_url=base_url, api_key=api_key)
    if not client.api_key:
        client.register("openai-tool-agent")
    return client


OPENAI_TOOL_SCHEMAS = [
    {
        "type": "function",
        "function": {
            "name": "veristate_checkpoint",
            "description": "Save a snapshot of project files before risky code edits.",
            "parameters": {
                "type": "object",
                "properties": {
                    "project_id": {"type": "string"},
                    "files": {"type": "object", "additionalProperties": {"type": "string"}},
                    "label": {"type": "string"},
                },
                "required": ["project_id", "files"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "veristate_verify",
            "description": "Verify Python or JSON files and optionally run unittest inside a Docker sandbox.",
            "parameters": {
                "type": "object",
                "properties": {
                    "language": {"type": "string", "enum": ["python", "json"]},
                    "files": {"type": "object", "additionalProperties": {"type": "string"}},
                    "run_unittest": {"type": "boolean"},
                },
                "required": ["language", "files"],
            },
        },
    },
]


def dispatch_tool_call(client: VeriStateClient, name: str, arguments_json: str) -> str:
    args: Dict[str, Any] = json.loads(arguments_json)
    if name == "veristate_checkpoint":
        return json.dumps(client.checkpoint(args["project_id"], args["files"], label=args.get("label")))
    if name == "veristate_verify":
        return json.dumps(
            client.verify(args["language"], args["files"], run_unittest=bool(args.get("run_unittest", False)))
        )
    raise ValueError(f"Unknown tool: {name}")


if __name__ == "__main__":
    with get_client() as vs:
        out = dispatch_tool_call(
            vs,
            "veristate_verify",
            json.dumps(
                {
                    "language": "python",
                    "run_unittest": True,
                    "files": {
                        "test_demo.py": "import unittest\nclass T(unittest.TestCase):\n    def test_ok(self): self.assertEqual(2 + 2, 4)\n"
                    },
                }
            ),
        )
        print(out)
