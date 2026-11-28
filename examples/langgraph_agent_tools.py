"""LangChain / LangGraph tool definitions backed by VeriState."""

import os
from typing import Any, Dict, Optional

from sdk.veristate_agent import VeriStateClient

try:
    from langchain_core.tools import tool
except ImportError:  # Allows importing/inspecting without langchain_core installed
    def tool(fn):
        return fn


def _client() -> VeriStateClient:
    base_url = os.environ.get("VERISTATE_BASE_URL", "https://veristate.texvic.tech")
    api_key = os.environ.get("VERISTATE_API_KEY")
    client = VeriStateClient(base_url=base_url, api_key=api_key)
    if not client.api_key:
        client.register("langgraph-agent")
    return client


@tool
def checkpoint_files(project_id: str, files: Dict[str, str], label: Optional[str] = None) -> Dict[str, Any]:
    """Create a rollback checkpoint of project files before modifying code."""
    with _client() as c:
        return c.checkpoint(project_id=project_id, files=files, label=label)


@tool
def restore_checkpoint(checkpoint_id: str) -> Dict[str, Any]:
    """Restore project files from a previously created VeriState checkpoint."""
    with _client() as c:
        return c.restore(checkpoint_id=checkpoint_id)


@tool
def verify_python_project(files: Dict[str, str], run_unittest: bool = True) -> Dict[str, Any]:
    """Run Python syntax checks and unittest discovery in an isolated Docker sandbox."""
    with _client() as c:
        return c.verify(language="python", files=files, run_unittest=run_unittest)


@tool
def share_agent_memory(namespace: str, key: str, value: Any, ttl_seconds: int = 3600) -> Dict[str, Any]:
    """Store shared JSON state in TTL-aware VeriState memory for subagents."""
    with _client() as c:
        return c.write_memory(namespace=namespace, key=key, value=value, ttl_seconds=ttl_seconds)
