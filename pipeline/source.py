"""Получение исходного видео: загруженный файл, Google Drive или YouTube. И ffprobe."""

import json
import os
import re
import subprocess

DRIVE_RE = [
    re.compile(r"drive\.google\.com/file/d/([A-Za-z0-9_-]{10,})"),
    re.compile(r"drive\.google\.com/(?:open|uc)\?(?:.*&)?id=([A-Za-z0-9_-]{10,})"),
    re.compile(r"docs\.google\.com/uc\?(?:.*&)?id=([A-Za-z0-9_-]{10,})"),
]
YOUTUBE_RE = re.compile(r"(?:youtube\.com/(?:watch\?(?:.*&)?v=|shorts/|live/|embed/)|youtu\.be/)([A-Za-z0-9_-]{11})")


class SourceError(Exception):
    """Ошибка, которую можно показать пользователю. code — ключ текста в i18n или готовая фраза."""


def drive_file_id(url: str):
    for rx in DRIVE_RE:
        m = rx.search(url or "")
        if m:
            return m.group(1)
    return None


def youtube_id(url: str):
    m = YOUTUBE_RE.search(url or "")
    return m.group(1) if m else None


def download_drive(url: str, out_path: str) -> str:
    import gdown
    file_id = drive_file_id(url)
    if not file_id:
        raise SourceError("err_drive_link")
    try:
        path = gdown.download(id=file_id, output=out_path, quiet=True, fuzzy=True)
    except Exception as e:  # gdown бросает разные исключения: нет доступа, превышена квота и т.д.
        raise SourceError(f"Google Drive: {str(e)[:200]}") from e
    if not path or not os.path.exists(out_path) or os.path.getsize(out_path) < 1024:
        raise SourceError("Google Drive: файл недоступен. Откройте доступ «Все, у кого есть ссылка».")
    return out_path


def download_youtube(url: str, out_path: str) -> str:
    """YouTube блокирует скачивание с серверов дата-центров — нужен YTDLP_PROXY (residential)."""
    try:
        import yt_dlp
    except ImportError as e:
        raise SourceError("YouTube пока недоступен") from e
    if not youtube_id(url):
        raise SourceError("err_youtube_link")
    opts = {"outtmpl": out_path, "format": "bv*[height<=1080][ext=mp4]+ba[ext=m4a]/b[height<=1080]/b",
            "merge_output_format": "mp4", "quiet": True, "noplaylist": True}
    if os.getenv("YTDLP_PROXY"):
        opts["proxy"] = os.getenv("YTDLP_PROXY")
    if os.getenv("YTDLP_COOKIES"):
        opts["cookiefile"] = os.getenv("YTDLP_COOKIES")
    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            ydl.download([url])
    except Exception as e:
        raise SourceError(f"YouTube: {str(e)[:200]}") from e
    if not os.path.exists(out_path):
        raise SourceError("YouTube: не удалось скачать видео")
    return out_path


def probe(path: str) -> dict:
    """Длительность, размеры кадра и есть ли звук."""
    res = subprocess.run(["ffprobe", "-v", "error", "-print_format", "json", "-show_format", "-show_streams", path],
                         capture_output=True, text=True, timeout=120)
    if res.returncode != 0:
        raise SourceError("Файл не похож на видео")
    data = json.loads(res.stdout or "{}")
    video = next((s for s in data.get("streams", []) if s.get("codec_type") == "video"), None)
    audio = next((s for s in data.get("streams", []) if s.get("codec_type") == "audio"), None)
    if not video:
        raise SourceError("В файле нет видео")
    duration = float(data.get("format", {}).get("duration") or video.get("duration") or 0)
    w, h = int(video.get("width") or 0), int(video.get("height") or 0)
    rotate = 0
    for sd in video.get("side_data_list", []) or []:
        if "rotation" in sd:
            rotate = abs(int(float(sd["rotation"])))
    if rotate in (90, 270):
        w, h = h, w
    try:
        num, den = (video.get("avg_frame_rate") or video.get("r_frame_rate") or "30/1").split("/")
        fps = float(num) / float(den or 1)
    except (ValueError, ZeroDivisionError):
        fps = 30.0
    hdr = video.get("color_transfer") in ("smpte2084", "arib-std-b67")  # HDR (iPhone/Android): без перевода — серо
    return {"duration": duration, "width": w, "height": h, "has_audio": audio is not None, "hdr": hdr,
            "fps": round(fps, 2)}
