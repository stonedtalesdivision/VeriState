import os
import tempfile
import unittest
from fastapi.testclient import TestClient

os.environ["VERISTATE_DB_PATH"] = os.path.join(tempfile.gettempdir(), "veristate_test.db")
if os.path.exists(os.environ["VERISTATE_DB_PATH"]):
    os.remove(os.environ["VERISTATE_DB_PATH"])

from app.main import app, init_db  # noqa: E402


class TestVeriStateAPI(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        init_db()
        cls.client = TestClient(app)

    def test_discovery_and_full_agent_lifecycle(self):
        # 1. Machine discovery
        disc = self.client.get("/.well-known/agent.json")
        self.assertEqual(disc.status_code, 200)
        self.assertTrue(disc.json()["billing"]["http_402_enabled"])

        # 2. Programmatic registration
        reg = self.client.post("/v1/agents/register", json={"name": "coder-bot-alpha"})
        self.assertEqual(reg.status_code, 200)
        key = reg.json()["api_key"]
        headers = {"X-Agent-Key": key}

        # 3. Create checkpoint & restore
        chk = self.client.post(
            "/v1/checkpoints",
            headers=headers,
            json={"project_id": "repo-1", "label": "pre-refactor", "files": {"main.py": "print('ok')"}},
        )
        self.assertEqual(chk.status_code, 200)
        chk_id = chk.json()["checkpoint_id"]

        restored = self.client.post(f"/v1/checkpoints/{chk_id}/restore", headers=headers)
        self.assertEqual(restored.status_code, 200)
        self.assertEqual(restored.json()["files"]["main.py"], "print('ok')")

        # 4. Verify Python + unittest
        ver = self.client.post(
            "/v1/verify",
            headers=headers,
            json={
                "language": "python",
                "run_unittest": True,
                "files": {
                    "calc.py": "def add(a, b): return a + b\n",
                    "test_calc.py": "import unittest\nfrom calc import add\nclass T(unittest.TestCase):\n    def test_add(self): self.assertEqual(add(2, 3), 5)\n",
                },
            },
        )
        self.assertEqual(ver.status_code, 200)
        self.assertTrue(ver.json()["passed"])

        # 5. Shared memory write/read
        mem_w = self.client.post(
            "/v1/memory",
            headers=headers,
            json={"namespace": "build", "key": "plan", "value": {"step": 2}},
        )
        self.assertEqual(mem_w.status_code, 200)
        mem_r = self.client.get("/v1/memory/build/plan", headers=headers)
        self.assertEqual(mem_r.status_code, 200)
        self.assertEqual(mem_r.json()["value"]["step"], 2)

        # 6. Exhaust starter credits to trigger HTTP 402, then top up
        for _ in range(5):
            r = self.client.post(
                "/v1/verify",
                headers=headers,
                json={"language": "json", "files": {"a.json": "{}"}},
            )
            if r.status_code == 402:
                break
        self.assertEqual(r.status_code, 402)
        self.assertEqual(r.json()["detail"]["error"], "payment_required")

        topup = self.client.post(
            "/v1/billing/topup",
            headers=headers,
            json={"amount_usd": 2.0, "payment_rail": "stripe_payment_intent", "payment_proof": "pi_test_12345"},
        )
        self.assertEqual(topup.status_code, 200)
        self.assertGreater(topup.json()["balance_micro_usd"], 1_900_000)


if __name__ == "__main__":
    unittest.main()
