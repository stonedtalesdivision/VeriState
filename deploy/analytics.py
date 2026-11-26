#!/usr/bin/env python3
"""Print a 7-day traffic & agent usage summary from the local VeriState instance."""

import json
import sys
import urllib.request
from pathlib import Path


def main() -> None:
    days = int(sys.argv[1]) if len(sys.argv) > 1 else 7
    env_path = Path(__file__).resolve().parent.parent / ".env"
    token = ""
    if env_path.exists():
        for line in env_path.read_text(encoding="utf-8").splitlines():
            if line.startswith("VERISTATE_ADMIN_TOKEN="):
                token = line.split("=", 1)[1].strip()
                break
    if not token:
        raise SystemExit("VERISTATE_ADMIN_TOKEN not found in .env")

    req = urllib.request.Request(
        f"http://127.0.0.1:8010/v1/admin/analytics?days={days}",
        headers={"X-Admin-Token": token},
    )
    with urllib.request.urlopen(req, timeout=10) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    print(json.dumps(data, indent=2))


if __name__ == "__main__":
    main()
