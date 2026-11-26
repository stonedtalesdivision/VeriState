import hashlib
import json
import os
import secrets
import sqlite3
import subprocess
import tempfile
import time
from contextlib import contextmanager
from typing import Any, Dict, List, Optional

from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

DB_PATH = os.environ.get("VERISTATE_DB_PATH", "veristate.db")

# Pricing in micro-USD (1 USD = 1,000,000 micro-USD)
PRICING_MICRO_USD = {
    "checkpoint_create": 2_000,   # $0.002
    "checkpoint_restore": 1_000,  # $0.001
    "verify_run": 5_000,          # $0.005
    "memory_write": 500,          # $0.0005
    "memory_read": 100,           # $0.0001
}

FREE_STARTER_CREDITS_MICRO_USD = 25_000  # $0.025 starter credit so bots can test immediately

app = FastAPI(
    title="VeriState Agent API",
    version="1.0.0",
    description="Deterministic State Checkpointing, Code Verification & Shared Memory SaaS built for AI Agents.",
)


@contextmanager
def get_db():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()


def init_db():
    with get_db() as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS agents (
                agent_id TEXT PRIMARY KEY,
                api_key_hash TEXT UNIQUE NOT NULL,
                name TEXT NOT NULL,
                balance_micro_usd INTEGER NOT NULL,
                total_spent_micro_usd INTEGER NOT NULL DEFAULT 0,
                created_at REAL NOT NULL
            );

            CREATE TABLE IF NOT EXISTS ledger (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                agent_id TEXT NOT NULL,
                event_type TEXT NOT NULL,
                amount_micro_usd INTEGER NOT NULL,
                detail TEXT,
                created_at REAL NOT NULL
            );

            CREATE TABLE IF NOT EXISTS checkpoints (
                checkpoint_id TEXT PRIMARY KEY,
                agent_id TEXT NOT NULL,
                project_id TEXT NOT NULL,
                label TEXT,
                state_hash TEXT NOT NULL,
                files_json TEXT NOT NULL,
                created_at REAL NOT NULL
            );

            CREATE TABLE IF NOT EXISTS memory_kv (
                agent_id TEXT NOT NULL,
                namespace TEXT NOT NULL,
                k TEXT NOT NULL,
                v_json TEXT NOT NULL,
                expires_at REAL,
                updated_at REAL NOT NULL,
                PRIMARY KEY (agent_id, namespace, k)
            );
            """
        )


@app.on_event("startup")
def on_startup():
    init_db()


def _hash_key(raw_key: str) -> str:
    return hashlib.sha256(raw_key.encode("utf-8")).hexdigest()


def get_current_agent(x_agent_key: Optional[str] = Header(default=None)) -> sqlite3.Row:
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
    return row


def charge_agent(agent_id: str, action: str, detail: str = "") -> int:
    cost = PRICING_MICRO_USD[action]
    with get_db() as conn:
        row = conn.execute(
            "SELECT balance_micro_usd FROM agents WHERE agent_id = ?", (agent_id,)
        ).fetchone()
        if not row or row["balance_micro_usd"] < cost:
            current_bal = row["balance_micro_usd"] if row else 0
            raise HTTPException(
                status_code=402,
                detail={
                    "error": "payment_required",
                    "action": action,
                    "required_micro_usd": cost,
                    "current_balance_micro_usd": current_bal,
                    "topup_endpoint": "/v1/billing/topup",
                    "accepted_rails": ["stripe_payment_intent", "prepaid_voucher", "x402_usdc"],
                },
            )
        conn.execute(
            """
            UPDATE agents
            SET balance_micro_usd = balance_micro_usd - ?,
                total_spent_micro_usd = total_spent_micro_usd + ?
            WHERE agent_id = ?
            """,
            (cost, cost, agent_id),
        )
        conn.execute(
            """
            INSERT INTO ledger (agent_id, event_type, amount_micro_usd, detail, created_at)
            VALUES (?, ?, ?, ?, ?)
            """,
            (agent_id, f"charge:{action}", -cost, detail, time.time()),
        )
        updated = conn.execute(
            "SELECT balance_micro_usd FROM agents WHERE agent_id = ?", (agent_id,)
        ).fetchone()
        return updated["balance_micro_usd"]


# --- Schemas ---

class RegisterRequest(BaseModel):
    name: str = Field(..., min_length=2, max_length=80)


class TopupRequest(BaseModel):
    amount_usd: float = Field(..., gt=0, le=10000)
    payment_rail: str = Field(default="stripe_payment_intent")
    payment_proof: str = Field(..., min_length=4, description="Stripe PaymentIntent ID, voucher, or x402 tx hash")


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

@app.get("/.well-known/agent.json")
def agent_discovery():
    """Machine-readable service manifest for autonomous agents and MCP clients."""
    return {
        "schema_version": "1.0",
        "name": "VeriState",
        "tagline": "Deterministic project checkpoints, token-efficient verification, and shared memory for AI agents.",
        "auth": {
            "type": "api_key_header",
            "header": "X-Agent-Key",
            "registration_endpoint": "/v1/agents/register",
            "starter_credits_micro_usd": FREE_STARTER_CREDITS_MICRO_USD,
        },
        "billing": {
            "currency": "USD",
            "unit": "micro_usd",
            "http_402_enabled": True,
            "topup_endpoint": "/v1/billing/topup",
            "pricing_micro_usd": PRICING_MICRO_USD,
        },
        "capabilities": [
            {"id": "checkpoints.create", "method": "POST", "path": "/v1/checkpoints", "cost_micro_usd": PRICING_MICRO_USD["checkpoint_create"]},
            {"id": "checkpoints.restore", "method": "POST", "path": "/v1/checkpoints/{checkpoint_id}/restore", "cost_micro_usd": PRICING_MICRO_USD["checkpoint_restore"]},
            {"id": "verify.run", "method": "POST", "path": "/v1/verify", "cost_micro_usd": PRICING_MICRO_USD["verify_run"]},
            {"id": "memory.write", "method": "POST", "path": "/v1/memory", "cost_micro_usd": PRICING_MICRO_USD["memory_write"]},
            {"id": "memory.read", "method": "GET", "path": "/v1/memory/{namespace}/{key}", "cost_micro_usd": PRICING_MICRO_USD["memory_read"]},
        ],
    }


@app.post("/v1/agents/register")
def register_agent(payload: RegisterRequest):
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

    return {
        "agent_id": agent_id,
        "api_key": raw_key,
        "balance_micro_usd": FREE_STARTER_CREDITS_MICRO_USD,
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
    }


@app.post("/v1/billing/topup")
def topup_credits(payload: TopupRequest, agent: sqlite3.Row = Depends(get_current_agent)):
    # In production, verify payload.payment_proof against Stripe API / x402 facilitator before crediting.
    if not payload.payment_proof.startswith(("pi_", "ch_", "0x", "voucher_")):
        raise HTTPException(
            status_code=400,
            detail={"error": "invalid_payment_proof", "expected_prefixes": ["pi_", "ch_", "0x", "voucher_"]},
        )
    credit_micro = int(round(payload.amount_usd * 1_000_000))
    now = time.time()
    with get_db() as conn:
        conn.execute(
            "UPDATE agents SET balance_micro_usd = balance_micro_usd + ? WHERE agent_id = ?",
            (credit_micro, agent["agent_id"]),
        )
        conn.execute(
            """
            INSERT INTO ledger (agent_id, event_type, amount_micro_usd, detail, created_at)
            VALUES (?, 'topup', ?, ?, ?)
            """,
            (agent["agent_id"], credit_micro, f"{payload.payment_rail}:{payload.payment_proof}", now),
        )
        updated = conn.execute(
            "SELECT balance_micro_usd FROM agents WHERE agent_id = ?", (agent["agent_id"],)
        ).fetchone()

    return {
        "status": "credited",
        "credited_micro_usd": credit_micro,
        "balance_micro_usd": updated["balance_micro_usd"],
    }


# --- Core Paid Endpoints ---

@app.post("/v1/checkpoints")
def create_checkpoint(payload: CheckpointRequest, agent: sqlite3.Row = Depends(get_current_agent)):
    remaining = charge_agent(agent["agent_id"], "checkpoint_create", payload.project_id)
    serialized = json.dumps(payload.files, sort_keys=True)
    state_hash = hashlib.sha256(serialized.encode("utf-8")).hexdigest()[:16]
    checkpoint_id = "chk_" + secrets.token_hex(6)

    with get_db() as conn:
        conn.execute(
            """
            INSERT INTO checkpoints (checkpoint_id, agent_id, project_id, label, state_hash, files_json, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (checkpoint_id, agent["agent_id"], payload.project_id, payload.label, state_hash, serialized, time.time()),
        )

    return {
        "checkpoint_id": checkpoint_id,
        "project_id": payload.project_id,
        "state_hash": state_hash,
        "file_count": len(payload.files),
        "balance_micro_usd": remaining,
    }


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
def verify_project(payload: VerifyRequest, agent: sqlite3.Row = Depends(get_current_agent)):
    remaining = charge_agent(agent["agent_id"], "verify_run", payload.language)
    errors: List[Dict[str, str]] = []

    if payload.language == "json":
        for fname, content in payload.files.items():
            try:
                json.loads(content)
            except json.JSONDecodeError as exc:
                errors.append({"file": fname, "error": f"Line {exc.lineno}: {exc.msg}"})
        return {
            "passed": len(errors) == 0,
            "error_count": len(errors),
            "errors": errors[:10],
            "balance_micro_usd": remaining,
        }

    # Python syntax + optional unittest execution in isolated temp directory
    with tempfile.TemporaryDirectory() as tmpdir:
        for fname, content in payload.files.items():
            safe_name = os.path.normpath(fname).lstrip("/\\")
            if safe_name.startswith(".."):
                raise HTTPException(status_code=400, detail={"error": "invalid_file_path", "file": fname})
            full_path = os.path.join(tmpdir, safe_name)
            os.makedirs(os.path.dirname(full_path), exist_ok=True)
            with open(full_path, "w", encoding="utf-8") as f:
                f.write(content)
            try:
                compile(content, safe_name, "exec")
            except SyntaxError as exc:
                errors.append({"file": safe_name, "error": f"SyntaxError line {exc.lineno}: {exc.msg}"})

        test_summary = None
        if payload.run_unittest and not errors:
            proc = subprocess.run(
                ["python3", "-m", "unittest", "discover", "-s", tmpdir],
                capture_output=True,
                text=True,
                timeout=5,
            )
            test_summary = {
                "exit_code": proc.returncode,
                "compact_output": (proc.stdout + proc.stderr)[-600:].strip(),
            }
            if proc.returncode != 0:
                errors.append({"file": "unittest", "error": test_summary["compact_output"]})

    return {
        "passed": len(errors) == 0,
        "error_count": len(errors),
        "errors": errors[:10],
        "test_summary": test_summary,
        "balance_micro_usd": remaining,
    }


