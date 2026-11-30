"""YouTube Shorts и TikTok: подключение, публикация по расписанию, статус TikTok, автоплан на все площадки."""

import os
import sys
import tempfile
from datetime import timedelta
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
os.environ.update(
    DATABASE_URL=os.getenv("TEST_DATABASE_URL", "postgresql://postgres@/reelsmart_social?host=/tmp&port=5433"),
    LOCAL_STORAGE_DIR=tempfile.mkdtemp(), WORK_DIR=tempfile.mkdtemp(), SECRET_KEY="test",
    BASE_URL="http://localhost:5000", YT_CLIENT_ID="yt", YT_CLIENT_SECRET="yts", TIKTOK_CLIENT_KEY="tk",
    TIKTOK_CLIENT_SECRET="tks", ADMIN_TG_BOT_TOKEN="123:abc")

import psycopg  # noqa: E402

with psycopg.connect("dbname=postgres host=/tmp port=5433 user=postgres", autocommit=True) as c:
    c.execute("DROP DATABASE IF EXISTS reelsmart_social")
    c.execute("CREATE DATABASE reelsmart_social")

import notify  # noqa: E402

notify._call = lambda *a, **k: {"ok": True}
import app as webapp  # noqa: E402
import storage  # noqa: E402
import worker  # noqa: E402
from models import Clip, Job, Post, Session, SocialAccount, User, utcnow  # noqa: E402
from pipeline import social  # noqa: E402

FAILS = []


def check(cond, label):
    print(("✅ " if cond else "❌ ") + label)
    if not cond:
        FAILS.append(label)


class R:
    def __init__(self, code=200, data=None, headers=None):
        self.status_code, self._d, self.headers, self.text = code, data or {}, headers or {}, str(data)

    def json(self):
        return self._d


CALLS = []


def fake_post(url, **kw):
    CALLS.append(("POST", url, kw))
    if "oauth2.googleapis.com/token" in url:
        return R(data={"access_token": "ya29", "refresh_token": "1//r", "expires_in": 3600})
    if "upload/youtube" in url:
        return R(headers={"Location": "https://upload.example/yt"})
    if "tiktokapis.com/v2/oauth/token" in url:
        return R(data={"access_token": "act", "refresh_token": "rft", "open_id": "oid", "expires_in": 86400})
    if "creator_info" in url:
        return R(data={"data": {"privacy_level_options": ["SELF_ONLY"]}, "error": {"code": "ok"}})
    if "video/init" in url:
        return R(data={"data": {"publish_id": "pub1", "upload_url": "https://upload.example/tt"}, "error": {"code": "ok"}})
    if "status/fetch" in url:
        return R(data={"data": {"status": "PUBLISH_COMPLETE", "publicaly_available_post_id": [777]}, "error": {"code": "ok"}})
    return R(404)


def fake_get(url, **kw):
    CALLS.append(("GET", url, kw))
    if "youtube/v3/channels" in url:
        return R(data={"items": [{"id": "UCme", "snippet": {"title": "Mening kanalim"}}]})
    if "user/info" in url:
        return R(data={"data": {"user": {"display_name": "asad_tt"}}, "error": {"code": "ok"}})
    if "youtube/v3/videos" in url:
        return R(data={"items": [{"id": "vid123", "statistics": {"viewCount": "1500", "likeCount": "90"}}]})
    return R(404)


def fake_put(url, **kw):
    CALLS.append(("PUT", url, kw))
    return R(data={"id": "vid123"}) if "yt" in url else R(201)


patch = mock.patch.multiple(social.requests, post=fake_post, get=fake_get, put=fake_put)
patch.start()

client = webapp.app.test_client()
client.get("/login")


def csrf():
    with client.session_transaction() as s:
        return s.get("csrf", "")


client.post("/register", data={"email": "s@test.uz", "password": "supersecret", "csrf": csrf()})
with Session() as s:
    uid = s.query(User).filter_by(email="s@test.uz").one().id

html = client.get("/settings").get_data(as_text=True)
check("YouTube Shorts" in html and "/connect/youtube" in html and "/connect/tiktok" in html, "кнопки подключения")
for pf in ("youtube", "tiktok"):
    r = client.get(f"/connect/{pf}")
    check(r.status_code == 302 and ("accounts.google.com" if pf == "youtube" else "tiktok.com") in r.location,
          f"{pf}: редирект на OAuth")
    with client.session_transaction() as s:
        state = s[f"{pf}_state"]
    r = client.get(f"/connect/{pf}/callback?state={state}&code=abc")
    check(r.status_code == 302, f"{pf}: callback")
with Session() as s:
    accs = {a.platform: a for a in s.query(SocialAccount).filter_by(user_id=uid)}
    check(accs.get("youtube") and accs["youtube"].username == "Mening kanalim" and accs["youtube"].refresh_token,
          "YouTube подключён с refresh_token")
    check(accs.get("tiktok") and accs["tiktok"].account_id == "oid", "TikTok подключён")

# клип в хранилище
vid = os.path.join(tempfile.mkdtemp(), "c.mp4")
with open(vid, "wb") as f:
    f.write(b"\0" * 2048)
