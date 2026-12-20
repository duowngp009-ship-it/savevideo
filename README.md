# VideoSave — tải video bằng URL

Dán link, chọn chất lượng, nhận file. Hỗ trợ **1800+ trang** nhờ yt-dlp:
YouTube, TikTok, Facebook, Instagram, X/Twitter, Bilibili, Vimeo, Twitch,
Reddit, SoundCloud, Dailymotion, các link `.mp4/.m3u8` trực tiếp…

## Cài đặt

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
# ffmpeg cần cho việc ghép video+audio và chuyển MP3
# macOS: brew install ffmpeg   |   Debian/Ubuntu: sudo apt install ffmpeg
./run.sh            # http://127.0.0.1:8000
./run.sh 9000       # đổi cổng
```

Mở `http://127.0.0.1:8000` bằng trình duyệt. Giao diện tiếng Việt, responsive.

## Cách dùng

1. Dán URL video vào ô nhập → **Phân tích**
2. Xem tiêu đề, thumbnail, thời lượng, danh sách định dạng (đã lọc trùng)
3. Bấm **Tải MP4 tốt nhất**, **Tải MP3 192kbps**, hoặc **Tải** ở từng dòng
4. Theo dõi thanh tiến độ (tốc độ, thời gian còn lại) → **Lưu** khi hoàn tất

File lưu ở `downloads/`, tự xoá sau **6 giờ** (hoặc khi bấm Huỷ/Xoá).

## API

| Method | Endpoint | Mô tả |
| --- | --- | --- |
| GET | `/api/health` | trạng thái + phiên bản yt-dlp |
| POST | `/api/analyze` | `{url}` → metadata + danh sách format |
| POST | `/api/download` | `{url, mode: video\|audio\|format, format_id}` → `task_id` |
| GET | `/api/progress/{id}` | tiến độ, tốc độ, ETA, lỗi |
| GET | `/api/file/{id}` | tải file (chỉ khi `status=done`) |
| GET | `/api/tasks` | 50 tác vụ gần nhất |
| DELETE | `/api/task/{id}` | huỷ / xoá tác vụ + file |

Ví dụ:

```bash
curl -s -X POST localhost:8000/api/analyze \
  -H 'Content-Type: application/json' \
  -d '{"url":"https://www.youtube.com/watch?v=jNQXAC9IVRw"}'

curl -s -X POST localhost:8000/api/download \
  -H 'Content-Type: application/json' \
  -d '{"url":"https://www.youtube.com/watch?v=jNQXAC9IVRw","mode":"video"}'
```

## Cấu hình (biến môi trường)

| Biến | Mặc định | Ý nghĩa |
| --- | --- | --- |
| `PORT` | `8000` | cổng lắng nghe |
| `HOST` | `127.0.0.1` | đặt `0.0.0.0` để truy cập trong LAN |
| `VIDEOSAVE_DIR` | `./downloads` | thư mục lưu file |
| `VIDEOSAVE_WORKERS` | `3` | số tải song song |
| `VIDEOSAVE_TTL` | `21600` | giây trước khi tự xoá file |
| `VIDEOSAVE_MAX_TASKS` | `200` | số tác vụ giữ trong bộ nhớ |
| `VIDEOSAVE_COOKIES` | — | đường dẫn `cookies.txt` (Netscape) cho trang cần đăng nhập |
| `VIDEOSAVE_PROXY` | — | proxy cho yt-dlp |
| `VIDEOSAVE_ALLOW_PRIVATE` | `0` | `1` = cho phép URL nội bộ (mặc định chặn SSRF) |
| `VIDEOSAVE_MAX_DURATION` | `0` | giới hạn độ dài video (giây), `0` = không giới hạn |

Trang cần đăng nhập (Vimeo private, Facebook private, Instagram…) → xuất cookies
từ trình duyệt rồi trỏ `VIDEOSAVE_COOKIES`.

## Kiểm thử

```bash
python3 -m pytest tests/ -q
```

23 test: chuẩn hoá URL, chặn SSRF, lọc/khử trùng format, API (analyze/download/
progress/file/delete), engine tải với yt-dlp giả, huỷ giữa chừng.

## Cấu trúc

```
videosave/
├── app.py              FastAPI + yt-dlp engine
├── static/index.html   giao diện (1 file, không phụ thuộc CDN)
├── tests/test_app.py   23 test
├── requirements.txt
├── run.sh
└── downloads/          file tải về (tự dọn)
```
