"""Сквозные тесты TheReelSmart: сайт + воркер + оплата + Instagram (внешние API подменены).
Запуск: python -I tests/test_e2e.py  (нужен PostgreSQL в TEST_DATABASE_URL)"""

import base64
import hashlib
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
STORE = tempfile.mkdtemp(prefix="rs_store_")
os.environ.update(
    DATABASE_URL=os.getenv("TEST_DATABASE_URL", "postgresql://postgres@/reelsmart_test?host=/tmp&port=5433"),
    LOCAL_STORAGE_DIR=STORE, WORK_DIR=tempfile.mkdtemp(prefix="rs_work_"), SECRET_KEY="test",
    ADMIN_EMAILS="admin@test.uz", PROMO_ENABLED="0", BASE_URL="http://localhost:5000",
    PAYME_MERCHANT_ID="m123", PAYME_KEY="paymekey", CLICK_SERVICE_ID="111", CLICK_MERCHANT_ID="222",
    CLICK_SECRET_KEY="clicksecret", IG_APP_ID="igapp", IG_APP_SECRET="igsecret",
    ANTHROPIC_API_KEY="x", TRANSCRIBE_API_KEY="x", CARD_NUMBER="8600 1234 5678 9012", CARD_HOLDER="ASADBEK B.",
    ADMIN_TG_BOT_TOKEN="123:abc", ADMIN_TG_CHAT_IDS="6250747288")

import psycopg  # noqa: E402

with psycopg.connect("dbname=postgres host=/tmp port=5433 user=postgres", autocommit=True) as c:
    c.execute("DROP DATABASE IF EXISTS reelsmart_test")
    c.execute("CREATE DATABASE reelsmart_test")

import notify  # noqa: E402

TG = []
notify._call = lambda method, files=None, **data: TG.append((method, data, bool(files))) or {"ok": True}
import app as webapp  # noqa: E402
import models  # noqa: E402
import worker  # noqa: E402
from pipeline import ai, instagram, source, transcribe  # noqa: E402

FAILS = []


def check(cond, label):
    print(("✅ " if cond else "❌ ") + label)
    if not cond:
        FAILS.append(label)


# ---------- тестовое видео 70 сек 1280x720 со звуком ----------
VIDEO = os.path.join(tempfile.mkdtemp(), "talk.mp4")
subprocess.run(["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", "testsrc2=size=1280x720:rate=30", "-f", "lavfi",
                "-i", "sine=frequency=300:sample_rate=44100", "-t", "70", "-c:v", "libx264", "-preset", "ultrafast",
                "-c:a", "aac", VIDEO], check=True)

SPEECH = ("Biznesda eng muhim narsa bu odamlar. Agar jamoa kuchli bo'lsa hamma narsa bo'ladi. "
          "Birinchi maslahat: har kuni mijozlar bilan gaplashing. Ikkinchi maslahat: raqamlarni bilib turing. "
          "Uchinchi maslahat: xatolardan qo'rqmang, ular sizni o'stiradi. ") * 3


CALLS = {"select": 0, "translate": 0}


def fake_transcribe(src, duration, workdir, language=None, on_progress=None, prompt=None):
    CALLS["vocab"] = prompt
    words, segs, t = [], [], 1.0
    for sent in re.split(r"(?<=[.:])\s+", SPEECH.strip()):
        ws = sent.split()
        s0 = t
        for w in ws:
            words.append({"word": w, "start": t, "end": t + 0.35})
            t += 0.42
        segs.append({"start": s0, "end": t - 0.07, "text": sent})
        t += 0.3
        if t > duration - 2:
            break
    if on_progress:
        on_progress(1.0)
    return {"language": "uz", "segments": segs, "words": words}




def fake_select(segments, prompt, n, length, duration, out_lang, **kw):
    CALLS["select"] += 1
    CALLS["last_prompt"] = prompt
    return [
        {"start": segments[0]["start"] + 0.2, "end": segments[6]["end"] - 0.1, "score": 91,
         "title": "Jamoa — biznesning yuragi", "caption": "Eng muhim narsa — odamlar.", "hashtags": ["biznes", "#jamoa"],
         "hook": 95, "flow": 80, "value": 88, "trend": 70, "reason": "Kuchli boshlanish", "keywords": ["Jamoa", "odamlar."],
         "emojis": [{"word": "jamoa", "emoji": "🔥"}]},
        {"start": segments[8]["start"], "end": segments[14]["end"], "score": 77, "title": "Xatolardan qo'rqmang",
         "caption": "Xato — bu o'sish.", "hashtags": ["motivatsiya"]},
        {"start": segments[9]["start"] + 1, "end": segments[13]["end"], "score": 60, "title": "overlap",
         "caption": "", "hashtags": []},  # пересекается со 2-м — должен отсеяться
        {"start": 9999, "end": 10010, "score": 99, "title": "мусор", "caption": "", "hashtags": []},
    ]


def fake_translate(lines, lang):
    CALLS["translate"] += 1
    return [f"[{lang}] {x}" for x in lines]


transcribe.transcribe = fake_transcribe
REAL_SELECT = ai.select_clips
ai.select_clips = fake_select
ai.translate_lines = fake_translate
worker.transcribe.transcribe = fake_transcribe


def fake_drive(url, out):
    if "broken" in url:
        raise source.SourceError("Google Drive: файл недоступен.")
    shutil.copyfile(WIDE_VIDEO if "Wide" in url else ACTION_VIDEO if "Action" in url else VIDEO, out)
    return out


source.download_drive = fake_drive

client = webapp.app.test_client()


def csrf():
    with client.session_transaction() as s:
        return s.get("csrf")


def get(url, **kw):
    return client.get(url, **kw)


def postf(url, data=None, **kw):
    data = dict(data or {})
    data.setdefault("csrf", csrf())
    return client.post(url, data=data, **kw)


def run_worker():
    while True:
        jid = worker.claim_job()
        if not jid:
            break
        worker.process_job(jid)


# ================= страницы и регистрация =================
for lang in ("uz", "ru"):
    get(f"/lang/{lang}")
    r = get("/")
    body = r.get_data(as_text=True)
    check(r.status_code == 200 and ("Reels" in body) and ("demo-subs" in body), f"лендинг ({lang})")
    check(get("/pricing").status_code == 200, f"тарифы ({lang})")
get("/lang/uz")
check(get("/dashboard").status_code == 302, "кабинет без входа → редирект на вход")
r = client.post("/register", data={"email": "a@b.uz", "password": "12345678"})
check(r.status_code == 400, "POST без CSRF отклоняется")
r = postf("/register", {"email": "user@test.uz", "password": "123", "name": "Ali"})
check("8" in r.get_data(as_text=True) and r.status_code == 200, "короткий пароль — ошибка")
r = postf("/register", {"email": "User@Test.uz", "password": "supersecret", "name": "Ali"}, follow_redirects=True)
body = r.get_data(as_text=True)
check(r.status_code == 200 and "10 daqiqa" in body, "регистрация → бонус 10 минут, сразу на «Новое видео»")
with models.Session() as s:
    u = s.query(models.User).filter_by(email="user@test.uz").one()
    UID = u.id
    check(u.minutes_left == 10 and u.lang == "uz", "в БД 10 минут, язык uz")
for p in ("/dashboard", "/new", "/settings", "/pricing"):
    check(get(p).status_code == 200, f"страница {p}")
check(get("/admin").status_code == 404, "админка скрыта от обычного пользователя")

# ================= задача из Google Drive =================
r = postf("/jobs", {"source_type": "drive", "drive_url": "https://example.com/x", "prompt": "x"},
          headers={"Accept": "application/json"})
