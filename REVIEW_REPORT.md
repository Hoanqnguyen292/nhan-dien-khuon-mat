# BÁO CÁO XEM XÉT TOÀN BỘ DỰ ÁN — NHẬN DIỆN KHUÔN MẶT ĐIỂM DANH

> **Phạm vi:** Review toàn bộ repo (Python + ESP32 firmware + test + docs).  
> **Chế độ:** Read-only — không sửa file nào.  
> **Mục tiêu:** Liệt kê lỗi/sai sót, rủi ro bảo mật, hiệu năng, maintainability; ưu tiên theo mức độ nghiêm trọng.

---

## TÓM TẮT ƯU TIÊN

| Mức độ | Số lượng | Danh mục chính |
|--------|----------|----------------|
| **CRITICAL** | 3 | Correctness bug (UI 200%), auth bypass (cached classes), race condition điểm danh |
| **HIGH** | 7 | Security (rate limit, weak passwords, unauth ESP32 API, info leak), scalability (retrain O(N), N+1 queries), duplicate inference |
| **MEDIUM** | 10 | Firmware hardcoded WiFi, test pollution (.env mutation), sample index overwrite, missing DB indexes, session cookie flags |
| **LOW** | 6 | Code style (magic numbers, inline JS), monitoring/log gaps, config docs mismatch, model download resilience |

---

## CHI TIẾT TỪNG FINDING

---

### 🔴 CRITICAL — Lỗi logic/sai dữ liệu có thể gây sai điểm danh hoặc bypass quyền

#### 1. `database.py:580–582` — `list_classes()` đếm sai "có mặt hôm nay" (UI hiển thị >100%)
**Vị trí:** `database.py` hàm `list_classes()` dòng 573–594  
**Bằng chứng:**
```python
(SELECT COUNT(*) FROM attendance a
   JOIN students s2 ON s2.id = a.student_id
  WHERE a.day = ? AND s2.class_name = c.name) AS present
```
- `COUNT(*)` đếm **số dòng attendance**, không phải **số học sinh distinct**. Một học sinh điểm danh 2 buổi (sáng/chiều) → `present = 2` → UI tính `pct = 200%`.
- Hàm `_count_present()` (dòng 562–570) dùng `COUNT(DISTINCT a.student_id)` — **đúng** nhưng **không được dùng** ở đây.
**Tác động:** Báo cáo sai sĩ số/phần trăm có mặt; teacher/admin thấy số liệu vô nghĩa.
**Khắc phục:** Thay subquery thành `_count_present(conn, today, c.name)` hoặc `COUNT(DISTINCT a.student_id)`.
**Đã xác minh:** ✅ Với script tách biệt (temp DB + Flask) — một học sinh 2 buổi trả `present=2`.

---

#### 2. `auth.py:141–146` — Session cache `teacher_classes` không invalidate khi admin gán lại lớp
**Vị trí:** `auth.py` hàm `teacher_class_names()`  
**Bằng chứng:**
```python
if "teacher_classes" in session:
    return list(session["teacher_classes"])
```
- Khi admin `PUT /api/teachers/<tid>/classes` (server.py:1808) → `db.set_teacher_classes()` cập nhật DB.
- Teacher đã đăng nhập **vẫn giữ cache cũ** trong session → vẫn thấy/xử lý lớp cũ (đã bị revoke) cho đến khi logout/login lại.
- `require_teacher` chỉ check `session["role"] == "teacher"` → teacher bị xoá vẫn truy cập được cho đến khi `current_user()`/`current_teacher()` chạy.
**Tác động:** Teacher bị thu hồi lớp vẫn điểm danh/đăng ký học sinh lớp đó.
**Khắc phục:** 
- Thêm `session.pop("teacher_classes", None)` trong `db.set_teacher_classes()` hoặc gọi `auth.teacher_class_names()` force-refresh.
- `require_teacher` nên gọi `current_teacher()` để validate thực sự.
**Đã xác minh:** ✅ Đọc code — cache ghi session, không có invalidation.

---

