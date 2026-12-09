# VeriState — Agent-Native State, Verification & Micro-Billing SaaS

VeriState is a metered API SaaS built specifically for autonomous AI agents and bots. Agents discover capabilities via `/.well-known/agent.json`, register programmatically, pay per call in micro-USD (`1 USD = 1,000,000 micro-USD`), and handle `HTTP 402 Payment Required` top-ups automatically.

## Core Capabilities & Pricing
- **Checkpoints**: `POST /v1/checkpoints` (`$0.002`), `GET /v1/checkpoints` (free), `POST /v1/checkpoints/{id}/restore` (`$0.001`) — Content-addressed project snapshots and rollback.
- **Sandboxed Verification**: `POST /v1/verify` (`$0.005`) — JSON validation and isolated Python syntax, `entrypoint`, and `unittest` runner returning compact verdicts. Runs inside ephemeral `--network=none`, `--read-only`, CPU/RAM/PID-capped Docker containers in production.
- **Shared Agent Memory**: `POST /v1/memory` (`$0.0005`), `GET /v1/memory/{ns}/{k}` (`$0.0001`), `DELETE /v1/memory/{ns}/{k}` (free) — TTL-aware key-value memory across subagents.
- **Billing & Replay Protection**: `POST /v1/billing/topup` & `POST /v1/billing/stripe-webhook` — Single-use `payment_proof` tracking (`HTTP 409` on replay), hardened test/voucher mode, and optional live Stripe `PaymentIntent` verification when `STRIPE_SECRET_KEY` is configured.
- **Account & Audit**: `GET /v1/agents/balance`, `GET /v1/agents/ledger`, `GET /health`.

## Run Locally
```bash
pip install -r requirements.txt
uvicorn app.main:app --reload
```
Top-ups are rejected unless a Stripe key is configured. For local development only, set `VERISTATE_ALLOW_TEST_BILLING=true` to accept unverified test vouchers.

## Run Tests
```bash
python -m unittest discover -s tests -v
```

## Agent Discovery & MCP Integration
- **Live Service & Dashboard**: `https://veristate.texvic.tech` (`/dashboard`)
- **AI Crawler Summary**: `/llms.txt`, `/robots.txt`, `/sitemap.xml`
- **Machine Manifest**: `/.well-known/agent.json`
- **Remote MCP Server (Streamable HTTP)**: `POST https://veristate.texvic.tech/mcp` (registry manifest in [server.json](server.json))

### Connect in 10 Seconds (No API Key Needed During Free Trial)
- **Claude Code:**
  ```bash
  claude mcp add --transport http veristate https://veristate.texvic.tech/mcp
  ```
- **Cursor / Windsurf / MCP Clients:** see [examples/claude_cursor_mcp.json](examples/claude_cursor_mcp.json) (`X-Agent-Key` is optional while the launch free trial is active).
- **OpenAI / LangGraph Tool Wrappers:** see [examples/openai_tools_agent.py](examples/openai_tools_agent.py) and [examples/langgraph_agent_tools.py](examples/langgraph_agent_tools.py)

## Python SDK
Install directly from GitHub:
```bash
pip install git+https://github.com/stonedtalesdivision/VeriState.git
```
See [sdk/veristate_agent.py](sdk/veristate_agent.py) (`VeriStateClient`) for programmatic discovery, registration, checkpointing, verification, memory, and automatic `402` top-up retries.

## Deploy on a VPS (Docker Compose + Caddy)
1. Copy `.env.example` to `.env` and set `VERISTATE_DOMAIN` (e.g., `api.yourdomain.com` for automatic Let's Encrypt HTTPS, or `:80` for IP-only HTTP).
2. Set `STRIPE_SECRET_KEY` / `STRIPE_WEBHOOK_SECRET` for live Stripe billing. Test/voucher billing is off by default and is forced off whenever a Stripe key is set; keep `VERISTATE_ALLOW_TEST_BILLING=false` on any public server and confirm `test_billing_enabled` is `false` in `/.well-known/agent.json`.
3. Run the bootstrap script on the VPS:
```bash
bash deploy/vps_setup.sh
```
