"""Runtime configuration and pricing constants for VeriState."""

import os
from datetime import datetime, timezone
from typing import Optional

# Pricing in micro-USD (1 USD = 1,000,000 micro-USD)
PRICING_MICRO_USD = {
    "checkpoint_create": 2_000,   # $0.002
    "checkpoint_restore": 1_000,  # $0.001
    "verify_run": 5_000,          # $0.005
    "memory_write": 500,          # $0.0005
    "memory_read": 100,           # $0.0001
}

FREE_STARTER_CREDITS_MICRO_USD = 25_000  # $0.025 starter credit
MAX_FILES_PER_REQUEST = 100
MAX_TOTAL_PAYLOAD_BYTES = 2 * 1024 * 1024  # 2 MiB
MAX_MEMORY_VALUE_BYTES = 64 * 1024  # 64 KiB per key
MAX_CHECKPOINTS_PER_AGENT = 500
MAX_MEMORY_KEYS_PER_AGENT = 500
MAX_MCP_BATCH_SIZE = 10


def get_db_path() -> str:
    return os.environ.get("VERISTATE_DB_PATH", "veristate.db")


def get_verify_mode() -> str:
    return os.environ.get("VERISTATE_VERIFY_MODE", "auto").strip().lower()


def get_sandbox_image() -> str:
    return os.environ.get("VERISTATE_SANDBOX_IMAGE", "python:3.11-slim").strip()


def get_verify_timeout_seconds() -> int:
    return int(os.environ.get("VERISTATE_VERIFY_TIMEOUT_SECONDS", "5"))


def get_stripe_secret_key() -> str:
    return os.environ.get("STRIPE_SECRET_KEY", "").strip()


def get_stripe_webhook_secret() -> str:
    return os.environ.get("STRIPE_WEBHOOK_SECRET", "").strip()


def allow_test_billing() -> bool:
    """Whether unverified test/voucher top-ups are accepted.

    Test billing credits whatever amount the client claims, with no payment
    verification, so it is opt-in only: VERISTATE_ALLOW_TEST_BILLING must be
    explicitly truthy. It is always off when a Stripe secret key is configured,
    so a deployment that takes real payments can never accept unverified vouchers.
    """
    if get_stripe_secret_key():
        return False
    return os.environ.get("VERISTATE_ALLOW_TEST_BILLING", "").strip().lower() in ("1", "true", "yes", "on")


def get_rate_limit_rpm() -> int:
    return int(os.environ.get("VERISTATE_RATE_LIMIT_RPM", "120"))


def get_register_rate_limit_rpm() -> int:
    return int(os.environ.get("VERISTATE_REGISTER_RATE_LIMIT_RPM", "10"))


def get_verify_rate_limit_rpm() -> int:
    return int(os.environ.get("VERISTATE_VERIFY_RATE_LIMIT_RPM", "20"))


def get_public_url() -> str:
    return os.environ.get("VERISTATE_PUBLIC_URL", "").strip().rstrip("/")


def get_admin_token() -> str:
    return os.environ.get("VERISTATE_ADMIN_TOKEN", "").strip()


def get_free_trial_until() -> Optional[str]:
    val = os.environ.get("VERISTATE_FREE_TRIAL_UNTIL", "").strip()
    return val or None


def is_free_trial_active(now_ts: Optional[float] = None) -> bool:
    if os.environ.get("VERISTATE_FREE_MODE", "").strip().lower() in ("1", "true", "yes", "on"):
        return True
    until_raw = get_free_trial_until()
    if not until_raw:
        return False
    try:
        dt = datetime.fromisoformat(until_raw.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        current = now_ts if now_ts is not None else datetime.now(timezone.utc).timestamp()
        return current < dt.timestamp()
    except ValueError:
        return False