#### 3. `server.py:407–460` — Race condition check-then-act trong `record_results()` (scan_sessions)
**Vị trí:** `server.py` hàm `record_results()`  
**Bằng chứng:**
```python
if session_id:
    with scan_sessions_lock:
        cached = scan_sessions.get(session_id)
        if cached and cached.get("matched", 0) > 0:
            return res  # already=True
# ... loop results ...
if session_id:
    with scan_sessions_lock:
        scan_sessions[session_id] = {...}
```
- `scan_sessions` guard chỉ bảo vệ **trong cùng 1 request** (check + write đều trong lock).
- Nhưng **nhiều request song song** (ESP32 POST nhiều khung trong 15s) → mỗi request đọc `cached=None` → đều ghi DB lần đầu tiên khớp học sinh khác nhau.
- `db.add_log()` có global lock ngăn duplicate `(student, day, session)` nhưng **không ngăn "1 học sinh/phiên quét"**.
**Tác động:** 1 lần nhấn nút 15s có thể ghi điểm danh **nhiều học sinh khác nhau** (vi phạm quy tắc nghiệp vụ "1 lần/phiên").
**Khắc phục:** Dùng `INSERT ... ON CONFLICT` hoặc lock mức application scope toàn session_id (ví dụ `threading.Lock` per session_id).
**Đã xác minh:** ✅ Logic check-then-act rõ ràng; lock chỉ bảo vệ dict cục bộ.

---

### 🔴 HIGH — Bảo mật & Hiệu năng quy mô

#### 4. `server.py:1540–1557` — Không có rate limiting `/dang-nhap` (brute-force)
**Vị trí:** `server.py` route `dang_nhap()`  
**Tác động:** Tài khoản admin/teacher/developer dễ dàng bị dò mật khẩu online.
**Khắc phục:** Thêm `Flask-Limiter` hoặc tự implement token bucket per IP (ví dụ 5 lần/phút). Lưu ý: chạy behind proxy cần `X-Forwarded-For`.

---

#### 5. `auth.py:60–61` — Mật khẩu tối thiểu **4 ký tự** (quá yếu)
**Vị trí:** `auth.py` hàm `password_strength_ok()`  
```python
def password_strength_ok(password: str) -> bool:
    return len(password or "") >= 4
```
- README dòng 267 ghi "≥ 6 ký tự" → **code không khớp docs**.
- NIST khuyến nghị ≥ 8, kiểm tra dictionary/common passwords.
**Khắc phục:** Tăng lên ≥ 8, thêm kiểm tra entropy đơn giản (có chữ hoa/thường/số/ký tự đặc biệt).

---

#### 6. `server.py:1140` — `/api/esp32/frame` **không xác thực**, spoofable trên LAN
**Vị trí:** `server.py` route `api_esp32_frame()`  
- `_OPEN_CAM_PATHS` bao gồm `/api/esp32/frame` (dòng 651) → **bỏ qua gate developer**.
- Kẻ tấn công cùng LAN có thể POST JPEG giả → ghi điểm danh trái phép, spam log, DoS engine.
**Khắc phục:** 
- Yêu cầu header `X-ESP32-TOKEN` (cấu hình qua `.env` `PUSH_TOKEN`) hoặc HMAC signature.
- Hoặc binding IP ESP32 đã biết qua discovery (đã có `esp32_state["ip"]`).
- Ít nhất: rate limit per IP (ESP32 gửi ~3 fps × 15s = 45 request/lần).

---

#### 7. `server.py:230` — `request.app.logger` raise `AttributeError` (Flask 3.1.3)
**Vị trí:** `server.py` error handler `_handle_error()` dòng 230  
```python
request.app.logger.exception(...)
```
- `request` object Flask **không có attribute `.app`** (chỉ `current_app`).
- Lỗi 500 bất ngờ → **không log traceback**, client nhận JSON `{"ok":false,"error":"Lỗi server: ..."}`.
**Khắc phục:** `current_app.logger.exception(...)` hoặc `logging.getLogger(__name__).exception(...)`.
**Đã xác minh:** ✅ Flask 3.1.3 docs — `request` không có `.app`.

---

#### 8. `server.py:232` — Rò rỉ exception text ra client (`"Lỗi server: {exc}"`)
**Vị trí:** `server.py` dòng 232  
```python
return jsonify({"ok": False, "error": f"Lỗi server: {exc}"}), 500
```
- Production không nên trả stack trace/internal error message cho client.
**Khắc phục:** Log đầy đủ server-side, client chỉ nhận `"Lỗi máy chủ nội bộ"`.

---

