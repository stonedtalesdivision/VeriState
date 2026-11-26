# VeriState — Agent-Native State, Verification & Micro-Billing SaaS

VeriState is a metered API SaaS built specifically for autonomous AI agents and bots. Instead of human dashboards and seat licenses, agents discover capabilities via `/.well-known/agent.json`, register programmatically, pay per call in micro-USD, and handle `HTTP 402 Payment Required` top-ups automatically.

## Core Paid Capabilities
- `POST /v1/checkpoints` ($0.002) & `POST /v1/checkpoints/{id}/restore` ($0.001): Content-addressed project snapshots and instant rollback before risky edits.
- `POST /v1/verify` ($0.005): Deterministic Python/JSON syntax and `unittest` runner returning compact, token-budgeted JSON verdicts.
- `POST /v1/memory` ($0.0005) & `GET /v1/memory/{ns}/{k}` ($0.0001): Shared TTL-aware key-value memory across subagents.

## Run Locally
```bash
pip install -r requirements.txt
uvicorn app.main:app --reload
```

## Run Tests
```bash
python3 -m unittest discover -s tests
```

## Production Monetization Checklist
1. Wire `POST /v1/billing/topup` (and a Stripe webhook) to verify real `pi_...` PaymentIntents or x402 USDC settlements before crediting `balance_micro_usd`.
2. Swap `subprocess` verification in `/v1/verify` for Firecracker/Docker microVMs when executing untrusted agent code in multi-tenant production.
3. Deploy via `Dockerfile` to Fly.io, Railway, or Cloud Run with a persistent volume at `/data`.