storage.put_file(vid, "jobs/1/clip_1.mp4", "video/mp4")
with Session() as s:
    job = Job(user_id=uid, source_type="upload", status="done", options={})
    s.add(job)
    s.flush()
    clip = Clip(job_id=job.id, start=0, end=20, title="Eng muhim maslahat", caption="Zo'r gap",
                hashtags=["biznes", "maslahat"], score=90, video_key="jobs/1/clip_1.mp4")
    s.add(clip)
    s.commit()
    cid, jid = clip.id, job.id

r = client.post(f"/clips/{cid}/publish", data={"pf": ["youtube", "tiktok"], "csrf": csrf()})
with Session() as s:
    check({p.platform for p in s.query(Post)} == {"youtube", "tiktok"}, "публикация на 2 площадки")
r = client.post(f"/clips/{cid}/publish", data={"pf": ["youtube"], "csrf": csrf()})
check(Session().query(Post).count() == 2, "повторно в очередь не ставится")
html = client.get(f"/jobs/{jid}").get_data(as_text=True)
check("YouTube:" in html and "TikTok:" in html, "статусы по площадкам на странице клипа")

worker.process_social_posts()
with Session() as s:
    yt = s.query(Post).filter_by(platform="youtube").one()
    tt = s.query(Post).filter_by(platform="tiktok").one()
    check(yt.status == "published" and yt.permalink == "https://youtube.com/shorts/vid123", "YouTube Shorts опубликован")
    check(tt.status in ("processing", "published") and tt.container_id == "pub1", "TikTok загружен")
meta = next(kw["json"] for m, u, kw in CALLS if m == "POST" and "upload/youtube" in u)
check(meta["snippet"]["title"].endswith("#Shorts") and "biznes" not in meta["snippet"]["title"]
      and meta["status"]["privacyStatus"] == "public", "название Shorts с #Shorts")
init = next(kw["json"] for m, u, kw in CALLS if m == "POST" and "video/init" in u)
check(init["post_info"]["privacy_level"] == "SELF_ONLY" and init["source_info"]["video_size"] == 2048,
      "TikTok: доступный уровень приватности и размер файла")
worker.process_social_posts()
with Session() as s:
    tt = s.query(Post).filter_by(platform="tiktok").one()
    check(tt.status == "published" and tt.media_id == "777", "TikTok опубликован")

# токен истёк — обновляется
with Session() as s:
    a = s.query(SocialAccount).filter_by(platform="youtube").one()
    a.token_expires_at = utcnow() - timedelta(minutes=1)
    a.access_token = "old"
    s.commit()
    Session().query(Post).filter_by(platform="youtube").one()
with Session() as s:
    a = s.query(SocialAccount).filter_by(platform="youtube").one()
    check(social.ensure_token(a) == "ya29" and a.token_expires_at > utcnow(), "токен YouTube обновляется")

with Session() as s:
    p = s.query(Post).filter_by(platform="youtube").one()
    p.insights_at = None
    s.commit()
worker.refresh_insights()
with Session() as s:
    check(s.query(Post).filter_by(platform="youtube").one().insights.get("views") == 1500, "статистика Shorts")

# автоплан: клип нового видео уходит во все подключённые площадки
with Session() as s:
    j2 = Job(user_id=uid, source_type="upload", status="done", options={})
    s.add(j2)
    s.flush()
    s.add(Clip(job_id=j2.id, start=0, end=20, title="B", caption="b", score=80, video_key="jobs/1/clip_1.mp4"))
    s.commit()
    j2id = j2.id
n = worker.auto_schedule(j2id)
with Session() as s:
    new = [p for p in s.query(Post) if p.clip.job_id == j2id]
    check(n == 1 and {p.platform for p in new} == {"youtube", "tiktok"}, "автоплан ставит клип на YouTube и TikTok")

client.post("/settings/autopost", data={"on": "1", "time": "18:00", "every": "1", "pf_youtube": "1", "csrf": csrf()})
with Session() as s:
    ap = s.get(User, uid).brand["autopost"]
    check(ap.get("youtube") is True and ap.get("tiktok") is False, "выбор площадок для автоплана")

# AI учится на статистике: лучшие/худшие заголовки попадают в запрос
with Session() as s:
    for i, v in enumerate([5000, 300, 12000, 800, 150]):
        cl = Clip(job_id=jid, start=0, end=10, title=f"Sarlavha {i}", caption="c", score=70, video_key="k")
        s.add(cl)
        s.flush()
        s.add(Post(user_id=uid, clip_id=cl.id, platform="instagram", status="published", insights={"views": v}))
    s.commit()
L = worker.audience_learnings(uid)
check("Top clips" in L and L.index("Sarlavha 2") < L.index("Sarlavha 0") and "Sarlavha 4" in L.split("Weakest")[1],
      "AI получает лучшие и худшие заголовки аудитории")

client.post("/disconnect/tiktok", data={"csrf": csrf()})
check(Session().query(SocialAccount).filter_by(platform="tiktok").count() == 0, "TikTok отключён")

patch.stop()
print(f"\n{'ГОТОВО' if not FAILS else 'ОШИБКИ: ' + str(len(FAILS))}")
sys.exit(1 if FAILS else 0)
