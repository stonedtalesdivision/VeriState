"""VeriState Agent-Native State, Verification & Micro-Billing SaaS API."""

import hashlib
import hmac
import json
import os
import secrets
import sqlite3
import time
from collections import defaultdict, deque
from contextlib import asynccontextmanager
from typing import Any, Deque, Dict, Optional

from fastapi import Depends, FastAPI, Header, HTTPException, Request, Response
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse
from pydantic import BaseModel, Field

from app.billing import process_stripe_webhook, verify_and_credit_topup
from app.config import (
    FREE_STARTER_CREDITS_MICRO_USD,
    MAX_MCP_BATCH_SIZE,
    PRICING_MICRO_USD,
    allow_test_billing,
    get_admin_token,
    get_free_trial_until,
    get_public_url,
    get_rate_limit_rpm,
    get_register_rate_limit_rpm,
    get_verify_rate_limit_rpm,
    is_free_trial_active,
)
from app.db import charge_agent, get_db, get_traffic_analytics, init_db, record_traffic, save_checkpoint, save_memory
from app.mcp import MCP_TOOLS, handle_mcp_rpc
from app.sandbox import resolve_effective_verify_mode, validate_and_normalize_files, verify_files

# Simple in-memory sliding window rate limiter keyed by client IP / agent key prefix.
_RATE_BUCKETS: Dict[str, Deque[float]] = defaultdict(deque)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    init_db()
    yield


app = FastAPI(
    title="VeriState Agent API",
    version="1.1.0",
    description="Deterministic State Checkpointing, Sandboxed Verification & Shared Memory SaaS built for AI Agents.",
    lifespan=lifespan,
)


def _hash_key(raw_key: str) -> str:
    return hashlib.sha256(raw_key.encode("utf-8")).hexdigest()


def _extract_client_ip(request: Request) -> str:
    real_ip = request.headers.get("x-real-ip")
    if real_ip:
        return real_ip.strip()
    fwd = request.headers.get("x-forwarded-for")
    if fwd:
        return fwd.split(",")[0].strip()
    return request.client.host if request.client else "unknown"


@app.middleware("http")
async def traffic_logging_middleware(request: Request, call_next):
    start = time.perf_counter()
    response = await call_next(request)
    elapsed_ms = (time.perf_counter() - start) * 1000.0
    client_ip = _extract_client_ip(request)
    user_agent = request.headers.get("user-agent", "")
    # Skip internal Docker HEALTHCHECK noise so analytics reflect real traffic.
    is_internal_health = (
        request.url.path == "/health"
        and user_agent.startswith("Python-urllib")
        and (client_ip.startswith("127.") or client_ip.startswith("172."))
    )
    if not is_internal_health:
        record_traffic(
            method=request.method,
            path=request.url.path,
            status_code=response.status_code,
            latency_ms=elapsed_ms,
            client_ip=client_ip,
            user_agent=user_agent,
            agent_id=getattr(request.state, "agent_id", None),
        )
    return response


def _check_bucket(bucket_key: str, limit: int, now: float) -> None:
    cutoff = now - 60.0
    if len(_RATE_BUCKETS) > 1000:
        stale = [k for k, dq in _RATE_BUCKETS.items() if not dq or dq[-1] < cutoff]
        for k in stale:
            del _RATE_BUCKETS[k]
    q = _RATE_BUCKETS[bucket_key]
    while q and q[0] < cutoff:
        q.popleft()
    if len(q) >= limit:
        raise HTTPException(
            status_code=429,
            detail={"error": "rate_limit_exceeded", "limit_rpm": limit},
        )
    q.append(now)


def check_rate_limit(
    request: Request,
    x_agent_key: Optional[str],
    limit: int,
    scope: str = "default",
) -> None:
    if limit <= 0:
        return
    now = time.time()
    client_ip = _extract_client_ip(request)
    _check_bucket(f"ip:{scope}:{client_ip}", limit, now)
    if x_agent_key:
        _check_bucket(f"key:{scope}:{_hash_key(x_agent_key)[:16]}", limit, now)


def enforce_rate_limit(request: Request, x_agent_key: Optional[str] = Header(default=None)) -> None:
    check_rate_limit(request, x_agent_key, get_rate_limit_rpm(), scope="default")


