"""Автопубликация в YouTube Shorts и TikTok: OAuth-подключение аккаунта и загрузка готового клипа.

YouTube: OAuth Google (scope youtube.upload) → resumable upload в YouTube Data API v3. Вертикальное видео
до 3 минут YouTube сам показывает как Shorts; в название добавляем #Shorts.
TikTok: Login Kit + Content Posting API (FILE_UPLOAD, кусками) → статус публикации проверяем отдельно.
До аудита приложения TikTok разрешает только приватные посты (SELF_ONLY) — выбираем доступный уровень сам.
"""

import os
import urllib.parse
from datetime import timedelta

import requests

import config
from models import utcnow

PLATFORMS = ("youtube", "tiktok")
YT_SCOPES = "https://www.googleapis.com/auth/youtube.upload https://www.googleapis.com/auth/youtube.readonly"
TT_API = "https://open.tiktokapis.com/v2"


class SocialError(Exception):
    pass


def configured(platform: str) -> bool:
    if platform == "youtube":
        return bool(config.YT_CLIENT_ID and config.YT_CLIENT_SECRET)
    if platform == "tiktok":
        return bool(config.TIKTOK_CLIENT_KEY and config.TIKTOK_CLIENT_SECRET)
    return False


def redirect_uri(platform: str) -> str:
    return f"{config.BASE_URL}/connect/{platform}/callback"


def auth_url(platform: str, state: str) -> str:
    if platform == "youtube":
        q = {"client_id": config.YT_CLIENT_ID, "redirect_uri": redirect_uri("youtube"), "response_type": "code",
             "scope": YT_SCOPES, "access_type": "offline", "prompt": "consent", "state": state,
             "include_granted_scopes": "true"}
        return "https://accounts.google.com/o/oauth2/v2/auth?" + urllib.parse.urlencode(q)
    q = {"client_key": config.TIKTOK_CLIENT_KEY, "redirect_uri": redirect_uri("tiktok"), "response_type": "code",
         "scope": "user.info.basic,video.publish", "state": state}
    return "https://www.tiktok.com/v2/auth/authorize/?" + urllib.parse.urlencode(q)


def _json(r, who):
    try:
        data = r.json()
    except ValueError:
        raise SocialError(f"{who} {r.status_code}: {r.text[:200]}")
    err = data.get("error")
    if r.status_code >= 400 or (isinstance(err, dict) and err.get("code") not in (None, "ok")) or (
            isinstance(err, str) and err):
        msg = (err.get("message") if isinstance(err, dict) else data.get("error_description") or err) or r.text[:200]
        raise SocialError(f"{who}: {msg}"[:300])
    return data


def _expires(sec):
    return utcnow() + timedelta(seconds=int(sec or 3600) - 120)


# ---------- подключение ----------
def exchange_code(platform: str, code: str) -> dict:
    """{account_id, username, access_token, refresh_token, expires_at}"""
    if platform == "youtube":
        tok = _json(requests.post("https://oauth2.googleapis.com/token", timeout=30, data={
            "code": code, "client_id": config.YT_CLIENT_ID, "client_secret": config.YT_CLIENT_SECRET,
            "redirect_uri": redirect_uri("youtube"), "grant_type": "authorization_code"}), "Google")
        me = _json(requests.get("https://www.googleapis.com/youtube/v3/channels", timeout=30,
                                params={"part": "snippet", "mine": "true"},
                                headers={"Authorization": f"Bearer {tok['access_token']}"}), "YouTube")
        items = me.get("items") or []
        if not items:
            raise SocialError("YouTube: у этого Google-аккаунта нет канала")
        return {"account_id": items[0]["id"], "username": items[0]["snippet"].get("title", ""),
                "access_token": tok["access_token"], "refresh_token": tok.get("refresh_token", ""),
                "expires_at": _expires(tok.get("expires_in"))}
    tok = _json(requests.post(f"{TT_API}/oauth/token/", timeout=30, data={
        "client_key": config.TIKTOK_CLIENT_KEY, "client_secret": config.TIKTOK_CLIENT_SECRET, "code": code,
        "grant_type": "authorization_code", "redirect_uri": redirect_uri("tiktok")},
        headers={"Content-Type": "application/x-www-form-urlencoded"}), "TikTok")
    name = ""
    try:
        me = _json(requests.get(f"{TT_API}/user/info/", timeout=30, params={"fields": "open_id,display_name"},
                                headers={"Authorization": f"Bearer {tok['access_token']}"}), "TikTok")
        name = ((me.get("data") or {}).get("user") or {}).get("display_name", "")
    except (SocialError, requests.RequestException):
        pass
    return {"account_id": tok.get("open_id", ""), "username": name or "TikTok", "access_token": tok["access_token"],
            "refresh_token": tok.get("refresh_token", ""), "expires_at": _expires(tok.get("expires_in"))}


