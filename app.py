"""TheReelSmart — сайт. Запуск: gunicorn app:app  (локально: python app.py)."""

import json
import os
import re
import secrets
import requests
import tempfile
import uuid
import zipfile
from datetime import datetime, timedelta
from functools import wraps
from zoneinfo import ZoneInfo

from flask import (Flask, abort, flash, g, jsonify, redirect, render_template, request, send_file, session,
                   url_for)
from sqlalchemy import func, or_, select
from werkzeug.security import check_password_hash, generate_password_hash

import config
import notify
import payments
import storage
from i18n import t as _t
from models import Clip, InstagramAccount, Job, Order, Post, Session, SocialAccount, User, Watch, init_db, new_ref_code, stats, utcnow
from pipeline import ai, instagram, render, social, youtube_watch
from pipeline.render import ASPECTS, STYLE_ORDER, STYLES
from pipeline.source import drive_file_id, youtube_id

TZ = ZoneInfo("Asia/Tashkent")
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
YOUTUBE_ENABLED = os.getenv("YOUTUBE_ENABLED", "0") == "1"

app = Flask(__name__)
app.secret_key = config.SECRET_KEY
app.config.update(SESSION_COOKIE_HTTPONLY=True, SESSION_COOKIE_SAMESITE="Lax",
                  SESSION_COOKIE_SECURE=config.BASE_URL.startswith("https"),
                  MAX_CONTENT_LENGTH=config.MAX_UPLOAD_MB * 1024 * 1024,
                  PERMANENT_SESSION_LIFETIME=60 * 60 * 24 * 30)
app.register_blueprint(payments.bp)
init_db()


def _reset_admin_password():
    """Аварийный сброс пароля админа: задай ADMIN_RESET_PASSWORD на Railway, задеплой, войди и удали переменную."""
    new_pw = os.getenv("ADMIN_RESET_PASSWORD", "")
    if len(new_pw) < 8 or not config.ADMIN_EMAILS:
        return
    db = Session()
    try:
        for email in config.ADMIN_EMAILS:
            user = db.scalar(select(User).where(func.lower(User.email) == email))
            if user:
                user.password_hash = generate_password_hash(new_pw)
                user.is_blocked = False
            else:
                db.add(User(email=email, password_hash=generate_password_hash(new_pw), name="Admin",
                            ref_code=new_ref_code(), brand={}))
        db.commit()
        app.logger.warning("ADMIN_RESET_PASSWORD применён — удали переменную после входа")
    except Exception as e:  # noqa: BLE001
        db.rollback()
        app.logger.error("admin reset: %s", e)
    finally:
        db.close()


_reset_admin_password()
notify.setup_webhook()
try:
    _pub = os.getenv("RAILWAY_PUBLIC_DOMAIN")
    storage.ensure_cors([config.BASE_URL, f"https://{_pub}" if _pub else ""])
except Exception as _e:  # noqa: BLE001 — без CORS сработает запасная загрузка через сайт
    app.logger.warning("bucket CORS: %s", _e)
RECEIPT_EXT = {".jpg", ".jpeg", ".png", ".webp", ".heic", ".pdf"}
LOGO_EXT = {".png", ".jpg", ".jpeg", ".webp"}
MUSIC_EXT = {".mp3", ".m4a", ".wav", ".aac", ".ogg"}
LAYOUTS = ("face", "blur", "crop")
OPTION_FLAGS = ("teaser", "jumpcuts", "fillers", "zoom", "sfx", "emoji", "color", "audio", "progress", "music",
                "brand", "replay")
PROMPT_PRESETS = ("viral", "tips", "story", "funny", "sales", "quotes")
# Пресеты «как у про»: стиль субтитров, длина, хук и эффекты под жанр (подставляются на странице нового видео)
GENRE_PRESETS = {
    "podcast": {"style": "karaoke", "length": "medium", "hook": "full", "on": ["teaser", "jumpcuts", "fillers", "zoom",
                "audio", "replay"], "off": ["emoji", "sfx"]},
    "motivation": {"style": "beast", "length": "short", "hook": "full", "on": ["teaser", "zoom", "color", "audio",
                   "sfx", "replay"], "off": ["emoji"]},
    "expert": {"style": "box", "length": "medium", "hook": "full", "on": ["jumpcuts", "fillers", "zoom", "emoji",
               "audio", "progress"], "off": ["teaser"]},
    "funny": {"style": "pop", "length": "short", "hook": "intro", "on": ["sfx", "emoji", "zoom", "replay"],
              "off": ["teaser", "progress"]},
    "business": {"style": "hormozi", "length": "medium", "hook": "full", "on": ["teaser", "jumpcuts", "fillers",
                 "zoom", "emoji", "audio"], "off": []},
    "story": {"style": "minimal", "length": "long", "hook": "full", "on": ["audio", "color", "progress"],
              "off": ["emoji", "sfx", "teaser"]},
}
HEX_RE = re.compile(r"^#[0-9A-Fa-f]{6}$")


# ===================== общее =====================
@app.before_request
def load_user():
    g.db = Session()
    g.user = None
    uid = session.get("uid")
    if uid:
        g.user = g.db.get(User, uid)
        if g.user and g.user.is_blocked:
            session.clear()
            g.user = None
    g.lang = (g.user.lang if g.user else None) or session.get("lang") or _guess_lang()
    if "csrf" not in session:
        session["csrf"] = secrets.token_urlsafe(24)
    webhook = request.path in ("/pay/payme", "/tg/webhook") or request.path.startswith("/pay/click/")
    if request.method == "POST" and not webhook:
        token = request.form.get("csrf") or request.headers.get("X-CSRF")
        if not token or not secrets.compare_digest(token, session["csrf"]):
            abort(400, "CSRF")


@app.teardown_request
def close_db(exc):
    db = g.pop("db", None)
    if db:
        db.close()


def _guess_lang():
    accept = request.headers.get("Accept-Language", "").lower()
    return "ru" if accept.startswith("ru") else "uz"


def t(key, **kw):
    return _t(key, g.get("lang", "uz"), **kw)


def local(dt, fmt="%d.%m.%Y %H:%M"):
    if not dt:
        return ""
    return dt.replace(tzinfo=ZoneInfo("UTC")).astimezone(TZ).strftime(fmt)


def money(n):
    return f"{int(n):,}".replace(",", " ")


@app.context_processor
def inject():
    return {"t": t, "user": g.get("user"), "lang": g.get("lang", "uz"), "csrf": session.get("csrf", ""),
            "plans": config.PLANS, "free_minutes": config.FREE_MINUTES, "money": money, "local": local,
            "brand": config.BRAND, "support": config.SUPPORT_TELEGRAM, "is_admin": is_admin(),
            "storage_url": storage.url, "youtube_enabled": YOUTUBE_ENABLED, "max_mb": config.MAX_UPLOAD_MB,
            "styles": STYLE_ORDER, "style_defs": STYLES, "aspects": list(ASPECTS), "layouts": LAYOUTS,
            "option_flags": OPTION_FLAGS, "presets": PROMPT_PRESETS,
            "genres": GENRE_PRESETS, "ref_bonus": config.REF_BONUS,
            "ref_bonus_new": config.REF_BONUS_NEW, "fmt_time": fmt_time, "compact": compact}


def fmt_time(sec):
    sec = int(max(0, sec or 0))
    h, rem = divmod(sec, 3600)
    m, s_ = divmod(rem, 60)
    return f"{h}:{m:02d}:{s_:02d}" if h else f"{m}:{s_:02d}"


def parse_time(text):
    """«1:23», «01:02:03», «95» → секунды. Пусто/ошибка → 0."""
    text = (text or "").strip()
    if not text:
        return 0.0
    try:
        parts = [float(x) for x in text.split(":")]
    except ValueError:
        return 0.0
    sec = 0.0
    for x in parts:
        sec = sec * 60 + x
    return max(0.0, sec)


def compact(n):
    n = int(n or 0)
    if n >= 1_000_000:
        return f"{n / 1_000_000:.1f}M".replace(".0M", "M")
    if n >= 100_000:
        return f"{n // 1000}K"
    if n >= 1000:
        return f"{n / 1000:.1f}K".replace(".0K", "K")
    return str(n)


