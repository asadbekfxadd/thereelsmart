"""Бот-монтажёр в Telegram: видео/ссылка → задача нарезки, лимиты, команды, клипы обратно в чат."""

import os
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
os.environ.update(
    DATABASE_URL=os.getenv("TEST_DATABASE_URL", "postgresql://postgres@/reelsmart_tg?host=/tmp&port=5433"),
    LOCAL_STORAGE_DIR=tempfile.mkdtemp(), WORK_DIR=tempfile.mkdtemp(), SECRET_KEY="test", YOUTUBE_ENABLED="1",
    BASE_URL="http://localhost:5000", ADMIN_TG_BOT_TOKEN="123:abc")

import psycopg  # noqa: E402

with psycopg.connect("dbname=postgres host=/tmp port=5433 user=postgres", autocommit=True) as c:
    c.execute("DROP DATABASE IF EXISTS reelsmart_tg")
    c.execute("CREATE DATABASE reelsmart_tg")

import notify  # noqa: E402

TG = []
notify._call = lambda method, files=None, **data: TG.append((method, data, files)) or {"ok": True}
import app as webapp  # noqa: E402
import storage  # noqa: E402
import worker  # noqa: E402
from models import Clip, Job, Session, User  # noqa: E402

FAILS = []


def check(cond, label):
    print(("✅ " if cond else "❌ ") + label)
    if not cond:
        FAILS.append(label)


client = webapp.app.test_client()
H = {"X-Telegram-Bot-Api-Secret-Token": notify.webhook_secret()}


def send(msg):
    TG.clear()
    msg.setdefault("chat", {"id": 555})
    return client.post("/tg/webhook", json={"message": msg}, headers=H)


def texts():
    return " ".join(d.get("text", "") for m, d, f in TG if m == "sendMessage")


send({"text": "https://youtu.be/dQw4w9WgXcQ"})
check("Sozlamalar" in texts() or "BASE" in texts() or "localhost" in texts(), "чужой чат: просим подключить бота")

with Session() as s:
    u = User(email="b@test.uz", password_hash="x", tg_chat_id="555", lang="ru")
    s.add(u)
    s.commit()
    uid = u.id

send({"text": "/start"})
send({"text": "привет"})
check("бот-монтажёр" in texts(), "на любой текст — подсказка")
send({"text": "самые смешные моменты https://www.youtube.com/watch?v=dQw4w9WgXcQ"})
with Session() as s:
    j = s.query(Job).one()
    check(j.source_type == "youtube" and j.prompt == "самые смешные моменты" and j.options.get("from_tg"),
          "ссылка YouTube + текст → задача с запросом")
check("Принято" in texts(), "клиенту подтвердили приём")
send({"video": {"file_id": "BAAC1", "file_size": 5_000_000}, "caption": "советы"})
with Session() as s:
    j = s.query(Job).order_by(Job.id.desc()).first()
    check(j.source_type == "telegram" and j.source_url == "BAAC1" and j.prompt == "советы", "видео файлом → задача")
send({"video": {"file_id": "BIG", "file_size": 60_000_000}})
check(Session().query(Job).count() == 2 and "20 МБ" in texts(), "больше 20 МБ → просим ссылку")
send({"document": {"file_id": "PDF", "mime_type": "application/pdf", "file_size": 100}})
check(Session().query(Job).count() == 2, "не видео — не принимаем")
send({"text": "/status"})
check("#2" in texts() and "#1" in texts(), "/status показывает последние видео")
with Session() as s:
    s.get(User, uid).minutes_left = 0
    s.commit()
send({"text": "https://drive.google.com/file/d/1AbCdEfGhIjKlMnOp/view"})
check(Session().query(Job).count() == 2 and "Минуты закончились" in texts(), "нет минут — задача не создаётся")

# готовые клипы уходят обратно в чат
vid = os.path.join(tempfile.mkdtemp(), "c.mp4")
with open(vid, "wb") as f:
    f.write(b"\0" * 1000)
storage.put_file(vid, "jobs/2/clip_1.mp4", "video/mp4")
with Session() as s:
    s.add(Clip(job_id=2, start=0, end=20, title="Zo'r", caption="cap", score=90, video_key="jobs/2/clip_1.mp4"))
    s.commit()
TG.clear()
worker.send_clips_to_tg(2)
check(any(m == "sendVideo" and d.get("chat_id") == "555" and f for m, d, f in TG), "клип отправлен в чат")

print(f"\n{'ГОТОВО' if not FAILS else 'ОШИБКИ: ' + str(len(FAILS))}")
sys.exit(1 if FAILS else 0)