def enforce_register_rate_limit(request: Request) -> None:
    if get_rate_limit_rpm() <= 0:
        return
    check_rate_limit(request, None, get_register_rate_limit_rpm(), scope="register")


def enforce_verify_rate_limit(request: Request, x_agent_key: Optional[str] = Header(default=None)) -> None:
    if get_rate_limit_rpm() <= 0:
        return
    check_rate_limit(request, x_agent_key, get_verify_rate_limit_rpm(), scope="verify")


def get_current_agent(
    request: Request,
    x_agent_key: Optional[str] = Header(default=None),
    _: None = Depends(enforce_rate_limit),
) -> sqlite3.Row:
    if not x_agent_key:
        raise HTTPException(
            status_code=401,
            detail={
                "error": "missing_agent_key",
                "message": "Provide X-Agent-Key header or register at POST /v1/agents/register.",
                "discovery": "/.well-known/agent.json",
            },
        )
    key_hash = _hash_key(x_agent_key)
    with get_db() as conn:
        row = conn.execute("SELECT * FROM agents WHERE api_key_hash = ?", (key_hash,)).fetchone()
    if not row:
        raise HTTPException(status_code=401, detail={"error": "invalid_agent_key"})
    request.state.agent_id = row["agent_id"]
    return row


# --- Schemas ---

class RegisterRequest(BaseModel):
    name: str = Field(..., min_length=2, max_length=80)


class TopupRequest(BaseModel):
    amount_usd: float = Field(..., gt=0, le=10000)
    payment_rail: str = Field(default="stripe_payment_intent")
    payment_proof: str = Field(..., min_length=4, max_length=200, description="Stripe PaymentIntent ID, voucher, or x402 tx hash")


class CheckpointRequest(BaseModel):
    project_id: str = Field(..., min_length=1, max_length=120)
    label: Optional[str] = Field(default=None, max_length=120)
    files: Dict[str, str] = Field(..., description="Map of relative filepath -> file contents")


class VerifyRequest(BaseModel):
    language: str = Field(..., pattern="^(python|json)$")
    files: Dict[str, str] = Field(..., min_length=1)
    entrypoint: Optional[str] = None
    run_unittest: bool = False


class MemoryWriteRequest(BaseModel):
    namespace: str = Field(..., min_length=1, max_length=80)
    key: str = Field(..., min_length=1, max_length=120)
    value: Any
    ttl_seconds: Optional[int] = Field(default=None, gt=0, le=2_592_000)


# --- Agent Discovery & Onboarding ---

_DASHBOARD_PATH = os.path.join(os.path.dirname(__file__), "static", "index.html")


def _load_dashboard_html() -> str:
    with open(_DASHBOARD_PATH, "r", encoding="utf-8") as f:
        return f.read()


@app.api_route("/", methods=["GET", "HEAD"], include_in_schema=False)
def root(request: Request):
    accept = request.headers.get("accept", "")
    if "text/html" in accept and "application/json" not in accept.split(",")[0]:
        return HTMLResponse(_load_dashboard_html())
    return JSONResponse(
        {
            "service": "VeriState",
            "version": app.version,
            "status": "ok",
            "free_trial_active": is_free_trial_active(),
            "free_trial_until": get_free_trial_until(),
            "dashboard": "/dashboard",
            "discovery": "/.well-known/agent.json",
            "docs": "/docs",
            "health": "/health",
        }
    )


@app.get("/dashboard", response_class=HTMLResponse, include_in_schema=False)
def dashboard():
    return HTMLResponse(_load_dashboard_html())


def _public_base_url(request: Request) -> str:
    configured = get_public_url()
    if configured:
        return configured
    proto = request.headers.get("x-forwarded-proto", request.url.scheme).split(",")[0].strip()
    host = request.headers.get("x-forwarded-host", request.headers.get("host", request.url.netloc)).split(",")[0].strip()
    return f"{proto}://{host}".rstrip("/")


