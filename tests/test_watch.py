"""Автопилот YouTube: добавление канала, первая проверка без старых видео, новые видео → задачи нарезки."""

import os
import sys
import tempfile
from datetime import timedelta

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
os.environ.update(
    DATABASE_URL=os.getenv("TEST_DATABASE_URL", "postgresql://postgres@/reelsmart_watch?host=/tmp&port=5433"),
    LOCAL_STORAGE_DIR=tempfile.mkdtemp(), WORK_DIR=tempfile.mkdtemp(), SECRET_KEY="test", YOUTUBE_ENABLED="1",
    BASE_URL="http://localhost:5000", ADMIN_TG_BOT_TOKEN="123:abc")

import psycopg  # noqa: E402

with psycopg.connect("dbname=postgres host=/tmp port=5433 user=postgres", autocommit=True) as c:
    c.execute("DROP DATABASE IF EXISTS reelsmart_watch")
    c.execute("CREATE DATABASE reelsmart_watch")

import notify  # noqa: E402

TG = []
notify._call = lambda method, files=None, **data: TG.append((method, data)) or {"ok": True}
import app as webapp  # noqa: E402
import worker  # noqa: E402
from models import Job, Session, User, Watch, utcnow  # noqa: E402
from pipeline import youtube_watch  # noqa: E402

FAILS = []


def check(cond, label):
    print(("✅ " if cond else "❌ ") + label)
    if not cond:
        FAILS.append(label)


CID = "UC" + "a" * 22
youtube_watch.resolve = lambda url, timeout=15: (CID, "Test Kanal")
client = webapp.app.test_client()
client.get("/login")


def csrf():
    with client.session_transaction() as s:
        return s.get("csrf", "")


client.post("/register", data={"email": "w@test.uz", "password": "supersecret", "name": "W", "csrf": csrf()})
with Session() as s:
    uid = s.query(User).filter_by(email="w@test.uz").one().id
    s.get(User, uid).tg_chat_id = "777"
    s.commit()

r = client.get("/settings")
check(r.status_code == 200 and "watch" in r.get_data(as_text=True), "страница настроек показывает автопилот")
r = client.post("/watches", data={"url": "https://www.youtube.com/@test", "prompt": "eng kuchli maslahatlar",
                                  "clips_wanted": "3", "clip_length": "short", "sub_lang": "uz", "csrf": csrf()})
check(r.status_code == 302, "канал добавлен")
with Session() as s:
    w = s.query(Watch).one()
    check(w.channel_id == CID and w.settings["clips_wanted"] == 3 and w.settings["prompt"], "настройки сохранены")
    wid = w.id
r = client.post("/watches", data={"url": "https://www.youtube.com/@test2", "csrf": csrf()}, follow_redirects=True)
check(Session().query(Watch).count() == 1, "лимит бесплатного тарифа — 1 канал")

now = utcnow()
FEED = {"title": "Test Kanal", "videos": [
    {"id": "old1", "title": "Old", "url": "https://www.youtube.com/watch?v=old1", "published": now - timedelta(days=3),
     "is_short": False}]}
youtube_watch.fetch_feed = lambda cid, timeout=15: FEED
worker.check_watches()
with Session() as s:
    check(s.query(Job).count() == 0 and s.get(Watch, wid).seen == ["old1"], "первая проверка: старые видео не режем")

FEED["videos"] = [
    {"id": "new1", "title": "Yangi video", "url": "https://www.youtube.com/watch?v=new1",
     "published": now - timedelta(minutes=40), "is_short": False},
    {"id": "sh1", "title": "Short", "url": "https://www.youtube.com/shorts/sh1",
     "published": now - timedelta(minutes=40), "is_short": True},
    {"id": "fresh1", "title": "Hozirgina", "url": "https://www.youtube.com/watch?v=fresh1",
     "published": now - timedelta(minutes=2), "is_short": False},
] + FEED["videos"]
TG.clear()
worker.check_watches()
with Session() as s:
    jobs = s.query(Job).all()
    check(len(jobs) == 1 and jobs[0].source_url.endswith("new1"), "новое видео → задача нарезки")
    j = jobs[0]
    check(j.source_type == "youtube" and j.clips_wanted == 3 and j.clip_length == "short" and j.sub_lang == "uz"
          and j.prompt == "eng kuchli maslahatlar" and j.options.get("watch_id") == wid, "задача с настройками автопилота")
    w = s.get(Watch, wid)
    check("sh1" in w.seen and "fresh1" not in w.seen and w.jobs_made == 1, "shorts пропущены, свежее видео ждёт")
check(any("Yangi video" in d.get("text", "") for _, d in TG), "клиенту ушло уведомление в Telegram")

worker.check_watches()
check(Session().query(Job).count() == 1, "повторная проверка не дублирует задачу")

with Session() as s:
    s.get(User, uid).minutes_left = 0
    s.commit()
FEED["videos"][2]["published"] = now - timedelta(minutes=30)
TG.clear()
worker.check_watches()
check(Session().query(Job).count() == 1 and any("daqiqa" in d.get("text", "") or "минут" in d.get("text", "")
                                                for _, d in TG), "нет минут → задача не создаётся, клиент предупреждён")

client.post(f"/watches/{wid}", data={"action": "toggle", "csrf": csrf()})
check(not Session().get(Watch, wid).active, "автопилот на паузе")
client.post(f"/watches/{wid}", data={"action": "delete", "csrf": csrf()})
check(Session().query(Watch).count() == 0, "автопилот удалён")

print(f"\n{'ГОТОВО' if not FAILS else 'ОШИБКИ: ' + str(len(FAILS))}")
sys.exit(1 if FAILS else 0)