check(r.status_code == 400 and "Google Drive" in r.get_json()["error"], "кривая ссылка Drive отклоняется")
r = postf("/jobs", {"source_type": "drive", "drive_url": "https://drive.google.com/file/d/1AbCdEfGhIjKlMnOp/view?usp=sharing",
                    "prompt": "biznes maslahatlari", "clips_wanted": "3", "clip_length": "auto", "sub_lang": "orig",
                    "layout": "blur"}, headers={"Accept": "application/json"})
JOB1 = int(r.get_json()["redirect"].rsplit("/", 1)[1])
check(r.status_code == 200, "задача с Drive создана")
st = get(f"/jobs/{JOB1}/status").get_json()
check(st["status"] == "queued", "статус «в очереди»")
t0 = time.time()
run_worker()
st = get(f"/jobs/{JOB1}/status").get_json()
check(st["status"] == "done" and st["clips"] == 2, f"воркер обработал: {st} за {time.time() - t0:.1f}с")
check(CALLS["last_prompt"] == "biznes maslahatlari", "запрос пользователя дошёл до AI")
with models.Session() as s:
    job = s.get(models.Job, JOB1)
    user = s.get(models.User, UID)
    check(job.minutes_charged == 2 and user.minutes_left == 8, f"списано 2 минуты за 70 сек ({user.minutes_left})")
    clips = job.clips
    check([c.score for c in clips] == [91, 77], "клипы отсортированы по виральности, пересечение и мусор отсеяны")
    check(clips[0].hashtags == ["biznes", "jamoa"], "хэштеги очищены от #")
    c0 = clips[0]
    vpath = os.path.join(STORE, c0.video_key)
    info = source.probe(vpath)
    check(info["width"] == 1080 and info["height"] == 1920 and info["has_audio"], f"клип 1080x1920 со звуком {info}")
    check(abs(info["duration"] - (c0.end - c0.start)) < 0.6, "длина клипа совпадает с выбранным моментом")
    check(os.path.exists(os.path.join(STORE, c0.thumb_key)), "превью сохранено")
    CLIP1 = c0.id
    check(os.path.exists(os.path.join(STORE, f"jobs/{JOB1}/transcript.json")), "расшифровка сохранена")
    shutil.copyfile(vpath, "/tmp/rs/e2e_clip.mp4")

body = get(f"/jobs/{JOB1}").get_data(as_text=True)
check("Jamoa — biznesning yuragi" in body and "<video" in body and "#biznes" in body, "страница с клипами, подписью и хэштегами")
r = get(f"/clips/{CLIP1}/download")
check(r.status_code == 302 and "/files/jobs/" in r.headers["Location"] and "dl=" in r.headers["Location"], "скачивание")
r = get(r.headers["Location"].replace("http://localhost:5000", ""))
check(r.status_code == 200 and r.data[:12].find(b"ftyp") >= 0, "файл отдаётся по подписанной ссылке")
check(get(f"/files/jobs/{JOB1}/clip_1.mp4?exp=9999999999&sig=bad").status_code == 404, "без подписи файл не отдаётся")
r = postf(f"/clips/{CLIP1}/caption", {"caption": "Yangi matn", "hashtags": "#a #b c"})
with models.Session() as s:
    c = s.get(models.Clip, CLIP1)
    check(c.caption == "Yangi matn" and c.hashtags == ["a", "b", "c"], "подпись редактируется")

# ================= перевод субтитров =================
CALLS["translate"] = 0
r = postf("/jobs", {"source_type": "drive", "drive_url": "https://drive.google.com/open?id=1ZyXwVuTsRqPoNm",
                    "sub_lang": "ru", "clips_wanted": "1"}, headers={"Accept": "application/json"})
run_worker()
with models.Session() as s:
    j = s.scalars(models.select(models.Job).order_by(models.Job.id.desc())).first()
    check(j.status == "done" and len(j.clips) == 1 and CALLS["translate"] == 1, "субтитры переведены на русский")

# ================= ошибки и возврат минут =================
with models.Session() as s:
    before = s.get(models.User, UID).minutes_left
r = postf("/jobs", {"source_type": "drive", "drive_url": "https://drive.google.com/file/d/broken1234567/view"},
          headers={"Accept": "application/json"})
run_worker()
with models.Session() as s:
    j = s.scalars(models.select(models.Job).order_by(models.Job.id.desc())).first()
    check(j.status == "failed" and "Google Drive" in j.error, f"недоступный Drive → понятная ошибка: {j.error}")
    check(s.get(models.User, UID).minutes_left == before, "минуты не списаны")

orig_render = worker.render.render_clip


def broken_render(*a, **k):
    raise worker.render.RenderError("ffmpeg: boom")


worker.render.render_clip = broken_render
postf("/jobs", {"source_type": "drive", "drive_url": "https://drive.google.com/file/d/1QwErTyUiOpAsDf/view"},
      headers={"Accept": "application/json"})
run_worker()
worker.render.render_clip = orig_render
with models.Session() as s:
    j = s.scalars(models.select(models.Job).order_by(models.Job.id.desc())).first()
    check(j.status == "failed" and j.minutes_charged == 0, "сбой монтажа → ошибка")
    check(s.get(models.User, UID).minutes_left == before, "минуты возвращены после сбоя")

with models.Session() as s:
    s.get(models.User, UID).minutes_left = 1
    s.commit()
postf("/jobs", {"source_type": "drive", "drive_url": "https://drive.google.com/file/d/1ZxCvBnMaSdFgHj/view"},
      headers={"Accept": "application/json"})
run_worker()
with models.Session() as s:
    j = s.scalars(models.select(models.Job).order_by(models.Job.id.desc())).first()
    check(j.status == "failed" and "Daqiqalar" in j.error and s.get(models.User, UID).minutes_left == 1,
          f"не хватает минут → отказ без списания ({j.error})")
    s.get(models.User, UID).minutes_left = 0
    s.commit()
r = postf("/jobs", {"source_type": "drive", "drive_url": "https://drive.google.com/file/d/1ZxCvBnMaSdFgHj/view"},
          headers={"Accept": "application/json"})
check(r.status_code == 400, "при 0 минут задачу нельзя создать")
with models.Session() as s:
    s.get(models.User, UID).minutes_left = 20
    s.commit()

# ================= загрузка файла =================
sign = client.post("/upload/sign", json={"name": "my video.mp4", "type": "video/mp4"},
                   headers={"X-CSRF": csrf()}).get_json()
check(sign["key"].startswith(f"uploads/{UID}/") and not sign["direct"], "выдан ключ для загрузки")
with open(VIDEO, "rb") as f:
    r = client.put(sign["url"], data=f.read(), content_type="video/mp4")
check(r.status_code == 200, "файл загружен")
r = postf("/jobs", {"source_type": "upload", "source_key": f"uploads/{UID + 1}/hack.mp4"},
          headers={"Accept": "application/json"})
check(r.status_code == 400, "чужой ключ загрузки отклоняется")
r = postf("/jobs", {"source_type": "upload", "source_key": sign["key"], "source_name": "my video.mp4",
                    "layout": "crop", "clips_wanted": "2"}, headers={"Accept": "application/json"})
run_worker()
with models.Session() as s:
    j = s.scalars(models.select(models.Job).order_by(models.Job.id.desc())).first()
    check(j.status == "done" and j.layout == "crop" and len(j.clips) == 2, "задача из загруженного файла (кроп)")
    check(os.path.exists(os.path.join(STORE, sign["key"])) and j.source_store_key == sign["key"],
          "исходник сохранён для перемонтажа")
    UPLOAD_JOB = j.id
    shutil.copyfile(os.path.join(STORE, j.clips[0].video_key), "/tmp/rs/e2e_crop.mp4")

# ================= PAYME =================
with models.Session() as s:
    BAL = s.get(models.User, UID).minutes_left
