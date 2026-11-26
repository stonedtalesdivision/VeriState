"""Lightweight Python SDK for AI Agents to consume VeriState SaaS autonomously."""

from typing import Any, Dict, Optional
import httpx


class VeriStateClient:
    def __init__(self, base_url: str, api_key: Optional[str] = None, auto_topup_proof: Optional[str] = None):
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.auto_topup_proof = auto_topup_proof
        self._client = httpx.Client(timeout=15.0)

    def discover(self) -> Dict[str, Any]:
        r = self._client.get(f"{self.base_url}/.well-known/agent.json")
        r.raise_for_status()
        return r.json()

    def register(self, name: str) -> str:
        r = self._client.post(f"{self.base_url}/v1/agents/register", json={"name": name})
        r.raise_for_status()
        data = r.json()
        self.api_key = data["api_key"]
        return self.api_key

    def _headers(self) -> Dict[str, str]:
        if not self.api_key:
            raise RuntimeError("Agent API key not set. Call register() first.")
        return {"X-Agent-Key": self.api_key}

    def _request_with_402_retry(self, method: str, path: str, **kwargs) -> Dict[str, Any]:
        r = self._client.request(method, f"{self.base_url}{path}", headers=self._headers(), **kwargs)
        if r.status_code == 402 and self.auto_topup_proof:
            topup = self._client.post(
                f"{self.base_url}/v1/billing/topup",
                headers=self._headers(),
                json={"amount_usd": 1.0, "payment_rail": "prepaid_voucher", "payment_proof": self.auto_topup_proof},
            )
            topup.raise_for_status()
            r = self._client.request(method, f"{self.base_url}{path}", headers=self._headers(), **kwargs)
        r.raise_for_status()
        return r.json()

    def checkpoint(self, project_id: str, files: Dict[str, str], label: Optional[str] = None) -> Dict[str, Any]:
        return self._request_with_402_retry(
            "POST", "/v1/checkpoints", json={"project_id": project_id, "label": label, "files": files}
        )

    def restore(self, checkpoint_id: str) -> Dict[str, Any]:
        return self._request_with_402_retry("POST", f"/v1/checkpoints/{checkpoint_id}/restore")

    def verify(self, language: str, files: Dict[str, str], run_unittest: bool = False) -> Dict[str, Any]:
        return self._request_with_402_retry(
            "POST", "/v1/verify", json={"language": language, "files": files, "run_unittest": run_unittest}
        )

    def write_memory(self, namespace: str, key: str, value: Any, ttl_seconds: Optional[int] = None) -> Dict[str, Any]:
        return self._request_with_402_retry(
            "POST", "/v1/memory", json={"namespace": namespace, "key": key, "value": value, "ttl_seconds": ttl_seconds}
        )

    def read_memory(self, namespace: str, key: str) -> Dict[str, Any]:
        return self._request_with_402_retry("GET", f"/v1/memory/{namespace}/{key}")