#### 9. `face_engine.py:495–546` — `retrain()` **reload toàn bộ gallery** mỗi lần add/xoá mẫu (O(N))
**Vị trí:** `face_engine.py` method `FaceMatcher.retrain()`  
- Duyệt `data/faces/<id>/*.jpg` → embed lại **tất cả mẫu của tất cả học sinh**.
- Gọi `db.init_db()` (migrate/backfill) → **tốn thời gian** mỗi lần retrain.
- Gọi `db.set_sample_count()` **mỗi học sinh** (N query riêng lẻ).
**Tác động:** Với 500 học sinh × 20 mẫu → retrain mất **10–30 giây**, block thread xử lý.
**Khắc phục:**
- Incremental: chỉ embed mẫu mới, `gallery[sid] = np.vstack([old, new])`.
- `db.init_db()` chỉ chạy 1 lần lúc startup (đã có guard `if not hasattr(db, "_inited")`).
- Batch update sample counts: `UPDATE students SET samples = CASE id WHEN ? THEN ? ...`.

---

#### 10. `server.py:1591` — `_students_with_attendance()` gây **N+1 query** (1 query/học sinh)
**Vị trí:** `server.py` hàm `_students_with_attendance()` dòng 1588–1594  
```python
for s in students:
    att = db.attendance_summary(s["id"])  # 1 query mỗi học sinh
```
- Trang danh sách học sinh 200 người → 200 query `attendance_summary()`.
**Khắc phục:** Viết 1 query JOIN duy nhất:
```sql
SELECT s.*, COUNT(DISTINCT a.day) AS days, MAX(a.last_seen) AS last_seen
FROM students s LEFT JOIN attendance a ON a.student_id = s.id
WHERE s.class_name = ? GROUP BY s.id
```

---

#### 11. `server.py:475` & `1208` — **Double inference** trên khung capture (preview + sync)
**Vị trí:** `process_loop()` dòng 475 và `api_esp32_frame()` dòng 1208  
- `process_loop()` chạy `engine.process(frame, draw=True, track=True)` liên tục cho preview.
- Khi ESP32 POST `capture=1`, `api_esp32_frame()` **lại chạy `engine.process(img, draw=False, track=False)` trên cùng khung**.
- → **~2× CPU** trong 15s quét.
**Khắc phục:** Dùng kết quả từ `process_loop` (cached trong `output["results"]`) cho capture thay vì infer lại. Chỉ infer lại khi `sync=1` (yêu cầu realtime).

---

#### 12. Schema DB **thiếu indexes** trên các cột truy vấn thường xuyên
**Vị trí:** `database.py` `init_db()` — không có `CREATE INDEX`  
**Cần index:**
| Bảng | Cột | Lý do |
|------|-----|-------|
| `attendance` | `day` | `list_classes`, báo cáo tháng, `attendance_summary` |
| `students` | `class_name` | `list_students(class_name=...)`, `_students_with_attendance` |
| `absences` | `day` | Tra cứu nghỉ theo ngày |
| `recognition_log` | `seen_at` | Log theo thời gian, dọn dẹp cũ |
| `teacher_classes` | `teacher_id` | `teacher_class_names()` (đã có PK composite nhưng query đơn lẻ teacher_id) |

---

### 🟡 MEDIUM — Maintainability, Firmware, Tooling

#### 13. `firmware_esp32display/esp32cyd/esp32cyd.ino:54–55` & `esp32lcd/esp32lcd.ino:43–44` — **Hardcoded WiFi credentials**
```cpp
#define WIFI_SSID       "Test"
#define WIFI_PASS       "88888888"
```
- Camera firmware dùng NVS setup (đúng), nhưng **display firmware nạp cứng**.
- Triển khai thực tế phải sửa code → rebuild → flash.
**Khắc phục:** Dùng `Preferences`/`NVS` như camera; hoặc captive portal config (đã có sẵn infra discovery).

---

#### 14. `test_api.py:328–347` — **Mutation `.env` không có `try/finally` restore**
- Test ghi `STREAM_URL`, `MATCH_THRESHOLD` vào `.env` thật (dòng 328–333, 338–347).
- Khôi phục ở dòng 347, 401 — **nếu test crash giữa chừng → `.env` bị thay đổi vĩnh viễn**.
- Import `server` trong test (dòng 435–436) **seed tài khoản + load engine** trong process test → side effects.
**Khắc phục:** 
- Wrap config changes trong `try/finally` hoặc context manager.
- Test portal/api nên dùng `pytest` fixtures với temp `.env` / temp DB (như `test_db.py`, `test_engine.py` làm).

---

#### 15. `face_engine.py:1298` — **Sample index từ file count → overwrite khi có gap**
**Vị trí:** `face_engine.py` method `register_faces()` dòng 1298  
```python
idx = len(list(folder.glob("*.jpg"))) // (2 if flip else 1)
```
- `clean_gallery.py --apply` di chuyển cặp ảnh xấu sang `_bad/` → folder còn 4 file → `idx = 2`.
- Register lại → ghi đè `002.jpg` (đã có) → **mất mẫu cũ**.
**Khắc phục:** Tìm max index hiện có: `max([int(f.stem[:3]) for f in folder.glob("*.jpg")] or [-1]) + 1`.