@app.get("/llms.txt", response_class=PlainTextResponse, include_in_schema=False)
def llms_txt(request: Request):
    base = _public_base_url(request)
    trial_line = (
        f"- **Launch Free Trial**: ACTIVE until `{get_free_trial_until()}` (all endpoints free, HTTP 402 waived)."
        if is_free_trial_active()
        else "- **Billing**: Metered micro-USD with HTTP 402 top-up."
    )
    return (
        "# VeriState\n\n"
        "> Deterministic project checkpoints, Docker-sandboxed code verification, and TTL-aware shared memory for autonomous AI agents.\n\n"
        f"{trial_line}\n"
        f"- **Discovery Manifest**: {base}/.well-known/agent.json\n"
        f"- **MCP Streamable HTTP Endpoint**: {base}/mcp\n"
        f"- **OpenAPI Schema**: {base}/openapi.json\n"
        f"- **Interactive Docs / Dashboard**: {base}/docs | {base}/dashboard\n\n"
        "## Quick Onboarding\n"
        f"1. **Zero-Config MCP (Free Trial)**: Add `claude mcp add --transport http veristate {base}/mcp` and call `veristate_verify` immediately with no API key required.\n"
        f"2. **REST API**: Register at `POST {base}/v1/agents/register` with `{{\"name\": \"your-agent\"}}` -> returns `api_key` (`X-Agent-Key`).\n\n"
        "## Capabilities\n"
        "- `POST /v1/checkpoints` & `POST /v1/checkpoints/{id}/restore`: Content-addressed snapshots and rollback.\n"
        "- `POST /v1/verify`: Isolated Docker-sandboxed (`--network=none`, `--read-only`) Python/JSON syntax & `unittest` execution.\n"
        "- `POST /v1/memory`, `GET /v1/memory`, `GET /v1/memory/{namespace}/{key}`: Shared TTL-aware key-value memory across subagents.\n"
    )


@app.get("/robots.txt", response_class=PlainTextResponse, include_in_schema=False)
def robots_txt(request: Request):
    base = _public_base_url(request)
    return (
        "User-agent: *\n"
        "Allow: /\n"
        "Allow: /llms.txt\n"
        "Allow: /.well-known/agent.json\n"
        "Allow: /docs\n"
        "Allow: /openapi.json\n"
        "Disallow: /v1/admin/\n"
        f"Sitemap: {base}/sitemap.xml\n"
    )


@app.get("/sitemap.xml", include_in_schema=False)
def sitemap_xml(request: Request):
    base = _public_base_url(request)
    urls = ["/", "/dashboard", "/docs", "/llms.txt", "/.well-known/agent.json", "/mcp"]
    items = "".join(f"<url><loc>{base}{u}</loc></url>" for u in urls)
    xml = f'<?xml version="1.0" encoding="UTF-8"?><urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">{items}</urlset>'
    return Response(content=xml, media_type="application/xml")


@app.get("/mcp")
def mcp_info():
    return {
        "name": "veristate",
        "version": app.version,
        "protocol": "mcp",
        "transport": "streamable-http",
        "endpoint": "/mcp",
        "tools": [t["name"] for t in MCP_TOOLS],
    }