def is_admin():
    u = g.get("user")
    return bool(u and u.email.lower() in config.ADMIN_EMAILS)


def login_required(f):
    @wraps(f)
    def wrapper(*a, **kw):
        if not g.user:
            return redirect(url_for("login", next=request.path))
        return f(*a, **kw)
    return wrapper


def admin_required(f):
    @wraps(f)
    def wrapper(*a, **kw):
        if not is_admin():
            abort(404)
        return f(*a, **kw)
    return wrapper


def own_job(job_id) -> Job:
    job = g.db.get(Job, job_id)
    if not job or (job.user_id != g.user.id and not is_admin()):
        abort(404)
    return job


def own_clip(clip_id) -> Clip:
    clip = g.db.get(Clip, clip_id)
    if not clip or (clip.job.user_id != g.user.id and not is_admin()):
        abort(404)
    return clip


@app.get("/healthz")
def healthz():
    return "ok"


@app.get("/lang/<code>")
def set_lang(code):
    if code in ("uz", "ru"):
        session["lang"] = code
        if g.user:
            g.user.lang = code
            g.db.commit()
    return redirect(request.referrer or url_for("index"))


# ===================== страницы =====================
@app.get("/")
def index():
    return render_template("index.html")


@app.route("/register", methods=["GET", "POST"])
def register():
    if g.user:
        return redirect(url_for("dashboard"))
    error = None
    if request.method == "POST":
        email = (request.form.get("email") or "").strip().lower()
        password = request.form.get("password") or ""
        name = (request.form.get("name") or "").strip()[:120]
        if not EMAIL_RE.match(email):
            error = t("err_email")
        elif len(password) < 8:
            error = t("err_password_short")
        elif g.db.scalar(select(User).where(User.email == email)):
            error = t("err_exists")
        else:
            user = User(email=email, password_hash=generate_password_hash(password), name=name, lang=g.lang,
                        ref_code=new_ref_code(), brand={})
            ref = g.db.scalar(select(User).where(User.ref_code == session.get("ref"))) if session.get("ref") else None
            bonus = config.FREE_MINUTES
            if ref:
                user.referred_by = ref.id
                user.minutes_left = float(config.FREE_MINUTES + config.REF_BONUS_NEW)
                bonus += config.REF_BONUS_NEW
            g.db.add(user)
            g.db.commit()
            session.clear()
            session["uid"], session["lang"] = user.id, user.lang
            session.permanent = True
            flash(t("welcome_bonus", n=bonus), "ok")
            return redirect(url_for("new_job"))
    return render_template("auth.html", mode="register", error=error)


_LOGIN_FAILS: dict[str, list[float]] = {}
LOGIN_MAX_FAILS, LOGIN_WINDOW = 10, 15 * 60


def _client_ip():
    return (request.headers.get("X-Forwarded-For") or request.remote_addr or "").split(",")[0].strip()


def _login_blocked(key):
    now = datetime.now().timestamp()
    fails = [x for x in _LOGIN_FAILS.get(key, []) if now - x < LOGIN_WINDOW]
    _LOGIN_FAILS[key] = fails
    if len(_LOGIN_FAILS) > 5000:  # не даём словарю разрастись
        for k in list(_LOGIN_FAILS)[:2500]:
            _LOGIN_FAILS.pop(k, None)
    return len(fails) >= LOGIN_MAX_FAILS


@app.route("/login", methods=["GET", "POST"])
def login():
    if g.user:
        return redirect(url_for("dashboard"))
    error = None
    if request.method == "POST":
        email = (request.form.get("email") or "").strip().lower()
        keys = (f"ip:{_client_ip()}", f"em:{email}")
        if any(_login_blocked(k) for k in keys):  # защита от подбора пароля
            return render_template("auth.html", mode="login", error=t("err_login_limit")), 429
        user = g.db.scalar(select(User).where(User.email == email))
        ok = user and not user.is_blocked and check_password_hash(user.password_hash, request.form.get("password") or "")
        if not ok:
            for k in keys:
                _LOGIN_FAILS.setdefault(k, []).append(datetime.now().timestamp())
        if ok:
            session.clear()
            session["uid"], session["lang"] = user.id, user.lang
            session.permanent = True
            nxt = request.args.get("next") or ""
            return redirect(nxt if nxt.startswith("/") and not nxt.startswith("//") else url_for("dashboard"))
        error = t("err_login")
    return render_template("auth.html", mode="login", error=error)


@app.get("/r/<code>")
def referral(code):
    """Реферальная ссылка: запоминаем, кто пригласил, и ведём на регистрацию."""
    if g.db.scalar(select(User.id).where(User.ref_code == code)):
        session["ref"] = code
    return redirect(url_for("register") if not g.user else url_for("dashboard"))


@app.get("/logout")
def logout():
    lang = session.get("lang")
    session.clear()
    session["lang"] = lang
    return redirect(url_for("index"))


@app.get("/dashboard")
@login_required
def dashboard():
    jobs = g.db.scalars(select(Job).where(Job.user_id == g.user.id).order_by(Job.id.desc()).limit(100)).all()
    clips = g.db.scalar(select(func.count(Clip.id)).join(Job).where(Job.user_id == g.user.id))
    posts = g.db.scalars(select(Post).where(Post.user_id == g.user.id, Post.status == "published")).all()
    views = sum(int((p.insights or {}).get("views") or (p.insights or {}).get("reach") or 0) for p in posts)
    upcoming = g.db.scalar(select(func.count(Post.id)).where(Post.user_id == g.user.id, Post.status == "scheduled"))
    _ensure_ref()
    return render_template("dashboard.html", jobs=jobs, n_clips=clips, n_published=len(posts), views=views,
                           upcoming=upcoming)


def _ensure_ref():
    if g.user and not g.user.ref_code:
        g.user.ref_code = new_ref_code()
        g.db.commit()


@app.get("/new")
@login_required
def new_job():
    b = g.user.brand or {}
    defaults = {"style": b.get("style") or "karaoke", "aspect": b.get("aspect") or "9:16",
                "layout": b.get("layout") or "face", "has_logo": bool(b.get("logo_key") or b.get("handle")),
                "has_music": bool(b.get("music_key")),
                "autopost": bool((b.get("autopost") or {}).get("on")) and g.user.can_publish,
                "ig": g.user.can_publish}
    return render_template("new.html", d=defaults)


@app.post("/upload/sign")
@login_required
def upload_sign():
    """Шаг 1 загрузки: выдаём ключ и адрес, куда браузер зальёт файл (прямо в бакет, если он есть)."""
    name = re.sub(r"[^\w.\-]+", "_", (request.json or {}).get("name") or "video.mp4")[-80:]
    ctype = (request.json or {}).get("type") or "video/mp4"
    if not ctype.startswith("video/"):
        return jsonify({"error": "not a video"}), 400
    key = f"uploads/{g.user.id}/{uuid.uuid4().hex}_{name}"
    direct = storage.upload_url(key, ctype)
    return jsonify({"key": key, "url": direct or url_for("upload_direct", key=key), "direct": bool(direct),
                    "type": ctype})


@app.put("/upload/direct")
@login_required
def upload_direct():
    """Запасной путь без бакета: файл идёт через сайт (локальная разработка)."""
    key = request.args.get("key", "")
    if not key.startswith(f"uploads/{g.user.id}/"):
        abort(403)
    tmp = os.path.join(config.WORK_DIR, "incoming")
    os.makedirs(tmp, exist_ok=True)
    path = os.path.join(tmp, uuid.uuid4().hex)
    with open(path, "wb") as f:
        while True:
            chunk = request.stream.read(1024 * 1024)
            if not chunk:
                break
            f.write(chunk)
    storage.put_file(path, key, request.content_type or "video/mp4")
    os.remove(path)
    return jsonify({"ok": True})