---

#### 16. `server.py:63–115` — `SECRET_KEY` sinh tự động nhưng **không set `SESSION_COOKIE_SECURE=True`**
- Chạy HTTP (không TLS) → cookie không `Secure` (đúng), nhưng production behind reverse proxy HTTPS cần set `True`.
- `SESSION_COOKIE_SAMESITE="Lax"` — OK cho same-site, nhưng cross-port (5000↔5001) cookie chia sẻ → CSRF risk nếu có form POST cross-port.
**Khắc phục:** Doc cấu hình `SESSION_COOKIE_SECURE` qua `.env`; cân nhắc `SameSite=None; Secure` cho cross-port.

---

#### 17. `grab_live.py:8` — Gọi `/video_feed` **không có developer auth** → 401
```python
with requests.get("http://127.0.0.1:5001/video_feed", ...)
```
- `/video_feed` gate `_cam_gate()` yêu cầu developer session (dòng 654–663).
- Script này chỉ dùng dev debug → nên dùng `/api/frame.jpg` (public) hoặc truyền token.

---

#### 18. `database.py:573–594` — `list_classes()` N+1 subquery (mỗi lớp 1 subquery)
- Tương tự finding #10 nhưng ở mức class. Với 50 lớp → 50 subquery.
**Khắc phục:** 1 query JOIN + window function hoặc 2 query + merge in Python.

---

#### 19. `static/style.css` — **Font-weight numeric (700, 800) thay vì keyword** (`bold`, `bolder`)
- Không sai chức năng nhưng giảm readability; variable font `Be Vietnam Pro` có thể không map đúng 800.
**Khắc phục:** Dùng `font-weight: bold` / `bolder` hoặc CSS custom property `--fw-bold: 700`.

---

#### 20. `templates/portal.html` — **Inline JavaScript ~1300 dòng** (không module, khó test)
- Logic permission, modal, API call, render table trộn lẫn trong 1 file.
- Không có CSP nonce → XSS risk nếu user input không escape (đã có `esc()` nhưng manual).
**Khắc phục:** Tách ra file `.js` static, dùng ES module, build step (vite/esbuild) hoặc ít nhất split `<script src="/static/portal.js">`.

---

### 🟢 LOW — Code style, Docs, Monitoring

#### 21. `face_engine.py:166` — `urllib.request.urlretrieve` **không verify checksum/hash model**
- Tải model từ GitHub raw → supply chain risk (MITM, repo compromised).
**Khắc phục:** Commit hash/file size kiểm tra; hoặc vendor model trong repo release.

#### 22. `server.py:134` — `LOG_INTERVAL = 8.0` (giây) nhưng **chỉ dùng cho recognition_log cleanup** (dòng 503–505)
- Docs README dòng 121 ghi "khoảng chờ tối thiểu giữa 2 lần ghi nhật ký cùng một người" — **không khớp code**.
- Thực tế `add_log()` ghi **mọi lần nhận diện** (recognition_log), `LOG_INTERVAL` chỉ dùng để xoá log cũ.
**Khắc phục:** Đổi tên biến `RECOGNITION_LOG_RETENTION_DAYS` hoặc cập nhật docs.

#### 23. `server.py:773` — `jpeg_quality` config nhưng **`/api/frame.jpg` hardcode 92** (dòng 761)
- Preview dùng `SETTINGS["jpeg_quality"]` (mặc định 85), debug frame dùng 92.
**Khắc phục:** Dùng chung config.

#### 24. `face_engine.py:320–327` — **Haar cascade fallback tải từ GitHub raw** (tương tự #21)
- `cv2.data.haarcascades` thường có sẵn; fallback download không cần thiết, tăng complexity.

#### 25. Không có **health check endpoint** cho container/orchestration (`/healthz` trả 200 + DB ping).
- Hiện có `/api/ping` nhưng chỉ trả `{"ok":true,"pong":true}` — không check DB/engine.

#### 26. `start_server.bat:56` — `Get-CimInstance Win32_Process` **chậm** (~2–3s) trên Windows.
- Dùng `tasklist /FI "IMAGENAME eq python_srv.exe" /FO CSV` hoặc `psutil` nhanh hơn.

---

## KHUYẾN NGHỊ TRIỂN KHAI (IMPLEMENTATION ORDER)