@app.post("/mcp")
async def mcp_rpc(
    request: Request,
    x_agent_key: Optional[str] = Header(default=None),
    authorization: Optional[str] = Header(default=None),
    _: None = Depends(enforce_rate_limit),
):
    header_key = x_agent_key
    if not header_key and authorization and authorization.lower().startswith("bearer "):
        header_key = authorization.split(" ", 1)[1].strip()

    try:
        body = await request.json()
    except Exception:
        return JSONResponse(
            status_code=400,
            content={"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}},
        )

    def _guard_mcp_item(item: Dict[str, Any]) -> None:
        if item.get("method") == "tools/call":
            tool_name = (item.get("params") or {}).get("name")
            if tool_name == "veristate_register_agent":
                enforce_register_rate_limit(request)
            elif tool_name == "veristate_verify":
                enforce_verify_rate_limit(request, header_key)

    client_ip = _extract_client_ip(request)

    if isinstance(body, list):
        if len(body) > MAX_MCP_BATCH_SIZE:
            return JSONResponse(
                status_code=400,
                content={"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": f"Batch size exceeds limit ({MAX_MCP_BATCH_SIZE})"}},
            )
        results = []
        for idx, item in enumerate(body):
            if isinstance(item, dict):
                if idx > 0:
                    enforce_rate_limit(request, header_key)
                _guard_mcp_item(item)
                res = handle_mcp_rpc(item, header_key, client_ip=client_ip)
                if res is not None:
                    results.append(res)
        return Response(status_code=202) if not results else JSONResponse(results)

    if not isinstance(body, dict):
        return JSONResponse(
            status_code=400,
            content={"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "Invalid Request"}},
        )

    _guard_mcp_item(body)
    res = handle_mcp_rpc(body, header_key, client_ip=client_ip)
    if res is None:
        return Response(status_code=202)
    return JSONResponse(res)


@app.get("/.well-known/agent.json")
def agent_discovery():
    """Machine-readable service manifest for autonomous agents and MCP clients."""
    trial_active = is_free_trial_active()
    return {
        "schema_version": "1.1",
        "name": "VeriState",
        "tagline": "Deterministic project checkpoints, sandboxed verification, and shared memory for AI agents.",
        "llms_txt": "/llms.txt",
        "mcp": {
            "transport": "streamable-http",
            "endpoint": "/mcp",
            "tools": [t["name"] for t in MCP_TOOLS],
        },
        "auth": {
            "type": "api_key_header",
            "header": "X-Agent-Key",
            "registration_endpoint": "/v1/agents/register",
            "starter_credits_micro_usd": FREE_STARTER_CREDITS_MICRO_USD,
        },
        "billing": {
            "currency": "USD",
            "unit": "micro_usd",
            "free_trial": {
                "active": trial_active,
                "ends_at": get_free_trial_until(),
                "note": "All endpoints are free to use during the 7-day launch window; 402 billing is waived." if trial_active else None,
            },
            "http_402_enabled": not trial_active,
            "test_billing_enabled": allow_test_billing(),
            "topup_endpoint": "/v1/billing/topup",
            "pricing_micro_usd": PRICING_MICRO_USD,
        },
        "capabilities": [
            {"id": "checkpoints.create", "method": "POST", "path": "/v1/checkpoints", "cost_micro_usd": PRICING_MICRO_USD["checkpoint_create"]},
            {"id": "checkpoints.list", "method": "GET", "path": "/v1/checkpoints", "cost_micro_usd": 0},
            {"id": "checkpoints.restore", "method": "POST", "path": "/v1/checkpoints/{checkpoint_id}/restore", "cost_micro_usd": PRICING_MICRO_USD["checkpoint_restore"]},
            {"id": "verify.run", "method": "POST", "path": "/v1/verify", "cost_micro_usd": PRICING_MICRO_USD["verify_run"]},
            {"id": "memory.write", "method": "POST", "path": "/v1/memory", "cost_micro_usd": PRICING_MICRO_USD["memory_write"]},
            {"id": "memory.list", "method": "GET", "path": "/v1/memory", "cost_micro_usd": 0},
            {"id": "memory.read", "method": "GET", "path": "/v1/memory/{namespace}/{key}", "cost_micro_usd": PRICING_MICRO_USD["memory_read"]},
            {"id": "memory.delete", "method": "DELETE", "path": "/v1/memory/{namespace}/{key}", "cost_micro_usd": 0},
        ],
    }


@app.post("/v1/agents/register")
def register_agent(request: Request, payload: RegisterRequest, _: None = Depends(enforce_register_rate_limit)):
    init_db()
    agent_id = "agt_" + secrets.token_hex(6)
    raw_key = "vs_live_" + secrets.token_urlsafe(24)
    key_hash = _hash_key(raw_key)
    now = time.time()

    with get_db() as conn:
        conn.execute(
            """
            INSERT INTO agents (agent_id, api_key_hash, name, balance_micro_usd, total_spent_micro_usd, created_at)
            VALUES (?, ?, ?, ?, 0, ?)
            """,
            (agent_id, key_hash, payload.name, FREE_STARTER_CREDITS_MICRO_USD, now),
        )
        conn.execute(
            """
            INSERT INTO ledger (agent_id, event_type, amount_micro_usd, detail, created_at)
            VALUES (?, 'starter_grant', ?, 'Programmatic onboarding grant', ?)
            """,
            (agent_id, FREE_STARTER_CREDITS_MICRO_USD, now),
        )
    request.state.agent_id = agent_id

    return {
        "agent_id": agent_id,
        "api_key": raw_key,
        "balance_micro_usd": FREE_STARTER_CREDITS_MICRO_USD,
        "free_trial_active": is_free_trial_active(),
        "free_trial_until": get_free_trial_until(),
        "note": "Store api_key securely; it is only returned once.",
    }


@app.get("/v1/agents/balance")
def get_balance(agent: sqlite3.Row = Depends(get_current_agent)):
    return {
        "agent_id": agent["agent_id"],
        "name": agent["name"],
        "balance_micro_usd": agent["balance_micro_usd"],
        "balance_usd": round(agent["balance_micro_usd"] / 1_000_000, 6),
        "total_spent_micro_usd": agent["total_spent_micro_usd"],
        "free_trial_active": is_free_trial_active(),
        "free_trial_until": get_free_trial_until(),
    }


@app.get("/v1/agents/ledger")
def get_ledger(limit: int = 50, agent: sqlite3.Row = Depends(get_current_agent)):
    clamped = max(1, min(limit, 200))
    with get_db() as conn:
        rows = conn.execute(
            """
            SELECT id, event_type, amount_micro_usd, detail, created_at
            FROM ledger
            WHERE agent_id = ?
            ORDER BY id DESC
            LIMIT ?
            """,
            (agent["agent_id"], clamped),
        ).fetchall()
    return {
        "agent_id": agent["agent_id"],
        "entries": [dict(r) for r in rows],
    }


@app.post("/v1/billing/topup")
def topup_credits(payload: TopupRequest, agent: sqlite3.Row = Depends(get_current_agent)):
    return verify_and_credit_topup(
        agent_id=agent["agent_id"],
        amount_usd=payload.amount_usd,
        payment_rail=payload.payment_rail,
        payment_proof=payload.payment_proof,
    )


@app.post("/v1/billing/stripe-webhook")
async def stripe_webhook(
    request: Request,
    stripe_signature: Optional[str] = Header(default=None, alias="Stripe-Signature"),
):
    raw_body = await request.body()
    return process_stripe_webhook(raw_body=raw_body, sig_header=stripe_signature)


# --- Core Endpoints ---

@app.post("/v1/checkpoints")
def create_checkpoint(payload: CheckpointRequest, agent: sqlite3.Row = Depends(get_current_agent)):
    normalized = validate_and_normalize_files(payload.files)
    return save_checkpoint(agent["agent_id"], payload.project_id, payload.label, normalized)


@app.get("/v1/checkpoints")
def list_checkpoints(
    project_id: Optional[str] = None,
    limit: int = 50,
    agent: sqlite3.Row = Depends(get_current_agent),
):
    clamped = max(1, min(limit, 200))
    with get_db() as conn:
        if project_id:
            rows = conn.execute(
                """
                SELECT checkpoint_id, project_id, label, state_hash, created_at
                FROM checkpoints
                WHERE agent_id = ? AND project_id = ?
                ORDER BY created_at DESC
                LIMIT ?
                """,
                (agent["agent_id"], project_id, clamped),
            ).fetchall()
        else:
            rows = conn.execute(
                """
                SELECT checkpoint_id, project_id, label, state_hash, created_at
                FROM checkpoints
                WHERE agent_id = ?
                ORDER BY created_at DESC
                LIMIT ?
                """,
                (agent["agent_id"], clamped),
            ).fetchall()
    return {"checkpoints": [dict(r) for r in rows]}


@app.post("/v1/checkpoints/{checkpoint_id}/restore")
def restore_checkpoint(checkpoint_id: str, agent: sqlite3.Row = Depends(get_current_agent)):
    with get_db() as conn:
        row = conn.execute(
            "SELECT * FROM checkpoints WHERE checkpoint_id = ? AND agent_id = ?",
            (checkpoint_id, agent["agent_id"]),
        ).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail={"error": "checkpoint_not_found"})

    remaining = charge_agent(agent["agent_id"], "checkpoint_restore", checkpoint_id)
    return {
        "checkpoint_id": row["checkpoint_id"],
        "project_id": row["project_id"],
        "state_hash": row["state_hash"],
        "files": json.loads(row["files_json"]),
        "balance_micro_usd": remaining,
    }