@app.post("/jobs")
@login_required
def create_job():
    f = request.form
    src = f.get("source_type", "upload")
    pick = lambda name, allowed, default: f.get(name) if f.get(name) in allowed else default  # noqa: E731
    options = {k: f.get(k) in ("1", "on", "true") for k in OPTION_FLAGS}
    options["hook"] = pick("hook", ("full", "intro", "off"), "full")
    options["autopost"] = f.get("autopost") in ("1", "on", "true") and g.user.can_publish
    options["genre"] = f.get("genre") if f.get("genre") in ai.GENRES else None
    options["series"] = f.get("series") in ("1", "on", "true")
    ra, rb = parse_time(f.get("range_start")), parse_time(f.get("range_end"))
    if rb and rb - ra >= 20:
        options["range_start"], options["range_end"] = ra, rb
    elif ra and not rb:
        options["range_start"] = ra
    job = Job(user_id=g.user.id, source_type=src, prompt=(f.get("prompt") or "")[:2000],
              clips_wanted=max(1, min(15, int(f.get("clips_wanted") or 5))),
              clip_length=pick("clip_length", ("auto", "short", "medium", "long"), "auto"),
              sub_lang=pick("sub_lang", ("orig", "uz", "ru"), "orig"),
              layout=pick("layout", LAYOUTS, "blur"), aspect=pick("aspect", tuple(ASPECTS), "9:16"),
              caption_style=pick("caption_style", tuple(STYLES), "karaoke"), options=options)
    error = None
    if g.user.minutes_left < 1:
        error = t("err_no_minutes")
    elif src == "upload":
        key = f.get("source_key", "")
        if not key.startswith(f"uploads/{g.user.id}/") or not storage.exists(key):
            error = t("err_no_source")
        job.source_key, job.source_name = key, (f.get("source_name") or key.rsplit("/", 1)[-1])[:255]
    elif src == "drive":
        link = (f.get("drive_url") or "").strip()
        if not drive_file_id(link):
            error = t("err_drive_link")
        job.source_url, job.source_name = link, "Google Drive"
    elif src == "youtube" and YOUTUBE_ENABLED:
        link = (f.get("youtube_url") or "").strip()
        if not youtube_id(link):
            error = t("err_youtube_link")
        job.source_url, job.source_name = link, "YouTube"
    else:
        error = t("err_no_source")
    if error:
        if request.headers.get("Accept") == "application/json":
            return jsonify({"error": error}), 400
        flash(error, "error")
        return redirect(url_for("new_job"))
    g.db.add(job)
    g.db.commit()
    if request.headers.get("Accept") == "application/json":
        return jsonify({"redirect": url_for("job_page", job_id=job.id)})
    return redirect(url_for("job_page", job_id=job.id))


@app.get("/jobs/<int:job_id>")
@login_required
def job_page(job_id):
    job = own_job(job_id)
    posts = {}
    for p in g.db.scalars(select(Post).where(Post.user_id == job.user_id).order_by(Post.id)).all():
        posts.setdefault(p.clip_id, {})[p.platform] = p  # последняя публикация клипа на каждой площадке
    tomorrow = (datetime.now(TZ) + timedelta(days=1)).strftime("%Y-%m-%d")
    return render_template("job.html", job=job, posts=posts, ig=g.user.instagram,
                           ig_ready=instagram.configured(), tomorrow=tomorrow,
                           editable=bool(job.source_store_key))


@app.get("/jobs/<int:job_id>/status")
@login_required
def job_status(job_id):
    job = own_job(job_id)
    return jsonify({"status": job.status, "progress": job.progress, "label": t(f"st_{job.status}"),
                    "clips": len(job.clips), "error": job.error,
                    "rendering": [c.id for c in job.clips if c.render_status in ("queued", "rendering")],
                    "log": job.log or []})


@app.post("/jobs/<int:job_id>/delete")
@login_required
def delete_job(job_id):
    job = own_job(job_id)
    if job.status not in ("done", "failed"):
        abort(400)
    if any(c.render_status in ("queued", "rendering") for c in job.clips):
        abort(400)
    for c in job.clips:
        for key in (c.video_key, c.thumb_key, c.cover_key):
            storage.delete(key)
        for p in c.posts:
            g.db.delete(p)
    storage.delete(job.source_store_key)
    storage.delete(f"jobs/{job.id}/transcript.json")
    g.db.delete(job)
    g.db.commit()
    return redirect(url_for("dashboard"))


@app.get("/clips/<int:clip_id>/download")
@login_required
def clip_download(clip_id):
    clip = own_clip(clip_id)
    name = re.sub(r"[^\w\-]+", "_", clip.title or f"clip_{clip.id}")[:60] or f"clip_{clip.id}"
    return redirect(storage.url(clip.video_key, expires=3600, download_name=f"{name}.mp4"))


@app.post("/clips/<int:clip_id>/caption")
@login_required
def clip_caption(clip_id):
    clip = own_clip(clip_id)
    clip.caption = (request.form.get("caption") or "")[:2000]
    tags = request.form.get("hashtags")
    if tags is not None:
        clip.hashtags = [x.lstrip("#") for x in re.split(r"[\s,]+", tags) if x.strip("#")][:15]
    g.db.commit()
    return jsonify({"ok": True})


@app.post("/clips/<int:clip_id>/publish")
@login_required
def clip_publish(clip_id):
    clip = own_clip(clip_id)
    connected = (["instagram"] if g.user.instagram else []) + [a.platform for a in g.user.socials]
    if not connected:
        flash(t("connect_ig_first"), "error")
        return redirect(url_for("settings") + "#platforms")
    chosen = [p for p in request.form.getlist("pf") if p in connected] or connected
    taken = {p.platform for p in g.db.scalars(select(Post).where(  # не ставим второй раз то, что уже в очереди
        Post.clip_id == clip.id, Post.status.in_(("scheduled", "processing")))).all()}
    chosen = [p for p in chosen if p not in taken]
    when = utcnow()
    raw = request.form.get("scheduled_at")  # локальное время Ташкента из <input type=datetime-local>
    if raw:
        try:
            when = datetime.fromisoformat(raw).replace(tzinfo=TZ).astimezone(ZoneInfo("UTC")).replace(tzinfo=None)
        except ValueError:
            pass
    caption = (request.form.get("caption") or clip.full_caption)[:2200]
    for p in chosen:
        g.db.add(Post(user_id=g.user.id, clip_id=clip.id, platform=p, caption=caption, scheduled_at=max(when, utcnow())))
    g.db.commit()
    flash(t("post_scheduled"), "ok")
    return redirect(url_for("job_page", job_id=clip.job_id) + f"#clip-{clip.id}")


@app.get("/jobs/<int:job_id>/zip")
@login_required
def job_zip(job_id):
    """Все клипы задачи одним архивом + подписи в captions.txt."""
    job = own_job(job_id)
    if not job.clips:
        abort(404)
    tmp = tempfile.SpooledTemporaryFile(max_size=200 * 1024 * 1024)
    texts = []
    with tempfile.TemporaryDirectory(dir=_workdir()) as d, zipfile.ZipFile(tmp, "w", zipfile.ZIP_STORED) as z:
        for n, c in enumerate(job.clips, 1):
            name = f"{n:02d}_" + (re.sub(r"[^\w\-]+", "_", c.title or "clip")[:50] or "clip")
            path = storage.get_file(c.video_key, os.path.join(d, f"{n}.mp4"))
            z.write(path, name + ".mp4")
            os.remove(path)
            texts.append(f"=== {n:02d}. {c.title} ({c.duration} s, {t('score')}: {c.score}) ===\n{c.full_caption}\n")
        z.writestr("captions.txt", "\n".join(texts))
    tmp.seek(0)
    return send_file(tmp, mimetype="application/zip", as_attachment=True,
                     download_name=f"thereelsmart_{job.id}.zip")


def _workdir():
    os.makedirs(config.WORK_DIR, exist_ok=True)
    return config.WORK_DIR


