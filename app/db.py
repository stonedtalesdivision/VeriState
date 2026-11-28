"""SQLite persistence, atomic micro-USD accounting, and traffic analytics."""

import hashlib
import json
import os
import secrets
import sqlite3
import time
from contextlib import contextmanager
from typing import Any, Dict, Optional

from fastapi import HTTPException

from app.config import (
    MAX_CHECKPOINTS_PER_AGENT,
    MAX_MEMORY_KEYS_PER_AGENT,
    MAX_MEMORY_VALUE_BYTES,
    PRICING_MICRO_USD,
    get_db_path,
    is_free_trial_active,
)


@contextmanager
def get_db():
    db_path = get_db_path()
    parent = os.path.dirname(db_path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    conn = sqlite3.connect(db_path, timeout=10.0, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA busy_timeout=5000;")
    conn.execute("PRAGMA foreign_keys=ON;")
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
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

            CREATE TABLE IF NOT EXISTS payment_proofs (
                proof TEXT PRIMARY KEY,
                agent_id TEXT NOT NULL,
                payment_rail TEXT NOT NULL,
                amount_micro_usd INTEGER NOT NULL,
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

            CREATE INDEX IF NOT EXISTS idx_checkpoints_agent_proj
                ON checkpoints(agent_id, project_id, created_at DESC);

            CREATE TABLE IF NOT EXISTS memory_kv (
                agent_id TEXT NOT NULL,
                namespace TEXT NOT NULL,
                k TEXT NOT NULL,
                v_json TEXT NOT NULL,
                expires_at REAL,
                updated_at REAL NOT NULL,
                PRIMARY KEY (agent_id, namespace, k)
            );

            CREATE TABLE IF NOT EXISTS traffic_logs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ts REAL NOT NULL,
                method TEXT NOT NULL,
                path TEXT NOT NULL,
                status_code INTEGER NOT NULL,
                latency_ms REAL NOT NULL,
                client_ip TEXT,
                user_agent TEXT,
                agent_id TEXT
            );

            CREATE INDEX IF NOT EXISTS idx_traffic_ts ON traffic_logs(ts DESC);
            CREATE INDEX IF NOT EXISTS idx_traffic_path ON traffic_logs(path);
            """
        )


def charge_agent(agent_id: str, action: str, detail: str = "") -> int:
    """Deduct action cost atomically, or log free-trial usage without charging."""
    cost = PRICING_MICRO_USD[action]
    if is_free_trial_active():
        with get_db() as conn:
            row = conn.execute(
                "SELECT balance_micro_usd FROM agents WHERE agent_id = ?",
                (agent_id,),
            ).fetchone()
            if not row:
                raise HTTPException(status_code=401, detail={"error": "invalid_agent_key"})
            conn.execute(
                """
                INSERT INTO ledger (agent_id, event_type, amount_micro_usd, detail, created_at)
                VALUES (?, ?, 0, ?, ?)
                """,
                (agent_id, f"trial:{action}", f"would_cost={cost}|{detail}", time.time()),
            )
            return row["balance_micro_usd"]

    with get_db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        cur = conn.execute(
            """
            UPDATE agents
            SET balance_micro_usd = balance_micro_usd - ?,
                total_spent_micro_usd = total_spent_micro_usd + ?
            WHERE agent_id = ? AND balance_micro_usd >= ?
            """,
            (cost, cost, agent_id, cost),
        )
        if cur.rowcount == 0:
            row = conn.execute(
                "SELECT balance_micro_usd FROM agents WHERE agent_id = ?",
                (agent_id,),
            ).fetchone()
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
            INSERT INTO ledger (agent_id, event_type, amount_micro_usd, detail, created_at)
            VALUES (?, ?, ?, ?, ?)
            """,
            (agent_id, f"charge:{action}", -cost, detail, time.time()),
        )
        updated = conn.execute(
            "SELECT balance_micro_usd FROM agents WHERE agent_id = ?",
            (agent_id,),
        ).fetchone()
        return updated["balance_micro_usd"]


def credit_agent(
    agent_id: str,
    credit_micro: int,
    payment_rail: str,
    payment_proof: str,
    ignore_duplicate: bool = False,
) -> dict:
    """Atomically record payment proof (replay protection) and credit agent balance."""
    now = time.time()
    with get_db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        agent_row = conn.execute(
            "SELECT balance_micro_usd FROM agents WHERE agent_id = ?",
            (agent_id,),
        ).fetchone()
        if not agent_row:
            raise HTTPException(status_code=404, detail={"error": "agent_not_found"})

        try:
            conn.execute(
                """
                INSERT INTO payment_proofs (proof, agent_id, payment_rail, amount_micro_usd, created_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (payment_proof, agent_id, payment_rail, credit_micro, now),
            )
        except sqlite3.IntegrityError:
            if ignore_duplicate:
                return {
                    "status": "already_processed",
                    "credited_micro_usd": 0,
                    "balance_micro_usd": agent_row["balance_micro_usd"],
                }
            raise HTTPException(
                status_code=409,
                detail={"error": "payment_proof_already_used", "payment_proof": payment_proof},
            )

        conn.execute(
            "UPDATE agents SET balance_micro_usd = balance_micro_usd + ? WHERE agent_id = ?",
            (credit_micro, agent_id),
        )
        conn.execute(
            """
            INSERT INTO ledger (agent_id, event_type, amount_micro_usd, detail, created_at)
            VALUES (?, 'topup', ?, ?, ?)
            """,
            (agent_id, credit_micro, f"{payment_rail}:{payment_proof}", now),
        )
        updated = conn.execute(
            "SELECT balance_micro_usd FROM agents WHERE agent_id = ?",
            (agent_id,),
        ).fetchone()

    return {
        "status": "credited",
        "credited_micro_usd": credit_micro,
        "balance_micro_usd": updated["balance_micro_usd"],
    }


def record_traffic(
    method: str,
    path: str,
    status_code: int,
    latency_ms: float,
    client_ip: str,
    user_agent: str,
    agent_id: Optional[str] = None,
) -> None:
    try:
        with get_db() as conn:
            conn.execute(
                """
                INSERT INTO traffic_logs (ts, method, path, status_code, latency_ms, client_ip, user_agent, agent_id)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (time.time(), method, path, status_code, round(latency_ms, 2), client_ip, user_agent[:300], agent_id),
            )
    except sqlite3.Error:
        pass


def get_traffic_analytics(days: int = 7) -> dict:
    since = time.time() - max(1, min(days, 90)) * 86400
    with get_db() as conn:
        totals = conn.execute(
            """
            SELECT COUNT(*) AS total_requests,
                   COUNT(DISTINCT client_ip) AS unique_ips,
                   COUNT(DISTINCT user_agent) AS unique_user_agents,
                   COUNT(DISTINCT agent_id) AS active_registered_agents
            FROM traffic_logs
            WHERE ts >= ?
            """,
            (since,),
        ).fetchone()

        by_path = conn.execute(
            """
            SELECT method, path, COUNT(*) AS hits
            FROM traffic_logs
            WHERE ts >= ?
            GROUP BY method, path
            ORDER BY hits DESC
            LIMIT 25
            """,
            (since,),
        ).fetchall()

        top_user_agents = conn.execute(
            """
            SELECT COALESCE(NULLIF(user_agent, ''), '<empty>') AS user_agent,
                   COUNT(*) AS hits,
                   COUNT(DISTINCT client_ip) AS unique_ips
            FROM traffic_logs
            WHERE ts >= ?
            GROUP BY user_agent
            ORDER BY hits DESC
            LIMIT 20
            """,
            (since,),
        ).fetchall()

        registered_agents = conn.execute(
            "SELECT COUNT(*) AS total_agents FROM agents WHERE created_at >= ?",
            (since,),
        ).fetchone()

        trial_rows = conn.execute(
            """
            SELECT event_type, COUNT(*) AS count
            FROM ledger
            WHERE created_at >= ? AND (event_type LIKE 'trial:%' OR event_type LIKE 'charge:%')
            GROUP BY event_type
            ORDER BY count DESC
            """,
            (since,),
        ).fetchall()

    estimated_micro_usd = 0
    action_counts = {}
    for r in trial_rows:
        ev = r["event_type"]
        cnt = r["count"]
        action_counts[ev] = cnt
        action_name = ev.split(":", 1)[1] if ":" in ev else ""
        if action_name in PRICING_MICRO_USD:
            estimated_micro_usd += PRICING_MICRO_USD[action_name] * cnt

    return {
        "window_days": days,
        "summary": {
            **(dict(totals) if totals else {}),
            "newly_registered_agents": registered_agents["total_agents"] if registered_agents else 0,
            "estimated_metered_value_micro_usd": estimated_micro_usd,
            "estimated_metered_value_usd": round(estimated_micro_usd / 1_000_000, 6),
        },
        "action_counts": action_counts,
        "by_path": [dict(r) for r in by_path],
        "top_user_agents": [dict(r) for r in top_user_agents],
    }


def save_checkpoint(agent_id: str, project_id: str, label: Optional[str], normalized_files: Dict[str, str]) -> dict:
    with get_db() as conn:
        cnt = conn.execute(
            "SELECT COUNT(*) AS c FROM checkpoints WHERE agent_id = ?",
            (agent_id,),
        ).fetchone()["c"]
    if cnt >= MAX_CHECKPOINTS_PER_AGENT:
        raise HTTPException(
            status_code=429,
            detail={"error": "checkpoint_quota_exceeded", "max_checkpoints": MAX_CHECKPOINTS_PER_AGENT},
        )

    remaining = charge_agent(agent_id, "checkpoint_create", project_id)
    serialized = json.dumps(normalized_files, sort_keys=True)
    state_hash = hashlib.sha256(serialized.encode("utf-8")).hexdigest()[:16]
    checkpoint_id = "chk_" + secrets.token_hex(6)

    with get_db() as conn:
        conn.execute(
            """
            INSERT INTO checkpoints (checkpoint_id, agent_id, project_id, label, state_hash, files_json, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (checkpoint_id, agent_id, project_id, label, state_hash, serialized, time.time()),
        )

    return {
        "checkpoint_id": checkpoint_id,
        "project_id": project_id,
        "state_hash": state_hash,
        "file_count": len(normalized_files),
        "balance_micro_usd": remaining,
    }


def save_memory(agent_id: str, namespace: str, key: str, value: Any, ttl_seconds: Optional[int]) -> dict:
    serialized = json.dumps(value)
    if len(serialized.encode("utf-8")) > MAX_MEMORY_VALUE_BYTES:
        raise HTTPException(
            status_code=413,
            detail={"error": "memory_value_too_large", "max_bytes": MAX_MEMORY_VALUE_BYTES},
        )

    now = time.time()
    with get_db() as conn:
        exists = conn.execute(
            "SELECT 1 FROM memory_kv WHERE agent_id = ? AND namespace = ? AND k = ?",
            (agent_id, namespace, key),
        ).fetchone()
        if not exists:
            active_cnt = conn.execute(
                "SELECT COUNT(*) AS c FROM memory_kv WHERE agent_id = ? AND (expires_at IS NULL OR expires_at >= ?)",
                (agent_id, now),
            ).fetchone()["c"]
            if active_cnt >= MAX_MEMORY_KEYS_PER_AGENT:
                raise HTTPException(
                    status_code=429,
                    detail={"error": "memory_quota_exceeded", "max_keys": MAX_MEMORY_KEYS_PER_AGENT},
                )

    remaining = charge_agent(agent_id, "memory_write", f"{namespace}:{key}")
    expires_at = now + ttl_seconds if ttl_seconds else None
    with get_db() as conn:
        conn.execute(
            """
            INSERT INTO memory_kv (agent_id, namespace, k, v_json, expires_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(agent_id, namespace, k)
            DO UPDATE SET v_json = excluded.v_json, expires_at = excluded.expires_at, updated_at = excluded.updated_at
            """,
            (agent_id, namespace, key, serialized, expires_at, now),
        )
    return {
        "status": "stored",
        "namespace": namespace,
        "key": key,
        "balance_micro_usd": remaining,
    }