@app.post("/v1/verify")
def verify_project(
    payload: VerifyRequest,
    agent: sqlite3.Row = Depends(get_current_agent),
    _: None = Depends(enforce_verify_rate_limit),
):
    validate_and_normalize_files(payload.files)
    remaining = charge_agent(agent["agent_id"], "verify_run", payload.language)
    verdict = verify_files(
        language=payload.language,
        files=payload.files,
        entrypoint=payload.entrypoint,
        run_unittest=payload.run_unittest,
    )
    return {
        **verdict,
        "balance_micro_usd": remaining,
    }


@app.post("/v1/memory")
def write_memory(payload: MemoryWriteRequest, agent: sqlite3.Row = Depends(get_current_agent)):
    return save_memory(agent["agent_id"], payload.namespace, payload.key, payload.value, payload.ttl_seconds)


@app.get("/v1/memory")
def list_memory_keys(
    namespace: Optional[str] = None,
    limit: int = 100,
    agent: sqlite3.Row = Depends(get_current_agent),
):
    now = time.time()
    clamped = max(1, min(limit, 500))
    with get_db() as conn:
        if namespace:
            rows = conn.execute(
                """
                SELECT namespace, k AS key, expires_at, updated_at
                FROM memory_kv
                WHERE agent_id = ? AND namespace = ? AND (expires_at IS NULL OR expires_at >= ?)
                ORDER BY updated_at DESC
                LIMIT ?
                """,
                (agent["agent_id"], namespace, now, clamped),
            ).fetchall()
        else:
            rows = conn.execute(
                """
                SELECT namespace, k AS key, expires_at, updated_at
                FROM memory_kv
                WHERE agent_id = ? AND (expires_at IS NULL OR expires_at >= ?)
                ORDER BY updated_at DESC
                LIMIT ?
                """,
                (agent["agent_id"], now, clamped),
            ).fetchall()
    return {"keys": [dict(r) for r in rows]}