def payme(method, params, key="paymekey"):
    auth = base64.b64encode(f"Paycom:{key}".encode()).decode()
    return client.post("/pay/payme", json={"jsonrpc": "2.0", "id": 7, "method": method, "params": params},
                       headers={"Authorization": f"Basic {auth}"}).get_json()


r = postf("/pay/start/start/payme")
check(r.status_code == 302 and r.headers["Location"].startswith("https://checkout.paycom.uz/"), "редирект на Payme")
decoded = base64.b64decode(r.headers["Location"].rsplit("/", 1)[1]).decode()
ORDER = int(re.search(r"ac.order_id=(\d+)", decoded).group(1))
check("m=m123" in decoded and "a=9900000" in decoded, f"чек Payme: мерчант и сумма в тийинах ({decoded[:60]})")
check(payme("CheckPerformTransaction", {"amount": 9900000, "account": {"order_id": str(ORDER)}}, key="bad")["error"]["code"] == -32504,
      "Payme: неверный ключ → -32504")
check(payme("CheckPerformTransaction", {"amount": 100, "account": {"order_id": str(ORDER)}})["error"]["code"] == -31001,
      "Payme: неверная сумма → -31001")
check(payme("CheckPerformTransaction", {"amount": 9900000, "account": {"order_id": "999999"}})["error"]["code"] == -31050,
      "Payme: нет заказа → -31050")
check(payme("CheckPerformTransaction", {"amount": 9900000, "account": {"order_id": str(ORDER)}})["result"]["allow"],
      "Payme: CheckPerformTransaction")
now = int(time.time() * 1000)
cr = payme("CreateTransaction", {"id": "tx1", "time": now, "amount": 9900000, "account": {"order_id": str(ORDER)}})
check(cr["result"]["state"] == 1, "Payme: CreateTransaction")
check(payme("CreateTransaction", {"id": "tx1", "time": now, "amount": 9900000,
                                  "account": {"order_id": str(ORDER)}})["result"]["state"] == 1, "Payme: повтор Create идемпотентен")
check(payme("CreateTransaction", {"id": "tx2", "time": now, "amount": 9900000,
                                  "account": {"order_id": str(ORDER)}})["error"]["code"] == -31050,
      "Payme: вторая транзакция на тот же заказ отклонена")
pf = payme("PerformTransaction", {"id": "tx1"})
check(pf["result"]["state"] == 2, "Payme: PerformTransaction")
with models.Session() as s:
    u = s.get(models.User, UID)
    check(u.minutes_left == BAL + 60 and u.plan == "start" and u.plan_active, f"Payme: начислено 60 минут и тариф Старт ({u.minutes_left})")
check(payme("PerformTransaction", {"id": "tx1"})["result"]["state"] == 2, "Payme: повтор Perform не начисляет второй раз")
with models.Session() as s:
    check(s.get(models.User, UID).minutes_left == BAL + 60, "Payme: минуты не задвоились")
ct = payme("CheckTransaction", {"id": "tx1"})["result"]
check(ct["state"] == 2 and ct["perform_time"] > 0, "Payme: CheckTransaction")
stm = payme("GetStatement", {"from": now - 1000, "to": now + 10_000_000})["result"]["transactions"]
check(len(stm) == 1 and stm[0]["id"] == "tx1", "Payme: GetStatement")
cc = payme("CancelTransaction", {"id": "tx1", "reason": 5})["result"]
with models.Session() as s:
    check(cc["state"] == -2 and s.get(models.User, UID).minutes_left == BAL, "Payme: отмена после оплаты снимает минуты")
check(payme("CheckTransaction", {"id": "nope"})["error"]["code"] == -31003, "Payme: неизвестная транзакция → -31003")
check(payme("Foo", {})["error"]["code"] == -32601, "Payme: неизвестный метод → -32601")

# ================= CLICK =================
r = postf("/pay/start/pro/click")
check(r.status_code == 302 and "my.click.uz/services/pay" in r.headers["Location"], "редирект на Click")
CORDER = int(re.search(r"transaction_param=(\d+)", r.headers["Location"]).group(1))


def click_req(action, amount="199000", prepare_id="", bad=False, error="0"):
    f = {"click_trans_id": "555", "service_id": "111", "click_paydoc_id": "1", "merchant_trans_id": str(CORDER),
         "amount": amount, "action": str(action), "error": error, "error_note": "Success", "sign_time": "2026-11-27 13:00:00"}
    if action == 1:
        f["merchant_prepare_id"] = prepare_id
    raw = f"{f['click_trans_id']}{f['service_id']}clicksecret{f['merchant_trans_id']}{prepare_id if action == 1 else ''}{f['amount']}{f['action']}{f['sign_time']}"
    f["sign_string"] = "bad" if bad else hashlib.md5(raw.encode()).hexdigest()
    return client.post(f"/pay/click/{'prepare' if action == 0 else 'complete'}", data=f).get_json()


check(click_req(0, bad=True)["error"] == -1, "Click: неверная подпись → -1")
check(click_req(0, amount="1000")["error"] == -2, "Click: неверная сумма → -2")
pr = click_req(0)
check(pr["error"] == 0 and pr["merchant_prepare_id"] == CORDER, "Click: prepare")
cm = click_req(1, prepare_id=str(CORDER))
check(cm["error"] == 0, "Click: complete")
with models.Session() as s:
    u = s.get(models.User, UID)
    check(u.minutes_left == BAL + 150 and u.plan == "pro", f"Click: начислено 150 минут, тариф Про ({u.minutes_left})")
check(click_req(1, prepare_id=str(CORDER))["error"] == -4, "Click: повторная оплата → -4")
check(get(f"/pay/status/{CORDER}").get_json()["status"] == "paid", "статус оплаты для страницы возврата")

# ================= ОПЛАТА НА КАРТУ =================
with models.Session() as s:
    BAL2 = s.get(models.User, UID).minutes_left
check(any(m == "setWebhook" and d["url"].endswith("/tg/webhook") for m, d, _ in TG), "webhook Telegram поставлен при старте")
body = get("/pricing").get_data(as_text=True)
check("/pay/start/start/card" in body and "Kartaga o&#39;tkazma" in body, "кнопка «Перевод на карту» в тарифах")
r = postf("/pay/start/start/card")
check(r.status_code == 302 and "/pay/card/" in r.headers["Location"], "заказ на карту создан")
CARD_ORDER = int(r.headers["Location"].rsplit("/", 1)[1])
body = get(f"/pay/card/{CARD_ORDER}").get_data(as_text=True)
check("8600 1234 5678 9012" in body and "99 000" in body and "ASADBEK B." in body, "страница оплаты: карта, сумма, владелец")
import io  # noqa: E402
r = client.post(f"/pay/card/{CARD_ORDER}/receipt", data={"csrf": csrf(), "receipt": (io.BytesIO(b"x" * 100), "virus.exe")},
                content_type="multipart/form-data")
check(r.status_code == 302 and r.headers["Location"].endswith(f"/pay/card/{CARD_ORDER}"), "чек не-картинкой отклонён")
png = subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=white:size=200x300", "-frames:v", "1",
                      "-f", "image2pipe", "-vcodec", "png", "-"], capture_output=True).stdout
TG.clear()
r = client.post(f"/pay/card/{CARD_ORDER}/receipt", data={"csrf": csrf(), "receipt": (io.BytesIO(png), "chek.png")},
                content_type="multipart/form-data")
check(r.status_code == 302 and "/pay/return/" in r.headers["Location"], "чек загружен")
sent = [x for x in TG if x[0] == "sendPhoto"]
check(sent and sent[0][1]["chat_id"] == "6250747288" and "approve:" in sent[0][1]["reply_markup"] and sent[0][2]
      and "99 000" in sent[0][1]["caption"], "чек с кнопками ушёл админу в Telegram")
