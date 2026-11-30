"""Автопилот YouTube: определяем канал по ссылке и читаем его RSS (без ключей API и без лимитов квоты)."""

import re
import xml.etree.ElementTree as ET
from datetime import datetime, timezone

import requests

CHANNEL_ID_RE = re.compile(r"\bUC[A-Za-z0-9_-]{22}\b")
URL_RE = re.compile(r"^(https?://)?(www\.|m\.)?(youtube\.com|youtu\.be)/", re.I)
UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
                    "Chrome/124.0 Safari/537.36", "Accept-Language": "en-US,en;q=0.8"}
NS = {"a": "http://www.w3.org/2005/Atom", "yt": "http://www.youtube.com/xml/schemas/2015",
      "media": "http://search.yahoo.com/mrss/"}


class WatchError(Exception):
    pass


def normalize(url: str) -> str:
    url = (url or "").strip()
    if url.startswith("@"):
        return f"https://www.youtube.com/{url}"
    if not URL_RE.match(url):
        raise WatchError("err_channel_link")
    return url if url.startswith("http") else "https://" + url


def resolve(url: str, timeout=15) -> tuple[str, str]:
    """(channel_id, название) по ссылке на канал (@handle, /channel/UC…, /c/…) или на любое его видео."""
    url = normalize(url)
    m = re.search(r"/channel/(UC[A-Za-z0-9_-]{22})", url)
    cid = m.group(1) if m else ""
    if not cid:
        try:
            html = requests.get(url, headers=UA, timeout=timeout, cookies={"CONSENT": "YES+1"}).text
        except requests.RequestException as e:
            raise WatchError("err_channel_fetch") from e
        for pat in (r'"externalId":"(UC[A-Za-z0-9_-]{22})"', r'itemprop="(?:identifier|channelId)" content="(UC[^"]{22})"',
                    r'"channelId":"(UC[A-Za-z0-9_-]{22})"', r'/channel/(UC[A-Za-z0-9_-]{22})'):
            m = re.search(pat, html)
            if m:
                cid = m.group(1)
                break
    if not cid:
        raise WatchError("err_channel_fetch")
    feed = fetch_feed(cid, timeout)
    return cid, feed["title"]


def fetch_feed(channel_id: str, timeout=15) -> dict:
    """{'title', 'videos': [{id, title, url, published, is_short}]} — 15 последних видео канала."""
    r = requests.get("https://www.youtube.com/feeds/videos.xml", params={"channel_id": channel_id},
                     headers=UA, timeout=timeout)
    if r.status_code != 200:
        raise WatchError("err_channel_fetch")
    try:
        root = ET.fromstring(r.content)
    except ET.ParseError as e:
        raise WatchError("err_channel_fetch") from e
    videos = []
    for e in root.findall("a:entry", NS):
        vid = (e.findtext("yt:videoId", "", NS) or "").strip()
        link = e.find("a:link", NS)
        href = link.get("href", "") if link is not None else f"https://www.youtube.com/watch?v={vid}"
        pub = e.findtext("a:published", "", NS)
        try:
            published = datetime.fromisoformat(pub.replace("Z", "+00:00")).astimezone(timezone.utc).replace(tzinfo=None)
        except ValueError:
            published = None
        if vid:
            videos.append({"id": vid, "title": (e.findtext("a:title", "", NS) or "").strip(), "url": href,
                           "published": published, "is_short": "/shorts/" in href})
    return {"title": (root.findtext("a:title", "", NS) or "").strip(), "videos": videos}