@app.post("/jobs/<int:job_id>/schedule-all")
@login_required
def schedule_all(job_id):
    """Контент-план: все ещё не запланированные клипы — по одному каждые N дней в выбранное время."""
    job = own_job(job_id)
    platforms = (["instagram"] if g.user.instagram else []) + [a.platform for a in g.user.socials]
    if not platforms:
        flash(t("connect_ig_first"), "error")
        return redirect(url_for("settings") + "#platforms")
    try:
        first = datetime.fromisoformat(f"{request.form.get('date')}T{request.form.get('time') or '19:00'}")
    except ValueError:
        flash(t("err_date"), "error")
        return redirect(url_for("job_page", job_id=job.id))
    every = max(1, min(14, int(request.form.get("every") or 1)))
    busy = {p.clip_id for p in g.db.scalars(select(Post).where(Post.user_id == g.user.id,
                                                                Post.status != "failed")).all()}
    when = first.replace(tzinfo=TZ).astimezone(ZoneInfo("UTC")).replace(tzinfo=None)
    n = 0
    for c in job.clips:  # уже отсортированы по виральности
        if c.id in busy:
            continue
        for p in platforms:
            g.db.add(Post(user_id=g.user.id, clip_id=c.id, platform=p, caption=c.full_caption[:2200],
                          scheduled_at=max(when, utcnow())))
        when += timedelta(days=every)
        n += 1
    g.db.commit()
    flash(t("scheduled_n", n=n), "ok")
    return redirect(url_for("calendar"))


@app.post("/posts/<int:post_id>/cancel")
@login_required
def post_cancel(post_id):
    post = g.db.get(Post, post_id)
    if not post or post.user_id != g.user.id:
        abort(404)
    if post.status in ("scheduled", "failed"):
        g.db.delete(post)
        g.db.commit()
    return redirect(request.referrer or url_for("calendar"))


@app.get("/calendar")
@login_required
def calendar():
    """Контент-календарь на 5 недель + статистика опубликованных Reels."""
    now = datetime.now(TZ)
    try:
        month0 = datetime.strptime(request.args.get("m", ""), "%Y-%m").replace(tzinfo=TZ)
    except ValueError:
        month0 = now.replace(day=1)
    month0 = month0.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    grid_start = month0 - timedelta(days=month0.weekday())
    posts = g.db.scalars(select(Post).where(Post.user_id == g.user.id).order_by(Post.scheduled_at)).all()
    by_day = {}
    for p in posts:
        when = (p.published_at or p.scheduled_at).replace(tzinfo=ZoneInfo("UTC")).astimezone(TZ)
        by_day.setdefault(when.date(), []).append((when, p))
    weeks = []
    for w in range(6):
        days = [(grid_start + timedelta(days=w * 7 + d)).date() for d in range(7)]
        if w == 5 and days[0].month != month0.month:
            break
        weeks.append(days)
    published = [p for p in posts if p.status == "published"]
    totals = {k: sum(int((p.insights or {}).get(k) or 0) for p in published)
              for k in ("views", "reach", "likes", "comments", "shares", "saved")}
    prev_m = (month0 - timedelta(days=1)).strftime("%Y-%m")
    next_m = (month0 + timedelta(days=32)).strftime("%Y-%m")
    return render_template("calendar.html", weeks=weeks, by_day=by_day, month0=month0, today=now.date(),
                           published=list(reversed(published))[:50], totals=totals, prev_m=prev_m, next_m=next_m,
                           upcoming=[p for p in posts if p.status in ("scheduled", "processing")],
                           ig=g.user.instagram, insights_on=config.IG_INSIGHTS)


# ===================== редактор клипа =====================
def _transcript(job):
    try:
        with tempfile.TemporaryDirectory(dir=_workdir()) as d:
            path = storage.get_file(f"jobs/{job.id}/transcript.json", os.path.join(d, "t.json"))
            with open(path, encoding="utf-8") as f:
                return json.load(f)
    except Exception:  # noqa: BLE001
        return None


@app.get("/clips/<int:clip_id>/edit")
@login_required
def clip_edit(clip_id):
    clip = own_clip(clip_id)
    tr = _transcript(clip.job)
    if not tr:
        flash(t("edit_unavailable"), "error")
        return redirect(url_for("job_page", job_id=clip.job_id))
    edits = clip.edits or {}
    lo, hi = max(0.0, clip.start - 20), clip.end + 20
    overrides = edits.get("words") or {}
    words = []
    for i, w in enumerate(tr["words"]):
        if w["end"] > lo and w["start"] < hi:
            o = overrides.get(str(i)) or {}
            words.append({"i": i, "w": o.get("text") or w["word"], "s": round(w["start"], 2), "e": round(w["end"], 2),
                          "d": bool(o.get("del")), "orig": w["word"]})
    opts = {**{k: False for k in OPTION_FLAGS}, "hook": "full", **(clip.job.options or {}), **(edits.get("options") or {})}
    data = {"start": edits.get("start", clip.start), "end": edits.get("end", clip.end), "words": words,
            "min": round(lo, 2), "max": round(min(hi, tr.get("duration") or hi), 2),
            "title": edits.get("title", clip.title), "style": edits.get("style") or clip.job.caption_style,
            "options": opts, "keywords": clip.keywords or [],
            "overlay": edits.get("overlay") or {"logo": {"on": bool(opts.get("brand")), "pos": "tr", "size": 16,
                                                         "opacity": 88}, "texts": [], "stickers": []},
            "audio": edits.get("audio") or {"voice": 100, "music_on": bool(opts.get("music")), "music": 22,
                                            "sfx_on": bool(opts.get("sfx")), "sfx": 45},
            "video": edits.get("video") or {"filter": "vivid" if opts.get("color") else "none", "zoom": 112},
            "aspect": clip.job.aspect}
    b = g.user.brand or {}
    lk = (data["overlay"].get("logo") or {}).get("key") or b.get("logo_key")
    mk = data["audio"].get("music_key") or b.get("music_key")
    data["logo_url"] = storage.url(lk) if lk else ""
    data["music_url"] = storage.url(mk) if mk else ""
    return render_template("edit.html", clip=clip, job=clip.job, data=data, editable=bool(clip.job.source_store_key))


@app.post("/clips/<int:clip_id>/edit")
@login_required
def clip_edit_save(clip_id):
    clip = own_clip(clip_id)
    if not clip.job.source_store_key:
        return jsonify({"error": t("edit_unavailable")}), 400
    if clip.render_status in ("queued", "rendering"):
        return jsonify({"error": t("edit_busy")}), 409
    d = request.get_json(silent=True) or {}
    try:
        start, end = float(d.get("start")), float(d.get("end"))
    except (TypeError, ValueError):
        return jsonify({"error": "bad time"}), 400
    if not (0 <= start < end) or end - start < 3 or end - start > 180:
        return jsonify({"error": t("err_clip_len")}), 400
    words = {}
    for k, v in (d.get("words") or {}).items():
        if not str(k).isdigit() or not isinstance(v, dict):
            continue
        item = {}
        if v.get("del"):
            item["del"] = True
        if isinstance(v.get("text"), str) and v["text"].strip():
            item["text"] = v["text"].strip()[:60]
        if item:
            words[str(int(k))] = item
    opts_in = d.get("options") or {}
    options = {k: bool(opts_in.get(k)) for k in OPTION_FLAGS}
    options["hook"] = opts_in.get("hook") if opts_in.get("hook") in ("full", "intro", "off") else "full"
    style = d.get("style") if d.get("style") in STYLES else clip.job.caption_style
    clip.edits = {"start": round(start, 2), "end": round(end, 2), "title": str(d.get("title") or "")[:120],
                  "style": style, "words": words, "options": options, **_manual_edits(d, clip)}
    clip.render_status, clip.render_error = "queued", ""
    g.db.commit()
    return jsonify({"ok": True, "redirect": url_for("job_page", job_id=clip.job_id) + f"#clip-{clip.id}"})