check("Tekshiryapmiz" in get(f"/pay/return/{CARD_ORDER}").get_data(as_text=True), "клиент видит «проверяем»")
with models.Session() as s:
    o = s.get(models.Order, CARD_ORDER)
    check(o.status == "review" and os.path.exists(os.path.join(STORE, o.provider_tx_id)), "чек сохранён, заказ на проверке")
    check(s.get(models.User, UID).minutes_left == BAL2, "до подтверждения минуты не начислены")
check(get(f"/admin/receipt/{CARD_ORDER}").status_code == 404, "чек не виден обычному пользователю")


def tg(data, secret=None, from_id=6250747288):
    upd = {"update_id": 1, "callback_query": {"id": "cb1", "from": {"id": from_id}, "data": data,
                                              "message": {"message_id": 9, "chat": {"id": from_id}, "caption": "Чек"}}}
    return client.post("/tg/webhook", json=upd,
                       headers={"X-Telegram-Bot-Api-Secret-Token": secret or notify.webhook_secret()})


check(tg(f"approve:{CARD_ORDER}", secret="wrong").status_code == 403, "webhook с чужим секретом отклонён")
tg(f"approve:{CARD_ORDER}", from_id=111)
with models.Session() as s:
    check(s.get(models.Order, CARD_ORDER).status == "review", "кнопку нажал не админ — ничего не изменилось")
TG.clear()
r = tg(f"approve:{CARD_ORDER}")
with models.Session() as s:
    u = s.get(models.User, UID)
    check(r.status_code == 200 and s.get(models.Order, CARD_ORDER).status == "paid" and u.minutes_left == BAL2 + 60,
          f"админ нажал «Подтвердить» → минуты начислены ({u.minutes_left})")
check(any(m == "editMessageCaption" and "Подтверждено" in d["caption"] for m, d, _ in TG), "сообщение в Telegram обновлено")
tg(f"approve:{CARD_ORDER}")
tg(f"reject:{CARD_ORDER}")
with models.Session() as s:
    check(s.get(models.User, UID).minutes_left == BAL2 + 60 and s.get(models.Order, CARD_ORDER).status == "paid",
          "повторное нажатие не начисляет второй раз и не отменяет")
r = postf("/pay/start/pro/card")
O2 = int(r.headers["Location"].rsplit("/", 1)[1])
client.post(f"/pay/card/{O2}/receipt", data={"csrf": csrf(), "receipt": (io.BytesIO(png), "c.png")},
            content_type="multipart/form-data")
tg(f"reject:{O2}")
with models.Session() as s:
    check(s.get(models.Order, O2).status == "cancelled" and s.get(models.User, UID).minutes_left == BAL2 + 60,
          "«Отклонить» → заказ отменён, минут нет")
check("tasdiqlanmadi" in get(f"/pay/return/{O2}").get_data(as_text=True), "клиент видит, что оплата не подтверждена")
r = postf("/pay/start/pro/card")
O3 = int(r.headers["Location"].rsplit("/", 1)[1])
client.post(f"/pay/card/{O3}/receipt", data={"csrf": csrf(), "receipt": (io.BytesIO(png), "c.png")},
            content_type="multipart/form-data")

# ================= INSTAGRAM =================
check(get("/instagram/connect").status_code == 302, "подключение Instagram → OAuth")
with client.session_transaction() as s:
    state = s["ig_state"]
instagram.exchange_code = lambda code: {"access_token": "IGTOKEN", "expires_at": models.utcnow(),
                                        "ig_user_id": "1784", "username": "aziz_biz", "account_type": "BUSINESS"}
webapp.instagram.exchange_code = instagram.exchange_code
r = get(f"/instagram/callback?code=abc&state={state}")
check(r.status_code == 302, "колбэк Instagram")
check("@aziz_biz" in get("/settings").get_data(as_text=True), "Instagram подключён")
IG = {"created": [], "published": 0}
worker.instagram.create_reel_container = lambda uid, tok, url, cap, cover_url=None: IG["created"].append((uid, tok, url, cap, cover_url)) or "C1"
worker.instagram.container_status = lambda cid, tok: ("FINISHED", "")
worker.instagram.publish_container = lambda uid, cid, tok: (IG.__setitem__("published", IG["published"] + 1) or ("M1", "https://instagram.com/reel/abc"))
r = postf(f"/clips/{CLIP1}/publish", {"caption": "Post matni #biznes"})
check(r.status_code == 302, "публикация поставлена в очередь")
worker.process_posts()
check(IG["created"] and IG["created"][0][0] == "1784" and IG["created"][0][3] == "Post matni #biznes"
      and "/files/jobs/" in IG["created"][0][2], "контейнер Reels создан с видео-ссылкой и подписью")
worker.process_posts()
with models.Session() as s:
    p = s.scalars(models.select(models.Post)).first()
    check(p.status == "published" and p.permalink.endswith("/abc") and IG["published"] == 1, "клип опубликован")
check("instagram.com/reel/abc" in get(f"/jobs/{JOB1}").get_data(as_text=True), "ссылка на пост на странице клипа")
r = postf(f"/clips/{CLIP1}/publish", {"caption": "Later", "scheduled_at": "2099-01-01T10:00"})
worker.process_posts()
with models.Session() as s:
    p = s.scalars(models.select(models.Post).order_by(models.Post.id.desc())).first()
    check(p.status == "scheduled" and p.scheduled_at.year == 2099 and p.scheduled_at.hour == 5,
          "отложенная публикация ждёт своего времени (10:00 Ташкент = 05:00 UTC)")

# ================= чужие данные и админка =================
client2 = webapp.app.test_client()
client2.get("/")
with client2.session_transaction() as s:
    tok = s["csrf"]
client2.post("/register", data={"email": "other@test.uz", "password": "supersecret", "csrf": tok})
check(client2.get(f"/jobs/{JOB1}").status_code == 404, "чужая задача недоступна")
check(client2.get(f"/clips/{CLIP1}/download").status_code == 404, "чужой клип не скачать")
client3 = webapp.app.test_client()
client3.get("/")
with client3.session_transaction() as s:
    tok = s["csrf"]
client3.post("/register", data={"email": "admin@test.uz", "password": "supersecret", "csrf": tok})
r = client3.get("/admin")
with client3.session_transaction() as s3:
    tok = s3["csrf"]
check(r.status_code == 200 and "user@test.uz" in r.get_data(as_text=True), "админка открывается админу")
check(f"/admin/receipt/{O3}" in r.get_data(as_text=True), "в админке заказ ждёт подтверждения с чеком")
check(client3.get(f"/admin/receipt/{O3}").status_code == 302, "админ открывает чек")
client3.post(f"/admin/orders/{O3}", data={"action": "approve", "csrf": tok})
with models.Session() as s:
    check(s.get(models.Order, O3).status == "paid", "подтверждение оплаты из админки")
    BAL = s.get(models.User, UID).minutes_left - 150
r = client3.post(f"/admin/users/{UID}", data={"action": "minutes", "minutes": "30", "csrf": tok})
with models.Session() as s:
    check(s.get(models.User, UID).minutes_left == BAL + 180, f"админ начислил минуты ({s.get(models.User, UID).minutes_left} vs {BAL + 180}, {r.status_code})")

# ================= перезапуск воркера =================
with models.Session() as s:
    j = models.Job(user_id=UID, source_type="drive", source_url="https://drive.google.com/file/d/1RestartTest12/view",
                   status="rendering", minutes_charged=2)
    s.add(j)
    s.commit()
    rid = j.id
