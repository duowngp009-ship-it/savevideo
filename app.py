#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
VideoSave — dán URL, tải video từ hơn 1800 trang web.

Backend: FastAPI + yt-dlp + ffmpeg
Chạy:   python3 app.py  (hoặc uvicorn app:app --host 0.0.0.0 --port 8000)

API:
  GET  /                      giao diện web
  GET  /api/health            kiểm tra dịch vụ
  POST /api/analyze           {url} -> tiêu đề, thumbnail, danh sách định dạng
  POST /api/download          {url, mode: video|audio|format, format_id} -> task_id
  GET  /api/progress/{id}     tiến độ (poll 0.5s)
  GET  /api/file/{id}         tải file đã xong
  GET  /api/tasks             danh sách task gần đây
  DELETE /api/task/{id}       xoá task + file
"""

from __future__ import annotations

import ipaddress
import os
import re
import socket
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Dict, List, Optional
from urllib.parse import urlparse

import yt_dlp
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

BASE_DIR = Path(__file__).resolve().parent
STATIC_DIR = BASE_DIR / "static"
DOWNLOAD_DIR = Path(os.environ.get("VIDEOSAVE_DIR", str(BASE_DIR / "downloads")))
DOWNLOAD_DIR.mkdir(parents=True, exist_ok=True)

MAX_WORKERS = int(os.environ.get("VIDEOSAVE_WORKERS", "3"))
MAX_TASKS = int(os.environ.get("VIDEOSAVE_MAX_TASKS", "200"))
TASK_TTL = int(os.environ.get("VIDEOSAVE_TTL", str(6 * 3600)))       # 6 giờ
ALLOW_PRIVATE = os.environ.get("VIDEOSAVE_ALLOW_PRIVATE", "0") == "1"
MAX_DURATION = int(os.environ.get("VIDEOSAVE_MAX_DURATION", "0"))    # 0 = không giới hạn

LOCK = threading.RLock()
TASKS: Dict[str, Dict[str, Any]] = {}
EXECUTOR = ThreadPoolExecutor(max_workers=MAX_WORKERS, thread_name_prefix="videosave")


class DownloadCancelled(Exception):
    """Người dùng huỷ tải."""


class AnalyzeRequest(BaseModel):
    url: str = Field(..., min_length=4, max_length=4096)


class DownloadRequest(BaseModel):
    url: str = Field(..., min_length=4, max_length=4096)
    mode: str = Field("video", pattern="^(video|audio|format)$")
    format_id: Optional[str] = Field(None, max_length=64)


# ---------------------------------------------------------------- URL handling


def normalize_url(raw: str) -> str:
    """Chuẩn hoá URL, thêm https:// nếu thiếu, chặn scheme lạ."""
    url = (raw or "").strip()
    if not url:
        raise HTTPException(400, "URL trống")
    if len(url) > 4096:
        raise HTTPException(400, "URL quá dài")
    if re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*:", url) and not re.match(r"^https?://", url, re.I):
        raise HTTPException(400, "Chỉ hỗ trợ http/https")
    if not re.match(r"^https?://", url, re.I):
        url = "https://" + url
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https"):
        raise HTTPException(400, "Chỉ hỗ trợ http/https")
    if not parsed.hostname:
        raise HTTPException(400, "URL không hợp lệ")
    return url


def ensure_public_host(host: str) -> None:
    """Chặn SSRF: không cho trỏ vào loopback / mạng nội bộ."""
    if ALLOW_PRIVATE:
        return
    try:
        infos = socket.getaddrinfo(host, None)
    except socket.gaierror:
        raise HTTPException(400, "Không phân giải được tên miền")
    for info in infos:
        ip = ipaddress.ip_address(info[4][0])
        if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved:
            raise HTTPException(400, "Không hỗ trợ địa chỉ nội bộ")


def safe_filename(name: str, fallback: str = "video") -> str:
    name = (name or "").strip()
    name = re.sub(r'[\\/:*?"<>|\x00-\x1f]', "_", name)
    name = re.sub(r"\s+", " ", name).strip(" .")
    if not name:
        name = fallback
    return name[:120]


def human_size(num: Optional[int]) -> str:
    if not num:
        return ""
    units = ["B", "KB", "MB", "GB", "TB"]
    size = float(num)
    for unit in units:
        if size < 1024 or unit == units[-1]:
            return ("%.1f %s" % (size, unit)) if unit != "B" else ("%d B" % size)
        size /= 1024
    return ""


# ---------------------------------------------------------------- yt-dlp helpers


