"""Billing verification, replay protection, and optional Stripe integration."""

import hashlib
import hmac
import json
import logging
import time
from typing import Optional

import httpx
from fastapi import HTTPException

from app.config import allow_test_billing, get_stripe_secret_key, get_stripe_webhook_secret
from app.db import credit_agent

logger = logging.getLogger("veristate.billing")

RAIL_PREFIXES = {
    "stripe_payment_intent": ("pi_", "ch_"),
    "prepaid_voucher": ("voucher_",),
    "x402_usdc": ("0x",),
}


def _verify_stripe_payment_intent(payment_proof: str, stripe_key: str, agent_id: str) -> int:
    """Verify a Stripe PaymentIntent ID via Stripe API and return micro-USD amount."""
    if not payment_proof.startswith("pi_"):
        raise HTTPException(
            status_code=400,
            detail={"error": "invalid_payment_proof", "message": "Live Stripe verification requires a pi_ PaymentIntent ID."},
        )
    try:
        resp = httpx.get(
            f"https://api.stripe.com/v1/payment_intents/{payment_proof}",
            auth=(stripe_key, ""),
            timeout=10.0,
        )
    except httpx.HTTPError as exc:
        raise HTTPException(
            status_code=502,
            detail={"error": "stripe_upstream_error", "message": str(exc)},
        ) from exc

    if resp.status_code != 200:
        raise HTTPException(
            status_code=400,
            detail={"error": "stripe_payment_not_found", "status_code": resp.status_code},
        )
    intent = resp.json()
    meta_agent = (intent.get("metadata") or {}).get("agent_id")
    if meta_agent and meta_agent != agent_id:
        raise HTTPException(status_code=403, detail={"error": "payment_intent_agent_mismatch"})
    if intent.get("status") != "succeeded":
        raise HTTPException(
            status_code=402,
            detail={"error": "stripe_payment_incomplete", "stripe_status": intent.get("status")},
        )
    if str(intent.get("currency", "")).lower() != "usd":
        raise HTTPException(
            status_code=400,
            detail={"error": "unsupported_currency", "currency": intent.get("currency")},
        )
    amount_cents = int(intent.get("amount_received") or intent.get("amount") or 0)
    if amount_cents <= 0:
        raise HTTPException(status_code=400, detail={"error": "invalid_stripe_amount"})
    return amount_cents * 10_000  # 1 cent = 10,000 micro-USD


def verify_and_credit_topup(
    agent_id: str,
    amount_usd: float,
    payment_rail: str,
    payment_proof: str,
) -> dict:
    if payment_rail not in RAIL_PREFIXES:
        raise HTTPException(
            status_code=400,
            detail={
                "error": "unsupported_payment_rail",
                "accepted_rails": list(RAIL_PREFIXES.keys()),
            },
        )

    expected_prefixes = RAIL_PREFIXES[payment_rail]
    if not payment_proof.startswith(expected_prefixes):
        raise HTTPException(
            status_code=400,
            detail={
                "error": "invalid_payment_proof",
                "payment_rail": payment_rail,
                "expected_prefixes": list(expected_prefixes),
            },
        )

    stripe_key = get_stripe_secret_key()
    if stripe_key and payment_rail == "stripe_payment_intent":
        credit_micro = _verify_stripe_payment_intent(payment_proof, stripe_key, agent_id)
    elif not allow_test_billing():
        raise HTTPException(
            status_code=400,
            detail={
                "error": "test_billing_disabled",
                "message": (
                    "Only verified Stripe PaymentIntents are accepted. For local development only, set "
                    "VERISTATE_ALLOW_TEST_BILLING=true (ignored whenever STRIPE_SECRET_KEY is set)."
                ),
            },
        )
    else:
        credit_micro = int(round(amount_usd * 1_000_000))
        logger.warning(
            "TEST BILLING: credited %s micro-USD to agent %s via %s without payment verification",
            credit_micro,
            agent_id,
            payment_rail,
        )

    if credit_micro <= 0:
        raise HTTPException(status_code=400, detail={"error": "invalid_credit_amount"})

    return credit_agent(
        agent_id=agent_id,
        credit_micro=credit_micro,
        payment_rail=payment_rail,
        payment_proof=payment_proof,
    )


def _verify_stripe_signature(payload: bytes, sig_header: str, secret: str, tolerance_seconds: int = 300) -> None:
    parts = {}
    for item in sig_header.split(","):
        if "=" in item:
            k, v = item.split("=", 1)
            parts.setdefault(k.strip(), []).append(v.strip())
    timestamps = parts.get("t", [])
    signatures = parts.get("v1", [])
    if not timestamps or not signatures:
        raise HTTPException(status_code=400, detail={"error": "invalid_stripe_signature"})

    try:
        ts = int(timestamps[0])
    except ValueError as exc:
        raise HTTPException(status_code=400, detail={"error": "invalid_stripe_timestamp"}) from exc

    if abs(time.time() - ts) > tolerance_seconds:
        raise HTTPException(status_code=400, detail={"error": "stale_stripe_signature"})

    signed_payload = f"{ts}.".encode("utf-8") + payload
    expected = hmac.new(secret.encode("utf-8"), signed_payload, hashlib.sha256).hexdigest()
    if not any(hmac.compare_digest(expected, sig) for sig in signatures):
        raise HTTPException(status_code=400, detail={"error": "stripe_signature_mismatch"})


def process_stripe_webhook(raw_body: bytes, sig_header: Optional[str]) -> dict:
    secret = get_stripe_webhook_secret()
    if not secret:
        raise HTTPException(status_code=503, detail={"error": "stripe_webhook_not_configured"})
    if not sig_header:
        raise HTTPException(status_code=400, detail={"error": "missing_stripe_signature"})

    _verify_stripe_signature(raw_body, sig_header, secret)
    try:
        event = json.loads(raw_body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise HTTPException(status_code=400, detail={"error": "invalid_json_payload"}) from exc

    if event.get("type") != "payment_intent.succeeded":
        return {"status": "ignored", "event_type": event.get("type")}

    intent = event.get("data", {}).get("object", {})
    if str(intent.get("currency", "usd")).lower() != "usd":
        raise HTTPException(status_code=400, detail={"error": "unsupported_currency", "currency": intent.get("currency")})
    metadata = intent.get("metadata") or {}
    agent_id = metadata.get("agent_id")
    pi_id = intent.get("id")
    amount_cents = int(intent.get("amount_received") or intent.get("amount") or 0)
    if not agent_id or not pi_id or amount_cents <= 0:
        raise HTTPException(status_code=400, detail={"error": "missing_agent_id_or_amount"})

    return credit_agent(
        agent_id=agent_id,
        credit_micro=amount_cents * 10_000,
        payment_rail="stripe_payment_intent",
        payment_proof=pi_id,
        ignore_duplicate=True,
    )
