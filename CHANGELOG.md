# Changelog (thay đổi trong đợt review này)

Các thay đổi sau được thực hiện khi review toàn bộ source. Có thể compile/đăng tải
trên ESP32 mà không cần Arduino IDE đầy đủ.

### Nền tảng (Python)

- `database.py`: Lược đồ được migration trước, rồi mới tạo indexes. Dùng bối cảnh tránh rò rỉ
  handle SQLite; ngày nghỉ được kiểm chứng đúng lịch (`YYYY-MM-DD`); `COUNT(DISTINCT)` cho
  sĩ số lớp; ghi lỗi duy nhất sau khi toàn bộ payload hợp lệ.
- `auth.py`: Phiên không chỉ đọc cookie — kiểm tra DB; nếu tài khoản bị xóa/thay đổi
  vai trò thì phiên bị hủy ngay (401 JSON/API, 403 nếu đã đăng nhập sai quyền).
- `server.py`: `startup` áp dụng `track_smooth`/`track_backend`; `/healthz` công khai
  và báo chính xác; `/api/config` xác thực toàn bộ trước khi thay đổi, từ chối số không
  hữu hạn/vượt phạm vi, `track_confirm` nguyên, `track_backend` định nghĩa, ghi `.env`
  nguyên tử, bảo vệ bằng lock; học sinh điều khiển theo lớp đã gán.
- `stream.py`: Mỗi lần đổi nguồn có event dừng riêng, reader bị chặn không thể sống
  lại và đăng ảnh cũ.
- `test_regressions.py`: 17 kiểm thử lùi (temporary DB/.env, không đụng dữ liệu thật
  hoặc server chạy): kích thước lớp theo 2 buổi, lịch học, ngày nghỉ, chỉ số tồn
  sau migration, hủy phiên, camera, cấu hình, API lớp giáo viên, toàn bộ tab render,
  capture không tái kết quả preview.
- `developer_client.py`, `grab_live.py`, `tune_threshold.py`: Kiểm tra xác thực
  developer cho script chẩn đoán; tránh ghi nhạy cảm.

### Firmware ESP32

- `esp32cam`: Khởi tạo `camera_config_t = {}`, để App config HTTP đã duy nhất, sửa HTML
  quét WiFi tránh lỗi gán thuộc tính.
- `esp32cyd`: Xóa dòng log lặp, đặt lại `haveSeq` khi đổi IP/cắt kết nối, khởi động UDP
  ngay sau WiFi.
- `esp32lcd`: `WiFi.setAutoReconnect`, đóng HTTP khi lưu IP mới, dùng phép so sánh dấu
  cho bộ đếm hiển thị, khai báo trước để không lỗi builds C++ (do mẫu).

Các firmware đã compile thành công bằng Arduino CLI mà không cần thiết bị thực.