def _manual_edits(d, clip):
    """Ручные инструменты редактора: надписи, стикеры, логотип, звук, видео. Всё проверяем и обрезаем."""
    def num(v, lo, hi, default):
        try:
            return max(lo, min(hi, float(v)))
        except (TypeError, ValueError):
            return default
    own = {(clip.edits or {}).get("overlay", {}).get("logo", {}).get("key"),
           (clip.edits or {}).get("audio", {}).get("music_key"),
           *(v for v in (g.user.brand or {}).values() if isinstance(v, str))}
    ov, au, vi = d.get("overlay") or {}, d.get("audio") or {}, d.get("video") or {}
    lg = ov.get("logo") or {}
    texts = [{"text": str(x.get("text") or "")[:140], "start": num(x.get("start"), 0, 600, 0),
              "end": num(x.get("end"), 0, 600, 3), "pos": x.get("pos") if x.get("pos") in ("top", "middle", "bottom")
              else "middle", "size": num(x.get("size"), 30, 160, 72),
              "color": x.get("color") if HEX_RE.match(str(x.get("color") or "")) else "#FFFFFF",
              "box": bool(x.get("box"))} for x in (ov.get("texts") or [])[:10] if str(x.get("text") or "").strip()]
    stickers = [{"emoji": str(x.get("emoji") or "")[:8], "start": num(x.get("start"), 0, 600, 0),
                 "end": num(x.get("end"), 0, 600, 2), "x": num(x.get("x"), 0, 100, 50), "y": num(x.get("y"), 0, 100, 30),
                 "size": num(x.get("size"), 6, 45, 16)} for x in (ov.get("stickers") or [])[:12] if x.get("emoji")]
    logo = {"on": bool(lg.get("on")), "pos": lg.get("pos") if lg.get("pos") in ("tl", "tr", "tc", "bl", "br") else "tr",
            "size": num(lg.get("size"), 6, 40, 16), "opacity": num(lg.get("opacity"), 20, 100, 88)}
    if lg.get("key") in own and lg.get("key"):
        logo["key"] = lg["key"]
    audio = {"voice": num(au.get("voice"), 0, 200, 100), "music_on": bool(au.get("music_on")),
             "music": num(au.get("music"), 0, 100, 22), "sfx_on": bool(au.get("sfx_on")), "sfx": num(au.get("sfx"), 0, 100, 45)}
    if au.get("music_key") in own and au.get("music_key"):
        audio["music_key"] = au["music_key"]
    video = {"filter": vi.get("filter") if vi.get("filter") in ("none", "vivid", "warm", "cool", "bw", "cinema") else "vivid",
             "zoom": num(vi.get("zoom"), 100, 135, 112)}
    return {"overlay": {"logo": logo, "texts": texts, "stickers": stickers}, "audio": audio, "video": video,
            "no_teaser": not bool((d.get("options") or {}).get("teaser", True))}


@app.post("/clips/<int:clip_id>/asset")
@login_required
def clip_asset(clip_id):
    """Свой логотип или музыка для этого клипа (CapCut-стиль: «добавить логотип/звук»)."""
    clip = own_clip(clip_id)
    kind = request.form.get("kind")
    up = request.files.get("file")
    exts = {"logo": LOGO_EXT, "music": MUSIC_EXT}.get(kind)
    if not exts or not up or os.path.splitext(up.filename or "")[1].lower() not in exts:
        return jsonify({"error": t("brand_bad_file")}), 400
    ext = os.path.splitext(up.filename)[1].lower()
    path = os.path.join(_workdir(), f"asset_{uuid.uuid4().hex}{ext}")
    up.save(path)
    if os.path.getsize(path) > config.MAX_BRAND_MB * 1024 * 1024:
        os.remove(path)
        return jsonify({"error": t("brand_bad_file")}), 400
    key = f"jobs/{clip.job_id}/assets/{clip.id}_{kind}_{uuid.uuid4().hex[:8]}{ext}"
    storage.put_file(path, key)
    os.remove(path)
    edits = dict(clip.edits or {})
    if kind == "logo":
        ov = dict(edits.get("overlay") or {})
        ov["logo"] = {**(ov.get("logo") or {}), "key": key, "on": True}
        edits["overlay"] = ov
    else:
        au = dict(edits.get("audio") or {})
        au.update({"music_key": key, "music_on": True})
        edits["audio"] = au
    clip.edits = edits
    g.db.commit()
    return jsonify({"key": key, "url": storage.url(key)})


@app.post("/clips/<int:clip_id>/plan")
@login_required
def clip_plan(clip_id):
    """Таймлайн «как будет смонтировано» по несохранённым правкам — без рендера, за доли секунды."""
    import worker
    clip = own_clip(clip_id)
    tr = _transcript(clip.job)
    if not tr:
        return jsonify({"error": t("edit_unavailable")}), 400
    d = request.get_json(silent=True) or {}
    edits = {"title": str(d.get("title") or "")[:120], "style": d.get("style"), "options": d.get("options") or {},
             "words": d.get("words") or {}, **_manual_edits(d, clip)}
    try:
        edits["start"], edits["end"] = float(d.get("start")), float(d.get("end"))
    except (TypeError, ValueError):
        pass
    c = {"start": clip.start, "end": clip.end, "title": clip.title, "keywords": clip.keywords,
         "details": clip.details or {}, "edits": edits}
    base = {**worker.DEFAULT_OPTIONS, **(clip.job.options or {})}
    try:
        pl = worker.plan_clip(tr, tr.get("duration") or clip.end + 30, c, base, clip.job.caption_style)
    except worker.UserError as e:
        return jsonify({"error": str(e)}), 400
    chunks = render_chunks(pl["kept"])
    return jsonify({"total": pl["total"], "start": pl["start"], "end": pl["end"],
                    "pieces": [{"o": p["o"], "len": round(render.piece_len(p), 3), "a": p["a"], "b": p["b"],
                                "zoom": p.get("zoom", 1), "teaser": bool(p.get("teaser")), "replay": bool(p.get("replay")),
                                "cut": bool(p.get("gap_before"))} for p in pl["pieces"]],
                    "subs": chunks, "sfx": [{"t": round(t_, 2), "k": k} for t_, k in pl["sfx"]],
                    "emoji": [{"t": a, "e": em} for a, _, em in pl["emoji"]],
                    "stickers": pl["stickers"], "texts": pl["texts"], "music": pl["music_on"],
                    "title": pl["title"], "filter": pl["filter"]})


def render_chunks(kept):
    from pipeline.render import chunk_words
    out = []
    for ch in chunk_words([w for w in kept if not w.get("teaser")], max_words=3):
        out.append({"s": round(ch[0]["start"], 2), "e": round(ch[-1]["end"], 2), "t": " ".join(w["word"] for w in ch)})
    return out


@app.get("/clips/<int:clip_id>/state")
@login_required
def clip_state(clip_id):
    clip = own_clip(clip_id)
    return jsonify({"status": clip.render_status, "error": clip.render_error, "version": clip.version})


@app.post("/clips/<int:clip_id>/ai")
@login_required
def clip_ai(clip_id):
    """AI переписывает заголовок, подпись и хэштеги в выбранном тоне. Подпись сохраняется сразу."""
    clip = own_clip(clip_id)
    tone = request.form.get("tone") if request.form.get("tone") in ai.TONES else "viral"
    tr = _transcript(clip.job)
    text = " ".join(w["word"] for w in (tr or {}).get("words", []) if w["end"] > clip.start and w["start"] < clip.end)
    lang = ai.meta_language(clip.job.sub_lang, clip.job.prompt, clip.job.language, g.lang)
    try:
        meta = ai.rewrite_meta(text or clip.caption, clip.title, clip.caption, lang, tone)
    except ai.AIError as e:
        return jsonify({"error": str(e)}), 502
    clip.caption, clip.hashtags = meta["caption"], meta["hashtags"]
    g.db.commit()
    return jsonify({"title": meta["title"], "caption": clip.full_caption})


# ===================== настройки и Instagram =====================
@app.get("/settings")
@login_required
def settings():
    _ensure_ref()
    watches = g.db.scalars(select(Watch).where(Watch.user_id == g.user.id).order_by(Watch.id)).all()
    return render_template("settings.html", ig=g.user.instagram, ig_ready=instagram.configured(),
                           watches=watches, watch_limit=_watch_limit(),
                           social_ready={p: social.configured(p) for p in social.PLATFORMS},
                           bk=g.user.brand or {}, tg_ready=notify.bot_enabled(),
                           ref_link=f"{config.BASE_URL}{url_for('referral', code=g.user.ref_code)}",
                           ref_count=g.db.scalar(select(func.count(User.id)).where(User.referred_by == g.user.id)))