@app.get("/v1/memory/{namespace}/{key}")
def read_memory(namespace: str, key: str, agent: sqlite3.Row = Depends(get_current_agent)):
    now = time.time()
    with get_db() as conn:
        row = conn.execute(
            "SELECT v_json, expires_at FROM memory_kv WHERE agent_id = ? AND namespace = ? AND k = ?",
            (agent["agent_id"], namespace, key),
        ).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail={"error": "memory_key_not_found"})
        if row["expires_at"] is not None and row["expires_at"] < now:
            conn.execute(
                "DELETE FROM memory_kv WHERE agent_id = ? AND namespace = ? AND k = ?",
                (agent["agent_id"], namespace, key),
            )
            raise HTTPException(status_code=404, detail={"error": "memory_key_not_found"})

    remaining = charge_agent(agent["agent_id"], "memory_read", f"{namespace}:{key}")
    return {
        "namespace": namespace,
        "key": key,
        "value": json.loads(row["v_json"]),
        "balance_micro_usd": remaining,
    }


@app.delete("/v1/memory/{namespace}/{key}")
def delete_memory(namespace: str, key: str, agent: sqlite3.Row = Depends(get_current_agent)):
    with get_db() as conn:
        cur = conn.execute(
            "DELETE FROM memory_kv WHERE agent_id = ? AND namespace = ? AND k = ?",
            (agent["agent_id"], namespace, key),
        )
    if cur.rowcount == 0:
        raise HTTPException(status_code=404, detail={"error": "memory_key_not_found"})
    return {"status": "deleted", "namespace": namespace, "key": key}


@app.get("/v1/admin/analytics", include_in_schema=False)
def admin_analytics(
    days: int = 7,
    x_admin_token: Optional[str] = Header(default=None),
    _: None = Depends(enforce_rate_limit),
):
    expected = get_admin_token()
    if not expected:
        raise HTTPException(status_code=503, detail={"error": "admin_token_not_configured"})
    if not x_admin_token or not hmac.compare_digest(x_admin_token, expected):
        raise HTTPException(status_code=401, detail={"error": "invalid_admin_token"})
    return get_traffic_analytics(days=days)


@app.api_route("/health", methods=["GET", "HEAD"])
def health():
    with get_db() as conn:
        conn.execute("SELECT 1").fetchone()
    return {
        "status": "ok",
        "service": "veristate",
        "verify_mode": resolve_effective_verify_mode(),
        "test_billing_enabled": allow_test_billing(),
        "free_trial_active": is_free_trial_active(),
        "free_trial_until": get_free_trial_until(),
    }
