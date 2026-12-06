"""Server nhận diện khuôn mặt + điểm danh theo buổi.

ĐĂNG NHẬP DUY NHẤT (một form user + password, cổng PORT):
  * admin     -> trang quản trị   : thêm/sửa lớp, lịch học theo buổi, học sinh,
                                    tài khoản giáo viên, giám sát hệ thống.
  * teacher   -> trang giáo viên  : đăng ký học sinh bằng UPLOAD ảnh, danh sách
                                    hôm nay (vắng/buổi), báo cáo ngày/tuần/tháng.
  * developer -> trang debug       : preview camera, cài đặt ESP32-CAM, cấu hình
                                    engine, nhật ký — CHỈ vai trò này xem được
                                    camera preview (cổng CAMERA_PORT).

ĐIỂM DANH THEO BUỔI:
  * Học sinh điểm danh bằng cách BẤM NÚT trên ESP32-CAM: cam chụp 1 ảnh (kèm
    flash) rồi POST tới /api/esp32/frame?capture=1 — server nhận diện, ghi điểm
    danh 1 lần cho buổi hiện tại (sáng/chiều theo lịch của lớp). Bấm bao nhiêu
    lần trong buổi cũng chỉ có 1 điểm danh buổi đó; buổi chiều tính lại.
  * Xem camera (preview) CHỈ là công cụ debug của developer — không tự điểm danh.

Hai cổng (cùng tiến trình, chung engine + DB):
  * PORT        (mặc định 5000) — đăng nhập + trang admin/giáo viên.
  * CAMERA_PORT (mặc định 5001) — trang debug + API của ESP32 (POST khung hình).

Chạy:  python server.py   ->  http://localhost:5000 (đăng nhập)
                              http://localhost:5001 (debug, cần tài khoản developer)
"""
import base64
import csv
import hmac
import io
import math
import os
import secrets
import shutil
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path

import cv2
import numpy as np
import requests
from dotenv import load_dotenv
from flask import (Flask, Response, current_app, flash, jsonify, redirect,
                   render_template, request, session, url_for)
from urllib.parse import urlsplit
from werkzeug.exceptions import HTTPException
from werkzeug.serving import make_server

import auth
import database as db
from discovery import DISC_PORT, DiscoveryService
from face_engine import DEFAULTS, FaceEngine, draw_text
from stream import PhoneCamera

# Pillow đọc được HEIC/HEIF/AVIF/TIFF và tôn trọng cờ xoay EXIF — những thứ
# OpenCV không xử lý. Ảnh chụp bằng iPhone thường là HEIC + cờ xoay, nên thiếu
# phần này thì giáo viên phải tự convert bằng ffmpeg mới đăng ký được.
try:
    from PIL import Image, ImageFile, ImageOps

    # Ảnh điện thoại hay bị cắt cụt vài byte cuối; vẫn giải mã được phần còn lại
    # thay vì báo "không đọc được ảnh".
    ImageFile.LOAD_TRUNCATED_IMAGES = True
except Exception:  # noqa: BLE001 - thiếu Pillow vẫn chạy được bằng OpenCV
    Image = None

# Plugin HeifImagePlugin: cần cho .heic/.heif (và .avif trên bản Pillow cũ).
try:
    from pillow_heif import register_heif_opener

    register_heif_opener()
    HEIF_OK = True
except Exception:  # noqa: BLE001
    HEIF_OK = False

BASE_DIR = Path(__file__).resolve().parent
ENV_PATH = BASE_DIR / ".env"
# utf-8-sig: nuốt BOM nếu .env được lưu bằng Notepad/PowerShell. Nếu không, khoá
# đầu tiên sẽ thành "﻿STREAM_URL" và mọi cấu hình dòng đầu bị bỏ qua.
load_dotenv(ENV_PATH, encoding="utf-8-sig")

db.init_db()

STARTED_AT = time.time()

# Hai ứng dụng Flask dùng chung tiến trình (chung engine, camera, cơ sở dữ liệu).
# Cookie phiên đăng nhập ký bằng cùng SECRET_KEY và cookie không phân biệt cổng,
# nên đăng nhập ở cổng portal thì cổng debug cũng "nhớ" vai trò.
cam_app = Flask("camera", root_path=str(BASE_DIR))    # CAMERA_PORT: debug developer
portal = Flask("portal", root_path=str(BASE_DIR))     # PORT: đăng nhập + admin/GV
for _a in (cam_app, portal):
    _a.json.ensure_ascii = False


# .env
def save_env(**updates):
    """Ghi biến cấu hình vào file .env (giữ nguyên các biến/dòng khác)."""
    # Đọc bằng utf-8-sig để bỏ BOM, ghi bằng utf-8 (không BOM) cho sạch.
    lines = (
        ENV_PATH.read_text(encoding="utf-8-sig").splitlines()
        if ENV_PATH.exists()
        else ["# Cau hinh server nhan dien khuon mat"]
    )

    def fmt(key, value):
        # bool -> 1/0, số nguyên -> 3 (không phải 3.0) cho .env dễ đọc
        if isinstance(value, bool):
            return 1 if value else 0
        if isinstance(value, float) and value.is_integer():
            return int(value)
        return value

    found = {k: False for k in updates}
    for i, line in enumerate(lines):
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            continue
        key = stripped.split("=", 1)[0].strip()
        if key in updates:
            lines[i] = f"{key} = {fmt(key, updates[key])}"
            found[key] = True
    for key, value in updates.items():
        if not found[key]:
            lines.append(f"{key} = {fmt(key, value)}")
    ENV_PATH.write_text("\n".join(lines) + "\n", encoding="utf-8")


# Khoá phiên đăng nhập: giữ lại giữa các lần khởi động lại server
_secret = (os.getenv("SECRET_KEY") or "").strip()
if not _secret:
    _secret = secrets.token_hex(32)
    save_env(SECRET_KEY=_secret)
    print("[config] Da sinh SECRET_KEY moi va ghi vao .env")
# Cùng một khoá cho cả hai cổng -> đăng nhập ở cổng nào thì cổng kia cũng đọc
# được cookie (cookie không phân biệt cổng).
# SESSION_COOKIE_SECURE=True chi khi chay HTTPS (reverse proxy terminat TLS).
_session_secure = str(os.getenv("SESSION_COOKIE_SECURE", "0")).strip().lower() in ("1", "true", "yes")
for _a in (cam_app, portal):
    _a.secret_key = _secret
    _a.config.update(
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE="Lax",
        SESSION_COOKIE_SECURE=_session_secure,
    )


#.env
def _env_number(name, default, cast=float):
    raw = (os.getenv(name) or "").strip()
    try:
        value = cast(raw) if raw else cast(default)
        return value if math.isfinite(value) else cast(default)
    except (TypeError, ValueError, OverflowError):
        return cast(default)


# Toàn bộ cấu hình nằm trong file .env (xem .env.example)
SETTINGS = {
    "stream_url": (os.getenv("STREAM_URL") or "").strip(),
    "host": (os.getenv("HOST") or "").strip() or "0.0.0.0",
    "port": _env_number("PORT", 5000, int),
    "camera_port": _env_number("CAMERA_PORT", 5001, int),
    "process_fps": _env_number("PROCESS_FPS", 12),
    "log_interval": _env_number("LOG_INTERVAL", 8.0),
    "match_threshold": _env_number("MATCH_THRESHOLD", DEFAULTS["match_threshold"]),
    "jpeg_quality": _env_number("JPEG_QUALITY", 85, int),
    "detect_score": _env_number("DETECT_SCORE", DEFAULTS["detect_score"]),
    "min_face_size": _env_number("MIN_FACE_SIZE", DEFAULTS["min_face_size"], int),
    "match_margin": _env_number("MATCH_MARGIN", DEFAULTS["match_margin"]),
    # Cân bằng sáng (CLAHE) trước khi trích đặc trưng -> ổn định khi ánh sáng đổi
    "light_norm": str(os.getenv("LIGHT_NORM", "1")).strip().lower()
    not in ("0", "false", "no", "off"),
    # Tự siết ngưỡng theo từng người (từ độ giống nhau giữa các mẫu của họ).
    # Đặt 0 khi học sinh hay bị "không nhận ra": mẫu chụp cùng buổi thường gần
    # trùng nhau -> ngưỡng riêng bị siết quá chặt, trong khi người lạ vốn đã
    # cách rất xa (>=0.8) nên không cần siết.
    "adaptive_threshold": str(os.getenv("ADAPTIVE_THRESHOLD", "1")).strip().lower()
    not in ("0", "false", "no", "off"),
    "recognize_min_face": _env_number("RECOGNIZE_MIN_FACE",
                                      DEFAULTS["recognize_min_face"], int),
    "recognize_blur_min": _env_number("RECOGNIZE_BLUR_MIN",
                                      DEFAULTS["recognize_blur_min"]),
    # Điểm tin cậy detector tối thiểu để chốt tên. Tách khỏi DETECT_SCORE:
    # DETECT_SCORE thấp để preview không bỏ sót mặt, còn ngưỡng này chặn ô rác
    # (score 0.1-0.3) khỏi việc ghi điểm danh.
    "recognize_min_score": _env_number("RECOGNIZE_MIN_SCORE",
                                       DEFAULTS["recognize_min_score"]),
    # Khoảng cách tối đa để một ảnh mẫu mới được coi là CÙNG NGƯỜI với mẫu đã
    # có. Chặn việc tải lẫn ảnh người khác vào hồ sơ (gallery bị trộn).
    "sample_max_dist": _env_number("SAMPLE_MAX_DIST",
                                   DEFAULTS["sample_max_dist"]),
    # Ghi điểm danh cần bằng chứng nhiều khung: khớp "chắc" (<= RECORD_DIRECT_DIST)
    # thì 1 khung là đủ; khớp sát ngưỡng thì phải lặp lại RECORD_CONFIRM khung
    # trong cùng phiên 15s. Chặn trường hợp 1 khung nhiễu (0.36-0.42) ghi oan.
    "record_direct_dist": _env_number("RECORD_DIRECT_DIST", 0.34),
    "record_confirm": _env_number("RECORD_CONFIRM", 2, int),
    "track_confirm": _env_number("TRACK_CONFIRM", DEFAULTS["track_confirm"], int),
    "track_max_age": _env_number("TRACK_MAX_AGE", DEFAULTS["track_max_age"], int),
    "track_smooth": _env_number("TRACK_SMOOTH", DEFAULTS["track_smooth"]),
    "track_backend": (os.getenv("TRACK_BACKEND")
                      or DEFAULTS["track_backend"]).strip().lower(),
    "track_enabled": str(os.getenv("TRACK_ENABLED", "1")).strip().lower()
    not in ("0", "false", "no", "off"),
    # Token xác thực ESP32 POST /api/esp32/frame (trống = tắt kiểm tra)
    "push_token": (os.getenv("PUSH_TOKEN") or "").strip(),
    # Cạnh dài tối đa của ảnh sau khi giải mã (px). Engine chỉ cắt mặt rồi
    # resize về 112x112, nên giữ ảnh 12MP gốc chỉ tốn RAM/CPU vô ích.
    # Đặt 0 để giữ nguyên độ phân giải.
    "max_image_side": _env_number("MAX_IMAGE_SIDE", 1600, int),
    # Giới hạn toàn bộ body request (MB). 8 ảnh điện thoại (PNG 12MP ~12 MB/ảnh
    # khi gửi multipart) cần khoảng 100 MB -> mặc định 128 MB.
    "max_upload_mb": _env_number("MAX_UPLOAD_MB", 128, int),
}

# Chặn body quá lớn trước khi Flask đọc (tránh ngốn RAM). Giới hạn cũ 20 MB làm
# ảnh HEIC/PNG độ phân giải gốc không thể đăng ký được — lỗi 413 "The data value
# transmitted exceeds the capacity limit". Chỉnh trong .env nếu cần rộng hơn.
for _a in (cam_app, portal):
    _a.config["MAX_CONTENT_LENGTH"] = max(1, int(SETTINGS["max_upload_mb"])) * 1024 * 1024
    # Ảnh lớn được Werkzeug ghi ra file tạm thay vì giữ hết trong RAM, nên hạ
    # ngưỡng spool xuống 256 KB cho chắc (mặc định đã là 500 KB).
    _a.config["MAX_FORM_MEMORY_SIZE"] = 256 * 1024

MAX_IMAGE_SIDE = max(0, int(SETTINGS["max_image_side"]))
# Hai cổng phải khác nhau thì mới chạy được cả hai ứng dụng trên một máy.
if SETTINGS["camera_port"] == SETTINGS["port"]:
    SETTINGS["camera_port"] = SETTINGS["port"] + 1
    print(f"[config] PORT trung CAMERA_PORT -> chuyen trang debug sang "
          f"co {SETTINGS['camera_port']}")

# Engine khởi tạo trước để biết đơn vị ngưỡng (cosin hay LBPH) trước khi chuẩn hoá
engine = FaceEngine(threshold=SETTINGS["match_threshold"])

# Ngưỡng LBPH của bản cũ (thang ~0..150) không dùng được cho khoảng cách cosin
# (thang ~0..2). Nếu .env còn giá trị kiểu cũ, quy đổi sang ngưỡng mặc định.
threshold_migrated = False
if engine.matcher.metric == "cosine" and SETTINGS["match_threshold"] > 1.5:
    print(
        f"[config] MATCH_THRESHOLD={SETTINGS['match_threshold']:g} la nguong LBPH "
        f"(ban cu) -> chuyen sang {DEFAULTS['match_threshold']:g} cho khoang cach cosin"
    )
    SETTINGS["match_threshold"] = DEFAULTS["match_threshold"]
    threshold_migrated = True

