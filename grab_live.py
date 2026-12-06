"""Tải khung gốc bằng tài khoản developer trong .env (không công khai ảnh)."""
import argparse
import sys
from pathlib import Path

import requests
from developer_client import developer_session

sys.stdout.reconfigure(encoding="utf-8", errors="replace")

parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument("--url", default="http://127.0.0.1:5001")
parser.add_argument("--portal-url", default=None)
args = parser.parse_args()
try:
    with developer_session(args.url, args.portal_url) as client:
        with client.get(args.url.rstrip("/") + "/api/frame.jpg", timeout=10) as r:
            if r.ok and r.headers.get("Content-Type", "").startswith("image/"):
                Path("diag_live.jpg").write_bytes(r.content)
                print("da luu diag_live.jpg", len(r.content), "bytes")
            else:
                print("Loi:", r.status_code, r.text[:200])
                sys.exit(1)
except (requests.RequestException, RuntimeError) as exc:
    print("Loi:", exc)
    sys.exit(1)