# ===== Автопилот YouTube =====
def _watch_limit():
    return int(os.getenv("WATCH_LIMIT_PAID", "5")) if (g.user.plan_active or is_admin()) else int(
        os.getenv("WATCH_LIMIT_FREE", "1"))


def _watch_settings(f):
    pick = lambda name, allowed, default: f.get(name) if f.get(name) in allowed else default  # noqa: E731
    return {"prompt": (f.get("prompt") or "")[:1000],
            "clips_wanted": max(1, min(10, int(f.get("clips_wanted") or 5))),
            "clip_length": pick("clip_length", ("auto", "short", "medium", "long"), "auto"),
            "sub_lang": pick("sub_lang", ("orig", "uz", "ru"), "orig"),
            "caption_style": pick("caption_style", tuple(STYLES), (g.user.brand or {}).get("style") or "karaoke"),
            "genre": pick("genre", tuple(ai.GENRES), None),
            "autopost": f.get("autopost") in ("1", "on") and g.user.can_publish}


@app.post("/watches")
@login_required
def watch_add():
    f = request.form
    have = g.db.scalar(select(func.count(Watch.id)).where(Watch.user_id == g.user.id))
    if have >= _watch_limit():
        flash(t("err_watch_limit", n=_watch_limit()), "error")
        return redirect(url_for("settings") + "#watch")
    try:
        cid, title = youtube_watch.resolve(f.get("url") or "")
    except youtube_watch.WatchError as e:
        flash(t(str(e)), "error")
        return redirect(url_for("settings") + "#watch")
    if g.db.scalar(select(Watch).where(Watch.user_id == g.user.id, Watch.channel_id == cid)):
        flash(t("err_watch_dup"), "error")
        return redirect(url_for("settings") + "#watch")
    g.db.add(Watch(user_id=g.user.id, url=(f.get("url") or "").strip()[:500], channel_id=cid,
                   title=(title or cid)[:200], settings=_watch_settings(f)))
    g.db.commit()
    flash(t("watch_added", title=title or cid), "ok")
    return redirect(url_for("settings") + "#watch")


@app.post("/watches/<int:watch_id>")
@login_required
def watch_update(watch_id):
    w = g.db.get(Watch, watch_id)
    if not w or w.user_id != g.user.id:
        abort(404)
    action = request.form.get("action")
    if action == "delete":
        g.db.delete(w)
    elif action == "toggle":
        w.active = not w.active
    else:
        w.settings = _watch_settings(request.form)
    g.db.commit()
    return redirect(url_for("settings") + "#watch")


@app.post("/settings/brand")
@login_required
def settings_brand():
    f = request.form
    brand = dict(g.user.brand or {})
    handle = re.sub(r"[^\w.@ \-]", "", (f.get("handle") or "").strip())[:40]
    brand["handle"] = ("@" + handle.lstrip("@")) if handle else ""
    color = (f.get("color") or "").strip()
    brand["color"] = color if HEX_RE.match(color) else ""
    brand["style"] = f.get("style") if f.get("style") in STYLES else "karaoke"
    brand["aspect"] = f.get("aspect") if f.get("aspect") in ASPECTS else "9:16"
    brand["layout"] = f.get("layout") if f.get("layout") in LAYOUTS else "face"
    brand["vocabulary"] = re.sub(r"\s+", " ", f.get("vocabulary") or "").strip()[:600]
    for field, exts, name in (("logo", LOGO_EXT, "logo"), ("music", MUSIC_EXT, "music")):
        up = request.files.get(field)
        if not up or not up.filename:
            continue
        ext = os.path.splitext(up.filename)[1].lower()
        if ext not in exts:
            flash(t("brand_bad_file"), "error")
            continue
        path = os.path.join(_workdir(), f"brand_{uuid.uuid4().hex}{ext}")
        up.save(path)
        if os.path.getsize(path) > config.MAX_BRAND_MB * 1024 * 1024:
            os.remove(path)
            flash(t("brand_bad_file"), "error")
            continue
        old = brand.get(f"{name}_key")
        key = f"brand/{g.user.id}/{name}_{uuid.uuid4().hex[:8]}{ext}"
        storage.put_file(path, key)
        os.remove(path)
        if old:
            storage.delete(old)
        brand[f"{name}_key"] = key
    for name in ("logo", "music"):
        if f.get(f"remove_{name}") and brand.get(f"{name}_key"):
            storage.delete(brand.pop(f"{name}_key"))
    g.user.brand = brand
    g.db.commit()
    flash(t("saved"), "ok")
    return redirect(url_for("settings") + "#brand")


@app.post("/settings/autopost")
@login_required
def settings_autopost():
    f = request.form
    brand = dict(g.user.brand or {})
    tm = f.get("time") or "19:00"
    brand["autopost"] = {"on": f.get("on") == "1",
                         "time": tm if re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", tm) else "19:00",
                         "every": max(1, min(14, int(f.get("every") or 1))),
                         "min_score": max(0, min(99, int(f.get("min_score") or 0))),
                         **{a.platform: f.get(f"pf_{a.platform}") == "1" for a in g.user.socials}}
    g.user.brand = brand
    g.db.commit()
    flash(t("saved"), "ok")
    return redirect(url_for("settings") + "#autopost")


@app.get("/telegram/connect")
@login_required
def tg_connect():
    name = notify.bot_username()
    if not name:
        flash(t("tg_not_configured"), "error")
        return redirect(url_for("settings"))
    g.user.tg_link_token = secrets.token_urlsafe(12).replace("-", "x").replace("_", "y")
    g.db.commit()
    return redirect(f"https://t.me/{name}?start=link_{g.user.tg_link_token}")


@app.post("/telegram/disconnect")
@login_required
def tg_disconnect():
    g.user.tg_chat_id, g.user.tg_link_token = "", ""
    g.db.commit()
    return redirect(url_for("settings"))


@app.get("/instagram/connect")
@login_required
def ig_connect():
    if not instagram.configured():
        flash(t("ig_not_configured"), "error")
        return redirect(url_for("settings"))
    session["ig_state"] = secrets.token_urlsafe(16)
    return redirect(instagram.auth_url(session["ig_state"]))


@app.get("/instagram/callback")
@login_required
def ig_callback():
    if request.args.get("state") != session.pop("ig_state", None) or not request.args.get("code"):
        flash(request.args.get("error_description") or "Instagram: доступ не выдан", "error")
        return redirect(url_for("settings"))
    try:
        data = instagram.exchange_code(request.args["code"].split("#")[0])
    except instagram.IGError as e:
        flash(str(e), "error")
        return redirect(url_for("settings"))
    except requests.RequestException:
        flash("Instagram не ответил, попробуйте ещё раз через минуту", "error")
        return redirect(url_for("settings"))
    acc = g.user.instagram or InstagramAccount(user_id=g.user.id)
    acc.ig_user_id, acc.username = data["ig_user_id"], data["username"]
    acc.access_token, acc.token_expires_at = data["access_token"], data["expires_at"]
    g.db.add(acc)
    g.db.commit()
    flash(t("ig_connected", u=acc.username), "ok")
    return redirect(url_for("settings"))


@app.post("/instagram/disconnect")
@login_required
def ig_disconnect():
    if g.user.instagram:
        g.db.delete(g.user.instagram)
        g.db.commit()
    return redirect(url_for("settings"))


# ===================== YouTube Shorts / TikTok =====================
@app.get("/connect/<platform>")
@login_required
def social_connect(platform):
    if platform not in social.PLATFORMS or not social.configured(platform):
        abort(404)
    session[f"{platform}_state"] = secrets.token_urlsafe(16)
    return redirect(social.auth_url(platform, session[f"{platform}_state"]))