worker.requeue_stale()
run_worker()
with models.Session() as s:
    j = s.get(models.Job, rid)
    check(j.status == "done" and s.get(models.User, UID).minutes_left == BAL + 180,
          "после перезапуска задача доделана, минуты повторно не списаны")


# ================= v2: стили, AI-кадр, джамп-каты, бренд-кит =================
import io as _io  # noqa: E402
import json as _json  # noqa: E402
import zipfile as _zip  # noqa: E402

from PIL import Image  # noqa: E402

check(get("/new").status_code == 200 and "hormozi" in get("/new").get_data(as_text=True), "форма: стили субтитров")
check("sp-beast" in get("/").get_data(as_text=True), "лендинг: галерея стилей")
logo = _io.BytesIO()
Image.new("RGBA", (300, 120), (31, 79, 216, 255)).save(logo, "PNG")
music_path = os.path.join(tempfile.mkdtemp(), "m.mp3")
subprocess.run(["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", "sine=frequency=500:duration=5", music_path], check=True)
with open(music_path, "rb") as f:
    mbytes = f.read()
r = client.post("/settings/brand", data={"csrf": csrf(), "handle": "aziz_biz", "color": "#FF3366", "style": "hormozi",
                                         "aspect": "4:5", "layout": "face", "vocabulary": "TheReelSmart, Li-Ning",
                                         "logo": (_io.BytesIO(logo.getvalue()), "logo.png"),
                                         "music": (_io.BytesIO(mbytes), "beat.mp3")},
                content_type="multipart/form-data")
with models.Session() as s:
    b = s.get(models.User, UID).brand
    check(r.status_code == 302 and b["handle"] == "@aziz_biz" and b["color"] == "#FF3366" and b["logo_key"]
          and b["music_key"] and b["style"] == "hormozi", f"бренд-кит сохранён {b}")
body = get("/new").get_data(as_text=True)
check('value="hormozi" checked' in body and 'value="4:5" checked' in body, "форма открывается с настройками бренда")
r = client.post("/settings/brand", data={"csrf": csrf(), "handle": "x", "logo": (_io.BytesIO(b"x"), "evil.exe")},
                content_type="multipart/form-data", follow_redirects=True)
check("mos emas" in r.get_data(as_text=True) or "не подходит" in r.get_data(as_text=True), "чужой тип файла отклонён")
client.post("/settings/brand", data={"csrf": csrf(), "handle": "aziz_biz", "color": "#FF3366", "style": "hormozi",
                                     "aspect": "4:5", "layout": "face", "vocabulary": "TheReelSmart, Li-Ning"},
            content_type="multipart/form-data")


def fake_transcribe_gaps(src, duration, workdir, language=None, on_progress=None, prompt=None):
    """Речь с длинными паузами и словами-паразитами — для джамп-катов."""
    CALLS["vocab"] = prompt
    words, segs, t = [], [], 1.0
    for n, sent in enumerate(re.split(r"(?<=[.:])\s+", SPEECH.strip())):
        ws = sent.split()
        if n % 2:
            ws = ws[:2] + ["ээ"] + ws[2:]
        s0 = t
        for w in ws:
            words.append({"word": w, "start": t, "end": t + 0.35})
            t += 0.42
        segs.append({"start": s0, "end": t - 0.07, "text": " ".join(ws)})
        t += 1.6  # длинная пауза
        if t > duration - 3:
            break
    return {"language": "uz", "segments": segs, "words": words}


worker.transcribe.transcribe = fake_transcribe_gaps
r = postf("/jobs", {"source_type": "drive", "drive_url": "https://drive.google.com/file/d/1BrandJobTest1/view",
                    "clips_wanted": "1", "clip_length": "medium", "aspect": "4:5", "layout": "face",
                    "caption_style": "neon", "hook": "intro", "jumpcuts": "1", "fillers": "1", "zoom": "1",
                    "progress": "1", "audio": "1", "brand": "1", "music": "1", "range_start": "0:05",
                    "teaser": "1", "sfx": "1", "emoji": "1", "color": "1",
                    "range_end": "1:05"}, headers={"Accept": "application/json"})
BJ = int(r.get_json()["redirect"].rsplit("/", 1)[1])
run_worker()
worker.transcribe.transcribe = fake_transcribe
with models.Session() as s:
    j = s.get(models.Job, BJ)
    check(j.status == "done" and j.aspect == "4:5" and j.caption_style == "neon" and j.options["jumpcuts"]
          and j.options["range_end"] == 65, f"задача со всеми опциями: {j.status} {j.error}")
    check(j.minutes_charged == 1 and 59 <= j.duration_sec <= 70, f"списана минута только за фрагмент ({j.duration_sec})")
    check(CALLS["vocab"] == "TheReelSmart, Li-Ning", "словарь передан в распознавание речи")
    c = j.clips[0]
    BCLIP = c.id
    info = source.probe(os.path.join(STORE, c.video_key))
    check(info["width"] == 1080 and info["height"] == 1350, f"формат 4:5 {info}")
    check(info["duration"] < (c.end - c.start) - 3, f"паузы и паразиты вырезаны: {info['duration']:.1f} < {c.end - c.start:.1f}")
    check(j.options["teaser"] and j.options["sfx"] and j.options["emoji"] and j.options["color"],
          "приёмы монтажёров включены")
    check(c.details.get("emojis") == [{"word": "jamoa", "emoji": "🔥"}], "эмодзи от AI сохранены для перемонтажа")
    check(os.path.exists(os.path.join(STORE, c.cover_key)), "обложка Reels сохранена")
    check(j.source_store_key == f"sources/{BJ}.mp4" and os.path.exists(os.path.join(STORE, j.source_store_key)),
          "фрагмент сохранён для перемонтажа")
    shutil.copyfile(os.path.join(STORE, c.video_key), "/tmp/rs/e2e_brand.mp4")
with models.Session() as s:
    c1 = s.get(models.Clip, CLIP1)
    check(c1.details.get("hook") == 95 and c1.keywords == ["jamoa", "odamlar"], "разбор виральности и ключевые слова")
body = get(f"/jobs/{JOB1}").get_data(as_text=True)
check("Kuchli boshlanish" in body and "--v:95" in body, "на странице: кольцо виральности и разбор")

# ---- редактор: обрезка + удаление слов + смена стиля → перемонтаж ----
r = get(f"/clips/{BCLIP}/edit")
body = r.get_data(as_text=True)
check(r.status_code == 200 and "ed-data" in body, "редактор открывается")
data = _json.loads(re.search(r'<script id="ed-data" type="application/json">(.*?)</script>', body, re.S).group(1))
inside = [w for w in data["words"] if data["start"] <= w["s"] < data["end"]]
dels = {str(w["i"]): {"del": True} for w in inside[3:9]}
dels[str(inside[0]["i"])] = {"text": "SALOM"}
with models.Session() as s:
    old_key = s.get(models.Clip, BCLIP).video_key
    old_dur = source.probe(os.path.join(STORE, old_key))["duration"]
r = client.post(f"/clips/{BCLIP}/edit", json={"start": data["start"], "end": data["end"] - 2, "title": "Yangi hook",
                                             "style": "box", "words": dels,
                                             "options": {"jumpcuts": True, "zoom": False, "hook": "full"}},
                headers={"X-CSRF": csrf()})
check(r.status_code == 200 and r.get_json().get("redirect"), "правки сохранены")
r2 = client.post(f"/clips/{BCLIP}/edit", json={"start": 1, "end": 30}, headers={"X-CSRF": csrf()})
check(r2.status_code == 409, "пока клип перемонтируется, новые правки не принимаются")
check(get(f"/clips/{BCLIP}/state").get_json()["status"] == "queued", "клип в очереди на перемонтаж")
check("rerendering" in get(f"/jobs/{BJ}").get_data(as_text=True) or "Qayta montaj" in get(f"/jobs/{BJ}").get_data(as_text=True),
      "на странице видно, что клип перемонтируется")
