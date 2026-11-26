"""Lightweight Python SDK for AI Agents to consume VeriState SaaS autonomously."""

from typing import Any, Callable, Dict, Optional, Union
import httpx


class VeriStateClient:
    """Synchronous client for VeriState with automatic HTTP 402 top-up and retry."""

    def __init__(
        self,
        base_url: str,
        api_key: Optional[str] = None,
        auto_topup_proof: Optional[Union[str, Callable[[], str]]] = None,
        auto_topup_rail: str = "prepaid_voucher",
        auto_topup_amount_usd: float = 1.0,
        transport: Optional[httpx.BaseTransport] = None,
    ):
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.auto_topup_proof = auto_topup_proof
        self.auto_topup_rail = auto_topup_rail
        self.auto_topup_amount_usd = auto_topup_amount_usd
        self._client = httpx.Client(timeout=15.0, transport=transport)

    def __enter__(self) -> "VeriStateClient":
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        self.close()

    def close(self) -> None:
        self._client.close()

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

    def _resolve_topup_proof(self) -> Optional[str]:
        if callable(self.auto_topup_proof):
            return self.auto_topup_proof()
        return self.auto_topup_proof

    def _request_with_402_retry(self, method: str, path: str, **kwargs) -> Dict[str, Any]:
        r = self._client.request(method, f"{self.base_url}{path}", headers=self._headers(), **kwargs)
        if r.status_code == 402 and self.auto_topup_proof is not None:
            proof = self._resolve_topup_proof()
            if proof:
                topup = self._client.post(
                    f"{self.base_url}/v1/billing/topup",
                    headers=self._headers(),
                    json={
                        "amount_usd": self.auto_topup_amount_usd,
                        "payment_rail": self.auto_topup_rail,
                        "payment_proof": proof,
                    },
                )
                topup.raise_for_status()
                r = self._client.request(method, f"{self.base_url}{path}", headers=self._headers(), **kwargs)
        r.raise_for_status()
        return r.json()

    def balance(self) -> Dict[str, Any]:
        r = self._client.get(f"{self.base_url}/v1/agents/balance", headers=self._headers())
        r.raise_for_status()
        return r.json()

    def ledger(self, limit: int = 50) -> Dict[str, Any]:
        r = self._client.get(f"{self.base_url}/v1/agents/ledger", headers=self._headers(), params={"limit": limit})
        r.raise_for_status()
        return r.json()

    def topup(self, amount_usd: float, payment_rail: str, payment_proof: str) -> Dict[str, Any]:
        r = self._client.post(
            f"{self.base_url}/v1/billing/topup",
            headers=self._headers(),
            json={"amount_usd": amount_usd, "payment_rail": payment_rail, "payment_proof": payment_proof},
        )
        r.raise_for_status()
        return r.json()

    def checkpoint(self, project_id: str, files: Dict[str, str], label: Optional[str] = None) -> Dict[str, Any]:
        return self._request_with_402_retry(
            "POST", "/v1/checkpoints", json={"project_id": project_id, "label": label, "files": files}
        )

    def list_checkpoints(self, project_id: Optional[str] = None, limit: int = 50) -> Dict[str, Any]:
        params: Dict[str, Any] = {"limit": limit}
        if project_id:
            params["project_id"] = project_id
        r = self._client.get(f"{self.base_url}/v1/checkpoints", headers=self._headers(), params=params)
        r.raise_for_status()
        return r.json()

    def restore(self, checkpoint_id: str) -> Dict[str, Any]:
        return self._request_with_402_retry("POST", f"/v1/checkpoints/{checkpoint_id}/restore")

    def verify(
        self,
        language: str,
        files: Dict[str, str],
        entrypoint: Optional[str] = None,
        run_unittest: bool = False,
    ) -> Dict[str, Any]:
        payload: Dict[str, Any] = {"language": language, "files": files, "run_unittest": run_unittest}
        if entrypoint is not None:
            payload["entrypoint"] = entrypoint
        return self._request_with_402_retry("POST", "/v1/verify", json=payload)

    def write_memory(self, namespace: str, key: str, value: Any, ttl_seconds: Optional[int] = None) -> Dict[str, Any]:
        return self._request_with_402_retry(
            "POST", "/v1/memory", json={"namespace": namespace, "key": key, "value": value, "ttl_seconds": ttl_seconds}
        )

    def read_memory(self, namespace: str, key: str) -> Dict[str, Any]:
        return self._request_with_402_retry("GET", f"/v1/memory/{namespace}/{key}")

    def delete_memory(self, namespace: str, key: str) -> Dict[str, Any]:
        r = self._client.delete(f"{self.base_url}/v1/memory/{namespace}/{key}", headers=self._headers())
        r.raise_for_status()
        return r.json()