@app.get("/connect/<platform>/callback")
@login_required
def social_callback(platform):
    if platform not in social.PLATFORMS:
        abort(404)
    if request.args.get("state") != session.pop(f"{platform}_state", None) or not request.args.get("code"):
        flash(request.args.get("error_description") or t("plat_denied"), "error")
        return redirect(url_for("settings") + "#platforms")
    try:
        data = social.exchange_code(platform, request.args["code"])
    except (social.SocialError, requests.RequestException) as e:
        flash(str(e) if isinstance(e, social.SocialError) else t("plat_denied"), "error")
        return redirect(url_for("settings") + "#platforms")
    acc = g.user.social(platform) or SocialAccount(user_id=g.user.id, platform=platform)
    acc.account_id, acc.username = data["account_id"], data["username"][:200]
    acc.access_token, acc.refresh_token = data["access_token"], data["refresh_token"] or acc.refresh_token
    acc.token_expires_at = data["expires_at"]
    g.db.add(acc)
    g.db.commit()
    flash(t("plat_connected", u=acc.username), "ok")
    return redirect(url_for("settings") + "#platforms")


@app.post("/disconnect/<platform>")
@login_required
def social_disconnect(platform):
    acc = g.user.social(platform) if platform in social.PLATFORMS else None
    if acc:
        g.db.delete(acc)
        g.db.commit()
    return redirect(url_for("settings") + "#platforms")


# ===================== оплата =====================
@app.get("/pricing")
def pricing():
    return render_template("pricing.html", payme=payments.payme_enabled(), click=payments.click_enabled(),
                           card=payments.card_enabled())


@app.post("/pay/start/<plan>/<provider>")
@login_required
def pay_start(plan, provider):
    if plan not in config.PLANS or provider not in ("payme", "click", "card"):
        abort(404)
    if provider == "card":
        if not payments.card_enabled():
            abort(404)
        order = Order(user_id=g.user.id, plan=plan, amount=config.PLANS[plan]["price"], provider="card")
        g.db.add(order)
        g.db.commit()
        return redirect(url_for("pay_card", order_id=order.id))
    if (provider == "payme" and not payments.payme_enabled()) or (provider == "click" and not payments.click_enabled()):
        flash(t("pay_unavailable"), "error")
        return redirect(url_for("pricing"))
    order = Order(user_id=g.user.id, plan=plan, amount=config.PLANS[plan]["price"], provider=provider)
    g.db.add(order)
    g.db.commit()
    back = f"{config.BASE_URL}{url_for('pay_return', order_id=order.id)}"
    return redirect(payments.payme_url(order, back) if provider == "payme" else payments.click_url(order, back))


def my_order(order_id) -> Order:
    order = g.db.get(Order, order_id)
    if not order or order.user_id != g.user.id:
        abort(404)
    return order


@app.get("/pay/card/<int:order_id>")
@login_required
def pay_card(order_id):
    order = my_order(order_id)
    if order.provider != "card":
        abort(404)
    if order.status != "pending":
        return redirect(url_for("pay_return", order_id=order.id))
    return render_template("pay_card.html", order=order, card_number=config.CARD_NUMBER,
                           card_holder=config.CARD_HOLDER, card_bank=config.CARD_BANK)


@app.post("/pay/card/<int:order_id>/receipt")
@login_required
def pay_card_receipt(order_id):
    order = my_order(order_id)
    if order.provider != "card" or order.status != "pending":
        return redirect(url_for("pay_return", order_id=order.id))
    f = request.files.get("receipt")
    ext = os.path.splitext((f.filename if f else "") or "")[1].lower()
    if not f or ext not in RECEIPT_EXT:
        flash(t("receipt_bad"), "error")
        return redirect(url_for("pay_card", order_id=order.id))
    tmp = os.path.join(config.WORK_DIR, "receipts")
    os.makedirs(tmp, exist_ok=True)
    path = os.path.join(tmp, f"{order.id}_{uuid.uuid4().hex}{ext}")
    f.save(path)
    if os.path.getsize(path) > 10 * 1024 * 1024:
        os.remove(path)
        flash(t("receipt_bad"), "error")
        return redirect(url_for("pay_card", order_id=order.id))
    key = f"receipts/{g.user.id}/{os.path.basename(path)}"
    storage.put_file(path, key)
    order.status, order.provider_tx_id, order.state, order.create_time = "review", key, 1, payments.now_ms()
    g.db.commit()
    notify.send_receipt(order, g.user.email, path, f"receipt_{order.id}{ext}", ext in (".jpg", ".jpeg", ".png", ".webp"))
    os.remove(path)
    return redirect(url_for("pay_return", order_id=order.id))


URL_RE = re.compile(r"https?://\S+")


def _job_defaults(user, prompt=""):
    """Задача с настройками бренд-кита клиента — для бота и автоматизаций."""
    b = user.brand or {}
    opts = {"teaser": True, "replay": True, "sfx": True, "emoji": True, "color": True, "jumpcuts": True,
            "fillers": True, "zoom": True, "audio": True, "progress": False, "music": False, "hook": "full",
            "brand": bool(b.get("logo_key") or b.get("handle")),
            "autopost": bool((b.get("autopost") or {}).get("on")) and user.can_publish}
    return Job(user_id=user.id, prompt=prompt[:2000], clips_wanted=5, clip_length="auto", sub_lang="orig",
               layout=b.get("layout") or "face", aspect=b.get("aspect") or "9:16",
               caption_style=b.get("style") or "karaoke", options=opts)


def _tg_intake(msg):
    """Бот-монтажёр: клиент кидает видео или ссылку (YouTube / Google Drive) — получает клипы обратно в чат.
    Подпись к видео или текст рядом со ссылкой = что нарезать."""
    chat_id = str((msg.get("chat") or {}).get("id") or "")
    if not chat_id:
        return
    u = g.db.scalar(select(User).where(User.tg_chat_id == chat_id))
    text = (msg.get("text") or msg.get("caption") or "").strip()
    if not u:
        notify.send_user(chat_id, _t("tg_hello", "ru") + "\n\n" + _t("tg_hello", "uz") + f"\n{config.BASE_URL}")
        return
    lang = u.lang or "uz"
    if text.startswith("/"):
        cmd = text.split()[0].lower()
        if cmd in ("/status", "/jobs"):
            jobs = g.db.scalars(select(Job).where(Job.user_id == u.id).order_by(Job.id.desc()).limit(5)).all()
            lines = [f"#{j.id} · {_t('st_' + j.status, lang)} · {j.source_name or ''}"[:120] for j in jobs]
            notify.send_user(chat_id, "\n".join(lines) or _t("tg_no_jobs", lang))
        else:
            notify.send_user(chat_id, _t("tg_help", lang, minutes=int(u.minutes_left)))
        return
    media = msg.get("video") or msg.get("document") or msg.get("video_note")
    if media and msg.get("document") and not (media.get("mime_type") or "").startswith("video/"):
        media = None
    link = next((m for m in URL_RE.findall(text) if youtube_id(m) or drive_file_id(m)), "")
    if not media and not link:
        notify.send_user(chat_id, _t("tg_help", lang, minutes=int(u.minutes_left)))
        return
    if u.minutes_left < 1:
        notify.send_user(chat_id, _t("tg_no_minutes", lang, url=f"{config.BASE_URL}/pricing"))
        return
    prompt = URL_RE.sub("", text).strip()
    job = _job_defaults(u, prompt)
    job.options = {**job.options, "from_tg": True}
    if media:
        if (media.get("file_size") or 0) > notify.TG_MAX_DOWNLOAD:
            notify.send_user(chat_id, _t("tg_too_big", lang, url=f"{config.BASE_URL}/new"))
            return
        job.source_type, job.source_url = "telegram", media["file_id"]
        job.source_name = (media.get("file_name") or "Telegram video")[:255]
    elif youtube_id(link):
        if not YOUTUBE_ENABLED:
            notify.send_user(chat_id, _t("tg_yt_off", lang))
            return
        job.source_type, job.source_url, job.source_name = "youtube", link, "YouTube"
    else:
        job.source_type, job.source_url, job.source_name = "drive", link, "Google Drive"
    g.db.add(job)
    g.db.commit()
    notify.send_user(chat_id, _t("tg_accepted", lang, url=f"{config.BASE_URL}/jobs/{job.id}"))