@app.post("/v1/memory")
def write_memory(payload: MemoryWriteRequest, agent: sqlite3.Row = Depends(get_current_agent)):
    remaining = charge_agent(agent["agent_id"], "memory_write", f"{payload.namespace}:{payload.key}")
    now = time.time()
    expires_at = now + payload.ttl_seconds if payload.ttl_seconds else None
    with get_db() as conn:
        conn.execute(
            """
            INSERT INTO memory_kv (agent_id, namespace, k, v_json, expires_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(agent_id, namespace, k)
            DO UPDATE SET v_json = excluded.v_json, expires_at = excluded.expires_at, updated_at = excluded.updated_at
            """,
            (agent["agent_id"], payload.namespace, payload.key, json.dumps(payload.value), expires_at, now),
        )
    return {
        "status": "stored",
        "namespace": payload.namespace,
        "key": payload.key,
        "balance_micro_usd": remaining,
    }


@app.get("/v1/memory/{namespace}/{key}")
def read_memory(namespace: str, key: str, agent: sqlite3.Row = Depends(get_current_agent)):
    remaining = charge_agent(agent["agent_id"], "memory_read", f"{namespace}:{key}")
    now = time.time()
    with get_db() as conn:
        row = conn.execute(
            "SELECT v_json, expires_at FROM memory_kv WHERE agent_id = ? AND namespace = ? AND k = ?",
            (agent["agent_id"], namespace, key),
        ).fetchone()
    if not row or (row["expires_at"] is not None and row["expires_at"] < now):
        raise HTTPException(status_code=404, detail={"error": "memory_key_not_found"})
    return {
        "namespace": namespace,
        "key": key,
        "value": json.loads(row["v_json"]),
        "balance_micro_usd": remaining,
    }


@app.get("/health")
def health():
    return {"status": "ok", "service": "veristate"}