| Ưu tiên | Finding | Loại fix | Ước lượng effort |
|---------|---------|----------|------------------|
| 1 | #1 `list_classes()` present count | Bug fix 1 dòng | 5 phút |
| 2 | #7 `request.app.logger` AttributeError | Bug fix 1 dòng | 5 phút |
| 3 | #8 Exception leak client | Security hardening | 10 phút |
| 4 | #2 Session cache invalidation | Auth fix | 30 phút |
| 5 | #3 Race condition scan_sessions | Concurrency fix | 1 giờ |
| 6 | #6 `/api/esp32/frame` auth | Security hardening | 1 giờ |
| 7 | #4 Login rate limit | Security hardening | 1 giờ |
| 8 | #5 Password min length + policy | Security hardening | 30 phút |
| 9 | #9 `retrain()` O(N) full reload | Perf refactor | 2–4 giờ |
| 10 | #10 N+1 `_students_with_attendance` | Perf fix | 30 phút |
| 11 | #11 Double inference capture | Perf fix | 30 phút |
| 12 | #12 Missing DB indexes | Schema migration | 15 phút |
| 13 | #13 Firmware hardcoded WiFi | Firmware config | 1 giờ |
| 14 | #14 `test_api.py` .env mutation | Test hygiene | 30 phút |
| 15 | #15 Sample index overwrite | Bug fix | 15 phút |
| 16+ | Các finding MEDIUM/LOW còn lại | Tech debt | Theo sprint |

---

## KHỞI CHẠY TEST OFFLINE (KHÔNG CẦN SERVER)

```bash
# Chỉ test DB & Engine (không đụng .env, không cần camera/server)
python test_db.py      # => TAT CA PASS (đã chạy)
python test_engine.py  # => 57 PASS / 0 FAIL (đã chạy)
```

> **Lưu ý:** `test_portal.py` và `test_api.py` yêu cầu server đang chạy (`python server.py`) và **sẽ mutate `.env`** — chỉ chạy khi đã backup `.env` hoặc trong container isolate.

---

## FILES ĐÃ XEM XÉT (CHECKLIST)

- [x] `server.py` (2037 dòng) — dual Flask apps, capture/preview, scan-session, config, auth routes, error handler
- [x] `database.py` — schema/migrations, attendance/report queries, `list_classes()` bug, missing indexes
- [x] `auth.py` — session role/teacher-class caching, weak password policy, decorators
- [x] `face_engine.py` (1372 dòng) — gallery retrain, sample indexing, matching/tracking
- [x] `stream.py` — camera reader/reconnect/MJPEG lifecycle
- [x] `discovery.py` — UDP broadcast discovery
- [x] `templates/*.html` — base, landing, index, portal (inline JS)
- [x] `static/style.css`, `fonts.css` — UI styling
- [x] `firmware_esp32cam/firmware_esp32cam.ino` — button scan loop, 15s capture, inference load
- [x] `firmware_esp32cam/app_httpd.cpp` — `/result` endpoint for LCD
- [x] `firmware_esp32display/esp32lcd/esp32lcd.ino` — hardcoded WiFi, `/result` polling
- [x] `firmware_esp32display/esp32cyd/esp32cyd.ino` — hardcoded WiFi, MJPEG stream + `/result`
- [x] `test_db.py`, `test_engine.py` — offline tests (PASS)
- [x] `test_api.py`, `test_portal.py` — live API tests (.env mutation risk)
- [x] `tune_threshold.py`, `grab_live.py`, `probe_camera.py`, `clean_gallery.py` — tooling
- [x] `.env.example`, `README.md` — config docs
- [x] `start_server.bat`, `flash_*.bat` — deploy scripts

---

## GHI CHÚ KẾT THÚC

Dự án **chạy ổn định** cho quy mô lớp học thực tế (≤50 học sinh, 1–2 camera), tuy nhiên có **3 lỗi CRITICAL** ảnh hưởng trực tiếp độ chính xác điểm danh và phân quyền. Các vấn đề HIGH chủ yếu quanh bảo mật (rate limit, weak password, unauth ESP32 endpoint) và hiệu năng khi scale (retrain O(N), N+1 queries, double inference).

**Khuyến nghị ngay lập tức:** Fix #1, #7, #8 (5 phút), sau đó #2, #3, #6 (bảo mật core). Các finding MEDIUM/LOW xử lý theo sprint bảo trì.

---

*Báo cáo tạo tự động từ review read-only — không file nào trong repo bị thay đổi.*