def ensure_token(acc) -> str:
    """Свежий access_token (обновляем по refresh_token за пару минут до истечения). Меняет acc — сохраните сессию."""
    if acc.access_token and acc.token_expires_at and acc.token_expires_at > utcnow():
        return acc.access_token
    if not acc.refresh_token:
        raise SocialError(f"{acc.platform}: подключите аккаунт заново")
    if acc.platform == "youtube":
        tok = _json(requests.post("https://oauth2.googleapis.com/token", timeout=30, data={
            "client_id": config.YT_CLIENT_ID, "client_secret": config.YT_CLIENT_SECRET,
            "refresh_token": acc.refresh_token, "grant_type": "refresh_token"}), "Google")
    else:
        tok = _json(requests.post(f"{TT_API}/oauth/token/", timeout=30, data={
            "client_key": config.TIKTOK_CLIENT_KEY, "client_secret": config.TIKTOK_CLIENT_SECRET,
            "refresh_token": acc.refresh_token, "grant_type": "refresh_token"},
            headers={"Content-Type": "application/x-www-form-urlencoded"}), "TikTok")
    acc.access_token = tok["access_token"]
    acc.refresh_token = tok.get("refresh_token") or acc.refresh_token
    acc.token_expires_at = _expires(tok.get("expires_in"))
    return acc.access_token


# ---------- публикация ----------
def split_caption(caption: str):
    """Подпись клипа → (первая строка, весь текст, хэштеги без #)."""
    text = (caption or "").strip()
    tags = [w.lstrip("#") for w in text.split() if w.startswith("#") and len(w) > 1]
    first = next((ln.strip() for ln in text.splitlines() if ln.strip() and not ln.strip().startswith("#")), "")
    return first, text, tags


def youtube_upload(token: str, path: str, title: str, caption: str) -> tuple[str, str]:
    """Загружаем клип как Shorts. Возвращает (video_id, ссылка)."""
    first, text, tags = split_caption(caption)
    name = (title or first or "Shorts").replace("<", "").replace(">", "").strip()
    name = (name[:90] + " #Shorts") if "#shorts" not in name.lower() else name[:100]
    meta = {"snippet": {"title": name[:100], "description": text.replace("<", "").replace(">", "")[:4900],
                        "tags": [t[:30] for t in tags][:15], "categoryId": "22"},
            "status": {"privacyStatus": config.YT_PRIVACY, "selfDeclaredMadeForKids": False}}
    size = os.path.getsize(path)
    r = requests.post("https://www.googleapis.com/upload/youtube/v3/videos", timeout=60, json=meta,
                      params={"uploadType": "resumable", "part": "snippet,status"},
                      headers={"Authorization": f"Bearer {token}", "X-Upload-Content-Type": "video/mp4",
                               "X-Upload-Content-Length": str(size)})
    if r.status_code >= 400 or not r.headers.get("Location"):
        _json(r, "YouTube")
        raise SocialError("YouTube: не дал адрес загрузки")
    with open(path, "rb") as f:
        up = requests.put(r.headers["Location"], data=f, timeout=900,
                          headers={"Content-Type": "video/mp4", "Content-Length": str(size)})
    vid = _json(up, "YouTube").get("id")
    if not vid:
        raise SocialError("YouTube: видео не загрузилось")
    return vid, f"https://youtube.com/shorts/{vid}"


