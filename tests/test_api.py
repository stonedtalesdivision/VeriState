import hashlib
import hmac
import json
import os
import subprocess
import tempfile
import time
import unittest
from unittest.mock import MagicMock, patch

import httpx
from fastapi.testclient import TestClient

os.environ["VERISTATE_DB_PATH"] = os.path.join(tempfile.gettempdir(), "veristate_test.db")
os.environ["VERISTATE_VERIFY_MODE"] = "subprocess"
os.environ["VERISTATE_RATE_LIMIT_RPM"] = "0"
# Test billing is opt-in; most tests top up with unverified vouchers, so enable it here.
os.environ["VERISTATE_ALLOW_TEST_BILLING"] = "true"
if os.path.exists(os.environ["VERISTATE_DB_PATH"]):
    os.remove(os.environ["VERISTATE_DB_PATH"])

from app.main import app, init_db  # noqa: E402
from app.sandbox import build_tar_bytes, verify_files  # noqa: E402
from sdk.veristate_agent import VeriStateClient  # noqa: E402


class _TestClientTransport(httpx.BaseTransport):
    """Adapts FastAPI TestClient for synchronous VeriStateClient tests."""

    def __init__(self, tc: TestClient):
        self._tc = tc

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        resp = self._tc.request(
            method=request.method,
            url=str(request.url),
            headers=dict(request.headers),
            content=request.content,
        )
        return httpx.Response(
            status_code=resp.status_code,
            headers=resp.headers,
            content=resp.content,
            request=request,
        )