engine.configure(
    detect_score=SETTINGS["detect_score"],
    min_face_size=SETTINGS["min_face_size"],
    match_margin=SETTINGS["match_margin"],
    light_norm=SETTINGS["light_norm"],
    adaptive_threshold=SETTINGS["adaptive_threshold"],
    recognize_min_face=SETTINGS["recognize_min_face"],
    recognize_blur_min=SETTINGS["recognize_blur_min"],
    recognize_min_score=SETTINGS["recognize_min_score"],
    sample_max_dist=SETTINGS["sample_max_dist"],
    track_confirm=SETTINGS["track_confirm"],
    track_max_age=SETTINGS["track_max_age"],
    track_smooth=SETTINGS["track_smooth"],
    track_backend=SETTINGS["track_backend"],
    track_enabled=SETTINGS["track_enabled"],
)
if threshold_migrated:
    engine.threshold = SETTINGS["match_threshold"]


# tài khoản hệ thống seed
ADMIN_PASSWORD = (os.getenv("ADMIN_PASSWORD") or "admin").strip()
DEV_PASSWORD = (os.getenv("DEV_PASSWORD") or "developer").strip()
DEV_USERNAME = (os.getenv("DEV_USERNAME") or "developer").strip().lower()


def _sync_system_account(username: str, password: str, full_name: str, role: str):
    """Đảm bảo tài khoản admin/developer tồn tại; .env là nguồn chân lý mật khẩu."""
    user = db.get_user(username)
    if not user:
        db.ensure_user(username, auth.hash_password(password), full_name, role)
        print(f"[auth] Da tao tai khoan {role}: '{username}'")
    elif not auth.verify_password(password, user["password_hash"]):
        db.update_user_password(username, auth.hash_password(password))
        print(f"[auth] Da cap nhat mat khau {role} '{username}' theo .env")


_sync_system_account("admin", ADMIN_PASSWORD, "Quản trị viên", "admin")
if DEV_USERNAME not in ("admin",):
    _sync_system_account(DEV_USERNAME, DEV_PASSWORD, "Nhà phát triển", "developer")
if ADMIN_PASSWORD in ("admin", "dev", "developer") or DEV_PASSWORD in ("admin", "dev"):
    print("[auth] CANH BAO: van dung mat khau mac dinh cho admin/developer "
          "-> doi trong .env (ADMIN_PASSWORD, DEV_PASSWORD)")


@cam_app.errorhandler(Exception)
@portal.errorhandler(Exception)
def _handle_error(exc):
    """Lỗi không mong muốn ở /api/* trả JSON (thay vì trang HTML 500)."""
    if isinstance(exc, HTTPException):
        if request.path.startswith("/api/"):
            if exc.code == 413:
                # Werkzeug trả câu tiếng Anh khó hiểu ("The data value transmitted
                # exceeds the capacity limit") -> dịch sang hướng dẫn cụ thể.
                return jsonify({
                    "ok": False,
                    "code": "payload_too_large",
                    "error": (
                        f"Tổng dung lượng ảnh gửi lên vượt "
                        f"{SETTINGS['max_upload_mb']} MB. Hãy chọn ít ảnh hơn, "
                        "hoặc dùng ảnh JPG/nhỏ hơn (ảnh HEIC/PNG độ phân giải "
                        "gốc rất nặng)."
                    ),
                }), 413
            return jsonify({"ok": False, "error": exc.description or str(exc)}), exc.code
        return exc
    current_app.logger.exception("Lỗi tại %s %s", request.method, request.path)
    if request.path.startswith("/api/"):
        return jsonify({"ok": False, "error": "Lỗi máy chủ nội bộ"}), 500
    return "Lỗi server", 500


# đường dẫn qua lại giữa 2 cổng
@cam_app.context_processor
@portal.context_processor
def _inject_links():
    """Mọi trang đều biết địa chỉ cổng portal và cổng debug để gắn liên kết.

    Giữ nguyên tên máy/địa chỉ IP mà người dùng đang truy cập, chỉ đổi cổng — nhờ
    vậy từ 192.168.1.9 bấm sang tab khác vẫn chạy trong mạng nội bộ.
    """
    host = (request.host or "localhost").split(":")[0] or "localhost"
    prefix = f"{request.scheme}://{host}"
    return {
        "portal_url": f"{prefix}:{SETTINGS['port']}",
        "camera_url": f"{prefix}:{SETTINGS['camera_port']}",
        "portal_path": _home_path(),
        "role_label": auth.ROLE_LABELS.get(auth.current_role(), ""),
    }


def _home_path() -> str:
    """Đường dẫn portal hợp lệ với vai trò hiện tại (dùng cho link 'Quản lý')."""
    role = auth.current_role()
    if role in ("admin", "teacher"):
        return "/quan-ly"
    return "/"


# frame hub
_CAPTURE_PENDING = object()
hub_lock = threading.Lock()
hub = {"frame": None, "ts": 0.0, "source": "none", "results": None}
out_lock = threading.Lock()
output = {"jpeg": None, "ts": 0.0, "results": [], "source": "none", "age": 0.0}

# Dịch vụ UDP tự tìm nhau (tạo trong main(); ở mức module để nơi khác dùng được).
DISCOVERY: "DiscoveryService | None" = None

# Thống kê ESP32: Heartbeat giữ kết nối khi nghỉ (không truyền ảnh) + Quét 15s khi nhấn nút
esp32_state = {
    "last_ts": 0.0,
    "last_heartbeat": 0.0,
    "last_scan_ts": 0.0,
    "count": 0,
    "last_count": 0,
    "is_scanning": False,
    "online": False,
    "ip": None,
    "heap": None,
    "rssi": None,
    "last_session_id": "",
    # IP camera biết được qua UDP discovery (hoạt động cả khi ESP32 CHƯA gửi
    # được HTTP nào vì url server trong NVS đang sai).
    "ip_udp": None,
    "cam_mode": "",           # push / button / pull (do firmware báo)
    "stream_url_auto": "",    # luồng PULL server tự điền khi phát hiện camera
}

# Ngưỡng thời gian cho 2 chế độ của ESP32-CAM (đơn vị giây):
#  - Chế độ CHỜ: heartbeat nhẹ mỗi 3s, KHÔNG truyền ảnh -> online nếu ping < 10s.
#  - Chế độ QUÉT 15s: truyền ảnh liên tục -> is_scanning nếu khung capture < 16s.
ESP32_ONLINE_S = 10.0
ESP32_SCAN_WINDOW_S = 16.0
ESP32_PUSH_ALIVE_S = 5.0


def esp32_refresh_state() -> dict:
    """Suy ra cờ online / is_scanning từ timestamp và cập nhật esp32_state.

    Cờ KHÔNG được ai set lại False thủ công (device ngừng gửi thì chẳng ai
    báo) nên phải tính lại từ thời gian ở MỌI nơi đọc — tránh tồn đọng
    "is_scanning=True" hay "online=True" sau khi ESP32 tắt/mất mạng.
    """
    now = time.time()
    hb = float(esp32_state.get("last_heartbeat") or 0.0)
    fr = float(esp32_state.get("last_ts") or 0.0)
    sc = float(esp32_state.get("last_scan_ts") or 0.0)

    # last_ts chỉ phản ánh khung HÌNH (POST /frame); heartbeat KHÔNG được ghi
    # vào đây để cờ push_alive vẫn phân biệt được "đang push ảnh" với "chỉ ping".
    online = bool((hb and now - hb < ESP32_ONLINE_S) or (fr and now - fr < ESP32_ONLINE_S))
    scanning = bool(sc and now - sc < ESP32_SCAN_WINDOW_S)
    esp32_state["online"] = online
    esp32_state["is_scanning"] = scanning

    return {
        "online": online,
        "is_scanning": scanning,
        "push_alive": bool(fr and now - fr < ESP32_PUSH_ALIVE_S),
        "push_count": esp32_state.get("count", 0),
        "push_last_faces": esp32_state.get("last_count", 0),
        "heartbeat_age": round(now - hb, 2) if hb else None,
        "frame_age": round(now - fr, 2) if fr else None,
        "scan_age": round(now - sc, 2) if sc else None,
        "session_id": esp32_state.get("last_session_id") or "",
        "heap": esp32_state.get("heap"),
        "rssi": esp32_state.get("rssi"),
        "ip": esp32_state.get("ip"),
    }


def set_frame(frame, source: str, results=None):
    with hub_lock:
        hub.update(frame=frame, ts=time.time(), source=source, results=results)


def get_hub():
    with hub_lock:
        return hub["frame"], hub["ts"], hub["source"], hub["results"]