cid = worker.claim_rerender()
worker.rerender_clip(cid)
with models.Session() as s:
    c = s.get(models.Clip, BCLIP)
    new_dur = source.probe(os.path.join(STORE, c.video_key))["duration"]
    check(c.render_status == "ready" and c.version == 2 and c.title == "Yangi hook", f"перемонтаж готов ({c.render_error})")
    check(new_dur < old_dur - 2, f"вырезанные слова и обрезка уменьшили клип: {new_dur:.1f} < {old_dur:.1f}")
    check(not os.path.exists(os.path.join(STORE, old_key)), "старая версия удалена")
    shutil.copyfile(os.path.join(STORE, c.video_key), "/tmp/rs/e2e_edit.mp4")

# ---- AI переписывает подпись ----
ai.rewrite_meta = lambda text, title, caption, lang, tone: {"title": f"{tone} hook", "caption": "AI matn",
                                                             "hashtags": ["ai", "reels"]}
r = postf(f"/clips/{CLIP1}/ai", {"tone": "sales"})
check(r.get_json()["title"] == "sales hook" and "#reels" in r.get_json()["caption"], "AI переписал подпись")

# ---- редактор-студия: свои надписи, стикеры, логотип, звук, цвет, таймлайн ----
body = get(f"/clips/{CLIP1}/edit").get_data(as_text=True)
check("tl-canvas" in body and "emoji-grid" in body and "editor.js" in body, "студия: таймлайн и инструменты на странице")
d1 = _json.loads(re.search(r'<script id="ed-data" type="application/json">(.*?)</script>', body, re.S).group(1))
logo2 = _io.BytesIO()
Image.new("RGBA", (200, 80), (255, 0, 80, 255)).save(logo2, "PNG")
r = client.post(f"/clips/{CLIP1}/asset", data={"kind": "logo", "file": (_io.BytesIO(logo2.getvalue()), "my.png")},
                content_type="multipart/form-data", headers={"X-CSRF": csrf()})
check(r.status_code == 200 and r.get_json()["key"].startswith(f"jobs/{JOB1}/assets/"), "свой логотип для клипа загружен")
LKEY = r.get_json()["key"]
r = client.post(f"/clips/{CLIP1}/asset", data={"kind": "music", "file": (_io.BytesIO(mbytes), "song.mp3")},
                content_type="multipart/form-data", headers={"X-CSRF": csrf()})
MKEY = r.get_json()["key"]
r = client.post(f"/clips/{CLIP1}/asset", data={"kind": "logo", "file": (_io.BytesIO(b"x"), "virus.exe")},
                content_type="multipart/form-data", headers={"X-CSRF": csrf()})
check(r.status_code == 400, "чужой тип файла в редакторе отклонён")
manual = {"start": d1["start"], "end": d1["end"], "title": "Studio test", "style": "hormozi",
          "options": {**d1["options"], "zoom": True, "teaser": False},
          "overlay": {"logo": {"on": True, "pos": "bl", "size": 22, "opacity": 70, "key": LKEY},
                      "texts": [{"text": "SALOM DUNYO", "start": 1, "end": 4, "pos": "top", "size": 90, "color": "#FFE500",
                                 "box": True}, {"text": "", "start": 0, "end": 1}],
                      "stickers": [{"emoji": "🔥", "start": 2, "end": 4, "x": 80, "y": 20, "size": 18}]},
          "audio": {"voice": 120, "music_on": True, "music": 30, "sfx_on": True, "sfx": 60, "music_key": MKEY},
          "video": {"filter": "cinema", "zoom": 125}}
r = client.post(f"/clips/{CLIP1}/plan", json=manual, headers={"X-CSRF": csrf()})
pl = r.get_json()
check(r.status_code == 200 and pl["total"] > 5 and pl["pieces"] and pl["subs"], f"таймлайн считается без рендера ({r.status_code})")
check(len(pl["texts"]) == 1 and pl["stickers"][0]["emoji"] == "🔥" and pl["music"], "на таймлайне надписи, стикер и музыка")
check(any(abs(p["zoom"] - 1.25) < 0.01 for p in pl["pieces"]), "сила зума из редактора применяется")
check(any(s_["k"] == "whoosh" for s_ in pl["sfx"]), "звуковые эффекты на таймлайне")
evil = dict(manual, overlay={**manual["overlay"], "logo": {"on": True, "key": "jobs/999/assets/чужое.png"}})
client.post(f"/clips/{CLIP1}/plan", json=evil, headers={"X-CSRF": csrf()})
r = client.post(f"/clips/{CLIP1}/edit", json=manual, headers={"X-CSRF": csrf()})
check(r.status_code == 200, "правки студии сохранены")
with models.Session() as s:
    e = s.get(models.Clip, CLIP1).edits
    check(e["overlay"]["logo"]["key"] == LKEY and e["audio"]["music_key"] == MKEY and e["video"]["filter"] == "cinema"
          and len(e["overlay"]["texts"]) == 1, "логотип, музыка, фильтр и надпись в правках")
r = client.post(f"/clips/{CLIP1}/edit", json={**manual, "state": 1}, headers={"X-CSRF": csrf()})
cid = worker.claim_rerender()
worker.rerender_clip(cid)
with models.Session() as s:
    c = s.get(models.Clip, CLIP1)
    check(c.render_status == "ready", f"перемонтаж с ручными правками ({c.render_error})")
    vpath = os.path.join(STORE, c.video_key)
    shutil.copyfile(vpath, "/tmp/rs/e2e_studio.mp4")
fr = subprocess.run(["ffmpeg", "-v", "error", "-ss", "3", "-i", vpath, "-frames:v", "1", "-vf", "scale=108:192",
                     "-f", "rawvideo", "-pix_fmt", "rgb24", "-"], capture_output=True).stdout
import numpy as _np  # noqa: E402
px = _np.frombuffer(fr, _np.uint8).reshape(192, 108, 3).astype(int)
yellow = ((px[:, :, 0] > 200) & (px[:, :, 1] > 180) & (px[:, :, 2] < 90)).sum()
pink_logo = ((px[100:, :54, 0] > 150) & (px[100:, :54, 1] < 80) & (px[100:, :54, 2] > 30)).sum()
check(yellow > 15, f"своя жёлтая надпись видна в кадре ({yellow} px)")
check(pink_logo > 5, f"логотип слева снизу ({pink_logo} px)")
check(source.probe(vpath)["has_audio"], "звук на месте (голос + музыка + эффекты)")

# ---- ZIP ----
r = get(f"/jobs/{JOB1}/zip")
z = _zip.ZipFile(_io.BytesIO(r.data))
names = z.namelist()
check(r.status_code == 200 and "captions.txt" in names and sum(n.endswith(".mp4") for n in names) == 2,
      f"ZIP со всеми клипами: {names}")

# ---- контент-план и календарь ----
with models.Session() as s:
    before_posts = s.scalar(models.select(models.func.count(models.Post.id)))
r = postf(f"/jobs/{JOB1}/schedule-all", {"date": "2099-03-01", "time": "19:00", "every": "2"})
with models.Session() as s:
    ps = s.scalars(models.select(models.Post).order_by(models.Post.id.desc()).limit(1)).all()
    n_new = s.scalar(models.select(models.func.count(models.Post.id))) - before_posts
    check(r.status_code == 302 and n_new == 1, f"контент-план: запланирован ещё не опубликованный клип ({n_new})")
    check(ps[0].scheduled_at.hour == 14 and ps[0].scheduled_at.day == 1, "время по Ташкенту")
    NEWPOST = ps[0].id