class TestVeriStateAPI(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        init_db()
        cls.client = TestClient(app)

    def _register(self, name: str = "test-bot") -> tuple[str, dict]:
        reg = self.client.post("/v1/agents/register", json={"name": name})
        self.assertEqual(reg.status_code, 200)
        data = reg.json()
        return data["agent_id"], {"X-Agent-Key": data["api_key"]}

    def test_discovery_health_and_full_agent_lifecycle(self):
        root_json = self.client.get("/", headers={"Accept": "application/json"})
        self.assertEqual(root_json.status_code, 200)
        self.assertEqual(root_json.json()["service"], "VeriState")

        root_html = self.client.get("/", headers={"Accept": "text/html"})
        self.assertEqual(root_html.status_code, 200)
        self.assertIn("VeriState Dashboard", root_html.text)

        dash = self.client.get("/dashboard")
        self.assertEqual(dash.status_code, 200)
        self.assertIn("VeriState Dashboard", dash.text)

        health = self.client.get("/health")
        self.assertEqual(health.status_code, 200)
        self.assertEqual(health.json()["status"], "ok")

        disc = self.client.get("/.well-known/agent.json")
        self.assertEqual(disc.status_code, 200)
        self.assertTrue(disc.json()["billing"]["http_402_enabled"])

        _, headers = self._register("coder-bot-alpha")

        # Create, list, and restore checkpoint
        chk = self.client.post(
            "/v1/checkpoints",
            headers=headers,
            json={"project_id": "repo-1", "label": "pre-refactor", "files": {"main.py": "print('ok')"}},
        )
        self.assertEqual(chk.status_code, 200)
        chk_id = chk.json()["checkpoint_id"]

        listed = self.client.get("/v1/checkpoints", params={"project_id": "repo-1"}, headers=headers)
        self.assertEqual(listed.status_code, 200)
        self.assertTrue(any(c["checkpoint_id"] == chk_id for c in listed.json()["checkpoints"]))

        restored = self.client.post(f"/v1/checkpoints/{chk_id}/restore", headers=headers)
        self.assertEqual(restored.status_code, 200)
        self.assertEqual(restored.json()["files"]["main.py"], "print('ok')")

        # Verify Python + unittest + entrypoint
        ver = self.client.post(
            "/v1/verify",
            headers=headers,
            json={
                "language": "python",
                "entrypoint": "calc.py",
                "run_unittest": True,
                "files": {
                    "calc.py": "def add(a, b): return a + b\n",
                    "test_calc.py": (
                        "import unittest\nfrom calc import add\n"
                        "class T(unittest.TestCase):\n"
                        "    def test_add(self): self.assertEqual(add(2, 3), 5)\n"
                    ),
                },
            },
        )
        self.assertEqual(ver.status_code, 200)
        self.assertTrue(ver.json()["passed"])

        # Shared memory write / list / read / delete
        mem_w = self.client.post(
            "/v1/memory",
            headers=headers,
            json={"namespace": "build", "key": "plan", "value": {"step": 2}},
        )
        self.assertEqual(mem_w.status_code, 200)
        mem_list = self.client.get("/v1/memory", headers=headers)
        self.assertEqual(mem_list.status_code, 200)
        self.assertTrue(any(k["namespace"] == "build" and k["key"] == "plan" for k in mem_list.json()["keys"]))
        mem_r = self.client.get("/v1/memory/build/plan", headers=headers)
        self.assertEqual(mem_r.status_code, 200)
        self.assertEqual(mem_r.json()["value"]["step"], 2)

        mem_d = self.client.delete("/v1/memory/build/plan", headers=headers)
        self.assertEqual(mem_d.status_code, 200)
        self.assertEqual(self.client.get("/v1/memory/build/plan", headers=headers).status_code, 404)

        # Exhaust starter credits to trigger HTTP 402, then top up
        last_resp = None
        for _ in range(6):
            last_resp = self.client.post(
                "/v1/verify",
                headers=headers,
                json={"language": "json", "files": {"a.json": "{}"}},
            )
            if last_resp.status_code == 402:
                break
        self.assertIsNotNone(last_resp)
        self.assertEqual(last_resp.status_code, 402)
        self.assertEqual(last_resp.json()["detail"]["error"], "payment_required")

        topup = self.client.post(
            "/v1/billing/topup",
            headers=headers,
            json={"amount_usd": 2.0, "payment_rail": "stripe_payment_intent", "payment_proof": "pi_test_unique_1"},
        )
        self.assertEqual(topup.status_code, 200)
        self.assertGreater(topup.json()["balance_micro_usd"], 1_900_000)

        ledger = self.client.get("/v1/agents/ledger", headers=headers)
        self.assertEqual(ledger.status_code, 200)
        self.assertGreaterEqual(len(ledger.json()["entries"]), 4)

    def test_payment_replay_protection_and_rail_validation(self):
        _, headers = self._register("replay-bot")

        bad_rail = self.client.post(
            "/v1/billing/topup",
            headers=headers,
            json={"amount_usd": 1.0, "payment_rail": "prepaid_voucher", "payment_proof": "pi_wrong_rail"},
        )
        self.assertEqual(bad_rail.status_code, 400)

        proof = "voucher_single_use_999"
        ok = self.client.post(
            "/v1/billing/topup",
            headers=headers,
            json={"amount_usd": 1.0, "payment_rail": "prepaid_voucher", "payment_proof": proof},
        )
        self.assertEqual(ok.status_code, 200)

        replay = self.client.post(
            "/v1/billing/topup",
            headers=headers,
            json={"amount_usd": 1.0, "payment_rail": "prepaid_voucher", "payment_proof": proof},
        )
        self.assertEqual(replay.status_code, 409)
        self.assertEqual(replay.json()["detail"]["error"], "payment_proof_already_used")

    def test_test_billing_is_opt_in_and_off_with_stripe_key(self):
        _, headers = self._register("optin-bot")
        voucher = {"amount_usd": 10000.0, "payment_rail": "prepaid_voucher", "payment_proof": "voucher_optin_1"}
        usdc = {"amount_usd": 10000.0, "payment_rail": "x402_usdc", "payment_proof": "0xdeadbeef"}

        # Unset flag: unverified vouchers and fake USDC proofs must be rejected.
        with patch.dict(os.environ):
            os.environ.pop("VERISTATE_ALLOW_TEST_BILLING", None)
            os.environ.pop("STRIPE_SECRET_KEY", None)
            for body in (voucher, usdc):
                resp = self.client.post("/v1/billing/topup", headers=headers, json=body)
                self.assertEqual(resp.status_code, 400)
                self.assertEqual(resp.json()["detail"]["error"], "test_billing_disabled")
            disc = self.client.get("/.well-known/agent.json").json()
            self.assertFalse(disc["billing"]["test_billing_enabled"])

        # Flag explicitly true but Stripe configured: still rejected.
        with patch.dict(os.environ, {"VERISTATE_ALLOW_TEST_BILLING": "true", "STRIPE_SECRET_KEY": "sk_test_123"}):
            for body in (voucher, usdc):
                resp = self.client.post("/v1/billing/topup", headers=headers, json=body)
                self.assertEqual(resp.status_code, 400)
                self.assertEqual(resp.json()["detail"]["error"], "test_billing_disabled")

        # Explicit opt-in without Stripe: accepted (local development).
        with patch.dict(os.environ, {"VERISTATE_ALLOW_TEST_BILLING": "true"}):
            os.environ.pop("STRIPE_SECRET_KEY", None)
            ok = self.client.post(
                "/v1/billing/topup",
                headers=headers,
                json={"amount_usd": 1.0, "payment_rail": "prepaid_voucher", "payment_proof": "voucher_optin_ok"},
            )
            self.assertEqual(ok.status_code, 200)

    def test_allow_test_billing_matrix(self):
        from app.config import allow_test_billing

        cases = [
            ({}, False),
            ({"VERISTATE_ALLOW_TEST_BILLING": "false"}, False),
            ({"VERISTATE_ALLOW_TEST_BILLING": "true"}, True),
            ({"VERISTATE_ALLOW_TEST_BILLING": "1"}, True),
            ({"STRIPE_SECRET_KEY": "sk_test_123"}, False),
            ({"STRIPE_SECRET_KEY": "sk_test_123", "VERISTATE_ALLOW_TEST_BILLING": "true"}, False),
        ]
        for env, expected in cases:
            with patch.dict(os.environ):
                os.environ.pop("VERISTATE_ALLOW_TEST_BILLING", None)
                os.environ.pop("STRIPE_SECRET_KEY", None)
                os.environ.update(env)
                self.assertEqual(allow_test_billing(), expected, env)

    def test_stripe_live_verification_and_webhook(self):
        agent_id, headers = self._register("stripe-bot")

        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {"status": "succeeded", "currency": "usd", "amount_received": 500}

        with patch.dict(os.environ, {"STRIPE_SECRET_KEY": "sk_test_123", "STRIPE_WEBHOOK_SECRET": "whsec_test_123"}):
            with patch("app.billing.httpx.get", return_value=mock_resp) as mock_get:
                topup = self.client.post(
                    "/v1/billing/topup",
                    headers=headers,
                    json={"amount_usd": 5.0, "payment_rail": "stripe_payment_intent", "payment_proof": "pi_live_1"},
                )
                self.assertEqual(topup.status_code, 200)
                self.assertEqual(topup.json()["credited_micro_usd"], 5_000_000)
                mock_get.assert_called_once()

            event = {
                "type": "payment_intent.succeeded",
                "data": {"object": {"id": "pi_webhook_1", "amount_received": 250, "metadata": {"agent_id": agent_id}}},
            }
            body = json.dumps(event).encode("utf-8")
            ts = int(time.time())
            sig = hmac.new(b"whsec_test_123", f"{ts}.".encode("utf-8") + body, hashlib.sha256).hexdigest()
            wh_headers = {"Stripe-Signature": f"t={ts},v1={sig}"}

            wh1 = self.client.post("/v1/billing/stripe-webhook", content=body, headers=wh_headers)
            self.assertEqual(wh1.status_code, 200)
            self.assertEqual(wh1.json()["credited_micro_usd"], 2_500_000)

            # Duplicate webhook delivery should be idempotent
            wh2 = self.client.post("/v1/billing/stripe-webhook", content=body, headers=wh_headers)
            self.assertEqual(wh2.status_code, 200)
            self.assertEqual(wh2.json()["status"], "already_processed")

    def test_sandbox_path_traversal_and_secret_isolation(self):
        _, headers = self._register("sandbox-bot")

        bad_path = self.client.post(
            "/v1/verify",
            headers=headers,
            json={"language": "python", "files": {"../escape.py": "print(1)"}},
        )
        self.assertEqual(bad_path.status_code, 400)

        with patch.dict(os.environ, {"STRIPE_SECRET_KEY": "sk_super_secret_should_not_leak"}):
            ver = self.client.post(
                "/v1/verify",
                headers=headers,
                json={
                    "language": "python",
                    "entrypoint": "check_env.py",
                    "files": {
                        "check_env.py": "import os, sys\nsys.exit(1 if 'STRIPE_SECRET_KEY' in os.environ else 0)\n",
                    },
                },
            )
            self.assertEqual(ver.status_code, 200)
            self.assertTrue(ver.json()["passed"])

    def test_docker_sandbox_invocation_and_timeout(self):
        tar_bytes = build_tar_bytes({"a.py": "print('hi')"})
        self.assertGreater(len(tar_bytes), 0)

        ok_proc = MagicMock(returncode=0, stdout=b"Ran 1 test in 0.001s\nOK", stderr=b"")
        with patch.dict(os.environ, {"VERISTATE_VERIFY_MODE": "docker"}):
            with patch("app.sandbox.shutil.which", return_value="/usr/bin/docker"):
                with patch("app.sandbox.subprocess.run", return_value=ok_proc) as mock_run:
                    res = verify_files("python", {"test_a.py": "import unittest\n"}, run_unittest=True)
                    self.assertTrue(res["passed"])
                    self.assertEqual(res["test_summary"]["sandbox"], "docker")
                    cmd = mock_run.call_args[0][0]
                    self.assertIn("--network", cmd)
                    self.assertIn("none", cmd)
                    self.assertIn("--read-only", cmd)
                    self.assertIn("ALL", cmd)

                with patch("app.sandbox.subprocess.run", side_effect=[subprocess.TimeoutExpired("docker", 5), MagicMock()]) as mock_timeout:
                    res_to = verify_files("python", {"loop.py": "while True: pass\n"}, entrypoint="loop.py")
                    self.assertFalse(res_to["passed"])
                    self.assertTrue(res_to["test_summary"]["timed_out"])
                    cleanup_cmd = mock_timeout.call_args_list[1][0][0]
                    self.assertEqual(cleanup_cmd[:3], ["docker", "rm", "-f"])

    def test_memory_ttl_expiry_does_not_charge(self):
        _, headers = self._register("ttl-bot")
        self.client.post(
            "/v1/memory",
            headers=headers,
            json={"namespace": "temp", "key": "short", "value": "v", "ttl_seconds": 1},
        )
        bal_before = self.client.get("/v1/agents/balance", headers=headers).json()["balance_micro_usd"]

        # Fast-forward time check using patch on time.time
        with patch("app.main.time.time", return_value=time.time() + 10):
            miss = self.client.get("/v1/memory/temp/short", headers=headers)
            self.assertEqual(miss.status_code, 404)

        bal_after = self.client.get("/v1/agents/balance", headers=headers).json()["balance_micro_usd"]
        self.assertEqual(bal_before, bal_after)

    def test_sdk_auto_402_retry(self):
        transport = _TestClientTransport(self.client)
        proof_counter = iter(["voucher_sdk_1", "voucher_sdk_2"])
        with VeriStateClient(
            base_url="http://testserver",
            auto_topup_proof=lambda: next(proof_counter),
            transport=transport,
        ) as sdk:
            disc = sdk.discover()
            self.assertEqual(disc["name"], "VeriState")
            sdk.register("sdk-agent")

            # Spend starter credits (25,000 micro-USD) -> 5 verify calls = 25,000; 6th triggers 402 + auto top-up
            for _ in range(6):
                res = sdk.verify("json", {"ok.json": "{}"})
                self.assertTrue(res["passed"])

            bal = sdk.balance()
            self.assertGreater(bal["balance_micro_usd"], 900_000)

    def test_free_trial_window_and_admin_analytics(self):
        future_iso = "2099-01-01T00:00:00Z"
        past_iso = "2020-01-01T00:00:00Z"

        with patch.dict(os.environ, {"VERISTATE_FREE_TRIAL_UNTIL": future_iso, "VERISTATE_ADMIN_TOKEN": "adm_secret_123"}):
            disc = self.client.get("/.well-known/agent.json").json()
            self.assertTrue(disc["billing"]["free_trial"]["active"])
            self.assertFalse(disc["billing"]["http_402_enabled"])

            _, headers = self._register("trial-bot")
            # Run 7 verify calls (35,000 micro-USD worth > 25,000 starter balance) without 402
            for _ in range(7):
                r = self.client.post(
                    "/v1/verify",
                    headers={**headers, "User-Agent": "CustomAgent/2.0", "X-Real-IP": "203.0.113.42"},
                    json={"language": "json", "files": {"a.json": "{}"}},
                )
                self.assertEqual(r.status_code, 200)
                self.assertEqual(r.json()["balance_micro_usd"], 25_000)

            ledger = self.client.get("/v1/agents/ledger", headers=headers).json()["entries"]
            self.assertTrue(any(e["event_type"] == "trial:verify_run" and e["amount_micro_usd"] == 0 for e in ledger))

            # Admin analytics auth + content
            unauth = self.client.get("/v1/admin/analytics")
            self.assertEqual(unauth.status_code, 401)
            stats = self.client.get("/v1/admin/analytics", headers={"X-Admin-Token": "adm_secret_123"})
            self.assertEqual(stats.status_code, 200)
            body = stats.json()
            self.assertGreaterEqual(body["summary"]["total_requests"], 7)
            self.assertGreater(body["summary"]["estimated_metered_value_micro_usd"], 0)
            self.assertTrue(any(ua["user_agent"] == "CustomAgent/2.0" for ua in body["top_user_agents"]))

        # Once trial expires, 402 enforcement resumes immediately
        with patch.dict(os.environ, {"VERISTATE_FREE_TRIAL_UNTIL": past_iso}):
            _, headers2 = self._register("post-trial-bot")
            last_r = None
            for _ in range(6):
                last_r = self.client.post(
                    "/v1/verify",
                    headers=headers2,
                    json={"language": "json", "files": {"a.json": "{}"}},
                )
            self.assertIsNotNone(last_r)
            self.assertEqual(last_r.status_code, 402)

    def test_mcp_and_crawler_discovery_endpoints(self):
        llms = self.client.get("/llms.txt")
        self.assertEqual(llms.status_code, 200)
        self.assertIn("/mcp", llms.text)

        robots = self.client.get("/robots.txt")
        self.assertEqual(robots.status_code, 200)
        self.assertIn("Disallow: /v1/admin/", robots.text)

        sitemap = self.client.get("/sitemap.xml")
        self.assertEqual(sitemap.status_code, 200)
        self.assertIn("<urlset", sitemap.text)

        mcp_meta = self.client.get("/mcp")
        self.assertEqual(mcp_meta.status_code, 200)
        self.assertIn("veristate_verify", mcp_meta.json()["tools"])

        init_res = self.client.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "initialize"})
        self.assertEqual(init_res.status_code, 200)
        self.assertEqual(init_res.json()["result"]["serverInfo"]["name"], "veristate")

        tools_res = self.client.post("/mcp", json={"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
        self.assertEqual(tools_res.status_code, 200)
        self.assertGreaterEqual(len(tools_res.json()["result"]["tools"]), 7)

        reg_call = self.client.post(
            "/mcp",
            json={
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {"name": "veristate_register_agent", "arguments": {"name": "mcp-bot"}},
            },
        )
        self.assertEqual(reg_call.status_code, 200)
        reg_payload = json.loads(reg_call.json()["result"]["content"][0]["text"])
        mcp_key = reg_payload["api_key"]

        ver_call = self.client.post(
            "/mcp",
            headers={"X-Agent-Key": mcp_key},
            json={
                "jsonrpc": "2.0",
                "id": 4,
                "method": "tools/call",
                "params": {
                    "name": "veristate_verify",
                    "arguments": {"language": "json", "files": {"ok.json": "{}"}},
                },
            },
        )
        self.assertEqual(ver_call.status_code, 200)
        ver_payload = json.loads(ver_call.json()["result"]["content"][0]["text"])
        self.assertTrue(ver_payload["passed"])

        # Verify stdio MCP entrypoint (used by Glama / local MCP clients)
        stdio_in = "\n".join([
            json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize"}),
            json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}),
            json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list"}),
        ]) + "\n"
        proc = subprocess.run(
            [__import__("sys").executable, "-m", "app.mcp_stdio"],
            input=stdio_in,
            capture_output=True,
            text=True,
            timeout=10,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        lines = [json.loads(line) for line in proc.stdout.strip().splitlines() if line.strip()]
        self.assertEqual(len(lines), 2)
        self.assertEqual(lines[0]["result"]["serverInfo"]["name"], "veristate")
        self.assertGreaterEqual(len(lines[1]["result"]["tools"]), 7)

    def test_security_hardening_limits_and_billing_guards(self):
        # HEAD / and HEAD /health should return 200 OK
        self.assertEqual(self.client.head("/").status_code, 200)
        self.assertEqual(self.client.head("/health").status_code, 200)

        # Memory value size cap (64 KiB)
        _, headers = self._register("sec-bot")
        big_mem = self.client.post(
            "/v1/memory",
            headers=headers,
            json={"namespace": "sec", "key": "huge", "value": "x" * 70_000},
        )
        self.assertEqual(big_mem.status_code, 413)

        # Docker sandbox includes --memory-swap and --ulimit nofile
        from app.sandbox import build_docker_command
        cmd = build_docker_command("test_sec", "python:3.11-slim", {"run_unittest": False})
        self.assertIn("--memory-swap", cmd)
        self.assertIn("--ulimit", cmd)
        self.assertIn("nofile=64:64", cmd)

        # Stripe cross-agent PaymentIntent mismatch & non-USD webhook rejection
        other_id, _ = self._register("other-bot")
        mismatch_resp = MagicMock()
        mismatch_resp.status_code = 200
        mismatch_resp.json.return_value = {
            "status": "succeeded",
            "currency": "usd",
            "amount_received": 500,
            "metadata": {"agent_id": other_id},
        }
        with patch.dict(os.environ, {"STRIPE_SECRET_KEY": "sk_test_123", "STRIPE_WEBHOOK_SECRET": "whsec_test_123"}):
            with patch("app.billing.httpx.get", return_value=mismatch_resp):
                r_mis = self.client.post(
                    "/v1/billing/topup",
                    headers=headers,
                    json={"amount_usd": 5.0, "payment_rail": "stripe_payment_intent", "payment_proof": "pi_other_1"},
                )
                self.assertEqual(r_mis.status_code, 403)

            eur_event = {
                "type": "payment_intent.succeeded",
                "data": {"object": {"id": "pi_eur_1", "currency": "eur", "amount_received": 500, "metadata": {"agent_id": other_id}}},
            }
            body = json.dumps(eur_event).encode("utf-8")
            ts = int(time.time())
            sig = hmac.new(b"whsec_test_123", f"{ts}.".encode("utf-8") + body, hashlib.sha256).hexdigest()
            r_eur = self.client.post("/v1/billing/stripe-webhook", content=body, headers={"Stripe-Signature": f"t={ts},v1={sig}"})
            self.assertEqual(r_eur.status_code, 400)

        # Dual IP + key rate limiting prevents key-rotation bypass from same IP
        from app.main import _RATE_BUCKETS
        _RATE_BUCKETS.clear()
        with patch.dict(os.environ, {"VERISTATE_RATE_LIMIT_RPM": "5", "VERISTATE_REGISTER_RATE_LIMIT_RPM": "2"}):
            ip_headers = {"X-Real-IP": "198.51.100.77"}
            self.assertEqual(self.client.post("/v1/agents/register", headers=ip_headers, json={"name": "r1"}).status_code, 200)
            self.assertEqual(self.client.post("/v1/agents/register", headers=ip_headers, json={"name": "r2"}).status_code, 200)
            self.assertEqual(self.client.post("/v1/agents/register", headers=ip_headers, json={"name": "r3"}).status_code, 429)
        _RATE_BUCKETS.clear()

        # MCP batch size cap (>10 items rejected)
        big_batch = [{"jsonrpc": "2.0", "id": i, "method": "ping"} for i in range(11)]
        batch_resp = self.client.post("/mcp", json=big_batch)
        self.assertEqual(batch_resp.status_code, 400)

        # VERISTATE_PUBLIC_URL pins canonical domain against X-Forwarded-Host spoofing
        with patch.dict(os.environ, {"VERISTATE_PUBLIC_URL": "https://veristate.texvic.tech"}):
            llms = self.client.get("/llms.txt", headers={"X-Forwarded-Host": "evil.example"})
            self.assertEqual(llms.status_code, 200)
            self.assertIn("https://veristate.texvic.tech/mcp", llms.text)
            self.assertNotIn("evil.example", llms.text)

        # Dashboard avoids inline JS string interpolation in onclick attributes
        dash_html = self.client.get("/dashboard").text
        self.assertNotIn("onclick=\"readMemory(", dash_html)
        self.assertNotIn("onclick=\"restoreCheckpoint(", dash_html)
        self.assertIn("data-action=\"read\"", dash_html)

    def test_zero_config_mcp_during_free_trial_and_isolation(self):
        # Without free trial, unauthenticated MCP tool call fails with 401
        with patch.dict(os.environ, {"VERISTATE_FREE_TRIAL_UNTIL": "2020-01-01T00:00:00Z"}):
            no_auth = self.client.post(
                "/mcp",
                json={
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "tools/call",
                    "params": {"name": "veristate_verify", "arguments": {"language": "json", "files": {"a.json": "{}"}}},
                },
            ).json()
            self.assertTrue(no_auth["result"]["isError"])
            self.assertIn("401", no_auth["result"]["content"][0]["text"])

        # During active free trial, MCP works with zero API key (or literal ${VAR} placeholder) and isolates by IP
        with patch.dict(os.environ, {"VERISTATE_FREE_TRIAL_UNTIL": "2099-01-01T00:00:00Z"}):
            ip_a = {"X-Real-IP": "198.51.100.10", "X-Agent-Key": "${VERISTATE_API_KEY}"}
            ip_b = {"X-Real-IP": "198.51.100.20"}

            ver_ok = self.client.post(
                "/mcp",
                headers=ip_a,
                json={
                    "jsonrpc": "2.0",
                    "id": 2,
                    "method": "tools/call",
                    "params": {"name": "veristate_verify", "arguments": {"language": "json", "files": {"a.json": "{}"}}},
                },
            ).json()
            self.assertFalse(ver_ok["result"]["isError"])
            self.assertTrue(json.loads(ver_ok["result"]["content"][0]["text"])["passed"])

            mem_w = self.client.post(
                "/mcp",
                headers=ip_a,
                json={
                    "jsonrpc": "2.0",
                    "id": 3,
                    "method": "tools/call",
                    "params": {"name": "veristate_memory_write", "arguments": {"namespace": "trial", "key": "secret", "value": "only_a"}},
                },
            ).json()
            self.assertFalse(mem_w["result"]["isError"])

            # Different IP cannot read IP A's trial memory
            mem_r_b = self.client.post(
                "/mcp",
                headers=ip_b,
                json={
                    "jsonrpc": "2.0",
                    "id": 4,
                    "method": "tools/call",
                    "params": {"name": "veristate_memory_read", "arguments": {"namespace": "trial", "key": "secret"}},
                },
            ).json()
            self.assertTrue(mem_r_b["result"]["isError"])
            self.assertIn("404", mem_r_b["result"]["content"][0]["text"])


if __name__ == "__main__":
    unittest.main()