@app.post("/tg/webhook")
def tg_webhook():
    """Нажатие «Подтвердить» / «Отклонить» под чеком в Telegram."""
    if not notify.bot_enabled() or not secrets.compare_digest(
            request.headers.get("X-Telegram-Bot-Api-Secret-Token", ""), notify.webhook_secret()):
        abort(403)
    upd = request.get_json(silent=True) or {}
    msg_in = upd.get("message") or {}
    text_in = (msg_in.get("text") or "").strip()
    if text_in.startswith("/start"):
        chat_id = str((msg_in.get("chat") or {}).get("id") or "")
        token = text_in.split(" ", 1)[1].strip() if " " in text_in else ""
        u = None
        if token.startswith("link_") and len(token) > 8:
            u = g.db.scalar(select(User).where(User.tg_link_token == token[5:]))
        if u and chat_id:
            u.tg_chat_id, u.tg_link_token = chat_id, ""
            g.db.commit()
            notify.send_user(chat_id, _t("tg_linked", u.lang, email=u.email))
        elif chat_id:
            notify.send_user(chat_id, _t("tg_hello", "ru") + "\n\n" + _t("tg_hello", "uz") + f"\n{config.BASE_URL}")
        return "ok"
    cq = upd.get("callback_query")
    if not cq:
        if msg_in:
            _tg_intake(msg_in)
        return "ok"
    if str(cq.get("from", {}).get("id")) not in config.ADMIN_TG_CHAT_IDS:
        notify.answer_callback(cq["id"], "Нет доступа")
        return "ok"
    action, _, oid = (cq.get("data") or "").partition(":")
    if action not in ("approve", "reject") or not oid.isdigit():
        return "ok"
    status = payments.decide_card(g.db, int(oid), action == "approve")
    verdict = {"paid": "✅ Подтверждено, минуты начислены", "cancelled": "❌ Отклонено"}.get(status, "Заказ не найден")
    notify.answer_callback(cq["id"], verdict)
    msg = cq.get("message") or {}
    if msg:
        notify.mark_message(msg["chat"]["id"], msg["message_id"], msg.get("caption", ""), verdict)
    return "ok"


@app.get("/pay/return/<int:order_id>")
@login_required
def pay_return(order_id):
    order = g.db.get(Order, order_id)
    if not order or order.user_id != g.user.id:
        abort(404)
    return render_template("pay_return.html", order=order)


@app.get("/pay/status/<int:order_id>")
@login_required
def pay_status(order_id):
    order = g.db.get(Order, order_id)
    if not order or order.user_id != g.user.id:
        abort(404)
    return jsonify({"status": order.status})


# ===================== файлы (только без бакета) =====================
@app.get("/files/<path:key>")
def local_file(key):
    if storage.USE_S3 or not storage.verify_local(key, request.args.get("exp", "0"), request.args.get("sig", "")):
        abort(404)
    path = storage._local_path(key)
    if not os.path.exists(path):
        abort(404)
    dl = request.args.get("dl")
    return send_file(path, as_attachment=bool(dl), download_name=dl or None, conditional=True)


# ===================== админка =====================
@app.get("/admin")
@login_required
@admin_required
def admin():
    q = (request.args.get("q") or "").strip().lower()
    users_q = select(User).order_by(User.id.desc()).limit(50)
    if q:
        users_q = select(User).where(or_(User.email.contains(q), User.name.ilike(f"%{q}%"))).limit(50)
    users = g.db.scalars(users_q).all()
    jobs = g.db.scalars(select(Job).order_by(Job.id.desc()).limit(30)).all()
    orders = g.db.scalars(select(Order).where(Order.status != "pending").order_by(Order.id.desc()).limit(30)).all()
    review = g.db.scalars(select(Order).where(Order.status == "review").order_by(Order.id)).all()
    queue = g.db.scalar(select(func.count(Job.id)).where(Job.status == "queued"))
    integrations = {
        "PostgreSQL": config.DATABASE_URL.startswith("postgresql"),
        "Хранилище (бакет)": storage.USE_S3,
        "Распознавание речи (Groq/OpenAI)": bool(config.TRANSCRIBE_API_KEY),
        "Claude": bool(config.ANTHROPIC_API_KEY),
        "Payme": payments.payme_enabled(),
        "Click": payments.click_enabled(),
        "Instagram": instagram.configured(),
    }
    integrations["Оплата на карту"] = payments.card_enabled()
    integrations["Telegram-уведомления"] = notify.enabled()
    return render_template("admin.html", s=stats(g.db), users=users, jobs=jobs, orders=orders, queue=queue, q=q,
                           integrations=integrations, review=review)


@app.get("/admin/check")
@login_required
@admin_required
def admin_check():
    """Живая проверка ключей: реально стучимся в Groq/OpenAI и Claude и показываем ответ."""
    import requests
    res = {}
    key = config.TRANSCRIBE_API_KEY
    if not key:
        res["Распознавание речи"] = (False, "Ключ не задан. Добавь GROQ_API_KEY в переменные сервисов web и worker.")
    else:
        try:
            r = requests.get(f"{config.TRANSCRIBE_BASE_URL}/models", headers={"Authorization": f"Bearer {key}"},
                             timeout=20)
            if r.ok:
                ids = [m.get("id", "") for m in r.json().get("data", [])]
                ok = config.TRANSCRIBE_MODEL in ids
                res["Распознавание речи"] = (ok, f"Ключ работает ({config.TRANSCRIBE_BASE_URL}). Модель "
                                             f"{config.TRANSCRIBE_MODEL}: {'есть' if ok else 'не найдена'}. "
                                             f"Whisper-модели: {', '.join(i for i in ids if 'whisper' in i) or 'нет'}")
            else:
                res["Распознавание речи"] = (False, f"HTTP {r.status_code}: {r.text[:300]} "
                                             f"(ключ начинается на {key[:4]}…, длина {len(key)})")
        except requests.RequestException as e:
            res["Распознавание речи"] = (False, f"Нет связи с {config.TRANSCRIBE_BASE_URL}: {e}")
    if not config.ANTHROPIC_API_KEY:
        res["Claude"] = (False, "Ключ ANTHROPIC_API_KEY не задан")
    else:
        try:
            r = requests.post("https://api.anthropic.com/v1/messages", timeout=30, headers={
                "x-api-key": config.ANTHROPIC_API_KEY, "anthropic-version": "2023-06-01",
                "content-type": "application/json"},
                json={"model": config.AI_MODEL, "max_tokens": 5, "messages": [{"role": "user", "content": "ok"}]})
            res["Claude"] = (r.ok, f"Модель {config.AI_MODEL}: " + ("работает" if r.ok else
                                                                   f"HTTP {r.status_code}: {r.text[:300]}"))
        except requests.RequestException as e:
            res["Claude"] = (False, f"Нет связи: {e}")
    return render_template("admin_check.html", res=res)


@app.post("/admin/orders/<int:order_id>")
@login_required
@admin_required
def admin_order(order_id):
    payments.decide_card(g.db, order_id, request.form.get("action") == "approve")
    return redirect(url_for("admin"))


@app.get("/admin/receipt/<int:order_id>")
@login_required
@admin_required
def admin_receipt(order_id):
    order = g.db.get(Order, order_id) or abort(404)
    if order.provider != "card" or not order.provider_tx_id:
        abort(404)
    return redirect(storage.url(order.provider_tx_id, expires=600))


@app.post("/admin/users/<int:user_id>")
@login_required
@admin_required
def admin_user(user_id):
    user = g.db.get(User, user_id) or abort(404)
    action = request.form.get("action")
    if action == "minutes":
        user.minutes_left = max(0.0, user.minutes_left + float(request.form.get("minutes") or 0))
    elif action == "plan" and request.form.get("plan") in config.PLANS:
        order = Order(user_id=user.id, plan=request.form["plan"], amount=config.PLANS[request.form["plan"]]["price"],
                      provider="manual")
        g.db.add(order)
        g.db.flush()
        payments.mark_paid(g.db, order)
    elif action == "block":
        user.is_blocked = not user.is_blocked
    g.db.commit()
    return redirect(url_for("admin", q=user.email))


@app.errorhandler(404)
def not_found(e):
    return render_template("error.html", code=404), 404


@app.errorhandler(413)
def too_large(e):
    return jsonify({"error": f"max {config.MAX_UPLOAD_MB} MB"}), 413


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.getenv("PORT", 5000)), debug=os.getenv("FLASK_DEBUG") == "1")
