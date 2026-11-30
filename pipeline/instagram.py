"""Instagram API with Instagram Login: подключение аккаунта и публикация Reels.

Публикация в два шага: создаём контейнер с video_url → ждём status_code=FINISHED → media_publish.
Видео Instagram скачивает сам по ссылке, поэтому ссылка должна быть публичной (временная ссылка на бакет).
"""

import urllib.parse
from datetime import timedelta

import requests

from config import BASE_URL, IG_API_VERSION, IG_APP_ID, IG_APP_SECRET, IG_SCOPES
from models import utcnow

GRAPH = f"https://graph.instagram.com/{IG_API_VERSION}"


class IGError(Exception):
    pass


def configured() -> bool:
    return bool(IG_APP_ID and IG_APP_SECRET)


def redirect_uri():
    return f"{BASE_URL}/instagram/callback"


def auth_url(state: str) -> str:
    q = {"client_id": IG_APP_ID, "redirect_uri": redirect_uri(), "response_type": "code",
         "scope": IG_SCOPES, "state": state, "enable_fb_login": "0", "force_authentication": "1"}
    return "https://www.instagram.com/oauth/authorize?" + urllib.parse.urlencode(q)


def _check(r):
    try:
        data = r.json()
    except ValueError:
        raise IGError(f"Instagram {r.status_code}: {r.text[:200]}")
    if r.status_code >= 400 or "error" in data or "error_message" in data:
        err = data.get("error") or {}
        msg = err.get("message") if isinstance(err, dict) else (data.get("error_message") or err)
        raise IGError(f"Instagram: {msg or r.text[:200]}")
    return data


def exchange_code(code: str):
    """code → долгоживущий токен (60 дней) + id и username аккаунта."""
    short = _check(requests.post("https://api.instagram.com/oauth/access_token", data={
        "client_id": IG_APP_ID, "client_secret": IG_APP_SECRET, "grant_type": "authorization_code",
        "redirect_uri": redirect_uri(), "code": code}, timeout=30))
    long = _check(requests.get("https://graph.instagram.com/access_token", params={
        "grant_type": "ig_exchange_token", "client_secret": IG_APP_SECRET,
        "access_token": short["access_token"]}, timeout=30))
    token = long["access_token"]
    me = _check(requests.get(f"{GRAPH}/me", params={"fields": "user_id,username,account_type",
                                                     "access_token": token}, timeout=30))
    return {"access_token": token, "expires_at": utcnow() + timedelta(seconds=int(long.get("expires_in", 5_184_000))),
            "ig_user_id": str(me.get("user_id") or me.get("id") or short.get("user_id")),
            "username": me.get("username", ""), "account_type": me.get("account_type", "")}


def refresh_token(token: str):
    data = _check(requests.get("https://graph.instagram.com/refresh_access_token",
                               params={"grant_type": "ig_refresh_token", "access_token": token}, timeout=30))
    return data["access_token"], utcnow() + timedelta(seconds=int(data.get("expires_in", 5_184_000)))


def create_reel_container(ig_user_id, token, video_url, caption, cover_url=None):
    body = {"media_type": "REELS", "video_url": video_url, "caption": caption[:2200], "share_to_feed": "true",
            "access_token": token}
    if cover_url:
        body["cover_url"] = cover_url
    data = _check(requests.post(f"{GRAPH}/{ig_user_id}/media", data=body, timeout=60))
    return data["id"]


def container_status(container_id, token):
    """IN_PROGRESS | FINISHED | ERROR | EXPIRED | PUBLISHED"""
    data = _check(requests.get(f"{GRAPH}/{container_id}", params={"fields": "status_code,status",
                                                                   "access_token": token}, timeout=30))
    return data.get("status_code", ""), data.get("status", "")


def publish_container(ig_user_id, container_id, token):
    data = _check(requests.post(f"{GRAPH}/{ig_user_id}/media_publish", data={
        "creation_id": container_id, "access_token": token}, timeout=60))
    media_id = data["id"]
    try:
        info = _check(requests.get(f"{GRAPH}/{media_id}", params={"fields": "permalink", "access_token": token},
                                   timeout=30))
        permalink = info.get("permalink", "")
    except IGError:
        permalink = ""
    return media_id, permalink


INSIGHT_METRICS = ("views", "reach", "likes", "comments", "shares", "saved")


def media_insights(media_id, token):
    """Статистика опубликованного Reels. Нужно разрешение instagram_business_manage_insights."""
    for metrics in (INSIGHT_METRICS, INSIGHT_METRICS[1:]):  # views может быть недоступна — пробуем без неё
        try:
            data = _check(requests.get(f"{GRAPH}/{media_id}/insights", params={
                "metric": ",".join(metrics), "access_token": token}, timeout=30))
        except IGError as e:
            last = e
            continue
        out = {}
        for item in data.get("data", []):
            vals = item.get("values") or [{}]
            v = item.get("total_value", {}).get("value", vals[0].get("value", 0))
            out[item.get("name")] = int(v or 0)
        return out
    raise last