TT_CHUNK = 10 * 1024 * 1024


def tiktok_upload(token: str, path: str, title: str, caption: str) -> str:
    """Отправляем клип в TikTok. Возвращает publish_id — статус проверяем через tiktok_status()."""
    auth = {"Authorization": f"Bearer {token}", "Content-Type": "application/json; charset=UTF-8"}
    info = _json(requests.post(f"{TT_API}/post/publish/creator_info/query/", headers=auth, timeout=30), "TikTok")
    opts = (info.get("data") or {}).get("privacy_level_options") or ["SELF_ONLY"]
    privacy = config.TIKTOK_PRIVACY if config.TIKTOK_PRIVACY in opts else opts[0]
    size = os.path.getsize(path)
    chunk = size if size <= TT_CHUNK else TT_CHUNK
    count = max(1, size // chunk) if size > TT_CHUNK else 1  # последний кусок TikTok разрешает делать больше
    _, text, _ = split_caption(caption)
    body = {"post_info": {"title": (text or title or "")[:2200], "privacy_level": privacy,
                          "disable_comment": False, "disable_duet": False, "disable_stitch": False},
            "source_info": {"source": "FILE_UPLOAD", "video_size": size, "chunk_size": chunk,
                            "total_chunk_count": count}}
    data = _json(requests.post(f"{TT_API}/post/publish/video/init/", headers=auth, json=body, timeout=30),
                 "TikTok").get("data") or {}
    url, pid = data.get("upload_url"), data.get("publish_id")
    if not url or not pid:
        raise SocialError("TikTok: не дал адрес загрузки")
    with open(path, "rb") as f:
        for i in range(count):
            start = i * chunk
            length = (size - start) if i == count - 1 else chunk
            f.seek(start)
            r = requests.put(url, data=f.read(length), timeout=600, headers={
                "Content-Type": "video/mp4", "Content-Length": str(length),
                "Content-Range": f"bytes {start}-{start + length - 1}/{size}"})
            if r.status_code not in (200, 201, 206):
                raise SocialError(f"TikTok upload {r.status_code}: {r.text[:200]}")
    return pid


def tiktok_status(token: str, publish_id: str) -> tuple[str, str]:
    """(PROCESSING_UPLOAD | PROCESSING_DOWNLOAD | SEND_TO_USER_INBOX | PUBLISH_COMPLETE | FAILED, причина/ссылка)"""
    data = _json(requests.post(f"{TT_API}/post/publish/status/fetch/", timeout=30, json={"publish_id": publish_id},
                               headers={"Authorization": f"Bearer {token}",
                                        "Content-Type": "application/json; charset=UTF-8"}), "TikTok").get("data") or {}
    ids = data.get("publicaly_available_post_id") or data.get("publicly_available_post_id") or []
    return data.get("status", ""), (data.get("fail_reason") or (str(ids[0]) if ids else ""))



def youtube_stats(token: str, ids: list) -> dict:
    """{video_id: {views, likes, comments}} — в том же формате, что статистика Reels."""
    data = _json(requests.get("https://www.googleapis.com/youtube/v3/videos", timeout=30,
                              params={"part": "statistics", "id": ",".join(ids[:50])},
                              headers={"Authorization": f"Bearer {token}"}), "YouTube")
    out = {}
    for it in data.get("items") or []:
        st = it.get("statistics") or {}
        out[it["id"]] = {"views": int(st.get("viewCount") or 0), "likes": int(st.get("likeCount") or 0),
                         "comments": int(st.get("commentCount") or 0)}
    return out