r = get("/calendar?m=2099-03")
check(r.status_code == 200 and "cal-p scheduled" in r.get_data(as_text=True), "календарь показывает публикацию")
postf(f"/posts/{NEWPOST}/cancel")
with models.Session() as s:
    check(s.get(models.Post, NEWPOST) is None, "публикацию можно отменить")

# ---- статистика Reels ----
worker.instagram.media_insights = lambda mid, tok: {"views": 12500, "reach": 9000, "likes": 830, "comments": 41,
                                                     "shares": 77, "saved": 120}
worker.refresh_insights()
body = get("/calendar").get_data(as_text=True)
check("12.5K" in body and "830" in body, "статистика Reels в календаре")
check("12.5K" in get("/dashboard").get_data(as_text=True), "просмотры на главной кабинета")

# ---- Telegram: клиент подключает бота ----
r = get("/telegram/connect")
check(r.status_code == 302, "подключение Telegram без username бота → понятная ошибка/редирект")
notify._username["v"] = "reelsmart_bot"
r = get("/telegram/connect")
check(r.headers["Location"].startswith("https://t.me/reelsmart_bot?start=link_"), "ссылка на бота с токеном")
token = r.headers["Location"].split("start=", 1)[1]
TG.clear()
upd = {"message": {"text": f"/start {token}", "chat": {"id": 555001}}}
r = client.post("/tg/webhook", json=upd, headers={"X-Telegram-Bot-Api-Secret-Token": notify.webhook_secret()})
with models.Session() as s:
    check(s.get(models.User, UID).tg_chat_id == "555001", "Telegram привязан к аккаунту")
check(any(m == "sendMessage" and d["chat_id"] == "555001" for m, d, _ in TG), "бот ответил клиенту")
TG.clear()
postf("/jobs", {"source_type": "drive", "drive_url": "https://drive.google.com/file/d/1TgNotifyTest1/view",
                "clips_wanted": "1"}, headers={"Accept": "application/json"})
run_worker()
check(any(m == "sendMessage" and d["chat_id"] == "555001" and "/jobs/" in d["text"] for m, d, _ in TG),
      "клиенту пришло «клипы готовы» в Telegram")

# ---- рефералы ----
with models.Session() as s:
    code = s.get(models.User, UID).ref_code
    bal_ref = s.get(models.User, UID).minutes_left
check(bool(code) and code in get("/settings").get_data(as_text=True), "реферальная ссылка в настройках")
cr = webapp.app.test_client()
cr.get(f"/r/{code}")
with cr.session_transaction() as s:
    tok = s["csrf"]
cr.post("/register", data={"email": "friend@test.uz", "password": "supersecret", "csrf": tok})
cr.get("/dashboard")
with cr.session_transaction() as s:
    tok = s["csrf"]
with models.Session() as s:
    fr = s.scalars(models.select(models.User).where(models.User.email == "friend@test.uz")).one()
    check(fr.referred_by == UID and fr.minutes_left == 15, f"друг получил бонус ({fr.minutes_left})")
r = cr.post("/pay/start/start/card", data={"csrf": tok})
FO = int(r.headers["Location"].rsplit("/", 1)[1])
cr.post(f"/pay/card/{FO}/receipt", data={"csrf": tok, "receipt": (_io.BytesIO(png), "c.png")},
        content_type="multipart/form-data")
tg(f"approve:{FO}")
with models.Session() as s:
    check(s.get(models.User, UID).minutes_left == bal_ref + 30, "пригласивший получил +30 минут после оплаты друга")

# ---- исходник удаляется по сроку, редактор закрывается ----
with models.Session() as s:
    j = s.get(models.Job, BJ)
    j.finished_at = models.utcnow() - models.timedelta(hours=200)
    key = j.source_store_key
    s.commit()
worker.cleanup_sources()
with models.Session() as s:
    check(s.get(models.Job, BJ).source_store_key == "" and not os.path.exists(os.path.join(STORE, key)),
          "старый исходник удалён по сроку")
check(get(f"/clips/{BCLIP}/edit").status_code == 200, "редактор открывается в режиме чтения")
r = client.post(f"/clips/{BCLIP}/edit", json={"start": 1, "end": 20}, headers={"X-CSRF": csrf()})
check(r.status_code == 400, "без исходника перемонтаж недоступен")

# ---- автопубликация ----
from datetime import datetime as _dt  # noqa: E402
now = _dt(2026, 12, 1, 10, 0)  # 15:00 по Ташкенту
sl = worker.next_slots(3, "19:00", 2, None, now_utc=now)
check(sl[0] == _dt(2026, 12, 1, 14, 0) and sl[2] == _dt(2026, 12, 5, 14, 0), f"слоты автопостинга {sl}")
sl = worker.next_slots(1, "19:00", 1, _dt(2026, 12, 10, 14, 0), now_utc=now)
check(sl[0] == _dt(2026, 12, 11, 14, 0), "автопостинг продолжает контент-план после последнего поста")
postf("/settings/autopost", {"on": "1", "time": "20:30", "every": "1", "min_score": "0"})
with models.Session() as s:
    check(s.get(models.User, UID).brand["autopost"] == {"on": True, "time": "20:30", "every": 1, "min_score": 0},
          "настройки автопостинга сохранены")
check('name="autopost" value="1" checked' in get("/new").get_data(as_text=True), "автопостинг включён в форме")
r = postf("/jobs", {"source_type": "drive", "drive_url": "https://drive.google.com/file/d/1AutoPostTest1/view",
                    "clips_wanted": "2", "autopost": "1"}, headers={"Accept": "application/json"})
AJ = int(r.get_json()["redirect"].rsplit("/", 1)[1])
TG.clear()
run_worker()
with models.Session() as s:
    j = s.get(models.Job, AJ)
    ids = [c.id for c in j.clips]
    ps = s.scalars(models.select(models.Post).where(models.Post.clip_id.in_(ids))).all()
    check(j.status == "done" and len(ps) == len(ids) and all(p.status == "scheduled" for p in ps),
          f"клипы сами встали в план ({len(ps)}/{len(ids)})")
    times = sorted(p.scheduled_at for p in ps)
    check(all(t.hour == 15 and t.minute == 30 for t in times) and len({t.date() for t in times}) == len(times),
          f"по одному в день в 20:30 Ташкента {times}")
check(any("📅" in d.get("text", "") for m, d, _ in TG), "в Telegram пришло «запланировано»")

# ---- экшен без речи (спарринг): 5 клипов для сторис, паузы не режутся ----
ACTION_VIDEO = os.path.join(tempfile.mkdtemp(), "fight.mp4")
subprocess.run(["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", "color=c=0x223344:s=1280x720:r=30:d=68",
                "-f", "lavfi", "-i", "testsrc2=s=400x400:r=30:d=68", "-f", "lavfi", "-i", "anoisesrc=d=68:c=pink:a=0.02",
                "-f", "lavfi", "-i", "anoisesrc=d=68:c=white:a=0.9", "-filter_complex",
                "[0:v][1:v]overlay=x='200+300*sin(t*9)':y=160:enable='between(mod(t,13),2,5)'[v];"
                "[3:a]volume='if(between(mod(t,13),2,5),1,0)':eval=frame[hit];[2:a][hit]amix=inputs=2:normalize=0[a]",
                "-map", "[v]", "-map", "[a]", "-c:v", "libx264", "-preset", "ultrafast", "-c:a", "aac", ACTION_VIDEO],
               check=True)


