"""Tải 1 khung từ /api/frame.jpg (khung gốc, public) để xem camera."""
import sys

import requests

sys.stdout.reconfigure(encoding="utf-8", errors="replace")

# /api/frame.jpg không cần auth developer (khác /video_feed)
with requests.get("http://127.0.0.1:5001/api/frame.jpg", timeout=10) as r:
    if r.ok and r.headers.get("Content-Type", "").startswith("image/"):
        open("diag_live.jpg", "wb").write(r.content)
        print("da luu diag_live.jpg", len(r.content), "bytes")
    else:
        print("Loi:", r.status_code, r.text[:200])