def placeholder_frame(title="Đang chờ tín hiệu camera...", subtitle=""):
    img = np.zeros((480, 640, 3), dtype=np.uint8)
    img[:] = (35, 35, 40)
    w, _ = cv2.getTextSize(title, cv2.FONT_HERSHEY_SIMPLEX, 0.7, 2)[0]
    draw_text(img, title, (max(20, (640 - w) // 2), 210), (220, 220, 220), bg=None)
    if subtitle:
        w2, _ = cv2.getTextSize(subtitle, cv2.FONT_HERSHEY_SIMPLEX, 0.55, 1)[0]
        draw_text(img, subtitle, (max(20, (640 - w2) // 2), 250), (160, 200, 160), bg=None)
    ok, buf = cv2.imencode(".jpg", img)
    return buf.tobytes() if ok else b""


PLACEHOLDER = placeholder_frame("Chưa có kết nối ESP32-CAM", "Đang chờ thiết bị kết nối...")
PLACEHOLDER_STANDBY = placeholder_frame("ESP32-CAM: Đang hoạt động (Online)", "Chế độ chờ: Không truyền ảnh · Nhấn nút để quét 15s")


def reset_identity_state():
    """Xoá track khi đổi người trong khung hoặc đổi danh sách đăng ký.

    Nếu không, tên đã chốt của track cũ có thể tồn đọng vài khung sau khi ảnh
    đã đổi hoàn toàn -> hiển thị nhầm tên của người vừa rời khung.
    """
    engine.reset_tracker()


def _gallery_ids() -> int:
    """Số người có mẫu trong gallery (0 = server chưa đăng ký khuôn mặt ai).

    ESP32 dùng để phân biệt "không khớp vì lạ" với "không thể khớp vì chưa
    có mẫu" (xem _sample_hint phía dưới và LED 3 nháy + Serial).
    """
    m = engine.matcher
    return len(m.gallery) + len(m.gallery_gray)


scan_sessions_lock = threading.Lock()
scan_sessions = {}
# Phiên đang chờ xác nhận: session_id -> {"counts": {sid: n}, "created_at": t}
# Chỉ dùng cho khớp "sát ngưỡng" (RECORD_DIRECT_DIST < dist <= MATCH_THRESHOLD).
scan_pending = {}

# Rate limiter cho đăng nhập (in-memory, per IP)
LOGIN_RATE_LIMIT = 5      # tối đa 5 lần
LOGIN_RATE_WINDOW = 60.0  # trong 60 giây
_login_attempts = {}      # ip -> [timestamps]
_login_lock = threading.Lock()


def _check_login_rate_limit(ip: str) -> bool:
    """Trả về True nếu cho phép thử đăng nhập, False nếu đã vượt giới hạn."""
    now = time.time()
    with _login_lock:
        attempts = _login_attempts.get(ip, [])
        # Loại bỏ các attempt cũ hơn window
        attempts = [t for t in attempts if now - t < LOGIN_RATE_WINDOW]
        if len(attempts) >= LOGIN_RATE_LIMIT:
            _login_attempts[ip] = attempts
            return False
        attempts.append(now)
        _login_attempts[ip] = attempts
        return True


def _cleanup_login_attempts():
    """Dọn dẹp các IP không còn hoạt động (chạy định kỳ nếu cần)."""
    now = time.time()
    with _login_lock:
        to_del = [ip for ip, attempts in _login_attempts.items()
                  if not attempts or now - attempts[-1] > LOGIN_RATE_WINDOW * 2]
        for ip in to_del:
            del _login_attempts[ip]


def _cleanup_scan_sessions():
    now = time.time()
    with scan_sessions_lock:
        to_del = [sid for sid, data in scan_sessions.items() if now - data.get("created_at", 0) > 60.0]
        for sid in to_del:
            del scan_sessions[sid]
        stale = [sid for sid, data in scan_pending.items()
                 if now - data.get("created_at", 0) > 60.0]
        for sid in stale:
            del scan_pending[sid]


def record_results(results, session_id=None):
    """Ghi điểm danh cho các kết quả khớp trong phiên quét 15s.

    Quy tắc nghiệp vụ:
      - Khi kết nối bình thường: Server và ESP32-CAM chỉ giữ liên lạc (heartbeat) để biết nhau đang hoạt động,
        hoàn toàn KHÔNG truyền hình ảnh.
      - Khi nhấn nút trên ESP32-CAM: Thiết bị truyền ảnh liên tục trong 15s đến server.
      - Trong 1 lần của 15s đó (cùng session_id): Server chỉ ghi nhận điểm danh 1 LẦN DUY NHẤT
        cho học sinh đầu tiên khớp nhận diện, không ghi lặp lại nhiều lần dù nhận nhiều khung ảnh.
    """
    _cleanup_scan_sessions()

    # Nếu có session_id, dùng lock để đảm bảo atomic check-then-act cho phiên này
    if session_id:
        with scan_sessions_lock:
            return _record_results_locked(results, session_id)

    # Không có session_id (fallback firmware cũ): xử lý không lock
    return _record_results_locked(results, None)


def _record_results_locked(results, session_id):
    """Phần xử lý thực sự, được gọi với lock đã nắm (nếu có session_id).

    Một khung KHÔNG đủ để ghi điểm danh nếu khoảng cách chỉ sát ngưỡng:
      - dist <= RECORD_DIRECT_DIST (mặc định 0.34) -> đủ chắc, ghi ngay.
      - ngược lại -> cộng vào bộ đếm của phiên; đủ RECORD_CONFIRM khung khớp
        cùng một học sinh mới ghi. Nhờ vậy khung nhiễu lẻ tẻ (0.36-0.42) không
        thể ghi oan một suất điểm danh.
    """
    summary = {
        "matched": 0,
        "already": False,
        "full_name": "",
        "class_name": "",
        "session": 0,
        "session_name": "",
        "ids": _gallery_ids(),
        "session_id": session_id or "",
        "session_recorded": False,
    }

    # Kiểm tra cache (chỉ khi có session_id)
    if session_id:
        cached = scan_sessions.get(session_id)
        if cached and cached.get("matched", 0) > 0:
            res = dict(cached)
            res["already"] = True
            res["session_recorded"] = True
            return res

    # Gom các kết quả khớp (mỗi học sinh 1 lần trong khung), giữ thứ tự.
    matches, seen = [], set()
    for r in results:
        if not r.get("match"):
            continue
        sid = r.get("student_id")
        name = (r.get("full_name") or "").strip()
        if not sid or not name or sid in seen:
            continue
        seen.add(sid)
        matches.append((sid, name, r))
    if not matches:
        return summary

    direct = None
    if not session_id:
        # Firmware cũ không gửi session_id -> giữ hành vi cũ: khung đầu ghi luôn.
        direct = matches[0]
    else:
        # Chỉ áp dụng ngưỡng "chắc" cho SFace (thang cosin 0..2). LBPH dùng
        # thang 0..150 nên 0.34 vô nghĩa -> tắt shortcut, luôn cần xác nhận.
        strict = (float(SETTINGS["record_direct_dist"])
                  if engine.matcher.metric == "cosine" else 0.0)
        need = max(1, int(SETTINGS["record_confirm"]))
        pending = scan_pending.setdefault(
            session_id, {"counts": {}, "created_at": time.time()})

        # 1) Khớp đủ chắc -> ghi ngay, không cần chờ thêm khung.
        for sid, name, r in matches:
            dist = r.get("confidence")
            if dist is None or (strict > 0 and float(dist) <= strict):
                direct = (sid, name, r)
                break

        # 2) Khớp sát ngưỡng -> đếm qua nhiều khung trong cùng phiên.
        if direct is None:
            for sid, name, r in matches:
                pending["counts"][sid] = int(pending["counts"].get(sid, 0)) + 1
                if pending["counts"][sid] >= need:
                    direct = (sid, name, r)
                    break

        # 3) Chưa đủ bằng chứng: trả matched=0 kèm thông tin đang chờ để log.
        if direct is None:
            best_sid = max(pending["counts"], key=lambda s: pending["counts"][s])
            best_name = next((n for s, n, _r in matches if s == best_sid), "")
            summary["confirming"] = {
                "student_id": best_sid,
                "full_name": best_name,
                "hits": int(pending["counts"][best_sid]),
                "need": need,
            }
            return summary

    sid, name, r = direct
    try:
        info = db.add_log(sid, name, r.get("class_name"), r.get("confidence"))
    except Exception as exc:  # noqa: BLE001
        print(f"[log] khong ghi diem danh cho id={sid}: {exc}")
        return summary
    summary.update(
        matched=1,
        already=not info.get("first", False),
        recorded_student_id=sid,
        full_name=name,
        class_name=r.get("class_name") or "",
        session=int(info.get("session") or 0),
        session_name=db.SESSION_NAMES.get(int(info.get("session") or 0), ""),
        session_recorded=True,
    )
    if session_id:
        scan_sessions[session_id] = {**summary, "created_at": time.time()}
        scan_pending.pop(session_id, None)
    return summary


def process_loop():
    """Vòng xử lý nhận diện cho PREVIEW (debug). KHÔNG điểm danh ở đây —
    điểm danh chỉ xảy ra khi capture (bấm nút ESP32) để xem camera không tự chấm."""
    last_ts = 0.0
    while True:
        try:
            t0 = time.time()
            frame, ts, source, results = get_hub()
            if frame is None or ts == last_ts or results is _CAPTURE_PENDING or t0 - ts > 5.0:
                time.sleep(0.05)
                continue
            annotated = frame.copy()
            if results is None:
                results, annotated = engine.process(annotated, draw=True, track=True)
            else:
                # POST điểm danh đã nhận diện chính khung này; preview chỉ cần vẽ.
                engine.draw_results(annotated, results)
            ok, buf = cv2.imencode(
                ".jpg", annotated, [cv2.IMWRITE_JPEG_QUALITY, SETTINGS["jpeg_quality"]]
            )
            last_ts = ts
            if ok:
                with out_lock:
                    output.update(
                        jpeg=buf.tobytes(),
                        ts=time.time(),
                        results=results,
                        source=source,
                        age=round(time.time() - ts, 2),
                    )
            # Ngủ bù đúng nhịp PROCESS_FPS (trừ thời gian đã xử lý) để không cộng
            # dồn trễ: trước đây ngủ cố định 1/FPS sau khi đã tốn 100-150ms
            # inference -> nhịp thực chỉ ~6fps mà hub thì tươi -> age tăng dần.
            elapsed = time.time() - t0
            wait = 1.0 / max(1.0, SETTINGS["process_fps"]) - elapsed
            if wait > 0:
                time.sleep(wait)
        except Exception as exc:  # noqa: BLE001
            # Không bao giờ để thread chết: nếu chết, nhận diện sẽ đứng im lặng
            # (camera vẫn "kết nối" nhưng frame_source=none).
            print(f"[process] {exc}")
            time.sleep(0.5)


def on_phone_frame(frame):
    """Nhận khung từ luồng PULL (điện thoại hoặc ESP32 :81/stream).

    Ưu tiên nguồn ESP32 PUSH: nếu ESP32 vừa POST < 5s thì bỏ khung PULL để
    không giẫm lên ảnh và kết quả nhận diện của khung vừa tải lên.
    Nguồn PULL trỏ tới ESP32 (:81/stream) thì vẫn ghi nhãn 'esp32' cho đúng.
    """
    url = (SETTINGS.get("stream_url") or "").lower()
    # Heuristic đơn giản mà đủ đúng: STREAM_URL có ':81/stream' hầu như luôn là
    # ESP32-CAM (điện thoại dùng :8080/video hoặc :4747/video).
    is_esp32_pull = ":81/stream" in url or ":81/capture" in url
    source = "esp32" if is_esp32_pull else "phone"
    with hub_lock:
        now = time.time()
        if now - esp32_state["last_ts"] < ESP32_PUSH_ALIVE_S:
            return
        hub.update(frame=frame, ts=now, source=source, results=None)


camera = PhoneCamera(on_frame=on_phone_frame)


# helpers
# Định dạng mà cv2.imdecode không đọc được, hoặc đọc sai (bỏ qua cờ xoay EXIF).
_MP4_BRANDS = (
    b"heic", b"heix", b"heim", b"heis", b"heif", b"hevm",
    b"hevc", b"hevx", b"mif1", b"msf1", b"avif", b"avis",
)


def _payload_bytes(payload):
    """bytes / base64 / data-URL -> bytes thô của file ảnh (b"" nếu không có)."""
    if payload is None:
        return b""
    if isinstance(payload, (bytes, bytearray, memoryview)):
        return bytes(payload)
    if not isinstance(payload, str):
        return b""
    s = payload.strip()
    if not s:
        return b""
    if s[:5].lower() == "data:" and "," in s:
        s = s.split(",", 1)[1].strip()
    # base64 thiếu padding (một số client cắt '=' cuối) vẫn giải mã được.
    try:
        return base64.b64decode(s + "=" * (-len(s) % 4))
    except Exception:  # noqa: BLE001
        pass
    try:  # base64url: JS có thể xuất '-' và '_' thay cho '+' '/'
        return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))
    except Exception:  # noqa: BLE001
        return b""


def _jpeg_rotated(data):
    """True nếu JPEG có cờ xoay EXIF (iPhone hay lưu ảnh nằm ngang + tag 6/8)."""
    if Image is None or data[:2] != b"\xff\xd8":
        return False
    # APP1 (EXIF) có thể nằm sau APP0 (JFIF) -> quét vài segment đầu của file.
    i, has_exif = 2, False
    while i + 4 <= len(data) and i < 4096:
        if data[i] != 0xFF:
            break
        marker = data[i + 1]
        if marker == 0xDA:                     # SOS: hết phần header
            break
        seg = int.from_bytes(data[i + 2:i + 4], "big")
        if marker == 0xE1 and data[i + 4:i + 8] == b"Exif":
            has_exif = True
            break
        i += 2 + seg
    if not has_exif:
        return False
    try:
        with Image.open(io.BytesIO(data)) as im:
            return int(im.getexif().get(0x0112, 1) or 1) != 1
    except Exception:  # noqa: BLE001
        return False


def _needs_pillow(data):
    """True nếu OpenCV sẽ không đọc được hoặc đọc ra ảnh bị xoay."""
    if len(data) < 12:
        return True
    if data[4:8] == b"ftyp" and data[8:12] in _MP4_BRANDS:
        return True                       # HEIC/HEIF/AVIF
    if data[:2] == b"\xff\xd8":
        return _jpeg_rotated(data)        # JPEG có EXIF orientation
    return False


def _decode_pillow(data, max_side=0):
    """Giải mã bằng Pillow: HEIC/HEIF, AVIF, TIFF, ảnh xoay EXIF, ảnh có alpha."""
    if Image is None:
        return None
    with Image.open(io.BytesIO(data)) as im:
        if max_side:
            # JPEG: bảo decoder trả ảnh nhỏ sẵn (1/2, 1/4, 1/8) thay vì giải mã
            # full 12MP rồi mới resize -> nhanh và ít RAM hơn nhiều.
            try:
                im.draft("RGB", (max_side, max_side))
            except Exception:  # noqa: BLE001 - draft chỉ hỗ trợ JPEG
                pass
        im = ImageOps.exif_transpose(im)          # xoay đúng chiều
        if im.mode in ("RGBA", "LA", "P"):
            # Nền trắng cho ảnh trong suốt: bỏ alpha thẳng sẽ ra viền đen.
            rgba = im.convert("RGBA")
            bg = Image.new("RGB", rgba.size, (255, 255, 255))
            bg.paste(rgba, mask=rgba.getchannel("A"))
            im = bg
        else:
            im = im.convert("RGB")
        return cv2.cvtColor(np.asarray(im), cv2.COLOR_RGB2BGR)


def _shrink(img, max_side=0):
    """Thu nhỏ ảnh về cạnh dài tối đa (px). max_side=0 -> giữ nguyên."""
    if not max_side or img is None or getattr(img, "size", 0) == 0:
        return img
    h, w = img.shape[:2]
    side = max(h, w)
    if side <= max_side:
        return img
    k = max_side / float(side)
    return cv2.resize(
        img,
        (max(1, int(round(w * k))), max(1, int(round(h * k)))),
        interpolation=cv2.INTER_AREA,
    )


def decode_image(payload):
    """Nhận bytes / base64 / data-URL -> ảnh BGR (None nếu lỗi).

    Ảnh nào cũng đăng ký được:
      * JPEG/PNG/WEBP/BMP: OpenCV (đường nhanh, dùng cho khung ESP32 12 fps).
      * HEIC/HEIF (iPhone), AVIF, TIFF, ảnh có alpha, ảnh xoay EXIF: Pillow
        (+ plugin pillow-heif) — những thứ cv2.imdecode trả None.
      * Ảnh được thu nhỏ ngay về MAX_IMAGE_SIDE: engine chỉ cắt mặt rồi resize
        về 112x112 nên độ phân giải gốc không giúp nhận diện tốt hơn.
    """
    data = _payload_bytes(payload)
    if not data:
        return None
    img = None
    if not _needs_pillow(data):
        try:
            img = cv2.imdecode(np.frombuffer(data, np.uint8), cv2.IMREAD_COLOR)
        except Exception:  # noqa: BLE001
            img = None
        if getattr(img, "size", 0) == 0:
            img = None
    if img is None:
        try:
            img = _decode_pillow(data, MAX_IMAGE_SIDE)
        except Exception:  # noqa: BLE001
            img = None
        if img is None or getattr(img, "size", 0) == 0:
            return None
    return _shrink(img, MAX_IMAGE_SIDE)


FILE_FIELDS = ("images", "image", "file", "frame", "upload", "capture")
SAMPLE_UPLOAD_LIMIT = 8
RECOMMENDED_SAMPLE_COUNT = 4


def collect_images(limit: int = SAMPLE_UPLOAD_LIMIT, *, reject_excess=False):
    """Lấy danh sách ảnh từ multipart (files) hoặc JSON (images/base64).

    Chấp nhận mọi kiểu gửi phổ biến:
      - multipart/form-data kèm file -> files[images|image|file|frame|upload|capture]
        (ESP32-CAM gửi field "file", web gửi "images")
        Ưu tiên cách này: Werkzeug ghi file lớn ra đĩa tạm, không base64 (+33%)
        và không giữ cả body trong RAM.
      - application/json            -> {"images": [b64, ...]}
      - form-urlencoded             -> request.form

    Trả (images, payload) kèm số ảnh gửi và số ảnh không giải mã được.
    Khi đăng ký, từ chối cả lượt vượt giới hạn trước khi giải mã.
    """
    multipart = bool(request.files)
    if multipart:
        items = [f for key in FILE_FIELDS for f in request.files.getlist(key) if f]
        payload = request.form.to_dict()
    else:
        payload = request.get_json(silent=True) if request.is_json else request.form.to_dict()
        if not isinstance(payload, dict):
            payload = {}
        items = []
        for key in ("images", "image", "file", "frame"):
            v = payload.get(key)
            if v:
                items = v
                break
        if request.form:
            for key in FILE_FIELDS:
                lst = request.form.getlist(key)
                if lst:
                    items = lst
                    break
        if isinstance(items, str):
            items = [items]
        elif not isinstance(items, (list, tuple)):
            items = []

    payload = dict(payload)
    payload["_sent"] = len(items)
    payload["_undecodable"] = 0
    images = []
    if reject_excess and len(items) > limit:
        return images, payload

    # Với multipart, đọc từng file (Werkzeug có thể đã ghi ra đĩa tạm).
    # Luồng nhận diện ảnh đơn vẫn lấy file đầu tiên đọc được.
    selected = items if multipart else items[:limit]
    for item in selected:
        if len(images) >= limit:
            break
        if multipart:
            try:
                item = item.read()
            except Exception:  # noqa: BLE001
                item = None
        img = decode_image(item)
        if img is None:
            payload["_undecodable"] += 1
        else:
            images.append(img)
    return images, payload


def _no_image_reason(data):
    """Vì sao không có ảnh nào dùng được — nói rõ định dạng/hướng khắc phục."""
    sent = int(data.get("_sent") or 0) if isinstance(data, dict) else 0
    if sent > SAMPLE_UPLOAD_LIMIT:
        return (f"Mỗi lần tối đa {SAMPLE_UPLOAD_LIMIT} ảnh (đã gửi {sent} ảnh). "
                "Hãy chia ảnh thành nhiều lượt và dùng Thêm mẫu để bổ sung.")
    if sent <= 0:
        return "Chưa có ảnh khuôn mặt — hãy chọn ảnh tải lên"
    msg = (
        f"Không đọc được {sent} ảnh đã gửi. Hỗ trợ: JPG, PNG, WEBP, BMP, TIFF, "
        "AVIF và HEIC/HEIF (ảnh iPhone). Ảnh có thể bị hỏng — hãy thử mở bằng "
        "trình xem ảnh, chụp lại màn hình hoặc lưu thành JPG."
    )
    if not HEIF_OK:
        msg += " Riêng HEIC/HEIF cần cài thêm: pip install pillow-heif"
    return msg


def extract_jpegs(raw: bytes):
    """Quét body MJPEG thô -> list bytes JPEG (tìm FFD8..FFD9).

    Dùng khi ESP32 POST cả cụm MJPEG (multipart/x-mixed-replace) thay vì 1 ảnh.
    Không phụ thuộc boundary nên chạy với mọi firmware.
    """
    if not raw:
        return []
    out, i = [], 0
    while True:
        s = raw.find(b"\xff\xd8", i)
        if s < 0:
            break
        e = raw.find(b"\xff\xd9", s + 2)
        if e < 0:
            break
        out.append(raw[s:e + 2])
        i = e + 2
        if len(out) >= 30:  # chặn body quá lớn (tránh ngốn RAM)
            break
    return out


def normalize_date(value):
    v = (value or "").strip()
    for fmt in ("%Y-%m-%d", "%d/%m/%Y", "%d-%m-%Y", "%d.%m.%Y"):
        try:
            return datetime.strptime(v, fmt).strftime("%Y-%m-%d")
        except ValueError:
            continue
    return None


def err(message, code=400):
    return jsonify({"ok": False, "error": message}), code


def _valid_date(value, fallback=None):
    d = normalize_date(value or "")
    return d or (fallback or db.today_str())


# CỔNG DEBUG
# Chỉ TÀI KHOẢN DEVELOPER mới xem/điều khiển được trang camera (preview là công
# cụ debug, không phải luồng điểm danh). Ngoại lệ: /api/ping (sức khoẻ),
# /api/esp32/heartbeat (kiểm tra hoạt động), /api/esp32/frame (ESP32 gửi ảnh 15s).
_OPEN_CAM_PATHS = ("/api/ping", "/healthz", "/api/esp32/frame", "/api/esp32/heartbeat")


@cam_app.before_request
def _cam_gate():
    if request.path in _OPEN_CAM_PATHS:
        return None
    if auth.is_developer():
        return None
    if request.path.startswith("/api/") or request.path.startswith("/video_feed"):
        return auth.deny_json(
            "Chức năng debug camera chỉ dành cho tài khoản Phát triển (developer)", 401
        )
    host = (request.host or "localhost").split(":")[0] or "localhost"
    return redirect(f"{request.scheme}://{host}:{SETTINGS['port']}/")


@cam_app.get("/")
def index():
    """Trang debug của developer: preview + cấu hình engine + cài ESP32."""
    return render_template("index.html")


@cam_app.get("/video_feed")
def video_feed():
    def gen():
        last = None
        while True:
            with out_lock:
                jpeg = output["jpeg"]
                fresh = time.time() - output["ts"] < 3.0 if output["ts"] else False
            # Trong lúc quét 15s thì hub có frame mới liên tục -> fresh=true.
            # Chỉ cần phân biệt 2 trạng thái KHÔNG có frame: online (chờ,
            # không truyền ảnh) vs offline (chưa kết nối).
            esp_alive = esp32_refresh_state()["online"]
            if not fresh or jpeg is None:
                jpeg = PLACEHOLDER_STANDBY if esp_alive else PLACEHOLDER
            if jpeg is not last:
                yield (
                    b"--frame\r\n"
                    b"Content-Type: image/jpeg\r\n\r\n" + jpeg + b"\r\n"
                )
                last = jpeg
            time.sleep(0.05)  # 20fps đủ cho mắt người

    resp = Response(
        gen(), mimetype="multipart/x-mixed-replace; boundary=frame"
    )
    # Chặn proxy/buffer trung gian dồn khung gây lag cảm nhận.
    resp.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    resp.headers["Pragma"] = "no-cache"
    resp.headers["X-Accel-Buffering"] = "no"
    return resp


@cam_app.route("/api/esp32/heartbeat", methods=["GET", "POST"])
def api_esp32_heartbeat():
    """Heartbeat định kỳ từ ESP32-CAM:
    - Ở chế độ chờ: ESP32-CAM và Server chỉ kết nối kiểm tra hoạt động của nhau.
    - Hoàn toàn KHÔNG truyền hình ảnh trong lúc này.
    - Có thể kèm ?heap=...&rssi=... để server hiển thị tình trạng board.
    """
    now = time.time()
    esp32_state["last_heartbeat"] = now
    # KHÔNG ghi last_ts ở đây: last_ts là "khung HÌNH vừa nhận" (POST /frame).
    # Nếu heartbeat cũng ghi thì cờ push_alive sẽ luôn đúng và UI mất phân biệt
    # "đang truyền ảnh" với "chỉ đang giữ kết nối".
    if request.remote_addr:
        esp32_state["ip"] = request.remote_addr

    data = request.get_json(silent=True) or request.args.to_dict()
    if data:
        for key in ("heap", "rssi"):
            if key in data:
                try:
                    esp32_state[key] = int(str(data[key]).strip())
                except (TypeError, ValueError):
                    esp32_state[key] = None
        # ESP32 gửi ?phase=idle ngay khi kết thúc đợt 15s -> đóng phiên quét
        # ngay lập tức thay vì đợi hết cửa sổ 16s sau khung ảnh cuối.
        if str(data.get("phase", "")).strip().lower() == "idle":
            esp32_state["last_scan_ts"] = 0.0

    st = esp32_refresh_state()

    return jsonify({
        "ok": True,
        "server": "active",
        "status": "scanning" if st["is_scanning"] else "ready",
        "server_time": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "registered_faces": _gallery_ids(),
        "is_scanning": st["is_scanning"],
        "scan_age": st["scan_age"],
        # Server tự báo cho ESP32 biết nó có đang trong đợt 15s không
        # (phòng trường hợp ESP32 bỏ lỡ JSON của khung POST cuối).
        "last_session_id": st["session_id"],
    })


@cam_app.get("/api/ping")
def ping():
    return jsonify({"ok": True, "pong": True})


@cam_app.get("/healthz")
def healthz():
    """Health check cho container/orchestration: check DB va engine."""
    try:
        # Check DB
        with db._lock, db._conn() as conn:
            conn.execute("SELECT 1").fetchone()
        # Check engine
        engine_status = "ok" if engine.trained else "not_trained"
        return jsonify({
            "ok": True,
            "db": "ok",
            "engine": engine_status,
            "timestamp": datetime.now().isoformat()
        })
    except Exception as e:
        current_app.logger.exception("Health check failed")
        return jsonify({"ok": False, "error": str(e)}), 503


@cam_app.get("/api/frame.jpg")
def api_raw_frame():
    """Khung hình NGUYÊN GỐC từ camera (chưa khoanh vùng) — để debug."""
    frame, ts, _, _ = get_hub()
    if frame is None or time.time() - ts > 5.0:
        return err("Chưa có khung hình từ camera", 503)
    ok, buf = cv2.imencode(".jpg", frame, [cv2.IMWRITE_JPEG_QUALITY, SETTINGS["jpeg_quality"]])
    if not ok:
        return err("Không mã hoá được khung hình", 500)
    resp = Response(buf.tobytes(), mimetype="image/jpeg")
    resp.headers["Cache-Control"] = "no-store"
    return resp


# cấu hình (.env)
CONFIG_KEYS = (
    "stream_url",
    "process_fps",
    "log_interval",
    "match_threshold",
    "jpeg_quality",
    "detect_score",
    "min_face_size",
    "match_margin",
    "recognize_min_face",
    "recognize_blur_min",
    "recognize_min_score",
    "sample_max_dist",
    "record_direct_dist",
    "record_confirm",
    "track_confirm",
    "track_max_age",
    "track_smooth",
    "track_backend",
    "track_enabled",
)

# key nào đưa xuống engine (phần còn lại chỉ ảnh hưởng vòng lặp/log)
ENGINE_KEYS = (
    "match_threshold",
    "detect_score",
    "min_face_size",
    "match_margin",
    "recognize_min_face",
    "recognize_blur_min",
    "recognize_min_score",
    "sample_max_dist",
    "track_confirm",
    "track_max_age",
    "track_smooth",
    "track_backend",
    "track_enabled",
)
_config_lock = threading.RLock()


@cam_app.get("/api/config")
def get_config():
    return jsonify(
        {
            "ok": True,
            "env_file": str(ENV_PATH),
            "defaults": DEFAULTS,
            "engine": engine.info(),
            **{k: SETTINGS[k] for k in CONFIG_KEYS},
        }
    )


@cam_app.post("/api/config")
def set_config():
    """Đổi cấu hình -> áp dụng ngay vào bộ nhớ + ghi lại file .env."""
    with _config_lock:
        return _set_config_locked()


def _set_config_locked():
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return err("Cấu hình phải là một đối tượng JSON")
    updated = {}
    pending = {}

    casts = {
        "process_fps": float,
        "log_interval": float,
        "match_threshold": float,
        "jpeg_quality": int,
        "detect_score": float,
        "min_face_size": int,
        "match_margin": float,
        "recognize_min_face": int,
        "recognize_blur_min": float,
        "recognize_min_score": float,
        "sample_max_dist": float,
        "record_direct_dist": float,
        "record_confirm": int,
        "track_confirm": int,
        "track_max_age": int,
        "track_smooth": float,
        "track_enabled": bool,
    }
    bounds = {
        "process_fps": (1, 60), "log_interval": (0, 86400),
        "match_threshold": (0, 2 if engine.matcher.metric == "cosine" else 1000),
        "jpeg_quality": (1, 100), "detect_score": (0, 1),
        "min_face_size": (16, 300), "match_margin": (0, 1),
        "recognize_min_face": (16, 400), "recognize_blur_min": (0, 500),
        "recognize_min_score": (0, 1), "sample_max_dist": (0, 2),
        "record_direct_dist": (0, 2), "record_confirm": (1, 30),
        "track_confirm": (1, 30), "track_max_age": (1, 60),
        "track_smooth": (0, 1),
    }
    for key, cast in casts.items():
        if key not in data or data.get(key) in (None, ""):
            continue
        try:
            raw = data[key]
            if cast is bool:
                if isinstance(raw, str):
                    raw = raw.strip().lower()
                    if raw not in ("1", "true", "yes", "on", "0", "false", "no", "off"):
                        raise ValueError()
                    value = raw in ("1", "true", "yes", "on")
                elif isinstance(raw, bool) or raw in (0, 1):
                    value = bool(raw)
                else:
                    raise ValueError()
            else:
                number = float(raw)
                low, high = bounds[key]
                if isinstance(raw, bool) or not math.isfinite(number) or not low <= number <= high:
                    raise ValueError()
                if cast is int and not number.is_integer():
                    raise ValueError()
                value = cast(number)
        except (TypeError, ValueError, OverflowError):
            return err(f"Giá trị {key} không hợp lệ")
        pending[key] = value
    if "track_backend" in data and data["track_backend"]:
        backend = str(data["track_backend"]).strip().lower()
        if backend not in ("medianflow", "kcf", "csrt", "none"):
            return err("track_backend không hợp lệ")
        pending["track_backend"] = backend
    if "stream_url" in data:
        raw = data["stream_url"]
        if raw is not None and not isinstance(raw, str):
            return err("stream_url không hợp lệ")
        url = (raw or "").strip()
        if any(c in url for c in ("\r", "\n", "\x00")):
            return err("stream_url không hợp lệ")
        pending["stream_url"] = url

    # Chỉ áp dụng sau khi TOÀN BỘ payload hợp lệ.
    updated = {key.upper(): value for key, value in pending.items() if value != SETTINGS[key]}
    if updated:
        try:
            save_env(**updated)
        except OSError:
            current_app.logger.exception("Cannot persist configuration")
            return err("Không ghi được file cấu hình", 500)
    SETTINGS.update(pending)
    if "stream_url" in pending:
        camera.set_url(SETTINGS["stream_url"], restart=bool(data.get("restart")))

    # đẩy xuống engine (đổi ngưỡng/nguyên tắc khớp thì huấn luyện lại ngưỡng riêng)
    engine_changed = engine.configure(
        **{k: SETTINGS[k] for k in ENGINE_KEYS if k in SETTINGS}
    )
    if "MATCH_THRESHOLD" in updated and "match_threshold" not in engine_changed:
        engine.threshold = SETTINGS["match_threshold"]  # cần retrain lại ngưỡng riêng
    if "TRACK_ENABLED" in updated and not SETTINGS["track_enabled"]:
        engine.reset_tracker()
    return jsonify(
        {
            "ok": True,
            "updated": sorted(updated),
            "engine_changed": sorted(engine_changed),
            "engine": engine.info(),
            **{k: SETTINGS[k] for k in CONFIG_KEYS},
        }
    )


# status
@cam_app.get("/api/status")
def status():
    st = camera.status()
    with out_lock:
        results = [dict(r) for r in output["results"]]
        src = output["source"]
        age = output["age"]
        fresh = time.time() - output["ts"] < 3.0 if output["ts"] else False
    esp = esp32_refresh_state()
    return jsonify(
        {
            "ok": True,
            "camera": st,
            "frame_source": src if fresh else "none",
            "frame_age": age if fresh else None,
            "results": results,
            "students": db.count_students(),
            "trained": engine.trained,
            "threshold": engine.threshold,
            "engine": engine.info(),
            "faces": len(results),
            "matched": sum(1 for r in results if r.get("match")),
            "esp32": {
                "online": esp["online"],
                "is_scanning": esp["is_scanning"],
                "push_alive": esp["push_alive"],
                "push_last_age": esp["frame_age"],
                "push_count": esp["push_count"],
                "heartbeat_age": esp["heartbeat_age"],
                "heap": esp["heap"],
                "rssi": esp["rssi"],
            },
        }
    )


# APIs dùng chung PORTAL
# (sinh viên/học sinh, lớp, giáo viên...) — đăng nhập theo vai trò, không mở
# trên cổng debug.
@portal.get("/api/students")
@auth.require_teacher
def api_list_students():
    cls = (request.args.get("class") or "").strip()
    if auth.is_teacher() and cls and not auth.can_see_class(cls):
        return auth.deny_json("Bạn chỉ được xem học sinh lớp của mình", 403)
    if auth.is_teacher() and not cls:
        # giáo viên: chỉ học sinh các lớp được gán
        rows = []
        for c in auth.teacher_class_names():
            rows.extend(db.list_students(class_name=c))
        return jsonify({"ok": True, "students": rows})
    return jsonify({"ok": True, "students": db.list_students(class_name=cls or None)})


def _sample_hint(diag: dict) -> str:
    """Lý do ảnh không làm mẫu được, kèm số đo cụ thể để người dùng tự sửa
    (chụp gần hơn / giữ máy chắc / đủ sáng) thay vì đoán mò."""
    n = int(diag.get("n") or 0)
    if n <= 0:
        return ("không thấy khuôn mặt nào — hãy chụp chính diện, đủ sáng, "
                "mặt ở giữa khung")
    size, need = int(diag.get("max_size") or 0), int(diag.get("need_size") or 0)
    if size < need:
        return (f"thấy mặt nhưng quá nhỏ (lớn nhất {size}px, cần ≥ {need}px) — "
                "đưa máy lại gần hơn để mặt chiếm phần lớn khung")
    blur, need_blur = float(diag.get("blur") or 0), float(diag.get("need_blur") or 0)
    if blur < need_blur:
        return (f"mặt bị mờ (độ nét {blur}, cần ≥ {need_blur}) — giữ máy chắc tay, "
                "đủ sáng, bảo người chụp đứng yên")
    return "mặt chưa đủ rõ để lấy mẫu — thử ảnh khác gần hơn và sáng hơn"


def _sample_upload_response(data, images, out, student, **fields):
    upload = {"received": data["_sent"], "saved": out["saved"],
              "unreadable": data["_undecodable"], "unusable": out["unusable"],
              "duplicates": out["duplicates"], "write_failed": out["write_failed"],
              "different": out.get("different", 0)}
    result = {"upload": upload, "skipped": out["skipped"]}
    note = f"Đã lưu {upload['saved']}/{upload['received']} ảnh."
    reasons = {"unreadable": "không đọc được", "unusable": "không đủ rõ để lấy mẫu",
               "duplicates": "gần trùng", "write_failed": "không ghi được trên máy chủ",
               "different": "khác người với mẫu đã có / ảnh đầu trong lần tải lên"}
    rejected = [f"{upload[key]} ảnh {label}" for key, label in reasons.items() if upload[key]]
    if rejected:
        note += " Bỏ qua: " + ", ".join(rejected) + "."

    if not out["saved"]:
        if out["write_failed"]:
            return jsonify(ok=False, error=note + " Hãy thử tải lên lại.", **result), 500
        if out.get("different"):
            return jsonify(
                ok=False,
                error=note + " Các ảnh không cùng một người với mẫu đã có "
                             "(hoặc ảnh đầu trong lần tải lên) — kiểm tra lại "
                             "đúng người trước khi tải lên.",
                **result), 422
        if not out["duplicates"]:
            hint = _sample_hint(engine.diagnose_sample(images[0]))
            return jsonify(ok=False, error=f"{note} Ảnh đầu tiên đọc được: {hint}.", **result), 422
        if student is None:
            return jsonify(ok=False, error=note + " Hãy chọn ảnh khác.", **result), 422

    total = student["samples"]
    note += f" Tổng cộng: {total} ảnh mẫu."
    if total < RECOMMENDED_SAMPLE_COUNT:
        note += (f" Nên bổ sung {RECOMMENDED_SAMPLE_COUNT - total} ảnh chụp ở góc, "
                 "khoảng cách hoặc ánh sáng khác.")
    elif not out["saved"]:
        note += " Hãy chọn ảnh ở góc hoặc khoảng cách khác."
    if out["saved"] and data.get("show_feedback") == "1":
        flash(note, "face-upload")
    return jsonify(ok=True, student=student, note=note, **result, **fields)


@portal.post("/api/students")
@auth.require_teacher
def api_create_student():
    """Đăng ký học sinh mới — CHỈ bằng upload ảnh (không chụp tại camera)."""
    images, data = collect_images(SAMPLE_UPLOAD_LIMIT, reject_excess=True)
    full_name = (data.get("full_name") or "").strip()
    date_of_birth = normalize_date(data.get("date_of_birth"))
    class_name = db.normalize_class(data.get("class_name") or "")

    if not full_name:
        return err("Thiếu họ và tên")
    if not date_of_birth:
        return err("Ngày sinh không hợp lệ (dd/mm/yyyy hoặc yyyy-mm-dd)")
    if not class_name:
        return err("Thiếu lớp")
    if auth.is_teacher() and not auth.can_see_class(class_name):
        return auth.deny_json(f"Bạn không được đăng ký học sinh cho lớp {class_name}", 403)
    if not images:
        return err(_no_image_reason(data))

    with engine.sample_lock:
        student_id = db.create_student(full_name, date_of_birth, class_name)
        try:
            out = engine.add_samples(student_id, images)
        except Exception:
            db.delete_student(student_id)
            raise
        if out["saved"]:
            reset_identity_state()
            student = db.get_student(student_id)
        else:
            db.delete_student(student_id)
            student = None
    return _sample_upload_response(data, images, out, student, id=student_id, samples=out["saved"])


@portal.get("/api/students/<int:sid>")
@auth.require_teacher
def api_get_student(sid):
    st = db.get_student(sid)
    if not st:
        return err("Không tồn tại", 404)
    if not auth.can_see_class(st.get("class_name") or ""):
        return auth.deny_json("Không có quyền xem học sinh này", 403)
    return jsonify({"ok": True, "student": st})


@portal.put("/api/students/<int:sid>")
@auth.require_teacher
def api_update_student(sid):
    st = db.get_student(sid)
    if not st:
        return err("Không tồn tại", 404)
    if not auth.can_see_class(st.get("class_name") or ""):
        return auth.deny_json("Không có quyền sửa học sinh này", 403)
    data = request.get_json(silent=True) or {}
    full_name = (data.get("full_name") or "").strip() or None
    class_name = (data.get("class_name") or "").strip() or None
    date_of_birth = normalize_date(data.get("date_of_birth")) if data.get("date_of_birth") else None
    if data.get("date_of_birth") and not date_of_birth:
        return err("Ngày sinh không hợp lệ")
    if class_name is not None and not auth.can_see_class(class_name):
        return auth.deny_json(f"Bạn không được chuyển học sinh sang lớp {class_name}", 403)
    if not db.update_student(sid, full_name, date_of_birth, class_name):
        return err("Không tồn tại", 404)
    reset_identity_state()
    return jsonify({"ok": True, "student": db.get_student(sid)})


@portal.delete("/api/students/<int:sid>")
@auth.require_teacher
def api_delete_student(sid):
    with engine.sample_lock:
        st = db.get_student(sid)
        if not st:
            return err("Không tồn tại", 404)
        if not auth.can_see_class(st.get("class_name") or ""):
            return auth.deny_json("Không có quyền xoá học sinh này", 403)
        if not db.delete_student(sid):
            return err("Không tồn tại", 404)
        engine.retrain()
        reset_identity_state()
    return jsonify({"ok": True})


@portal.post("/api/students/<int:sid>/samples")
@auth.require_teacher
def api_add_samples(sid):
    st = db.get_student(sid)
    if not st:
        return err("Không tồn tại", 404)
    if not auth.can_see_class(st.get("class_name") or ""):
        return auth.deny_json("Không có quyền sửa học sinh này", 403)
    images, data = collect_images(SAMPLE_UPLOAD_LIMIT, reject_excess=True)
    if not images:
        return err(_no_image_reason(data))
    with engine.sample_lock:
        st = db.get_student(sid)
        if not st:
            return err("Không tồn tại", 404)
        if not auth.can_see_class(st.get("class_name") or ""):
            return auth.deny_json("Không có quyền sửa học sinh này", 403)
        out = engine.add_samples(sid, images)
        if out["saved"]:
            reset_identity_state()
        student = db.get_student(sid)
    return _sample_upload_response(data, images, out, student, added=out["saved"])


@portal.post("/api/students/<int:sid>/reset-face")
@auth.require_teacher
def api_reset_face(sid):
    """Xoá mẫu khuôn mặt cũ để đăng ký lại bằng upload."""
    with engine.sample_lock:
        st = db.get_student(sid)
        if not st:
            return err("Không tồn tại", 404)
        if not auth.can_see_class(st.get("class_name") or ""):
            return auth.deny_json("Không có quyền sửa học sinh này", 403)
        reset_student_face(sid)
        return jsonify({"ok": True, "student": db.get_student(sid)})


# recognize
@cam_app.post("/api/recognize")
def api_recognize():
    """Nhận diện MỘT ảnh độc lập (debug): không tracking -> kết quả tái lập.

    ?capture=1 -> đồng thời CHẤM ĐIỂM DANH (dùng để test luồng nút bấm ESP32).
    """
    images, _ = collect_images(limit=1)
    if not images:
        return err("Thiếu ảnh")
    results, _frame = engine.process(images[0], draw=False, track=False)
    resp = {"ok": True, "results": results, "count": len(results)}
    if request.args.get("capture") in ("1", "true", "yes"):
        session_id = request.args.get("session_id", "").strip()
        resp.update(record_results(results, session_id=session_id))
    return jsonify(resp)


@cam_app.get("/api/debug/students")
def api_debug_students():
    """Danh sách học sinh cho công cụ lưu mẫu từ camera (chỉ developer)."""
    return jsonify({"ok": True, "students": [
        {"id": s["id"], "full_name": s["full_name"],
         "class_name": s.get("class_name") or "",
         "samples": int(s.get("samples") or 0)}
        for s in db.list_students()
    ]})


@cam_app.post("/api/samples/from-frame")
def api_sample_from_frame():
    """Lưu khung camera hiện tại làm mẫu cho một học sinh (chỉ developer).

    Ảnh selfie và ảnh ESP32-CAM của CÙNG một người có thể cách nhau ~0.5 do
    khác ống kính/góc/ánh sáng. Vì vậy thao tác chủ động này bỏ qua cổng
    `sample_max_dist` (vẫn kiểm tra mặt nhỏ/mờ/trùng) để bổ sung mẫu đúng
    domain của camera, giúp nhận diện ổn định lúc điểm danh.
    """
    images, data = collect_images(limit=1)
    try:
        sid = int(data.get("student_id"))
    except (TypeError, ValueError):
        return err("Thiếu student_id")
    if not images:
        return err("Thiếu ảnh — hãy bấm 'Dùng khung preview' khi camera đang chạy")
    if not db.get_student(sid):
        return err("Học sinh không tồn tại", 404)
    with engine.sample_lock:
        out = engine.add_samples(sid, images, force=True)
        if out["saved"]:
            reset_identity_state()
        student = db.get_student(sid)
    if not out["saved"]:
        return jsonify(ok=False,
                       error="Không lưu được mẫu — mặt quá nhỏ/mờ hoặc trùng mẫu cũ.",
                       **out), 422
    return jsonify(ok=True, student=student, **out)


def _log_scan_frame(results, session_id=None, summary=None):
    """In log chẩn đoán cho từng khung của đợt quét 15s.

    Chỉ in khi CÓ mặt khớp, CÓ ứng viên bị cổng chất lượng loại, hoặc đang chờ
    xác nhận qua nhiều khung -> đúng những trường hợp cần soi khi nghi nhận
    nhầm người lạ. Kèm dist (cosin, càng nhỏ càng giống), score của detector,
    kích thước mặt và độ nét.
    """
    summary = summary or {}
    conf = summary.get("confirming") or {}
    for r in results:
        tag = f"[scan {session_id or '-'}]"
        if r.get("match"):
            if summary.get("recorded_student_id") == r.get("student_id"):
                print(f"{tag} KHOP id={r.get('student_id')} {r.get('full_name')} "
                      f"dist={r.get('confidence')} score={r.get('score')} "
                      f"size={r.get('face_size')} blur={r.get('blur')}")
            elif conf.get("student_id") == r.get("student_id"):
                print(f"{tag} CHO id={r.get('student_id')} {r.get('full_name')} "
                      f"hits={conf.get('hits')}/{conf.get('need')} "
                      f"dist={r.get('confidence')} score={r.get('score')} "
                      f"size={r.get('face_size')} blur={r.get('blur')}")
            else:
                print(f"{tag} MATCH id={r.get('student_id')} {r.get('full_name')} "
                      f"dist={r.get('confidence')} score={r.get('score')} "
                      f"(khong ghi)")
        elif r.get("candidate_id"):
            print(f"{tag} BO id={r.get('candidate_id')} ly_do={r.get('reject')} "
                  f"dist={r.get('candidate_dist')} score={r.get('score')} "
                  f"size={r.get('face_size')} blur={r.get('blur')}")


# esp32 frame
@cam_app.post("/api/esp32/frame")
def api_esp32_frame():
    """Nhận khung hình từ ESP32-CAM.

    * ?capture=1&session_id=...: ESP32-CAM truyền ảnh liên tục trong 15s sau khi nhấn nút.
      Server nhận diện và ghi nhận điểm danh tối đa 1 LẦN cho phiên 15s đó.
      ?brief=1 bỏ danh sách results khỏi phản hồi cho firmware, vẫn trả count.
    * POST liên tục (không capture): chỉ cập nhật hub cho preview, trả kết quả
      CACHED của process_loop (5ms) — không inference, không điểm danh.
    """
    # Xác thực ESP32 bằng token (nếu cấu hình PUSH_TOKEN trong .env)
    push_token = SETTINGS.get("push_token", "")
    if push_token:
        auth_token = request.headers.get("X-ESP32-TOKEN", "").strip()
        if not hmac.compare_digest(auth_token, push_token):
            return err("Unauthorized: invalid ESP32 token", 401)

    started = time.perf_counter()
    want_capture = request.args.get("capture") in ("1", "true", "yes")
    ctype = (request.content_type or "").lower()
    img = None
    if "image/jpeg" in ctype or "application/octet-stream" in ctype:
        img = decode_image(request.get_data())
    elif "x-mixed-replace" in ctype or "multipart/mixed" in ctype:
        for chunk in reversed(extract_jpegs(request.get_data() or b"")):
            img = decode_image(chunk)
            if img is not None:
                break
    else:
        images, _ = collect_images(limit=1)
        img = images[0] if images else None
        # Fallback cuối: body thô có thể vẫn là JPEG dù header sai.
        if img is None:
            try:
                raw = request.get_data() or b""
                if raw[:2] == b"\xff\xd8":
                    img = decode_image(raw)
            except Exception:  # noqa: BLE001
                pass
    if img is None:
        return err("Không đọc được ảnh JPEG (cần image/jpeg, "
                   "multipart field 'file'/'images', hoặc MJPEG)")
    decoded = time.perf_counter()
    now = time.time()
    prev_ts = esp32_state.get("last_ts", 0.0)
    esp32_state["last_ts"] = now
    esp32_state["count"] += 1
    set_frame(img, "esp32", _CAPTURE_PENDING if want_capture else None)

    session_id = (request.args.get("session_id") or "").strip()
    if want_capture:
        # Chỉ ghi timestamp: cờ is_scanning được SUY RA từ last_scan_ts
        # (xem esp32_refresh_state) để tự về False khi thiết bị ngừng truyền.
        esp32_state["last_scan_ts"] = now
        esp32_state["last_session_id"] = session_id
        if not session_id:
            # Firmware cũ không gửi session_id -> vẫn phải chốt 1 lần / đợt 15s:
            # dùng khung 15s tự sinh theo thời gian làm khoá phiên tạm.
            session_id = f"auto_{int(now // ESP32_SCAN_WINDOW_S)}"
    if request.remote_addr:
        esp32_state["ip"] = request.remote_addr

    mode = (request.args.get("mode") or request.args.get("fast") or "").strip().lower()
    want_sync = request.args.get("sync") == "1" or mode in ("sync", "0")
    want_fast = request.args.get("fast") == "1" or mode in ("fast", "1")
    streaming = (now - prev_ts) < 1.0 if prev_ts else False

    if not want_capture and (want_fast or (streaming and not want_sync)):
        # PUSH liên tục: trả cached, process_loop lo inference cho preview.
        with out_lock:
            cached = [dict(r) for r in output["results"]]
        esp32_state["last_count"] = len(cached)
        return jsonify({"ok": True, "results": cached, "count": len(cached),
                        "cached": True, "matched": 0, "already": False,
                        "full_name": "", "class_name": "", "session": 0,
                        "session_name": "", "ids": _gallery_ids()})

    # Chỉ preview được dùng kết quả từ khung trước; điểm danh phải xét ảnh của POST này.
    use_cached = False
    if not want_capture and not want_sync:
        with out_lock:
            cached_results = [dict(r) for r in output["results"]]
            cached_age = time.time() - output["ts"] if output["ts"] else float("inf")
            # Dùng cached nếu frame hub không quá cũ (< 200ms) và cùng source
            if cached_age < 0.2 and output["source"] == "esp32":
                use_cached = True
                results = cached_results

    if not use_cached:
        # Nhận diện đồng bộ cho đúng ảnh vừa nhận
        results, _annotated = engine.process(img, draw=False, track=False)

    esp32_state["last_count"] = len(results)
    resp = {"ok": True, "count": len(results), "cached": use_cached}
    if not want_capture or request.args.get("brief") != "1":
        resp["results"] = results
    if not want_capture:
        return jsonify(resp)

    recognized = time.perf_counter()
    with hub_lock:
        # Nếu POST khác đã đưa khung mới vào hub thì không thay kết quả của nó.
        if hub["frame"] is img:
            hub["results"] = results
    summary = record_results(results, session_id=session_id)
    _log_scan_frame(results, session_id, summary)
    resp.update(summary)
    response = jsonify(resp)
    response.headers["Server-Timing"] = (
        f"upload_decode;dur={(decoded - started) * 1000:.1f}, "
        f"recognition;dur={(recognized - decoded) * 1000:.1f}, "
        f"attendance;dur={(time.perf_counter() - recognized) * 1000:.1f}"
    )
    return response


@cam_app.get("/api/esp32/status")
def api_esp32_status():
    """Trạng thái nguồn ESP32: online, heartbeat, phiên quét 15s, tổng khung."""
    now = time.time()
    st = esp32_refresh_state()

    with hub_lock:
        _f, hub_ts, hub_src = hub["frame"], hub["ts"], hub["source"]
    return jsonify({
        "ok": True,
        "mode": "scanning" if st["is_scanning"] else ("idle" if st["online"] else "offline"),
        "online": st["online"],
        "is_scanning": st["is_scanning"],
        "session_id": st["session_id"],
        "scan_age": st["scan_age"],
        "last_heartbeat_age": st["heartbeat_age"],
        "last_frame_age": st["frame_age"],
        # push_alive nghĩa cũ = "đang nhận ẢNH" (khác online = "vừa có heartbeat")
        "push_alive": st["push_alive"],
        "push_count": st["push_count"],
        "push_last_faces": st["push_last_faces"],
        "heap": st["heap"],
        "rssi": st["rssi"],
        "hub_source": hub_src,
        "hub_age": round(now - hub_ts, 2) if hub_ts else None,
        "stream_url": SETTINGS.get("stream_url", ""),
        "esp32_ip": st["ip"] or esp32_state.get("ip_udp"),
        "esp32_ip_source": ("http" if st["ip"] else
                            ("udp" if esp32_state.get("ip_udp") else "")),
        "cam_mode": esp32_state.get("cam_mode", ""),
        "stream_url_auto": esp32_state.get("stream_url_auto", ""),
        "cam_base": esp32_base_url(),
        "hint": "Chế độ chờ: Chỉ heartbeat kết nối kiểm tra hoạt động (không truyền ảnh). Nhấn nút: Truyền ảnh liên tục 15s để nhận diện."
    })


# proxy cài đặt ESP32-CAM
def esp32_base_url():
    """Địa chỉ web của ESP32-CAM (luôn cổng 80, dạng http://<ip>/) hoặc None.

    Suy từ STREAM_URL PULL (http://<ip>:81/stream -> http://<ip>/) hoặc IP của
    lần PUSH gần nhất. Trang debug dùng proxy này để chỉnh cam một chỗ.
    """
    url = (SETTINGS.get("stream_url") or "").strip()
    if url and not url.isdigit() and not url.startswith("rtsp://"):
        try:
            p = urlsplit(url if "://" in url else "http://" + url)
        except ValueError:
            p = None
        if p is not None and p.hostname:
            path = (p.path or "").strip("/").lower()
            if p.port == 81 or path in ("stream", "capture", "jpg", "cam", "mjpeg"):
                return f"{p.scheme or 'http'}://{p.hostname}/"
    ip = esp32_state.get("ip") or esp32_state.get("ip_udp")
    if ip:
        return f"http://{ip}/"
    return None


def _esp32_base_or_err():
    """Base ESP32 từ ?base= (ưu tiên) hoặc suy tự động. Trả (base, None) hoặc
    (None, response_lỗi)."""
    base = (request.args.get("base") or "").strip().rstrip("/") + "/"
    if base == "/":
        base = esp32_base_url()
    elif not base.lower().startswith(("http://", "https://")):
        return None, err("Tham số base phải là http(s)://...", 400)
    if not base:
        return None, err("Chưa thấy ESP32 (STREAM_URL chưa trỏ :81/stream và "
                         "chưa nhận POST nào)", 503)
    return base, None


@cam_app.get("/api/esp32/cam_status")
def api_esp32_cam_status():
    """Đọc /status của ESP32 (độ phân giải, chất lượng, cam đang bật/tắt...)."""
    base, e = _esp32_base_or_err()
    if e:
        return e
    try:
        r = requests.get(base + "status", timeout=5,
                         headers={"User-Agent": "face-server"})
    except Exception as exc:  # noqa: BLE001
        return err(f"Không tới được ESP32 ({base}): {exc}", 502)
    if r.status_code >= 400:
        return err(f"ESP32 trả lỗi HTTP {r.status_code}", 502)
    try:
        data = r.json()
    except ValueError:
        return err("ESP32 trả về không phải JSON", 502)
    now = time.time()
    esp_last = esp32_state.get("last_ts", 0.0)
    return jsonify({"ok": True, "base": base, "esp32": data,
                    "push_alive": bool(esp_last and now - esp_last < 5.0),
                    "push_count": esp32_state.get("count", 0)})


@cam_app.get("/api/esp32/control")
def api_esp32_control():
    """Chuyển lệnh chỉnh cam: /api/esp32/control?var=framesize&val=8."""
    var = (request.args.get("var") or "").strip()
    val = (request.args.get("val") or "").strip()
    if not var.isidentifier() or val == "":
        return err("Thiếu hoặc sai var/val (vd var=framesize&val=8)")
    base, e = _esp32_base_or_err()
    if e:
        return e
    try:
        r = requests.get(base + "control", params={"var": var, "val": val},
                         timeout=5, headers={"User-Agent": "face-server"})
    except Exception as exc:  # noqa: BLE001
        return err(f"Không tới được ESP32 ({base}): {exc}", 502)
    if r.status_code >= 400:
        return err(f"ESP32 trả lỗi HTTP {r.status_code}", 502)
    return jsonify({"ok": True, "var": var, "val": val})


@cam_app.get("/api/esp32/flash")
def api_esp32_flash():
    """Bật/tắt đèn flash ESP32: /api/esp32/flash?state=1."""
    state = (request.args.get("state") or "1").strip()
    if state not in ("0", "1"):
        return err("state phải là 0 hoặc 1")
    base, e = _esp32_base_or_err()
    if e:
        return e
    try:
        r = requests.get(base + "flash", params={"state": state},
                         timeout=5, headers={"User-Agent": "face-server"})
    except Exception as exc:  # noqa: BLE001
        return err(f"Không tới được ESP32 ({base}): {exc}", 502)
    if r.status_code >= 400:
        return err(f"ESP32 trả lỗi HTTP {r.status_code}", 502)
    return jsonify({"ok": True, "flash": int(state)})


@cam_app.get("/api/esp32/live")
def api_esp32_live():
    """Bật/tắt camera ESP32 cho mục đích debug: /api/esp32/live?state=1.

    Firmware chế độ nút nhấn giữ cam TẮT khi nghỉ; developer muốn xem stream
    thì bật cam lại từ đây (hoặc mở /stream trên chính ESP32).
    """
    state = (request.args.get("state") or "1").strip()
    if state not in ("0", "1"):
        return err("state phải là 0 hoặc 1")
    base, e = _esp32_base_or_err()
    if e:
        return e
    try:
        r = requests.get(base + "live", params={"state": state},
                         timeout=8, headers={"User-Agent": "face-server"})
    except Exception as exc:  # noqa: BLE001
        return err(f"Không tới được ESP32 ({base}): {exc}", 502)
    if r.status_code >= 400:
        return err(f"ESP32 trả lỗi HTTP {r.status_code}", 502)
    try:
        data = r.json()
    except ValueError:
        data = {"ok": 1}
    return jsonify({"ok": True, "state": int(state), "esp32": data})


# log
@cam_app.get("/api/log")
def api_log():
    return jsonify({"ok": True, "log": db.recent_log(request.args.get("limit", 30, type=int))})


# TIỆN ÍCH DÙNG CHUNG
def month_range(month: str):
    """'2026-10' -> (ngày đầu, ngày cuối, danh sách ngày). Sai định dạng -> tháng này."""
    month = (month or "").strip()
    try:
        first = datetime.strptime(month + "-01", "%Y-%m-%d").replace(day=1)
        nxt = (first.replace(day=28) + timedelta(days=4)).replace(day=1)
    except ValueError:
        today = datetime.now()
        first = today.replace(day=1)
        nxt = (first.replace(day=28) + timedelta(days=4)).replace(day=1)
    last = nxt - timedelta(days=1)
    days = [
        (first + timedelta(days=i)).strftime("%Y-%m-%d")
        for i in range((last - first).days + 1)
    ]
    return first.strftime("%Y-%m-%d"), last.strftime("%Y-%m-%d"), days


def week_range(day_str: str):
    """Ngày -> (thứ Hai, chủ nhật) của tuần chứa ngày đó."""
    d = datetime.strptime(day_str, "%Y-%m-%d")
    monday = d - timedelta(days=d.weekday())
    sunday = monday + timedelta(days=6)
    return monday.strftime("%Y-%m-%d"), sunday.strftime("%Y-%m-%d")


def reset_student_face(sid: int):
    """Xoá toàn bộ mẫu khuôn mặt của 1 học sinh rồi dựng lại mô hình."""
    folder = db.FACE_DIR / str(sid)
    if folder.exists():
        shutil.rmtree(folder, ignore_errors=True)
    db.set_sample_count(sid, 0)
    engine.retrain()
    reset_identity_state()


def _rss_mb():
    """Bộ nhớ đang dùng của tiến trình (MB) — Windows; None nếu không lấy được."""
    try:
        import ctypes
        from ctypes import wintypes

        class PMC(ctypes.Structure):
            _fields_ = [
                ("cb", wintypes.DWORD),
                ("PageFaultCount", wintypes.DWORD),
                ("PeakWorkingSetSize", ctypes.c_size_t),
                ("WorkingSetSize", ctypes.c_size_t),
                ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
                ("QuotaPagedPoolUsage", ctypes.c_size_t),
                ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
                ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                ("PagefileUsage", ctypes.c_size_t),
                ("PeakPagefileUsage", ctypes.c_size_t),
            ]

        buf = PMC()
        buf.cb = ctypes.sizeof(PMC)
        ok = ctypes.windll.psapi.GetProcessMemoryInfo(
            ctypes.windll.kernel32.GetCurrentProcess(), ctypes.byref(buf), buf.cb
        )
        return round(buf.WorkingSetSize / (1024 * 1024), 1) if ok else None
    except Exception:  # noqa: BLE001
        return None


def system_info():
    """Số liệu giám sát hệ thống cho trang admin."""
    now = time.time()
    st = camera.status()
    with out_lock:
        fresh = time.time() - output["ts"] < 3.0 if output["ts"] else False
        age = output["age"]
        src = output["source"] if fresh else "none"
    esp = esp32_refresh_state()
    db_path = Path(db.DB_PATH)
    info = engine.info()
    return {
        "uptime_sec": int(now - STARTED_AT),
        "started_at": datetime.fromtimestamp(STARTED_AT).strftime("%Y-%m-%d %H:%M:%S"),
        "threads": threading.active_count(),
        "rss_mb": _rss_mb(),
        "frame_source": src,
        "frame_age": age if fresh else None,
        "camera": st,
        "engine": info,
        "counts": {
            "students": db.count_students(),
            "classes": len(db.list_classes()),
            "teachers": len(db.list_users(role="teacher")),
            "users": len(db.list_users()),
            "log_rows": len(db.recent_log(500)),
        },
        "esp32": {
            "online": esp["online"],
            "is_scanning": esp["is_scanning"],
            "mode": "scanning" if esp["is_scanning"] else ("idle" if esp["online"] else "offline"),
            "session_id": esp["session_id"],
            "heartbeat_age": esp["heartbeat_age"],
            "push_alive": esp["push_alive"],
            "push_last_age": esp["frame_age"],
            "push_count": esp["push_count"],
            "heap": esp["heap"],
            "rssi": esp["rssi"],
            "ip": esp["ip"] or esp32_state.get("ip_udp"),
            # IP/che do biet duoc qua UDP discovery (server tu tim camera)
            "ip_udp": esp32_state.get("ip_udp"),
            "cam_mode": esp32_state.get("cam_mode", ""),
            "stream_url_auto": esp32_state.get("stream_url_auto", ""),
            "discovery": (DISCOVERY.last_camera_ip if DISCOVERY else None),
        },
        "db": {
            "path": str(db_path),
            "size_mb": round(db_path.stat().st_size / (1024 * 1024), 2)
            if db_path.exists() else 0,
        },
        "ports": {"portal": SETTINGS["port"], "camera": SETTINGS["camera_port"]},
        "stream_url": SETTINGS.get("stream_url", ""),
    }


# PORTAL: ĐĂNG NHẬP
ROLE_TABS = {
    # (khoá tab, biểu tượng, nhãn) — thứ tự hiển thị trên thanh tab
    "admin": [
        ("tong-quan", "📊", "Tổng quan"),
        ("dang-ky", "🖼️", "Đăng ký khuôn mặt"),
        ("hom-nay", "📋", "Hôm nay"),
        ("diem-danh", "🗓️", "Điểm danh"),
        ("bao-cao", "📈", "Báo cáo"),
        ("lop", "🏫", "Lớp & lịch học"),
        ("giao-vien", "👩‍🏫", "Giáo viên"),
        ("he-thong", "🖥️", "Hệ thống"),
    ],
    "teacher": [
        ("dang-ky", "🖼️", "Đăng ký khuôn mặt"),
        ("hom-nay", "📋", "Hôm nay"),
        ("bao-cao", "📈", "Báo cáo"),
    ],
}


@portal.get("/")
def landing():
    """Trang đăng nhập DUY NHẤT: nhập user + password, server tự chọn trang."""
    if auth.is_admin() or auth.is_teacher():
        return redirect(url_for("quan_ly"))
    if auth.is_developer():
        return redirect(url_for("to_debug"))
    return render_template("landing.html", error="", notice="", mode="login")


@portal.post("/dang-nhap")
def dang_nhap():
    """Xác thực 1 lần cho mọi vai trò -> điều hướng theo role của tài khoản."""
    # Rate limit per IP
    client_ip = request.remote_addr or "unknown"
    if not _check_login_rate_limit(client_ip):
        return render_template("landing.html",
                               error="Quá nhiều lần thử đăng nhập. Vui lòng đợi 1 phút.",
                               notice="", mode="login"), 429

    username = (request.form.get("username") or "").strip()
    password = request.form.get("password") or ""
    error = ""
    notice = ""
    user = db.get_user(username) if username else None
    if user and auth.verify_password(password, user["password_hash"]):
        auth.login_user(user)
        if user["role"] == "developer":
            return redirect(url_for("to_debug"))
        return redirect(url_for("quan_ly"))
    if not username or not password:
        error = "Vui lòng nhập tên đăng nhập và mật khẩu"
    else:
        error = "Sai tên đăng nhập hoặc mật khẩu"
    return render_template("landing.html", error=error, notice=notice, mode="login")


@portal.route("/dang-xuat", methods=["GET", "POST"])
def dang_xuat():
    auth.logout()
    return redirect(url_for("landing"))


@portal.get("/debug")
def to_debug():
    """Điều hướng tới trang debug (cổng CAMERA_PORT) — nơi ở của developer."""
    return redirect(f"{request.scheme}://{(request.host or '').split(':')[0]}"
                    f":{SETTINGS['camera_port']}/")


# TRANG QUẢN LÝ
def _my_classes():
    """Danh sách lớp mà người dùng hiện tại được phép thao tác."""
    if auth.is_admin():
        return [c["name"] for c in db.list_classes()]
    return auth.teacher_class_names()


def _pick_class(my_classes, param=None):
    cls = (param or "").strip()
    if cls in my_classes:
        return cls
    return my_classes[0] if my_classes else ""


def _students_with_attendance(students):
    """Gắn thêm số ngày đã đi học + lần nhận diện cuối cho từng học sinh (bulk query)."""
    if not students:
        return students
    ids = [s["id"] for s in students]
    summaries = db.attendance_summary_bulk(ids)
    for s in students:
        att = summaries.get(s["id"], {"days": 0, "detail": []})
        s["days_present"] = att["days"]
        s["last_seen"] = att["detail"][0]["last_seen"] if att["detail"] else ""
    return students


def _attendance_tab(ctx, my_classes):
    """Lưới điểm danh tháng (admin) — ô theo ngày, ký hiệu theo buổi."""
    month = ctx["month"]
    cls = _pick_class(my_classes, request.args.get("class"))
    start, _end, days = month_range(month)
    students = _students_with_attendance(db.list_students(class_name=cls) if cls else [])
    ids = [s["id"] for s in students]
    last_day = days[-1] if days else start
    att = db.attendance_matrix(ids, start, last_day)
    absences = db.absence_map(ids, start, last_day)
    schedule = db.get_schedule(cls) if cls else dict(db.DEFAULT_SCHEDULE)
    expected = int(schedule.get("sessions", 2))
    today = db.today_str()
    for s in students:
        mine = att.get(s["id"], {})
        s["month_present"] = sum(1 for d in days if d in mine)
        s["month_full"] = sum(
            1 for d in days
            if d in mine and len(mine[d].get("sessions") or [1]) >= expected
        )
        s["month_absent"] = sum(
            1 for d in days
            if d < today and d not in mine and (s["id"], d) not in absences
        )
    present_now = sum(1 for s in students
                      if today in att.get(s["id"], {}) or (s["id"], today) in absences)
    ctx.update(classes=my_classes, cls=cls, students=students, att=att,
               absences=absences, days=days, month=month, today=today,
               schedule=schedule, expected=expected, present_now=present_now)
    return ctx


def _register_tab(ctx, my_classes):
    """Tab đăng ký khuôn mặt (UPLOAD ảnh — không chụp tại camera)."""
    cls = _pick_class(my_classes, request.args.get("class"))
    q = (request.args.get("q") or "").strip()
    students = []
    if auth.is_teacher():
        # giáo viên: luôn khuôn trong các lớp được gán
        for c in my_classes:
            students.extend(db.list_students(class_name=c, query=q or None))
    elif q:
        # admin gõ từ khoá -> tìm trong TOÀN trường (không cần nhớ lớp)
        students = db.list_students(query=q)
    else:
        students = db.list_students(class_name=cls or None)
    ctx.update(classes=my_classes, cls=cls, q=q,
               students=_students_with_attendance(students))
    return ctx


def _today_tab(ctx, my_classes):
    """Danh sách hôm nay: ai có mặt từng buổi, ai vắng (kèm ghi chú nghỉ)."""
    cls = _pick_class(my_classes, request.args.get("class"))
    report = db.day_report(cls, db.today_str()) if cls else None
    rows = report["rows"] if report else []
    n_sessions = int((report or {}).get("schedule", {}).get("sessions", 2))
    present = [r for r in rows if r["sessions_present"] >= n_sessions]
    partial = [r for r in rows
               if 0 < r["sessions_present"] < n_sessions]
    absent = [r for r in rows
              if r["sessions_present"] == 0 and r["status"] != "leave"
              and "absent" in r["session_state"].values()]
    leave = [r for r in rows if r["status"] == "leave"]
    ctx.update(classes=my_classes, cls=cls, report=report, rows=rows,
               day=db.today_str(), n_sessions=n_sessions,
               present=present, partial=partial, absent=absent, leave=leave)
    return ctx


def _report_tab(ctx, my_classes):
    """Báo cáo ngày / tuần / tháng dưới dạng bảng kiểu Excel + link CSV."""
    mode = (request.args.get("mode") or "day").strip()
    if mode not in ("day", "week", "month"):
        mode = "day"
    day = _valid_date(request.args.get("date"))
    if mode == "day":
        start = end = day
    elif mode == "week":
        start, end = week_range(day)
    else:  # month
        start, end, _d = month_range(day[:7])
    cls = _pick_class(my_classes, request.args.get("class"))
    report = db.range_report(cls, start, end) if cls else None
    ctx.update(classes=my_classes, cls=cls, mode=mode, date=day,
               start=start, end=end, report=report,
               csv_url=(url_for("api_report_csv", **{"class": cls, "start": start,
                                                      "end": end})
                        if cls else ""))
    return ctx


@portal.get("/quan-ly")
def quan_ly():
    """MỘT trang cho admin + giáo viên — nội dung đổi theo tab được phép."""
    role = auth.current_role()
    if role == "developer":
        return redirect(url_for("to_debug"))
    if not role:
        return redirect(url_for("landing"))
    tabs = ROLE_TABS[role]
    keys = [t[0] for t in tabs]
    tab = (request.args.get("tab") or keys[0]).strip()
    if tab not in keys:  # tab của vai trò khác -> về tab đầu tiên
        tab = keys[0]

    ctx = {"role": role, "tabs": tabs, "tab": tab, "me": auth.current_teacher(),
           "today": db.today_str(), "role_label": auth.ROLE_LABELS.get(role, ""),
           "sample_upload_limit": SAMPLE_UPLOAD_LIMIT,
           "recommended_sample_count": RECOMMENDED_SAMPLE_COUNT,
           # `month` luôn có mặt để thanh tab giữ nguyên tháng đang xem khi chuyển tab
           "month": (request.args.get("month") or "").strip()
           or datetime.now().strftime("%Y-%m")}

    my_classes = _my_classes()

    if tab == "dang-ky":
        ctx = _register_tab(ctx, my_classes)
    elif tab == "hom-nay":
        ctx = _today_tab(ctx, my_classes)
    elif tab == "bao-cao":
        ctx = _report_tab(ctx, my_classes)
    elif tab == "diem-danh":
        ctx = _attendance_tab(ctx, my_classes)
    elif role == "admin":
        if tab == "tong-quan":
            ctx.update(overview=db.overview(), present=db.present_today(),
                       classes=my_classes)
        elif tab == "lop":
            ctx.update(classes=db.list_classes(), my_classes=my_classes)
        elif tab == "giao-vien":
            ctx.update(teachers=db.list_teachers(), classes=db.list_classes())
        elif tab == "he-thong":
            ctx.update(sysinfo=system_info())

    return render_template("portal.html", **ctx)


# API LỚP
@portal.get("/api/classes")
@auth.require_teacher
def api_list_classes():
    names = _my_classes()
    classes = [c for c in db.list_classes() if c["name"] in names]
    return jsonify({"ok": True, "classes": classes, "my_classes": names})


@portal.post("/api/classes")
@auth.require_admin
def api_add_class():
    data = request.get_json(silent=True) or request.form or {}
    try:
        row = db.add_class(data.get("name", ""))
    except ValueError as exc:
        return err(str(exc))
    return jsonify({"ok": True, "class": row, "classes": db.list_classes()})


@portal.post("/api/classes/<path:name>/rename")
@auth.require_admin
def api_rename_class(name):
    data = request.get_json(silent=True) or {}
    new_name = (data.get("name") or "").strip()
    try:
        row = db.rename_class(name, new_name)
    except ValueError as exc:
        return err(str(exc))
    return jsonify({"ok": True, "class": row, "classes": db.list_classes()})


@portal.post("/api/classes/<path:name>/schedule")
@auth.require_admin
def api_set_schedule(name):
    """Đặt lịch học của lớp: số buổi/ngày + khung giờ (điểm danh theo buổi)."""
    data = request.get_json(silent=True) or {}
    try:
        schedule = db.set_schedule(name, data)
    except ValueError as exc:
        return err(str(exc))
    return jsonify({"ok": True, "schedule": schedule, "classes": db.list_classes()})


@portal.delete("/api/classes/<path:name>")
@auth.require_admin
def api_delete_class(name):
    move_to = request.args.get("move_to") or (
        (request.get_json(silent=True) or {}).get("move_to")
    )
    try:
        out = db.delete_class(name, move_to)
    except ValueError as exc:
        return err(str(exc))
    return jsonify({"ok": True, "deleted": out, "classes": db.list_classes()})


# API GIÁO VIÊN
@portal.post("/api/teachers")
@auth.require_admin
def api_create_teacher():
    """Admin tạo tài khoản giáo viên (mật khẩu do admin đặt)."""
    data = request.get_json(silent=True) or {}
    password = data.get("password", "")
    if not auth.password_strength_ok(password):
        return err("Mật khẩu phải có ít nhất 8 ký tự, bao gồm chữ hoa, chữ thường và số")
    try:
        tid = db.create_teacher(
            data.get("username", ""), auth.hash_password(password),
            data.get("full_name", ""), data.get("classes") or [],
        )
    except ValueError as exc:
        return err(str(exc))
    return jsonify({"ok": True, "id": tid, "teachers": db.list_teachers()})


@portal.put("/api/teachers/<int:tid>/classes")
@auth.require_admin
def api_set_teacher_classes(tid):
    data = request.get_json(silent=True) or {}
    try:
        names = db.set_teacher_classes(tid, data.get("classes") or [])
    except ValueError as exc:
        return err(str(exc))
    return jsonify({"ok": True, "classes": names, "teachers": db.list_teachers()})


@portal.get("/api/teachers")
@auth.require_admin
def api_list_teachers():
    return jsonify({"ok": True, "teachers": db.list_teachers()})


@portal.delete("/api/teachers/<int:tid>")
@auth.require_admin
def api_delete_teacher(tid):
    try:
        if not db.delete_user(tid):
            return err("Không tồn tại", 404)
    except ValueError as exc:
        return err(str(exc))
    return jsonify({"ok": True, "teachers": db.list_teachers()})


# ĐIỂM DANH / XEM
@portal.get("/api/students/<int:sid>/attendance")
@auth.require_teacher
def api_student_attendance(sid):
    st = db.get_student(sid)
    if not st:
        return err("Không tồn tại", 404)
    if not auth.can_see_class(st.get("class_name") or ""):
        return auth.deny_json("Không có quyền xem học sinh này", 403)
    return jsonify({"ok": True, "student": st,
                    "attendance": db.attendance_summary(sid)})


# GHI CHÚ VẮNG / NGHỈ
@portal.post("/api/absences")
@auth.require_teacher
def api_set_absence():
    data = request.get_json(silent=True) or {}
    sid = data.get("student_id")
    day = (data.get("day") or "").strip()
    if not sid:
        return err("Thiếu học sinh")
    try:
        sid = int(str(sid))
    except (ValueError, TypeError):
        return err("Mã học sinh không hợp lệ")
    st = db.get_student(sid)
    if not st or not auth.can_see_class(st.get("class_name") or ""):
        return auth.deny_json("Bạn chỉ được ghi chú lớp của mình", 403)
    me = auth.current_teacher()
    created_by = me["full_name"] if me else ("Quản trị viên" if auth.is_admin() else "")
    try:
        db.set_absence(int(sid), day, data.get("reason", ""), created_by)
    except ValueError as exc:
        return err(str(exc))
    return jsonify({"ok": True})


@portal.delete("/api/absences")
@auth.require_teacher
def api_clear_absence():
    data = request.get_json(silent=True) or request.args
    sid, day = data.get("student_id"), data.get("day")
    if not sid or not day:
        return err("Thiếu học sinh hoặc ngày")
    try:
        sid = int(str(sid))
    except (ValueError, TypeError):
        return err("Mã học sinh không hợp lệ")
    st = db.get_student(sid)
    if not st or not auth.can_see_class(st.get("class_name") or ""):
        return auth.deny_json("Bạn chỉ được sửa lớp của mình", 403)
    db.clear_absence(int(sid), day)
    return jsonify({"ok": True})


# BÁO CÁO / CSV
def _report_or_deny():
    """Xây report cho request báo cáo + kiểm quyền lớp. Trả (report, None) hoặc
    (None, response_lỗi)."""
    my_classes = _my_classes()
    cls = _pick_class(my_classes, request.args.get("class"))
    if not cls:
        return None, err("Bạn chưa có lớp nào", 400)
    start = _valid_date(request.args.get("start"))
    end = _valid_date(request.args.get("end"))
    if start > end:
        start, end = end, start
    return db.range_report(cls, start, end), None


@portal.get("/api/report.csv")
@auth.require_teacher
def api_report_csv():
    """Tải báo cáo điểm danh dạng CSV (mở trực tiếp bằng Excel)."""
    report, e = _report_or_deny()
    if e:
        return e
    buf = io.StringIO()
    writer = csv.writer(buf)
    n_sessions = int(report["schedule"].get("sessions", 2))
    header = ["Mã", "Họ và tên", "Lớp"]
    header += [f"Buổi {'/'.join(str(i) for i in range(1, n_sessions + 1))} {d[8:10]}/{d[5:7]}"
               for d in report["days"]]
    header += ["Ngày đủ buổi", "Ngày có mặt", "Buổi lẻ", "Nghỉ", "Vắng"]
    writer.writerow(header)
    for s in report["students"]:
        row = [s["id"], s["full_name"], s["class_name"]]
        for d in report["days"]:
            cell = report["matrix"][s["id"]][d]
            state = cell["state"]
            if state in ("full", "partial"):
                row.append("+".join(str(x) for x in (cell["sessions"] or [1])))
            elif state == "leave":
                row.append("Nghỉ")
            elif state == "absent":
                row.append("X")
            else:  # pending / future
                row.append("")
        t = report["totals"][s["id"]]
        row += [t["full"], t["attended"], t["partial"], t["leave"], t["absent"]]
        writer.writerow(row)
    # \ufeff: BOM để Excel Windows mở đúng tiếng Việt
    data = "﻿" + buf.getvalue()
    filename = f"diem-danh_{report.get('class_name') or 'lop'}_{report['start']}_{report['end']}.csv"
    return Response(
        data, mimetype="text/csv; charset=utf-8",
        headers={"Content-Disposition": f"attachment; filename=\"{filename}\""},
    )


@portal.get("/api/system")
@auth.require_admin
def api_system():
    return jsonify({"ok": True, **system_info()})


@portal.get("/api/portal/overview")
@auth.require_admin
def api_overview():
    return jsonify({"ok": True, **db.overview()})


# start
def _on_discovered_camera(ip: str, mode: str) -> None:
    """UDP discovery gọi tới: vừa biết IP camera (có thể CHƯA có HTTP nào tới)."""
    # Không đè IP học được từ heartbeat (heartbeat là nguồn "chính chủ" hơn).
    if not esp32_state.get("ip"):
        esp32_state["ip_udp"] = ip
    else:
        esp32_state["ip_udp"] = ip
    esp32_state["cam_mode"] = mode or esp32_state.get("cam_mode", "")

    # CHỈ tự điền luồng PULL khi firmware báo đang ở chế độ PULL và chưa ai cấu
    # hình STREAM_URL. Chế độ PUSH/BUTTON (ESP32 tự POST, cam đang Ở khi chờ)
    # thì KHÔNG kéo :81/stream — sẽ đánh thức camera và tranh nguồn ảnh.
    if mode == "pull" and not (SETTINGS.get("stream_url") or "").strip():
        url = f"http://{ip}:81/stream"
        print(f"[discovery] Tu dien luong PULL tu camera {ip}: {url}", flush=True)
        SETTINGS["stream_url"] = url
        esp32_state["stream_url_auto"] = url
        try:
            camera.set_url(url)
        except Exception as exc:                    # không để discovery làm sập server
            print(f"[discovery] khong ket noi duoc luong PULL: {exc}", flush=True)


def main():
    """Chạy HAI máy chủ web trong cùng một tiến trình (dùng chung engine + camera)."""
    threading.Thread(target=process_loop, daemon=True, name="process").start()
    if SETTINGS["stream_url"]:
        camera.set_url(SETTINGS["stream_url"])

    # ---- Tự tìm nhau qua UDP broadcast (discovery.py) ----
    # Server nói "tôi là http://<ip>:<camera_port>" mỗi 5s -> ESP32 tự cập nhật
    # URL khi IP máy chủ đổi; đồng thời nghe ESP32 báo danh để biết IP camera.
    global DISCOVERY
    DISCOVERY = DiscoveryService(SETTINGS["camera_port"], on_camera=_on_discovered_camera)
    if not DISCOVERY.start():
        print("  (Khong bat duoc UDP discovery - he thong van chay binh thuong)",
              flush=True)

    host = SETTINGS["host"]
    portal_port = SETTINGS["port"]
    camera_port = SETTINGS["camera_port"]
    info = engine.info()

    # Cổng debug để riêng: xem livestream MJPEG là việc nặng, tách ra thì trang
    # quản lý vẫn mở nhanh và nhiều người dùng cùng lúc không làm chậm nhau.
    cam_srv = make_server(host, camera_port, cam_app, threaded=True)
    threading.Thread(target=cam_srv.serve_forever, daemon=True,
                     name="http-camera").start()
    portal_srv = make_server(host, portal_port, portal, threaded=True)

    print("=" * 66)
    print("  Server nhan dien khuon mat dang chay tren HAI cong")
    print("=" * 66)
    print(f"  Cau hinh     : {ENV_PATH}")
    print(f"  Dang nhap    : admin / {DEV_USERNAME} (mat khau xem .env)")
    print(f"  Camera (PULL debug): {SETTINGS['stream_url'] or '(chua dat STREAM_URL)'}")
    print(f"  Tu tim nhau    : UDP cong {DISC_PORT}"
          " - server gui lai IP cho ESP32, biet IP camera tu ESP32")
    print(f"  Phat hien    : {info['detector']}"
          f"{' (can theo diem moc)' if info['landmark_align'] else ''}")
    print(f"  Nhan dang    : {info['recognizer']} - nguong {info['threshold']:g}"
          f" ({info['metric']})"
          f"{' + nguong rieng/nguoi' if info['adaptive_threshold'] else ''}")
    print(f"  So nguoi     : {info['identities']} ({info['faces_loaded']} mau)")
    print("-" * 66)
    print(f"  CONG DANG NHAP: http://localhost:{portal_port}"
          f"   (admin / giao vien)")
    print(f"  CONG DEBUG    : http://localhost:{camera_port}"
          f"   (chi tai khoan developer)")
    print(f"  ESP32 NUT NHAN: POST http://<ip-may>:{camera_port}/api/esp32/frame?capture=1")
    print("=" * 66)

    try:
        portal_srv.serve_forever()          # cổng portal giữ tiến trình chính
    except KeyboardInterrupt:
        print("\nDang dung server...")
    finally:
        camera.stop()
        portal_srv.server_close()
        cam_srv.shutdown()
        cam_srv.server_close()
        if DISCOVERY:
            DISCOVERY.stop()


if __name__ == "__main__":
    main()
