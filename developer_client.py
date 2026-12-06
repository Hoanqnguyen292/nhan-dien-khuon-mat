"""Authenticated camera API client for local diagnostic scripts."""
import os
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

import requests
from dotenv import dotenv_values


def developer_session(camera_url, portal_url=None):
    config = dotenv_values(Path(__file__).resolve().parent / ".env", encoding="utf-8-sig")
    username = os.getenv("DEV_USERNAME") or config.get("DEV_USERNAME") or "developer"
    password = os.getenv("DEV_PASSWORD") or config.get("DEV_PASSWORD") or "developer"
    if portal_url is None:
        parts = urlsplit(camera_url)
        host = parts.hostname or "127.0.0.1"
        if ":" in host:
            host = f"[{host}]"
        port = os.getenv("PORT") or config.get("PORT") or "5000"
        portal_url = urlunsplit((parts.scheme, f"{host}:{port}", "", "", ""))
    client = requests.Session()
    try:
        response = client.post(portal_url.rstrip("/") + "/dang-nhap",
                               data={"username": username, "password": password},
                               timeout=10, allow_redirects=False)
        if response.status_code != 302 or not response.headers.get("Location", "").endswith("/debug"):
            raise RuntimeError("Đăng nhập developer thất bại; kiểm tra DEV_USERNAME/DEV_PASSWORD và PORT")
        return client
    except Exception:
        client.close()
        raise