def fake_transcribe_sparse(src, duration, workdir, language=None, on_progress=None, prompt=None):
    w = [{"word": "Абла", "start": 3.0, "end": 3.4}, {"word": "Хе-хе-хе", "start": 30.0, "end": 30.6}]
    return {"language": "tr", "segments": [{"start": 3.0, "end": 3.4, "text": "Абла"},
                                           {"start": 30.0, "end": 30.6, "text": "Хе-хе-хе"}], "words": w}


def fake_select_two(segments, prompt, n, length, duration, out_lang, **kw):
    CALLS["action_kw"], CALLS["action_lang"] = kw, out_lang
    return [{"start": 36, "end": 37.5, "score": 38, "title": "Что тут вообще происходит?!", "caption": "x"},
            {"start": 0, "end": 1.2, "score": 25, "title": "Начало", "caption": "y"}]


worker.transcribe.transcribe, worker.ai.select_clips = fake_transcribe_sparse, fake_select_two
r = postf("/jobs", {"source_type": "drive", "drive_url": "https://drive.google.com/file/d/1ActionFight1/view",
                    "clips_wanted": "5", "prompt": "сделай нарезки для сториса яркие моменты удары",
                    "jumpcuts": "1", "fillers": "1", "zoom": "1", "teaser": "1"}, headers={"Accept": "application/json"})
FJ = int(r.get_json()["redirect"].rsplit("/", 1)[1])
run_worker()
worker.transcribe.transcribe, worker.ai.select_clips = fake_transcribe, fake_select
with models.Session() as s:
    j = s.get(models.Job, FJ)
    check(j.status == "done", f"видео почти без речи обработано ({j.error})")
    check(len(j.clips) == 5, f"сделано столько клипов, сколько просили: {len(j.clips)}/5")
    check("motion" in (CALLS.get("action_kw") or {}).get("timeline", ""), "AI получил шкалу движения и звука")
    check(CALLS["action_lang"] == "ru", f"заголовки на языке запроса, а не «турецком» из-за «Abla» ({CALLS['action_lang']})")
    check(CALLS["action_kw"].get("lohi") == (8, 15), f"для сторис — короткие клипы {CALLS['action_kw'].get('lohi')}")
    durs = [source.probe(os.path.join(STORE, c.video_key))["duration"] for c in j.clips]
    check(all(d >= 7 for d in durs), f"клипы не съедены джамп-катами: {[round(d, 1) for d in durs]}")
    check(all(abs(d - (c.end - c.start)) < 1.5 for d, c in zip(durs, j.clips)),
          "длина видео совпадает с длиной на карточке")


# ---- бой 16:9: AI смотрит кадры (удары), повтор slow-mo, камера ведёт бойцов; битый JSON от AI не роняет задачу ----
WIDE_VIDEO = os.path.join(STORE, "wide_fight.mp4")
subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "color=c=0x303030:s=1280x720:r=30:d=40",
                "-f", "lavfi", "-i", "color=c=white:s=90x420:r=30:d=40", "-f", "lavfi", "-i", "anoisesrc=d=40:c=pink:a=0.05",
                "-filter_complex", "[0:v][1:v]overlay=x='100+1000*(0.5-0.5*cos(t*0.8))':y=150[v]",
                "-map", "[v]", "-map", "2:a", "-c:v", "libx264", "-preset", "ultrafast", "-c:a", "aac", WIDE_VIDEO], check=True)
VISION_CALLS = {"n": 0}


def fake_claude(content, system="", max_tokens=0, timeout=0):
    if isinstance(content, list):  # раскадровка для «AI смотрит видео»
        VISION_CALLS["n"] += 1
        VISION_CALLS["imgs"] = sum(1 for b in content if b.get("type") == "image")
        return ('{"events": [{"t": 6.0, "type": "jab", "intensity": 5}, {"t": 6.7, "type": "cross", "intensity": 6},'
                '{"t": 7.4, "type": "high kick", "intensity": 9}, {"t": 24.0, "type": "body kick", "intensity": 7},'
                '{"t": 24.8, "type": "hook", "intensity": 8},], "highlights": [{"start": 4.8, "end": 13.0, "score": 96,'
                '"replay": 7.4, "title": "Серия и хайкик в голову", "caption": "Смотри до конца", "hashtags": ["mma"]}')
    return '{"clips": [{"start": 1, "end": 9, "title": "oops" "caption": }'  # битый JSON — отбор по тексту падает


worker.transcribe.transcribe, worker.ai.select_clips = fake_transcribe_sparse, REAL_SELECT
real_claude, ai.claude = ai.claude, fake_claude
r = postf("/jobs", {"source_type": "drive", "drive_url": "https://drive.google.com/file/d/1WideFight1/view",
                    "clips_wanted": "3", "prompt": "яркие моменты боя, хайкики и серии ударов",
                    "zoom": "1", "replay": "1", "sfx": "1", "teaser": "1"}, headers={"Accept": "application/json"})
WJ = int(r.get_json()["redirect"].rsplit("/", 1)[1])
run_worker()
ai.claude = real_claude
worker.transcribe.transcribe, worker.ai.select_clips = fake_transcribe, fake_select
with models.Session() as s:
    j = s.get(models.Job, WJ)
    check(j.status == "done", f"бой обработан ({j.error})")
    check(VISION_CALLS["n"] >= 1 and VISION_CALLS.get("imgs", 0) >= 3, f"AI получил кадры: {VISION_CALLS}")
    titles = [c.title for c in j.clips]
    check("Серия и хайкик в голову" in titles, f"хайлайт от AI: {titles}")
    best = next(c for c in j.clips if c.title == "Серия и хайкик в голову")
    check((best.details or {}).get("replay") == 7.4 and (best.details or {}).get("action"), f"повтор и экшен: {best.details}")
    d = source.probe(os.path.join(STORE, best.video_key))["duration"]
    check(d > (best.end - best.start) + 1.0, f"slow-mo повтор удлинил клип: {d:.1f} c при отрезке {best.end - best.start:.1f}")
    check(len(j.clips) == 3, f"клипов столько, сколько просили: {len(j.clips)}")
    check(any("high kick" in (x.get("m") or "") for x in (j.log or [])), "в ленте монтажа видно, что AI нашёл удары")
    u = s.get(models.User, j.user_id)
    pl = worker.plan_clip(worker.json.load(open(os.path.join(STORE, f"jobs/{WJ}/transcript.json"))), 40,
                          {"start": best.start, "end": best.end, "title": best.title, "details": best.details}, 
                          {**worker.DEFAULT_OPTIONS, **(j.options or {})}, j.caption_style)
    check(pl["action"] and not any(p.get("zoom", 1) > 1.001 for p in pl["pieces"]), "у экшена нет зума (голова и ноги в кадре)")
    check(pl["replay_at"] is not None, "в плане есть повтор удара")
    # кадр клипа: «боец» виден (камера ведёт его)
    raw = subprocess.run(["ffmpeg", "-v", "error", "-i", os.path.join(STORE, best.video_key), "-vf",
                          "fps=2,scale=270:480,format=gray", "-f", "rawvideo", "-pix_fmt", "gray", "-"],
                         capture_output=True).stdout
    import numpy as _np
    fr = _np.frombuffer(raw, _np.uint8).reshape(-1, 480, 270)
    seen = [int(((f > 200).sum(axis=0) > 60).sum()) for f in fr]
    check(sum(1 for v in seen if v < 6) <= 2, f"боец в кадре всё время: {seen}")

# ---- миграция: недостающая колонка добавляется сама ----
with models.engine.begin() as conn:
    conn.execute(models.text("ALTER TABLE clips DROP COLUMN keywords"))
models.migrate()
with models.Session() as s:
    check(isinstance(s.get(models.Clip, CLIP1).keywords, list), "миграция вернула колонку keywords")

print("\nFAILED:", FAILS if FAILS else "нет")
sys.exit(1 if FAILS else 0)