def base_opts() -> Dict[str, Any]:
    opts: Dict[str, Any] = {
        "quiet": True,
        "no_warnings": True,
        "noplaylist": True,
        "nocheckcertificate": True,
        "geo_bypass": True,
        "retries": 3,
        "fragment_retries": 3,
        "concurrent_fragment_downloads": 4,
        "socket_timeout": 30,
        "ignoreerrors": False,
    }
    cookies = os.environ.get("VIDEOSAVE_COOKIES")
    if cookies and Path(cookies).is_file():
        opts["cookiefile"] = cookies
    proxy = os.environ.get("VIDEOSAVE_PROXY")
    if proxy:
        opts["proxy"] = proxy
    return opts


def extract_info(url: str) -> Dict[str, Any]:
    opts = base_opts()
    opts.update({"skip_download": True, "extract_flat": False})
    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(url, download=False)
    except yt_dlp.utils.DownloadError as exc:
        raise HTTPException(422, "Không đọc được video: %s" % _short_error(str(exc)))
    except Exception as exc:  # pragma: no cover - phòng thủ
        raise HTTPException(500, "Lỗi phân tích: %s" % _short_error(str(exc)))
    if not isinstance(info, dict):
        raise HTTPException(422, "Trang này không trả về thông tin video")
    if info.get("_type") == "playlist":
        entries = [e for e in (info.get("entries") or []) if e]
        if not entries:
            raise HTTPException(422, "Playlist rỗng")
        info = entries[0]
    return info


def _short_error(msg: str) -> str:
    msg = msg.replace("ERROR: ", "").strip()
    msg = re.sub(r"\x1b\[[0-9;]*m", "", msg)
    return msg[:300]


def format_label(f: Dict[str, Any]) -> str:
    height = f.get("height")
    if height:
        label = "%dp" % height
    elif f.get("vcodec") in (None, "none"):
        label = "Audio"
    else:
        label = f.get("format_note") or f.get("resolution") or "Video"
    ext = f.get("ext") or "?"
    bits = [label, ext.upper()]
    if f.get("fps") and height and height >= 720:
        bits.append("%sfps" % int(f["fps"]))
    return " · ".join(bits)


def build_format_list(info: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Lọc & sắp xếp định dạng video có thể tải trực tiếp."""
    rows: List[Dict[str, Any]] = []
    seen = set()
    best_by_key: Dict[tuple, Dict[str, Any]] = {}
    for f in info.get("formats") or []:
        fid = f.get("format_id")
        if not fid or fid in seen:
            continue
        vcodec = f.get("vcodec") or "none"
        acodec = f.get("acodec") or "none"
        if vcodec == "none" and acodec == "none":
            continue
        if vcodec == "none":
            continue  # audio-only hiển thị ở nút MP3 riêng
        if f.get("protocol") in ("m3u8", "m3u8_native", "http_dash_segments") and not f.get("url"):
            continue
        size = f.get("filesize") or f.get("filesize_approx")
        if size and size > 8 * 1024 ** 3:
            continue
        seen.add(fid)
        row = {
            "format_id": fid,
            "label": format_label(f),
            "ext": f.get("ext") or "mp4",
            "height": f.get("height") or 0,
            "fps": f.get("fps") or 0,
            "filesize": size or 0,
            "has_audio": acodec != "none",
            "vcodec": vcodec,
            "acodec": acodec,
        }
        # Cùng độ phân giải/định dạng: chỉ giữ bản có dung lượng lớn nhất (bitrate cao nhất)
        key = (row["height"], row["ext"], row["has_audio"])
        old = best_by_key.get(key)
        if old is None or row["filesize"] > old["filesize"]:
            best_by_key[key] = row

    rows = list(best_by_key.values())
    rows.sort(key=lambda r: (r["height"], r["filesize"]), reverse=True)
    # Giữ tối đa 12 dòng: bản có audio trước, rồi bản video-only
    with_audio = [r for r in rows if r["has_audio"]][:8]
    video_only = [r for r in rows if not r["has_audio"]][:4]
    return with_audio + video_only


def analyze_payload(info: Dict[str, Any], url: str) -> Dict[str, Any]:
    formats = build_format_list(info)
    if not formats and info.get("url"):
        # Liên kết trực tiếp (generic extractor): không có danh sách format
        ext = info.get("ext") or "mp4"
        formats = [{
            "format_id": None,
            "label": "Bản gốc · %s" % ext.upper(),
            "ext": ext,
            "height": info.get("height") or 0,
            "fps": info.get("fps") or 0,
            "filesize": info.get("filesize") or 0,
            "has_audio": True,
            "vcodec": info.get("vcodec") or "unknown",
            "acodec": info.get("acodec") or "unknown",
        }]
    best = formats[0] if formats else None
    return {
        "url": url,
        "id": info.get("id") or "",
        "title": info.get("title") or "Video",
        "thumbnail": info.get("thumbnail") or "",
        "duration": info.get("duration") or 0,
        "uploader": info.get("uploader") or info.get("channel") or "",
        "webpage_url": info.get("webpage_url") or url,
        "extractor": info.get("extractor_key") or "",
        "best": best,
        "formats": formats,
    }


def pick_format(mode: str, format_id: Optional[str], info: Dict[str, Any]) -> str:
    if mode == "audio":
        return "bestaudio/best"
    if mode == "format" and format_id:
        return "%s+bestaudio/best[height<=1080]/best" % format_id
    return "bv*[height<=1080]+ba/b[height<=1080]/bv*+ba/b"


# ---------------------------------------------------------------- task engine


def _now() -> float:
    return time.time()


def _new_task(url: str, mode: str, format_id: Optional[str]) -> str:
    with LOCK:
        if len(TASKS) >= MAX_TASKS:
            _cleanup_locked(force=True)
        task_id = uuid.uuid4().hex[:16]
        TASKS[task_id] = {
            "id": task_id,
            "url": url,
            "mode": mode,
            "format_id": format_id,
            "status": "queued",
            "phase": "Đang chờ",
            "progress": 0.0,
            "downloaded": 0,
            "total": 0,
            "speed": 0,
            "eta": None,
            "error": None,
            "title": "",
            "filename": None,
            "filesize": 0,
            "created": _now(),
            "finished_at": None,
            "cancelled": False,
        }
        return task_id


def _task_snapshot(task_id: str) -> Dict[str, Any]:
    with LOCK:
        t = TASKS.get(task_id)
        if not t:
            raise HTTPException(404, "Không tìm thấy tác vụ")
        return dict(t)


def _update(task_id: str, **kw: Any) -> None:
    with LOCK:
        if task_id in TASKS:
            TASKS[task_id].update(kw)


def _find_output(task_id: str) -> Optional[Path]:
    candidates = [
        p for p in DOWNLOAD_DIR.glob("%s.*" % task_id)
        if p.is_file() and not p.name.endswith((".part", ".ytdl", ".temp"))
    ]
    if not candidates:
        return None
    return max(candidates, key=lambda p: p.stat().st_size)


def _cleanup_locked(force: bool = False) -> None:
    now = _now()
    expired = []
    for tid, t in TASKS.items():
        if t["status"] in ("queued", "downloading", "processing"):
            continue
        age = now - (t.get("finished_at") or t["created"])
        if force or age > TASK_TTL:
            expired.append(tid)
    for tid in expired:
        TASKS.pop(tid, None)
        for p in DOWNLOAD_DIR.glob("%s.*" % tid):
            try:
                p.unlink()
            except OSError:
                pass


def _cleanup_loop() -> None:
    while True:
        time.sleep(600)
        with LOCK:
            _cleanup_locked()


def _progress_hook(task_id: str):
    def hook(d: Dict[str, Any]) -> None:
        with LOCK:
            t = TASKS.get(task_id)
            if not t:
                return
            if t.get("cancelled"):
                raise DownloadCancelled()
            if d.get("status") == "downloading":
                total = d.get("total_bytes") or d.get("total_bytes_estimate") or 0
                done = d.get("downloaded_bytes") or 0
                pct = (done / total * 100.0) if total else 0.0
                t.update({
                    "status": "downloading",
                    "phase": "Đang tải",
                    "downloaded": done,
                    "total": total,
                    "progress": round(min(pct, 100.0), 2),
                    "speed": d.get("speed") or 0,
                    "eta": d.get("eta"),
                })
            elif d.get("status") == "finished":
                t.update({
                    "status": "processing",
                    "phase": "Đang ghép file / chuyển định dạng",
                    "progress": 100.0,
                })
    return hook


def _run_download(task_id: str) -> None:
    with LOCK:
        task = dict(TASKS.get(task_id) or {})
    if not task:
        return

    opts = base_opts()
    fmt = pick_format(task["mode"], task["format_id"], {})
    opts.update({
        "format": fmt,
        "outtmpl": str(DOWNLOAD_DIR / ("%s.%%(ext)s" % task_id)),
        "progress_hooks": [_progress_hook(task_id)],
        "merge_output_format": "mp4",
        "overwrites": True,
        "continuedl": True,
    })
    if task["mode"] == "audio":
        opts["postprocessors"] = [{
            "key": "FFmpegExtractAudio",
            "preferredcodec": "mp3",
            "preferredquality": "192",
        }]
        opts["format"] = "bestaudio/best"

    try:
        _update(task_id, status="downloading", phase="Bắt đầu tải")
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(task["url"], download=True)
        if isinstance(info, dict) and info.get("_type") == "playlist":
            entries = [e for e in (info.get("entries") or []) if e]
            if entries:
                info = entries[0]
        out = _find_output(task_id)
        if out is None:
            raise RuntimeError("Không thấy file sau khi tải")
        title = (info or {}).get("title") or out.stem
        ext = out.suffix.lstrip(".") or "mp4"
        size = out.stat().st_size
        with LOCK:
            t = TASKS.get(task_id)
            if not t:
                return
            t.update({
                "status": "done",
                "phase": "Hoàn tất",
                "progress": 100.0,
                "title": title,
                "filename": out.name,
                "download_name": "%s.%s" % (safe_filename(title), ext),
                "filesize": size,
                "speed": 0,
                "eta": 0,
                "finished_at": _now(),
            })
    except DownloadCancelled:
        _update(task_id, status="error", phase="Đã huỷ", error="Đã huỷ tải",
                finished_at=_now())
        for p in DOWNLOAD_DIR.glob("%s.*" % task_id):
            try:
                p.unlink()
            except OSError:
                pass
    except Exception as exc:  # noqa: BLE001
        _update(task_id, status="error", phase="Lỗi",
                error=_short_error(str(exc)), finished_at=_now())


# ---------------------------------------------------------------- FastAPI app


app = FastAPI(title="VideoSave", version="1.0.0")
if STATIC_DIR.is_dir():
    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

threading.Thread(target=_cleanup_loop, daemon=True).start()


@app.get("/", response_class=HTMLResponse)
def index() -> HTMLResponse:
    page = STATIC_DIR / "index.html"
    if not page.is_file():
        return HTMLResponse("<h1>VideoSave</h1><p>Thiếu static/index.html</p>", status_code=500)
    return HTMLResponse(page.read_text(encoding="utf-8"))


@app.get("/api/health")
def health() -> Dict[str, Any]:
    with LOCK:
        active = sum(1 for t in TASKS.values()
                     if t["status"] in ("queued", "downloading", "processing"))
    return {
        "ok": True,
        "ytdlp": yt_dlp.version.__version__,
        "active_tasks": active,
        "max_workers": MAX_WORKERS,
    }


@app.post("/api/analyze")
def analyze(req: AnalyzeRequest) -> Dict[str, Any]:
    url = normalize_url(req.url)
    ensure_public_host(urlparse(url).hostname or "")
    info = extract_info(url)
    if MAX_DURATION and (info.get("duration") or 0) > MAX_DURATION:
        raise HTTPException(422, "Video dài hơn giới hạn cho phép")
    return analyze_payload(info, url)


@app.post("/api/download")
def start_download(req: DownloadRequest) -> Dict[str, Any]:
    url = normalize_url(req.url)
    ensure_public_host(urlparse(url).hostname or "")
    if req.mode == "format" and not req.format_id:
        raise HTTPException(400, "Thiếu format_id")
    task_id = _new_task(url, req.mode, req.format_id if req.mode == "format" else None)
    EXECUTOR.submit(_run_download, task_id)
    return {"task_id": task_id, "status": "queued"}


@app.get("/api/progress/{task_id}")
def progress(task_id: str) -> Dict[str, Any]:
    return _task_snapshot(task_id)


@app.get("/api/tasks")
def list_tasks() -> Dict[str, Any]:
    with LOCK:
        items = sorted(TASKS.values(), key=lambda t: t["created"], reverse=True)[:50]
        return {"tasks": [dict(t) for t in items]}


@app.get("/api/file/{task_id}")
def get_file(task_id: str):
    t = _task_snapshot(task_id)
    if t["status"] != "done" or not t.get("filename"):
        raise HTTPException(409, "Tác vụ chưa hoàn tất")
    path = DOWNLOAD_DIR / t["filename"]
    if not path.is_file():
        raise HTTPException(404, "File đã bị xoá")
    name = t.get("download_name") or path.name
    return FileResponse(
        path,
        media_type="application/octet-stream",
        filename=name,
        headers={"Cache-Control": "no-store"},
    )


@app.delete("/api/task/{task_id}")
def delete_task(task_id: str) -> Dict[str, Any]:
    with LOCK:
        t = TASKS.get(task_id)
        if not t:
            raise HTTPException(404, "Không tìm thấy tác vụ")
        if t["status"] in ("queued", "downloading", "processing"):
            # đang chạy: đánh dấu huỷ, hook tiến độ sẽ ném DownloadCancelled
            t["cancelled"] = True
            t["phase"] = "Đang huỷ"
            return {"ok": True, "cancelling": True}
        TASKS.pop(task_id, None)
    for p in DOWNLOAD_DIR.glob("%s.*" % task_id):
        try:
            p.unlink()
        except OSError:
            pass
    return {"ok": True}


@app.get("/api/stats")
def stats(request: Request) -> Dict[str, Any]:
    with LOCK:
        return {
            "tasks": len(TASKS),
            "done": sum(1 for t in TASKS.values() if t["status"] == "done"),
            "total_bytes": sum(t.get("filesize") or 0 for t in TASKS.values()),
            "client": request.client.host if request.client else "",
        }


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host=os.environ.get("HOST", "127.0.0.1"),
                port=int(os.environ.get("PORT", "8000")), log_level="info")